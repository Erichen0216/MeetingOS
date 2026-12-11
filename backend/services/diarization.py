"""
會後自動分辨說話者 — 暫存語句、排程分析、寫回逐字稿

- 即時錄音：系統音訊那一軌（對方）轉成逐字稿的每一句，暫存到 backend/data/speech_tmp/<會議 ID>.pcm
  （16 kHz int16；一小時約 115 MB）。麥克風那一軌就是「我」，不需要分辨
- 匯入檔案：每一句同樣暫存
- 錄音停止 / 檔案轉完後在背景分析（一次一場），把「系統音訊」「說話者」改成「說話者 1」「說話者 2」…；
  使用者已經改過名字的段落不覆蓋。分析完刪除暫存檔
- 程式在分析完成前被關閉：暫存檔留著，下次啟動時接著分析（resume_leftovers）

暫存檔格式：一句一筆，[段落 ID int64][樣本數 int32][int16 樣本]（little-endian）。
"""

import asyncio
import logging
import re
import struct
import threading
from pathlib import Path

import numpy as np

import backend.config as config
from backend.config import load_settings
from backend.core import diarization
from backend.db.database import get_session
from backend.db.models import Meeting, TranscriptSegment

logger = logging.getLogger("meetingos.diarization")

_HEADER = struct.Struct("<qi")
_ID_RE = re.compile(r"^[0-9a-fA-F-]{1,64}$")
LIVE_DEFAULT_NAME = "系統音訊"     # local_audio.py 的系統音訊說話者名稱
FILE_DEFAULT_NAME = "說話者"       # file_transcription.SPEAKER_NAME
LABEL = "說話者 {}"

_active: set = set()               # 正在暫存語句的會議（受 _lock 保護）
_lock = threading.Lock()
_job_lock = threading.Lock()       # 一次只分析一場（分析很吃 CPU）
_tasks: set = set()                # 進行中的分析 task（保留參考，避免被回收）


def store_dir() -> Path:
    # 每次依 config.BACKEND_ROOT 計算：測試把它換成暫存資料夾時，不會碰到使用者真正的資料
    return config.BACKEND_ROOT / "data" / "speech_tmp"


def _path(meeting_id: str) -> Path:
    if not _ID_RE.match(meeting_id or ""):
        raise ValueError("invalid meeting id")
    return store_dir() / f"{meeting_id}.pcm"


# ── 暫存語句 ──────────────────────────

def begin(meeting_id: str) -> bool:
    """開始一場會議時呼叫：設定開啟且已安裝分析工具時，之後的語句才會暫存。回傳是否暫存"""
    if not load_settings().auto_diarization:
        return False
    if not diarization.available():
        logger.warning("sherpa-onnx is not installed; speaker diarization is disabled.")
        return False
    with _lock:
        _active.add(meeting_id)
    return True


def add(meeting_id: str, segment_id: int, audio: np.ndarray) -> None:
    """暫存一句（段落已寫入資料庫）。失敗只記錄，不影響轉錄"""
    with _lock:
        if meeting_id not in _active:
            return
        try:
            pcm = (np.clip(np.asarray(audio, dtype=np.float32), -1.0, 1.0) * 32767).astype("<i2")
            store_dir().mkdir(parents=True, exist_ok=True)
            with open(_path(meeting_id), "ab") as f:
                f.write(_HEADER.pack(int(segment_id), len(pcm)))
                f.write(pcm.tobytes())
        except Exception as e:
            logger.warning(f"Failed to keep speech for speaker diarization: {type(e).__name__}")


def discard(meeting_id: str) -> None:
    """不分析了（會議被刪除、沒有任何段落）：刪除暫存檔"""
    with _lock:
        _active.discard(meeting_id)
        if not _ID_RE.match(meeting_id or ""):
            return
        try:
            _path(meeting_id).unlink(missing_ok=True)
        except Exception as e:
            logger.warning(f"Failed to delete kept speech: {type(e).__name__}")


def _read(path: Path) -> list:
    """[(段落 ID, int16 音訊)]；最後一筆不完整（寫到一半被關閉）時略過"""
    data = path.read_bytes()
    pieces, pos = [], 0
    while pos + _HEADER.size <= len(data):
        seg_id, n = _HEADER.unpack_from(data, pos)
        start, end = pos + _HEADER.size, pos + _HEADER.size + 2 * n
        if n < 0 or end > len(data):
            break
        pieces.append((seg_id, np.frombuffer(data, dtype="<i2", count=n, offset=start)))
        pos = end
    return pieces


# ── 分析 ──────────────────────────

