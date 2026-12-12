"""
會後自動分辨說話者 — 暫存語句、排程分析、寫回逐字稿

- 即時錄音：系統音訊那一軌（對方）轉成逐字稿的每一句，暫存到 backend/data/speech_tmp/<會議 ID>.pcm
  （16 kHz int16；一小時約 115 MB）。麥克風那一軌平常就是「我」，不需要分辨
- 會議室模式（設定 room_diarization，2026-12-13）：麥克風是會議室多人共用時，麥克風那一軌也暫存到
  <會議 ID>.mic.pcm，分析後改成「現場 1」「現場 2」…（與線上對方的「說話者 N」分開）。
  麥克風那一軌原本的名稱（設定「你的名稱」，例如「我」）存在 <會議 ID>.mic.json，只改仍是這個名稱的段落
- 匯入檔案：每一句同樣暫存
- 錄音停止 / 檔案轉完後在背景分析（一次一場），把「系統音訊」「說話者」改成「說話者 1」「說話者 2」…；
  使用者已經改過名字的段落不覆蓋。分析完刪除暫存檔
- 程式在分析完成前被關閉：暫存檔留著，下次啟動時接著分析（resume_leftovers）

暫存檔格式：一句一筆，[段落 ID int64][樣本數 int32][int16 樣本]（little-endian）。
"""

import asyncio
import json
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
ROOM_LABEL = "現場 {}"             # 會議室模式：麥克風那一軌（現場的人）
MIC = "mic"

_active: set = set()               # 正在暫存語句的會議（受 _lock 保護）
_room: set = set()                 # 其中也暫存麥克風那一軌的會議（會議室模式）
_lock = threading.Lock()
_job_lock = threading.Lock()       # 一次只分析一場（分析很吃 CPU）
_tasks: set = set()                # 進行中的分析 task（保留參考，避免被回收）


def store_dir() -> Path:
    # 每次依 config.BACKEND_ROOT 計算：測試把它換成暫存資料夾時，不會碰到使用者真正的資料
    return config.BACKEND_ROOT / "data" / "speech_tmp"


def _path(meeting_id: str, track: str = "") -> Path:
    if not _ID_RE.match(meeting_id or ""):
        raise ValueError("invalid meeting id")
    return store_dir() / (f"{meeting_id}.mic.pcm" if track == MIC else f"{meeting_id}.pcm")


def _name_path(meeting_id: str) -> Path:
    """會議室模式：麥克風那一軌原本的說話者名稱"""
    return _path(meeting_id, MIC).with_suffix(".json")


# ── 暫存語句 ──────────────────────────

def begin(meeting_id: str) -> bool:
    """開始一場會議時呼叫：設定開啟且已安裝分析工具時，之後的語句才會暫存。回傳是否暫存"""
    if not load_settings().auto_diarization:
        return False
    if not diarization.available():
        logger.warning("sherpa-onnx is not installed; speaker diarization is disabled.")
        return False
    room = load_settings().room_diarization
    with _lock:
        _active.add(meeting_id)
        if room:
            _room.add(meeting_id)
    return True


def add(meeting_id: str, segment_id: int, audio: np.ndarray, track: str = "", name: str = "") -> None:
    """暫存一句（段落已寫入資料庫）。track=MIC：麥克風那一軌，只在會議室模式暫存；name 是這句原本的說話者名稱。
    失敗只記錄，不影響轉錄"""
    with _lock:
        if meeting_id not in _active or (track == MIC and meeting_id not in _room):
            return
        try:
            pcm = (np.clip(np.asarray(audio, dtype=np.float32), -1.0, 1.0) * 32767).astype("<i2")
            store_dir().mkdir(parents=True, exist_ok=True)
            if track == MIC and not _name_path(meeting_id).exists():
                _name_path(meeting_id).write_text(json.dumps({"name": name}, ensure_ascii=False), encoding="utf-8")
            with open(_path(meeting_id, track), "ab") as f:
                f.write(_HEADER.pack(int(segment_id), len(pcm)))
                f.write(pcm.tobytes())
        except Exception as e:
            logger.warning(f"Failed to keep speech for speaker diarization: {type(e).__name__}")


