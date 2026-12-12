"""
AI 助手 Chat API — Hybrid RAG + SSE Streaming
"""

import json
import logging
from typing import List, Literal, Optional
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool
from pydantic import BaseModel

from backend.core.llm import LLMConfigError, chat_with_context, llm_chat_enabled, stream_chat_with_context
from backend.core.rag import format_rag_context, query_segments, index_meeting, reindex_all, get_stats
from backend.db.database import get_session
from backend.db.models import Meeting
from backend.core.timeutil import iso_utc
from backend.services import sharing

logger = logging.getLogger("meetingos.chat")

router = APIRouter(prefix="/api/chat", tags=["chat"])


class ChatMessage(BaseModel):
    # 原本是任意 dict：缺 role 時 m["role"] KeyError → 500
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    meeting_ids: Optional[List[str]] = None  # None/"ALL" = 全部, [...ids] = 特定會議
    messages: List[ChatMessage]
    use_rag: bool = True
    stream: bool = False  # True = SSE streaming


# ── 非串流 Chat ──

NOT_SHARED_REPLY = "目前沒有可以查詢的會議：主持人分享會議後就能提問。"


@router.post("")
async def chat_endpoint(req: ChatRequest, request: Request):
    """
    接收對話歷史 + 選定的 meeting_ids，
    用 Hybrid RAG 檢索相關段落，回傳 AI 助手的回答。
    支援 stream=true 時切換為 SSE。
    """
    messages = [m.model_dump() for m in req.messages]
    user_query = ""
    for m in reversed(messages):
        if m["role"] == "user":
            user_query = m["content"]
            break

    if not user_query:
        return {"reply": "請輸入問題。"}

    meeting_ids = req.meeting_ids
    if sharing.is_viewer(request):
        # 檢視者（區網共用）：只能查分享的會議。注意下面 None 代表「全部會議」，這裡算出空的範圍要直接回覆
        allowed = await run_in_threadpool(sharing.shared_meeting_ids)
        if meeting_ids and meeting_ids != ["ALL"]:
            allowed = [m for m in meeting_ids if m in set(allowed)]
        if not allowed:
            if req.stream:
                return StreamingResponse(_sse_generator(messages, "", [], False, NOT_SHARED_REPLY),
                                         media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
            return {"reply": NOT_SHARED_REPLY, "sources": [], "rag_used": False}
        meeting_ids = allowed
    elif not meeting_ids or meeting_ids == ["ALL"]:
        meeting_ids = None

    # 檢索與 LLM 呼叫都是同步且耗時的工作（第一次會載入 embedding 模型，實測約 20 秒），
    # 一律放到執行緒執行；在事件迴圈裡直接呼叫會讓整個後端（含即時逐字稿推送）停止回應
    # 檢索一次：同一份結果給 LLM 上下文（前 20 段）與來源標示（前 5 段）。原本兩者各檢索一次
    sources, results = [], []
    if req.use_rag:
        results = await run_in_threadpool(query_segments, user_query, meeting_ids, 20)
        context_text = await run_in_threadpool(format_rag_context, results)
        sources = [
            {
                "speaker": r["speaker_name"],
                "time": r["time_display"],
                "text": r["text"][:80],
                "score": r["score"],
                "method": r.get("method", "vector"),
            }
            for r in results[:5]
        ]
    else:
        context_text = await run_in_threadpool(_get_full_text, meeting_ids)

    # AI 問答未啟用（預設）：原本只回「請填 API Key」，但相關段落其實已經找到了 → 直接列出
    fixed_reply = None if llm_chat_enabled() else _local_answer(results, req.use_rag)

    # Streaming
    if req.stream:
        return StreamingResponse(
            _sse_generator(messages, context_text, sources, req.use_rag, fixed_reply),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # 非串流
    if fixed_reply is not None:
        ai_reply = fixed_reply
    else:
        try:
            ai_reply = await run_in_threadpool(chat_with_context, messages, context_text)
        except LLMConfigError as e:
            ai_reply = f"⚠️ {e}"
        except Exception as e:
            # 原本只攔設定錯誤，連線失敗、金鑰錯誤等回 500；與串流模式回同樣的訊息
            logger.error(f"Chat error: {type(e).__name__}")
            ai_reply = "⚠️ AI 回覆失敗，請確認設定面板中的 LLM 供應商、API Key、模型名稱與網路連線。"
    return {
        "reply": ai_reply,
        "sources": sources,
        "rag_used": req.use_rag,
    }


LOCAL_ANSWER_HINT = "（AI 問答未啟用：在「設定」選擇 AI 服務並填入 API Key 後，可以直接回答問題。）"


def _local_answer(results: List[dict], rag_used: bool, n: int = 5) -> str:
    """AI 問答未啟用時的回答：列出與問題最相關的逐字稿段落"""
    if not rag_used:
        return LOCAL_ANSWER_HINT
    if not results:
        return LOCAL_ANSWER_HINT + "\n\n找不到與問題相關的會議內容。"
    lines, seen = [], set()
    for r in results:
        if r["text"] in seen:          # 同一句話出現在多場會議：回答中只列一次
            continue
        seen.add(r["text"])
        lines.append(f"• [{r['time_display']}] {r['speaker_name']}：{r['text']}")
        if len(lines) >= n:
            break
    return LOCAL_ANSWER_HINT + "\n\n與問題最相關的段落：\n" + "\n".join(lines)


async def _sse_generator(messages, context_text, sources, rag_used, fixed_reply=None):
    """SSE 事件串流 generator"""
    # 先送 sources metadata
    yield f"data: {json.dumps({'type': 'sources', 'sources': sources, 'rag_used': rag_used}, ensure_ascii=False)}\n\n"

    if fixed_reply is not None:
        yield f"data: {json.dumps({'type': 'chunk', 'content': fixed_reply}, ensure_ascii=False)}\n\n"
        yield f"data: {json.dumps({'type': 'done', 'full_reply': fixed_reply}, ensure_ascii=False)}\n\n"
        return

    # 逐 chunk 送 LLM 回覆
    full_reply = ""
    try:
        # 同步的串流產生器（逐段等待 LLM 回應）在執行緒中迭代，不阻塞事件迴圈
        async for chunk in iterate_in_threadpool(stream_chat_with_context(messages, context_text)):
            full_reply += chunk
            yield f"data: {json.dumps({'type': 'chunk', 'content': chunk}, ensure_ascii=False)}\n\n"
    except Exception as e:
        logger.error(f"Streaming error: {e}")
        # 例外原文多為英文，只記在 log；回給使用者的訊息一律繁體中文
        message = str(e) if isinstance(e, LLMConfigError) else \
            "AI 回覆失敗，請確認設定面板中的 LLM 供應商、API Key、模型名稱與網路連線。"
        yield f"data: {json.dumps({'type': 'error', 'message': message}, ensure_ascii=False)}\n\n"
        # 失敗時不送 done：原本 done 緊接在後，前端以空白回答蓋掉錯誤訊息、還把空回答寫進對話歷史
        return

    # 送完畢信號
    yield f"data: {json.dumps({'type': 'done', 'full_reply': full_reply}, ensure_ascii=False)}\n\n"


def _get_full_text(meeting_ids: Optional[List[str]]) -> str:
    """全文塞入 fallback"""
    from backend.db.models import TranscriptSegment
    session = get_session()
    try:
        q = session.query(TranscriptSegment).order_by(TranscriptSegment.timestamp)
        if meeting_ids:
            q = q.filter(TranscriptSegment.meeting_id.in_(meeting_ids))
        segments = q.all()

        if not segments:
            return "目前沒有逐字稿內容。"

        lines = []
        for seg in segments:
            lines.append(f"[{seg.timestamp:.1f}s] {seg.speaker_name}: {seg.text}")
        return "\n".join(lines)
    finally:
        session.close()


# ── 會議列表 API（給前端選擇器用）──

@router.get("/meetings")
async def list_meetings_for_chat(request: Request):
    """列出所有 meeting 供 AI 助手選擇（檢視者只列出分享的）"""
    session = get_session()
    try:
        query = session.query(Meeting)
        if sharing.is_viewer(request):
            query = query.filter(Meeting.shared.is_(True))
        meetings = query.order_by(Meeting.created_at.desc()).all()
        return {
            "meetings": [
                {
                    "id": m.id,
                    "title": m.title,
                    "channel_name": m.channel_name,
                    "status": m.status,
                    "started_at": iso_utc(m.started_at),
                    "duration_sec": m.duration_sec,
                    "segment_count": len(m.segments) if m.segments else 0,
                }
                for m in meetings
            ]
        }
    finally:
        session.close()


# ── RAG 管理 API ──

@router.post("/index/{meeting_id}")
def index_meeting_endpoint(meeting_id: str):
    """手動觸發某個 meeting 的 RAG 索引"""
    count = index_meeting(meeting_id)
    return {"status": "ok", "indexed": count, "meeting_id": meeting_id}


@router.post("/reindex")
def reindex_all_endpoint():
    """重新索引所有 meetings"""
    total = reindex_all()
    return {"status": "ok", "total_indexed": total}


@router.get("/stats")
def rag_stats():
    """RAG 統計"""
    return get_stats()