def finish(meeting_id: str, default_name: str) -> None:
    """錄音停止 / 檔案轉完：在背景分析這一場（需在事件迴圈中呼叫）"""
    with _lock:
        was_active = meeting_id in _active
        _active.discard(meeting_id)
    if not was_active:
        return
    task = asyncio.get_running_loop().create_task(analyze(meeting_id, default_name))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def resume_leftovers() -> int:
    """啟動時：上次分析完成前程式被關閉留下的暫存檔，接著分析；會議已不存在的刪除。回傳排程的場數"""
    folder = store_dir()
    if not folder.exists():
        return 0
    enabled = load_settings().auto_diarization and diarization.available()
    count = 0
    from backend.services import post_transcription
    for path in folder.glob("*.pcm"):
        meeting_id = path.stem
        if post_transcription.is_pending(meeting_id):
            continue                            # 還在背景轉逐字稿：轉完時才分析（post_transcription._process）
        session = get_session()
        try:
            meeting = session.get(Meeting, meeting_id) if _ID_RE.match(meeting_id) else None
            platform = meeting.platform if meeting and meeting.status == "completed" else None
        finally:
            session.close()
        if platform is None or not enabled:     # 會議已刪除，或已關閉這項功能：不保留對方的語音
            path.unlink(missing_ok=True)
            continue
        with _lock:
            _active.add(meeting_id)
        finish(meeting_id, FILE_DEFAULT_NAME if platform == "file" else LIVE_DEFAULT_NAME)
        count += 1
    if count:
        logger.info(f"Resuming speaker diarization of {count} meeting(s) left from last run.")
    return count


def _in_daemon_thread(fn, *args) -> asyncio.Future:
    """在 daemon 執行緒執行（關閉程式時不必等分析做完；暫存檔留到下次啟動）"""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def settle(result, error):
        if fut.done():
            return
        if error is not None:
            fut.set_exception(error)
        else:
            fut.set_result(result)

    def target():
        try:
            outcome = (fn(*args), None)
        except Exception as e:
            outcome = (None, e)
        try:
            loop.call_soon_threadsafe(settle, *outcome)
        except RuntimeError:          # 分析完成前程式已關閉（事件迴圈已結束）
            pass

    threading.Thread(target=target, daemon=True, name="speaker-diarization").start()
    return fut


async def analyze(meeting_id: str, default_name: str) -> None:
    from backend.api import transcript as transcript_api
    from backend.services import recording as recording_service

    await transcript_api.broadcast_transcript({"type": "diarization", "state": "running", "meeting_id": meeting_id})
    try:
        result = await _in_daemon_thread(_work, meeting_id, default_name)
    except Exception:
        logger.exception("Speaker diarization failed")
        await transcript_api.broadcast_transcript({
            "type": "diarization", "state": "failed", "meeting_id": meeting_id,
            "message": "無法分辨說話者（詳細原因見後端記錄）",
        })
        return
    changed, speakers = result
    if changed:
        await recording_service.reindex_edited_segments(changed)
    await transcript_api.broadcast_transcript({
        "type": "diarization", "state": "done", "meeting_id": meeting_id, "speakers": speakers,
        "segments": [s.to_dict() for s in changed],
    })


def _work(meeting_id: str, default_name: str) -> tuple:
    """（背景執行緒）分析並寫回。回傳 (改了名字的段落, 分出的說話者數)"""
    with _job_lock:
        path = _path(meeting_id)
        try:
            if not path.exists():
                return [], 0
            pieces = _read(path)
            labels = diarization.label_pieces(pieces) if pieces else None
            speakers = len(set(labels.values())) if labels else 0
            logger.info(f"Speaker diarization: {len(pieces)} segments, {speakers} speaker(s)")
            if speakers < 2:
                return [], speakers      # 只有一位（或太短無法分析）：維持原本的名稱
            return _apply(meeting_id, default_name, labels), speakers
        finally:
            path.unlink(missing_ok=True)


def _apply(meeting_id: str, default_name: str, labels: dict) -> list:
    """寫回說話者名稱：只改仍是預設名稱的段落（使用者已改過的不覆蓋）"""
    session = get_session()
    try:
        changed_ids = []
        for seg_id, label in labels.items():
            # 判斷與寫入在同一句 UPDATE：先讀再寫時，使用者剛好在兩者之間改的名字會被蓋掉
            n = (session.query(TranscriptSegment)
                 .filter(TranscriptSegment.id == seg_id, TranscriptSegment.meeting_id == meeting_id,
                         TranscriptSegment.speaker_name == default_name)
                 .update({TranscriptSegment.speaker_name: LABEL.format(label)}, synchronize_session=False))
            if n:
                changed_ids.append(seg_id)
        session.commit()
        changed = []
        if changed_ids:
            changed = (session.query(TranscriptSegment).filter(TranscriptSegment.id.in_(changed_ids))
                       .order_by(TranscriptSegment.timestamp).all())
            for s in changed:
                session.expunge(s)       # 脫離 session，交給背景索引執行緒唯讀使用
        return changed
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

