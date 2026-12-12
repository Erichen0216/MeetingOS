"""
區網共用（services/sharing.py、api/viewer_gate.py、.claude/SPEC-2026-12-12-lan-sharing.md）

- 共用密碼：只存雜湊、太短拒絕、輸錯 5 次鎖定、改密碼全部登出
- 共用入口：未登入 401；白名單以外的每一條 API（逐條列舉路由）403；跨站請求 403
- 檢視者只看得到分享的會議：清單、逐字稿、AI 問答的檢索範圍、匯出檔下載、狀態、即時推送
- 主持人入口行為不變；共用設定與分享開關只有主持人能用
- 舊資料庫自動補上「分享」欄位；新錄音依設定分享、上傳檔案預設不分享；停止時通知其他畫面
- 共用入口實際啟動 / 停止（綁本機，見 conftest.py）

資料庫為 conftest.py 設定的暫存資料庫；設定檔、匯出檔放在 tmp_path。
"""

import asyncio
import json
import re
import socket
import uuid

import pytest
from fastapi.testclient import TestClient

import backend.config as config
from backend.api import transcript as transcript_api
from backend.api.viewer_gate import PUBLIC, VIEWER_ROUTES, ViewerGate
from backend.db.database import get_session, init_db
from backend.db.models import Meeting, TranscriptSegment
from backend.main import app
from backend.services import presence, recording, sharing

PASSWORD = "correct-horse-1"  # pragma: allowlist secret（測試用的假密碼）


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
    presence.reset()
    init_db()
    s = get_session()
    s.query(TranscriptSegment).delete()
    s.query(Meeting).delete()
    s.commit()
    s.close()
    return tmp_path


@pytest.fixture
def enabled(env):
    sharing.update(password=PASSWORD)
    sharing.update(enabled=True)
    return env


def _viewer(login=True) -> TestClient:
    """共用入口（不啟動生命週期：不建立語音管線、不開真的 port）"""
    c = TestClient(ViewerGate(app))
    if login:
        r = c.post("/api/auth/login", json={"password": PASSWORD, "name": "測試者"})
        assert r.status_code == 200, r.text
    return c


def _host() -> TestClient:
    return TestClient(app)


_starts = iter(range(10_000))


def _meeting(title, shared, segments=("第一句",), platform="local"):
    from datetime import datetime, timedelta
    s = get_session()
    # 開始時間每場不同：匯出檔名由頻道＋開始時間組成
    start = datetime(2026, 12, 12, 1, 2, 3) + timedelta(minutes=next(_starts))
    m = Meeting(id=str(uuid.uuid4()), title=title, platform=platform, channel_name="local",
                status="completed", shared=shared, started_at=start)
    s.add(m)
    s.commit()
    for i, text in enumerate(segments):
        s.add(TranscriptSegment(meeting_id=m.id, speaker_id="local_mic", speaker_name="我", text=text,
                                timestamp=float(i)))
    s.commit()
    mid = m.id
    s.close()
    return mid


# ── 密碼與登入 ──────────────────────────

def test_password_rules_and_only_hash_is_stored(env):
    with pytest.raises(ValueError):
        sharing.update(password="short")  # pragma: allowlist secret
    with pytest.raises(ValueError):
        sharing.update(enabled=True)                    # 還沒設密碼不能開啟
    sharing.update(password=PASSWORD)
    stored = (env / "data" / "sharing.json").read_text(encoding="utf-8")
    assert PASSWORD not in stored and json.loads(stored)["hash"]
    with pytest.raises(ValueError):
        sharing.update(port=80)


def test_login_disabled_until_host_enables(env):
    sharing.update(password=PASSWORD)
    assert sharing.login("1.2.3.4", PASSWORD) == ("disabled", None)
    r = _viewer(login=False).post("/api/auth/login", json={"password": PASSWORD, "name": "測試者"})
    assert r.status_code == 403


