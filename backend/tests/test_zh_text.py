"""
繁體中文輸出保證測試

測資為自行編寫的句子（不含真實會議內容），但刻意涵蓋實際錄音中遇過的轉換陷阱：
直接套 OpenCC s2twp 會把已是繁體的「回天、斗、台灣、導入、支持」與日文「残り」改壞。
"""

import pytest

from backend.core.zh_text import (
    looks_simplified, normalize_punctuation, to_traditional, to_traditional_transcript,
)


@pytest.mark.parametrize("simplified, expected", [
    ("这次的主要目标是完成系统测试", "這次的主要目標是完成系統測試"),
    ("记得把墙边的灯关掉", "記得把牆邊的燈關掉"),
    ("放在这儿 好吗", "放在這兒 好嗎"),
    ("字幕by小兰", "字幕by小蘭"),
    ("后来他去北斗", "後來他去北斗"),
    ("这", "這"),
])
def test_converts_simplified(simplified, expected):
    assert looks_simplified(simplified) is True
    assert to_traditional(simplified) == expected


@pytest.mark.parametrize("text", [
    # 已是繁體：不可被改動（直接套 OpenCC s2twp 會改壞的實例）
    "這個專案恐怕已經回天乏術了。",        # 回 → 迴
    "看，斗在那邊轉。",                    # 斗 → 鬥
    "台灣的半導體產業持續成長。",          # 台 → 臺
    "工廠預計導入新的檢測工具",            # s2twp：導入 → 匯入
    "大家都支持這個方案",                  # s2twp：支持 → 支援
    "大家好，下周五前請交報告。",          # s2twp：周 → 週
    "皇后", "公里", "只有一隻",
    # 非中文
    "残り時間は三分です。",                # 日文 残 不可變 殘
    "meeting 的 deadline 是 Friday",
    "",
])
def test_keeps_traditional_and_others(text):
    assert looks_simplified(text) is False
    assert to_traditional(text) == text


def test_none_safe():
    assert to_traditional(None) is None


@pytest.mark.parametrize("raw, expected", [
    ("大家好﹐今天討論預算﹐請下週五前完成報告。",
     "大家好，今天討論預算，請下週五前完成報告。"),
    ("大家好,今天的會議", "大家好，今天的會議"),
    ("欸, 你看這邊", "欸，你看這邊"),
    ("不能延期﹑預算可以調整", "不能延期、預算可以調整"),
    ("真的嗎?", "真的嗎？"),
    ("還要等B,我們先走", "還要等B，我們先走"),
    ("請下一位報告．", "請下一位報告。"),
    ("歡迎主講人, 王小明﹑ 李小華", "歡迎主講人，王小明、李小華"),
    ("結論如上。 接下來進入提問", "結論如上。 接下來進入提問"),   # 句末後的段落分隔空白保留
    # Whisper 拿不成對的全形括號當逗號 → 改為逗號；成對的保留
    ("第三段（暫停結束之後繼續討論", "第三段，暫停結束之後繼續討論"),
    ("現場的各位朋友）線上的觀眾", "現場的各位朋友，線上的觀眾"),
    ("抵達會場（ 有請主持人（ 開始", "抵達會場，有請主持人，開始"),
    ("證明我們的決心）", "證明我們的決心，"),
    ("請使用繁體中文（台灣）輸出", "請使用繁體中文（台灣）輸出"),
    ("甲（乙（丙）丁", "甲，乙（丙）丁"),
    # 不可動：數字、英文、小數、時間
    ("營收成長12.5%,3年來最高", "營收成長12.5%,3年來最高"),
    ("Hello, world", "Hello, world"),
    ("會議 10:30 開始", "會議 10:30 開始"),
])
def test_normalize_punctuation(raw, expected):
    assert normalize_punctuation(raw) == expected


def test_transcript_pipeline():
    assert to_traditional_transcript("这个方案,我们下周讨论") == "這個方案，我們下週討論"


# ── 字幕風格輸出補標點（Breeze-ASR-25）────────────

@pytest.mark.parametrize("raw, expected", [
    ("接下來會出現的是什麼 舉例來說 假設有一個句子", "接下來會出現的是什麼，舉例來說，假設有一個句子。"),
    ("那 gpt 拿到這一筆資料的時候 它會做什麼", "那 gpt 拿到這一筆資料的時候，它會做什麼。"),   # 中英之間的空白保留
    ("應該是 4 個啦 4 個作業", "應該是 4 個啦 4 個作業。"),                                     # 數字旁的空白保留
    ("你們有問題嗎", "你們有問題嗎？"),
    ("好，我們開始。", "好，我們開始。"),                                                       # 已有標點不重複加
    ("OK", "OK。"),
    ("", ""),
])
def test_punctuate_spaced(raw, expected):
    from backend.core.zh_text import punctuate_spaced
    assert punctuate_spaced(raw) == expected