def discard(meeting_id: str) -> None:
    """不分析了（會議被刪除、沒有任何段落）：刪除暫存檔"""
    with _lock:
        _active.discard(meeting_id)
        _room.discard(meeting_id)
        if not _ID_RE.match(meeting_id or ""):
            return
        try:
            for p in (_path(meeting_id), _path(meeting_id, MIC), _name_path(meeting_id)):
                p.unlink(missing_ok=True)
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
        _room.discard(meeting_id)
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
    s = load_settings()
    enabled = s.auto_diarization and diarization.available()
    count = 0
    from backend.services import post_transcription
    # <ID>.pcm（系統音訊 / 檔案）與 <ID>.mic.pcm（會議室模式的麥克風）：同一場只排一次
    for meeting_id in sorted({p.name.split(".", 1)[0] for p in folder.glob("*.pcm")}):
        if not _ID_RE.match(meeting_id):
            continue
        if post_transcription.is_pending(meeting_id):
            continue                            # 還在背景轉逐字稿：轉完時才分析（post_transcription._process）
        session = get_session()
        try:
            meeting = session.get(Meeting, meeting_id)
            platform = meeting.platform if meeting and meeting.status == "completed" else None
        finally:
            session.close()
        if platform is None or not enabled:     # 會議已刪除，或已關閉這項功能：不保留任何人的語音
            discard(meeting_id)
            continue
        if not s.room_diarization:              # 已關閉會議室模式：不保留現場的語音
            for p in (_path(meeting_id, MIC), _name_path(meeting_id)):
                p.unlink(missing_ok=True)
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
    reexported = False
    if changed:
        await recording_service.reindex_edited_segments(changed)
        reexported = await _reexport(meeting_id)
    await transcript_api.broadcast_transcript({
        "type": "diarization", "state": "done", "meeting_id": meeting_id, "speakers": speakers,
        "segments": [s.to_dict() for s in changed], "reexported": reexported,
    })


async def _reexport(meeting_id: str) -> bool:
    """停止錄音時自動產生的匯出檔，是在分析完成之前產生的（說話者仍是「系統音訊」「我」）：
    名稱改了就重新匯出。沒有匯出過的會議不主動產生匯出檔。回傳是否重新匯出"""
    from backend.core import export

    def work() -> bool:
        session = get_session()
        try:
            meeting = session.get(Meeting, meeting_id)
            if meeting is None or export.find_export(meeting) is None:
                return False
        finally:
            session.close()
        return export.export_transcript(meeting_id) is not None

    try:
        done = await asyncio.get_running_loop().run_in_executor(None, work)
    except Exception:
        logger.exception("Re-export after speaker diarization failed")
        return False
    if done:
        logger.info("Export updated with diarized speaker names.")
    return done


def _work(meeting_id: str, default_name: str) -> tuple:
    """（背景執行緒）分析並寫回。回傳 (改了名字的段落, 分出的說話者數)
    兩軌分開分析：系統音訊 / 檔案 → 說話者 N；會議室模式的麥克風 → 現場 N"""
    with _job_lock:
        changed, speakers = [], 0
        mic_name = None
        try:
            mic_name = json.loads(_name_path(meeting_id).read_text(encoding="utf-8")).get("name")
        except Exception:
            pass
        for track, name, label in (("", default_name, LABEL), (MIC, mic_name, ROOM_LABEL)):
            c, n = _work_track(meeting_id, track, name, label)
            changed += c
            speakers += n
        _name_path(meeting_id).unlink(missing_ok=True)
        changed.sort(key=lambda s: s.timestamp)
        return changed, speakers


def _work_track(meeting_id: str, track: str, default_name, label: str) -> tuple:
    path = _path(meeting_id, track)
    try:
        if not path.exists():
            return [], 0
        pieces = _read(path)
        labels = diarization.label_pieces(pieces) if pieces else None
        speakers = len(set(labels.values())) if labels else 0
        logger.info(f"Speaker diarization ({'room microphone' if track == MIC else 'remote/file'}): "
                    f"{len(pieces)} segments, {speakers} speaker(s)")
        if speakers < 2 or default_name is None:
            return [], speakers          # 只有一位（或太短無法分析）：維持原本的名稱
        return _apply(meeting_id, default_name, labels, label), speakers
    finally:
        path.unlink(missing_ok=True)


def _apply(meeting_id: str, default_name: str, labels: dict, label: str = LABEL) -> list:
    """寫回說話者名稱：只改仍是預設名稱的段落（使用者已改過的不覆蓋）"""
    session = get_session()
    try:
        changed_ids = []
        for seg_id, n in labels.items():
            # 判斷與寫入在同一句 UPDATE：先讀再寫時，使用者剛好在兩者之間改的名字會被蓋掉
            n = (session.query(TranscriptSegment)
                 .filter(TranscriptSegment.id == seg_id, TranscriptSegment.meeting_id == meeting_id,
                         TranscriptSegment.speaker_name == default_name)
                 .update({TranscriptSegment.speaker_name: label.format(n)}, synchronize_session=False))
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

