"""
會議資料夾、錄音檔、錄影（services/meeting_files.py、services/media.py、api/media.py；
.claude/SPEC-2026-12-13-recording-and-folders.md）

- 資料夾：命名（時間＋名稱、預設名稱只用時間、去掉不合法字元、重名加序號）、改名、刪除只刪程式產生的檔案
- 匯出寫進會議資料夾（含人員進出紀錄 CSV）；舊的匯出檔仍找得到
- 錄音：兩軌對齊混音、AAC 編碼、時間長度、暫存刪除、不保留時刪除
- 錄影：開始（offset）、分段上傳、結束、合併錄音中對應的時段、停止後的上傳被拒絕、當機後補做
- 播放檔案支援 Range；檢視者不能用；設定輸出資料夾
用 PyAV 產生測試影片（h264 fMP4、VP8 webm），不需要瀏覽器。
"""

import json
import uuid
from datetime import datetime
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pytest
from fastapi.testclient import TestClient

import backend.config as config
from backend.api.viewer_gate import ViewerGate
from backend.db.database import get_session, init_db
from backend.db.models import Meeting, MeetingAttendance, TranscriptSegment
from backend.main import app
from backend.services import media, meeting_files, presence, recording, sharing

RATE = 16000


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BACKEND_ROOT", tmp_path)
    monkeypatch.delenv("MEETING_OUTPUT_DIR", raising=False)
    monkeypatch.setattr(media, "_spool", {})
    monkeypatch.setattr(recording, "current_meeting_id", None)
    presence.reset()
    init_db()
    s = get_session()
    for model in (MeetingAttendance, TranscriptSegment, Meeting):
        s.query(model).delete()
    s.commit()
    s.close()
    return tmp_path


def _meeting(title="本機錄音 — 14:30", started=datetime(2026, 12, 13, 6, 30, 0), status="completed", segs=("你好",)):
    s = get_session()
    m = Meeting(id=str(uuid.uuid4()), title=title, platform="local", channel_name="local", status=status,
                started_at=started)
    s.add(m)
    s.commit()
    for i, text in enumerate(segs):
        s.add(TranscriptSegment(meeting_id=m.id, speaker_id="local_mic", speaker_name="我", text=text, timestamp=i * 2.0))
    s.commit()
    mid = m.id
    s.close()
    return mid


def _folder(mid):
    s = get_session()
    try:
        return meeting_files.get_folder(s.get(Meeting, mid))
    finally:
        s.close()


# ── 資料夾 ──────────────────────────

def test_folder_name_uses_local_time_and_title(env):
    from backend.core.timeutil import to_local
    started = datetime(2026, 12, 13, 6, 30, 0)
    stamp = to_local(started).strftime("%Y-%m-%d %H%M")
    a = meeting_files.ensure_folder(_meeting(started=started))
    assert a.name == stamp and a.parent == env / "data" / "meetings"      # 預設名稱只用時間
    b = meeting_files.ensure_folder(_meeting(title='產品/週會:第 3 次?"', started=started))
    assert b.name == f"{stamp} 產品 週會 第 3 次"
    c = meeting_files.ensure_folder(_meeting(title="本機錄音 — 09:05", started=started))
    assert c.name == f"{stamp} (2)"                                     # 重名加序號
    assert all(p.is_dir() for p in (a, b, c))


def test_ensure_folder_is_stored_and_reused(env):
    mid = _meeting(title="週會")
    f1 = meeting_files.ensure_folder(mid)
    f2 = meeting_files.ensure_folder(mid)
    assert f1 == f2 == _folder(mid)
    assert meeting_files.ensure_folder("not-a-meeting") is None


