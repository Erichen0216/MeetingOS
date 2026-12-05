"""
檔案轉逐字稿 API（邏輯在 backend/services/file_transcription.py）

POST   /api/file-transcription   {"type": "audio" | "video", "filename": "..."}  開始轉錄「📁 檔案」中的檔案
GET    /api/file-transcription   目前狀態（state: idle / loading / decoding / transcribing / waiting / done / canceled / error）
DELETE /api/file-transcription   取消
"""

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.api import files as files_api
from backend.services import file_transcription as service

router = APIRouter(prefix="/api/file-transcription", tags=["file-transcription"])

_DIRS = {"audio": (files_api.AUDIO_DIR, files_api.ALLOWED_AUDIO_EXT),
         "video": (files_api.RECORDINGS_DIR, files_api.ALLOWED_VIDEO_EXT)}


class StartBody(BaseModel):
    type: Literal["audio", "video"]
    filename: str = Field(min_length=1, max_length=255)


@router.post("")
async def start_transcription(body: StartBody):
    base, allowed = _DIRS[body.type]
    path = files_api._file_in(base, body.filename)
    if not path.is_file() or path.suffix.lower() not in allowed:
        raise HTTPException(404, "檔案不存在")
    try:
        return await service.start(path, body.type)
    except service.JobError as e:
        raise HTTPException(e.status_code, e.message)


@router.get("")
async def get_status():
    return service.status()


@router.delete("")
async def cancel_transcription():
    if not service.cancel():
        raise HTTPException(409, "目前沒有正在轉錄的檔案")
    return service.status()
