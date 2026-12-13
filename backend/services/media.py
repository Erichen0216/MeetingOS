"""
會議的錄音檔與錄影（.claude/SPEC-2026-12-13-recording-and-folders.md）

錄音：
- 收音模組送給切句器的每一段 16 kHz 聲音（含系統安靜時補的靜音、扣除暫停）同時寫入會議資料夾的暫存
  （.mic.pcm / .system.pcm，16 kHz int16），時間軸與逐字稿相同
- 停止錄音後在背景：兩軌對齊混音 → 錄音.m4a（AAC）；混音結果先留著（.mix.pcm）給錄影合併，全部完成後刪除

錄影：
- 由主持人畫面的瀏覽器擷取（整個螢幕或某個視窗）與編碼，每幾秒上傳一段，附加到 .錄影-N.part.<mp4|webm>
- 每段錄影記下開始時的會議時間（offset），存在資料夾的 media.json；中途停了再錄就是第 N+1 段
- 停止錄音後：把錄音中 [offset, offset＋長度] 的聲音合進影片（影片不重新編碼），寫出可以拖曳進度條的檔案；
  只有一段時叫「錄影.mp4」，多段時「錄影-1.mp4」「錄影-2.mp4」…。合併失敗時保留原始錄影（「錄影-N（未合併）」）
- 每段錄影旁邊放同名的字幕檔（錄影.srt；core/export.py write_subtitles），重新匯出逐字稿時也會更新
- 程式當機：下次啟動時把留下的暫存補做完（recover）
"""

import asyncio
import json
import logging
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import Optional

import numpy as np

from backend.services import meeting_files

logger = logging.getLogger("meetingos.media")

RATE = 16000
TRACKS = ("mic", "system")
VIDEO_EXTS = ("mp4", "webm")
MAX_CHUNK_BYTES = 64 * 1024 * 1024
_BLOCK = RATE * 10                     # 混音、編碼一次處理 10 秒

_lock = threading.Lock()
_spool: dict = {}                      # 會議 ID → {"folder": Path, "files": {track: 檔案}}
_meta_lock = threading.Lock()
_finalizing: set = set()
_tasks: set = set()


def _pcm(folder: Path, track: str) -> Path:
    return folder / f".{track}.pcm"


def _mix_path(folder: Path) -> Path:
    return folder / ".mix.pcm"


# ── 錄音 ──────────────────────────

def begin(meeting_id: str) -> bool:
    """開始錄音：之後收到的聲音寫進這場會議資料夾的暫存。回傳是否成功。
    資料夾建立失敗（輸出資料夾沒有權限等）只記錄，不影響錄音與逐字稿"""
    try:
        folder = meeting_files.ensure_folder(meeting_id)
    except OSError as e:
        logger.warning(f"Could not create the meeting folder; the audio file will not be kept: {type(e).__name__}")
        return False
    if folder is None:
        return False
    with _lock:
        _spool[meeting_id] = {"folder": folder, "files": {}}
    return True


def set_audio_offset(meeting_id: str, offset: float) -> None:
    """錄音檔第 0 秒對應的會議時間（收音裝置開啟時）"""
    with _lock:
        sp = _spool.get(meeting_id)
    if sp is None:
        return
    with _meta_lock:
        meta = _load_meta(sp["folder"])
        meta["audio_offset"] = round(float(offset), 3)
        _save_meta(sp["folder"], meta)


def on_audio(meeting_id: Optional[str], track: str, audio: np.ndarray) -> None:
    """收音模組的每一段 16 kHz 聲音（收音執行緒呼叫）。失敗只記錄，不影響轉錄"""
    if not meeting_id or track not in TRACKS:
        return
    with _lock:
        sp = _spool.get(meeting_id)
        if sp is None:
            return
        try:
            f = sp["files"].get(track)
            if f is None:
                f = sp["files"][track] = open(_pcm(sp["folder"], track), "ab")
            pcm = (np.clip(np.asarray(audio, dtype=np.float32), -1.0, 1.0) * 32767).astype("<i2")
            f.write(pcm.tobytes())
        except Exception as e:
            logger.warning(f"Failed to keep meeting audio: {type(e).__name__}")


def _close(meeting_id: str) -> Optional[Path]:
    with _lock:
        sp = _spool.pop(meeting_id, None)
    if sp is None:
        return None
    for f in sp["files"].values():
        try:
            f.close()
        except Exception:
            pass
    return sp["folder"]


