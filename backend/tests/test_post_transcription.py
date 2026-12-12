"""
停止錄音後在背景轉逐字稿（services/post_transcription.py）

- 關閉「即時字幕」：開會期間只存語音、不載入語音模型，停止後才轉
- 開著即時字幕但電腦跟不上：停止時等候逾時的語句不再丟棄，改在背景接著轉
- 錄音期間暫停、程式重開後接著轉、會議被刪除時放棄

資料庫為 conftest.py 設定的暫存資料庫；暫存檔放在 tmp_path，不碰使用者真正的資料。
語音模型以假的辨識函式代替（依音量對應到固定的句子）。
"""

import asyncio
import time
import uuid

import numpy as np
import pytest

import backend.config as config
from backend.db.database import get_session, init_db
from backend.db.models import Meeting, TranscriptSegment
from backend.services import post_transcription as post
from backend.services import recording

TEXTS = ["大家好今天討論預算", "第三季的數字還要再確認", "請小明下週五前完成報告", "我們下次會議再追蹤"]


def _audio(i: int, sec: float = 2.0) -> np.ndarray:
    """第 i 句：音量 0.1 + 0.01 i（存成 int16 再讀回來仍分得出是哪一句）"""
    return np.full(int(sec * 16000), 0.1 + 0.01 * i, dtype=np.float32)


def _which(audio) -> int:
    return int(round((float(np.mean(audio)) - 0.1) * 100))


def _item(i: int, speaker="local_mic", ts=None):
    return (_audio(i), speaker, "我" if speaker == "local_mic" else "系統音訊", 10.0 * i if ts is None else ts, False)


@pytest.fixture
def db():
    init_db()
    s = get_session()
    s.query(TranscriptSegment).delete()
    s.query(Meeting).delete()
    s.commit()
    yield s
    s.close()


@pytest.fixture
def env(monkeypatch, tmp_path, db):
    """暫存資料夾、假的語音模型、攔下廣播與檢索索引"""
    monkeypatch.setattr(config, "BACKEND_ROOT", tmp_path)
    monkeypatch.setattr(post, "_queue", [])
    monkeypatch.setattr(post, "_dropped", set())
    monkeypatch.setattr(post, "_echo_seeds", {})
    monkeypatch.setattr(post, "_runner", None)
    monkeypatch.setattr(post, "_stopping", False)
    monkeypatch.setattr(post, "_status", {"state": "idle"})
    recording.init_pipeline()
    t = recording.audio_pipeline.transcriber
    calls = []

    def transcribe(audio):
        calls.append(_which(audio))
        return TEXTS[_which(audio)], -0.1, "zh"
    monkeypatch.setattr(t, "transcribe", transcribe)
    monkeypatch.setattr(t, "load", lambda: None)
    monkeypatch.setattr(t, "apply_settings", lambda *a, **k: None)
    monkeypatch.setattr(recording, "prepare_transcriber", lambda fresh: None)
    monkeypatch.setattr(recording, "_index_segment_async", lambda seg: asyncio.sleep(0))
    events = []

    async def broadcast(msg):
        events.append(msg)
    from backend.api import transcript as transcript_api
    monkeypatch.setattr(transcript_api, "broadcast_transcript", broadcast)
    monkeypatch.setattr(recording, "current_meeting_id", None)
    return {"calls": calls, "events": events, "db": db}


def _meeting(db, status="processing") -> str:
    mid = str(uuid.uuid4())
    db.add(Meeting(id=mid, title="測試", platform="local", status=status))
    db.commit()
    return mid


def _segments(mid):
    s = get_session()
    try:
        return [(x.text, x.speaker_name, x.timestamp)
                for x in s.query(TranscriptSegment).filter(TranscriptSegment.meeting_id == mid)
                .order_by(TranscriptSegment.timestamp)]
    finally:
        s.close()


async def _drain():
    while post._runner is not None and not post._runner.done():
        await asyncio.sleep(0.01)


# ── 暫存檔 ──────────────────────────

