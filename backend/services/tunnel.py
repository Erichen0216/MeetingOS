"""
外出連線：用 Cloudflare 通道（cloudflared）讓不在同一個區網的人也能用 HTTPS 連進來

規格：.claude/SPEC-2026-12-13-external-access.md
- 通道只接到「外部入口」：另一個 uvicorn 伺服器，綁 127.0.0.1（區網連不到），一樣只有檢視者權限
  （api/viewer_gate.py 的 ViewerGate(external=...)）。只有外部入口相信 CF-Connecting-IP。
- 臨時網址（quick）：Cloudflare 免帳號通道，每次開啟網址不同；固定網址（named）：使用者自己的通道金鑰。
- 不會在程式啟動時自動開啟；關閉區網共用、密碼不夠長、程式結束時一併關閉。
- 程式當機時 cloudflared 會留在背景：下次外部入口用同一個 port 開起來，舊的臨時網址會重新連通（主持人不知道）。
  → 記下自己啟動的 cloudflared（程序編號＋建立時間），程式啟動與開啟通道時結束它（kill_leftover）。
  只比對自己記下的程序，使用者自己的 cloudflared（例如 Windows 服務）不受影響。
- 通道金鑰用環境變數 TUNNEL_TOKEN 傳給 cloudflared（不放在命令列，其他程式看不到），也不寫進記錄。
"""

import asyncio
import collections
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

import backend.config as config
from backend.services import sharing

logger = logging.getLogger("meetingos.tunnel")

QUICK_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
CONNECTED_RE = re.compile(r"Registered tunnel connection")
RELEASE_API = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
ASSET_NAME = "cloudflared-windows-amd64.exe"
START_WAIT_SEC = 30            # 開啟時最多等多久拿到網址（之後畫面會繼續查詢狀態）

_lock = threading.Lock()
_proc: Optional[subprocess.Popen] = None
_server = None                 # 外部入口的 uvicorn.Server
_server_task = None
_stopping = False
_state = {"state": "off", "url": "", "error": "", "mode": ""}
_lines: collections.deque = collections.deque(maxlen=30)   # cloudflared 最近的輸出（出錯時顯示原因）
_download = {"state": "idle", "error": "", "done_bytes": 0, "total_bytes": 0}


# ── cloudflared 程式 ──────────────────────────

def tools_dir() -> Path:
    return config.BACKEND_ROOT / "data" / "tools"


def find_binary() -> Optional[str]:
    """程式下載的 → PATH → winget 預設安裝位置"""
    own = tools_dir() / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    if own.is_file():
        return str(own)
    found = shutil.which("cloudflared")
    if found:
        return found
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
            p = Path(base or "") / "cloudflared" / "cloudflared.exe"
            if base and p.is_file():
                return str(p)
    return None


def _command() -> Optional[list]:
    """啟動 cloudflared 的命令開頭（測試換成模擬程式）"""
    exe = find_binary()
    return [exe] if exe else None


def _redact(line: str, token: Optional[str]) -> str:
    return line.replace(token, "＊＊＊") if token else line


def _reader(proc: subprocess.Popen, mode: str, hostname: str, token: Optional[str]) -> None:
    """讀 cloudflared 的輸出：臨時網址出現在輸出裡；連上 Cloudflare 會印 Registered tunnel connection"""
    url, connected = ("https://" + hostname) if mode == "named" and hostname else "", False
    for raw in iter(proc.stdout.readline, ""):
        line = _redact(raw.rstrip(), token)
        if not line:
            continue
        with _lock:
            _lines.append(line[-300:])
        if mode == "quick" and not url:
            m = QUICK_URL_RE.search(line)
            if m:
                url = m.group(0)
        if CONNECTED_RE.search(line):
            connected = True
        with _lock:
            if _proc is proc and connected and (url or mode == "named") and _state["state"] == "starting":
                _state.update(state="running", url=url, error="")
                logger.info(f"Tunnel connected ({mode}).")
    proc.wait()
    with _lock:
        if _proc is proc and not _stopping:
            last = next((ln for ln in reversed(_lines) if " ERR " in ln or "error" in ln.lower()), "")
            _state.update(state="error", url="",
                          error="cloudflared 已結束" + ("：" + last[-200:] if last else "（原因見下方記錄）"))
            logger.warning(f"cloudflared exited unexpectedly (code {proc.returncode}).")


