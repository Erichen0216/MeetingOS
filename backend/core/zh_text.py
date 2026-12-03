"""
繁體中文輸出保證 — 簡轉繁 + 中文標點正規化

所有呈現給使用者的文字（逐字稿、摘要、AI 回覆、糾錯結果）都必須是繁體中文。
Whisper 的 initial_prompt 與 LLM 的提示詞都只能「要求」繁體，實測仍會輸出簡體
（既有資料約 4% 段落為簡體），因此在輸出端統一轉換。

設計重點：
- 只轉換「判定為簡體」的文字。對已是繁體的文字套用 OpenCC 反而會改壞
  （實測：回天→迴天、斗→鬥、台灣→臺灣、日文 残り→殘り）。
- 判定方式：比較「簡→繁」與「繁→簡」各會改動幾個字。繁體文字在繁→簡下改動多、
  簡→繁下只有少數一對多的字（台/干/后/里…）會動；簡體文字則相反。
- 轉換用 s2tw（字形 + 台灣異體字），不用 s2twp：s2twp 的「台灣用語」詞彙替換
  會改變語意（實測：支持→支援、導入→匯入）。
"""

import logging
import re
from functools import lru_cache

logger = logging.getLogger("meetingos.zh_text")

try:
    import opencc
except ImportError:  # 未安裝時降級為不轉換，避免整個服務無法啟動
    opencc = None
    logger.warning("opencc 未安裝，簡體輸出將不會被轉為繁體：pip install opencc")


@lru_cache(maxsize=None)
def _converter(config: str):
    return opencc.OpenCC(config)


def _changed_chars(original: str, converted: str) -> int:
    return sum(a != b for a, b in zip(original, converted)) + abs(len(original) - len(converted))


def looks_simplified(text: str) -> bool:
    """文字是否以簡體為主（需要轉換）"""
    if not text or opencc is None:
        return False
    to_trad = _changed_chars(text, _converter("s2t").convert(text))
    if to_trad == 0:
        return False
    to_simp = _changed_chars(text, _converter("t2s").convert(text))
    return to_trad > to_simp


def to_traditional(text: str) -> str:
    """簡體 → 繁體（台灣字形）；已是繁體或非中文的文字原樣回傳"""
    if not text or not looks_simplified(text):
        return text
    return _converter("s2tw").convert(text)


# ── 標點 ──────────────────────────────

_CJK = r"[㐀-䶿一-鿿豈-﫿]"

# Whisper 常輸出的「小型變體」標點（U+FE50 區段）→ 一般全形
_SMALL_FORM_PUNCT = str.maketrans({
    "﹐": "，", "﹑": "、", "﹔": "；", "﹕": "：", "﹖": "？", "﹗": "！",
})

_HALF_TO_FULL = {",": "，", "?": "？", "!": "！", ";": "；", ":": "："}

# 中文語境的半形標點 → 全形。不處理半形句點，避免動到小數、網址、英文縮寫。
# 1) 緊接在中文字後：「大家好, 今天」→「大家好，今天」
_HALF_PUNCT_AFTER_CJK = re.compile(rf"(?<={_CJK})\s*([,?!;:])\s*")
# 2) 後面緊接中文字：「落B,真的」→「落B，真的」（前面是數字的「13.69%,39年」不受影響，因後接數字）
_HALF_PUNCT_BEFORE_CJK = re.compile(rf"([,?!;:])\s*(?={_CJK})")
# 全形句點「．」在中文後 → 「。」
_FULLWIDTH_DOT_AFTER_CJK = re.compile(rf"(?<={_CJK})．")
# 句中全形標點後多餘的空白：「毛祥康、 大成」→「毛祥康、大成」（句末。？！後的空白是段落分隔，保留）
_SPACE_AFTER_MID_PUNCT = re.compile(rf"([，、；：])\s+(?={_CJK})")


def _fix_stray_parens(text: str) -> str:
    """不成對的全形括號 → 逗號

    Whisper 常拿「（」或「）」當逗號用（實測約 5% 段落），例：
    「第三段（暫停結束之後繼續討論」、「現場的媒體朋友）線上」。
    成對的括號（例：「繁體中文（台灣）輸出」）保留。
    """
    if "（" not in text and "）" not in text:
        return text
    chars = list(text)
    opens = []          # 尚未配對的「（」位置
    stray = []          # 沒有配對的括號位置
    for i, ch in enumerate(chars):
        if ch == "（":
            opens.append(i)
        elif ch == "）":
            if opens:
                opens.pop()
            else:
                stray.append(i)
    stray.extend(opens)
    for i in stray:
        chars[i] = "，"
    return "".join(chars)


def normalize_punctuation(text: str) -> str:
    """中文語境的標點轉為全形（台灣慣用）"""
    if not text:
        return text
    text = _fix_stray_parens(text)
    text = text.translate(_SMALL_FORM_PUNCT)
    text = _HALF_PUNCT_AFTER_CJK.sub(lambda m: _HALF_TO_FULL[m.group(1)], text)
    text = _HALF_PUNCT_BEFORE_CJK.sub(lambda m: _HALF_TO_FULL[m.group(1)], text)
    text = _FULLWIDTH_DOT_AFTER_CJK.sub("。", text)
    return _SPACE_AFTER_MID_PUNCT.sub(r"\1", text)


# 字幕風格輸出（不加標點、以空白分隔停頓，例：Breeze-ASR-25）→ 加上標點
_SPACE_BETWEEN_CJK = re.compile(rf"(?<={_CJK})\s+(?={_CJK})")
_ENDS_WITH_PUNCT = re.compile(r"[，。、！？；：,.!?;:…」』）)]$")


def punctuate_spaced(text: str) -> str:
    """把「以空白分隔停頓、沒有標點」的文字加上標點

    中文與中文之間的空白是停頓 → 「，」；結尾補「。」（以「嗎」結尾補「？」）。
    中英文之間的空白是一般的字間空白（「那 GPT 拿到」），保留。
    已有標點的文字只補結尾。
    """
    text = (text or "").strip()
    if not text:
        return text
    text = _SPACE_BETWEEN_CJK.sub("，", text)
    if not _ENDS_WITH_PUNCT.search(text):
        text += "？" if text.endswith("嗎") else "。"
    return text


def to_traditional_transcript(text: str) -> str:
    """逐字稿專用：標點正規化 + 簡轉繁"""
    return to_traditional(normalize_punctuation(text))
