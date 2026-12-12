"""
上傳的音檔 / 錄影 → 逐字稿

- 切段、過濾、繁體中文後處理與即時錄音相同（SpeechSegmenter、STTQualityGuard、clean_transcript_text），
  使用同一份語音模型
- 一次只轉一個檔案（語音模型同時只能做一件事）
- 即時錄音優先：錄音期間暫停（狀態 waiting），停止錄音後接著轉
- 取消或失敗時保留已轉好的段落（會議名稱加上「（未完成）」）；一段都沒有時不留下空會議
- 程式在轉錄途中被關閉：下次啟動時由 recording.recover_unfinished_meetings() 收尾

不使用 AI 校正：長檔案會產生大量 API 呼叫（費用）；需要時可在回放畫面逐段修改。
"""

import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from backend.config import load_settings
from backend.db.database import get_session
from backend.db.models import Meeting, TranscriptSegment

logger = logging.getLogger("meetingos.file_transcription")

RATE = 16000
SPEAKER_ID = "file"
SPEAKER_NAME = "說話者"
UNFINISHED_SUFFIX = "（未完成）"
ACTIVE_STATES = {"loading", "decoding", "transcribing", "waiting"}

_lock = threading.Lock()
_job: Optional[dict] = None
_cancel = threading.Event()
_task: Optional[asyncio.Task] = None


class JobError(Exception):
    """無法開始轉錄（訊息直接顯示給使用者）"""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class _Failed(Exception):
    """轉錄途中失敗（訊息直接顯示給使用者）"""


# ── 狀態 ──────────────────────────

def status() -> dict:
    with _lock:
        return dict(_job) if _job else {"state": "idle"}


def active_meeting_id() -> Optional[str]:
    with _lock:
        if _job and _job["state"] in ACTIVE_STATES:
            return _job["meeting_id"]
    return None


def active_file() -> Optional[tuple]:
    """正在轉錄的檔案 (type, filename)；沒有則 None"""
    with _lock:
        if _job and _job["state"] in ACTIVE_STATES:
            return _job["type"], _job["filename"]
    return None


def _update(**kw):
    with _lock:
        if _job is not None:
            _job.update(kw)


# ── 開始 / 取消 ──────────────────────

async def start(path: Path, file_type: str) -> dict:
    """開始轉錄 path（已確認存在）。回傳目前狀態"""
    global _job, _task
    from backend.services import recording as recording_service
    if recording_service.current_meeting_id:
        raise JobError(409, "錄音中無法轉錄檔案，請先停止錄音")
    with _lock:
        if _job and _job["state"] in ACTIVE_STATES:
            raise JobError(409, "已經有檔案正在轉錄，請等它完成或取消")
        _job = {"state": "loading", "type": file_type, "filename": path.name, "meeting_id": None,
                "done_sec": 0.0, "total_sec": None, "segments": 0, "error": None}
        _cancel.clear()
    try:
        meeting_id = await asyncio.get_running_loop().run_in_executor(None, _create_meeting, path.name)
    except Exception:
        logger.exception("Failed to create meeting for file transcription")
        _update(state="error", error="建立會議記錄失敗，請確認資料庫檔案可寫入")
        raise JobError(500, "建立會議記錄失敗，請確認資料庫檔案可寫入")
    _update(meeting_id=meeting_id)
    from backend.services import diarization as diarization_service
    diarization_service.begin(meeting_id)
    _task = asyncio.get_running_loop().create_task(_run(path, meeting_id))
    return status()


def cancel() -> bool:
    """要求取消；目前這一段轉完後停止。回傳是否有進行中的轉錄"""
    with _lock:
        active = _job is not None and _job["state"] in ACTIVE_STATES
    if not active:
        return False
    _cancel.set()
    return True


def shutdown():
    """關閉程式：讓背景轉錄盡快停止"""
    _cancel.set()


# ── 執行 ──────────────────────────

