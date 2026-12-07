"""
錄音中關閉視窗 / 程式當機後的收尾

- 啟動時把卡在「錄音中 / 暫停」的會議改為完成（原本永遠停在錄音中）
- 關閉視窗時若還在錄音，先停止錄音（原本最後一段語音遺失）

資料庫為 conftest.py 設定的暫存資料庫，不碰使用者真正的資料。
"""

import io
import json
import time
from datetime import datetime, timedelta

import pytest

from backend.db.database import get_session, init_db
from backend.db.models import Meeting, TranscriptSegment
from backend.services import recording


@pytest.fixture
def db():
    init_db()
    s = get_session()
    s.query(TranscriptSegment).delete()
    s.query(Meeting).delete()
    s.commit()
    yield s
    s.close()


def _meeting(db, mid, status, started=None, stopped=None, duration=0.0, seg_ts=()):
    db.add(Meeting(id=mid, title=mid, status=status, started_at=started, stopped_at=stopped, duration_sec=duration))
    for i, ts in enumerate(seg_ts):
        db.add(TranscriptSegment(meeting_id=mid, speaker_id="mic", speaker_name="我", text=f"第 {i} 句", timestamp=ts))
    db.commit()


def test_recover_unfinished_meetings(db):
    t0 = datetime(2026, 12, 5, 10, 0, 0)
    _meeting(db, "rec", "recording", started=t0, seg_ts=[0.0, 12.5, 61.2])
    _meeting(db, "paused", "paused", started=t0)                       # 沒有任何逐字稿
    _meeting(db, "done", "completed", started=t0, stopped=t0 + timedelta(seconds=30), duration=30.0, seg_ts=[5.0])

    assert recording.recover_unfinished_meetings() == 2

    db.expire_all()
    rec, paused, done = (db.get(Meeting, m) for m in ("rec", "paused", "done"))
    assert rec.status == "completed" and rec.duration_sec == 61.2
    assert rec.stopped_at == t0 + timedelta(seconds=61.2)
    assert paused is None                       # 沒有任何逐字稿：不留下空會議（與正常停止一致）
    assert recording.recovered_meeting_ids == ["rec"]     # 有逐字稿的才需要重建檢索索引
    assert (done.status, done.duration_sec, done.stopped_at) == ("completed", 30.0, t0 + timedelta(seconds=30))
    assert recording.recover_unfinished_meetings() == 0                # 再執行一次不會重複處理


# ── app.py：關閉視窗時停止錄音 ──────────────────────

class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


@pytest.fixture
def fake_http(monkeypatch):
    import app
    calls, state = [], {"recording_state": "recording", "fail": False}

    def urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        method = "GET" if isinstance(req, str) else req.get_method()
        calls.append((method, url.split("/", 3)[-1], timeout))
        if state["fail"]:
            raise ConnectionRefusedError()
        if url.endswith("/api/status"):
            return _Resp(json.dumps({"recording_state": state["recording_state"]}).encode())
        return _Resp(json.dumps({"ok": True, "meeting_id": "m1"}).encode())

    monkeypatch.setattr(app.urllib.request, "urlopen", urlopen)
    return app, calls, state


@pytest.mark.parametrize("rec_state", ["recording", "paused"])
def test_window_close_stops_recording(fake_http, rec_state):
    app, calls, state = fake_http
    state["recording_state"] = rec_state
    app.stop_recording_on_exit(8000)
    assert [(m, u) for m, u, _ in calls] == [("GET", "api/status"), ("POST", "api/local-recording/stop")]
    assert calls[1][2] >= 60          # 要等最後一段轉錄完，不能太快逾時


def test_window_close_when_idle_does_nothing(fake_http):
    app, calls, state = fake_http
    state["recording_state"] = "idle"
    app.stop_recording_on_exit(8000)
    assert [m for m, _, _ in calls] == ["GET"]


def test_window_close_server_unreachable_does_not_raise(fake_http):
    app, calls, state = fake_http
    state["fail"] = True
    app.stop_recording_on_exit(8000)       # 不丟例外，程式照常結束（下次啟動再收尾）


# ── 開始錄音到一半出錯 ──────────────────────

