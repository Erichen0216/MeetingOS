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


# ── 串流問答的思考鏈過濾 ──────────────────────

def _run_filter(chunks):
    from backend.core.llm import ThinkStreamFilter
    f = ThinkStreamFilter()
    out = [f.feed(c) for c in chunks] + [f.flush()]
    return "".join(out)


@pytest.mark.parametrize("chunks, expected", [
    # 原本：<think>…</think> 在同一段 → 停在思考中，整段回答消失
    (["<think>先想一下</think>答案第一段。", "\n\n", "第二段"], "答案第一段。\n\n第二段"),
    # 原本：只有換行的段落被 strip() 丟掉，段落黏在一起
    (["第一點", "\n", "第二點", "\n\n", "第三點"], "第一點\n第二點\n\n第三點"),
    # 標籤被切在兩段之間
    (["<thi", "nk>想", "很久</th", "ink>", "\n\n答案"], "答案"),
    (["前言<think>x</think>後文"], "前言後文"),
    (["<think>", "思考", "</think>", "答案"], "答案"),
    # 未閉合的思考鏈（輸出被截斷）之後全部捨棄
    (["答案", "<think>被截斷"], "答案"),
    # 不是標籤的 < 照常輸出
    (["x < y 而且 a <", "b"], "x < y 而且 a <b"),
    (["答案結尾 <"], "答案結尾 <"),
    # 只有思考鏈、沒有答案
    (["<think>只有思考</think>", "\n"], ""),
])
def test_think_stream_filter(chunks, expected):
    assert _run_filter(chunks) == expected


def test_think_stream_filter_matches_non_stream_strip():
    """逐字元送入的結果 = 非串流 _strip_think（兩條路徑對思考鏈的處理一致）"""
    raw = "<think>We need answer.</think>\n\n### 標題\n內容 <b>粗體</b>\n\n- 一\n- 二"
    assert _run_filter(list(raw)) == _strip_think(raw)


# ── 服務網址與模型名稱 ──────────────────────

@pytest.mark.parametrize("provider, model, base_url, expected", [
    ("openrouter", "gpt-4o-mini", "", ("https://openrouter.ai/api/v1", "openai/gpt-4o-mini")),   # 後端預設值補上 openai/
    ("openrouter", "anthropic/claude-x", "", ("https://openrouter.ai/api/v1", "anthropic/claude-x")),
    ("openrouter", "openrouter/auto", "http://ignored", ("https://openrouter.ai/api/v1", "openrouter/auto")),
    ("openai_compatible", "minimax-text-01", " https://api.minimax.io/v1 ", ("https://api.minimax.io/v1", "minimax-text-01")),
    ("openai_compatible", "gpt-4o-mini", "http://127.0.0.1:1234/v1", ("http://127.0.0.1:1234/v1", "gpt-4o-mini")),
])
def test_resolve_endpoint(provider, model, base_url, expected):
    from backend.core.llm import _resolve_endpoint
    assert _resolve_endpoint(provider, model, base_url) == expected


@pytest.mark.parametrize("base_url", ["", "   "])
def test_openai_compatible_without_url_is_rejected(base_url):
    """沒填網址：原本 base_url=None 會改送到 OpenAI 官方，金鑰被送到不相干的服務"""
    from backend.core.llm import LLMConfigError, _resolve_endpoint
    with pytest.raises(LLMConfigError):
        _resolve_endpoint("openai_compatible", "m", base_url)


# ── 匯出摘要的待辦事項判斷（不使用 AI 時的內建摘要）──────────────────────

@pytest.mark.parametrize("text", [
    "我下午可以先聯絡供應商確認一下，今天內給大家回覆。", "請小華在週五前把報告提交出來。",
    "這部分我來整理，明天寄給大家。", "麻煩你跟進一下客戶那邊。", "由陳雅婷負責確認場地，月底前回報。",
    "下週三前把簡報更新好。", "我會再跟廠商約時間。",
    # AGY 審查（2026-12-07）指出的漏判
    "這件事由小明確認一下。", "幫我確認一下進度。", "今天下午把測試報告整理好。", "下班前回覆客戶。",
    "這週五前完成測試。", "上次說的報告，請明天交給我。",
])
def test_action_item_detected(text):
    from backend.core.export import _is_action_item
    assert _is_action_item(text)


@pytest.mark.parametrize("text", [
    # 原本「含 要 / 處理… 且含 我 / 今天…」就列為待辦
    "這個問題很重要，我覺得要再想想。", "我覺得這個方案主要的風險是成本。", "你需要確認嗎？",
    "今天要介紹的是自然語言處理。", "我們今天要講的是機器學習。", "它需要很多資料才能訓練。",
    "我不要這樣做。", "這是我之前做的研究。",
    "當然自然語言處理在 ChatGPT 還沒出來之前，其實是一個算普通的學問。",
    # AGY 審查（2026-12-07）指出的誤判
    "這部分是交給系統自動判斷的。", "我們上次已經交給廠商處理了。",       # 「交給」同時算動作與負責人
    "我們需要申請更新測試帳號。", "他邀請我們來介紹如何處理資料。",       # 申請、邀請不是「請」人做事
    "上週五我們完成了測試。", "我們在 5 號已經完成測試並提交報告了。",    # 過去的日期、已完成
    "第 1 點是確認需求。", "由於時間關係我們先確認到這裡。",
    "這是大家的自由，可以自己確認看看。", "理由是測試還沒完成。",
])
def test_ordinary_sentence_is_not_action_item(text):
    from backend.core.export import _is_action_item
    assert not _is_action_item(text)


@pytest.mark.parametrize("base_url", ["127.0.0.1:1234/v1", "ftp://x/v1", "http://", "javascript:alert(1)"])
def test_openai_compatible_bad_url_is_rejected(base_url):
    """網址格式錯誤（例：少了 http://）：明確告知，不交給 openai 套件丟出無法辨識的例外"""
    from backend.core.llm import LLMConfigError, _resolve_endpoint
    with pytest.raises(LLMConfigError, match="http://"):
        _resolve_endpoint("openai_compatible", "m", base_url)
