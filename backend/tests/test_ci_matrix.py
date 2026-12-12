"""
CI 防呆：backend/tests 底下每個測試檔都要列在 .github/workflows/ci.yml 的「Run tests」步驟

CI 依清單逐一指定測試檔；新增測試檔卻忘了加進清單，GitHub 上就不會跑（曾漏掉分辨說話者等 3 個檔）。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run_tests_step() -> str:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    m = re.search(r"- name: Run tests.*?(?=\n\s*- name: )", ci, re.S)
    assert m, "ci.yml 找不到「Run tests」步驟"
    return m.group(0)


def test_every_test_file_runs_in_ci():
    step = _run_tests_step()
    files = sorted(p.name for p in (ROOT / "backend" / "tests").glob("test_*.py"))
    assert files
    missing = [f for f in files if f"backend/tests/{f}" not in step]
    assert not missing, f"這些測試檔沒有列在 ci.yml 的 Run tests 步驟，GitHub 上不會跑：{missing}"


def test_ci_lists_only_existing_test_files():
    listed = set(re.findall(r"backend/tests/(test_\w+\.py)", _run_tests_step()))
    gone = sorted(f for f in listed if not (ROOT / "backend" / "tests" / f).exists())
    assert not gone, f"ci.yml 列了不存在的測試檔：{gone}"
