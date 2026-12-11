"""
停止錄音後在背景轉逐字稿（會後轉錄）

兩種情況會用到：
- 關閉「即時字幕」：開會期間只把切好的語句存到硬碟，不轉錄（不佔 CPU、不載入語音模型），
  停止錄音後才轉。給跑不動即時轉錄的電腦用（實測低階 4 核心文書電腦同時開視訊會議，
  即時轉錄跟不上、會議畫面也會卡）
- 開著「即時字幕」但電腦跟不上：停止時還有很多句沒轉完，原本等 60 秒就丟掉，
  改為存下來在這裡接著轉（AudioPipeline.stop 回傳剩下的語句）

規則：
- 一次轉一場，依停止的先後順序
- 錄音期間暫停（不和會議搶 CPU），停止錄音後自動繼續
- 轉完才把會議標記為完成，接著分辨說話者；一句都沒轉出文字時不留下空會議
- 程式在轉完前被關閉：暫存檔留著，下次啟動時從上次轉到的地方接著轉（resume_leftovers）
- 會議被刪除：放棄這場，刪除暫存檔

暫存檔：backend/data/audio_spool/<會議 ID>.spool，一句一筆
  [說明長度 uint32][說明 JSON（說話者、會議時間、是否沒說完）][樣本數 uint32][int16 樣本]（little-endian）
  一小時的語音約 115 MB；轉完即刪除。<會議 ID>.pos 記錄已轉完的筆數。
"""

import asyncio
import json
import logging
import os
import re
import struct
import threading
from pathlib import Path
from typing import Iterator, Optional

import numpy as np

import backend.config as config
from backend.config import load_settings
from backend.db.database import get_session
from backend.db.models import Meeting, TranscriptSegment

logger = logging.getLogger("meetingos.post_transcription")

RATE = 16000
_U32 = struct.Struct("<I")
_ID_RE = re.compile(r"^[0-9a-fA-F-]{1,64}$")
_MAX_META = 4096                       # 說明 JSON 的長度上限（檔案損毀時不會讀進一大塊）

_write_lock = threading.Lock()
_queue: list = []                      # 等著轉的會議（依停止順序；只在事件迴圈存取）
_dropped: set = set()                  # 轉到一半被刪除的會議
_echo_seeds: dict = {}                 # 會議 → 停止時即時轉錄的回音過濾狀態（接著轉時延續）
_runner: Optional[asyncio.Task] = None
_stopping = False
_status: dict = {"state": "idle"}


# ── 暫存檔 ──────────────────────────

def spool_dir() -> Path:
    # 每次依 config.BACKEND_ROOT 計算：測試把它換成暫存資料夾時，不會碰到使用者真正的資料
    return config.BACKEND_ROOT / "data" / "audio_spool"


def _valid(meeting_id) -> bool:
    return bool(_ID_RE.match(meeting_id or ""))


def _spool_path(meeting_id: str) -> Path:
    if not _valid(meeting_id):
        raise ValueError("invalid meeting id")
    return spool_dir() / f"{meeting_id}.spool"


def _pos_path(meeting_id: str) -> Path:
    return _spool_path(meeting_id).with_suffix(".pos")


def append(meeting_id: str, item) -> None:
    """存一句：item = (音訊 float32, speaker_id, 說話者名稱, 會議時間秒, 是否沒說完)"""
    audio, speaker_id, speaker_name, timestamp, *rest = item
    meta = json.dumps({"speaker_id": str(speaker_id), "speaker_name": str(speaker_name),
                       "timestamp": float(timestamp), "continues": bool(rest and rest[0])},
                      ensure_ascii=False).encode("utf-8")
    pcm = (np.clip(np.asarray(audio, dtype=np.float32), -1.0, 1.0) * 32767).astype("<i2")
    with _write_lock:
        spool_dir().mkdir(parents=True, exist_ok=True)
        with open(_spool_path(meeting_id), "ab") as f:
            f.write(_U32.pack(len(meta)) + meta + _U32.pack(len(pcm)))
            f.write(pcm.tobytes())


