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

logger = logging.getLogger("meetingos.ws")

router = APIRouter()

# 所有連接的 WebSocket clients
_clients: Set[WebSocket] = set()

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
    _clients.add(websocket)
    logger.info(f"WebSocket client connected. Total: {len(_clients)}")

    try:
        while True:
            data = await websocket.receive_text()
            # Client 可以發送 ping
            if data == "ping":
                await websocket.send_text("pong")
                continue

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
        logger.info(f"WebSocket client disconnected. Total: {len(_clients)}")


async def broadcast_transcript(data: dict):
    """廣播轉錄結果到所有連接的 WebSocket clients"""
    if not _clients:
        return

    message = json.dumps(data, ensure_ascii=False)
    dead = set()

    for ws in _clients:
        try:
            await ws.send_text(message)
        except Exception:
            dead.add(ws)

    _clients.difference_update(dead)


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

