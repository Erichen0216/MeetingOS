"""
外出連線（services/tunnel.py、api/viewer_gate.py 的外部入口；.claude/SPEC-2026-12-13-external-access.md）

- 用模擬的 cloudflared（Python 腳本，照 cloudflared 的輸出格式印出網址與連線訊息），不連 Cloudflare
- 開啟 / 關閉、解析臨時網址、固定網址的金鑰只經環境變數傳遞、cloudflared 意外結束時顯示錯誤
- 外部入口：相信 CF-Connecting-IP、Secure cookie、外部登入總量鎖定、臨時網址的頁面不用串流
- 區網入口不相信偽造的 CF-Connecting-IP
- 密碼不到 12 個字、未開區網共用、固定網址沒金鑰 → 不能開啟；關閉區網共用 → 一併關閉
- 下載 cloudflared：SHA256 不符刪除、相符才放進 tools 資料夾
"""

import asyncio
import hashlib
import io
import json
import socket
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.config as config
from backend.api.viewer_gate import ViewerGate
from backend.db.database import init_db
from backend.main import app
from backend.services import sharing, tunnel

LONG_PW = "correct-horse-battery-1"   # pragma: allowlist secret（測試用的假密碼，12 個字以上）
WRONG_PW = "wrong"                     # pragma: allowlist secret（測試用的錯誤密碼）
SHORT_PW = "short-pw-9"                # pragma: allowlist secret（測試用的假密碼，不到 12 個字）
FAKE_TOKEN = "eyJhIjoiZmFrZS1hY2NvdW50IiwidCI6ImZha2UtdHVubmVsIiwicyI6ImZha2Utc2VjcmV0In0"  # pragma: allowlist secret

FAKE_CLOUDFLARED = r'''
import os, sys, time, json
mode = os.environ.get("FAKE_CF", "quick")
with open(os.environ["FAKE_CF_LOG"], "w", encoding="utf-8") as f:
    json.dump({"argv": sys.argv[1:], "token_env": os.environ.get("TUNNEL_TOKEN")}, f)
def say(s):
    sys.stdout.write("2026-12-13T01:02:03Z INF " + s + "\n"); sys.stdout.flush()
if mode == "die":
    sys.stdout.write("2026-12-13T01:02:03Z ERR failed to request quick Tunnel: network unreachable\n")
    sys.stdout.flush()
    sys.exit(1)
say("Requesting new quick Tunnel on trycloudflare.com...")
if mode == "quick":
    say("|  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |")
    say("|  https://fancy-words-here-test.trycloudflare.com                                           |")
say("Registered tunnel connection connIndex=0 connection=abc event=0 ip=198.41.200.13 location=tpe01 protocol=quic")
while True:
    time.sleep(0.2)
'''


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BACKEND_ROOT", tmp_path)
    monkeypatch.setattr(sharing, "_sessions", {})
    monkeypatch.setattr(sharing, "_fails", {})
    monkeypatch.setattr(sharing, "_ext_fails", [])
    monkeypatch.setattr(sharing, "_ext_lock_until", 0.0)
    monkeypatch.setattr(tunnel, "START_WAIT_SEC", 15)
    init_db()
    fake = tmp_path / "fake_cloudflared.py"
    fake.write_text(FAKE_CLOUDFLARED, encoding="utf-8")
    monkeypatch.setattr(tunnel, "_command", lambda: [sys.executable, str(fake)])
    monkeypatch.setenv("FAKE_CF_LOG", str(tmp_path / "fake_cf.json"))
    monkeypatch.setenv("FAKE_CF", "quick")
    yield tmp_path
    # 測試的事件迴圈已結束（外部入口的工作也一起取消）：直接結束模擬程式並清掉狀態
    p = tunnel._proc
    if p is not None and p.poll() is None:
        p.kill()
        p.wait(5)
    tunnel._proc = tunnel._server = tunnel._server_task = None
    tunnel._state.update(state="off", url="", error="", mode="")
    tunnel._download.update(state="idle", error="", done_bytes=0, total_bytes=0)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _enable(pw=LONG_PW, **tunnel_kw):
    sharing.update(password=pw, port=_free_port())
    sharing.update(enabled=True)
    sharing.update_tunnel(port=_free_port(), **tunnel_kw)