def writer(meeting_id: str):
    """給 AudioPipeline.start(spool=...)：開會期間說完的每一句存到這場的暫存檔"""
    _spool_path(meeting_id)            # 會議 ID 不合法時立即報錯，不要等到第一句
    return lambda item: append(meeting_id, item)


def add_items(meeting_id: str, items: list) -> None:
    for item in items:
        append(meeting_id, item)


def _walk(path: Path, skip: int = 0, with_audio: bool = True) -> Iterator[tuple]:
    """逐筆讀出 (序號, 說明, 樣本數, int16 音訊或 None)；前 skip 筆（已轉完）不讀音訊。
    最後一筆不完整（寫到一半被關閉）或檔案損毀時停止"""
    size = path.stat().st_size
    with open(path, "rb") as f:
        index = 0
        while True:
            head = f.read(_U32.size)
            if len(head) < _U32.size:
                return
            (meta_len,) = _U32.unpack(head)
            if meta_len > _MAX_META:
                logger.warning("Spool file is damaged; the rest of it is skipped.")
                return
            meta_raw = f.read(meta_len)
            count_raw = f.read(_U32.size)
            if len(meta_raw) < meta_len or len(count_raw) < _U32.size:
                return
            (n,) = _U32.unpack(count_raw)
            if f.tell() + 2 * n > size:
                return
            try:
                meta = json.loads(meta_raw.decode("utf-8"))
            except ValueError:
                logger.warning("Spool file is damaged; the rest of it is skipped.")
                return
            if index < skip or not with_audio:
                f.seek(2 * n, os.SEEK_CUR)
                pcm = None
            else:
                pcm = np.frombuffer(f.read(2 * n), dtype="<i2")
            yield index, meta, n, pcm
            index += 1


def _iter_records(path: Path, skip: int = 0) -> Iterator[tuple]:
    """逐筆讀出還沒轉的 (序號, item)，item 與 AudioPipeline 佇列中的語句相同"""
    for index, meta, _, pcm in _walk(path, skip):
        if pcm is None:
            continue
        audio = pcm.astype(np.float32) / 32768.0
        yield index, (audio, meta["speaker_id"], meta["speaker_name"],
                      float(meta["timestamp"]), bool(meta.get("continues")))


def _scan(path: Path) -> tuple:
    """(完整的筆數, 最後一句結束的會議時間秒)；只讀說明，不讀音訊"""
    count, end = 0, 0.0
    try:
        for _, meta, n, _ in _walk(path, with_audio=False):
            count += 1
            end = max(end, float(meta.get("timestamp", 0.0)) + n / RATE)
    except Exception as e:
        logger.warning(f"Failed to read spool file: {type(e).__name__}")
    return count, end


def _read_pos(meeting_id: str) -> int:
    try:
        return max(0, int(_pos_path(meeting_id).read_text(encoding="ascii").strip()))
    except (OSError, ValueError):
        return 0


def _write_pos(meeting_id: str, done: int) -> None:
    path = _pos_path(meeting_id)
    tmp = path.with_suffix(".pos.tmp")
    tmp.write_text(str(done), encoding="ascii")
    os.replace(tmp, path)              # 整個換掉：寫到一半被關閉時不會留下壞掉的數字


def _delete_files(meeting_id: str) -> None:
    if not _valid(meeting_id):
        return
    for path in (_spool_path(meeting_id), _pos_path(meeting_id), _pos_path(meeting_id).with_suffix(".pos.tmp")):
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"Failed to delete spool file: {type(e).__name__}")


def has_spool(meeting_id: str) -> bool:
    return _valid(meeting_id) and _spool_path(meeting_id).exists()


def remaining(meeting_id: str) -> int:
    """還沒轉的句數（沒有暫存檔為 0）"""
    if not has_spool(meeting_id):
        return 0
    count, _ = _scan(_spool_path(meeting_id))
    return max(0, count - _read_pos(meeting_id))