def test_start_failure_midway_rolls_back(db, monkeypatch):
    """收音模組開始時丟出例外：原本回 500 但狀態仍是「錄音中」、也無法再開始；
    改為回報錯誤、狀態回到 idle、不留下空會議"""
    import asyncio
    import backend.core.local_audio as la
    import backend.core.segmenter as seg

    recording.init_pipeline()
    t = recording.audio_pipeline.transcriber
    monkeypatch.setattr(t, "apply_settings", lambda *a, **k: None)
    monkeypatch.setattr(t, "load", lambda: None)
    monkeypatch.setattr(seg, "warmup_vad", lambda: None)

    def broken_start(self, **kw):
        self._running = True                  # 與實際情況相同：已標記執行中才出錯
        raise ValueError("cannot convert float NaN to integer")
    monkeypatch.setattr(la.LocalAudioCapture, "start", broken_start)

    async def run():
        r = await recording.start_local_recording({})
        return r, recording.recording_state()

    r, state = asyncio.run(run())
    assert r["ok"] is False and "錄音裝置" in r["error"]
    assert state == "idle"
    assert recording.current_meeting_id is None
    db.expire_all()
    assert db.query(Meeting).count() == 0

    # 回滾後可以再開始：裝置恢復正常 → 開始、停止都成功
    def working_start(self, **kw):
        self._running = True
        return {"mic": "FAKE-MIC", "loopback": None}
    monkeypatch.setattr(la.LocalAudioCapture, "start", working_start)

    async def run_again(with_segment):
        r1 = await recording.start_local_recording({})
        s1 = recording.recording_state()
        if with_segment:
            db.add(TranscriptSegment(meeting_id=r1["meeting_id"], speaker_id="mic", speaker_name="我",
                                     text="有內容", timestamp=1.0))
            db.commit()
        r2 = await recording.stop_local_recording()
        return r1, s1, r2, recording.recording_state()

    r1, s1, r2, s2 = asyncio.run(run_again(with_segment=True))
    assert r1["ok"] is True and s1 == "recording"
    assert r2["ok"] is True and r2["meeting_id"] == r1["meeting_id"] and s2 == "idle"
    db.expire_all()
    assert db.get(Meeting, r1["meeting_id"]).status == "completed"

    # 開始後沒有任何逐字稿就停止：不留下空會議（原本歷史列表會多出 0 段的會議）
    r1, _, r2, s2 = asyncio.run(run_again(with_segment=False))
    assert r2 == {"ok": True, "meeting_id": None, "empty": True} and s2 == "idle"
    db.expire_all()
    assert db.get(Meeting, r1["meeting_id"]) is None


# ── 會議列表 ──────────────────────

def test_meeting_list_limits(db):
    """歷史列表原本只取最近 20 場；limit 超大時 SQLite 溢位回 500"""
    from fastapi.testclient import TestClient
    from backend.main import app
    t0 = datetime(2026, 12, 1, 9, 0, 0)
    for i in range(25):
        _meeting(db, f"m{i:02d}", "completed", started=t0 + timedelta(hours=i))
    with TestClient(app) as c:
        assert len(c.get("/api/meetings").json()["meetings"]) == 20          # 預設不變
        d = c.get("/api/meetings?limit=1000").json()
        assert len(d["meetings"]) == 25 and d["total"] == 25
        for q in ["limit=10000000000000000000", "limit=0", "limit=-1", "offset=-1"]:
            assert c.get(f"/api/meetings?{q}").status_code == 422, q


def test_stop_waits_for_pending_corrections(db, monkeypatch):
    """AI 校正開啟時，停止後立刻匯出原本可能拿到校正前的文字：停止要等進行中的校正完成"""
    import asyncio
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

    async def run():
        r = await recording.start_local_recording({})
        db.add(TranscriptSegment(meeting_id=r["meeting_id"], speaker_id="mic", speaker_name="我", text="原文", timestamp=1.0))
        db.commit()
        done = []

        async def slow_correction():
            await asyncio.sleep(0.3)
            done.append(True)
        task = asyncio.create_task(slow_correction())
        recording._pending_corrections.add(task)
        task.add_done_callback(recording._pending_corrections.discard)
        await recording.stop_local_recording()
        return done, len(recording._pending_corrections)

    done, pending = asyncio.run(run())
    assert done == [True] and pending == 0


# ── 會議改名 / 刪除 ──────────────────────

