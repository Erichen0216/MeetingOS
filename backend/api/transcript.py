"""
即時轉錄 WebSocket API
前端透過 ws://host:port/ws/transcript 接收即時轉錄
也負責雙向傳遞錄影控制指令
"""

import asyncio
import json
import logging
from typing import Set, Optional, Callable

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from backend.services import sharing

logger = logging.getLogger("meetingos.ws")

router = APIRouter()

# 所有連接的 WebSocket clients
_clients: Set[WebSocket] = set()
# 其中從共用入口連進來的檢視者（區網共用）：只收分享中會議的逐字稿與錄音狀態
_viewers: Set[WebSocket] = set()

VIEWER_EVENT_TYPES = {
    "transcript", "transcript_partial", "transcript_correction",
    "meeting_start", "meeting_stop", "meeting_pause", "meeting_resume",
    "diarization", "post_transcription",
}


def _viewer_may_receive(data: dict) -> bool:
    """檢視者能收到這則訊息嗎：只限上面的事件，且會議有分享。
    錄影控制、裝置錯誤、來源更新等主持人電腦的事件一律不送。
    meeting_stop 帶有停止前記下的 shared（會議沒有內容時停止後就被刪除，查不到）"""
    if data.get("type") not in VIEWER_EVENT_TYPES:
        return False
    if "shared" in data:
        return bool(data["shared"])
    return sharing.is_shared(data.get("meeting_id"))

# 前端回報錄影狀態的 callback（由 main.py 註冊）
_on_record_status: Optional[Callable] = None


def set_record_status_callback(cb: Callable):
    """註冊前端回報錄影狀態時的回調"""
    global _on_record_status
    _on_record_status = cb


@router.websocket("/ws/transcript")
async def transcript_ws(websocket: WebSocket):
    """即時轉錄 + 錄影控制 WebSocket 端點"""
    await websocket.accept()
    viewer = sharing.is_viewer(websocket)
    _clients.add(websocket)
    if viewer:
        _viewers.add(websocket)
    logger.info(f"WebSocket client connected. Total: {len(_clients)}")

    try:
        while True:
            data = await websocket.receive_text()
            # Client 可以發送 ping
            if data == "ping":
                await websocket.send_text("pong")
                continue

            if viewer:
                continue          # 檢視者不能回報 / 控制錄影
            # 嘗試解析 JSON（前端回報錄影狀態）
            try:
                msg = json.loads(data)
                if msg.get("type") == "record_status" and _on_record_status:
                    await _on_record_status(msg)
            except (json.JSONDecodeError, TypeError):
                pass
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning(f"WebSocket error: {e}")
    finally:
        _clients.discard(websocket)
        _viewers.discard(websocket)
        logger.info(f"WebSocket client disconnected. Total: {len(_clients)}")


async def broadcast_transcript(data: dict):
    """廣播轉錄結果到所有連接的 WebSocket clients"""
    if not _clients:
        return

    message = json.dumps(data, ensure_ascii=False)
    dead = set()
    viewer_ok = None              # 有檢視者連線時才查一次會議是否分享

    for ws in list(_clients):
        if ws in _viewers:
            if viewer_ok is None:
                viewer_ok = _viewer_may_receive(data)
            if not viewer_ok:
                continue
        try:
            await ws.send_text(message)
        except Exception:
            dead.add(ws)

    _clients.difference_update(dead)
    _viewers.difference_update(dead)


async def broadcast_meeting_event(event_type: str, data: dict):
    """廣播會議事件（start/stop/pause/resume）"""
    await broadcast_transcript({
        "type": event_type,
        **data
    })


async def broadcast_record_control(action: str, source_type: str,
                                    source_name: str = "", **kwargs):
    """
    廣播錄影控制指令到前端。

    action: "start" | "stop" | "list"
    source_type: "camera" | "screen"
    source_name: 來源名稱（如 "王大明"）
    """
    await broadcast_transcript({
        "type": "record_control",
        "action": action,
        "source_type": source_type,
        "source_name": source_name,
        **kwargs,
    })


async def broadcast_sources_update():
    """廣播來源列表更新通知，前端收到後刷新來源面板"""
    await broadcast_transcript({
        "type": "sources_update",
    })

