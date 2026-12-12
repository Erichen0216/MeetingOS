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

from backend.services import presence, sharing

logger = logging.getLogger("meetingos.ws")

router = APIRouter()

# 所有連接的 WebSocket clients
_clients: Set[WebSocket] = set()
# 其中從共用入口連進來的檢視者（區網共用）：只收分享中會議的逐字稿與錄音狀態
_viewers: Set[WebSocket] = set()
VIEWER_IDLE_SEC = 45.0
# 檢視者連線 → 它的登入代號（services/sharing.session_key）：登出 / 改密碼 / 到期時中斷，並記錄在線（presence）
_viewer_keys: dict = {}

VIEWER_EVENT_TYPES = {
    "transcript", "transcript_partial", "transcript_correction",
    "meeting_start", "meeting_stop", "meeting_pause", "meeting_resume",
    "diarization", "post_transcription",
}


def _viewer_may_receive(data: dict) -> bool:
    """檢視者能收到這則訊息嗎：只限上面的事件，且會議有分享。
    錄影控制、裝置錯誤、來源更新等主持人電腦的事件一律不送。
    meeting_stop 帶有停止前記下的 shared（會議沒有內容時停止後就被刪除，查不到）"""
    if data.get("type") == "participants":
        return True               # 只有人數，不含會議內容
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
    key = None
    if viewer:
        # 守門層已確認登入有效（api/viewer_gate.py）；這裡記下是哪一位
        key = sharing.session_key(websocket.cookies.get(sharing.COOKIE))
        profile = sharing.session_profile(key)
        if key is None or profile is None:
            await websocket.close(code=4401)
            return
        _viewer_keys[websocket] = key
        _viewers.add(websocket)
    _clients.add(websocket)
    logger.info(f"WebSocket client connected. Total: {len(_clients)}")
    if key:
        await presence.viewer_connected(key, profile)

    try:
        while True:
            if viewer:
                # 檢視者的頁面每 15 秒送 ping：太久沒有訊息（手機切到背景、頁面被暫存而沒有正常關閉）
                # 就當作已離開，參與者名單與進出紀錄才不會一直留著
                try:
                    data = await asyncio.wait_for(websocket.receive_text(), timeout=VIEWER_IDLE_SEC)
                except asyncio.TimeoutError:
                    await websocket.close(code=4408)
                    break
            else:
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
        if _viewer_keys.pop(websocket, None) is not None:
            await presence.viewer_disconnected(key)
        logger.info(f"WebSocket client disconnected. Total: {len(_clients)}")


async def close_invalid_viewers() -> None:
    """登出、改密碼、關閉共用、登入到期：中斷那些檢視者的即時推送，並立即從名單移除"""
    for ws, key in list(_viewer_keys.items()):
        if sharing.session_alive(key):
            continue
        _clients.discard(ws)
        _viewers.discard(ws)
        _viewer_keys.pop(ws, None)
        await presence.drop(key)
        try:
            await ws.close(code=4401)
        except Exception:
            pass


async def _participants_changed(n: int) -> None:
    await broadcast_transcript({"type": "participants", "count": n})

presence.add_listener(_participants_changed)


async def broadcast_transcript(data: dict):
    """廣播轉錄結果到所有連接的 WebSocket clients"""
    if not _clients:
        return

    message = json.dumps(data, ensure_ascii=False)
    dead = set()
    viewer_ok = None              # 有檢視者連線時才查一次會議是否分享
    expired = False

    for ws in list(_clients):
        if ws in _viewers:
            if not sharing.session_alive(_viewer_keys.get(ws)):
                expired = True    # 登入已失效：不再推送，下面統一中斷
                continue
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
    if expired:
        await close_invalid_viewers()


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

