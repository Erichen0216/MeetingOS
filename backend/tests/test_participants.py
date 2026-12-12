"""
參與者名單與人員進出紀錄（services/presence.py；.claude/SPEC-2026-12-13-participants.md）

- 登入要輸入名稱；依 User-Agent 判斷裝置、系統、瀏覽器
- 名單：主持人看完整欄位、檢視者看簡要；多分頁算一位；斷線寬限時間內回來不算離開
- 錄音中的進出紀錄：開始時已在、途中進出、停止時仍在（寬限時間中的人以斷線時間結束）
- 匯出檔有進出紀錄（不含 IP、瀏覽器、系統）；刪除會議一併刪除
- 登出 / 改密碼：已連著的推送立即中斷並從名單移除；登入失效後不再推送
"""

import asyncio
import json
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import backend.config as config
from backend.api import transcript as transcript_api
from backend.api.viewer_gate import ViewerGate
from backend.db.database import get_session, init_db
from backend.db.models import Meeting, MeetingAttendance, TranscriptSegment
from backend.main import app
from backend.services import presence, recording, sharing

PASSWORD = "correct-horse-1"  # pragma: allowlist secret（測試用的假密碼）
UA_IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
             "Version/18.0 Mobile/15E148 Safari/604.1")
UA_WIN_EDGE = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")


@pytest.fixture
def env(monkeypatch, tmp_path):
    from backend.core import export
    monkeypatch.setattr(config, "BACKEND_ROOT", tmp_path)
    monkeypatch.setattr(export, "TRANSCRIPTS_DIR", tmp_path / "transcripts")
    (tmp_path / "transcripts").mkdir()
    monkeypatch.setattr(sharing, "_sessions", {})
    monkeypatch.setattr(sharing, "_fails", {})
    monkeypatch.setattr(sharing, "_shared_cache", {})
    monkeypatch.setattr(transcript_api, "_viewer_keys", {})
    monkeypatch.setattr(recording, "current_meeting_id", None)
    monkeypatch.delenv("MY_SPEAKER_NAME", raising=False)
    presence.reset()
    init_db()
    s = get_session()
    for model in (MeetingAttendance, TranscriptSegment, Meeting):
        s.query(model).delete()
    s.commit()
    s.close()
    sharing.update(password=PASSWORD)
    sharing.update(enabled=True)
    yield tmp_path
    presence.reset()


def _viewer(name="小明", ua=UA_IPHONE, touch=False):
    c = TestClient(ViewerGate(app), headers={"User-Agent": ua})
    r = c.post("/api/auth/login", json={"password": PASSWORD, "name": name, "touch": touch})
    assert r.status_code == 200, r.text
    return c


def _meeting(started=None):
    s = get_session()
    m = Meeting(id=str(uuid.uuid4()), title="週會", platform="local", channel_name="local", status="recording",
                started_at=started or datetime(2026, 12, 13, 1, 0, 0), shared=True)
    s.add(m)
    s.commit()
    s.add(TranscriptSegment(meeting_id=m.id, speaker_id="local_mic", speaker_name="我", text="開始開會", timestamp=0.0))
    s.commit()
    mid = m.id
    s.close()
    return mid


def _rows(mid):
    s = get_session()
    try:
        return [(r.name, r.role, r.device, r.joined_at, r.left_at) for r in
                s.query(MeetingAttendance).filter_by(meeting_id=mid).order_by(MeetingAttendance.id)]
    finally:
        s.close()


# ── 登入要名稱、裝置判斷 ──────────────────────────

@pytest.mark.parametrize("name", ["", "   ", "\u0000​\n"])
def test_login_requires_name(env, name):
    c = TestClient(ViewerGate(app))
    r = c.post("/api/auth/login", json={"password": PASSWORD, "name": name})
    assert r.status_code == 400 and "名稱" in r.json()["detail"]
    assert not sharing._sessions                       # 沒有登入，也不算猜錯密碼
    assert not sharing._fails


def test_login_name_is_cleaned_and_kept(env):
    c = _viewer(name="  王  小明\t" + "長" * 40)
    me = c.get("/api/auth/me").json()
    assert me["name"] == ("王 小明 " + "長" * 40)[:30] and len(me["name"]) == 30