def test_lockout_after_five_wrong_passwords(enabled):
    for left in (4, 3, 2, 1):
        assert sharing.login("10.0.0.5", "nope") == ("wrong", left)
    assert sharing.login("10.0.0.5", "nope")[0] == "locked"
    assert sharing.login("10.0.0.5", PASSWORD)[0] == "locked"       # 鎖定期間對的密碼也不行
    assert sharing.login("10.0.0.6", PASSWORD)[0] == "ok"           # 其他人不受影響


def test_wrong_password_via_api_and_cookie_attributes(enabled):
    c = _viewer(login=False)
    assert c.post("/api/auth/login", json={"password": "nope", "name": "測試者"}).status_code == 401  # pragma: allowlist secret
    r = c.post("/api/auth/login", json={"password": PASSWORD, "name": "測試者"})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and sharing.COOKIE in cookie
    assert c.get("/api/auth/me").json() == {"role": "viewer", "logged_in": True, "name": "測試者"}
    c.post("/api/auth/logout")
    assert c.get("/api/meetings").status_code == 401


def test_changing_password_or_disabling_logs_everyone_out(enabled):
    c = _viewer()
    assert c.get("/api/meetings").status_code == 200
    sharing.update(password="another-pass-2")  # pragma: allowlist secret
    assert c.get("/api/meetings").status_code == 401
    c2 = TestClient(ViewerGate(app))
    assert c2.post("/api/auth/login", json={"password": "another-pass-2", "name": "測試者"}).status_code == 200  # pragma: allowlist secret
    sharing.update(enabled=False)
    assert c2.get("/api/meetings").status_code == 401


# ── 共用入口的守門層 ──────────────────────────

def test_page_marks_viewer_role_and_login_state(enabled):
    c = _viewer(login=False)
    html = c.get("/").text
    assert '<meta name="meetingos-role" content="viewer" data-logged-in="0" data-nostream="0">' in html
    assert c.get("/api/meetings").status_code == 401
    assert c.get("/api/auth/me").json() == {"role": "viewer", "logged_in": False, "name": ""}
    c.post("/api/auth/login", json={"password": PASSWORD, "name": "測試者"})
    assert 'data-logged-in="1"' in c.get("/").text
    assert '<meta name="meetingos-role"' not in _host().get("/").text   # 主持人入口不標記


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _flat(routes):
    """展開路由。新版 FastAPI（0.16x）把 include_router 加入的路由包成 _IncludedRouter，不直接列在 app.routes；
    main.py 加入時沒有額外前綴（APIRouter 的 prefix 已在各路由的 path 裡），展開原本的 router 即可"""
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:
            yield from _flat(inner.routes)
        else:
            yield r


def _routes():
    from starlette.routing import Route, WebSocketRoute
    for r in _flat(app.routes):
        if isinstance(r, WebSocketRoute):
            yield "WS", r.path
        elif isinstance(r, Route):
            for m in sorted(r.methods or []):
                yield m, r.path


def test_route_listing_sees_all_api_routes():
    """列舉不能漏掉 API 路由（新版 FastAPI 曾讓列舉只剩文件頁面，白名單檢查等於沒做）"""
    listed = set(_routes())
    assert {("POST", "/api/local-recording/stop"), ("POST", "/api/auth/login"),
            ("WS", "/ws/transcript"), ("GET", "/api/meetings/{meeting_id}")} <= listed
    assert len(listed) > 40


def test_every_route_outside_whitelist_is_forbidden_for_viewers(enabled):
    """逐條列舉後端所有路由：不在白名單的，檢視者一律 403（以後新增的 API 也自動擋下）"""
    from backend.api.viewer_gate import _match
    c = _viewer()
    checked = []
    for method, path in _routes():
        url = _concrete(path)
        if _match(PUBLIC, method, url) or _match(VIEWER_ROUTES, method, url):
            continue
        if method == "WS":
            from starlette.websockets import WebSocketDisconnect
            with pytest.raises(WebSocketDisconnect) as e:
                with c.websocket_connect(url):
                    pass
            assert e.value.code == 4403, path
        else:
            r = c.request(method, url)
            assert r.status_code == 403, (method, path, r.status_code)
        checked.append((method, path))
    must_block = {("POST", "/api/local-recording/stop"), ("PUT", "/api/settings"), ("GET", "/api/settings"),
                  ("DELETE", "/api/meetings/{meeting_id}"), ("POST", "/api/meetings/{meeting_id}/export"),
                  ("GET", "/api/sharing"), ("PUT", "/api/sharing"), ("PATCH", "/api/meetings/{meeting_id}/shared"),
                  ("GET", "/api/files/audio/{filename}"), ("GET", "/openapi.json"), ("GET", "/docs")}
    assert must_block <= set(checked)


