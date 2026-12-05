"""
編輯逐字稿：改文字、改說話者（可一次改同名的全部段落）、刪除段落

- 修改後重新索引，問答不會搜到改之前的文字
- AI 校正晚於使用者修改完成時，不覆寫使用者的版本

資料庫為 conftest.py 設定的暫存資料庫，不碰使用者真正的資料。
"""

import asyncio
import time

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


@pytest.fixture
def index_calls(monkeypatch):
    """不載入 embedding 模型：記錄索引更新的呼叫"""
    import backend.core.rag as rag
    calls = {"reindex": [], "delete": []}
    monkeypatch.setattr(rag, "reindex_segments",
                        lambda segs: calls["reindex"].append([(s.id, s.text, s.speaker_name) for s in segs]))
    monkeypatch.setattr(rag, "delete_segment_index", calls["delete"].append)
    return calls


def _seed(db):
    db.add(Meeting(id="m1", title="m1", status="completed"))
    db.add(Meeting(id="m2", title="m2", status="completed"))
    rows = [("m1", "對方", "第一句", 1.0), ("m1", "我", "第二句", 2.0),
            ("m1", "對方", "第三句", 3.0), ("m2", "對方", "別場", 1.0)]
    segs = [TranscriptSegment(meeting_id=m, speaker_id="x", speaker_name=sp, text=t, timestamp=ts)
            for m, sp, t, ts in rows]
    db.add_all(segs)
    db.commit()
    return [s.id for s in segs]


def _client():
    from fastapi.testclient import TestClient
    from backend.main import app
    return TestClient(app)


def _wait_for(cond, timeout=5.0):
    """索引在背景更新：等它完成再檢查"""
    end = time.monotonic() + timeout
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)


def _texts(db, mid):
    db.expire_all()
    return [(s.speaker_name, s.text) for s in
            db.query(TranscriptSegment).filter_by(meeting_id=mid).order_by(TranscriptSegment.timestamp)]


def test_edit_text(db, index_calls):
    ids = _seed(db)
    with _client() as c:
        r = c.patch(f"/api/meetings/m1/segments/{ids[1]}", json={"text": "  改過的第二句 \n"})
        assert r.status_code == 200
        segs = r.json()["segments"]
        assert [(s["id"], s["text"], s["speaker_name"]) for s in segs] == [(ids[1], "改過的第二句", "我")]
        _wait_for(lambda: index_calls["reindex"])
    assert _texts(db, "m1") == [("對方", "第一句"), ("我", "改過的第二句"), ("對方", "第三句")]
    assert index_calls["reindex"] == [[(ids[1], "改過的第二句", "我")]]


def test_rename_speaker_one_or_all(db, index_calls):
    ids = _seed(db)
    with _client() as c:
        # 只改這一段
        r = c.patch(f"/api/meetings/m1/segments/{ids[0]}", json={"speaker_name": "王大明"})
        assert [s["id"] for s in r.json()["segments"]] == [ids[0]]
        assert _texts(db, "m1") == [("王大明", "第一句"), ("我", "第二句"), ("對方", "第三句")]

        # 同名全部改：只改這場會議中與這段同名的，別場不受影響
        r = c.patch(f"/api/meetings/m1/segments/{ids[2]}", json={"speaker_name": "  李小華 ", "rename_all": True})
        assert r.status_code == 200
        assert [s["id"] for s in r.json()["segments"]] == [ids[2]]
        r = c.patch(f"/api/meetings/m1/segments/{ids[0]}", json={"speaker_name": "李小華", "rename_all": True})
        assert [s["id"] for s in r.json()["segments"]] == [ids[0]]
        assert _texts(db, "m1") == [("李小華", "第一句"), ("我", "第二句"), ("李小華", "第三句")]
        assert _texts(db, "m2") == [("對方", "別場")]

        # 同時改文字與說話者、全部改名：文字只改指定的那一段
        r = c.patch(f"/api/meetings/m1/segments/{ids[0]}",
                    json={"text": "新第一句", "speaker_name": "陳雅婷", "rename_all": True})
        assert sorted(s["id"] for s in r.json()["segments"]) == sorted([ids[0], ids[2]])
        assert _texts(db, "m1") == [("陳雅婷", "新第一句"), ("我", "第二句"), ("陳雅婷", "第三句")]

        # 前面 4 次修改的索引在背景更新：等它們都完成，再確認「沒有實際改變」不會重新索引
        _wait_for(lambda: len(index_calls["reindex"]) == 4)
        assert len(index_calls["reindex"]) == 4
        r = c.patch(f"/api/meetings/m1/segments/{ids[1]}", json={"text": "第二句"})
        assert r.status_code == 200 and r.json()["segments"] == []
        time.sleep(0.3)
        assert len(index_calls["reindex"]) == 4


