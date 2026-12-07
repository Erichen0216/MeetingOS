"""
檔案管理 API — 錄影/錄音/逐字稿 上傳、列表、下載
存放路徑：
  backend/data/recordings/   (錄影 .webm)
  backend/data/audio/        (錄音 .wav/.webm)
  backend/data/transcripts/  (逐字稿 .txt/.json)
"""

import mimetypes
import os
import logging
from pathlib import Path
from datetime import datetime

from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse

from backend.config import DATA_DIR
from backend.core.safe_path import safe_child

logger = logging.getLogger("meetingos.files")

router = APIRouter(prefix="/api/files", tags=["files"])

RECORDINGS_DIR = DATA_DIR / "recordings"
AUDIO_DIR = DATA_DIR / "audio"
TRANSCRIPTS_DIR = DATA_DIR / "transcripts"
RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
AUDIO_DIR.mkdir(parents=True, exist_ok=True)
TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)

# 允許的副檔名
ALLOWED_VIDEO_EXT = {".webm", ".mp4", ".mkv"}
ALLOWED_AUDIO_EXT = {".wav", ".webm", ".mp3", ".ogg", ".flac", ".m4a", ".aac", ".opus"}
ALLOWED_TRANSCRIPT_EXT = {".txt", ".json"}


_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def _safe_filename(name: str) -> str:
    """清理檔名，移除危險字元"""
    # 保留中文、英數、底線、破折號、點
    import re
    # 控制字元（含 NUL）原本沒有過濾：開檔時丟出 ValueError，上傳回 500
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', name)
    name = name.strip().rstrip(". ")          # Windows 會自動去掉檔名結尾的點與空白
    if name.split(".")[0].upper() in _WIN_RESERVED:
        name = "_" + name                     # CON、NUL 等是 Windows 的裝置名稱
    return name


def _upload_name(filename: str, ext: str) -> str:
    """上傳檔名：使用者指定的名稱（清理後）加上副檔名；沒有指定或只有副檔名時用時間戳。
    只有副檔名（例如「.mp3」）時 pathlib 把整個名稱當成主檔名、沒有副檔名，
    同名加序號後變成 .mp3_1：列表看不到、播放格式也錯"""
    name = _safe_filename(filename) if filename.strip() else ""
    if name and not name.lower().endswith(ext):
        name += ext
    if not name or Path(name).suffix.lower() != ext:
        name = _default_filename(ext)
    return name


def _file_in(base: Path, filename: str) -> Path:
    """下載 / 刪除用：只允許 base 資料夾內的單一檔名，否則 404"""
    path = safe_child(base, filename)
    if path is None:
        raise HTTPException(404, "檔案不存在")
    return path


def _open_unique(base: Path, filename: str):
    """以獨佔模式建立 base/filename；同名已存在時改用 名稱_1、名稱_2…（以原始名稱加序號）。
    回傳 (路徑, 已開啟的檔案)。

    原本用 stem.rstrip(f"_{n}") 去掉上一個序號，但 rstrip 去掉的是「字元」而不是字尾：
    report2020 的結尾 0 會被吃掉，存成 report202_1。
    獨佔建立：兩個同名上傳同時進來也不會互相覆蓋。
    """
    stem, ext = Path(filename).stem, Path(filename).suffix
    counter = 0
    while True:
        dest = base / (filename if counter == 0 else f"{stem}_{counter}{ext}")
        try:
            return dest, dest.open("xb")
        except FileExistsError:
            counter += 1


def _save_unique(base: Path, filename: str, content: bytes) -> Path:
    dest, f = _open_unique(base, filename)
    with f:
        f.write(content)
    return dest


UPLOAD_CHUNK = 1024 * 1024


async def _save_upload(base: Path, filename: str, file: UploadFile) -> tuple:
    """分段寫入上傳檔案，回傳 (路徑, 位元組數)。原本整個檔案先讀進記憶體（長時間錄影可達數 GB）；
    寫到一半失敗時刪除不完整的檔案"""
    dest, f = _open_unique(base, filename)
    size = 0
    try:
        with f:
            while chunk := await file.read(UPLOAD_CHUNK):
                f.write(chunk)
                size += len(chunk)
    except BaseException:
        # 含 asyncio.CancelledError（連線中斷、關閉程式）：它不是 Exception 的子類別，
        # 原本攔不到，不完整的檔案會留在列表中
        dest.unlink(missing_ok=True)
        raise
    return dest, size


def _reject_if_transcribing(file_type: str, filename: str):
    from backend.services import file_transcription
    active = file_transcription.active_file()
    # Windows 檔名不分大小寫：MEETING.WAV 與 meeting.wav 是同一個檔案
    if active and active[0] == file_type and os.path.normcase(active[1]) == os.path.normcase(filename):
        raise HTTPException(409, "這個檔案正在轉成逐字稿，請等它完成或取消後再刪除")


# 系統登錄檔的對應不一定是瀏覽器能播放的類型（Windows 上 .aac 是 audio/vnd.dlna.adts）
_MIME_OVERRIDES = {".m4a": "audio/mp4", ".aac": "audio/aac", ".opus": "audio/ogg"}


def _media_type(path: Path, fallback: str) -> str:
    """依副檔名決定播放用的 MIME（原本錄影一律 video/webm、錄音一律 audio/wav，mp4 / mp3 等會被誤判）"""
    return _MIME_OVERRIDES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or fallback