def status() -> dict:
    d = sharing.load()
    with _lock:
        st = dict(_state)
        lines = list(_lines)[-8:] if st["state"] in ("starting", "error") else []
        dl = dict(_download)
    return {
        **st,
        "running": st["state"] == "running",
        "config_mode": d["tunnel_mode"],
        "has_token": bool(d["tunnel_token"]),
        "hostname": d["tunnel_hostname"],
        "port": d["tunnel_port"],
        "password_ok": d["pw_long"],
        "min_password": sharing.MIN_EXTERNAL_PASSWORD,
        "binary": bool(find_binary()),
        "log": lines,
        "download": dl,
    }


def can_start(d: dict) -> Optional[str]:
    """不能開啟的原因（可以開啟時回傳 None）"""
    if not (d["enabled"] and d["salt"] and d["hash"]):
        return "請先開啟區網共用並設定檢視者密碼"
    if not d["pw_long"]:
        return f"外出連線的檢視者密碼至少要 {sharing.MIN_EXTERNAL_PASSWORD} 個字，請先重設密碼"
    if d["tunnel_mode"] == "named" and not d["tunnel_token"]:
        return "固定網址需要先填入 Cloudflare 通道金鑰"
    return None


async def start(app) -> dict:
    """開啟外部入口與通道；等到拿到網址或 START_WAIT_SEC 秒（之後畫面繼續查詢狀態）"""
    global _proc, _server, _server_task, _stopping
    await stop()
    d = sharing.load()
    reason = can_start(d)
    if reason:
        raise ValueError(reason)
    cmd = _command()
    if not cmd:
        raise ValueError("找不到 cloudflared：請先按「下載 cloudflared」")
    from backend.api.viewer_gate import ViewerGate

    kill_leftover()
    mode, port = d["tunnel_mode"], d["tunnel_port"]
    try:
        sock = sharing._bind(port, host="127.0.0.1")
    except OSError:
        raise ValueError(f"外出連線用的連接埠 {port} 已被其他程式使用，請換一個")
    server, task = await sharing.serve(ViewerGate(app, external=mode, public_origin=public_origin), sock)
    if not server.started:
        await sharing.stop_server(server, task)
        raise ValueError("外部入口啟動失敗（詳細原因見後端記錄）")

    env = dict(os.environ)
    args = ["tunnel", "--no-autoupdate"]
    if mode == "quick":
        # 使用者自己的 cloudflared 設定檔會讓臨時通道拒絕啟動 → 指定一個空的設定檔
        empty = tools_dir() / "quick-tunnel.yml"
        empty.parent.mkdir(parents=True, exist_ok=True)
        if not empty.exists():
            empty.write_text("# MeetingOS 臨時網址用的空設定\n", encoding="utf-8")
        args += ["--config", str(empty), "--url", f"http://127.0.0.1:{port}"]
    else:
        args += ["run"]
        env["TUNNEL_TOKEN"] = d["tunnel_token"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)      # 不跳出黑色視窗
    try:
        proc = subprocess.Popen(cmd + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                env=env, creationflags=flags)
    except OSError as e:
        await sharing.stop_server(server, task)
        raise ValueError(f"無法執行 cloudflared（{type(e).__name__}）")
    _remember(proc)
    with _lock:
        _lines.clear()
        _proc, _server, _server_task, _stopping = proc, server, task, False
        _state.update(state="starting", url="", error="", mode=mode)
    threading.Thread(target=_reader, args=(proc, mode, d["tunnel_hostname"], d["tunnel_token"]),
                     daemon=True, name="cloudflared-reader").start()
    logger.info(f"Tunnel starting ({mode}).")
    deadline = time.monotonic() + START_WAIT_SEC
    while time.monotonic() < deadline:
        with _lock:
            if _state["state"] != "starting":
                break
        await asyncio.sleep(0.2)
    return status()


