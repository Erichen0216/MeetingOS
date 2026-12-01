"""
LLM 輸出後處理測試
"""

import pytest

from backend.core.llm import _strip_think


@pytest.mark.parametrize("raw, expected", [
    # 實測 MiniMax-M2.7 摘要回覆的形式
    ("<think>We need answer Chinese structured.</think>\n\n### 1. 【參與者發言摘要】", "### 1. 【參與者發言摘要】"),
    ("<think>a\nb\nc</think>答案", "答案"),
    ("前言<think>x</think>後文", "前言後文"),
    ("沒有思考鏈的回覆", "沒有思考鏈的回覆"),
    ("答案<think>被截斷的思考", "答案"),
    ("", ""),
    (None, ""),
])
def test_strip_think(raw, expected):
    assert _strip_think(raw) == expected


# ── 即時糾錯（Ollama）────────────────────────────────────

import asyncio
import json

import httpx

import backend.core.llm as llm


@pytest.fixture
def fake_ollama(monkeypatch):
    """以 MockTransport 取代真正的 Ollama，記錄收到的請求"""
    calls = []
    state = {"handler": None}

    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda req: state["handler"](req, calls))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(llm.httpx, "AsyncClient", factory)
    monkeypatch.setattr(llm, "_ollama_down_until", 0.0)
    monkeypatch.setattr(llm, "load_settings", lambda: type("S", (), {"__dict__": {
        "correction_provider": "ollama", "correction_model": "qwen3.5:2b"}})())
    return state, calls


def _reply(content, status=200):
    return httpx.Response(status, json={"message": {"role": "assistant", "content": content}})


def test_correction_disables_thinking_and_strips_think(fake_ollama):
    state, calls = fake_ollama
    def handler(req, calls):
        calls.append(json.loads(req.content))
        return _reply("<think>想很久</think>散會前請大家更新待辦清單。")
    state["handler"] = handler
    out = asyncio.run(llm.correct_transcript_async("散會前請大家更新呆板清單。"))
    assert out == "散會前請大家更新待辦清單。"
    assert calls[0]["think"] is False and calls[0]["stream"] is False


def test_correction_retries_without_think_for_old_models(fake_ollama):
    state, calls = fake_ollama
    def handler(req, calls):
        body = json.loads(req.content)
        calls.append(body)
        if "think" in body:
            return httpx.Response(400, json={"error": "model does not support think"})
        return _reply("修正後")
    state["handler"] = handler
    assert asyncio.run(llm.correct_transcript_async("修正前")) == "修正後"
    assert len(calls) == 2 and "think" not in calls[1]


def test_correction_keeps_original_on_long_or_empty_reply(fake_ollama):
    state, _ = fake_ollama
    state["handler"] = lambda req, calls: _reply("這句話沒有錯字，" * 10)
    assert asyncio.run(llm.correct_transcript_async("好的")) == "好的"
    state["handler"] = lambda req, calls: _reply("<think>只有思考</think>")
    assert asyncio.run(llm.correct_transcript_async("好的")) == "好的"


def test_unreachable_ollama_enters_cooldown(fake_ollama):
    state, calls = fake_ollama
    def handler(req, calls):
        calls.append(1)
        raise httpx.ConnectError("connection refused")
    state["handler"] = handler
    assert asyncio.run(llm.correct_transcript_async("原文")) == "原文"
    assert asyncio.run(llm.correct_transcript_async("原文")) == "原文"
    assert len(calls) == 1  # 冷卻期間不再嘗試連線
