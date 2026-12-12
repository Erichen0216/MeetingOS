"""
共用入口的守門層：從這裡進來的請求一律是檢視者（services/sharing.py、.claude/SPEC-2026-12-12-lan-sharing.md）

順序：
1. 在 scope 標記角色＝檢視者（後面的 API 依此只回傳分享的會議）
2. 其他網站發出的請求（Origin 與 Host 不同）拒絕
3. 登入相關與頁面本身不需登入；其餘需要有效的登入 cookie，否則 401
4. 白名單：只允許下列唯讀功能與 AI 問答，其餘（含以後新增的 API）一律 403
"""

import json
import re
from http.cookies import SimpleCookie

from backend.services import sharing

# 不需登入（頁面本身會依登入狀態顯示登入畫面）
PUBLIC = [
    ("GET", r"/"),
    ("POST", r"/api/auth/login"),
    ("POST", r"/api/auth/logout"),
    ("GET", r"/api/auth/me"),
]

# 登入後可用：只限唯讀與問答；會議相關的 API 另外檢查會議是否分享
VIEWER_ROUTES = [
    ("GET", r"/api/status"),
    ("GET", r"/api/meetings"),
    ("GET", r"/api/meetings/[^/]+"),
    ("GET", r"/api/meetings/[^/]+/transcript"),
    ("GET", r"/api/meetings/[^/]+/exports"),
    ("GET", r"/api/meetings/[^/]+/download/[^/]+"),
    ("POST", r"/api/chat"),
    ("GET", r"/api/chat/meetings"),
    ("WS", r"/ws/transcript"),
]


def _match(rules, method: str, path: str) -> bool:
    return any(m == method and re.fullmatch(p, path) for m, p in rules)


def _cookie(headers: dict):
    raw = headers.get(b"cookie", b"").decode("latin-1")
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return None
    morsel = jar.get(sharing.COOKIE)
    return morsel.value if morsel else None


class ViewerGate:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        scope = dict(scope)
        scope[sharing.ROLE_KEY] = sharing.VIEWER
        headers = dict(scope.get("headers") or [])
        method = "WS" if scope["type"] == "websocket" else scope.get("method", "GET")
        path = scope.get("path", "")

        origin = headers.get(b"origin")
        if origin is not None:
            host = headers.get(b"host", b"").decode("latin-1").lower()
            o = origin.decode("latin-1").lower()
            if o not in (f"http://{host}", f"https://{host}"):
                await self._reject(scope, receive, send, 403, "拒絕跨站請求")
                return

        if not _match(PUBLIC, method, path):
            if not sharing.valid_session(_cookie(headers)):
                await self._reject(scope, receive, send, 401, "請先登入")
                return
            if not _match(VIEWER_ROUTES, method, path):
                await self._reject(scope, receive, send, 403, "檢視者不能使用這項功能")
                return
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(scope, receive, send, status: int, detail: str):
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": 4000 + status})
            return
        body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                        (b"cache-control", b"no-store")],
        })
        await send({"type": "http.response.body", "body": body})