def discard(meeting_id: str) -> None:
    """不保留（空會議、會議被刪除）：關閉並刪除暫存"""
    folder = _close(meeting_id)
    if folder is None:
        return
    for p in [_pcm(folder, t) for t in TRACKS] + [_mix_path(folder)] + list(folder.glob(".錄影-*.part.*")):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
    meeting_files.delete_generated(folder)       # 資料夾空了就刪掉


def _mix(folder: Path) -> Optional[Path]:
    """兩軌對齊混音（從開頭對齊，短的補靜音）→ .mix.pcm。沒有任何暫存 → None"""
    sources = [p for p in (_pcm(folder, t) for t in TRACKS) if p.is_file() and p.stat().st_size > 0]
    out = _mix_path(folder)
    if not sources:
        return out if out.is_file() else None
    handles = [open(p, "rb") for p in sources]
    try:
        with open(out, "wb") as w:
            while True:
                blocks = [np.frombuffer(h.read(_BLOCK * 2), dtype="<i2") for h in handles]
                n = max(len(b) for b in blocks)
                if n == 0:
                    break
                acc = np.zeros(n, dtype=np.int32)
                for b in blocks:
                    acc[:len(b)] += b
                w.write(np.clip(acc, -32768, 32767).astype("<i2").tobytes())
    finally:
        for h in handles:
            h.close()
    for p in sources:
        p.unlink(missing_ok=True)
    return out


def _encode_audio(mix: Path, dest: Path) -> float:
    """.mix.pcm → AAC（.m4a）。回傳秒數"""
    import av
    tmp = dest.with_name(".錄音.tmp.m4a")
    total = 0
    with av.open(str(tmp), "w", format="mp4") as out, open(mix, "rb") as src:
        stream = out.add_stream("aac", rate=RATE)
        stream.layout = "mono"
        stream.bit_rate = 48000
        pts = 0
        while True:
            data = np.frombuffer(src.read(_BLOCK * 2), dtype="<i2")
            if len(data) == 0:
                break
            frame = av.AudioFrame.from_ndarray(data.reshape(1, -1), format="s16", layout="mono")
            frame.sample_rate = RATE
            frame.pts = pts
            frame.time_base = Fraction(1, RATE)
            pts += len(data)
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
        total = pts
    tmp.replace(dest)
    return total / RATE


# ── 錄影 ──────────────────────────

def _meta_path(folder: Path) -> Path:
    return folder / meeting_files.MEDIA_JSON


def _load_meta(folder: Path) -> dict:
    try:
        return json.loads(_meta_path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"videos": []}


def _save_meta(folder: Path, meta: dict) -> None:
    tmp = folder / ".media.json.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_meta_path(folder))


def _part(folder: Path, n: int, ext: str) -> Path:
    return folder / f".錄影-{n}.part.{ext}"


def video_start(meeting_id: str, ext: str, offset: float) -> dict:
    """開始一段錄影：回傳 {index, offset}。ext：瀏覽器實際使用的格式（mp4 / webm）"""
    if ext not in VIDEO_EXTS:
        raise ValueError("不支援的錄影格式")
    folder = meeting_files.ensure_folder(meeting_id)
    if folder is None:
        raise ValueError("找不到這場會議")
    with _meta_lock:
        meta = _load_meta(folder)
        for v in meta["videos"]:
            if v.get("state") == "recording":
                v["state"] = "ended"          # 上一段沒有正常結束（畫面重新整理等）
        n = max([v["index"] for v in meta["videos"]] or [0]) + 1
        meta["videos"].append({"index": n, "ext": ext, "offset": round(float(offset), 3), "state": "recording",
                               "started_at": time.time()})
        _save_meta(folder, meta)
    _part(folder, n, ext).touch()
    return {"index": n, "offset": round(float(offset), 3)}


def _video(folder: Path, n: int, states=("recording",)) -> Optional[dict]:
    for v in _load_meta(folder)["videos"]:
        if v["index"] == n and v.get("state") in states:
            return v
    return None


def video_chunk(meeting_id: str, n: int, data: bytes) -> int:
    """附加一段錄影資料，回傳目前檔案大小"""
    if len(data) > MAX_CHUNK_BYTES:
        raise ValueError("單次上傳太大")
    folder = meeting_files.ensure_folder(meeting_id)
    if folder is None:
        raise ValueError("找不到這場會議")
    with _meta_lock:
        v = _video(folder, n)
        if v is None:
            raise ValueError("這段錄影沒有在進行中")
        path = _part(folder, n, v["ext"])
        with open(path, "ab") as f:
            f.write(data)
        return path.stat().st_size


