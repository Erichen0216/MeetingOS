"""
LLM 核心介面 — 與 OpenAI / Gemini 互動
提供自動摘要與對話助手的功能
"""
import logging
import re
import time
from typing import List, Dict, Optional

import httpx
import openai

from backend.config import load_settings
from backend.core.zh_text import to_traditional

logger = logging.getLogger("meetingos.llm")

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# 即時糾錯（本地 Ollama）
OLLAMA_BASE_URL = "http://localhost:11434"
CORRECTION_TIMEOUT_SEC = 10.0
OLLAMA_COOLDOWN_SEC = 60      # 連不上 Ollama 時暫停糾錯的秒數
_ollama_down_until = 0.0

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def _strip_think(text: Optional[str]) -> str:
    """移除推理模型（MiniMax-M2、qwen3 等）輸出中的 <think>…</think> 思考鏈。

    串流路徑在 stream_chat_with_context 內另行處理；這裡處理非串流回覆
    （會議摘要、一般問答、即時糾錯）。未閉合的 <think>（輸出被截斷）之後全部捨棄。
    """
    if not text:
        return ""
    text = _THINK_BLOCK_RE.sub("", text)
    if "<think>" in text:
        text = text.split("<think>")[0]
    return text.strip()


class ThinkStreamFilter:
    """串流版的思考鏈過濾：逐段送入 LLM 輸出，只回傳 <think>…</think> 以外的文字。

    原本逐 chunk 判斷：<think>…</think> 在同一個 chunk 時會停在「思考中」狀態，
    整段回答被丟掉；標籤被切在兩個 chunk 之間（"<thi" + "nk>"）也認不出來；
    只有換行的 chunk 被 strip() 判為空白而丟掉，回答的段落全部黏在一起。
    """
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self):
        self._buf = ""
        self._in_think = False
        self._started = False      # 已送出第一個非空白字元（之前的空白 / 換行略過，同非串流的 strip）

    def feed(self, text: str) -> str:
        self._buf += text
        out = []
        while True:
            tag = self.CLOSE if self._in_think else self.OPEN
            i = self._buf.find(tag)
            if i >= 0:
                if not self._in_think:
                    out.append(self._buf[:i])
                self._buf = self._buf[i + len(tag):]
                self._in_think = not self._in_think
                continue
            # 結尾可能是被切開的標籤開頭（例如 "<thi"），先留著等下一段
            keep = next((k for k in range(min(len(tag) - 1, len(self._buf)), 0, -1)
                         if tag.startswith(self._buf[-k:])), 0)
            cut = len(self._buf) - keep
            if not self._in_think:
                out.append(self._buf[:cut])
            self._buf = self._buf[cut:]
            break
        return self._emit("".join(out))

    def flush(self) -> str:
        """串流結束：送出留著的尾巴（未閉合的 <think> 之後全部捨棄，同非串流）"""
        rest = "" if self._in_think else self._buf
        self._buf = ""
        return self._emit(rest)

    def _emit(self, text: str) -> str:
        if not self._started:
            text = text.lstrip()
            self._started = bool(text)
        return text


# 所有提示詞共用的輸出語言規則（模型不一定遵守，輸出端另以 _finalize 轉換保底）
ZH_TW_RULE = "請一律使用繁體中文（台灣）回答，不可使用簡體字；人名、專有名詞與英文原文可保留原樣。"


def _finalize(text: Optional[str]) -> str:
    """非串流 LLM 回覆後處理：移除思考鏈 + 保證繁體中文"""
    return to_traditional(_strip_think(text))


class LLMConfigError(ValueError):
    """AI 服務設定不完整；訊息直接顯示給使用者"""


def _resolve_endpoint(provider: str, model: str, base_url: str):
    """依供應商決定實際的服務網址與模型名稱。

    - OpenRouter 的模型名稱是「供應商/模型」：沿用預設的 gpt-4o-mini 會被拒絕，自動補上 openai/
    - OpenAI 相容沒填網址：原本 base_url=None 會改送到 OpenAI 官方，金鑰被送到不相干的服務；改為直接拒絕
    """
    model = (model or "").strip()
    if provider == "openrouter":
        if model.startswith("gpt-") and "/" not in model:
            model = "openai/" + model
        return OPENROUTER_BASE_URL, model
    url = (base_url or "").strip()
    if not url:
        raise LLMConfigError("請在設定面板填寫「OpenAI 相容」服務的 Base URL")
    if not re.match(r"^https?://\S+$", url, re.IGNORECASE):
        # 例：少了 http://。原本直接交給 openai 套件，丟出無法辨識的例外
        raise LLMConfigError("「OpenAI 相容」服務的 Base URL 格式不正確，應以 http:// 或 https:// 開頭")
    return url, model