def test_rename_meeting_renames_folder_except_while_recording(env):
    mid = _meeting(title="週會")
    old = meeting_files.ensure_folder(mid)
    (old / "我的筆記.docx").write_text("x", encoding="utf-8")
    r = TestClient(app).patch(f"/api/meetings/{mid}", json={"title": "產品 週會"})
    assert r.status_code == 200
    new = _folder(mid)
    assert new.name.endswith("產品 週會") and new.is_dir() and not old.exists()
    assert (new / "我的筆記.docx").is_file()

    rec = _meeting(title="錄音中", status="recording")
    f = meeting_files.ensure_folder(rec)
    TestClient(app).patch(f"/api/meetings/{rec}", json={"title": "改名"})
    assert _folder(rec) == f                                           # 檔案正在寫入：不改名


def test_delete_generated_keeps_user_files(env):
    mid = _meeting()
    f = meeting_files.ensure_folder(mid)
    for name in ("逐字稿.txt", "逐字稿.json", "錄音.m4a", "錄影.mp4", "錄影-2.webm", "人員進出紀錄.csv", "media.json",
                 ".mic.pcm", ".錄影-3.part.mp4"):
        (f / name).write_bytes(b"x")
    (f / "我的筆記.docx").write_bytes(b"x")
    assert meeting_files.delete_generated(f) == 9
    assert [p.name for p in f.iterdir()] == ["我的筆記.docx"]           # 使用者的檔案保留、資料夾保留
    (f / "我的筆記.docx").unlink()
    (f / "逐字稿.txt").write_bytes(b"x")
    meeting_files.delete_generated(f)
    assert not f.exists()                                               # 空了才刪資料夾


def test_delete_meeting_api_optionally_deletes_files(env):
    keep = _meeting(title="保留檔案")
    gone = _meeting(title="一起刪")
    from backend.core import export
    fk = Path(export.export_transcript(keep)["txt_path"]).parent
    fg = Path(export.export_transcript(gone)["txt_path"]).parent
    c = TestClient(app)
    assert c.delete(f"/api/meetings/{keep}").status_code == 200
    assert c.delete(f"/api/meetings/{gone}?delete_files=true").status_code == 200
    assert (fk / "逐字稿.txt").is_file()
    assert not fg.exists()


# ── 匯出 ──────────────────────────

def test_export_goes_to_meeting_folder_with_attendance_csv(env):
    import asyncio
    from backend.core import export
    mid = _meeting(title="週會")

    async def run():
        await presence.viewer_connected("k", {"name": "小明", "device": "手機", "pid": "p1"})
        presence.meeting_started(mid)
        presence.meeting_stopped(mid)
    asyncio.run(run())
    out = export.export_transcript(mid)
    folder = _folder(mid)
    assert Path(out["txt_path"]) == folder / "逐字稿.txt" and Path(out["json_path"]) == folder / "逐字稿.json"
    csv_text = (folder / "人員進出紀錄.csv").read_text(encoding="utf-8-sig")
    assert csv_text.splitlines()[0] == "名稱,角色,裝置,進入,離開,停留（秒）" and "小明,檢視者,手機" in csv_text
    s = get_session()
    found = export.find_export(s.get(Meeting, mid))
    s.close()
    assert found["dir"] == folder and found["txt_name"] == "逐字稿.txt"


def test_legacy_export_still_found(env, monkeypatch):
    from backend.core import export
    monkeypatch.setattr(export, "TRANSCRIPTS_DIR", env / "transcripts")
    (env / "transcripts").mkdir()
    mid = _meeting(title="舊會議")
    s = get_session()
    m = s.get(Meeting, mid)
    base = export.export_base_name(m)
    s.close()
    (env / "transcripts" / f"{base}.json").write_text(json.dumps({"meeting": {"id": mid}, "summary": "舊"}),
                                                      encoding="utf-8")
    (env / "transcripts" / f"{base}.txt").write_text("舊的逐字稿", encoding="utf-8")
    assert TestClient(app).get(f"/api/meetings/{mid}/download/{base}.txt").text == "舊的逐字稿"


# ── 錄音 ──────────────────────────

