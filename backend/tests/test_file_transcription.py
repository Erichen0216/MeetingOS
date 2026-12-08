"""
上傳的音檔 / 錄影 → 逐字稿

語音模型與人聲偵測以假的取代（不載入模型）；音檔解碼用真的 faster_whisper.decode_audio。
檔案放在暫存資料夾，資料庫為 conftest.py 設定的暫存資料庫，不碰使用者真正的資料。
"""

import threading
import time
import wave

import numpy as np
import pytest

from backend.db.database import get_session, init_db
from backend.db.models import Meeting, TranscriptSegment
from backend.services import file_transcription as service
from backend.services import recording

RATE = 16000


@pytest.fixture
def db():
    init_db()
    s = get_session()
    s.query(TranscriptSegment).delete()
    s.query(Meeting).delete()
    s.commit()
    yield s
    s.close()


def _write_wav(path, bursts, total_sec):
    """bursts: [(開始秒, 長度秒)]：在這些位置放入「人聲」（正弦波），其餘為靜音"""
    audio = np.zeros(int(total_sec * RATE), dtype=np.float32)
    for start, length in bursts:
        t = np.arange(int(length * RATE)) / RATE
        a, b = int(start * RATE), int(start * RATE) + len(t)
        audio[a:b] = 0.3 * np.sin(2 * np.pi * 220 * t)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((audio * 32767).astype(np.int16).tobytes())


def _energy_vad(audio):
    """假的人聲偵測：以 10 ms 能量判斷"""
    win = RATE // 100
    n = len(audio) // win
    if n == 0:
        return []
    loud = np.sqrt((audio[:n * win].reshape(n, win) ** 2).mean(axis=1)) > 0.01
    segs, start = [], None
    for i, v in enumerate(loud):
        if v and start is None:
            start = i
        elif not v and start is not None:
            segs.append((start * win, i * win))
            start = None
    if start is not None:
        segs.append((start * win, n * win))
    return segs


class FakeTranscriber:
    def __init__(self, on_call=None):
        self.calls = []
        self.on_call = on_call

    def transcribe(self, audio):
        self.calls.append(time.monotonic())
        if self.on_call:
            self.on_call(len(self.calls))
        return f"第{len(self.calls)}句", -0.2, "zh"


@pytest.fixture
def env(db, tmp_path, monkeypatch):
    """假模型 + 暫存檔案資料夾；回傳 dict 供測試調整"""
    import backend.api.file_transcription as api
    import backend.core.rag as rag
    import backend.core.segmenter as segmenter
    audio_dir, video_dir = tmp_path / "audio", tmp_path / "video"
    audio_dir.mkdir()
    video_dir.mkdir()
    monkeypatch.setattr(api, "_DIRS", {"audio": (audio_dir, {".wav", ".mp3"}), "video": (video_dir, {".mp4"})})
    monkeypatch.setattr(segmenter, "silero_vad", _energy_vad)
    monkeypatch.setattr(recording, "prepare_transcriber", lambda fresh: None)
    fake = FakeTranscriber()

    class Pipeline:
        transcriber = fake

        async def stop(self, drain=True):     # 關閉後端時呼叫
            pass
    monkeypatch.setattr(recording, "audio_pipeline", Pipeline())
    # TestClient 啟動後端時會重新建立語音管線：改為保留假的
    monkeypatch.setattr(recording, "init_pipeline", lambda: None)
    monkeypatch.setattr(recording, "current_meeting_id", None)
    indexed = []
    monkeypatch.setattr(rag, "index_meeting", lambda mid: indexed.append(mid) or 0)
    monkeypatch.setattr(service, "_job", None)
    return {"audio_dir": audio_dir, "fake": fake, "indexed": indexed}


def _client():
    from fastapi.testclient import TestClient
    from backend.main import app
    return TestClient(app)