def _get_openai_client(api_key: str, base_url: Optional[str] = None):
    return openai.OpenAI(api_key=api_key, base_url=base_url if base_url else None)

def generate_llm_summary(text: str) -> Optional[str]:
    """使用設定中的 LLM 產生會議摘要"""
    settings = load_settings()
    provider = settings.__dict__.get("llm_provider", "extractive")
    api_key = settings.__dict__.get("llm_api_key", "")
    model = settings.__dict__.get("llm_model", "openai/gpt-4o-mini")
    base_url = settings.__dict__.get("llm_base_url", "")

    if provider == "extractive" or not api_key:
        return None  # 退回使用內建 extractive 方法

    prompt = f"""請以結構化的方式對以下會議逐字稿進行摘要。
包含以下區塊：
1. 【參與者發言摘要】簡述每位講者的核心立場或主要發言重點。
2. 【關鍵議題】討論過的重要議題與結論。
3. 【待辦事項】如果有提到的後續行動、負責人與時間。

{ZH_TW_RULE}

會議逐字稿：
{text}
"""

    return _call_llm(provider, api_key, model, prompt, base_url)

def llm_chat_enabled() -> bool:
    """AI 問答是否已啟用（選了 AI 服務且有金鑰）"""
    s = load_settings()
    return s.llm_provider != "extractive" and bool(s.llm_api_key)


def chat_with_context(messages: List[Dict[str, str]], context_text: str) -> str:
    """提供背景對話上下文讓 AI 助手回答問題"""
    settings = load_settings()
    provider = settings.__dict__.get("llm_provider", "extractive")
    api_key = settings.__dict__.get("llm_api_key", "")
    model = settings.__dict__.get("llm_model", "openai/gpt-4o-mini")
    base_url = settings.__dict__.get("llm_base_url", "")

    if not api_key or provider == "extractive":
        return "⚠️ 請先至設定面板填寫 API Key 並選擇模型以啟用 AI 助手功能。"

    system_prompt = f"""你是一個會議 AI 助手。以下是本次會議的即時逐字稿上下文：
---
{context_text}
---
請根據上述上下文，簡潔、精準地回答使用者的問題。如果逐字稿中沒有相關資訊，請誠實告知。
{ZH_TW_RULE}"""

    return _call_llm_chat(provider, api_key, model, system_prompt, messages, base_url)

def _call_llm(provider: str, api_key: str, model: str, prompt: str, base_url: str = "") -> str:
    if provider in ["openrouter", "openai_compatible"]:
        actual_base_url, model = _resolve_endpoint(provider, model, base_url)
        client = _get_openai_client(api_key, actual_base_url)
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3
        )
        return _finalize(resp.choices[0].message.content)
    elif provider == "ollama":
        client = openai.OpenAI(api_key="ollama", base_url="http://localhost:11434/v1")
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1
        )
        return _finalize(resp.choices[0].message.content)
    return ""