def test_spool_roundtrip_and_truncated_tail(env):
    mid = str(uuid.uuid4())
    for i in range(3):
        post.append(mid, _item(i, speaker="local_system" if i == 1 else "local_mic"))
    path = post._spool_path(mid)
    data = path.read_bytes()
    path.write_bytes(data[:-100])               # 最後一筆寫到一半被關閉
    records = list(post._iter_records(path))
    assert [i for i, _ in records] == [0, 1]
    (_, a), (_, b) = records
    assert _which(a[0]) == 0 and _which(b[0]) == 1
    assert b[1:] == ("local_system", "系統音訊", 10.0, False)
    assert post._scan(path) == (2, 12.0)        # 第 2 句：10 秒開始、長 2 秒
    assert post.remaining(mid) == 2
    post._write_pos(mid, 1)
    assert post.remaining(mid) == 1
    assert [i for i, _ in post._iter_records(path, skip=1)] == [1]


def test_invalid_meeting_id_is_rejected(env):
    with pytest.raises(ValueError):
        post.writer("../../etc")
    assert post.has_spool("../x") is False


# ── AudioPipeline ──────────────────────────

def test_pipeline_spool_mode_keeps_speech_without_loading_model():
    from backend.config import Settings
    from backend.core.audio_pipeline import AudioPipeline

    async def on_partial(p):
        pytest.fail("只錄音時不做暫定文字")

    p = AudioPipeline(Settings(whisper_device="cpu"), on_partial=on_partial)
    p.transcriber.load = lambda: pytest.fail("只錄音時不載入語音模型")
    p.transcriber.transcribe = lambda a: pytest.fail("只錄音時不轉錄")
    kept = []

    async def run():
        p.start(asyncio.get_running_loop(), spool=kept.append)
        p._meeting_start_time -= 30
        p.push_partial(_audio(0), "local_mic", "我", start_ago=2.0)
        p.push_chunk(_audio(1), "local_system", "系統音訊", start_ago=5.0, continues=True)
        return await p.stop(drain=True)

    leftovers = asyncio.run(run())
    assert leftovers == []
    assert len(kept) == 1
    _, speaker_id, name, ts, continues = kept[0]
    assert (speaker_id, name, continues) == ("local_system", "系統音訊", True)
    assert 24.5 < ts < 25.5                     # 推入當下換算成會議時間


def test_stop_hands_over_untranscribed_chunks_instead_of_dropping():
    """電腦跟不上：停止時等候逾時，剩下的語句（含正在轉的那一句）回傳，不丟棄、不重複"""
    from backend.config import Settings
    from backend.core.audio_pipeline import AudioPipeline
    saved = []

    async def on_transcript(r):
        saved.append(r.text)

    p = AudioPipeline(Settings(whisper_device="cpu"), on_transcript=on_transcript)
    p.transcriber.load = lambda: None

    def slow(audio):
        time.sleep(0.15)
        return TEXTS[_which(audio)], -0.1, "zh"
    p.transcriber.transcribe = slow

    async def run():
        p.start(asyncio.get_running_loop())
        for i in range(4):
            p.push_chunk(_audio(i), "local_mic", "我")
        await asyncio.sleep(0)
        return await p.stop(drain=True, drain_timeout=0.2)

    leftovers = asyncio.run(run())
    assert leftovers, "應該有沒轉完的語句"
    left = [_which(x[0]) for x in leftovers]
    done = [TEXTS.index(t.rstrip("。")) for t in saved]
    assert sorted(done + left) == [0, 1, 2, 3]  # 每句剛好一次：已存的 + 交棒的
    assert left == sorted(left) and (not done or max(done) < min(left))


def test_stop_without_timeout_returns_nothing():
    from backend.config import Settings
    from backend.core.audio_pipeline import AudioPipeline
    saved = []

    async def on_transcript(r):
        saved.append(r.text)
    p = AudioPipeline(Settings(whisper_device="cpu"), on_transcript=on_transcript)
    p.transcriber.load = lambda: None
    p.transcriber.transcribe = lambda a: (TEXTS[_which(a)], -0.1, "zh")

    async def run():
        p.start(asyncio.get_running_loop())
        p.push_chunk(_audio(2), "local_mic", "我")
        return await p.stop(drain=True)
    assert asyncio.run(run()) == [] and len(saved) == 1


# ── 背景轉錄 ──────────────────────────