def _wait_done(c, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = c.get("/api/file-transcription").json()
        if st["state"] not in service.ACTIVE_STATES:
            return st
        time.sleep(0.05)
    raise AssertionError("轉錄沒有結束")


def _meetings(db):
    db.expire_all()
    return db.query(Meeting).all()


def _segments(db, mid):
    db.expire_all()
    return db.query(TranscriptSegment).filter_by(meeting_id=mid).order_by(TranscriptSegment.timestamp).all()


def test_transcribe_file(env, db):
    _write_wav(env["audio_dir"] / "週會錄音.wav", [(1.0, 2.0), (6.0, 2.0), (11.0, 3.0)], 16.0)
    with _client() as c:
        r = c.post("/api/file-transcription", json={"type": "audio", "filename": "週會錄音.wav"})
        assert r.status_code == 200 and r.json()["state"] == "loading"
        st = _wait_done(c)
        assert st["state"] == "done" and st["segments"] == 3 and st["total_sec"] == 16.0, st
        for _ in range(100):
            if env["indexed"]:
                break
            time.sleep(0.02)
    (m,) = _meetings(db)
    assert (m.id, m.title, m.platform, m.status) == (st["meeting_id"], "週會錄音", "file", "completed")
    assert m.duration_sec == 16.0
    segs = _segments(db, m.id)
    assert [s.text for s in segs] == ["第1句", "第2句", "第3句"]
    assert {s.speaker_name for s in segs} == {service.SPEAKER_NAME}
    # 時間戳記 = 這句在檔案中的位置（切段時往前多留約 0.3 秒）
    for s, expected in zip(segs, [1.0, 6.0, 11.0]):
        assert abs(s.timestamp - expected) < 0.5, (s.timestamp, expected)
    assert env["indexed"] == [m.id]


def test_recording_has_priority(env, db):
    """錄音中不能開始；轉錄途中開始錄音：暫停，停止錄音後接著轉"""
    _write_wav(env["audio_dir"] / "a.wav", [(1.0, 2.0), (6.0, 2.0)], 10.0)
    with _client() as c:
        recording.current_meeting_id = "live"
        r = c.post("/api/file-transcription", json={"type": "audio", "filename": "a.wav"})
        assert r.status_code == 409 and "錄音中" in r.json()["detail"]
        recording.current_meeting_id = None

        states, resumed_at = [], []

        def start_recording_during_first_segment(n):
            if n == 1:
                recording.current_meeting_id = "live"

                def stop_recording():
                    time.sleep(0.6)
                    resumed_at.append(time.monotonic())
                    recording.current_meeting_id = None
                threading.Thread(target=stop_recording).start()
        env["fake"].on_call = start_recording_during_first_segment
        c.post("/api/file-transcription", json={"type": "audio", "filename": "a.wav"})
        end = time.monotonic() + 10
        while time.monotonic() < end:
            st = c.get("/api/file-transcription").json()
            states.append(st["state"])
            if st["state"] not in service.ACTIVE_STATES:
                break
            time.sleep(0.05)
    assert "waiting" in states and states[-1] == "done"
    assert len(env["fake"].calls) == 2 and env["fake"].calls[1] >= resumed_at[0]


def test_cancel_keeps_finished_segments(env, db):
    _write_wav(env["audio_dir"] / "長會議.wav", [(1.0, 2.0), (6.0, 2.0), (11.0, 2.0)], 15.0)
    env["fake"].on_call = lambda n: service.cancel() if n == 1 else None
    with _client() as c:
        c.post("/api/file-transcription", json={"type": "audio", "filename": "長會議.wav"})
        st = _wait_done(c)
        assert c.delete("/api/file-transcription").status_code == 409     # 已經沒有在轉錄
    assert st["state"] == "canceled"
    (m,) = _meetings(db)
    assert m.title == "長會議" + service.UNFINISHED_SUFFIX and m.status == "completed"
    assert [s.text for s in _segments(db, m.id)] == ["第1句"]


@pytest.mark.parametrize("bursts,content,message", [
    ([], None, "沒有辨識到語音"),                    # 只有靜音
    (None, b"not an audio file" * 100, "無法讀取"),  # 壞掉的檔案
])
def test_no_empty_meeting_on_failure(env, db, bursts, content, message):
    name = "x.wav" if content is None else "x.mp3"
    if content is None:
        _write_wav(env["audio_dir"] / name, bursts, 5.0)
    else:
        (env["audio_dir"] / name).write_bytes(content)
    with _client() as c:
        c.post("/api/file-transcription", json={"type": "audio", "filename": name})
        st = _wait_done(c)
    assert st["state"] == "error" and message in st["error"]
    assert _meetings(db) == []


def test_api_rejects_bad_requests(env, db):
    _write_wav(env["audio_dir"] / "a.wav", [(1.0, 1.0)], 3.0)
    (env["audio_dir"] / "notes.txt").write_text("x", encoding="utf-8")
    with _client() as c:
        for body in [{"type": "audio", "filename": "nope.wav"},
                     {"type": "audio", "filename": "../a.wav"},
                     {"type": "audio", "filename": "notes.txt"},      # 不是允許的副檔名
                     {"type": "video", "filename": "a.wav"}]:         # 不在這個資料夾
            assert c.post("/api/file-transcription", json=body).status_code == 404, body
        for body in [{"type": "transcript", "filename": "a.wav"}, {"type": "audio", "filename": ""}, {}]:
            assert c.post("/api/file-transcription", json=body).status_code == 422, body
        assert c.get("/api/file-transcription").json()["state"] == "idle"
        assert c.delete("/api/file-transcription").status_code == 409
    assert _meetings(db) == []


def test_busy_job_blocks_second_job_and_deletion(env, db, monkeypatch):
    """轉錄中：不能再開始另一個、不能刪除這個檔案或這場會議"""
    import backend.api.files as files_api
    _write_wav(env["audio_dir"] / "a.wav", [(1.0, 1.0), (4.0, 1.0)], 6.0)
    gate = threading.Event()
    env["fake"].on_call = lambda n: gate.wait(10)
    monkeypatch.setattr(files_api, "AUDIO_DIR", env["audio_dir"])
    with _client() as c:
        mid = c.post("/api/file-transcription", json={"type": "audio", "filename": "a.wav"}).json()["meeting_id"]
        end = time.monotonic() + 5
        while c.get("/api/file-transcription").json()["state"] != "transcribing" and time.monotonic() < end:
            time.sleep(0.05)
        r = c.post("/api/file-transcription", json={"type": "audio", "filename": "a.wav"})
        assert r.status_code == 409 and "正在轉錄" in r.json()["detail"]
        assert c.delete("/api/files/audio/a.wav").status_code == 409
        assert c.delete(f"/api/meetings/{mid}").status_code == 409
        gate.set()
        assert _wait_done(c)["state"] == "done"
        assert c.delete(f"/api/meetings/{mid}").status_code == 200
        assert c.delete("/api/files/audio/a.wav").status_code == 200


def test_recover_meeting_left_processing(db):
    """轉錄途中程式被關閉：下次啟動時收尾"""
    db.add(Meeting(id="f1", title="f1", status="processing", platform="file"))
    db.add(TranscriptSegment(meeting_id="f1", speaker_id="file", speaker_name="說話者", text="一", timestamp=42.0))
    db.commit()
    assert recording.recover_unfinished_meetings() == 1
    (m,) = _meetings(db)
    assert m.status == "completed" and m.duration_sec == 42.0


# ── AGY 審查（2026-12-07）──────────────────────

def test_cancel_while_loading_model(env, db, monkeypatch):
    """準備階段（載入模型）按取消：原本回「目前沒有正在轉錄」；現在取消，且不留下空會議"""
    _write_wav(env["audio_dir"] / "a.wav", [(1.0, 1.0)], 3.0)
    gate = threading.Event()
    monkeypatch.setattr(recording, "prepare_transcriber", lambda fresh: gate.wait(5))
    with _client() as c:
        assert c.post("/api/file-transcription", json={"type": "audio", "filename": "a.wav"}).status_code == 200
        assert c.get("/api/file-transcription").json()["state"] == "loading"
        assert c.delete("/api/file-transcription").status_code == 200
        gate.set()
        st = _wait_done(c)
    assert st["state"] == "canceled" and env["fake"].calls == []
    assert _meetings(db) == []


def test_cancel_records_actual_duration(env, db):
    """取消時的時長 = 實際轉完的位置（原本用已送入切段的位置，可能多算到檔案結尾）"""
    _write_wav(env["audio_dir"] / "a.wav", [(1.0, 2.0), (6.0, 2.0), (11.0, 2.0)], 30.0)
    env["fake"].on_call = lambda n: service.cancel() if n == 1 else None
    with _client() as c:
        c.post("/api/file-transcription", json={"type": "audio", "filename": "a.wav"})
        st = _wait_done(c)
    (m,) = _meetings(db)
    assert st["state"] == "canceled" and m.duration_sec < 5.0, m.duration_sec
    assert st["done_sec"] == m.duration_sec


def test_delete_protection_ignores_filename_case(env, db, monkeypatch):
    """Windows 檔名不分大小寫：轉錄中的 a.wav 不能用 A.WAV 刪掉"""
    import os
    import backend.api.files as files_api
    if os.path.normcase("A") != os.path.normcase("a"):
        pytest.skip("只在檔名不分大小寫的系統（Windows）上檢查")
    _write_wav(env["audio_dir"] / "a.wav", [(1.0, 1.0), (4.0, 1.0)], 6.0)
    gate = threading.Event()
    env["fake"].on_call = lambda n: gate.wait(10)
    monkeypatch.setattr(files_api, "AUDIO_DIR", env["audio_dir"])
    with _client() as c:
        c.post("/api/file-transcription", json={"type": "audio", "filename": "a.wav"})
        end = time.monotonic() + 5
        while c.get("/api/file-transcription").json()["state"] != "transcribing" and time.monotonic() < end:
            time.sleep(0.05)
        assert c.delete("/api/files/audio/A.WAV").status_code == 409
        gate.set()
        _wait_done(c)


def test_file_speakers_are_diarized_after_transcription(env, db, monkeypatch, tmp_path):
    """檔案轉完後在背景分辨說話者：「說話者」改成「說話者 1」「說話者 2」"""
    import backend.config as config
    from backend.core import diarization as core
    from backend.services import diarization as diar_service
    monkeypatch.setattr(config, "BACKEND_ROOT", tmp_path)
    monkeypatch.setenv("AUTO_DIARIZATION", "True")
    monkeypatch.setattr(core, "available", lambda: True)
    seen = []

    def fake_label(pieces):
        seen.append([len(a) for _, a in pieces])
        return {k: 1 + i % 2 for i, (k, _) in enumerate(pieces)}
    monkeypatch.setattr(core, "label_pieces", fake_label)
    reindexed = []

    async def reindex(segs):          # 不載入真的檢索模型（會佔住索引執行緒約 20 秒，拖慢後面的測試）
        reindexed.extend(segs)
    monkeypatch.setattr(recording, "reindex_edited_segments", reindex)
    _write_wav(env["audio_dir"] / "訪談.wav", [(1.0, 2.0), (6.0, 2.0), (11.0, 3.0)], 16.0)
    with _client() as c:
        c.post("/api/file-transcription", json={"type": "audio", "filename": "訪談.wav"})
        assert _wait_done(c)["state"] == "done"
        mid = _meetings(db)[0].id
        end = time.monotonic() + 10
        while time.monotonic() < end and [s.speaker_name for s in _segments(db, mid)][0] == service.SPEAKER_NAME:
            time.sleep(0.05)
    assert [s.speaker_name for s in _segments(db, mid)] == ["說話者 1", "說話者 2", "說話者 1"]
    assert len(seen) == 1 and len(seen[0]) == 3 and min(seen[0]) >= 2 * RATE   # 每句的音訊都有暫存
    assert not diar_service._path(mid).exists()
    assert len(reindexed) == 3                        # 改了名字的段落重新索引