def _default_filename(ext: str) -> str:
    """產生預設檔名（時間戳）"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{ts}{ext}"


@router.post("/upload/video")
async def upload_video(
    file: UploadFile = File(...),
    filename: str = Form(default=""),
):
    """上傳錄影檔案"""
    ext = Path(file.filename or ".webm").suffix.lower()
    if ext not in ALLOWED_VIDEO_EXT:
        raise HTTPException(400, f"不支援的格式：{ext}")

    # 決定檔名
    safe_name = _upload_name(filename, ext)

    # 儲存（同名時加序號，不覆蓋）
    dest, size = await _save_upload(RECORDINGS_DIR, safe_name, file)
    size_mb = size / (1024 * 1024)
    logger.info(f"Video saved: {dest.name} ({size_mb:.1f} MB)")

    return {
        "status": "ok",
        "filename": dest.name,
        "size_bytes": size,
        "path": f"/api/files/video/{dest.name}",
    }


@router.post("/upload/audio")
async def upload_audio(
    file: UploadFile = File(...),
    filename: str = Form(default=""),
):
    """上傳錄音檔案"""
    ext = Path(file.filename or ".wav").suffix.lower()
    if ext not in ALLOWED_AUDIO_EXT:
        raise HTTPException(400, f"不支援的格式：{ext}")

    safe_name = _upload_name(filename, ext)

    dest, size = await _save_upload(AUDIO_DIR, safe_name, file)
    size_mb = size / (1024 * 1024)
    logger.info(f"Audio saved: {dest.name} ({size_mb:.1f} MB)")

    return {
        "status": "ok",
        "filename": dest.name,
        "size_bytes": size,
        "path": f"/api/files/audio/{dest.name}",
    }


@router.get("/list")
async def list_files():
    """列出所有已儲存的錄影和錄音檔案"""
    videos = []
    for f in sorted(RECORDINGS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if f.is_file() and f.suffix.lower() in ALLOWED_VIDEO_EXT:
            stat = f.stat()
            videos.append({
                "name": f.name,
                "size_bytes": stat.st_size,
                "size_display": _format_size(stat.st_size),
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                "url": f"/api/files/video/{f.name}",
                "type": "video",
            })

    audios = []
    for f in sorted(AUDIO_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if f.is_file() and f.suffix.lower() in ALLOWED_AUDIO_EXT:
            stat = f.stat()
            audios.append({
                "name": f.name,
                "size_bytes": stat.st_size,
                "size_display": _format_size(stat.st_size),
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                "url": f"/api/files/audio/{f.name}",
                "type": "audio",
            })

    transcripts = []
    for f in sorted(TRANSCRIPTS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if f.is_file() and f.suffix.lower() in ALLOWED_TRANSCRIPT_EXT:
            stat = f.stat()
            transcripts.append({
                "name": f.name,
                "size_bytes": stat.st_size,
                "size_display": _format_size(stat.st_size),
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                "url": f"/api/files/transcript/{f.name}",
                "type": "transcript",
            })

    return {"videos": videos, "audios": audios, "transcripts": transcripts}


@router.get("/video/{filename}")
async def get_video(filename: str):
    """下載/串流錄影檔案"""
    path = _file_in(RECORDINGS_DIR, filename)
    if not path.exists() or not path.is_file():
        raise HTTPException(404, "檔案不存在")
    return FileResponse(path, media_type=_media_type(path, "video/webm"), filename=path.name)


@router.get("/audio/{filename}")
async def get_audio(filename: str):
    """下載/串流錄音檔案"""
    path = _file_in(AUDIO_DIR, filename)
    if not path.exists() or not path.is_file():
        raise HTTPException(404, "檔案不存在")
    return FileResponse(path, media_type=_media_type(path, "audio/wav"), filename=path.name)


@router.delete("/video/{filename}")
async def delete_video(filename: str):
    """刪除錄影檔案"""
    _reject_if_transcribing("video", filename)
    path = _file_in(RECORDINGS_DIR, filename)
    if not path.is_file():
        raise HTTPException(404, "檔案不存在")
    path.unlink()
    logger.info(f"Video deleted: {filename}")
    return {"status": "ok", "deleted": filename}


@router.delete("/audio/{filename}")
async def delete_audio(filename: str):
    """刪除錄音檔案"""
    _reject_if_transcribing("audio", filename)
    path = _file_in(AUDIO_DIR, filename)
    if not path.is_file():
        raise HTTPException(404, "檔案不存在")
    path.unlink()
    logger.info(f"Audio deleted: {filename}")
    return {"status": "ok", "deleted": filename}


@router.get("/transcript/{filename}")
async def get_transcript(filename: str):
    """下載/檢視逐字稿"""
    path = _file_in(TRANSCRIPTS_DIR, filename)
    if not path.exists() or not path.is_file():
        raise HTTPException(404, "檔案不存在")
    media = "application/json" if path.suffix == ".json" else "text/plain; charset=utf-8"
    return FileResponse(path, media_type=media, filename=path.name)


@router.delete("/transcript/{filename}")
async def delete_transcript(filename: str):
    """刪除逐字稿"""
    path = _file_in(TRANSCRIPTS_DIR, filename)
    if not path.is_file():
        raise HTTPException(404, "檔案不存在")
    path.unlink()
    logger.info(f"Transcript deleted: {filename}")
    return {"status": "ok", "deleted": filename}


def _format_size(size_bytes: int) -> str:
    """人類可讀的檔案大小"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.1f} GB"