@pytest.mark.parametrize("ua, touch, expect", [
    (UA_IPHONE, True, ("手機", "iOS", "Safari")),
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36",
     True, ("手機", "Android", "Chrome")),
    ("Mozilla/5.0 (Linux; Android 14; SM-X710) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
     True, ("平板", "Android", "Chrome")),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
     "Safari/605.1.15", True, ("平板", "iPadOS", "Safari")),            # iPad 的 Safari 假裝是 Mac
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
     "Safari/605.1.15", False, ("電腦", "macOS", "Safari")),
    (UA_WIN_EDGE, False, ("電腦", "Windows", "Edge")),
    (UA_IPHONE.replace("Safari/604.1", "Safari Line/14.20.0"), True, ("手機", "iOS", "LINE")),
    ("Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0", False, ("電腦", "Linux", "Firefox")),
    ("curl/8.0", False, ("其他", "其他", "其他")),
])
def test_describe_device(ua, touch, expect):
    d = presence.describe_device(ua, touch)
    assert (d["device"], d["os"], d["browser"]) == expect


# ── 名單 ──────────────────────────

def test_participants_full_for_host_brief_for_viewer(env):
    phone = _viewer("小明", UA_IPHONE, touch=True)
    pc = _viewer("阿華", UA_WIN_EDGE)
    with phone.websocket_connect("/ws/transcript"), pc.websocket_connect("/ws/transcript"):
        host = TestClient(app).get("/api/participants").json()
        assert host["count"] == 3
        names = [(p["name"], p["role"], p["device"]) for p in host["participants"]]
        assert names == [("主持人", "主持人", "電腦"), ("小明", "檢視者", "手機"), ("阿華", "檢視者", "電腦")]
        ming = host["participants"][1]
        assert ming["browser"] == "Safari" and ming["os"] == "iOS" and ming["via"] == "區網"
        assert ming["ip"] == "testclient" and ming["joined_at"] and ming["login_at"]

        mine = phone.get("/api/participants").json()["participants"]
        assert [p["me"] for p in mine] == [False, True, False]
        for p in mine:                                  # 檢視者看簡要：沒有 IP、瀏覽器、系統、連線方式
            assert set(p) == {"name", "role", "device", "joined_at", "me"}
    # 都關掉之後還在寬限時間內：仍在名單上
    assert TestClient(app).get("/api/participants").json()["count"] == 3


def test_host_row_uses_my_speaker_name(env, monkeypatch):
    monkeypatch.setenv("MY_SPEAKER_NAME", "陳經理")
    assert TestClient(app).get("/api/participants").json()["participants"][0]["name"] == "陳經理"


def test_participants_requires_login_for_viewers(env):
    c = TestClient(ViewerGate(app))
    assert c.get("/api/participants").status_code == 401


def test_presence_grace_period_and_multiple_tabs(env, monkeypatch):
    monkeypatch.setattr(presence, "GRACE_SEC", 0.2)
    counts = []

    async def listener(n):
        counts.append(n)
    monkeypatch.setattr(presence, "_listeners", [listener])

    async def run():
        p = {"name": "小明", "device": "手機", "pid": "p1"}
        await presence.viewer_connected("k1", p)
        await presence.viewer_connected("k1", p)          # 第二個分頁：同一位
        assert presence.count() == 2
        await presence.viewer_disconnected("k1")
        await presence.viewer_disconnected("k1")
        await asyncio.sleep(0.05)
        await presence.viewer_connected("k1", p)          # 寬限時間內重新整理回來
        await asyncio.sleep(0.3)
        assert presence.count() == 2
        await presence.viewer_disconnected("k1")
        await asyncio.sleep(0.3)
        assert presence.count() == 1
    asyncio.run(run())
    assert counts == [2, 1]                               # 只有真正進入 / 離開才通知


# ── 錄音中的進出紀錄 ──────────────────────────

def test_attendance_during_recording(env, monkeypatch):
    monkeypatch.setattr(presence, "GRACE_SEC", 0.1)
    mid = _meeting()

    async def run():
        a = {"name": "小明", "device": "手機", "pid": "pa"}
        b = {"name": "阿華", "device": "電腦", "pid": "pb"}
        await presence.viewer_connected("ka", a)           # 開始前就在
        presence.meeting_started(mid)
        await presence.viewer_connected("kb", b)           # 途中進來
        await presence.viewer_disconnected("kb")           # 離開
        await asyncio.sleep(0.2)
        await presence.viewer_connected("kb", b)           # 又回來：新的一筆
        await presence.viewer_disconnected("ka")           # 停止時還在寬限時間內：以斷線時間結束
        gone_at = datetime.utcnow()
        presence.meeting_stopped(mid)
        return gone_at
    gone_at = asyncio.run(run())
    rows = _rows(mid)
    assert [(n, r, d) for n, r, d, _, _ in rows] == [
        ("主持人", "host", "電腦"), ("小明", "viewer", "手機"), ("阿華", "viewer", "電腦"), ("阿華", "viewer", "電腦")]
    assert all(left is not None and left >= joined for _, _, _, joined, left in rows)
    assert rows[1][3] == rows[0][3]                        # 開始前就在：從開始時間算
    assert rows[1][4] <= gone_at                           # 以斷線時間結束，不是停止時間
    assert rows[2][4] <= rows[3][3]                        # 先離開再回來


