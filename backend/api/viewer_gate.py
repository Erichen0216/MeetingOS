"""
共用入口的守門層：從這裡進來的請求一律是檢視者（services/sharing.py、.claude/SPEC-2026-12-12-lan-sharing.md）

順序：
1. 在 scope 標記角色＝檢視者（後面的 API 依此只回傳分享的會議）
2. 其他網站發出的請求（Origin 與 Host 不同）拒絕
3. 登入相關與頁面本身不需登入；其餘需要有效的登入 cookie，否則 401
4. 白名單：只允許下列唯讀功能與 AI 問答，其餘（含以後新增的 API）一律 403

外部入口（ViewerGate(external="quick" / "named")，services/tunnel.py；.claude/SPEC-2026-12-13-external-access.md）：
- 只綁 127.0.0.1，由 cloudflared 從本機轉送 → 這裡才相信 CF-Connecting-IP，當作來源 IP（登入鎖定依此計算）
- 通道兩端都加密 → 視為 HTTPS（登入 cookie 加上 Secure）
區網入口不讀 CF-Connecting-IP：區網上任何人都能偽造這個標頭。
"""

import ipaddress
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
    ("GET", r"/api/participants"),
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


PUBLIC_ORIGIN_KEY = "meetingos_public_origin"

# 檢視者的每個回應都加上：不能被其他網頁嵌入（防點擊劫持）、不猜測內容類型、不送出來源網址
SECURITY_HEADERS = [
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
]


def _cf_ip(headers: dict):
    raw = headers.get(b"cf-connecting-ip", b"").decode("latin-1").strip()
    try:
        return str(ipaddress.ip_address(raw)) if raw else None
    except ValueError:
        return None


class ViewerGate:
    def __init__(self, app, external: str = "", public_origin=None):
        self.app = app
        self.external = external
        # 外部入口：通道的公開網址（例 https://xxx.trycloudflare.com）也算同源，
        # 不論 cloudflared 轉送時是否保留原本的 Host 標頭
        self.public_origin = public_origin

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        scope = dict(scope)
        scope[sharing.ROLE_KEY] = sharing.VIEWER
        scope.pop(sharing.EXTERNAL_KEY, None)
        scope.pop(PUBLIC_ORIGIN_KEY, None)
        headers = dict(scope.get("headers") or [])
        if self.external:
            scope[sharing.EXTERNAL_KEY] = self.external
            scope["scheme"] = "https" if scope["type"] == "http" else "wss"
            ip = _cf_ip(headers)
            scope["client"] = (ip, 0) if ip else ("0.0.0.0", 0)   # 沒有標頭的（不是經過通道）共用一個鎖定計數
        if scope["type"] == "http":
            send = _with_headers(send)
        method = "WS" if scope["type"] == "websocket" else scope.get("method", "GET")
        path = scope.get("path", "")

        origin = headers.get(b"origin")
        if origin is not None:
            host = headers.get(b"host", b"").decode("latin-1").lower()
            o = origin.decode("latin-1").lower()
            same = o in (f"http://{host}", f"https://{host}")
            if not same and self.public_origin and o == (self.public_origin() or "").lower():
                same = True
                scope[PUBLIC_ORIGIN_KEY] = True     # 告訴 SameOriginGuard：來源已確認是通道的公開網址
            if not same:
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


def _with_headers(send):
    async def wrapped(message):
        if message["type"] == "http.response.start":
            names = {k.lower() for k, _ in message.get("headers", [])}
            message = dict(message)
            message["headers"] = list(message.get("headers", [])) + [h for h in SECURITY_HEADERS if h[0] not in names]
        await send(message)
    return wrapped