def spool_end(meeting_id: str) -> float:
    """暫存的最後一句結束的會議時間（當機後估計會議時長）"""
    if not has_spool(meeting_id):
        return 0.0
    return _scan(_spool_path(meeting_id))[1]


# ── 狀態 ──────────────────────────

def status() -> dict:
    return dict(_status, queued=len(_queue))


def is_pending(meeting_id: str) -> bool:
    return meeting_id in _queue


def _set_status(**kw) -> None:
    global _status
    _status = kw


async def _broadcast(state: str, meeting_id: str, **extra) -> None:
    from backend.api import transcript as transcript_api
    await transcript_api.broadcast_transcript({"type": "post_transcription", "state": state,
                                               "meeting_id": meeting_id, **extra})


# ── 排程 ──────────────────────────

def schedule(meeting_id: str, echo_seed=None) -> None:
    """排入背景轉錄（需在事件迴圈中呼叫）。echo_seed：停止時即時轉錄的回音過濾狀態"""
    global _runner, _stopping
    _stopping = False
    if echo_seed is not None:
        _echo_seeds[meeting_id] = echo_seed
    if meeting_id not in _queue:
        _queue.append(meeting_id)
    if _runner is None or _runner.done():
        _runner = asyncio.get_running_loop().create_task(_run())


def discard(meeting_id: str) -> None:
    """會議被刪除：不轉了。正在轉的那一場，由背景轉錄在目前這一句轉完後刪除暫存檔"""
    _echo_seeds.pop(meeting_id, None)
    if _status.get("meeting_id") == meeting_id and _status.get("state") in ("running", "waiting", "loading"):
        _dropped.add(meeting_id)
    else:
        _delete_files(meeting_id)
    if meeting_id in _queue:
        _queue.remove(meeting_id)


def shutdown() -> None:
    """關閉程式：目前這一句轉完後停止；暫存檔留到下次啟動"""
    global _stopping
    _stopping = True


def resume_leftovers() -> int:
    """啟動時：上次沒轉完的會議接著轉；會議已不存在的刪除暫存檔。回傳排程的場數。
    需在事件迴圈中、init_pipeline 之後呼叫"""
    from backend.services import diarization as diarization_service
    folder = spool_dir()
    if not folder.exists():
        return 0
    count = 0
    for path in sorted(folder.glob("*.spool"), key=lambda p: p.stat().st_mtime):
        meeting_id = path.stem
        if not _valid(meeting_id):
            continue
        session = get_session()
        try:
            exists = session.get(Meeting, meeting_id) is not None
        finally:
            session.close()
        if not exists:
            _delete_files(meeting_id)
            continue
        diarization_service.begin(meeting_id)    # 接著轉出的語句繼續暫存，轉完再分辨說話者
        schedule(meeting_id)
        count += 1
    if count:
        logger.info(f"Resuming transcription of {count} meeting(s) left from last run.")
    return count


# ── 執行 ──────────────────────────

async def _run() -> None:
    while _queue and not _stopping:
        meeting_id = _queue[0]
        try:
            await _process(meeting_id)
        except Exception:
            logger.exception("Transcription after the meeting failed")
            _set_status(state="idle")
            await _broadcast("failed", meeting_id,
                             message="背景轉逐字稿失敗；還沒轉的語音保留著，下次開啟程式時會再試")
        finally:
            if meeting_id in _queue:
                _queue.remove(meeting_id)
            _dropped.discard(meeting_id)
    _set_status(state="idle")


async def _wait_while_recording(meeting_id: str, done: int, total: int) -> None:
    """錄音優先：錄音期間暫停（不和會議搶 CPU），停止後繼續"""
    from backend.services import recording as recording_service
    if not recording_service.current_meeting_id:
        return
    _set_status(state="waiting", meeting_id=meeting_id, done=done, total=total)
    await _broadcast("waiting", meeting_id, done=done, total=total)
    while recording_service.current_meeting_id and meeting_id not in _dropped and not _stopping:
        await asyncio.sleep(0.5)
    _set_status(state="running", meeting_id=meeting_id, done=done, total=total)