def _tone(secs, freq, amp=0.3):
    t = np.arange(int(secs * RATE)) / RATE
    return (np.sin(2 * np.pi * freq * t) * amp).astype(np.float32)


def _decode(path) -> np.ndarray:
    """解出聲音（16 kHz 單聲道 float）"""
    with av.open(str(path)) as c:
        res = av.AudioResampler(format="flt", layout="mono", rate=RATE)
        out = []
        for frame in c.decode(audio=0):
            for f in res.resample(frame):
                out.append(f.to_ndarray().reshape(-1))
        for f in res.resample(None):
            out.append(f.to_ndarray().reshape(-1))
    return np.concatenate(out) if out else np.zeros(0, np.float32)


def test_meeting_audio_is_mixed_and_encoded(env):
    mid = _meeting()
    assert media.begin(mid)
    media.set_audio_offset(mid, 0.4)
    media.on_audio(mid, "mic", _tone(3, 440))
    media.on_audio(mid, "system", _tone(2, 660))
    media.on_audio(mid, "mic", _tone(1, 440))
    media.on_audio("other-meeting", "mic", _tone(5, 440))              # 別場：不寫入
    res = media.finalize(mid)
    folder = _folder(mid)
    assert res["audio"]["name"] == "錄音.m4a" and abs(res["audio"]["duration"] - 4.0) < 0.05
    pcm = _decode(folder / "錄音.m4a")
    assert abs(len(pcm) / RATE - 4.0) < 0.1
    assert not list(folder.glob(".*.pcm"))                              # 暫存刪除
    info = media.media_info(folder)
    assert info["audio"] == "錄音.m4a" and info["audio_offset"] == 0.4 and not info["processing"]


def test_discard_removes_spool_and_empty_folder(env):
    mid = _meeting()
    media.begin(mid)
    media.on_audio(mid, "mic", _tone(1, 440))
    folder = _folder(mid)
    media.discard(mid)
    assert not folder.exists()


# ── 錄影 ──────────────────────────

def _video_bytes(fmt, codec, secs=4, fps=10, frag=False, frames=None) -> bytes:
    import io
    buf = io.BytesIO()
    opts = {"movflags": "frag_keyframe+empty_moov"} if frag else {}
    with av.open(buf, "w", format=fmt, options=opts) as out:
        s = out.add_stream(codec, rate=fps)
        s.width, s.height, s.pix_fmt = 160, 120, "yuv420p"
        for i in range(frames or secs * fps):
            fr = av.VideoFrame.from_ndarray(np.full((120, 160, 3), i * 5 % 255, np.uint8), format="rgb24")
            fr.pts, fr.time_base = i, Fraction(1, fps)
            for p in s.encode(fr):
                out.mux(p)
        for p in s.encode(None):
            out.mux(p)
    return buf.getvalue()


class _Clock:
    def __init__(self, t):
        self.t = t

    def elapsed(self):
        return self.t


