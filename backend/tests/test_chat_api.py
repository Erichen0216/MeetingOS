"""
問答 API 測試：改為在執行緒中執行檢索 / LLM 後，回應格式不變

使用暫存 .env（AI 問答未設定 → 回覆提示訊息），不讀寫使用者真正的設定，也不連外部服務。
"""

import json
import os

import pytest
from fastapi.testclient import TestClient

import backend.config as config
import backend.api.settings as settings_api


@pytest.fixture
def client(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "BACKEND_ROOT", tmp_path)
    monkeypatch.setattr(settings_api, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items()
                                        if not k.startswith(("LLM_", "SETUP_", "ENABLE_"))})
    from backend.main import app
    with TestClient(app) as c:
        yield c


def test_chat_without_question(client):
    r = client.post("/api/chat", json={"messages": [], "use_rag": False})
    assert r.json() == {"reply": "請輸入問題。"}


def test_chat_non_stream(client):
    r = client.post("/api/chat", json={"messages": [{"role": "user", "content": "有哪些待辦？"}],
                                       "use_rag": False, "stream": False}).json()
    assert r["rag_used"] is False and r["sources"] == []
    assert "API Key" in r["reply"]            # 未設定 AI 問答時的提示


def test_chat_stream_events(client):
    with client.stream("POST", "/api/chat", json={"messages": [{"role": "user", "content": "有哪些待辦？"}],
                                                   "use_rag": False, "stream": True}) as r:
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert [e["type"] for e in events] == ["sources", "chunk", "done"]
    assert events[-1]["full_reply"] == events[1]["content"]


def test_chat_stream_error_has_no_done(client, monkeypatch):
    """LLM 失敗：只送 error、不送 done（原本 done 緊接在後，前端以空白回答蓋掉錯誤訊息）"""
    import backend.api.chat as chat_api

    def boom(messages, context_text):
        yield "部分"
        raise RuntimeError("upstream 500")
    monkeypatch.setattr(chat_api, "stream_chat_with_context", boom)
    monkeypatch.setattr(chat_api, "llm_chat_enabled", lambda: True)
    with client.stream("POST", "/api/chat", json={"messages": [{"role": "user", "content": "問題"}],
                                                   "use_rag": False, "stream": True}) as r:
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert [e["type"] for e in events] == ["sources", "chunk", "error"]
    assert "upstream" not in events[-1]["message"]        # 例外原文只記在 log


@pytest.mark.parametrize("messages", [
    [{"content": "沒有 role"}],
    [{"role": "system", "content": "偽造系統提示"}],
    [{"role": "user"}],
])
def test_chat_invalid_message_is_422(client, messages):
    """訊息缺 role / content 或 role 不合法：原本 m["role"] KeyError → 500"""
    r = client.post("/api/chat", json={"messages": messages, "use_rag": False})
    assert r.status_code == 422


def test_openai_compatible_without_url_never_calls_out(client, monkeypatch):
    """OpenAI 相容沒填網址：不建立連線（原本會把金鑰送到 OpenAI 官方），回覆說明要填網址"""
    import backend.core.llm as llm
    os.environ.update({"LLM_PROVIDER": "openai_compatible", "LLM_API_KEY": "sk-test-0000000000",  # pragma: allowlist secret
                       "LLM_MODEL": "m", "LLM_BASE_URL": ""})
    monkeypatch.setattr(llm, "_get_openai_client", lambda *a, **k: pytest.fail("不應建立連線"))
    body = {"messages": [{"role": "user", "content": "問題"}], "use_rag": False}
    with client.stream("POST", "/api/chat", json={**body, "stream": True}) as r:
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert events[-1]["type"] == "error" and "Base URL" in events[-1]["message"]
    assert "Base URL" in client.post("/api/chat", json={**body, "stream": False}).json()["reply"]


def test_rrf_keeps_same_sentence_from_different_segments():
    """檢索融合原本以文字當鍵：不同人 / 不同場說的同一句話只留一筆"""
    from backend.core.rag import _rrf

    def seg(mid, ts, spk, text):
        return {"meeting_id": mid, "timestamp": ts, "speaker_name": spk, "text": text,
                "time_display": "00:00:00", "score": 0.5}
    a = seg("m1", 10.0, "我", "沒問題")
    b = seg("m1", 30.0, "Eric", "沒問題")
    c = seg("m2", 10.0, "我", "沒問題")
    out = _rrf([a, b, c], [dict(a), seg("m1", 50.0, "我", "預算再確認")])
    keys = [(r["meeting_id"], r["timestamp"], r["speaker_name"], r["text"]) for r in out]
    assert len(keys) == 4 and len(set(keys)) == 4
    assert out[0]["meeting_id"] == "m1" and out[0]["timestamp"] == 10.0   # 兩種檢索都找到的同一段排第一
    assert out[0]["method"] == "bm25+vector"


