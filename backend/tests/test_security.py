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


# ── 前端：外部資料插入 HTML 前必須跳脫 ──────────────────────

def _index_html_lines():
    from pathlib import Path
    return (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(encoding="utf-8").splitlines()


def test_frontend_escapes_external_data_in_html():
    """逐字稿、說話者、AI 回覆、檔名、會議標題、視窗標題等插入 HTML 時要經過 esc()：
    原本直接拼進 innerHTML，內容中的 <img onerror=…> 會被執行，可藉此改掉 AI 服務網址、竊取金鑰"""
    import re
    fields = (r"(?:text|speaker_name|speaker|name|title|message|process|summary|url|channel_name"
              r"|detail|content|time|size_display|id|type)")
    tpl = re.compile(r"\$\{\s*(?!esc\()(?:[A-Za-z_]\w*\.)+" + fields + r"\b[^}]*\}")
    cat = re.compile(r"\+\s*\(?\s*(?!esc\()(?!this\.dataset\.)(?:[A-Za-z_]\w*\.)+" + fields + r"\b(?!\s*\()")
    bad = []
    for i, line in enumerate(_index_html_lines(), 1):
        if "<" not in line or "textContent" in line or line.strip().startswith("//"):
            continue
        bad += [f"{i}: {m.group(0)}" for rx in (tpl, cat) for m in rx.finditer(line)]
    assert not bad, "未跳脫就插入 HTML：\n" + "\n".join(bad)


def test_frontend_chat_question_and_reply_are_escaped():
    src = "\n".join(_index_html_lines())
    assert "function esc(" in src
    assert "fullReply.replace(" not in src.replace("esc(fullReply).replace(", "")   # AI 回答
    assert "answerEl.innerHTML = esc(text).replace(" in src                          # AI 回答（renderReply）
    assert "'<div class=\"chat-q\">Q：' + esc(q) +" in src                           # 使用者的問題
    assert "'<div class=\"summary-item\">' + esc(l) +" in src                       # 匯出摘要


def test_frontend_file_urls_are_built_from_encoded_names():
    """檔案播放 / 下載網址由前端以 encodeURIComponent 組成：
    後端回傳的 url 未編碼，檔名含 # 時被當成網址片段而 404；也確保一定是 /api/files/ 路徑"""
    src = "\n".join(_index_html_lines())
    assert "f.url" not in src
    assert "'/api/files/' + encodeURIComponent(f.type) + '/' + encodeURIComponent(f.name)" in src