async def stop() -> None:
    global _proc, _server, _server_task, _stopping
    with _lock:
        proc, server, task = _proc, _server, _server_task
        _proc, _server, _server_task = None, None, None
        _stopping = True
        was_on = _state["state"] != "off"
        _state.update(state="off", url="", error="", mode="")
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            await asyncio.get_running_loop().run_in_executor(None, proc.wait, 10)
        except Exception:
            proc.kill()
    if proc is not None:
        _pid_file().unlink(missing_ok=True)
    await sharing.stop_server(server, task)
    if was_on:
        logger.info("Tunnel stopped.")


def _pid_file() -> Path:
    return tools_dir() / "cloudflared.pid"


def _remember(proc: subprocess.Popen) -> None:
    try:
        import psutil
        created = psutil.Process(proc.pid).create_time()
        _pid_file().parent.mkdir(parents=True, exist_ok=True)
        _pid_file().write_text(json.dumps({"pid": proc.pid, "created": created}), encoding="utf-8")
    except Exception as e:
        logger.warning(f"Could not record cloudflared process: {type(e).__name__}")


def kill_leftover() -> bool:
    """結束上次沒有正常關閉、由本程式啟動的 cloudflared（程序編號與建立時間都相同才算）。回傳是否有結束"""
    f = _pid_file()
    try:
        info = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return False
    f.unlink(missing_ok=True)
    with _lock:
        if _proc is not None and _proc.pid == info.get("pid"):
            return False               # 正在使用中的通道
    try:
        import psutil
        p = psutil.Process(int(info["pid"]))
        if abs(p.create_time() - float(info["created"])) > 1:
            return False               # 程序編號已被其他程式重複使用
        p.terminate()
        try:
            p.wait(5)
        except psutil.TimeoutExpired:
            p.kill()
    except Exception:
        return False
    logger.info("Stopped a cloudflared left over from a previous run.")
    return True


def public_origin() -> str:
    with _lock:
        return _state["url"]


def is_running() -> bool:
    with _lock:
        return _state["state"] in ("starting", "running")


# ── 下載 cloudflared ──────────────────────────

def _http_get(url: str, timeout: float = 30):
    req = urllib.request.Request(url, headers={"User-Agent": "MeetingOS", "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout)   # nosec B310：固定的 https 網址


def _download_worker() -> None:
    target = tools_dir() / "cloudflared.exe"
    part = target.with_suffix(".part")
    try:
        with _http_get(RELEASE_API) as r:
            release = json.load(r)
        asset = next((a for a in release.get("assets", []) if a.get("name") == ASSET_NAME), None)
        digest = (asset or {}).get("digest") or ""
        url = (asset or {}).get("browser_download_url") or ""
        if not asset or not digest.startswith("sha256:") or not url.startswith("https://github.com/"):
            raise RuntimeError("GitHub 沒有提供下載檔或它的 SHA256，請改用 winget install Cloudflare.cloudflared")
        expected = digest.split(":", 1)[1].lower()
        target.parent.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256()
        with _http_get(url, timeout=60) as r, open(part, "wb") as f:
            total = int(r.headers.get("Content-Length") or asset.get("size") or 0)
            with _lock:
                _download.update(total_bytes=total, done_bytes=0)
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                with _lock:
                    _download["done_bytes"] += len(chunk)
        if h.hexdigest() != expected:
            raise RuntimeError("下載的檔案與 GitHub 公布的 SHA256 不符，已刪除")
        os.replace(part, target)
        with _lock:
            _download.update(state="done", error="")
        logger.info("cloudflared downloaded and verified.")
    except Exception as e:
        part.unlink(missing_ok=True)
        msg = str(e) if isinstance(e, RuntimeError) else f"下載失敗（{type(e).__name__}），請確認網路連線"
        with _lock:
            _download.update(state="error", error=msg)
        logger.warning(f"cloudflared download failed: {type(e).__name__}")


def start_download() -> dict:
    with _lock:
        if _download["state"] == "running":
            return dict(_download)
        _download.update(state="running", error="", done_bytes=0, total_bytes=0)
    threading.Thread(target=_download_worker, daemon=True, name="cloudflared-download").start()
    with _lock:
        return dict(_download)


if sys.platform != "win32":         # 自動下載只提供 Windows 版；其他系統請自行安裝 cloudflared
    ASSET_NAME = ""