async def _run(path: Path, meeting_id: str):
    from backend.services import diarization as diarization_service
    loop = asyncio.get_running_loop()
    try:
        count = await loop.run_in_executor(None, _work, path, meeting_id)
    except _Failed as e:
        _update(state="error", error=str(e))
        _after_failure(meeting_id)
        return
    except Exception:
        logger.exception("File transcription failed")
        _update(state="error", error="轉錄失敗（詳細原因見後端記錄）")
        _after_failure(meeting_id)
        return
    if not count:
        diarization_service.discard(meeting_id)
    if count:
        # 建立檢索索引（與錄音中的索引共用同一個執行緒）
        from backend.core import rag
        from backend.services import recording as recording_service
        try:
            await loop.run_in_executor(recording_service._rag_executor, rag.index_meeting, meeting_id)
        except Exception as e:
            logger.warning(f"RAG index of transcribed file failed (non-fatal): {e}")
        # 分辨說話者（取消時也分析已轉好的段落）
        diarization_service.finish(meeting_id, diarization_service.FILE_DEFAULT_NAME)


def _after_failure(meeting_id: str):
    """轉錄途中失敗：已轉好的段落仍保留（會議標記未完成）→ 照樣分辨說話者；沒有段落則刪除暫存"""
    from backend.services import diarization as diarization_service
    if _segment_count(meeting_id):
        diarization_service.finish(meeting_id, diarization_service.FILE_DEFAULT_NAME)
    else:
        diarization_service.discard(meeting_id)


def _work(path: Path, meeting_id: str) -> int:
    """（背景執行緒）解碼 → 切段 → 逐段轉錄並存入資料庫。回傳段落數"""
    count = 0
    done_sec = 0.0
    try:
        count, done_sec = _transcribe_file(path, meeting_id)
    except BaseException:
        _finish(meeting_id, count=_segment_count(meeting_id), duration=done_sec, unfinished=True)
        raise
    canceled = _cancel.is_set()
    if count == 0:
        _finish(meeting_id, count=0, duration=0, unfinished=canceled)
        if canceled:
            _update(state="canceled")
            return 0
        raise _Failed("檔案中沒有辨識到語音")
    _finish(meeting_id, count=count, duration=done_sec, unfinished=canceled)
    _update(state="canceled" if canceled else "done", segments=count)
    logger.info(f"File transcription {'canceled' if canceled else 'finished'}: "
                f"{count} segments, {done_sec:.0f}s of audio")
    return count


def _transcribe_file(path: Path, meeting_id: str) -> tuple:
    from faster_whisper import decode_audio
    from backend.core.audio_pipeline import clean_transcript_text
    from backend.core.segmenter import SpeechSegmenter
    from backend.core.stt_quality_guard import STTQualityGuard
    from backend.services import diarization as diarization_service
    from backend.services import recording as recording_service

    fresh = load_settings()
    try:
        recording_service.prepare_transcriber(fresh)
    except Exception as e:
        logger.error(f"Failed to load Whisper model for file transcription: {e}")
        raise _Failed("語音模型載入失敗，請確認設定中的語音辨識模式（詳細原因見後端記錄）")
    if _cancel.is_set():
        return 0, 0.0

    _update(state="decoding")
    try:
        audio = decode_audio(str(path), sampling_rate=RATE)
    except Exception as e:
        logger.warning(f"Failed to decode {path.suffix} file: {type(e).__name__}")
        raise _Failed("無法讀取這個檔案（格式不支援、沒有音軌或檔案損毀）")
    total = len(audio)
    if total == 0:
        raise _Failed("檔案中沒有聲音")
    _update(state="transcribing", total_sec=round(total / RATE, 1))

    transcriber = recording_service.audio_pipeline.transcriber
    guard = STTQualityGuard()
    segmenter = SpeechSegmenter(silence_sec=fresh.silence_threshold_sec,
                                max_chunk_sec=fresh.max_chunk_duration_sec)
    # 每次送入的長度要小於「停頓」設定：一次送太多，多句話會被當成一句（見 SpeechSegmenter.poll）
    block = int(RATE * max(0.1, min(1.0, fresh.silence_threshold_sec / 2)))
    count, pos = 0, 0
    processed_sec = 0.0          # 已處理完的語句結尾（取消時的時長）
    while pos < total and not _cancel.is_set():
        end = min(pos + block, total)
        segmenter.feed(audio[pos:end])
        pos = end
        chunks = segmenter.poll() if pos < total else segmenter.finish()
        for chunk in chunks:
            if _cancel.is_set():
                break
            _wait_while_recording(recording_service)
            if _cancel.is_set():
                break
            chunk_audio, start_ago = chunk
            start_sec = max(0.0, pos / RATE - start_ago)
            processed_sec = start_sec + len(chunk_audio) / RATE
            if guard.is_silent(chunk_audio):
                continue
            t0 = time.time()
            text, confidence, language = transcriber.transcribe(chunk_audio)
            elapsed = time.time() - t0
            if not text or not text.strip():
                continue
            check = guard.check(text, chunk_audio, inference_time_sec=elapsed)
            if not check["passed"]:
                logger.info(f"Quality check failed at {start_sec:.0f}s: {check['issues']}")
                continue
            text = clean_transcript_text(text, continues=getattr(chunk, "forced", False))
            if not text:
                continue
            seg_id = _save_segment(meeting_id, text, start_sec, confidence, language)
            diarization_service.add(meeting_id, seg_id, chunk_audio)
            count += 1
        if not _cancel.is_set():
            processed_sec = pos / RATE
        _update(done_sec=round(processed_sec, 1), segments=count)
    return count, round(processed_sec, 1)


