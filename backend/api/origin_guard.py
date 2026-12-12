"""
同源檢查中介層：拒絕其他網站發出的 HTTP 與 WebSocket 請求

背景（2026-12-01 實測）：
- 原本 CORS 設為 allow_origins=["*"]，使用者開著 MeetingOS 時，瀏覽器中任何網頁都能在背景
  讀取 http://127.0.0.1:<port>/api/...（會議、逐字稿、設定），配合下載端點的路徑漏洞甚至能讀到 API 金鑰。
- WebSocket 不受 CORS 限制，任何網頁都能連上 /ws/transcript 接收即時逐字稿。
- 跨站的 POST（例如開始錄音）即使讀不到回應也會被執行。

規則：
1. Host 只接受本機名稱（127.0.0.1、localhost、::1）。DNS rebinding：惡意網站把自己的網域
   改指到 127.0.0.1，瀏覽器便以「同源」身分送出請求（Origin 與 Host 都是該網域），
   只比對兩者是否相同擋不住（2026-12-05 實測可讀取會議列表）。需要以其他名稱連線
   （例：區網）時，以環境變數 MEETINGOS_ALLOWED_HOSTS 加入（逗號分隔）。
2. 瀏覽器發出的跨站請求一定帶有 Origin 標頭；Origin 存在且與本服務的 Host 不同時拒絕。
   沒有 Origin 的請求（同源的一般 GET、pywebview、curl、測試）照常處理。
前端與 API 同源（都由本服務提供），因此不需要 CORS。
"""

import json
import os
from urllib.parse import urlsplit

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _allowed_hosts() -> set:
    extra = os.environ.get("MEETINGOS_ALLOWED_HOSTS", "")
    return LOCAL_HOSTS | {h.strip().lower() for h in extra.split(",") if h.strip()}


def _host_allowed(host: str, allowed: set) -> bool:
    """Host 標頭（可含 port，IPv6 為 [::1]:8000）的主機名稱是否在允許清單內"""
    if not host:
        return True       # 沒有 Host（HTTP/1.0）不是 DNS rebinding 的情境
    try:
        name = urlsplit("//" + host).hostname
    except ValueError:
        return False
    return bool(name) and name.lower() in allowed


def _is_same_origin(origin: str, host: str) -> bool:
    if not origin or origin == "null" or not host:
        return False
    parts = urlsplit(origin)
    return parts.scheme in ("http", "https") and parts.netloc.lower() == host.lower()


class SameOriginGuard:
    def __init__(self, app):
        self.app = app
        self.allowed_hosts = _allowed_hosts()

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope.get("headers") or [])
            host = headers.get(b"host", b"").decode("latin-1")
            # 共用入口（api/viewer_gate.py 已標記檢視者並要求登入）：與會者以區網位址連線，不限本機名稱。
            # 角色標記只由共用入口的守門層設定，用戶端無法偽造（不是 HTTP 標頭）
            viewer = scope.get("meetingos_role") == "viewer"
            if not viewer and not _host_allowed(host, self.allowed_hosts):
                await self._reject(scope, receive, send)
                return
            origin = headers.get(b"origin")
            # 外部入口：守門層已確認 Origin 是通道的公開網址（cloudflared 轉送時 Host 可能被改成本機位址）
            if origin is not None and not (viewer and scope.get("meetingos_public_origin")):
                if not _is_same_origin(origin.decode("latin-1"), host):
                    await self._reject(scope, receive, send)
                    return
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(scope, receive, send):
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": 1008})  # 握手階段關閉 → 用戶端收到 403
            return
        body = json.dumps({"detail": "拒絕跨站請求"}, ensure_ascii=False).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [(b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})