async def correct_transcript_async(text: str) -> str:
    """非同步呼叫本地 LLM 進行逐字稿糾錯"""
    settings = load_settings()
    provider = settings.__dict__.get("correction_provider", "ollama")
    model = settings.__dict__.get("correction_model", "qwen3.5:4b")
    
    prompt = f"""你是一個專業的語音辨識糾錯引擎。
任務：修正以下逐字稿中的同音錯字或不通順的詞彙。
規則：
1. 絕對不要加上任何解釋、問候語或引號。
2. 盡量保持原意與原說話風格，僅修正明顯錯字。
3. 若無明顯錯字，請直接回傳原句。
4. 輸出必須是繁體中文（台灣），不可使用簡體字。

原始逐字稿：
{text}"""

    if provider != "ollama":
        return text

    global _ollama_down_until
    if time.time() < _ollama_down_until:
        return text  # Ollama 剛連不上，冷卻期間直接略過，不重試、不洗 log

    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        # 關閉思考：qwen3 等推理模型預設會先輸出大量思考過程，實測 qwen3.5:2b 開啟時
        # 87 秒仍未給出答案（必定超過 10 秒逾時），關閉後約 3 秒即正確修正
        "think": False,
        "options": {"temperature": 0.1},
    }
    try:
        # 使用 Ollama 原生 API（OpenAI 相容端點無法關閉思考）；10 秒逾時、不重試
        async with httpx.AsyncClient(timeout=CORRECTION_TIMEOUT_SEC) as client:
            resp = await client.post(f"{OLLAMA_BASE_URL}/api/chat", json=body)
            if resp.status_code == 400 and "think" in resp.text:
                # 不支援思考開關的舊模型：拿掉參數重送
                body.pop("think")
                resp = await client.post(f"{OLLAMA_BASE_URL}/api/chat", json=body)
            resp.raise_for_status()
            corrected = _finalize(resp.json().get("message", {}).get("content"))
    except httpx.ConnectError:
        _ollama_down_until = time.time() + OLLAMA_COOLDOWN_SEC
        logger.warning(f"Ollama unreachable at {OLLAMA_BASE_URL}; live correction paused for {OLLAMA_COOLDOWN_SEC}s.")
        return text
    except Exception as e:
        logger.error(f"Correction LLM error: {type(e).__name__}: {e}")
        return text

    if not corrected:
        return text
    # 簡單防護：如果模型回覆了一大段話（例如 "這句話沒有錯字"），就放棄替換
    # 日誌只記長度，不記內容（會議內容不得寫入日誌）
    if len(corrected) > len(text) * 2 + 10:
        logger.info(f"✨ 糾錯放棄（長度異常）：{len(text)} → {len(corrected)} 字")
        return text
    if corrected != text:
        logger.info(f"✨ 糾錯成功：{len(text)} → {len(corrected)} 字")
    else:
        logger.info(f"✨ 糾錯跳過（無變更）：{len(text)} 字")
    return corrected

def _call_llm_chat(provider: str, api_key: str, model: str, system_prompt: str, messages: List[Dict[str, str]], base_url: str = "") -> str:
    if provider in ["openrouter", "openai_compatible"]:
        actual_base_url, model = _resolve_endpoint(provider, model, base_url)
        client = _get_openai_client(api_key, actual_base_url)
        api_messages = [{"role": "system", "content": system_prompt}]
        for m in messages:
            api_messages.append({"role": m["role"], "content": m["content"]})
            
        resp = client.chat.completions.create(
            model=model,
            messages=api_messages,
            temperature=0.5
        )
        return _finalize(resp.choices[0].message.content)
    return "⚠️ 不支援的 LLM 供應商設定，請至設定面板重新選擇。"

# ── Streaming Chat ────────────────────

def stream_chat_with_context(messages: List[Dict[str, str]], context_text: str):
    """Streaming generator — 逐 chunk 產生 LLM 回覆，用於 SSE"""
    settings = load_settings()
    provider = settings.__dict__.get("llm_provider", "extractive")
    api_key = settings.__dict__.get("llm_api_key", "")
    model = settings.__dict__.get("llm_model", "openai/gpt-4o-mini")
    base_url = settings.__dict__.get("llm_base_url", "")

    if not api_key or provider == "extractive":
        yield "⚠️ 請先至設定面板填寫 API Key 並選擇非 Extractive 引擎。"
        return

    system_prompt = f"""你是一個會議 AI 助手。以下是從會議記錄中檢索出的相關段落：
---
{context_text}
---
請根據上述上下文，簡潔、精準地回答使用者的問題。如果沒有相關資訊，請誠實告知。
{ZH_TW_RULE}"""

    if provider in ["openrouter", "openai_compatible"]:
        actual_base_url, model = _resolve_endpoint(provider, model, base_url)
        client = _get_openai_client(api_key, actual_base_url)
        api_messages = [{"role": "system", "content": system_prompt}]
        for m in messages:
            api_messages.append({"role": m["role"], "content": m["content"]})

        stream = client.chat.completions.create(
            model=model,
            messages=api_messages,
            temperature=0.5,
            stream=True,
        )
        think = ThinkStreamFilter()
        for chunk in stream:
            delta = chunk.choices[0].delta if chunk.choices else None
            if delta and delta.content:
                text = think.feed(delta.content)
                if text:
                    # 逐 chunk 轉繁體（跨 chunk 的詞組無法整體判斷，以提示詞要求繁體為主、此處保底）
                    yield to_traditional(text)
        tail = think.flush()
        if tail:
            yield to_traditional(tail)
    else:
        yield "⚠️ 不支援的 LLM 供應商設定，請至設定面板重新選擇。"