def test_background_transcription_saves_segments_and_completes_meeting(env):
    mid = _meeting(env["db"])
    for i in range(3):
        post.append(mid, _item(i, speaker="local_system" if i == 2 else "local_mic"))

    async def run():
        post.schedule(mid)
        await _drain()
    asyncio.run(run())

    segs = _segments(mid)
    assert [t.rstrip("。") for t, _, _ in segs] == TEXTS[:3]
    assert [(n, ts) for _, n, ts in segs] == [("我", 0.0), ("我", 10.0), ("系統音訊", 20.0)]
    env["db"].expire_all()
    assert env["db"].get(Meeting, mid).status == "completed"
    assert not post.has_spool(mid) and not post._pos_path(mid).exists()
    msgs = [m for m in env["events"] if m["type"] == "post_transcription"]
    assert msgs[-1] == {"type": "post_transcription", "state": "done", "meeting_id": mid, "segments": 3, "total": 3}
    assert any(m["state"] == "running" and m["done"] == 2 for m in msgs)
    transcripts = [m for m in env["events"] if m["type"] == "transcript"]
    assert len(transcripts) == 3 and all(m["after_meeting"] and m["meeting_id"] == mid for m in transcripts)
    assert post.status()["state"] == "idle"


def test_resumes_where_it_left_off(env):
    """程式在轉到一半時被關閉：下次只轉還沒轉的句子（已轉的不重複寫入）"""
    mid = _meeting(env["db"])
    for i in range(3):
        post.append(mid, _item(i))
    post._write_pos(mid, 2)

    async def run():
        assert post.resume_leftovers() == 1
        await _drain()
    asyncio.run(run())
    assert env["calls"] == [2]
    assert [t.rstrip("。") for t, _, _ in _segments(mid)] == [TEXTS[2]]


def test_waits_while_recording(env, monkeypatch):
    """錄音優先：錄音期間不轉（不和會議搶 CPU），停止後自動繼續"""
    mid = _meeting(env["db"])
    post.append(mid, _item(0))
    monkeypatch.setattr(recording, "current_meeting_id", "another-meeting")

    async def run():
        post.schedule(mid)
        await asyncio.sleep(0.3)
        waiting = (post.status()["state"], list(env["calls"]))
        recording.current_meeting_id = None
        await _drain()
        return waiting
    waiting = asyncio.run(run())
    assert waiting == ("waiting", [])
    assert env["calls"] == [0]
    assert any(m.get("state") == "waiting" for m in env["events"])


def test_meeting_deleted_while_transcribing(env, monkeypatch):
    """轉到一半會議被刪除：目前這句轉完後停止、不再寫入，暫存檔刪除"""
    mid = _meeting(env["db"])
    for i in range(4):
        post.append(mid, _item(i))
    orig = recording.save_transcript

    async def save_then_delete(meeting_id, result, after_meeting=False):
        await orig(meeting_id, result, after_meeting)
        if len(env["calls"]) == 1:
            s = get_session()
            s.query(TranscriptSegment).filter(TranscriptSegment.meeting_id == mid).delete()
            s.query(Meeting).filter(Meeting.id == mid).delete()
            s.commit()
            s.close()
            post.discard(mid)
    monkeypatch.setattr(recording, "save_transcript", save_then_delete)

    async def run():
        post.schedule(mid)
        await _drain()
    asyncio.run(run())
    assert env["calls"] == [0]
    assert _segments(mid) == []
    assert not post.has_spool(mid) and not post._pos_path(mid).exists()


def test_nothing_recognized_removes_empty_meeting(env, monkeypatch):
    mid = _meeting(env["db"])
    post.append(mid, _item(0))
    monkeypatch.setattr(recording.audio_pipeline.transcriber, "transcribe", lambda a: ("", -1.0, "zh"))

    async def run():
        post.schedule(mid)
        await _drain()
    asyncio.run(run())
    env["db"].expire_all()
    assert env["db"].get(Meeting, mid) is None
    assert env["events"][-1]["state"] == "done" and env["events"][-1]["segments"] == 0


