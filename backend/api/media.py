"""
錄影、錄音檔、會議資料夾 API（只限主持人；共用入口的守門層也不放行）

規格：.claude/SPEC-2026-12-13-recording-and-folders.md
- 錄影：主持人畫面的瀏覽器擷取螢幕或視窗並編碼，每幾秒上傳一段（services/media.py）
- 回放：列出會議資料夾的檔案、錄音與錄影（含同步用的 offset），以及播放／下載檔案（支援拖曳進度條）
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend.api.auth import require_host
from backend.services import media, meeting_files

router = APIRouter(tags=["media"])

_MEDIA_TYPES = {".mp4": "video/mp4", ".webm": "video/webm", ".m4a": "audio/mp4", ".txt": "text/plain; charset=utf-8",
                ".json": "application/json", ".csv": "text/csv; charset=utf-8"}


def _meeting(meeting_id: str):
    from backend.db.database import get_session
    from backend.db.models import Meeting
    session = get_session()
    try:
        m = session.get(Meeting, meeting_id)
        if m is None:
            raise HTTPException(status_code=404, detail="找不到這場會議")
        session.expunge(m)
        return m
    finally:
        session.close()


# ── 錄影（錄音中）──────────────────────────

class VideoStart(BaseModel):
    ext: str = Field(max_length=8)


@router.post("/api/local-recording/video/start")
async def video_start(body: VideoStart, request: Request):
    """開始一段錄影：記下這時的會議時間（offset），回放時用來對齊逐字稿"""
    require_host(request)
    from backend.services import recording
    mid = recording.current_meeting_id
    if not mid or recording.recording_state() == "idle" or recording.audio_pipeline is None:
        raise HTTPException(status_code=409, detail="請先開始錄音，再開始錄影")
    try:
        info = await run_in_threadpool(media.video_start, mid, body.ext, recording.audio_pipeline.elapsed())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"meeting_id": mid, **info}


@router.post("/api/meetings/{meeting_id}/video/{index}/chunk")
async def video_chunk(meeting_id: str, index: int, request: Request):
    require_host(request)
    size = int(request.headers.get("content-length") or 0)
    if size > media.MAX_CHUNK_BYTES:
        raise HTTPException(status_code=413, detail="單次上傳太大")
    data = await request.body()
    try:
        total = await run_in_threadpool(media.video_chunk, meeting_id, index, data)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "size": total}


@router.post("/api/meetings/{meeting_id}/video/{index}/end")
async def video_end(meeting_id: str, index: int, request: Request):
    require_host(request)
    await run_in_threadpool(media.video_end, meeting_id, index)
    return {"ok": True}


# ── 會議資料夾 ──────────────────────────

@router.get("/api/meetings/{meeting_id}/media")
async def get_media(meeting_id: str, request: Request):
    """會議資料夾的檔案、錄音、錄影（回放畫面同步用）"""
    require_host(request)
    m = await run_in_threadpool(_meeting, meeting_id)
    folder = meeting_files.get_folder(m)
    info = await run_in_threadpool(media.media_info, folder)
    files = await run_in_threadpool(meeting_files.list_files, folder)
    return {"folder": str(folder) if folder else None, "files": files, **info}


@router.get("/api/meetings/{meeting_id}/files/{name}")
async def get_file(meeting_id: str, name: str, request: Request, download: bool = False):
    """播放／下載會議資料夾裡的檔案（支援 Range：影片可以拖曳進度條）"""
    require_host(request)
    m = await run_in_threadpool(_meeting, meeting_id)
    path = meeting_files.file_in(meeting_files.get_folder(m), name)
    if path is None:
        raise HTTPException(status_code=404, detail="檔案不存在")
    media_type = _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    if download:
        return FileResponse(path, media_type="application/octet-stream", filename=path.name)
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-cache"})


@router.post("/api/meetings/{meeting_id}/open-folder")
async def open_meeting_folder(meeting_id: str, request: Request):
    """在檔案總管開啟這場會議的資料夾（主持人電腦）"""
    require_host(request)
    await run_in_threadpool(_meeting, meeting_id)
    folder = await run_in_threadpool(meeting_files.ensure_folder, meeting_id)
    if folder is None or not await run_in_threadpool(meeting_files.open_in_explorer, folder):
        raise HTTPException(status_code=500, detail="無法開啟資料夾")
    return {"ok": True, "folder": str(folder)}


@router.post("/api/meeting-folders/open")
async def open_output_root(request: Request):
    """在檔案總管開啟會議輸出資料夾"""
    require_host(request)
    root = meeting_files.output_root()
    if not await run_in_threadpool(meeting_files.open_in_explorer, root):
        raise HTTPException(status_code=500, detail="無法開啟資料夾")
    return {"ok": True, "folder": str(root)}
