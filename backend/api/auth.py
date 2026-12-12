"""
區網共用 API（services/sharing.py、.claude/SPEC-2026-12-12-lan-sharing.md）

- 檢視者：登入 / 登出 / 查詢自己的角色（共用入口）
- 主持人：共用設定、每場會議是否分享、外出連線（只能從主持人入口使用；共用入口的守門層也不放行）
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from backend.services import presence, sharing, tunnel

router = APIRouter(tags=["sharing"])


def require_host(request: Request) -> None:
    """主持人才能用（守門層之外再擋一次）"""
    if sharing.is_viewer(request):
        raise HTTPException(status_code=403, detail="檢視者不能使用這項功能")


# ── 檢視者登入 ──────────────────────────

class LoginBody(BaseModel):
    password: str = Field(max_length=200)
    name: str = Field(default="", max_length=200)     # 參與者名稱（必填，見下方檢查）
    touch: bool = False                               # 觸控螢幕（判斷 iPad：它的 Safari 會假裝是 Mac）


VIA = {"": "區網", "quick": "外出（臨時網址）", "named": "外出（固定網址）"}


@router.post("/api/auth/login")
def login(body: LoginBody, request: Request, response: Response):
    if not sharing.is_viewer(request):
        raise HTTPException(status_code=400, detail="主持人不需要登入")
    name = presence.clean_name(body.name)
    if not name:
        raise HTTPException(status_code=400, detail="請輸入你的名稱")
    # 外部入口的 client 已換成 CF-Connecting-IP（api/viewer_gate.py）
    ip = request.client.host if request.client else "?"
    mode = sharing.external_mode(request)
    profile = presence.make_profile(name, request.headers.get("user-agent", ""), body.touch, VIA.get(mode, "外出"), ip)
    result, extra = sharing.login(ip, body.password, external=bool(mode), profile=profile)
    if result == "disabled":
        raise HTTPException(status_code=403, detail="主持人目前沒有開啟區網共用")
    if result == "locked":
        raise HTTPException(status_code=429, detail=f"密碼錯誤太多次，請 {extra} 秒後再試")
    if result == "wrong":
        raise HTTPException(status_code=401, detail=f"密碼錯誤（再錯 {extra} 次會暫時鎖定）")
    response.set_cookie(sharing.COOKIE, extra, max_age=sharing.SESSION_TTL_SEC, path="/",
                        httponly=True, samesite="strict", secure=request.url.scheme == "https")
    return {"ok": True}


@router.post("/api/auth/logout")
async def logout(request: Request, response: Response):
    from backend.api import transcript as transcript_api
    sharing.logout(request.cookies.get(sharing.COOKIE))
    response.delete_cookie(sharing.COOKIE, path="/")
    await transcript_api.close_invalid_viewers()     # 這位的即時推送一併中斷、從名單移除
    return {"ok": True}


@router.get("/api/auth/me")
def me(request: Request):
    if not sharing.is_viewer(request):
        return {"role": "host", "logged_in": True}
    key = sharing.session_key(request.cookies.get(sharing.COOKIE))
    profile = sharing.session_profile(key) or {}
    return {"role": "viewer", "logged_in": key is not None, "name": profile.get("name", "")}


# ── 參與者名單（主持人看完整、檢視者看簡要；services/presence.py）──────────────────────────

@router.get("/api/participants")
async def get_participants(request: Request):
    if sharing.is_viewer(request):
        me = sharing.session_key(request.cookies.get(sharing.COOKIE))
        return {"count": presence.count(), "participants": presence.participants(full=False, me=me)}
    return {"count": presence.count(), "participants": presence.participants(full=True)}


# ── 主持人：共用設定 ──────────────────────────

class SharingUpdate(BaseModel):
    enabled: Optional[bool] = None
    password: Optional[str] = Field(default=None, max_length=200)
    port: Optional[int] = None
    share_new_meetings: Optional[bool] = None


def _sharing_status() -> dict:
    return {**sharing.status(), "external": tunnel.status()}


@router.get("/api/sharing")
def get_sharing(request: Request):
    require_host(request)
    return _sharing_status()


@router.put("/api/sharing")
async def update_sharing(body: SharingUpdate, request: Request):
    require_host(request)
    try:
        sharing.update(enabled=body.enabled, password=body.password or None, port=body.port,
                       share_new=body.share_new_meetings)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await sharing.apply_listener(request.app)
    from backend.api import transcript as transcript_api
    await transcript_api.close_invalid_viewers()     # 改密碼 / 關閉共用：已連著的檢視者立即中斷
    # 關閉共用、改成不夠長的密碼 → 外出連線一併關閉（連線失敗的錯誤狀態也一起清掉）
    if tunnel.can_start(sharing.load()):
        await tunnel.stop()
    return _sharing_status()


# ── 主持人：外出連線（Cloudflare 通道）──────────────────────────

class TunnelUpdate(BaseModel):
    mode: Optional[str] = Field(default=None, max_length=10)
    token: Optional[str] = Field(default=None, max_length=4000)
    hostname: Optional[str] = Field(default=None, max_length=260)
    port: Optional[int] = None


@router.put("/api/sharing/tunnel")
def update_tunnel(body: TunnelUpdate, request: Request):
    """改外出連線設定（通道開著時，下次開啟才生效）"""
    require_host(request)
    try:
        sharing.update_tunnel(mode=body.mode, token=body.token, hostname=body.hostname, port=body.port)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _sharing_status()


@router.post("/api/sharing/tunnel/start")
async def start_tunnel(request: Request):
    require_host(request)
    try:
        await tunnel.start(request.app)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _sharing_status()


@router.post("/api/sharing/tunnel/stop")
async def stop_tunnel(request: Request):
    require_host(request)
    await tunnel.stop()
    return _sharing_status()


@router.post("/api/sharing/tunnel/download")
def download_cloudflared(request: Request):
    require_host(request)
    tunnel.start_download()
    return _sharing_status()


class SharedBody(BaseModel):
    shared: bool


@router.patch("/api/meetings/{meeting_id}/shared")
def set_meeting_shared(meeting_id: str, body: SharedBody, request: Request):
    require_host(request)
    if not sharing.set_shared(meeting_id, body.shared):
        raise HTTPException(status_code=404, detail="找不到這場會議")
    return {"ok": True, "meeting_id": meeting_id, "shared": body.shared}
