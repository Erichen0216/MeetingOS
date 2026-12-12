"""
會議 API — CRUD
"""

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from typing import Optional

from backend.services import sharing

logger = logging.getLogger("meetingos.meetings")

router = APIRouter(prefix="/api/meetings", tags=["meetings"])

# 這些會在 main.py 中注入
_db_session_factory = None
_meeting_model = None


def init(db_session_factory, meeting_model):
    global _db_session_factory, _meeting_model
    _db_session_factory = db_session_factory
    _meeting_model = meeting_model


@router.get("")
def list_meetings(request: Request, limit: int = Query(20, ge=1, le=1000),
                  offset: int = Query(0, ge=0, le=1_000_000)):
    """列出所有會議（新到舊）。limit / offset 限定範圍：原本超大數值會讓 SQLite 溢位而回 500。
    檢視者（區網共用）只列出分享的會議"""
    from backend.db.models import Meeting
    from backend.db.database import get_session
    session = get_session()
    try:
        query = session.query(Meeting)
        if sharing.is_viewer(request):
            query = query.filter(Meeting.shared.is_(True))
        meetings = query.order_by(Meeting.created_at.desc()).offset(offset).limit(limit).all()
        return {"meetings": [m.to_dict() for m in meetings], "total": query.count()}
    finally:
        session.close()


def _visible_meeting(session, meeting_id: str, request: Request):
    """找會議；檢視者看不到沒分享的（回「找不到」，不透露是否存在）"""
    from backend.db.models import Meeting
    meeting = session.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting or (sharing.is_viewer(request) and not meeting.shared):
        raise HTTPException(status_code=404, detail="找不到這場會議")
    return meeting


@router.get("/{meeting_id}")
def get_meeting(meeting_id: str, request: Request):
    """取得單一會議"""
    from backend.db.database import get_session
    session = get_session()
    try:
        return _visible_meeting(session, meeting_id, request).to_dict()
    finally:
        session.close()


class MeetingUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=100)


@router.patch("/{meeting_id}")
def rename_meeting(meeting_id: str, body: MeetingUpdate):
    """改會議名稱"""
    from backend.db.models import Meeting
    from backend.db.database import get_session
    title = " ".join(body.title.split())
    if not title:
        raise HTTPException(status_code=422, detail="名稱不能空白")
    session = get_session()
    try:
        meeting = session.get(Meeting, meeting_id)
        if not meeting:
            raise HTTPException(status_code=404, detail="找不到這場會議")
        meeting.title = title
        session.commit()
        result = meeting.to_dict()
    finally:
        session.close()
    # 會議資料夾一起改名（錄音、背景轉逐字稿進行中不改；services/meeting_files.py）
    from backend.services import meeting_files
    meeting_files.rename_folder(meeting_id)
    return result


@router.delete("/{meeting_id}")
async def delete_meeting(meeting_id: str, delete_files: bool = False):
    """刪除會議與它的逐字稿、檢索索引。錄音中的那一場不能刪。
    delete_files：一併刪除會議資料夾裡程式產生的檔案（逐字稿、錄音、錄影…；使用者自己放的檔案保留）"""
    from backend.services import recording as recording_service
    from backend.services import file_transcription
    if meeting_id == recording_service.current_meeting_id:
        raise HTTPException(status_code=409, detail="這場會議正在錄音，請先停止錄音")
    if meeting_id == file_transcription.active_meeting_id():
        raise HTTPException(status_code=409, detail="這場會議正在由檔案轉成逐字稿，請等它完成或取消後再刪除")
    # 停止錄音後還在背景轉的：先放棄（之後轉好的句子不再寫入），再刪除資料列。
    # 順序反過來時，刪除進行中背景轉錄仍可能寫入一句，留下沒有會議的段落
    from backend.services import post_transcription
    post_transcription.discard(meeting_id)
    folder = await run_in_threadpool(_meeting_folder, meeting_id)
    if not await run_in_threadpool(_delete_meeting_rows, meeting_id):
        raise HTTPException(status_code=404, detail="找不到這場會議")
    from backend.services import media, meeting_files
    media.discard(meeting_id)                     # 還沒處理完的錄音、錄影暫存
    if delete_files:
        await run_in_threadpool(meeting_files.delete_generated, folder)
    from backend.services import diarization as diarization_service
    diarization_service.discard(meeting_id)       # 還沒分析的暫存語句
    # 與新增索引排在同一個執行緒（先後順序）：原本在另一個執行緒刪除，排隊中的新增索引
    # （錄音剛停止、剛編輯、剛轉完檔，第一次索引要先載入模型約 20 秒）會在刪除之後才寫入，
    # 已刪除的內容永久留在檢索資料中。在背景執行，不讓使用者等模型載入
    _in_background(recording_service.delete_meeting_index_async(meeting_id))
    return {"status": "ok", "deleted": meeting_id}


def _meeting_folder(meeting_id: str):
    from backend.db.database import get_session
    from backend.db.models import Meeting
    from backend.services import meeting_files
    session = get_session()
    try:
        m = session.get(Meeting, meeting_id)
        return meeting_files.get_folder(m) if m else None
    finally:
        session.close()


def _delete_meeting_rows(meeting_id: str) -> bool:
    from backend.db.models import Meeting, TranscriptSegment
    from backend.db.database import get_session
    session = get_session()
    try:
        meeting = session.get(Meeting, meeting_id)
        if not meeting:
            return False
        session.query(TranscriptSegment).filter(TranscriptSegment.meeting_id == meeting_id).delete()
        session.delete(meeting)
        session.commit()
        return True
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