def test_model_load_failure_keeps_speech_for_next_start(env, monkeypatch):
    mid = _meeting(env["db"])
    post.append(mid, _item(0))

    def broken(fresh):
        raise RuntimeError("no model")
    monkeypatch.setattr(recording, "prepare_transcriber", broken)

    async def run():
        post.schedule(mid)
        await _drain()
    asyncio.run(run())
    assert post.has_spool(mid) and post.remaining(mid) == 1
    assert env["events"][-1]["state"] == "failed"
    env["db"].expire_all()
    assert env["db"].get(Meeting, mid).status == "processing"


def test_resume_deletes_spool_of_deleted_meeting(env):
    mid = str(uuid.uuid4())
    post.append(mid, _item(0))

    async def run():
        return post.resume_leftovers()
    assert asyncio.run(run()) == 0
    assert not post.has_spool(mid)


# ── 當機後收尾 ──────────────────────────

def test_recover_keeps_meeting_whose_speech_is_not_transcribed_yet(env):
    """只錄音模式中當機：一段逐字稿都還沒有，但語音存著 → 不刪除，改為 processing 等著轉"""
    from datetime import datetime, timedelta
    db = env["db"]
    t0 = datetime(2026, 12, 12, 9, 0, 0)
    mid = str(uuid.uuid4())
    db.add(Meeting(id=mid, title="只錄音", platform="local", status="recording", started_at=t0))
    db.commit()
    post.append(mid, _item(3, ts=95.0))         # 95 秒開始、長 2 秒

    recording.recover_unfinished_meetings()
    db.expire_all()
    m = db.get(Meeting, mid)
    assert m is not None and m.status == "processing"
    assert m.duration_sec == 97.0 and m.stopped_at == t0 + timedelta(seconds=97)


# ── 開始 / 停止錄音 ──────────────────────────

def _fake_devices(monkeypatch):
    import backend.core.local_audio as la
    import backend.core.segmenter as seg
    monkeypatch.setattr(seg, "warmup_vad", lambda: None)

    def working_start(self, **kw):
        self._running = True
        return {"mic": "FAKE-MIC", "loopback": None}
    monkeypatch.setattr(la.LocalAudioCapture, "start", working_start)
    monkeypatch.setattr(la.LocalAudioCapture, "stop", lambda self: setattr(self, "_running", False))


def test_recording_with_live_transcription_off(env, monkeypatch):
    """關閉即時字幕：開會期間不載入模型、不轉錄；停止後回報待轉句數，在背景轉完才標記完成"""
    _fake_devices(monkeypatch)
    monkeypatch.setenv("LIVE_TRANSCRIPTION", "False")
    monkeypatch.setattr(recording, "prepare_transcriber", lambda fresh: pytest.fail("只錄音時不載入語音模型"))

    async def run():
        r = await recording.start_local_recording({})
        assert r["ok"] and r["live"] is False
        mid = r["meeting_id"]
        recording.on_local_audio_chunk("mic", _audio(0), "我", start_ago=0.0)
        recording.on_local_audio_chunk("system", _audio(1), "系統音訊", start_ago=0.0)
        await asyncio.sleep(0.05)
        during = list(env["calls"])
        monkeypatch.setattr(recording, "prepare_transcriber", lambda fresh: None)
        stopped = await recording.stop_local_recording()
        s = get_session()
        status_after_stop = s.get(Meeting, mid).status
        s.close()
        await _drain()
        return mid, during, stopped, status_after_stop

    mid, during, stopped, status_after_stop = asyncio.run(run())
    assert during == []
    assert stopped == {"ok": True, "meeting_id": mid, "pending": 2}
    assert status_after_stop == "processing"
    assert sorted(env["calls"]) == [0, 1]
    env["db"].expire_all()
    assert env["db"].get(Meeting, mid).status == "completed"
    assert len(_segments(mid)) == 2