def test_edit_rejects_bad_input(db, index_calls):
    ids = _seed(db)
    with _client() as c:
        url = f"/api/meetings/m1/segments/{ids[0]}"
        for body in [{}, {"text": "   "}, {"speaker_name": " "}, {"text": "x" * 5001},
                     {"speaker_name": "x" * 51}, {"text": None, "speaker_name": None}]:
            assert c.patch(url, json=body).status_code == 422, body
        # 段落不屬於這場會議 / 不存在
        assert c.patch(f"/api/meetings/m2/segments/{ids[0]}", json={"text": "x"}).status_code == 404
        assert c.patch("/api/meetings/m1/segments/999999", json={"text": "x"}).status_code == 404
        assert c.patch("/api/meetings/m1/segments/abc", json={"text": "x"}).status_code == 422
    assert _texts(db, "m1") == [("對方", "第一句"), ("我", "第二句"), ("對方", "第三句")]
    assert index_calls["reindex"] == []


def test_delete_segment(db, index_calls):
    ids = _seed(db)
    with _client() as c:
        assert c.delete(f"/api/meetings/m2/segments/{ids[0]}").status_code == 404     # 不是這場的
        assert c.delete(f"/api/meetings/m1/segments/{ids[1]}").status_code == 200
        assert c.delete(f"/api/meetings/m1/segments/{ids[1]}").status_code == 404
        assert c.get("/api/meetings/m1").json()["segment_count"] == 2
        _wait_for(lambda: index_calls["delete"])
    assert _texts(db, "m1") == [("對方", "第一句"), ("對方", "第三句")]
    assert index_calls["delete"] == [ids[1]]


def test_reindex_segments_drops_too_short_text(monkeypatch):
    """改成太短（不會被索引）的文字：刪除舊索引，否則問答仍會搜到改之前的內容"""
    import backend.core.rag as rag
    indexed, deleted = [], []
    monkeypatch.setattr(rag, "index_segment", lambda s: indexed.append(s.id))
    monkeypatch.setattr(rag, "delete_segment_index", deleted.append)
    segs = [TranscriptSegment(id=1, meeting_id="m", speaker_id="x", speaker_name="a", text="正常的一句", timestamp=0),
            TranscriptSegment(id=2, meeting_id="m", speaker_id="x", speaker_name="a", text="嗯", timestamp=1)]
    rag.reindex_segments(segs)
    assert indexed == [1] and deleted == [2]


def test_ai_correction_does_not_overwrite_user_edit(db, monkeypatch):
    """AI 校正（最多 10 秒）期間使用者已手動修改：保留使用者的版本、不廣播校正結果"""
    ids = _seed(db)
    import backend.core.llm as llm
    import backend.api.transcript as transcript_api
    broadcasts = []

    async def fake_broadcast(msg):
        broadcasts.append(msg)
    monkeypatch.setattr(transcript_api, "broadcast_transcript", fake_broadcast)

    async def user_edits_during_correction(text):
        s = get_session()
        s.get(TranscriptSegment, ids[0]).text = "使用者改的"
        s.commit()
        s.close()
        return "AI 校正的"
    monkeypatch.setattr(llm, "correct_transcript_async", user_edits_during_correction)
    asyncio.run(recording._async_correct_transcript(ids[0], "m1", "第一句"))
    assert _texts(db, "m1")[0] == ("對方", "使用者改的")
    assert broadcasts == []

    # 沒有被改過的段落照常校正
    async def plain_correction(text):
        return "AI 校正的"
    monkeypatch.setattr(llm, "correct_transcript_async", plain_correction)
    monkeypatch.setattr(recording, "_index_segment_async", lambda seg: asyncio.sleep(0))
    asyncio.run(recording._async_correct_transcript(ids[2], "m1", "第三句"))
    assert _texts(db, "m1")[2] == ("對方", "AI 校正的")
    assert [b["segment_id"] for b in broadcasts] == [ids[2]]
