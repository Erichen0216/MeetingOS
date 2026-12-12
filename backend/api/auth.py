"""
區網共用 API（services/sharing.py、.claude/SPEC-2026-12-12-lan-sharing.md）

- 檢視者：登入 / 登出 / 查詢自己的角色（共用入口）
- 主持人：共用設定、每場會議是否分享（只能從主持人入口使用；共用入口的守門層也不放行）
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from backend.services import sharing

router = APIRouter(tags=["sharing"])


def require_host(request: Request) -> None:
    """主持人才能用（守門層之外再擋一次）"""
    if sharing.is_viewer(request):
        raise HTTPException(status_code=403, detail="檢視者不能使用這項功能")


# ── 檢視者登入 ──────────────────────────

class LoginBody(BaseModel):
    password: str = Field(max_length=200)


@router.post("/api/auth/login")
def login(body: LoginBody, request: Request, response: Response):
    if not sharing.is_viewer(request):
        raise HTTPException(status_code=400, detail="主持人不需要登入")
    ip = request.client.host if request.client else "?"
    result, extra = sharing.login(ip, body.password)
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
def logout(request: Request, response: Response):
    sharing.logout(request.cookies.get(sharing.COOKIE))
    response.delete_cookie(sharing.COOKIE, path="/")
    return {"ok": True}


@router.get("/api/auth/me")
def me(request: Request):
    if not sharing.is_viewer(request):
        return {"role": "host", "logged_in": True}
    return {"role": "viewer", "logged_in": sharing.valid_session(request.cookies.get(sharing.COOKIE))}


# ── 主持人：共用設定 ──────────────────────────

class SharingUpdate(BaseModel):
    enabled: Optional[bool] = None
    password: Optional[str] = Field(default=None, max_length=200)
    port: Optional[int] = None
    share_new_meetings: Optional[bool] = None


@router.get("/api/sharing")
def get_sharing(request: Request):
    require_host(request)
    return sharing.status()


@router.put("/api/sharing")
async def update_sharing(body: SharingUpdate, request: Request):
    require_host(request)
    try:
        sharing.update(enabled=body.enabled, password=body.password or None, port=body.port,
                       share_new=body.share_new_meetings)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await sharing.apply_listener(request.app)


class SharedBody(BaseModel):
    shared: bool


@router.patch("/api/meetings/{meeting_id}/shared")
def set_meeting_shared(meeting_id: str, body: SharedBody, request: Request):
    require_host(request)
    if not sharing.set_shared(meeting_id, body.shared):
        raise HTTPException(status_code=404, detail="找不到這場會議")
    return {"ok": True, "meeting_id": meeting_id, "shared": body.shared}