def test_recording_start_and_stop_write_attendance(env, monkeypatch):
    import backend.core.local_audio as la
    import backend.core.segmenter as seg
    recording.init_pipeline()
    t = recording.audio_pipeline.transcriber
    monkeypatch.setattr(t, "apply_settings", lambda *a, **k: None)
    monkeypatch.setattr(t, "load", lambda: None)
    monkeypatch.setattr(seg, "warmup_vad", lambda: None)

    def working_start(self, **kw):
        self._running = True
        return {"mic": "FAKE-MIC", "loopback": None}
    monkeypatch.setattr(la.LocalAudioCapture, "start", working_start)
    monkeypatch.setattr(la.LocalAudioCapture, "stop", lambda self: setattr(self, "_running", False))
    monkeypatch.setattr(recording, "_index_segment_async", lambda seg: asyncio.sleep(0))

    async def broadcast(msg):
        pass
    monkeypatch.setattr(transcript_api, "broadcast_transcript", broadcast)

    async def run():
        await presence.viewer_connected("ka", {"name": "小明", "device": "手機", "pid": "pa"})
        r = await recording.start_local_recording({})
        mid = r["meeting_id"]
        s = get_session()
        s.add(TranscriptSegment(meeting_id=mid, speaker_id="local_mic", speaker_name="我", text="你好", timestamp=1.0))
        s.commit()
        s.close()
        await recording.stop_local_recording()
        return mid
    mid = asyncio.run(run())
    rows = _rows(mid)
    assert [(n, r) for n, r, *_ in rows] == [("主持人", "host"), ("小明", "viewer")]
    assert all(left is not None for *_, left in rows)


# ── 匯出檔、刪除 ──────────────────────────

def test_export_includes_attendance_without_ip_or_browser(env):
    from backend.core import export
    mid = _meeting()

    async def run():
        await presence.viewer_connected("ka", {"name": "小明", "device": "手機", "pid": "pa", "ip": "10.0.0.8",
                                               "browser": "Safari", "os": "iOS", "via": "區網"})
        presence.meeting_started(mid)
        presence.meeting_stopped(mid)
    asyncio.run(run())
    out = export.export_transcript(mid)
    txt = (env / "transcripts" / out["txt_name"]).read_text(encoding="utf-8")
    assert "👥 人員進出紀錄（2 人、2 筆）" in txt
    assert "小明｜檢視者｜手機｜" in txt and "主持人｜主持人｜電腦｜" in txt
    data = json.loads((env / "transcripts" / out["json_name"]).read_text(encoding="utf-8"))
    assert [(a["name"], a["role"], a["device"]) for a in data["attendance"]] == [
        ("主持人", "主持人", "電腦"), ("小明", "檢視者", "手機")]
    assert data["attendance"][1]["duration_sec"] is not None
    for secret in ("10.0.0.8", "Safari", "iOS"):         # 檢視者也能下載匯出檔：不放 IP、瀏覽器、系統
        assert secret not in txt and secret not in json.dumps(data, ensure_ascii=False)


def test_export_without_viewers_has_no_attendance_section(env):
    from backend.core import export
    mid = _meeting()
    presence.meeting_started(mid)
    presence.meeting_stopped(mid)
    out = export.export_transcript(mid)
    txt = (env / "transcripts" / out["txt_name"]).read_text(encoding="utf-8")
    assert "人員進出紀錄" not in txt


def test_attendance_duration_text():
    from backend.core import export
    assert export._fmt_duration(3725) == "1 小時 2 分 5 秒"
    assert export._fmt_duration(65) == "1 分 5 秒"
    assert export._fmt_duration(None) == "未記錄"


def test_deleting_meeting_deletes_attendance(env):
    mid = _meeting()
    presence.meeting_started(mid)
    presence.meeting_stopped(mid)
    s = get_session()
    s.query(Meeting).filter_by(id=mid).update({"status": "completed"})
    s.commit()
    s.close()
    assert TestClient(app).delete(f"/api/meetings/{mid}").status_code == 200
    assert _rows(mid) == []


# ── 登出 / 改密碼後中斷推送 ──────────────────────────

class _FakeWS:
    def __init__(self):
        self.sent, self.closed = [], None

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def close(self, code=1000):
        self.closed = code