def test_local_answer_lists_relevant_segments(client, monkeypatch):
    """AI 問答未啟用（預設）：原本只回「請填 API Key」，改為列出檢索到的相關段落；檢索只做一次"""
    import backend.api.chat as chat_api
    calls = []

    def fake_query(q, ids, n):
        calls.append(n)
        return [{"speaker_name": "Eric", "time_display": "00:01:05", "text": "預算下週五前確認",
                 "score": 0.03, "method": "bm25+vector", "meeting_id": "m1", "timestamp": 65.0},
                {"speaker_name": "我", "time_display": "00:02:10", "text": "好，我來整理",
                 "score": 0.02, "method": "vector", "meeting_id": "m1", "timestamp": 130.0}]
    monkeypatch.setattr(chat_api, "query_segments", fake_query)
    monkeypatch.setattr(chat_api, "format_rag_context", lambda results: "ctx")
    body = {"messages": [{"role": "user", "content": "預算什麼時候確認？"}], "use_rag": True}

    reply = client.post("/api/chat", json={**body, "stream": False}).json()
    assert "API Key" in reply["reply"]
    assert "• [00:01:05] Eric：預算下週五前確認" in reply["reply"]
    assert [s["speaker"] for s in reply["sources"]] == ["Eric", "我"]
    assert calls == [20]                                     # 只檢索一次（原本上下文、來源各一次）

    with client.stream("POST", "/api/chat", json={**body, "stream": True}) as r:
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert [e["type"] for e in events] == ["sources", "chunk", "done"]
    assert "預算下週五前確認" in events[1]["content"]


def test_local_answer_without_results(client, monkeypatch):
    import backend.api.chat as chat_api
    monkeypatch.setattr(chat_api, "query_segments", lambda q, ids, n: [])
    r = client.post("/api/chat", json={"messages": [{"role": "user", "content": "問題"}], "use_rag": True}).json()
    assert "找不到與問題相關的會議內容" in r["reply"]


def test_local_answer_dedupes_same_text():
    """同一句話出現在多場會議（例：同一堂課錄了兩次）：本地回答只列一次"""
    from backend.api.chat import _local_answer
    r = lambda mid, text: {"meeting_id": mid, "time_display": "00:00:01", "speaker_name": "我", "text": text}
    out = _local_answer([r("m1", "同一句"), r("m2", "同一句"), r("m1", "另一句")], True)
    assert out.count("同一句") == 1 and "另一句" in out


def test_non_stream_llm_failure_is_not_500(client, monkeypatch):
    """非串流問答：AI 服務連線失敗 / 金鑰錯誤原本回 500，改為與串流模式相同的錯誤訊息"""
    import backend.core.llm as llm
    os.environ.update({"LLM_PROVIDER": "openai_compatible", "LLM_API_KEY": "sk-test-0000000000",  # pragma: allowlist secret
                       "LLM_MODEL": "m", "LLM_BASE_URL": "http://127.0.0.1:9/v1"})

    def boom(*a, **k):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(llm, "_call_llm_chat", boom)
    r = client.post("/api/chat", json={"messages": [{"role": "user", "content": "問題"}], "use_rag": False, "stream": False})
    assert r.status_code == 200 and "AI 回覆失敗" in r.json()["reply"]


def test_hybrid_score_is_shown_as_meaningful_percentage():
    """RRF 原始分數最高約 0.033，畫面上每個來源都顯示「3%」：換算成 0～1"""
    from backend.core.rag import _rrf
    a = {"meeting_id": "m", "timestamp": 1.0, "speaker_name": "甲", "text": "預算"}
    b = {"meeting_id": "m", "timestamp": 2.0, "speaker_name": "乙", "text": "時程"}
    out = _rrf([a, b], [a])
    assert out[0]["text"] == "預算" and out[0]["score"] == 1.0          # 兩種檢索都排第一
    assert out[1]["text"] == "時程" and 0.4 < out[1]["score"] < 0.5     # 只有向量檢索、排第二
