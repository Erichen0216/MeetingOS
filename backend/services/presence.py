"""
參與者：目前在會議裡有誰、會議的人員進出紀錄

規格：.claude/SPEC-2026-12-13-participants.md
- 「在會議裡」＝檢視者開著頁面（即時推送的 WebSocket 連著）。同一次登入開多個分頁只算一位；
  斷線後 GRACE_SEC 秒內重新連上（重新整理、手機切到背景再回來）不算離開。
- 錄音中：每次進入 / 離開寫一筆進出紀錄（meeting_attendance）。開始錄音時已在線上的人從開始時間算起，
  停止時仍在的人以停止時間結束；主持人也記一筆。
- 名單：主持人看完整（瀏覽器、系統、連線方式、IP、登入時間）；檢視者看簡要（名稱、進入時間、裝置）。
- 進出紀錄不存 IP、瀏覽器、系統（匯出檔會放進出紀錄，檢視者也能下載匯出檔）。

所有函式都在主程式的事件迴圈中呼叫（WebSocket、錄音開始 / 停止、API 都在同一個迴圈），不需要鎖。
"""

import asyncio
import logging
import re
import unicodedata
from datetime import datetime
from typing import Optional

from backend.core.timeutil import iso_utc

logger = logging.getLogger("meetingos.presence")

GRACE_SEC = 20.0
MAX_NAME = 30
HOST_KEY = "host"

_conns: dict = {}           # 登入代號 → 連著的 WebSocket 數
_online: dict = {}          # 登入代號 → {"profile": 登入資料, "since": 這次上線的時間（UTC）}
_leaving: dict = {}         # 登入代號 → (計時器, 斷線的時間)：寬限時間內重新連上就取消
_meeting: Optional[str] = None   # 正在記錄進出的會議（錄音中）
_open_rows: dict = {}       # 登入代號（主持人為 HOST_KEY）→ 這場會議還沒離開的進出紀錄 ID
_listeners: list = []       # 名單變動時呼叫（api/transcript.py 註冊：推送人數給所有畫面）


# ── 名稱與裝置 ──────────────────────────

def clean_name(name: str) -> str:
    """去掉控制字元、合併空白、最多 MAX_NAME 字；空的回傳空字串"""
    name = re.sub(r"\s+", " ", name or "")               # Tab、換行等先變成空白
    name = "".join(c for c in name if unicodedata.category(c)[0] != "C")
    return re.sub(" +", " ", name).strip()[:MAX_NAME]


def describe_device(user_agent: str, touch: bool = False) -> dict:
    """依 User-Agent 判斷裝置類型、作業系統、瀏覽器（自我回報的資料，只供參考）。
    iPad 的 Safari 會假裝是 Mac：以登入時回報的觸控螢幕（touch）判斷"""
    ua = user_agent or ""
    if "iPad" in ua or ("Macintosh" in ua and touch):
        device, os_name = "平板", "iPadOS"
    elif "iPhone" in ua or "iPod" in ua:
        device, os_name = "手機", "iOS"
    elif "Android" in ua:
        device, os_name = ("手機" if "Mobile" in ua else "平板"), "Android"
    elif "Windows" in ua:
        device, os_name = "電腦", "Windows"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        device, os_name = "電腦", "macOS"
    elif "CrOS" in ua:
        device, os_name = "電腦", "ChromeOS"
    elif "Linux" in ua:
        device, os_name = "電腦", "Linux"
    else:
        device, os_name = "其他", "其他"
    for pattern, browser in ((r"\bLine/", "LINE"), (r"FBAN|FBAV", "Facebook"), (r"SamsungBrowser", "Samsung"),
                             (r"EdgA?/|EdgiOS|Edg/", "Edge"), (r"OPR/|Opera", "Opera"), (r"Firefox|FxiOS", "Firefox"),
                             (r"CriOS|Chrome/", "Chrome"), (r"Safari/", "Safari")):
        if re.search(pattern, ua):
            break
    else:
        browser = "其他"
    return {"device": device, "os": os_name, "browser": browser}


def make_profile(name: str, user_agent: str, touch: bool, via: str, ip: str) -> dict:
    return {"name": clean_name(name), **describe_device(user_agent, touch), "via": via, "ip": ip}


# ── 在線 / 離線 ──────────────────────────

def add_listener(fn) -> None:
    if fn not in _listeners:
        _listeners.append(fn)


async def _changed() -> None:
    for fn in list(_listeners):
        try:
            await fn(count())
        except Exception as e:
            logger.warning(f"Participant update listener failed: {type(e).__name__}")


async def viewer_connected(key: str, profile: dict) -> None:
    """檢視者的一個 WebSocket 連上了"""
    _conns[key] = _conns.get(key, 0) + 1
    pending = _leaving.pop(key, None)
    if pending:
        pending[0].cancel()            # 寬限時間內重新連上：不算離開
    first = key not in _online
    if first:
        _online[key] = {"profile": profile, "since": datetime.utcnow()}
    if _meeting and key not in _open_rows:
        _open_row(key, profile)
    if first:
        await _changed()


async def viewer_disconnected(key: str) -> None:
    """檢視者的一個 WebSocket 斷了：最後一個斷線後 GRACE_SEC 秒仍沒回來才算離開"""
    n = _conns.get(key, 0) - 1
    if n > 0:
        _conns[key] = n
        return
    _conns.pop(key, None)
    if key not in _online or key in _leaving:
        return
    left_at = datetime.utcnow()
    handle = asyncio.get_running_loop().call_later(GRACE_SEC, lambda: asyncio.ensure_future(_leave(key)))
    _leaving[key] = (handle, left_at)


