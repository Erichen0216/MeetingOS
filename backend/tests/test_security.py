"""
安全性測試：下載端點路徑跳脫、跨站請求
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.core.safe_path import safe_child


# ── safe_child ──────────────────────────────

@pytest.mark.parametrize("name", [
    "..", ".", "", "..\\..\\.env", "../../.env", "..\\.env", "sub/file.txt",
    "C:\\Windows\\win.ini", "C:file.txt", "a\0b.txt",
])
def test_safe_child_rejects(tmp_path, name):
    assert safe_child(tmp_path, name) is None


@pytest.mark.parametrize("name", ["local_20261201_172653.txt", "會議 紀錄.json", "a..b.txt", ".hidden"])
def test_safe_child_accepts_plain_names(tmp_path, name):
    p = safe_child(tmp_path, name)
    assert p is not None and p.parent == tmp_path.resolve()


# ── API ─────────────────────────────────────

@pytest.fixture(scope="module")
def client():
    from backend.main import app
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize("url", [
    "/api/meetings/x/download/..%5C..%5C.env",        # 實測可讀到 backend/.env 的路徑
    "/api/meetings/x/download/..%5C..%5Cconfig.py",
    "/api/meetings/x/download/..",
    "/api/files/transcript/..%5C..%5C.env",
    "/api/files/audio/..",
    "/api/files/video/..%5C..%5C.env",
])
def test_download_traversal_blocked(client, url):
    r = client.get(url)
    assert r.status_code == 404
    assert "LLM_API_KEY" not in r.text


@pytest.mark.parametrize("url", ["/api/files/audio/..", "/api/files/transcript/..%5C..%5C.env"])
def test_delete_traversal_blocked(client, url):
    assert client.delete(url).status_code == 404


def test_cross_site_http_rejected(client):
    r = client.get("/api/status", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert r.json()["detail"] == "拒絕跨站請求"
    r = client.post("/api/local-recording/stop", headers={"Origin": "http://localhost:9999"})
    assert r.status_code == 403
    assert client.get("/api/status", headers={"Origin": "null"}).status_code == 403


def test_same_origin_and_no_origin_allowed(client):
    assert client.get("/api/status").status_code == 200                                     # 無 Origin
    assert client.get("/api/status", headers={"Origin": "http://testserver"}).status_code == 200  # 同源
    assert "access-control-allow-origin" not in client.get("/api/status").headers           # 不再開放 CORS


def test_cross_site_websocket_rejected(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/transcript", headers={"Origin": "https://evil.example"}) as ws:
            ws.receive_text()


def test_same_origin_websocket_allowed(client):
    with client.websocket_connect("/ws/transcript", headers={"Origin": "http://testserver"}) as ws:
        ws.send_text("ping")
        assert ws.receive_text() == "pong"