def _fake_log(env) -> dict:
    return json.loads((env / "fake_cf.json").read_text(encoding="utf-8"))


# ── 開啟 / 關閉 ──────────────────────────

def test_quick_tunnel_serves_external_viewers_then_stops(env):
    _enable()
    port = sharing.load()["tunnel_port"]

    async def run():
        st = await tunnel.start(app)
        assert st["state"] == "running", st
        assert st["url"] == "https://fancy-words-here-test.trycloudflare.com"
        argv = _fake_log(env)["argv"]
        assert argv[:2] == ["tunnel", "--no-autoupdate"] and f"http://127.0.0.1:{port}" in argv
        hdr = {"CF-Connecting-IP": "203.0.113.7"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=hdr) as c:
            page = await c.get("/")
            assert 'content="viewer"' in page.text and 'data-nostream="1"' in page.text
            assert page.headers["x-frame-options"] == "DENY"
            assert (await c.get("/api/meetings")).status_code == 401
            r = await c.post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"})
            assert r.status_code == 200
            assert "secure" in r.headers["set-cookie"].lower()      # 通道是 HTTPS → Secure cookie
            # Secure cookie 不會在 http 連線自動送出（瀏覽器那端是 HTTPS）→ 測試手動帶上
            ck = {"Cookie": f"{sharing.COOKIE}={r.cookies[sharing.COOKIE]}"}
            assert (await c.get("/api/meetings", headers=ck)).status_code == 200
            assert (await c.post("/api/local-recording/stop", headers=ck)).status_code == 403
            assert (await c.get("/api/sharing", headers=ck)).status_code == 403   # 外部的人不能改共用設定
            # Host 被改成本機位址時：通道的公開網址仍算同源；其他網站一律拒絕
            pub = {"Origin": "https://fancy-words-here-test.trycloudflare.com"}
            assert (await c.post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"}, headers=pub)).status_code == 200
            evil = {"Origin": "https://evil.example"}
            assert (await c.post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"}, headers=evil)).status_code == 403
        await tunnel.stop()
        assert tunnel.status()["state"] == "off"
    asyncio.run(run())
    with socket.socket() as s:                       # 外部入口的 port 已釋放
        s.bind(("127.0.0.1", port))


def test_external_listener_binds_localhost_only(env):
    _enable()
    port = sharing.load()["tunnel_port"]

    async def run():
        await tunnel.start(app)
        sock = tunnel._server.servers[0].sockets[0]
        assert sock.getsockname()[0] == "127.0.0.1"   # 區網連不到：只有 cloudflared 從本機轉送
        await tunnel.stop()
    asyncio.run(run())
    assert port


def test_named_tunnel_passes_token_by_env_not_command_line(env, monkeypatch):
    monkeypatch.setenv("FAKE_CF", "named")
    _enable(mode="named", token=FAKE_TOKEN, hostname="https://Meeting.Example.com/")

    async def run():
        st = await tunnel.start(app)
        assert st["state"] == "running" and st["url"] == "https://meeting.example.com"
        log = _fake_log(env)
        assert log["token_env"] == FAKE_TOKEN
        assert FAKE_TOKEN not in " ".join(log["argv"]) and "run" in log["argv"]
        page = await httpx.AsyncClient(base_url=f"http://127.0.0.1:{sharing.load()['tunnel_port']}").get("/")
        assert 'data-nostream="0"' in page.text      # 固定網址支援串流
        await tunnel.stop()
    asyncio.run(run())


def test_token_never_returned_by_api(env):
    _enable(mode="named", token=FAKE_TOKEN)
    body = TestClient(app).get("/api/sharing").text
    assert FAKE_TOKEN not in body
    assert json.loads(body)["external"]["has_token"] is True


def test_cloudflared_exit_reports_error(env, monkeypatch):
    monkeypatch.setenv("FAKE_CF", "die")
    _enable()

    async def run():
        st = await tunnel.start(app)
        assert st["state"] == "error" and "network unreachable" in st["error"]
        # 關閉區網共用：錯誤狀態也一起清掉
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as host:
            r = await host.put("/api/sharing", json={"enabled": False})
            assert r.json()["external"]["state"] == "off"
    asyncio.run(run())


@pytest.mark.parametrize("setup, msg", [
    (lambda: sharing.update(password=LONG_PW), "區網共用"),
    (lambda: _enable(pw=SHORT_PW), "12"),
    (lambda: _enable(mode="named"), "通道金鑰"),
])
def test_cannot_start_without_requirements(env, setup, msg):
    setup()
    with pytest.raises(ValueError, match=msg):
        asyncio.run(tunnel.start(app))
    assert tunnel.status()["state"] == "off"


def test_missing_binary_reports_download_hint(env, monkeypatch):
    _enable()
    monkeypatch.setattr(tunnel, "_command", lambda: None)
    with pytest.raises(ValueError, match="下載 cloudflared"):
        asyncio.run(tunnel.start(app))


def test_password_long_flag_set_on_change(env):
    sharing.update(password=SHORT_PW)
    assert sharing.load()["pw_long"] is False
    sharing.update(password=LONG_PW)
    assert sharing.load()["pw_long"] is True
    assert "pw_long" not in TestClient(app).get("/api/sharing").json()   # 不經 API 透露


def test_disabling_sharing_or_short_password_stops_tunnel(env):
    _enable()

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as host:
            assert (await tunnel.start(app))["state"] == "running"
            r = await host.put("/api/sharing", json={"password": SHORT_PW, "name": "測試者"})
            assert r.status_code == 200 and r.json()["external"]["state"] == "off"
            sharing.update(password=LONG_PW)
            assert (await tunnel.start(app))["state"] == "running"
            r = await host.put("/api/sharing", json={"enabled": False})
            assert r.json()["external"]["state"] == "off"
    asyncio.run(run())


def test_tunnel_settings_validation(env):
    _enable()
    lan_port = sharing.load()["port"]
    for kw in ({"mode": "ftp"}, {"token": "abc def"}, {"hostname": "not a host"}, {"port": 80},
               {"port": lan_port}):
        with pytest.raises(ValueError):
            sharing.update_tunnel(**kw)
    with pytest.raises(ValueError):
        sharing.update(port=sharing.load()["tunnel_port"])
    sharing.update_tunnel(token="")                   # 清除金鑰
    assert sharing.load()["tunnel_token"] is None


def test_host_tunnel_api(env):
    _enable()
    c = TestClient(app)
    r = c.put("/api/sharing/tunnel", json={"mode": "named", "hostname": "x"})
    assert r.status_code == 400
    r = c.put("/api/sharing/tunnel", json={"mode": "named", "hostname": "meet.example.org", "token": FAKE_TOKEN})
    assert r.status_code == 200 and r.json()["external"]["config_mode"] == "named"
    assert r.json()["external"]["hostname"] == "meet.example.org"
    assert c.post("/api/sharing/tunnel/stop").status_code == 200


def test_leftover_cloudflared_from_crash_is_stopped(env):
    _enable()

    async def run():
        await tunnel.start(app)
        return tunnel._proc
    proc = asyncio.run(run())
    # 模擬當機：程式沒有關閉通道就結束（狀態留在記憶體以外，只剩記錄檔）
    tunnel._proc = tunnel._server = tunnel._server_task = None
    assert proc.poll() is None
    assert tunnel.kill_leftover() is True
    proc.wait(5)
    assert proc.poll() is not None
    assert not (env / "data" / "tools" / "cloudflared.pid").exists()


def test_leftover_record_does_not_kill_other_process(env):
    import subprocess
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        rec = env / "data" / "tools" / "cloudflared.pid"
        rec.parent.mkdir(parents=True)
        # 程序編號相同但建立時間不同（編號被其他程式重複使用）→ 不能結束它
        rec.write_text(json.dumps({"pid": other.pid, "created": 1.0}), encoding="utf-8")
        assert tunnel.kill_leftover() is False
        assert other.poll() is None
    finally:
        other.kill()


# ── 外部入口的來源 IP 與鎖定 ──────────────────────────

def _gate(external=""):
    return TestClient(ViewerGate(app, external=external))


def test_external_gate_locks_per_cf_ip(env):
    _enable()
    c = _gate("quick")
    for _ in range(sharing.MAX_FAILS):
        c.post("/api/auth/login", json={"password": WRONG_PW, "name": "測試者"}, headers={"CF-Connecting-IP": "198.51.100.1"})
    locked = c.post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"}, headers={"CF-Connecting-IP": "198.51.100.1"})
    assert locked.status_code == 429
    other = c.post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"}, headers={"CF-Connecting-IP": "198.51.100.2"})
    assert other.status_code == 200                   # 別人不受影響


def test_external_gate_ignores_invalid_cf_ip(env):
    _enable()
    c = _gate("quick")
    for i in range(sharing.MAX_FAILS):               # 標頭不是合法 IP：共用同一個鎖定計數
        c.post("/api/auth/login", json={"password": WRONG_PW, "name": "測試者"}, headers={"CF-Connecting-IP": f"x{i}"})
    assert c.post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"},
                  headers={"CF-Connecting-IP": "nonsense"}).status_code == 429


def test_lan_gate_ignores_spoofed_cf_ip(env):
    _enable()
    c = _gate("")
    for i in range(sharing.MAX_FAILS):               # 區網的人換假標頭也逃不過鎖定
        c.post("/api/auth/login", json={"password": WRONG_PW, "name": "測試者"}, headers={"CF-Connecting-IP": f"198.51.100.{i}"})
    r = c.post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"}, headers={"CF-Connecting-IP": "198.51.100.99"})
    assert r.status_code == 429
    page = c.get("/")
    assert 'data-nostream="0"' in page.text and page.headers["x-frame-options"] == "DENY"


def test_external_global_lock_across_ips(env):
    _enable()
    c = _gate("quick")
    for i in range(sharing.EXT_MAX_FAILS):
        c.post("/api/auth/login", json={"password": WRONG_PW, "name": "測試者"}, headers={"CF-Connecting-IP": f"203.0.113.{i}"})
    r = c.post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"}, headers={"CF-Connecting-IP": "192.0.2.50"})
    assert r.status_code == 429                       # 外部全部暫停
    lan = _gate("").post("/api/auth/login", json={"password": LONG_PW, "name": "測試者"})
    assert lan.status_code == 200                     # 區網不受影響


# ── 下載 cloudflared ──────────────────────────

class _Resp(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _fake_github(monkeypatch, content: bytes, digest: str):
    release = {"assets": [{"name": tunnel.ASSET_NAME or "cloudflared-windows-amd64.exe", "size": len(content),
                           "digest": digest,
                           "browser_download_url": "https://github.com/cloudflare/cloudflared/releases/x.exe"}]}
    monkeypatch.setattr(tunnel, "ASSET_NAME", "cloudflared-windows-amd64.exe")

    def get(url, timeout=30):
        return _Resp(json.dumps(release).encode() if url == tunnel.RELEASE_API else content)
    monkeypatch.setattr(tunnel, "_http_get", get)


def test_download_verifies_sha256(env, monkeypatch):
    content = b"MZ fake cloudflared binary"
    _fake_github(monkeypatch, content, "sha256:" + hashlib.sha256(content).hexdigest())
    tunnel._download.update(state="running")
    tunnel._download_worker()
    assert tunnel._download["state"] == "done"
    assert (env / "data" / "tools" / "cloudflared.exe").read_bytes() == content


def test_download_rejects_wrong_sha256(env, monkeypatch):
    _fake_github(monkeypatch, b"tampered", "sha256:" + "0" * 64)
    tunnel._download.update(state="running")
    tunnel._download_worker()
    assert tunnel._download["state"] == "error" and "SHA256" in tunnel._download["error"]
    assert not list((env / "data" / "tools").glob("cloudflared*"))
