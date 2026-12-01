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
