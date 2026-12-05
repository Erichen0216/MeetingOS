"""
檔案管理 API — 錄影/錄音/逐字稿 上傳、列表、下載
存放路徑：
  backend/data/recordings/   (錄影 .webm)
  backend/data/audio/        (錄音 .wav/.webm)
  backend/data/transcripts/  (逐字稿 .txt/.json)
"""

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
ALLOWED_AUDIO_EXT = {".wav", ".webm", ".mp3", ".ogg", ".flac"}
ALLOWED_TRANSCRIPT_EXT = {".txt", ".json"}


def _safe_filename(name: str) -> str:
    """清理檔名，移除危險字元"""
    # 保留中文、英數、底線、破折號、點
    import re
    name = re.sub(r'[<>:"/\\|?*]', '_', name)
    return name.strip()


def _file_in(base: Path, filename: str) -> Path:
    """下載 / 刪除用：只允許 base 資料夾內的單一檔名，否則 404"""
    path = safe_child(base, filename)
    if path is None:
        raise HTTPException(404, "檔案不存在")
    return path


def _save_unique(base: Path, filename: str, content: bytes) -> Path:
    """存成 base/filename；同名已存在時改用 名稱_1、名稱_2…（以原始名稱加序號）。

    原本用 stem.rstrip(f"_{n}") 去掉上一個序號，但 rstrip 去掉的是「字元」而不是字尾：
    report2020 的結尾 0 會被吃掉，存成 report202_1。
    以獨佔模式建立檔案，兩個同名上傳同時進來也不會互相覆蓋。
    """
    stem, ext = Path(filename).stem, Path(filename).suffix
    counter = 0
    while True:
        dest = base / (filename if counter == 0 else f"{stem}_{counter}{ext}")
        try:
            with dest.open("xb") as f:
                f.write(content)
            return dest
        except FileExistsError:
            counter += 1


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
    if filename.strip():
        safe_name = _safe_filename(filename.strip())
        if not safe_name.endswith(ext):
            safe_name += ext
    else:
        safe_name = _default_filename(ext)

    # 儲存（同名時加序號，不覆蓋）
    content = await file.read()
    dest = _save_unique(RECORDINGS_DIR, safe_name, content)
    size_mb = len(content) / (1024 * 1024)
    logger.info(f"Video saved: {dest.name} ({size_mb:.1f} MB)")

    return {
        "status": "ok",
        "filename": dest.name,
        "size_bytes": len(content),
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

    if filename.strip():
        safe_name = _safe_filename(filename.strip())
        if not safe_name.endswith(ext):
            safe_name += ext
    else:
        safe_name = _default_filename(ext)

    content = await file.read()
    dest = _save_unique(AUDIO_DIR, safe_name, content)
    size_mb = len(content) / (1024 * 1024)
    logger.info(f"Audio saved: {dest.name} ({size_mb:.1f} MB)")

    return {
        "status": "ok",
        "filename": dest.name,
        "size_bytes": len(content),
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
    return FileResponse(path, media_type="video/webm", filename=path.name)


@router.get("/audio/{filename}")
async def get_audio(filename: str):
    """下載/串流錄音檔案"""
    path = _file_in(AUDIO_DIR, filename)
    if not path.exists() or not path.is_file():
        raise HTTPException(404, "檔案不存在")
    return FileResponse(path, media_type="audio/wav", filename=path.name)


@router.delete("/video/{filename}")
async def delete_video(filename: str):
    """刪除錄影檔案"""
    path = _file_in(RECORDINGS_DIR, filename)
    if not path.is_file():
        raise HTTPException(404, "檔案不存在")
    path.unlink()
    logger.info(f"Video deleted: {filename}")
    return {"status": "ok", "deleted": filename}


@router.delete("/audio/{filename}")
async def delete_audio(filename: str):
    """刪除錄音檔案"""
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