async def _leave(key: str) -> None:
    pending = _leaving.pop(key, None)
    if pending is None or _conns.get(key):
        return
    _online.pop(key, None)
    _close_row(key, pending[1])
    await _changed()


async def drop(key: str) -> None:
    """登出 / 登入失效：立即離開（不等寬限時間）"""
    pending = _leaving.pop(key, None)
    if pending:
        pending[0].cancel()
    _conns.pop(key, None)
    if _online.pop(key, None) is not None:
        _close_row(key, pending[1] if pending else datetime.utcnow())
        await _changed()


def count() -> int:
    """目前在會議裡的人數（含主持人）"""
    return 1 + len(_online)


def _host_name() -> str:
    from backend.config import load_settings
    name = clean_name(load_settings().my_speaker_name or "")
    return name if name and name != "我" else "主持人"


def participants(full: bool, me: Optional[str] = None) -> list:
    """目前的名單。full：主持人看的完整欄位；me：檢視者自己的登入代號（標示「你」）"""
    from backend.services import recording
    started = None
    if recording.current_meeting_id:
        started = _meeting_started_at(recording.current_meeting_id)
    rows = [{"name": _host_name(), "role": "主持人", "device": "電腦", "joined_at": iso_utc(started), "me": False,
             **({"browser": "—", "os": "—", "via": "本機", "ip": "—", "login_at": None} if full else {})}]
    for key, item in sorted(_online.items(), key=lambda kv: kv[1]["since"]):
        p = item["profile"]
        row = {"name": p.get("name") or "（未命名）", "role": "檢視者", "device": p.get("device", "其他"),
               "joined_at": iso_utc(item["since"]), "me": key == me}
        if full:
            login_at = p.get("login_at")
            row.update(browser=p.get("browser", "其他"), os=p.get("os", "其他"), via=p.get("via", ""),
                       ip=p.get("ip", ""),
                       login_at=iso_utc(datetime.utcfromtimestamp(login_at)) if login_at else None)
        rows.append(row)
    return rows


def _meeting_started_at(meeting_id: str):
    from backend.db.database import get_session
    from backend.db.models import Meeting
    session = get_session()
    try:
        m = session.get(Meeting, meeting_id)
        return m.started_at if m else None
    finally:
        session.close()


# ── 進出紀錄（錄音中）──────────────────────────

def _open_row(key: str, profile: dict, role: str = "viewer", when: Optional[datetime] = None) -> None:
    from backend.db.database import get_session
    from backend.db.models import MeetingAttendance
    session = get_session()
    try:
        row = MeetingAttendance(meeting_id=_meeting, participant=(profile.get("pid") or key)[:16], role=role,
                                name=(profile.get("name") or "（未命名）")[:60], device=profile.get("device", "其他"),
                                joined_at=when or datetime.utcnow())
        session.add(row)
        session.commit()
        _open_rows[key] = row.id
    except Exception as e:
        session.rollback()
        logger.warning(f"Failed to record attendance: {type(e).__name__}")
    finally:
        session.close()


def _close_row(key: str, when: datetime) -> None:
    row_id = _open_rows.pop(key, None)
    if row_id is None:
        return
    from backend.db.database import get_session
    from backend.db.models import MeetingAttendance
    session = get_session()
    try:
        session.query(MeetingAttendance).filter(MeetingAttendance.id == row_id).update({"left_at": when})
        session.commit()
    except Exception as e:
        session.rollback()
        logger.warning(f"Failed to record leaving: {type(e).__name__}")
    finally:
        session.close()


def meeting_started(meeting_id: str) -> None:
    """開始錄音：主持人與目前在線上的人從現在算起"""
    global _meeting
    meeting_stopped(None)
    _meeting = meeting_id
    now = datetime.utcnow()
    _open_row(HOST_KEY, {"pid": HOST_KEY, "name": _host_name(), "device": "電腦"}, role="host", when=now)
    for key, item in _online.items():
        if key not in _leaving:
            _open_row(key, item["profile"], when=now)


def meeting_stopped(meeting_id: Optional[str]) -> None:
    """停止錄音：還在的人以現在結束（寬限時間中的人以斷線時間結束）"""
    global _meeting
    if _meeting is None or (meeting_id is not None and meeting_id != _meeting):
        return
    now = datetime.utcnow()
    for key in list(_open_rows):
        pending = _leaving.get(key)
        _close_row(key, pending[1] if pending else now)
    _meeting = None


def attendance(meeting_id: str) -> list:
    """這場會議的進出紀錄（依進入時間）：[{name, role, device, joined_at, left_at, duration_sec}]（時間為 datetime）"""
    from backend.db.database import get_session
    from backend.db.models import MeetingAttendance
    session = get_session()
    try:
        rows = (session.query(MeetingAttendance).filter(MeetingAttendance.meeting_id == meeting_id)
                .order_by(MeetingAttendance.joined_at, MeetingAttendance.id).all())
        return [{"name": r.name, "role": "主持人" if r.role == "host" else "檢視者", "device": r.device,
                 "joined_at": r.joined_at, "left_at": r.left_at,
                 "duration_sec": round((r.left_at - r.joined_at).total_seconds()) if r.left_at else None}
                for r in rows]
    finally:
        session.close()


def reset() -> None:
    """測試用：清掉所有在線狀態"""
    global _meeting
    for handle, _ in _leaving.values():
        handle.cancel()
    _conns.clear()
    _online.clear()
    _leaving.clear()
    _open_rows.clear()
    _meeting = None
