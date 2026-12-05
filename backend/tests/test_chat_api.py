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