def _wait_while_recording(recording_service):
    """即時錄音優先：錄音期間暫停，停止後繼續"""
    if not recording_service.current_meeting_id:
        return
    _update(state="waiting")
    while recording_service.current_meeting_id and not _cancel.is_set():
        time.sleep(0.5)
    if not _cancel.is_set():      # 取消時不要短暫顯示回「轉錄中」
        _update(state="transcribing")


# ── 資料庫 ──────────────────────────

def _create_meeting(filename: str) -> str:
    session = get_session()
    try:
        meeting = Meeting(
            title=(Path(filename).stem or filename)[:100],
            platform="file",
            channel_name=filename[:100],
            status="processing",
            started_at=datetime.utcnow(),
            shared=False,          # 區網共用：上傳的檔案內容可能是任何東西，預設不分享（主持人可在歷史會議打開）
        )
        session.add(meeting)
        session.commit()
        return meeting.id
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _save_segment(meeting_id, text, start_sec, confidence, language):
    session = get_session()
    try:
        segment = TranscriptSegment(
            meeting_id=meeting_id, speaker_id=SPEAKER_ID, speaker_name=SPEAKER_NAME,
            text=text, timestamp=round(start_sec, 2), confidence=confidence, language=language,
        )
        session.add(segment)
        session.commit()
        return segment.id
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _segment_count(meeting_id) -> int:
    session = get_session()
    try:
        return session.query(TranscriptSegment).filter(TranscriptSegment.meeting_id == meeting_id).count()
    except Exception:
        return 0
    finally:
        session.close()


def _finish(meeting_id, count: int, duration: float, unfinished: bool):
    """會議收尾：沒有任何段落時刪除（不留下空會議），否則標記完成"""
    session = get_session()
    try:
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            return
        if count == 0:
            session.query(TranscriptSegment).filter(TranscriptSegment.meeting_id == meeting_id).delete()
            session.delete(meeting)
        else:
            meeting.status = "completed"
            meeting.duration_sec = round(float(duration), 1)
            if meeting.started_at:
                meeting.stopped_at = meeting.started_at + timedelta(seconds=meeting.duration_sec)
            if unfinished and not (meeting.title or "").endswith(UNFINISHED_SUFFIX):
                meeting.title = (meeting.title or "")[:100 - len(UNFINISHED_SUFFIX)] + UNFINISHED_SUFFIX
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Failed to finish meeting of file transcription")
    finally:
        session.close()