def test_password_change_cuts_live_push_and_drops_from_list(env, monkeypatch):
    _, token = sharing.login("1.2.3.4", PASSWORD, profile={"name": "小明", "device": "手機"})
    key = sharing.session_key(token)
    ws = _FakeWS()
    monkeypatch.setattr(transcript_api, "_clients", {ws})
    monkeypatch.setattr(transcript_api, "_viewers", {ws})
    monkeypatch.setattr(transcript_api, "_viewer_keys", {ws: key})

    async def run():
        await presence.viewer_connected(key, sharing.session_profile(key))
        assert presence.count() == 2
        sharing.update(password="another-pass-2")  # pragma: allowlist secret
        await transcript_api.close_invalid_viewers()
    asyncio.run(run())
    assert ws.closed == 4401 and presence.count() == 1
    assert not transcript_api._viewers


def test_expired_session_gets_no_more_transcripts(env, monkeypatch):
    mid = _meeting()
    _, token = sharing.login("1.2.3.4", PASSWORD, profile={"name": "小明"})
    key = sharing.session_key(token)
    ws = _FakeWS()
    monkeypatch.setattr(transcript_api, "_clients", {ws})
    monkeypatch.setattr(transcript_api, "_viewers", {ws})
    monkeypatch.setattr(transcript_api, "_viewer_keys", {ws: key})
    sharing._sessions[key]["exp"] = 0                    # 12 小時到期

    async def run():
        await transcript_api.broadcast_transcript({"type": "transcript", "meeting_id": mid, "segment": {}})
    asyncio.run(run())
    assert ws.sent == [] and ws.closed == 4401


def test_logout_api_cuts_own_push(env, monkeypatch):
    c = _viewer()
    key = sharing.session_key(c.cookies.get(sharing.COOKIE))
    ws = _FakeWS()
    monkeypatch.setattr(transcript_api, "_clients", {ws})
    monkeypatch.setattr(transcript_api, "_viewers", {ws})
    monkeypatch.setattr(transcript_api, "_viewer_keys", {ws: key})
    assert c.post("/api/auth/logout").status_code == 200
    assert ws.closed == 4401


def test_viewer_websocket_receives_participant_count(env):
    c = _viewer()
    with c.websocket_connect("/ws/transcript") as ws:
        msg = json.loads(ws.receive_text())
        assert msg == {"type": "participants", "count": 2}


def test_attendance_row_times_are_ordered(env):
    mid = _meeting(started=datetime.utcnow() - timedelta(minutes=5))
    presence.meeting_started(mid)
    presence.meeting_stopped(mid)
    (_, _, _, joined, left), = _rows(mid)
    assert joined <= left


class _SilentViewerWS(_FakeWS):
    """開著但不再送任何訊息的檢視者頁面（手機切到背景、頁面被瀏覽器暫存）"""
    def __init__(self, token):
        super().__init__()
        self.scope = {sharing.ROLE_KEY: sharing.VIEWER}
        self.cookies = {sharing.COOKIE: token}

    async def accept(self):
        pass

    async def receive_text(self):
        await asyncio.Event().wait()                  # 永遠等不到訊息


def test_idle_viewer_websocket_is_closed(env, monkeypatch):
    """手機切到背景、頁面被瀏覽器暫存時連線不會正常關閉：太久沒有訊息就當作已離開"""
    monkeypatch.setattr(transcript_api, "VIEWER_IDLE_SEC", 0.3)
    _, token = sharing.login("1.2.3.4", PASSWORD, profile={"name": "小明"})
    ws = _SilentViewerWS(token)

    async def run():
        # 沒有閒置逾時的話這裡會一直等：最多等 5 秒就判定失敗（不會卡住整個測試）
        await asyncio.wait_for(transcript_api.transcript_ws(ws), 5)
    asyncio.run(run())
    assert ws.closed == 4408
    assert presence.count() == 2                          # 斷線後還在寬限時間內


def test_closing_one_of_two_tabs_keeps_participant(env, monkeypatch):
    monkeypatch.setattr(presence, "GRACE_SEC", 0.1)

    async def run():
        p = {"name": "小明", "device": "手機", "pid": "p1"}
        await presence.viewer_connected("k1", p)
        await presence.viewer_connected("k1", p)          # 同一位開了兩個分頁
        await presence.viewer_disconnected("k1")          # 關掉其中一個
        await asyncio.sleep(0.3)                          # 超過寬限時間
        assert presence.count() == 2                      # 另一個分頁還開著：仍在會議裡
    asyncio.run(run())


def test_pinging_viewer_stays_connected(env, monkeypatch):
    import time
    monkeypatch.setattr(transcript_api, "VIEWER_IDLE_SEC", 0.5)
    with _viewer().websocket_connect("/ws/transcript") as ws:
        ws.receive_text()                                 # 人數更新
        for _ in range(4):                                # 共約 1.2 秒，超過閒置時間但一直有 ping
            time.sleep(0.3)
            ws.send_text("ping")
            assert ws.receive_text() == "pong"