@pytest.mark.parametrize("fmt, codec, ext", [("mp4", "libx264", "mp4"), ("webm", "libvpx", "webm")])
def test_video_upload_and_merge_with_meeting_audio(env, monkeypatch, fmt, codec, ext):
    mid = _meeting(status="recording")
    media.begin(mid)
    media.set_audio_offset(mid, 1.0)
    # 錄音：前 4 秒（會議時間 1～5 秒）安靜，接著 0.8 秒有聲音，之後安靜。
    # 錄影從會議時間 5 秒＝錄音的第 4 秒開始：對齊錯了（例如忽略 audio_offset 從第 5 秒取）就聽不到那 0.8 秒
    media.on_audio(mid, "mic", np.zeros(4 * RATE, np.float32))
    media.on_audio(mid, "mic", _tone(0.8, 440))
    media.on_audio(mid, "mic", np.zeros(int(5.2 * RATE), np.float32))
    monkeypatch.setattr(recording, "current_meeting_id", mid)
    monkeypatch.setattr(recording, "audio_pipeline", _Clock(5.0))     # 錄影從會議時間 5 秒開始
    monkeypatch.setattr(recording, "recording_state", lambda: "recording")
    c = TestClient(app)
    r = c.post("/api/local-recording/video/start", json={"ext": ext})
    assert r.status_code == 200 and r.json()["offset"] == 5.0 and r.json()["index"] == 1
    data = _video_bytes(fmt, codec, frag=(fmt == "mp4"), frames=35)      # 3.5 秒：不是整秒，才看得出聲音有沒有多出來
    for i in range(0, len(data), 7000):                                # 分段上傳
        assert c.post(f"/api/meetings/{mid}/video/1/chunk", content=data[i:i + 7000]).status_code == 200
    assert c.post(f"/api/meetings/{mid}/video/1/end").status_code == 200
    res = media.finalize(mid)
    folder = _folder(mid)
    video = folder / f"錄影.{ext}"
    assert res["videos"][0]["file"] == video.name and video.is_file()
    with av.open(str(video)) as cont:
        assert {s.type for s in cont.streams} == {"video", "audio"}
    sound = _decode(video)
    # 錄影的第 0 秒＝會議時間 5 秒＝錄音的第 4 秒：一開始就有聲音（不是前面那段安靜）
    assert np.abs(sound[:RATE // 2]).mean() > 0.05
    assert np.abs(sound[RATE + RATE // 2:2 * RATE]).mean() < 0.01      # 1.5 秒後是安靜的那段
    assert abs(len(sound) / RATE - 3.5) < 0.2                         # 聲音和影片一樣長
    assert not list(folder.glob(".*"))                                 # 暫存都刪除
    info = c.get(f"/api/meetings/{mid}/media").json()
    assert info["videos"] == [{"index": 1, "file": video.name, "offset": 5.0, "duration": info["videos"][0]["duration"]}]
    assert {f["name"] for f in info["files"]} == {"錄音.m4a", video.name}
    # 停止之後才到的上傳：拒絕（不會寫進已合併的檔案）
    assert c.post(f"/api/meetings/{mid}/video/1/chunk", content=b"late").status_code == 409


def test_second_video_segment_gets_numbered_names(env, monkeypatch):
    mid = _meeting(status="recording")
    media.begin(mid)
    media.on_audio(mid, "mic", _tone(10, 440))
    for n, offset in ((1, 0.0), (2, 6.0)):
        info = media.video_start(mid, "webm", offset)
        assert info["index"] == n
        media.video_chunk(mid, n, _video_bytes("webm", "libvpx", secs=2))
        media.video_end(mid, n)
    res = media.finalize(mid)
    assert [v["file"] for v in res["videos"]] == ["錄影-1.webm", "錄影-2.webm"]


def test_video_start_requires_recording(env):
    r = TestClient(app).post("/api/local-recording/video/start", json={"ext": "mp4"})
    assert r.status_code == 409


def test_bad_video_format_rejected(env):
    mid = _meeting()
    with pytest.raises(ValueError):
        media.video_start(mid, "exe", 0.0)


def test_unmergeable_video_kept_as_raw(env):
    mid = _meeting(status="recording")
    media.begin(mid)
    media.video_start(mid, "mp4", 0.0)
    media.video_chunk(mid, 1, b"not a video at all")
    res = media.finalize(mid)
    assert res["videos"][0]["state"] == "raw"
    assert (_folder(mid) / "錄影-1（未合併）.mp4").is_file()


def test_recover_finishes_leftovers_after_crash(env):
    mid = _meeting(status="completed")
    media.begin(mid)
    media.on_audio(mid, "mic", _tone(3, 440))
    media.video_start(mid, "webm", 0.0)
    media.video_chunk(mid, 1, _video_bytes("webm", "libvpx", secs=2))
    media._spool.clear()                                               # 模擬當機：沒有正常收尾
    assert media.recover() == 1
    folder = _folder(mid)
    assert (folder / "錄音.m4a").is_file() and (folder / "錄影.webm").is_file()


# ── 播放檔案、權限、設定 ──────────────────────────

def test_file_serving_supports_range_and_blocks_traversal(env):
    mid = _meeting()
    f = meeting_files.ensure_folder(mid)
    (f / "錄影.mp4").write_bytes(bytes(range(256)) * 10)
    (f / ".mic.pcm").write_bytes(b"secret")
    c = TestClient(app)
    r = c.get(f"/api/meetings/{mid}/files/錄影.mp4", headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and r.content == bytes(range(10, 20))
    assert c.get(f"/api/meetings/{mid}/files/.mic.pcm").status_code == 404           # 暫存不給
    assert c.get(f"/api/meetings/{mid}/files/..%5C..%5C.env").status_code == 404


def test_viewers_cannot_use_media_api(env):
    mid = _meeting()
    sharing.update(password="correct-horse-1")  # pragma: allowlist secret
    sharing.update(enabled=True)
    v = TestClient(ViewerGate(app))
    v.post("/api/auth/login", json={"password": "correct-horse-1", "name": "小明"})  # pragma: allowlist secret
    for method, url in (("get", f"/api/meetings/{mid}/media"), ("get", f"/api/meetings/{mid}/files/錄音.m4a"),
                        ("post", f"/api/meetings/{mid}/open-folder"), ("post", "/api/meeting-folders/open"),
                        ("post", "/api/local-recording/video/start"), ("post", f"/api/meetings/{mid}/video/1/chunk")):
        assert getattr(v, method)(url).status_code == 403, url


def test_output_dir_setting(env, monkeypatch, tmp_path):
    from backend.api import settings as settings_api
    env_file = tmp_path / "settings.env"
    monkeypatch.setattr(settings_api, "ENV_PATH", env_file)
    c = TestClient(app)
    assert c.put("/api/settings", json={"meeting_output_dir": "relative\\path"}).status_code == 422
    target = tmp_path / "我的會議"
    assert c.put("/api/settings", json={"meeting_output_dir": str(target)}).status_code == 200
    monkeypatch.setenv("MEETING_OUTPUT_DIR", str(target))
    assert meeting_files.output_root() == target
    assert meeting_files.ensure_folder(_meeting()).parent == target
    assert c.get("/api/settings").json()["meeting_output_dir_effective"] == str(target)


def test_media_api_rejects_viewer_even_without_gate(env):
    """守門層之外，處理函式本身也擋檢視者（縱深防禦）"""
    mid = _meeting()

    async def as_viewer(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, sharing.ROLE_KEY: sharing.VIEWER}
        await app(scope, receive, send)
    v = TestClient(as_viewer)
    for method, url in (("get", f"/api/meetings/{mid}/media"), ("get", f"/api/meetings/{mid}/files/錄音.m4a"),
                        ("post", f"/api/meetings/{mid}/open-folder"), ("post", "/api/meeting-folders/open"),
                        ("post", f"/api/meetings/{mid}/video/1/chunk"), ("post", f"/api/meetings/{mid}/video/1/end")):
        assert getattr(v, method)(url).status_code == 403, url
    assert v.post("/api/local-recording/video/start", json={"ext": "mp4"}).status_code == 403


def test_unwritable_output_dir_does_not_block_recording(env, monkeypatch):
    """輸出資料夾建立不了：錄音照常（只是不留錄音檔）"""
    mid = _meeting(status="recording")

    def boom(meeting_id):
        raise PermissionError("denied")
    monkeypatch.setattr(meeting_files, "ensure_folder", boom)
    assert media.begin(mid) is False
    media.on_audio(mid, "mic", _tone(1, 440))                         # 不會出錯
