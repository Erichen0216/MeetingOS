"""
提交前個資 / 金鑰檢查（只用標準函式庫）

用法：
    python scripts/dev/check_private_files.py --staged   # git hook：檢查這次要提交的檔案
    python scripts/dev/check_private_files.py --all      # CI：檢查版本庫中所有檔案

擋下的情況：
1. 不該進版控的檔案：.env、資料庫、會議資料（backend/data/）、錄音錄影、本機封存
2. 內容含有本機 backend/.env 中任何金鑰的實際值（只回報欄位名稱，不印出值）
3. 內容含有常見金鑰格式（sk-…、AIza…、ghp_…、私鑰區塊）；確定是誤判的行可加
   「pragma: allowlist secret」註記
4. （--staged）git 設定的 email 不是 GitHub 隱藏地址，或內容含有本機全域 git email
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN_PATHS = [
    (re.compile(r"(^|/)\.env$"), "環境設定檔（含金鑰）"),
    (re.compile(r"(^|/)\.env\.(?!example$)[^/]+$"), "環境設定檔（含金鑰）"),
    (re.compile(r"^backend/data/"), "執行期資料（會議內容、資料庫）"),
    (re.compile(r"\.(db|sqlite|sqlite3)$", re.I), "資料庫檔"),
    (re.compile(r"\.(wav|mp3|flac|ogg|m4a|webm|mp4|mkv)$", re.I), "錄音 / 錄影檔"),
    (re.compile(r"(^|/)\.local-archive/"), "本機封存"),
]

SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_-]{20,}"), "OpenAI / MiniMax 類 API 金鑰"),
    (re.compile(r"AIza[0-9A-Za-z_-]{30,}"), "Google API 金鑰"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"), "GitHub 權杖"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "私鑰"),
]
ALLOW_MARK = "pragma: allowlist secret"
SECRET_KEY_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)", re.I)
NOREPLY_SUFFIX = "@users.noreply.github.com"


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout


def local_secret_values(env_path: Path = ROOT / "backend" / ".env") -> dict:
    """本機 .env 中屬於金鑰類欄位、且長度足以辨識的值 → {欄位名: 值}"""
    values = {}
    if not env_path.exists():
        return values
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if SECRET_KEY_NAME.search(key) and len(value) >= 8:
            values[key] = value
    return values


def check_path(path: str) -> list:
    return [f"{path}：{why}，不可提交" for pattern, why in FORBIDDEN_PATHS if pattern.search(path)]


def check_content(path: str, text: str, secrets: dict, personal_emails: list) -> list:
    problems = []
    for key, value in secrets.items():
        if value in text:
            problems.append(f"{path}：含有本機 .env 中 {key} 的實際值")
    for email in personal_emails:
        if email and email.lower() in text.lower():
            problems.append(f"{path}：含有個人 email")
    for lineno, line in enumerate(text.splitlines(), 1):
        if ALLOW_MARK in line:
            continue
        for pattern, what in SECRET_PATTERNS:
            if pattern.search(line):
                problems.append(f"{path}:{lineno}：疑似{what}")
    return problems


def _is_binary(data: bytes) -> bool:
    return b"\0" in data[:8000]


def run(mode: str) -> list:
    if mode == "staged":
        files = [f for f in _git("diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines() if f]
        read = lambda f: subprocess.run(["git", "show", f":{f}"], cwd=ROOT, capture_output=True).stdout
    else:
        files = [f for f in _git("ls-files").splitlines() if f]
        read = lambda f: (ROOT / f).read_bytes() if (ROOT / f).is_file() else b""

    secrets = local_secret_values()
    personal_emails = []
    problems = []

    if mode == "staged":
        email = _git("config", "user.email").strip()
        if email and not email.endswith(NOREPLY_SUFFIX):
            problems.append(f"git 設定的 email（{email}）不是 GitHub 隱藏地址，提交紀錄會公開它；"
                            f"請執行 git config user.email \"<編號>+<帳號>{NOREPLY_SUFFIX}\"")
        global_email = _git("config", "--global", "user.email").strip()
        if global_email and not global_email.endswith(NOREPLY_SUFFIX):
            personal_emails.append(global_email)

    for f in files:
        problems += check_path(f)
        data = read(f)
        if not data or _is_binary(data):
            continue
        problems += check_content(f, data.decode("utf-8", errors="replace"), secrets, personal_emails)
    return problems


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--staged", action="store_true", help="檢查暫存區（git hook 用，預設）")
    group.add_argument("--all", action="store_true", help="檢查版本庫中所有檔案（CI 用）")
    args = parser.parse_args()
    problems = run("all" if args.all else "staged")
    if problems:
        print("⛔ 個資 / 金鑰檢查未通過：")
        for p in problems:
            print("  -", p)
        print("確認是誤判的金鑰格式，可在該行加上「pragma: allowlist secret」註記。")
        sys.exit(1)
    print("✅ 個資 / 金鑰檢查通過")


if __name__ == "__main__":
    main()
