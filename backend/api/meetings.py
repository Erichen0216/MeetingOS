"""
會議 API — CRUD
"""

from fastapi import APIRouter, HTTPException, Query
from typing import Optional

router = APIRouter(prefix="/api/meetings", tags=["meetings"])

# 這些會在 main.py 中注入
_db_session_factory = None
_meeting_model = None


def init(db_session_factory, meeting_model):
    global _db_session_factory, _meeting_model
    _db_session_factory = db_session_factory
    _meeting_model = meeting_model


@router.get("")
def list_meetings(limit: int = Query(20, ge=1, le=1000), offset: int = Query(0, ge=0, le=1_000_000)):
    """列出所有會議（新到舊）。limit / offset 限定範圍：原本超大數值會讓 SQLite 溢位而回 500"""
    from backend.db.models import Meeting
    from backend.db.database import get_session
    session = get_session()
    try:
        meetings = session.query(Meeting).order_by(Meeting.created_at.desc()).offset(offset).limit(limit).all()
        return {"meetings": [m.to_dict() for m in meetings], "total": session.query(Meeting).count()}
    finally:
        session.close()


@router.get("/{meeting_id}")
def get_meeting(meeting_id: str):
    """取得單一會議"""
    from backend.db.models import Meeting
    from backend.db.database import get_session
    session = get_session()
    try:
        meeting = session.query(Meeting).filter(Meeting.id == meeting_id).first()
        if not meeting:
            raise HTTPException(status_code=404, detail="找不到這場會議")
        return meeting.to_dict()
    finally:
        session.close()


@router.get("/{meeting_id}/transcript")
def get_transcript(meeting_id: str):
    """取得會議轉錄"""
    from backend.db.models import Meeting, TranscriptSegment
    from backend.db.database import get_session
    session = get_session()
    try:
        meeting = session.query(Meeting).filter(Meeting.id == meeting_id).first()
        if not meeting:
            raise HTTPException(status_code=404, detail="找不到這場會議")
        segments = session.query(TranscriptSegment).filter(
            TranscriptSegment.meeting_id == meeting_id
        ).order_by(TranscriptSegment.timestamp).all()
        return {
            "meeting_id": meeting_id,
            "segments": [s.to_dict() for s in segments],
        }
    finally:
        session.close()


@router.post("/{meeting_id}/export")
def export_meeting(meeting_id: str):
    """自動匯出會議：生成 Markdown + JSON"""
    from backend.core.export import export_transcript
    result = export_transcript(meeting_id)
    if not result:
        raise HTTPException(status_code=404, detail="匯出失敗：找不到會議或無轉錄內容")
    return {
        "status": "ok",
        "txt_name": result["txt_name"],
        "json_name": result["json_name"],
        "summary": result["summary"],
        "segment_count": result["segment_count"],
    }


@router.get("/{meeting_id}/download/{filename}")
def download_export(meeting_id: str, filename: str):
    """下載匯出的檔案"""
    from fastapi.responses import FileResponse
    from backend.config import DATA_DIR
    from backend.core.safe_path import safe_child
    # 只允許 transcripts 資料夾內的單一檔名（擋下 ..\..\.env 這類跳出資料夾的路徑）
    file_path = safe_child(DATA_DIR / "transcripts", filename)
    if file_path is None or not file_path.is_file():
        raise HTTPException(status_code=404, detail="檔案不存在")
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="application/octet-stream",
    )