def test_stop_hands_slow_backlog_to_background(env, monkeypatch):
    """即時字幕開著但電腦跟不上：停止時等候逾時的語句在背景接著轉，整場一句都不少"""
    _fake_devices(monkeypatch)
    monkeypatch.setenv("LIVE_TRANSCRIPTION", "True")
    monkeypatch.setattr(recording, "STOP_DRAIN_SEC", 0.2)
    t = recording.audio_pipeline.transcriber
    fast = t.transcribe

    def slow(audio):
        time.sleep(0.15)
        return fast(audio)
    monkeypatch.setattr(t, "transcribe", slow)

    async def run():
        r = await recording.start_local_recording({})
        mid = r["meeting_id"]
        for i in range(4):
            recording.on_local_audio_chunk("mic", _audio(i), "我", start_ago=0.0)
        await asyncio.sleep(0)
        stopped = await recording.stop_local_recording()
        await _drain()
        return mid, stopped

    mid, stopped = asyncio.run(run())
    assert stopped["ok"] and stopped.get("pending", 0) >= 1
    assert sorted(t.rstrip("。") for t, _, _ in _segments(mid)) == sorted(TEXTS)
    env["db"].expire_all()
    assert env["db"].get(Meeting, mid).status == "completed"


# ── 與分辨說話者的銜接 ──────────────────────────

@pytest.fixture
def diar(monkeypatch):
    """開啟會後分辨說話者；分辨模型以假的結果代替（依語句順序給 說話者 1、2…）"""
    from backend.core import diarization as core
    from backend.services import diarization as service
    monkeypatch.setenv("AUTO_DIARIZATION", "True")
    monkeypatch.setattr(core, "available", lambda: True)
    monkeypatch.setattr(service, "_active", set())
    monkeypatch.setattr(service, "_tasks", set())
    seen = []

    def label(pieces):
        seen.append([k for k, _ in pieces])
        return {k: n + 1 for n, (k, _) in enumerate(pieces)}
    monkeypatch.setattr(core, "label_pieces", label)

    async def reindex(segs):
        pass
    monkeypatch.setattr(recording, "reindex_edited_segments", reindex)
    return service, seen


def _diar_states(events):
    return [(m["type"], m["state"]) for m in events if m["type"] in ("post_transcription", "diarization")]


def test_background_transcription_then_diarization(env, diar):
    """只錄音模式：背景轉完整場之後才分辨說話者，用的是背景轉出的對方語句；麥克風那一軌維持「我」"""
    service, seen = diar
    mid = _meeting(env["db"])
    assert service.begin(mid)                              # 開始錄音時
    for i, spk in enumerate(["local_mic", "local_system", "local_system"]):
        post.append(mid, _item(i, speaker=spk))

    async def run():
        post.schedule(mid)
        await _drain()
        await asyncio.gather(*service._tasks)
    asyncio.run(run())

    assert [n for _, n, _ in _segments(mid)] == ["我", "說話者 1", "說話者 2"]
    assert len(seen) == 1 and len(seen[0]) == 2            # 只分析一次，只含對方那一軌
    assert not service._path(mid).exists()                # 分析完刪除暫存的語音
    states = _diar_states(env["events"])
    assert states.index(("post_transcription", "done")) < states.index(("diarization", "running"))


def test_restart_transcribes_first_then_diarizes_whole_meeting(env, diar, monkeypatch):
    """程式在背景轉錄途中被關閉：重開時依 main.py 的啟動順序，先轉完剩下的語句再分辨說話者，
    重開前已轉好的對方語句也一起分析（不會用一半的內容先分析）"""
    service, seen = diar
    mid = _meeting(env["db"])
    service.begin(mid)
    s = get_session()                                      # 重開前已轉好的一句（對方）
    seg = TranscriptSegment(meeting_id=mid, speaker_id="local_system", speaker_name="系統音訊",
                            text="開場", timestamp=0.0)
    s.add(seg)
    s.commit()
    earlier = seg.id
    s.close()
    service.add(mid, earlier, _audio(0))
    for i in (1, 2):
        post.append(mid, _item(i, speaker="local_system"))
    monkeypatch.setattr(service, "_active", set())         # 模擬重新啟動

    async def run():
        assert post.resume_leftovers() == 1
        assert service.resume_leftovers() == 0             # 還在背景轉：先不分析
        assert not service._tasks
        await _drain()
        await asyncio.gather(*service._tasks)
    asyncio.run(run())

    assert [n for _, n, _ in _segments(mid)] == ["說話者 1", "說話者 2", "說話者 3"]
    assert len(seen) == 1 and seen[0][0] == earlier and len(seen[0]) == 3
    assert not service._path(mid).exists() and not post.has_spool(mid)
