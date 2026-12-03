"""
提交前個資 / 金鑰檢查（scripts/dev/check_private_files.py）測試
"""

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dev" / "check_private_files.py"
_spec = importlib.util.spec_from_file_location("check_private_files", _SCRIPT)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


@pytest.mark.parametrize("path", [
    "backend/.env", ".env", "backend/.env.local", "backend/data/meetings.db",
    "backend/data/transcripts/local_20261201_172653.txt", "other/x.sqlite3",
    "recordings/a.webm", "a/b.WAV", ".local-archive/env.backup-20261201",
])
def test_forbidden_paths(path):
    assert guard.check_path(path)


@pytest.mark.parametrize("path", [
    "backend/.env.example", "backend/core/llm.py", "docs/requirement.md", "frontend/index.html",
])
def test_allowed_paths(path):
    assert guard.check_path(path) == []


def test_local_secret_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text("LLM_API_KEY=abcd1234efgh5678\nLLM_MODEL=MiniMax-M2.7\nSHORT_TOKEN=abc\n# X_KEY=commented\n",
                   encoding="utf-8")
    assert guard.local_secret_values(env) == {"LLM_API_KEY": "abcd1234efgh5678"}  # pragma: allowlist secret


def test_content_with_local_secret_value():
    problems = guard.check_content("a.py", 'x = "abcd1234efgh5678"', {"LLM_API_KEY": "abcd1234efgh5678"}, [])
    assert problems and "LLM_API_KEY" in problems[0]
    assert "abcd1234efgh5678" not in problems[0]   # 不印出金鑰值


@pytest.mark.parametrize("line", [
    'key = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"',   # pragma: allowlist secret（測試用假金鑰）
    'g = "AIzaSyA1234567890abcdefghijklmnopqrstu"',   # pragma: allowlist secret（測試用假金鑰）
    "-----BEGIN RSA PRIVATE KEY-----",                # pragma: allowlist secret（測試用假金鑰）
])
def test_content_secret_patterns(line):
    assert guard.check_content("a.py", line, {}, [])


def test_allowlist_mark_and_plain_text():
    assert guard.check_content("a.py", 'k = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"  # pragma: allowlist secret', {}, []) == []
    assert guard.check_content("a.py", '"llm_api_key": "LLM_API_KEY"', {}, []) == []  # pragma: allowlist secret


def test_personal_email():
    assert guard.check_content("a.md", "聯絡 Someone@Example.com", {}, ["someone@example.com"])
    assert guard.check_content("a.md", "沒有 email", {}, ["someone@example.com"]) == []