class SegmentUpdate(BaseModel):
    text: Optional[str] = Field(None, max_length=5000)
    speaker_name: Optional[str] = Field(None, max_length=50)
    # 說話者改名時，同一場會議中同名的段落一起改（例如把「對方」全部改成真正的名字）
    rename_all: bool = False


# 背景索引工作的參考：asyncio 只持有弱參考，沒有存起來的 task 可能被回收
_background_tasks: set = set()


def _in_background(coro):
    task = asyncio.get_running_loop().create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@router.patch("/{meeting_id}/segments/{segment_id}")
async def update_segment(meeting_id: str, segment_id: int, body: SegmentUpdate):
    """編輯逐字稿的一段：改文字、改說話者。回傳所有被修改的段落"""
    from backend.services import recording as recording_service
    text = body.text.strip() if body.text is not None else None
    speaker = " ".join(body.speaker_name.split()) if body.speaker_name is not None else None
    if text is not None and not text:
        raise HTTPException(status_code=422, detail="內容不能空白；要移除這段請用刪除")
    if speaker is not None and not speaker:
        raise HTTPException(status_code=422, detail="說話者不能空白")
    if text is None and speaker is None:
        raise HTTPException(status_code=422, detail="沒有要修改的內容")
    changed = await run_in_threadpool(_update_segment_rows, meeting_id, segment_id, text, speaker, body.rename_all)
    if changed is None:
        raise HTTPException(status_code=404, detail="找不到這段逐字稿")
    # 檢索索引在背景更新：第一次索引要載入模型（約 20 秒），不讓使用者等
    if changed:
        _in_background(recording_service.reindex_edited_segments(changed))
    return {"status": "ok", "segments": [s.to_dict() for s in changed]}


def _update_segment_rows(meeting_id, segment_id, text, speaker, rename_all):
    from backend.db.models import TranscriptSegment
    from backend.db.database import get_session
    session = get_session()
    try:
        seg = session.get(TranscriptSegment, segment_id)
        if not seg or seg.meeting_id != meeting_id:
            return None
        targets = [seg]
        if speaker is not None and rename_all:
            targets = (session.query(TranscriptSegment)
                       .filter(TranscriptSegment.meeting_id == meeting_id,
                               TranscriptSegment.speaker_name == seg.speaker_name)
                       .order_by(TranscriptSegment.timestamp).all())
        changed = []
        for t in targets:
            before = (t.text, t.speaker_name)
            if t.id == segment_id and text is not None:
                t.text = text
            if speaker is not None:
                t.speaker_name = speaker
            if (t.text, t.speaker_name) != before:
                changed.append(t)
        session.commit()
        for t in changed:
            session.refresh(t)
            session.expunge(t)       # 脫離 session，交給背景索引執行緒唯讀使用
        return changed
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@router.delete("/{meeting_id}/segments/{segment_id}")
async def delete_segment(meeting_id: str, segment_id: int):
    """刪除逐字稿的一段（例如辨識錯誤產生的雜訊文字）"""
    from backend.services import recording as recording_service
    if not await run_in_threadpool(_delete_segment_row, meeting_id, segment_id):
        raise HTTPException(status_code=404, detail="找不到這段逐字稿")
    _in_background(recording_service.delete_segment_index_async(segment_id))
    return {"status": "ok", "deleted": segment_id}


def _delete_segment_row(meeting_id, segment_id) -> bool:
    from backend.db.models import TranscriptSegment
    from backend.db.database import get_session
    session = get_session()
    try:
        seg = session.get(TranscriptSegment, segment_id)
        if not seg or seg.meeting_id != meeting_id:
            return False
        session.delete(seg)
        session.commit()
        return True
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@router.get("/{meeting_id}/transcript")
def get_transcript(meeting_id: str, request: Request):
    """取得會議轉錄"""
    from backend.db.models import TranscriptSegment
    from backend.db.database import get_session
    session = get_session()
    try:
        _visible_meeting(session, meeting_id, request)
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


@router.get("/{meeting_id}/exports")
def get_exports(meeting_id: str, request: Request):
    """這場會議最近一次匯出的檔案與摘要（還沒匯出過 → exported: false）"""
    from backend.core import export
    from backend.db.database import get_session
    session = get_session()
    try:
        found = export.find_export(_visible_meeting(session, meeting_id, request))
    finally:
        session.close()
    # 不回傳伺服器上的資料夾路徑（檢視者也會呼叫）
    return {"exported": True, **{k: v for k, v in found.items() if k != "dir"}} if found else {"exported": False}


@router.get("/{meeting_id}/download/{filename}")
def download_export(meeting_id: str, filename: str, request: Request):
    """下載匯出的檔案"""
    from fastapi.responses import FileResponse
    from backend.core import export
    from backend.core.safe_path import safe_child
    from backend.db.database import get_session
    # 只能下載這場會議的匯出檔（逐字稿 txt / json）：會議資料夾或舊的 transcripts 資料夾，
    # 並核對 JSON 內的會議 ID（檔名不能拿來下載別場的）。檢視者另外限分享的會議
    session = get_session()
    try:
        if sharing.is_viewer(request):
            meeting = _visible_meeting(session, meeting_id, request)
        else:
            from backend.db.models import Meeting
            meeting = session.get(Meeting, meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="檔案不存在")
        found = export.find_export(meeting)
    finally:
        session.close()
    if not found or filename not in (found["txt_name"], found["json_name"]):
        raise HTTPException(status_code=404, detail="檔案不存在")
    file_path = safe_child(found["dir"], filename)
    if file_path is None or not file_path.is_file():
        raise HTTPException(status_code=404, detail="檔案不存在")
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="application/octet-stream",
    )
