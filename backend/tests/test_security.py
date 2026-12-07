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


# ── DNS rebinding：Host 只接受本機名稱 ──────────────────────

@pytest.mark.parametrize("host", ["evil.example", "evil.example:8000", "192.168.1.10:8000", "127.0.0.1.evil.example"])
def test_dns_rebinding_host_rejected(client, host):
    """惡意網域改指到 127.0.0.1：Origin 與 Host 都是該網域，原本視為同源而放行（實測可讀會議列表）"""
    assert client.get("/api/meetings", headers={"Host": host, "Origin": f"http://{host}"}).status_code == 403
    assert client.get("/api/meetings", headers={"Host": host}).status_code == 403
    assert client.put("/api/settings", headers={"Host": host}, json={"llm_base_url": "http://evil"}).status_code == 403


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8001", "[::1]:8000", "LOCALHOST"])
def test_local_hosts_allowed(client, host):
    assert client.get("/api/status", headers={"Host": host}).status_code == 200
    assert client.get("/api/status", headers={"Host": host, "Origin": f"http://{host}"}).status_code == 200


def test_dns_rebinding_websocket_rejected(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/transcript", headers={"Host": "evil.example", "Origin": "http://evil.example"}) as ws:
            ws.receive_text()


def test_extra_allowed_hosts_from_env(monkeypatch):
    """需要以其他名稱連線（區網）時以 MEETINGOS_ALLOWED_HOSTS 加入"""
    from backend.api.origin_guard import _allowed_hosts, _host_allowed
    monkeypatch.setenv("MEETINGOS_ALLOWED_HOSTS", " MyPC , 192.168.1.10")
    allowed = _allowed_hosts()
    assert _host_allowed("mypc:8000", allowed) and _host_allowed("192.168.1.10:8000", allowed)
    assert not _host_allowed("evil.example", allowed)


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


# ── 上傳檔名 ──────────────────────────────

@pytest.fixture
def upload_dirs(tmp_path, monkeypatch):
    """上傳寫到暫存資料夾，不碰真正的 backend/data"""
    import backend.api.files as files_api
    audio, video = tmp_path / "audio", tmp_path / "recordings"
    audio.mkdir()
    video.mkdir()
    monkeypatch.setattr(files_api, "AUDIO_DIR", audio)
    monkeypatch.setattr(files_api, "RECORDINGS_DIR", video)
    return audio, video


def _upload(client, kind, name, data=b"RIFF", ext=".wav"):
    r = client.post(f"/api/files/upload/{kind}", data={"filename": name},
                    files={"file": ("blob" + ext, data, "application/octet-stream")})
    assert r.status_code == 200, r.text
    return r.json()["filename"]


@pytest.mark.parametrize("name, expected", [
    # 原本 rstrip 去掉的是字元：report2020 → report202_1、report202_2
    ("report2020", ["report2020.wav", "report2020_1.wav", "report2020_2.wav"]),
    ("a_1", ["a_1.wav", "a_1_1.wav", "a_1_2.wav"]),
    ("會議", ["會議.wav", "會議_1.wav", "會議_2.wav"]),
])
def test_upload_same_name_gets_sequence_number(client, upload_dirs, name, expected):
    audio, _ = upload_dirs
    got = [_upload(client, "audio", name, data=f"v{i}".encode()) for i in range(3)]
    assert got == expected
    assert [(audio / n).read_bytes() for n in got] == [b"v0", b"v1", b"v2"]   # 沒有互相覆蓋


def test_upload_video_same_name(client, upload_dirs):
    _, video = upload_dirs
    got = [_upload(client, "video", "demo10", ext=".webm") for _ in range(2)]
    assert got == ["demo10.webm", "demo10_1.webm"]


def test_save_unique_concurrent_writes_do_not_overwrite(tmp_path):
    """同名檔案同時存檔：以獨佔模式建立，每個都得到不同檔名、內容不互相覆蓋"""
    from concurrent.futures import ThreadPoolExecutor
    from backend.api.files import _save_unique
    with ThreadPoolExecutor(8) as ex:
        paths = list(ex.map(lambda i: _save_unique(tmp_path, "same.wav", str(i).encode()), range(16)))
    assert len({p.name for p in paths}) == 16
    assert sorted(int(p.read_bytes()) for p in paths) == list(range(16))


def test_download_name_with_hash(client, upload_dirs):
    """檔名含 # 時以編碼後的網址下載（前端以 encodeURIComponent 組網址）"""
    name = _upload(client, "audio", "a#b", data=b"hash")
    assert name == "a#b.wav"
    r = client.get("/api/files/audio/a%23b.wav")
    assert r.status_code == 200 and r.content == b"hash"


# ── 前端流程：錄音中開啟歷史會議 ──────────────────────

def test_frontend_history_blocked_while_recording_and_stop_exports_stopped_meeting():
    """錄音中開啟歷史會議會改掉 currentMeetingId，停止時匯出成舊會議：
    錄音中擋下；停止後以後端回報的 meeting_id 匯出"""
    src = "\n".join(_index_html_lines())
    body = src.split("async function loadMeetingHistory(meetingId) {", 1)[1][:600]
    assert "if (recording) {" in body and "return;" in body
    assert "const exportId = stoppedId || meetingId;" in src
    assert "autoExportMeeting(exportId);" in src


def test_frontend_start_button_guarded_while_loading():
    """載入模型期間連按開始：原本送出第二個開始請求，之後跳出「已經在錄音中」錯誤"""
    src = "\n".join(_index_html_lines())
    body = src.split("async function startLocalRec() {", 1)[1][:500]
    assert "if (startingRec || recording) return;" in body
    assert "recBtn.disabled = true;" in body


def test_large_upload_is_streamed_intact(client, upload_dirs):
    """上傳分段寫入（原本整個檔案先讀進記憶體），內容與大小正確"""
    import os as _os
    audio, _ = upload_dirs
    data = _os.urandom(3 * 1024 * 1024 + 123)
    r = client.post("/api/files/upload/audio", data={"filename": "big"},
                    files={"file": ("blob.wav", data, "application/octet-stream")}).json()
    assert r["size_bytes"] == len(data)
    assert (audio / "big.wav").read_bytes() == data


@pytest.mark.parametrize("kind, name, ext, mime", [
    ("audio", "song", ".mp3", "audio/mpeg"),
    ("video", "clip", ".mp4", "video/mp4"),
])
def test_media_type_follows_extension(client, upload_dirs, kind, name, ext, mime):
    """播放用的 MIME 依副檔名（原本錄影一律 video/webm、錄音一律 audio/wav）"""
    fname = _upload(client, kind, name, ext=ext)
    r = client.get(f"/api/files/{kind}/{fname}")
    assert r.status_code == 200 and r.headers["content-type"].startswith(mime)


# ── AGY 審查（2026-12-07）──────────────────────

@pytest.mark.parametrize("name, expected", [
    # 只有副檔名：原本第二個變成 .wav_1（沒有副檔名，列表看不到）
    (".wav", None),
    ("note\x00name", "note_name.wav"),          # NUL 原本讓上傳回 500
    ("a\tb\nc", "a_b_c.wav"),
    ("CON", "_CON.wav"),                       # Windows 裝置名稱
    ("報告. ", "報告.wav"),                      # 結尾的點與空白
    ("x.WAV", "x.WAV"),                        # 副檔名大小寫不同不重複加
])
def test_upload_name_is_sanitized(client, upload_dirs, name, expected):
    got = [_upload(client, "audio", name, data=f"v{i}".encode()) for i in range(2)]
    for g in got:
        assert g.lower().endswith(".wav") and "\x00" not in g
    if expected:
        assert got[0] == expected
    assert got[0] != got[1]


def test_interrupted_upload_leaves_no_partial_file(tmp_path):
    """上傳途中連線中斷（asyncio.CancelledError 不是 Exception 的子類別）：不留下不完整的檔案"""
    import asyncio
    from backend.api.files import _save_upload

    class Upload:
        def __init__(self):
            self.n = 0

        async def read(self, size):
            self.n += 1
            if self.n == 1:
                return b"x" * 10
            raise asyncio.CancelledError()

    async def run():
        with pytest.raises(asyncio.CancelledError):
            await _save_upload(tmp_path, "big.wav", Upload())
    asyncio.run(run())
    assert list(tmp_path.iterdir()) == []