def test_rename_and_delete_meeting(db, monkeypatch):
    from fastapi.testclient import TestClient
    from backend.main import app
    import backend.core.rag as rag
    deleted_index = []
    monkeypatch.setattr(rag, "delete_meeting_index", deleted_index.append)
    _meeting(db, "m1", "completed", started=datetime(2026, 12, 1, 9), seg_ts=[1.0, 2.0])
    _meeting(db, "m2", "completed", started=datetime(2026, 12, 1, 10), seg_ts=[1.0])
    with TestClient(app) as c:
        r = c.patch("/api/meetings/m1", json={"title": "  週會   第 3 次 "})
        assert r.status_code == 200 and r.json()["title"] == "週會 第 3 次"
        for bad in ["", "   ", "x" * 101]:
            assert c.patch("/api/meetings/m1", json={"title": bad}).status_code == 422, bad
        assert c.patch("/api/meetings/nope", json={"title": "x"}).status_code == 404

        assert c.delete("/api/meetings/m1").status_code == 200
        assert c.get("/api/meetings/m1").status_code == 404
        for _ in range(250):                    # 索引在背景刪除（與新增索引同一個執行緒）
            if deleted_index:
                break
            time.sleep(0.02)
        assert deleted_index == ["m1"]
        assert c.delete("/api/meetings/m1").status_code == 404
    db.expire_all()
    assert db.query(TranscriptSegment).filter_by(meeting_id="m1").count() == 0     # 逐字稿一併刪除
    assert db.query(TranscriptSegment).filter_by(meeting_id="m2").count() == 1     # 其他會議不受影響


def test_cannot_delete_meeting_being_recorded(db, monkeypatch):
    from fastapi.testclient import TestClient
    from backend.main import app
    _meeting(db, "live", "recording", started=datetime(2026, 12, 1, 9))
    with TestClient(app) as c:
        monkeypatch.setattr(recording, "current_meeting_id", "live")
        r = c.delete("/api/meetings/live")
        assert r.status_code == 409 and "錄音" in r.json()["detail"]


# ── 重新整理頁面 ──────────────────────

def test_status_reports_elapsed_for_restoring_ui(db, monkeypatch):
    """錄音中重新整理頁面：前端依 /api/status 恢復錄音中的畫面與計時"""
    from fastapi.testclient import TestClient
    from backend.main import app
    with TestClient(app) as c:
        st = c.get("/api/status").json()
        assert st["recording_state"] == "idle" and st["elapsed_sec"] is None

        class Pipeline:
            def elapsed(self):
                return 75.26

            async def stop(self, drain=True):
                pass
        monkeypatch.setattr(recording, "audio_pipeline", Pipeline())
        monkeypatch.setattr(recording, "recording_state", lambda: "paused")
        monkeypatch.setattr(recording, "current_meeting_id", "m-live")
        st = c.get("/api/status").json()
        assert (st["recording_state"], st["current_meeting_id"], st["elapsed_sec"]) == ("paused", "m-live", 75.3)


def test_index_html_is_revalidated():
    """程式更新後不能顯示快取的舊頁面"""
    from fastapi.testclient import TestClient
    from backend.main import app
    with TestClient(app) as c:
        r = c.get("/")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"


def test_deleting_meeting_waits_for_queued_indexing(db, monkeypatch):
    """刪除會議時，排隊中的新增索引（例如錄音剛停止、第一次索引還在載入模型）要先完成，
    刪除排在後面：原本刪除先做完，排隊的新增索引隨後把已刪除的內容寫回檢索資料"""
    import threading
    from fastapi.testclient import TestClient
    from backend.main import app
    import backend.core.rag as rag
    events, gate = [], threading.Event()
    monkeypatch.setattr(rag, "delete_meeting_index", lambda mid: events.append(("delete", mid)))
    _meeting(db, "m1", "completed", started=datetime(2026, 12, 1, 9), seg_ts=[1.0])
    with TestClient(app) as c:
        def slow_index():                       # 模擬排隊中的新增索引（正在載入模型）
            gate.wait(5)
            events.append(("index", "m1"))
        recording._rag_executor.submit(slow_index)
        assert c.delete("/api/meetings/m1").status_code == 200     # 不等模型載入就回應
        gate.set()
        for _ in range(250):
            if len(events) == 2:
                break
            time.sleep(0.02)
    assert events == [("index", "m1"), ("delete", "m1")]


def test_recovered_meetings_are_reindexed(db, monkeypatch):
    """當機後收尾的會議在背景重建檢索索引"""
    import backend.core.rag as rag
    indexed = []
    monkeypatch.setattr(rag, "index_meeting", indexed.append)
    _meeting(db, "rec", "recording", started=datetime(2026, 12, 1, 9), seg_ts=[1.0])
    recording.recover_unfinished_meetings()
    recording.index_recovered_meetings(recording.recovered_meeting_ids)
    recording._rag_executor.submit(lambda: None).result(5)     # 等背景工作完成
    assert indexed == ["rec"]