def video_end(meeting_id: str, n: int) -> None:
    folder = meeting_files.ensure_folder(meeting_id)
    if folder is None:
        return
    with _meta_lock:
        meta = _load_meta(folder)
        for v in meta["videos"]:
            if v["index"] == n and v.get("state") == "recording":
                v["state"] = "ended"
        _save_meta(folder, meta)


def _mux(part: Path, dest: Path, mix: Optional[Path], offset: float, audio_codec: str) -> float:
    """影片（不重新編碼）＋錄音中 [offset, offset＋影片長度] → dest。回傳影片秒數"""
    import av
    tmp = dest.with_name(f".{dest.stem}.tmp{dest.suffix}")
    with av.open(str(part)) as inp:      # 先掃一次影片長度：聲音只放到影片結束為止
        vin = inp.streams.video[0]
        stamps = [p.pts if p.pts is not None else p.dts for p in inp.demux(vin)
                  if p.pts is not None or p.dts is not None]
        video_len = float((max(stamps) - min(stamps)) * vin.time_base) if stamps else 0.0
        fps_gap = 1 / float(vin.average_rate) if vin.average_rate else 0.1
    audio_samples = int((video_len + fps_gap) * RATE)
    with av.open(str(part)) as inp:
        vin = inp.streams.video[0]
        with av.open(str(tmp), "w", format="mp4" if dest.suffix == ".mp4" else "webm") as out:
            vout = out.add_stream_from_template(vin)
            aout = None
            src = None
            if mix is not None and mix.is_file():
                aout = out.add_stream(audio_codec, rate=48000 if audio_codec == "libopus" else RATE)
                aout.layout = "mono"
                src = open(mix, "rb")
                src.seek(int(max(0.0, offset) * RATE) * 2)
            first = None
            last_t = 0.0
            audio_t = 0.0             # 已送進編碼器的聲音長度（秒，以影片開頭為 0）
            apts = 0
            try:
                for packet in inp.demux(vin):
                    if packet.dts is None and packet.pts is None:
                        continue
                    ts = packet.pts if packet.pts is not None else packet.dts
                    if first is None:
                        first = ts
                    t = float((ts - first) * vin.time_base)
                    # 聲音先送到這個時間點（穿插寫入，檔案才能邊下載邊播放、拖曳進度條）
                    while src is not None and audio_t < t + 1.0 and apts < audio_samples:
                        data = np.frombuffer(src.read(min(RATE, audio_samples - apts) * 2), dtype="<i2")
                        if len(data) == 0:
                            src.close()
                            src = None
                            break
                        frame = av.AudioFrame.from_ndarray(data.reshape(1, -1), format="s16", layout="mono")
                        frame.sample_rate = RATE
                        frame.pts = apts
                        frame.time_base = Fraction(1, RATE)
                        apts += len(data)
                        audio_t += len(data) / RATE
                        for p in aout.encode(frame):
                            out.mux(p)
                    if packet.pts is not None:
                        packet.pts -= first
                    if packet.dts is not None:
                        packet.dts -= first
                    packet.stream = vout
                    out.mux(packet)
                    last_t = max(last_t, t)
                if aout is not None:
                    # 影片之後的聲音不要（影片多長，聲音就多長）
                    for p in aout.encode(None):
                        out.mux(p)
            finally:
                if src is not None:
                    src.close()
    tmp.replace(dest)
    return last_t


def finalize(meeting_id: str) -> dict:
    """（背景執行緒）停止錄音後：錄音.m4a、合併每段錄影、刪除暫存。回傳 {audio, videos}"""
    _close(meeting_id)
    folder = meeting_files.ensure_folder(meeting_id)
    if folder is None:
        return {"audio": None, "videos": []}
    with _lock:
        if meeting_id in _finalizing:
            return {"audio": None, "videos": []}
        _finalizing.add(meeting_id)
    try:
        result = _finalize(folder)
    finally:
        with _lock:
            _finalizing.discard(meeting_id)
    _subtitles(meeting_id)
    return result


def _subtitles(meeting_id: str) -> None:
    """每段錄影旁邊的字幕檔（錄影.srt）。失敗只記錄"""
    from backend.core import export
    try:
        export.write_subtitles(meeting_id)
    except Exception:
        logger.exception("Failed to write subtitle files")


