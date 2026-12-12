"""
區網共用：檢視者的共用密碼與登入、會議分享、共用入口（第二個 port）

規格：.claude/SPEC-2026-12-12-lan-sharing.md
- 角色由入口決定，不看來源 IP：主持人入口（app.py 綁 127.0.0.1）不經過這裡；
  共用入口（本檔 start_listener，綁 0.0.0.0）進來的每個請求都是檢視者（api/viewer_gate.py）。
  之後做外出存取時，通道服務 / 反向代理會從本機轉送請求，若以「來源是本機」判斷主持人，外部的人都會變成主持人。
- 設定存在 backend/data/sharing.json（不進版控）：密碼只存 scrypt 雜湊（加鹽）。
- 登入 token 只存在記憶體（只存雜湊）：程式重開、改密碼、關閉共用 → 所有檢視者都要重新登入。
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import threading
import time
from typing import Optional

import backend.config as config

logger = logging.getLogger("meetingos.sharing")

ROLE_KEY = "meetingos_role"          # ASGI scope 裡標記角色的鍵（只由 viewer_gate 設定）
VIEWER = "viewer"
COOKIE = "meetingos_viewer"
DEFAULT_PORT = 8765
MIN_PASSWORD = 8
SESSION_TTL_SEC = 12 * 3600
MAX_FAILS = 5                        # 同一 IP 連續輸錯幾次後鎖定
LOCK_SEC = 300
_SHARED_CACHE_SEC = 5.0              # 即時逐字稿每一句都要查一次是否分享：短暫快取


def _bind_host() -> str:
    """共用入口綁定的位址：區網共用要 0.0.0.0。測試與隔離的畫面測試設為 127.0.0.1
    （綁 0.0.0.0 時 Windows 防火牆會跳出詢問視窗）"""
    return os.environ.get("MEETINGOS_SHARING_BIND", "0.0.0.0")

_lock = threading.Lock()
_sessions: dict = {}                 # sha256(token) → 到期時間
_fails: dict = {}                    # IP → [連續失敗次數, 鎖定到]
_shared_cache: dict = {}             # 會議 ID → (是否分享, 查詢時間)

_server = None                       # 共用入口的 uvicorn.Server
_server_task: Optional[asyncio.Task] = None
_server_error: Optional[str] = None


# ── 角色 ──────────────────────────

def is_viewer(conn) -> bool:
    """Request / WebSocket 是否從共用入口進來（檢視者）"""
    return conn.scope.get(ROLE_KEY) == VIEWER


# ── 設定檔 ──────────────────────────

def _path():
    # 每次依 config.BACKEND_ROOT 計算：測試換成暫存資料夾時不碰使用者真正的資料
    return config.BACKEND_ROOT / "data" / "sharing.json"


def load() -> dict:
    try:
        d = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        d = {}
    except Exception as e:
        logger.warning(f"Failed to read sharing settings: {type(e).__name__}")
        d = {}
    return {
        "enabled": bool(d.get("enabled")),
        "port": int(d.get("port") or DEFAULT_PORT),
        "share_new_meetings": d.get("share_new_meetings", True) is not False,
        "salt": d.get("salt") or None,
        "hash": d.get("hash") or None,
    }


def _save(d: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)          # 寫到一半被關閉也不會留下壞掉的設定


def _hash(password: str, salt_hex: str) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                          n=2 ** 14, r=8, p=1, dklen=32).hex()


def has_password() -> bool:
    d = load()
    return bool(d["salt"] and d["hash"])


def share_new_meetings() -> bool:
    return load()["share_new_meetings"]


def update(enabled: Optional[bool] = None, password: Optional[str] = None, port: Optional[int] = None,
           share_new: Optional[bool] = None) -> None:
    """改設定（不啟動 / 停止共用入口，見 apply_listener）。密碼太短、未設密碼就開啟 → ValueError"""
    d = load()
    if password is not None:
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"密碼至少要 {MIN_PASSWORD} 個字")
        d["salt"] = secrets.token_hex(16)
        d["hash"] = _hash(password, d["salt"])
    if port is not None:
        if not 1024 <= int(port) <= 65535:
            raise ValueError("連接埠要在 1024～65535 之間")
        d["port"] = int(port)
    if share_new is not None:
        d["share_new_meetings"] = bool(share_new)
    if enabled is not None:
        if enabled and not (d["salt"] and d["hash"]):
            raise ValueError("請先設定檢視者密碼")
        d["enabled"] = bool(enabled)
    _save(d)
    if password is not None or enabled is False:
        logout_all()               # 改密碼 / 關閉共用：已登入的檢視者全部登出


# ── 登入 ──────────────────────────

def login(ip: str, password: str):
    """回傳 ("ok", token) / ("wrong", 剩餘次數) / ("locked", 剩餘秒數) / ("disabled", None)"""
    d = load()
    if not (d["enabled"] and d["salt"] and d["hash"]):
        return "disabled", None
    now = time.time()
    with _lock:
        fails, until = _fails.get(ip, [0, 0.0])
        if until > now:
            return "locked", int(until - now) + 1
    ok = hmac.compare_digest(_hash(password or "", d["salt"]), d["hash"])
    with _lock:
        if not ok:
            fails += 1
            if fails >= MAX_FAILS:
                _fails[ip] = [0, now + LOCK_SEC]
                logger.warning(f"Viewer login locked for {LOCK_SEC}s after {MAX_FAILS} failed attempts.")
                return "locked", LOCK_SEC
            _fails[ip] = [fails, 0.0]
            return "wrong", MAX_FAILS - fails
        _fails.pop(ip, None)
        token = secrets.token_urlsafe(32)
        _sessions[_token_key(token)] = now + SESSION_TTL_SEC
        _purge(now)
    logger.info("Viewer logged in.")
    return "ok", token


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _purge(now: float) -> None:
    for k in [k for k, exp in _sessions.items() if exp <= now]:
        del _sessions[k]


def valid_session(token: Optional[str]) -> bool:
    if not token:
        return False
    with _lock:
        exp = _sessions.get(_token_key(token))
        return exp is not None and exp > time.time()


def logout(token: Optional[str]) -> None:
    if token:
        with _lock:
            _sessions.pop(_token_key(token), None)


def logout_all() -> None:
    with _lock:
        _sessions.clear()


def viewer_count() -> int:
    with _lock:
        _purge(time.time())
        return len(_sessions)


# ── 會議分享 ──────────────────────────

def is_shared(meeting_id: Optional[str]) -> bool:
    if not meeting_id:
        return False
    now = time.time()
    hit = _shared_cache.get(meeting_id)
    if hit and now - hit[1] < _SHARED_CACHE_SEC:
        return hit[0]
    from backend.db.database import get_session
    from backend.db.models import Meeting
    session = get_session()
    try:
        m = session.get(Meeting, meeting_id)
        shared = bool(m and m.shared)
    finally:
        session.close()
    _shared_cache[meeting_id] = (shared, now)
    return shared


def shared_meeting_ids() -> list:
    from backend.db.database import get_session
    from backend.db.models import Meeting
    session = get_session()
    try:
        return [m.id for m in session.query(Meeting.id).filter(Meeting.shared.is_(True))]
    finally:
        session.close()


def set_shared(meeting_id: str, shared: bool) -> bool:
    """回傳會議是否存在"""
    from backend.db.database import get_session
    from backend.db.models import Meeting
    session = get_session()
    try:
        m = session.get(Meeting, meeting_id)
        if m is None:
            return False
        m.shared = bool(shared)
        session.commit()
    finally:
        session.close()
    _shared_cache.pop(meeting_id, None)
    return True


# ── 共用入口（第二個 port）──────────────────────────

def lan_urls(port: int) -> list:
    """這台電腦的區網 IPv4 位址（給主持人告訴與會者）"""
    try:
        import psutil
        addrs = [a.address for infos in psutil.net_if_addrs().values() for a in infos
                 if a.family == socket.AF_INET]
    except Exception:
        addrs = []
    ips = sorted({ip for ip in addrs if not ip.startswith(("127.", "169.254."))})
    return [f"http://{ip}:{port}" for ip in ips]


def status() -> dict:
    d = load()
    running = _server is not None and getattr(_server, "started", False) and not _server_task.done()
    return {
        "enabled": d["enabled"],
        "running": bool(running),
        "port": d["port"],
        "has_password": bool(d["salt"] and d["hash"]),
        "share_new_meetings": d["share_new_meetings"],
        "urls": lan_urls(d["port"]) if running else [],
        "viewers": viewer_count(),
        "error": _server_error,
    }


def _bind(port: int) -> socket.socket:
    """自己先綁定 port：綁定失敗時 uvicorn 會呼叫 sys.exit，在同一個事件迴圈裡會讓整個程式結束"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):       # Windows：不讓其他程式搶用同一個 port
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind((_bind_host(), port))
    except OSError:
        sock.close()
        raise
    sock.setblocking(False)
    return sock