async def _process(meeting_id: str) -> None:
    from backend.core.audio_pipeline import AudioPipeline
    from backend.services import diarization as diarization_service
    from backend.services import recording as recording_service

    loop = asyncio.get_running_loop()
    path = _spool_path(meeting_id)
    total = (await loop.run_in_executor(None, _scan, path))[0] if path.exists() else 0
    done = min(_read_pos(meeting_id), total)
    _set_status(state="loading", meeting_id=meeting_id, done=done, total=total)

    if done < total:
        await _wait_while_recording(meeting_id, done, total)
        if meeting_id in _dropped or _stopping:
            _cleanup_dropped(meeting_id)
            return
        _set_status(state="loading", meeting_id=meeting_id, done=done, total=total)
        await _broadcast("running", meeting_id, done=done, total=total)
        try:
            await loop.run_in_executor(None, recording_service.prepare_transcriber, load_settings())
        except Exception as e:
            logger.error(f"Failed to load Whisper model for transcription after the meeting: {e}")
            _set_status(state="idle")
            await _broadcast("failed", meeting_id,
                             message="語音模型載入失敗，還沒轉的語音保留著，下次開啟程式時會再試")
            return

        current = {"index": done}

        async def save(result):
            if meeting_id in _dropped:            # 轉錄期間會議被刪除：不寫回
                return
            # 進度與寫入資料庫在同一步完成（兩者之間沒有 await）：關閉程式時若停在之後的廣播，
            # 下次啟動不會把已寫入的這句再轉一次
            _write_pos(meeting_id, current["index"] + 1)
            await recording_service.save_transcript(meeting_id, result, after_meeting=True)

        pipeline = AudioPipeline(load_settings(), on_transcript=save,
                                 transcriber=recording_service.audio_pipeline.transcriber)
        seed = _echo_seeds.pop(meeting_id, None)
        if seed is not None:
            pipeline.echo_filter = seed
        _set_status(state="running", meeting_id=meeting_id, done=done, total=total)

        records = _iter_records(path, skip=done)
        try:
            for index, item in records:
                await _wait_while_recording(meeting_id, done, total)
                if meeting_id in _dropped or _stopping:
                    break
                current["index"] = index
                await pipeline.transcribe_item(item)
                done = index + 1
                _write_pos(meeting_id, done)
                _set_status(state="running", meeting_id=meeting_id, done=done, total=total)
                await _broadcast("running", meeting_id, done=done, total=total)
        finally:
            records.close()                # 關閉檔案，Windows 才刪得掉
        if meeting_id in _dropped or _stopping:
            _cleanup_dropped(meeting_id)
            return

    _set_status(state="finishing", meeting_id=meeting_id, done=done, total=total)
    segments = await loop.run_in_executor(None, _finalize, meeting_id)
    _delete_files(meeting_id)
    if not segments:                       # 會議已不存在，或一句都沒轉出文字（會議已刪除）
        diarization_service.discard(meeting_id)
    else:
        diarization_service.finish(meeting_id, diarization_service.LIVE_DEFAULT_NAME)
    _set_status(state="idle")
    logger.info(f"Transcription after the meeting finished: {segments or 0} segment(s)")
    await _broadcast("done", meeting_id, segments=segments or 0, total=total)


def _cleanup_dropped(meeting_id: str) -> None:
    if meeting_id in _dropped:
        _delete_files(meeting_id)
    _set_status(state="idle")


def _finalize(meeting_id: str) -> Optional[int]:
    """轉完：有段落 → 標記完成；一段都沒有 → 刪除會議（不留下空會議）。回傳段落數，會議不存在為 None"""
    session = get_session()
    try:
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            return None
        count = session.query(TranscriptSegment).filter(TranscriptSegment.meeting_id == meeting_id).count()
        if count == 0:
            session.delete(meeting)
        else:
            meeting.status = "completed"
        session.commit()
        return count
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
