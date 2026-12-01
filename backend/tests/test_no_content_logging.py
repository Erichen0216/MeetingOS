"""
日誌不得寫入會議內容

掃描 backend/ 所有 logger.xxx(...) 呼叫：若 f-string 或參數中直接輸出逐字稿 / 摘要 / 問答等
內容變數，就判定為違規。只輸出長度（len(text)）允許。

CI 的 PII 關鍵字規則只比對字面文字（例如 "transcript"），抓不到
logger.info(f"{speaker}: {text}") 這類真正寫出內容的語句，因此以語法樹另外檢查。
"""

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent

# 會承載會議內容的變數 / 屬性名稱
CONTENT_NAMES = {
    "text", "corrected", "corrected_text", "original_text", "content", "transcript",
    "summary", "reply", "full_reply", "prompt", "messages", "query_text", "user_query",
    "context_text",
}
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}


def _names(node):
    """節點中出現的變數名與屬性名"""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            yield sub.id
        elif isinstance(sub, ast.Attribute):
            yield sub.attr


def _leaks(expr) -> bool:
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "len":
        return False  # 只輸出長度
    return any(n in CONTENT_NAMES for n in _names(expr))


def _violations():
    found = []
    for path in sorted(BACKEND.rglob("*.py")):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in LOG_METHODS
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "logger"):
                continue
            exprs = []
            for arg in node.args:
                if isinstance(arg, ast.JoinedStr):
                    exprs += [v.value for v in arg.values if isinstance(v, ast.FormattedValue)]
                elif not isinstance(arg, ast.Constant):
                    exprs.append(arg)   # logger.info("%s", text) 形式的參數
            if any(_leaks(e) for e in exprs):
                found.append(f"{path.relative_to(BACKEND.parent)}:{node.lineno}")
    return found


def test_no_meeting_content_in_logs():
    violations = _violations()
    assert not violations, "以下日誌語句輸出了會議內容（請改為只記長度等資訊）：\n" + "\n".join(violations)


@pytest.mark.parametrize("src, leaks", [
    ('logger.info(f"[{ts}] {speaker}: {text}")', True),
    ('logger.info(f"dropped: {seg.text.strip()}")', True),
    ('logger.debug("raw: %s", corrected)', True),
    ('logger.info(f"{speaker}: {len(text)} chars")', False),
    ('logger.error(f"error: {e}")', False),
])
def test_detector(src, leaks, tmp_path):
    call = ast.parse(src).body[0].value
    exprs = []
    for arg in call.args:
        if isinstance(arg, ast.JoinedStr):
            exprs += [v.value for v in arg.values if isinstance(v, ast.FormattedValue)]
        elif not isinstance(arg, ast.Constant):
            exprs.append(arg)
    assert any(_leaks(e) for e in exprs) is leaks