def test_whitelist_entries_match_real_routes():
    """白名單每一條都對應到真的路由（打錯字的白名單等於沒有開放，也可能誤開別的）"""
    from backend.api.viewer_gate import _match
    real = [(m, _concrete(p)) for m, p in _routes()]
    for rule in PUBLIC + VIEWER_ROUTES:
        assert any(_match([rule], m, p) for m, p in real), rule


def test_cross_site_request_rejected(enabled):
    c = _viewer()
    assert c.get("/api/meetings", headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.get("/api/meetings", headers={"Origin": "http://testserver"}).status_code == 200


def test_unauthenticated_websocket_rejected(enabled):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as e:
        with _viewer(login=False).websocket_connect("/ws/transcript"):
            pass
    assert e.value.code == 4401


# ── 只看得到分享的會議 ──────────────────────────

def test_viewer_sees_only_shared_meetings(enabled):
    a = _meeting("分享的", True)
    b = _meeting("沒分享的", False)
    v = _viewer()
    listed = v.get("/api/meetings").json()
    assert [m["id"] for m in listed["meetings"]] == [a] and listed["total"] == 1
    assert v.get(f"/api/meetings/{a}").status_code == 200
    assert v.get(f"/api/meetings/{a}/transcript").json()["segments"][0]["text"] == "第一句"
    for url in (f"/api/meetings/{b}", f"/api/meetings/{b}/transcript", f"/api/meetings/{b}/exports"):
        assert v.get(url).status_code == 404, url              # 與不存在相同，不透露
    assert [m["id"] for m in v.get("/api/chat/meetings").json()["meetings"]] == [a]
    host = _host().get("/api/meetings").json()["meetings"]
    assert {(m["id"], m["shared"]) for m in host} == {(a, True), (b, False)}


def test_chat_scope_limited_to_shared_meetings(enabled, monkeypatch):
    from backend.api import chat as chat_api
    a = _meeting("分享的", True)
    b = _meeting("沒分享的", False)
    seen = []
    monkeypatch.setattr(chat_api, "query_segments", lambda q, ids, n: seen.append(ids) or [])
    v = _viewer()

    def ask(ids, stream=False):
        return v.post("/api/chat", json={"messages": [{"role": "user", "content": "預算?"}],
                                         "meeting_ids": ids, "stream": stream})
    ask(None)
    ask(["ALL"])
    ask([a, b, "ALL"])
    assert seen == [[a], [a], [a]]
    r = ask([b])
    assert r.json()["reply"] == chat_api.NOT_SHARED_REPLY and len(seen) == 3
    assert chat_api.NOT_SHARED_REPLY in ask([b], stream=True).text
    _host().post("/api/chat", json={"messages": [{"role": "user", "content": "預算?"}], "meeting_ids": None})
    assert seen[-1] is None                                    # 主持人：全部會議（行為不變）


def test_chat_without_any_shared_meeting(enabled, monkeypatch):
    from backend.api import chat as chat_api
    _meeting("沒分享的", False)
    monkeypatch.setattr(chat_api, "query_segments", lambda *a: pytest.fail("不應檢索"))
    r = _viewer().post("/api/chat", json={"messages": [{"role": "user", "content": "?"}], "meeting_ids": None})
    assert r.json()["reply"] == chat_api.NOT_SHARED_REPLY


def test_viewer_downloads_only_exports_of_shared_meetings(enabled):
    from backend.core import export
    a = _meeting("分享的", True)
    b = _meeting("沒分享的", False)
    ea, eb = export.export_transcript(a), export.export_transcript(b)
    assert ea and eb
    v = _viewer()
    info = v.get(f"/api/meetings/{a}/exports").json()
    assert info["exported"] and info["txt_name"] == ea["txt_name"] and info["json_name"] == ea["json_name"]
    assert "第一句" in v.get(f"/api/meetings/{a}/download/{ea['txt_name']}").text
    assert v.get(f"/api/meetings/{a}/download/{ea['json_name']}").status_code == 200
    # 每場會議的檔案放在自己的資料夾（services/meeting_files.py）：同名檔案拿到的是這場自己的
    assert v.get(f"/api/meetings/{a}/download/{eb['txt_name']}").text == v.get(
        f"/api/meetings/{a}/download/{ea['txt_name']}").text
    assert v.get(f"/api/meetings/{a}/download/錄音.m4a").status_code == 404     # 只限逐字稿 txt / json
    assert "dir" not in info and "folder" not in info                          # 不透露伺服器上的路徑
    assert v.get(f"/api/meetings/{b}/download/{eb['txt_name']}").status_code == 404
    assert v.get(f"/api/meetings/{a}/download/..%5C..%5C.env").status_code == 404


def test_export_with_same_name_but_other_meeting_is_not_found(enabled):
    """匯出檔名由會議推得：同名檔案的 JSON 記錄的是別場會議時，不算這場的"""
    from backend.core import export
    a = _meeting("分享的", True)
    s = get_session()
    base = export.export_base_name(s.get(Meeting, a))
    s.close()
    (export.TRANSCRIPTS_DIR / f"{base}.json").write_text(json.dumps({"meeting": {"id": "other"}}), encoding="utf-8")
    assert _viewer().get(f"/api/meetings/{a}/exports").json() == {"exported": False}


def test_status_for_viewer(enabled, monkeypatch):
    a = _meeting("分享的", True)
    b = _meeting("沒分享的", False)
    v = _viewer()
    st = v.get("/api/status").json()
    assert st["recording_state"] == "idle" and "whisper_model" not in st and st["role"] == "viewer"
    monkeypatch.setattr(recording, "recording_state", lambda: "recording")
    monkeypatch.setattr(recording, "is_live", lambda: True)
    recording.init_pipeline()
    monkeypatch.setattr(recording, "current_meeting_id", b)
    st = v.get("/api/status").json()
    assert st["current_meeting_id"] is None and st["current_meeting_shared"] is False
    monkeypatch.setattr(recording, "current_meeting_id", a)
    st = v.get("/api/status").json()
    assert st["current_meeting_id"] == a and st["current_meeting_shared"] is True
    assert "whisper_model" in _host().get("/api/status").json()


# ── 即時推送 ──────────────────────────

class _FakeWS:
    def __init__(self):
        self.sent = []
        self.closed = None

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def close(self, code=1000):
        self.closed = code


def test_websocket_pushes_only_shared_meeting_events_to_viewers(enabled, monkeypatch):
    a = _meeting("分享的", True)
    b = _meeting("沒分享的", False)
    host_ws, viewer_ws = _FakeWS(), _FakeWS()
    monkeypatch.setattr(transcript_api, "_clients", {host_ws, viewer_ws})
    monkeypatch.setattr(transcript_api, "_viewers", {viewer_ws})
    _, token = sharing.login("1.2.3.4", PASSWORD, profile={"name": "甲"})
    monkeypatch.setattr(transcript_api, "_viewer_keys", {viewer_ws: sharing.session_key(token)})
    msgs = [
        {"type": "transcript", "meeting_id": a, "segment": {}},
        {"type": "transcript", "meeting_id": b, "segment": {}},
        {"type": "transcript_partial", "meeting_id": a},
        {"type": "device_error", "message": "x"},
        {"type": "record_control", "action": "start", "meeting_id": a},
        {"type": "post_transcription", "state": "running", "meeting_id": b},
        {"type": "meeting_stop", "meeting_id": "deleted-already", "shared": True},
        {"type": "meeting_stop", "meeting_id": b, "shared": False},
    ]

    async def run():
        for m in msgs:
            await transcript_api.broadcast_transcript(m)
    asyncio.run(run())
    assert len(host_ws.sent) == len(msgs)
    assert [(m["type"], m.get("meeting_id")) for m in viewer_ws.sent] == [
        ("transcript", a), ("transcript_partial", a), ("meeting_stop", "deleted-already")]


def test_viewer_websocket_cannot_report_record_status(enabled, monkeypatch):
    calls = []

    async def cb(msg):
        calls.append(msg)
    monkeypatch.setattr(transcript_api, "_on_record_status", cb)
    with _viewer().websocket_connect("/ws/transcript") as ws:
        ws.send_text(json.dumps({"type": "record_status", "recording": True}))
        ws.send_text("ping")
        while (msg := ws.receive_text()) != "pong":      # 先收到參與者人數的更新
            assert json.loads(msg)["type"] == "participants"
    assert calls == []


# ── 主持人 ──────────────────────────

def test_host_sharing_api_and_share_toggle(env):
    h = _host()
    st = h.get("/api/sharing").json()
    assert st["enabled"] is False and st["has_password"] is False and st["share_new_meetings"] is True
    assert h.put("/api/sharing", json={"enabled": True}).status_code == 400          # 沒密碼
    assert h.put("/api/sharing", json={"password": "short", "name": "測試者"}).status_code == 400  # pragma: allowlist secret
    r = h.put("/api/sharing", json={"password": PASSWORD, "share_new_meetings": False})
    assert r.status_code == 200 and r.json()["has_password"] and r.json()["share_new_meetings"] is False
    b = _meeting("沒分享的", False)
    assert h.patch(f"/api/meetings/{b}/shared", json={"shared": True}).json()["shared"] is True
    assert h.get(f"/api/meetings/{b}").json()["shared"] is True
    assert h.patch("/api/meetings/nope/shared", json={"shared": True}).status_code == 404
    assert h.post("/api/auth/login", json={"password": PASSWORD, "name": "測試者"}).status_code == 400   # 主持人不需登入


def test_sharing_api_rejects_viewer_even_without_gate(enabled):
    """守門層之外，處理函式本身也擋檢視者（縱深防禦）"""
    from starlette.requests import Request
    from fastapi import HTTPException
    from backend.api import auth
    req = Request({"type": "http", "method": "GET", "path": "/api/sharing", "headers": [],
                   sharing.ROLE_KEY: sharing.VIEWER})
    with pytest.raises(HTTPException) as e:
        auth.get_sharing(req)
    assert e.value.status_code == 403


# ── 資料庫升級、新會議的分享預設 ──────────────────────────

def test_old_database_gets_shared_column(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from backend.db import database
    engine = create_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE meetings (id VARCHAR(36) PRIMARY KEY, title VARCHAR(200))"))
        conn.execute(text("INSERT INTO meetings (id, title) VALUES ('m1', '舊會議')"))
    database._add_missing_columns(engine)
    database._add_missing_columns(engine)                      # 第二次不重複加
    assert "shared" in {c["name"] for c in inspect(engine).get_columns("meetings")}
    with engine.begin() as conn:
        assert conn.execute(text("SELECT shared FROM meetings WHERE id='m1'")).scalar() == 0
    engine.dispose()


def _fake_recording(monkeypatch):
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
    events = []

    async def broadcast(msg):
        events.append(msg)
    monkeypatch.setattr(transcript_api, "broadcast_transcript", broadcast)
    return events


@pytest.mark.parametrize("share_new", [True, False])
def test_new_recording_uses_share_default_and_stop_is_announced(env, monkeypatch, share_new):
    events = _fake_recording(monkeypatch)
    sharing.update(share_new=share_new)

    async def run():
        r = await recording.start_local_recording({})
        mid = r["meeting_id"]
        s = get_session()
        s.add(TranscriptSegment(meeting_id=mid, speaker_id="local_mic", speaker_name="我", text="你好", timestamp=1.0))
        s.commit()
        s.close()
        stopped = await recording.stop_local_recording()
        return mid, stopped
    mid, stopped = asyncio.run(run())
    s = get_session()
    assert s.get(Meeting, mid).shared is share_new
    s.close()
    stop = [e for e in events if e["type"] == "meeting_stop"]
    assert stop == [{"type": "meeting_stop", "meeting_id": mid, "shared": share_new, "empty": False, "pending": 0}]


def test_empty_recording_stop_still_announced_with_shared_flag(env, monkeypatch):
    """沒有內容的會議停止後被刪除：停止通知仍帶停止前的分享狀態，檢視者畫面才會結束錄音狀態"""
    events = _fake_recording(monkeypatch)

    async def run():
        r = await recording.start_local_recording({})
        await recording.stop_local_recording()
        return r["meeting_id"]
    mid = asyncio.run(run())
    stop = [e for e in events if e["type"] == "meeting_stop"]
    assert stop and stop[0]["meeting_id"] == mid and stop[0]["shared"] is True and stop[0]["empty"] is True


def test_stop_with_unfinished_correction_still_returns(env, monkeypatch):
    """AI 校正在停止等待時間內沒做完：原本「還沒轉的句數」被進行中的校正工作蓋掉，會議誤標為處理中、回傳無法轉成 JSON"""
    _fake_recording(monkeypatch)
    monkeypatch.setattr(recording, "CORRECTION_WAIT_ON_STOP_SEC", 0.05)

    async def run():
        r = await recording.start_local_recording({})
        mid = r["meeting_id"]
        s = get_session()
        s.add(TranscriptSegment(meeting_id=mid, speaker_id="local_mic", speaker_name="我", text="原文", timestamp=1.0))
        s.commit()
        s.close()
        task = asyncio.create_task(asyncio.sleep(1))
        recording._pending_corrections.add(task)
        task.add_done_callback(recording._pending_corrections.discard)
        stopped = await recording.stop_local_recording()
        task.cancel()
        return mid, stopped
    mid, stopped = asyncio.run(run())
    json.dumps(stopped)
    assert stopped["ok"] and "pending" not in stopped
    s = get_session()
    assert s.get(Meeting, mid).status == "completed"
    s.close()


def test_uploaded_file_meeting_is_not_shared(env):
    from backend.services import file_transcription
    mid = file_transcription._create_meeting("訪談.mp3")
    s = get_session()
    assert s.get(Meeting, mid).shared is False
    s.close()


# ── 共用入口實際啟動 ──────────────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_listener_starts_serves_viewers_and_stops(env):
    import httpx
    port = _free_port()
    sharing.update(password=PASSWORD, port=port)
    sharing.update(enabled=True)

    async def run():
        st = await sharing.apply_listener(app)
        assert st["running"] and st["error"] is None
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            assert (await c.get("/api/meetings")).status_code == 401
            assert 'content="viewer"' in (await c.get("/")).text
            assert (await c.post("/api/auth/login", json={"password": PASSWORD, "name": "測試者"})).status_code == 200
            assert (await c.get("/api/meetings")).status_code == 200
            assert (await c.post("/api/local-recording/stop")).status_code == 403
        await sharing.stop_listener()
        assert not sharing.status()["running"]
    asyncio.run(run())
    with socket.socket() as s:                                # port 已釋放
        s.bind(("127.0.0.1", port))


def test_listener_port_in_use_reports_error_without_crashing(env):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    port = blocker.getsockname()[1]
    sharing.update(password=PASSWORD, port=port)
    sharing.update(enabled=True)
    try:
        st = asyncio.run(sharing.apply_listener(app))
        assert not st["running"] and str(port) in st["error"]
    finally:
        blocker.close()