async def apply_listener(app) -> dict:
    """依設定啟動 / 停止共用入口（需在主程式的事件迴圈中呼叫：WebSocket 推送與錄音狀態都在這個迴圈）"""
    global _server, _server_task, _server_error
    await stop_listener()
    d = load()
    if not (d["enabled"] and d["salt"] and d["hash"]):
        return status()
    import uvicorn
    from backend.api.viewer_gate import ViewerGate

    class _Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):     # 不接管 Ctrl+C 等訊號（由主持人入口的伺服器處理）
            yield

    try:
        sock = _bind(d["port"])
    except OSError:
        _server_error = f"連接埠 {d['port']} 已被其他程式使用，請換一個"
        logger.warning(f"Sharing port {d['port']} is in use.")
        return status()
    cfg = uvicorn.Config(ViewerGate(app), lifespan="off", log_level="warning", proxy_headers=False)
    server = _Server(cfg)
    _server, _server_error = server, None
    _server_task = asyncio.get_running_loop().create_task(server.serve(sockets=[sock]))
    for _ in range(100):
        if server.started or _server_task.done():
            break
        await asyncio.sleep(0.05)
    if not server.started:
        _server_error = "共用入口啟動失敗（詳細原因見後端記錄）"
        logger.error("Sharing listener failed to start.")
    else:
        logger.info(f"Sharing listener started on port {d['port']}.")
    return status()


async def stop_listener() -> None:
    global _server, _server_task
    server, task = _server, _server_task
    _server, _server_task = None, None
    if server is None:
        return
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=10)
    except Exception:
        task.cancel()
    logger.info("Sharing listener stopped.")