def _finalize(folder: Path) -> dict:
    result = {"audio": None, "videos": []}
    mix = _mix(folder)
    audio = folder / meeting_files.AUDIO
    if mix is not None and mix.stat().st_size > 0:
        try:
            secs = _encode_audio(mix, audio)
            result["audio"] = {"name": audio.name, "duration": round(secs, 2)}
        except Exception:
            logger.exception("Failed to encode meeting audio")
    with _meta_lock:
        meta = _load_meta(folder)
        for v in meta["videos"]:
            if v.get("state") == "recording":
                v["state"] = "ended"          # 之後才到的上傳一律拒絕（video_chunk），不會寫進合併中的檔案
        _save_meta(folder, meta)
        pending = [v for v in meta["videos"] if v.get("state") == "ended"]
        single = len(meta["videos"]) == 1
    for v in pending:
        part = _part(folder, v["index"], v["ext"])
        name = f"錄影.{v['ext']}" if single else f"錄影-{v['index']}.{v['ext']}"
        if not part.is_file() or part.stat().st_size == 0:
            part.unlink(missing_ok=True)
            v.update(state="empty")
            continue
        try:
            # 錄音檔的時間＝會議時間 − audio_offset
            start = max(0.0, v["offset"] - meta.get("audio_offset", 0.0))
            secs = _mux(part, folder / name, mix, start, "aac" if v["ext"] == "mp4" else "libopus")
            part.unlink(missing_ok=True)
            v.update(state="done", file=name, duration=round(secs, 2))
        except Exception:
            logger.exception("Failed to finalize a video")
            keep = folder / f"錄影-{v['index']}（未合併）.{v['ext']}"
            try:
                part.replace(keep)
                v.update(state="raw", file=keep.name)
            except OSError:
                v.update(state="failed")
        result["videos"].append({k: v.get(k) for k in ("index", "file", "offset", "duration", "state")})
    with _meta_lock:
        meta = _load_meta(folder)
        done = {v["index"]: v for v in pending}
        meta["videos"] = [done.get(v["index"], v) for v in meta["videos"]]
        _save_meta(folder, meta)
    if mix is not None:
        mix.unlink(missing_ok=True)
    return result


def media_info(folder: Optional[Path]) -> dict:
    """會議資料夾裡的錄音與錄影（給回放畫面同步用）"""
    if folder is None or not folder.is_dir():
        return {"audio": None, "videos": []}
    audio = folder / meeting_files.AUDIO
    videos = [{"index": v["index"], "file": v["file"], "offset": v.get("offset", 0.0),
               "duration": v.get("duration")}
              for v in _load_meta(folder).get("videos", [])
              if v.get("file") and (folder / v["file"]).is_file()]
    recording = any(v.get("state") == "recording" for v in _load_meta(folder).get("videos", []))
    return {"audio": audio.name if audio.is_file() else None, "videos": videos,
            "audio_offset": _load_meta(folder).get("audio_offset", 0.0),
            "processing": recording or (folder / ".mix.pcm").exists() or any(folder.glob(".*.pcm"))}


def schedule_finalize(meeting_id: str) -> None:
    """停止錄音後在背景處理（需在事件迴圈中呼叫），完成時通知畫面"""
    async def run():
        from backend.api import transcript as transcript_api
        try:
            result = await asyncio.get_running_loop().run_in_executor(None, finalize, meeting_id)
        except Exception:
            logger.exception("Media finalize failed")
            result = {"audio": None, "videos": []}
        await transcript_api.broadcast_transcript({"type": "media", "state": "done", "meeting_id": meeting_id,
                                                   **result})
    task = asyncio.get_running_loop().create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def recover() -> int:
    """啟動時：上次沒有處理完的錄音、錄影暫存補做完。回傳處理的場數"""
    from backend.db.database import get_session
    from backend.db.models import Meeting
    session = get_session()
    try:
        rows = [(m.id, m.folder) for m in session.query(Meeting.id, Meeting.folder).filter(Meeting.folder.isnot(None))]
    finally:
        session.close()
    count = 0
    for mid, folder in rows:
        f = Path(folder)
        if not f.is_dir():
            continue
        if any(f.glob(".*.pcm")) or any(f.glob(".錄影-*.part.*")):
            try:
                _finalize(f)
                _subtitles(mid)
                count += 1
            except Exception:
                logger.exception("Failed to recover meeting media")
    if count:
        logger.info(f"Recovered media of {count} meeting(s) left from last run.")
    return count
