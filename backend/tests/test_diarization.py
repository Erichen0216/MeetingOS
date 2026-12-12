"""
會後自動分辨說話者：對應規則、暫存檔、寫回逐字稿、錄音 / 檔案轉錄的串接

不載入分辨模型（以假的分析結果取代）；資料庫與暫存資料夾為 conftest.py 設定的暫存位置。
"""

import asyncio
from pathlib import Path

import numpy as np
import pytest

import backend.config as config
from backend.core import diarization as core
from backend.core.audio_pipeline import TranscriptResult
from backend.db.database import get_session, init_db
from backend.db.models import Meeting, TranscriptSegment
from backend.services import diarization as service
from backend.services import recording

RATE = 16000


# ── 對應規則 ──────────────────────────

def test_join_pieces_adds_gap_between_sentences():
    joined, spans = core.join_pieces([("a", np.ones(RATE)), ("b", np.ones(RATE // 2))])
    assert spans == [("a", 0.0, 1.0), ("b", 1.5, 2.0)]
    assert len(joined) == int(2.5 * RATE)
    assert joined[RATE:RATE + RATE // 2].max() == 0       # 句子之間是靜音


def test_join_pieces_accepts_int16():
    joined, _ = core.join_pieces([("a", np.full(RATE, 16384, np.int16)), ("b", np.full(10, 0.25, np.float32))])
    assert joined.dtype == np.float32
    assert np.allclose(joined[:RATE], 0.5) and np.allclose(joined[-int(0.5 * RATE) - 10:-int(0.5 * RATE)], 0.25)


def test_assign_majority_overlap_and_renumber_by_first_appearance():
    spans = [("s1", 0.0, 4.0), ("s2", 5.0, 9.0), ("s3", 10.0, 12.0)]
    turns = [(0.0, 1.0, 7), (1.0, 4.0, 3), (5.0, 9.0, 7), (10.0, 12.0, 3)]
    # s1：說話者 3 重疊 3 秒 > 說話者 7 的 1 秒；依第一次出現的先後重新編號：3 → 1、7 → 2
    assert core.assign(spans, turns) == {"s1": 1, "s2": 2, "s3": 1}


def test_assign_sentence_without_overlap_goes_to_nearest_speaker():
    spans = [("a", 0.0, 3.0), ("short", 3.5, 3.7), ("b", 4.0, 8.0)]
    turns = [(0.0, 3.0, 0), (4.1, 8.0, 1)]
    assert core.assign(spans, turns)["short"] == 2        # 離說話者 1（序號 2）的開頭較近


def test_assign_without_turns_returns_empty():
    assert core.assign([("a", 0.0, 1.0)], []) == {}


def test_label_pieces_skips_short_meetings(monkeypatch):
    monkeypatch.setattr(core, "diarize", lambda audio: pytest.fail("太短不應分析"))
    assert core.label_pieces([(1, np.ones(5 * RATE))]) is None


# ── 暫存檔 ──────────────────────────

@pytest.fixture
def enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BACKEND_ROOT", tmp_path)
    monkeypatch.setenv("AUTO_DIARIZATION", "True")
    monkeypatch.setattr(core, "available", lambda: True)
    monkeypatch.setattr(service, "_active", set())
    monkeypatch.setattr(service, "_room", set())
    monkeypatch.delenv("ROOM_DIARIZATION", raising=False)
    return tmp_path


def test_store_roundtrip_and_truncated_tail(enabled):
    assert service.begin("a-1")
    a = (np.arange(RATE) % 100 / 200).astype(np.float32)
    service.add("a-1", 11, a)
    service.add("a-1", 12, -a[:800])
    path = service._path("a-1")
    assert path.parent == enabled / "data" / "speech_tmp"
    with open(path, "ab") as f:                  # 程式在寫入途中被關閉：最後一筆不完整
        f.write(service._HEADER.pack(13, 1000) + b"\x00" * 10)
    pieces = service._read(path)
    assert [k for k, _ in pieces] == [11, 12]
    assert np.allclose(pieces[0][1] / 32768, a, atol=1e-4)
    assert np.allclose(pieces[1][1] / 32768, -a[:800], atol=1e-4)


def test_store_inactive_when_disabled(enabled, monkeypatch):
    monkeypatch.setenv("AUTO_DIARIZATION", "False")
    assert not service.begin("a-2")
    service.add("a-2", 1, np.ones(RATE, np.float32))
    assert not service._path("a-2").exists()


def test_store_inactive_without_sherpa(enabled, monkeypatch):
    monkeypatch.setattr(core, "available", lambda: False)
    assert not service.begin("a-3")


def test_discard_deletes_kept_speech(enabled):
    service.begin("a-4")
    service.add("a-4", 1, np.ones(RATE, np.float32))
    service.discard("a-4")
    assert not service._path("a-4").exists()
    service.add("a-4", 2, np.ones(RATE, np.float32))        # 已不再暫存
    assert not service._path("a-4").exists()


def test_invalid_meeting_id_rejected():
    with pytest.raises(ValueError):
        service._path("../evil")


# ── 寫回逐字稿 ──────────────────────────

@pytest.fixture
def db():
    init_db()
    s = get_session()
    s.query(TranscriptSegment).delete()
    s.query(Meeting).delete()
    s.commit()
    yield s
    s.close()


def _meeting(db, platform="local", status="completed"):
    m = Meeting(title="t", platform=platform, status=status)
    db.add(m)
    db.commit()
    return m.id


def _segment(db, mid, name, ts, sid="local_system"):
    s = TranscriptSegment(meeting_id=mid, speaker_id=sid, speaker_name=name, text=f"第{ts}句", timestamp=ts)
    db.add(s)
    db.commit()
    return s.id


def _names(db, mid):
    db.expire_all()
    return [s.speaker_name for s in db.query(TranscriptSegment).filter_by(meeting_id=mid)
            .order_by(TranscriptSegment.timestamp)]


def test_work_renames_default_speakers_only(enabled, db, monkeypatch):
    mid = _meeting(db)
    ids = [_segment(db, mid, "系統音訊", 1), _segment(db, mid, "王經理", 2),   # 使用者已改過
           _segment(db, mid, "系統音訊", 3), _segment(db, mid, "我", 4, sid="local_mic")]
    service.begin(mid)
    for i in (ids[0], ids[1], ids[2]):
        service.add(mid, i, np.ones(RATE, np.float32))
    monkeypatch.setattr(core, "label_pieces", lambda pieces: {ids[0]: 1, ids[1]: 2, ids[2]: 2})
    changed, speakers = service._work(mid, service.LIVE_DEFAULT_NAME)
    assert speakers == 2
    assert sorted(s.id for s in changed) == [ids[0], ids[2]]
    assert _names(db, mid) == ["說話者 1", "王經理", "說話者 2", "我"]
    assert not service._path(mid).exists()               # 分析完刪除暫存


def test_work_single_speaker_keeps_names(enabled, db, monkeypatch):
    mid = _meeting(db)
    sid = _segment(db, mid, "系統音訊", 1)
    service.begin(mid)
    service.add(mid, sid, np.ones(RATE, np.float32))
    monkeypatch.setattr(core, "label_pieces", lambda pieces: {sid: 1})
    assert service._work(mid, service.LIVE_DEFAULT_NAME) == ([], 1)
    assert _names(db, mid) == ["系統音訊"]
    assert not service._path(mid).exists()


def test_work_failure_still_deletes_kept_speech(enabled, db, monkeypatch):
    mid = _meeting(db)
    service.begin(mid)
    service.add(mid, 1, np.ones(RATE, np.float32))

    def boom(pieces):
        raise RuntimeError("模型下載失敗")
    monkeypatch.setattr(core, "label_pieces", boom)
    with pytest.raises(RuntimeError):
        service._work(mid, service.LIVE_DEFAULT_NAME)
    assert not service._path(mid).exists()


def test_analyze_broadcasts_and_reindexes(enabled, db, monkeypatch):
    from backend.api import transcript as transcript_api
    mid = _meeting(db)
    a, b = _segment(db, mid, "系統音訊", 1), _segment(db, mid, "系統音訊", 2)
    service.begin(mid)
    service.add(mid, a, np.ones(RATE, np.float32))
    service.add(mid, b, np.ones(RATE, np.float32))
    monkeypatch.setattr(core, "label_pieces", lambda pieces: {a: 1, b: 2})
    sent, reindexed = [], []

    async def broadcast(data):
        sent.append(data)

    async def reindex(segs):
        reindexed.extend(s.id for s in segs)
    monkeypatch.setattr(transcript_api, "broadcast_transcript", broadcast)
    monkeypatch.setattr(recording, "reindex_edited_segments", reindex)

    async def run():
        service.finish(mid, service.LIVE_DEFAULT_NAME)
        await asyncio.gather(*service._tasks)
    asyncio.run(run())
    assert [m["state"] for m in sent] == ["running", "done"]
    assert sent[1]["speakers"] == 2
    assert [s["speaker_name"] for s in sent[1]["segments"]] == ["說話者 1", "說話者 2"]
    assert sorted(reindexed) == sorted([a, b])


def _run_analysis(monkeypatch, mid, labels):
    from backend.api import transcript as transcript_api
    sent = []

    async def broadcast(data):
        sent.append(data)

    async def reindex(segs):
        pass
    monkeypatch.setattr(transcript_api, "broadcast_transcript", broadcast)
    monkeypatch.setattr(recording, "reindex_edited_segments", reindex)
    monkeypatch.setattr(core, "label_pieces", lambda pieces: labels)

    async def run():
        service.finish(mid, service.LIVE_DEFAULT_NAME)
        await asyncio.gather(*service._tasks)
    asyncio.run(run())
    return sent[-1]


def _exported_meeting(db):
    from datetime import datetime
    m = Meeting(title="t", platform="local", channel_name="local", status="completed",
                started_at=datetime(2026, 12, 13, 2, 3, 4))
    db.add(m)
    db.commit()
    return m.id


def test_analysis_updates_existing_export(enabled, db, monkeypatch):
    """停止時自動匯出的檔案在分析完成之前產生：分析改了名稱後自動重新匯出"""
    from backend.core import export
    monkeypatch.setattr(export, "TRANSCRIPTS_DIR", enabled / "transcripts")
    (enabled / "transcripts").mkdir()
    mid = _exported_meeting(db)
    a, b = _segment(db, mid, "系統音訊", 1), _segment(db, mid, "系統音訊", 2)
    out = export.export_transcript(mid)
    txt = Path(out["txt_path"])
    assert "說話者 1" not in txt.read_text(encoding="utf-8")
    service.begin(mid)
    service.add(mid, a, np.ones(RATE, np.float32))
    service.add(mid, b, np.ones(RATE, np.float32))
    done = _run_analysis(monkeypatch, mid, {a: 1, b: 2})
    assert done["state"] == "done" and done["reexported"] is True
    content = txt.read_text(encoding="utf-8")
    assert "說話者 1: 第1句" in content and "說話者 2: 第2句" in content


def test_analysis_does_not_create_export(enabled, db, monkeypatch):
    """沒有匯出過的會議：不主動產生匯出檔"""
    from backend.core import export
    monkeypatch.setattr(export, "TRANSCRIPTS_DIR", enabled / "transcripts")
    (enabled / "transcripts").mkdir()
    mid = _exported_meeting(db)
    a, b = _segment(db, mid, "系統音訊", 1), _segment(db, mid, "系統音訊", 2)
    service.begin(mid)
    service.add(mid, a, np.ones(RATE, np.float32))
    service.add(mid, b, np.ones(RATE, np.float32))
    done = _run_analysis(monkeypatch, mid, {a: 1, b: 2})
    assert done["reexported"] is False
    assert not list((enabled / "transcripts").iterdir())
    assert not list((enabled / "data" / "meetings").rglob("逐字稿*"))


def test_exports_run_one_at_a_time(monkeypatch):
    """停止時的匯出與分析後的重新匯出依序執行：最後寫入的一定讀到最新的名稱"""
    from backend.core import export
    seen = []
    monkeypatch.setattr(export, "_export_transcript", lambda mid: seen.append(export._export_lock.locked()))
    export.export_transcript("x")
    assert seen == [True]


def test_finish_without_begin_does_nothing(enabled):
    async def run():
        service.finish("never-started", service.LIVE_DEFAULT_NAME)
        assert not service._tasks
    asyncio.run(run())


def test_resume_leftovers(enabled, db, monkeypatch):
    done = _meeting(db, platform="file")
    service.begin(done)
    service.add(done, 1, np.ones(RATE, np.float32))
    service.begin("deadbeef")                         # 會議已不存在
    service.add("deadbeef", 1, np.ones(RATE, np.float32))
    monkeypatch.setattr(service, "_active", set())    # 模擬重新啟動
    calls = []
    monkeypatch.setattr(service, "finish", lambda mid, name: calls.append((mid, name)))
    assert service.resume_leftovers() == 1
    assert calls == [(done, service.FILE_DEFAULT_NAME)]
    assert not service._path("deadbeef").exists()


def test_resume_leftovers_deletes_when_disabled(enabled, db, monkeypatch):
    mid = _meeting(db)
    service.begin(mid)
    service.add(mid, 1, np.ones(RATE, np.float32))
    monkeypatch.setenv("AUTO_DIARIZATION", "False")
    assert service.resume_leftovers() == 0
    assert not service._path(mid).exists()


# ── 即時錄音的串接 ──────────────────────────

def test_on_transcript_keeps_only_system_track(enabled, db, monkeypatch):
    from backend.api import transcript as transcript_api
    mid = _meeting(db, status="recording")
    service.begin(mid)

    async def broadcast(data):
        pass
    monkeypatch.setattr(transcript_api, "broadcast_transcript", broadcast)
    monkeypatch.setattr(recording, "current_meeting_id", mid)
    monkeypatch.setattr(recording, "_index_segment_async", lambda seg: asyncio.sleep(0))
    monkeypatch.setenv("ENABLE_CORRECTION", "False")

    def result(speaker_id, name, ts):
        return TranscriptResult(speaker_id=speaker_id, speaker_name=name, text="你好", timestamp=ts,
                                confidence=0.0, language="zh", inference_ms=1.0,
                                audio=np.full(RATE, 0.1, np.float32))

    async def run():
        await recording.on_transcript(result("local_system", "系統音訊", 1.0))
        await recording.on_transcript(result("local_mic", "我", 2.0))
        await asyncio.sleep(0)
    asyncio.run(run())
    pieces = service._read(service._path(mid))
    db.expire_all()
    system_id = db.query(TranscriptSegment).filter_by(meeting_id=mid, speaker_id="local_system").one().id
    assert [k for k, _ in pieces] == [system_id]


# ── 會議室模式（多人共用麥克風）──────────────────────────

def _feed(monkeypatch, mid, items):
    """以即時錄音的流程存入段落：items = [(speaker_id, 名稱, 秒)]，回傳段落 ID"""
    from backend.api import transcript as transcript_api

    async def broadcast(data):
        pass
    monkeypatch.setattr(transcript_api, "broadcast_transcript", broadcast)
    monkeypatch.setattr(recording, "current_meeting_id", mid)
    monkeypatch.setattr(recording, "_index_segment_async", lambda seg: asyncio.sleep(0))
    monkeypatch.setenv("ENABLE_CORRECTION", "False")

    async def run():
        for sid, name, ts in items:
            await recording.on_transcript(TranscriptResult(
                speaker_id=sid, speaker_name=name, text="你好", timestamp=ts, confidence=0.0, language="zh",
                inference_ms=1.0, audio=np.full(RATE, 0.1, np.float32)))
        await asyncio.sleep(0)
    asyncio.run(run())
    s = get_session()
    try:
        return [x.id for x in s.query(TranscriptSegment).filter_by(meeting_id=mid).order_by(TranscriptSegment.timestamp)]
    finally:
        s.close()


def test_room_mode_keeps_microphone_track_separately(enabled, db, monkeypatch):
    monkeypatch.setenv("ROOM_DIARIZATION", "True")
    mid = _meeting(db, status="recording")
    assert service.begin(mid)
    sys_id, mic_id = _feed(monkeypatch, mid, [("local_system", "系統音訊", 1.0), ("local_mic", "主持人", 2.0)])
    assert [k for k, _ in service._read(service._path(mid))] == [sys_id]
    assert [k for k, _ in service._read(service._path(mid, service.MIC))] == [mic_id]
    assert "主持人" in service._name_path(mid).read_text(encoding="utf-8")


def test_room_mode_off_by_default(enabled, db, monkeypatch):
    assert config.Settings().room_diarization is False
    mid = _meeting(db, status="recording")
    service.begin(mid)
    _feed(monkeypatch, mid, [("local_mic", "我", 1.0)])
    assert not service._path(mid, service.MIC).exists()      # 麥克風＝我：不保留現場的語音


def test_room_mode_labels_onsite_and_remote_separately(enabled, db, monkeypatch):
    monkeypatch.setenv("ROOM_DIARIZATION", "True")
    mid = _meeting(db, status="recording")
    service.begin(mid)
    ids = _feed(monkeypatch, mid, [("local_mic", "我", 1.0), ("local_system", "系統音訊", 2.0),
                                   ("local_mic", "我", 3.0), ("local_mic", "我", 4.0),
                                   ("local_system", "系統音訊", 5.0)])
    _db = get_session()
    _db.query(TranscriptSegment).filter_by(id=ids[3]).update({"speaker_name": "陳主席"})   # 使用者已改過
    _db.commit()
    _db.close()
    fake = {ids[0]: 1, ids[2]: 2, ids[3]: 2, ids[1]: 1, ids[4]: 2}
    monkeypatch.setattr(core, "label_pieces", lambda pieces: {k: fake[k] for k, _ in pieces})
    changed, speakers = service._work(mid, service.LIVE_DEFAULT_NAME)
    assert speakers == 4
    assert _names(db, mid) == ["現場 1", "說話者 1", "現場 2", "陳主席", "說話者 2"]
    assert [s.id for s in changed] == [ids[0], ids[1], ids[2], ids[4]]       # 依時間排序
    assert not list((enabled / "data" / "speech_tmp").glob(mid + "*"))      # 暫存與名稱檔都刪除


def test_room_mode_single_onsite_speaker_keeps_name(enabled, db, monkeypatch):
    monkeypatch.setenv("ROOM_DIARIZATION", "True")
    mid = _meeting(db, status="recording")
    service.begin(mid)
    ids = _feed(monkeypatch, mid, [("local_mic", "我", 1.0), ("local_mic", "我", 2.0)])
    monkeypatch.setattr(core, "label_pieces", lambda pieces: {k: 1 for k, _ in pieces})
    service._work(mid, service.LIVE_DEFAULT_NAME)
    assert _names(db, mid) == ["我", "我"]
    assert ids


def test_room_mode_discard_and_resume(enabled, db, monkeypatch):
    monkeypatch.setenv("ROOM_DIARIZATION", "True")
    gone = _meeting(db, status="recording")
    service.begin(gone)
    _feed(monkeypatch, gone, [("local_mic", "我", 1.0)])
    service.discard(gone)
    assert not list((enabled / "data" / "speech_tmp").glob(gone + "*"))

    mid = _meeting(db, status="recording")
    service.begin(mid)
    _feed(monkeypatch, mid, [("local_mic", "我", 1.0), ("local_system", "系統音訊", 2.0)])
    db.query(Meeting).filter_by(id=mid).update({"status": "completed"})
    db.commit()
    monkeypatch.setattr(service, "_active", set())          # 模擬重新啟動
    calls = []
    monkeypatch.setattr(service, "finish", lambda m, name: calls.append(m))
    assert service.resume_leftovers() == 1                  # 兩個暫存檔、同一場只排一次
    assert calls == [mid]
    assert service._path(mid, service.MIC).exists()

    monkeypatch.setenv("ROOM_DIARIZATION", "False")         # 重新啟動前關閉會議室模式：不保留現場的語音
    calls.clear()
    assert service.resume_leftovers() == 1
    assert not service._path(mid, service.MIC).exists() and service._path(mid).exists()


# ── 設定 ──────────────────────────

def test_setting_defaults_on(monkeypatch):
    monkeypatch.delenv("AUTO_DIARIZATION", raising=False)
    assert config.Settings().auto_diarization is True
    monkeypatch.setenv("AUTO_DIARIZATION", "False")
    assert config.Settings().auto_diarization is False
