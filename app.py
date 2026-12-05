"""
MeetingOS — 桌面應用程式啟動器
雙擊此檔案 = 啟動 FastAPI 後端 + 開啟原生視窗

依賴：pip install pywebview
"""

import json
import sys
import os
import threading
import time
import logging
import urllib.request

# 確保從專案根目錄 import
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("meetingos.app")

HOST = "127.0.0.1"
# 偏好的 port；可用環境變數 MEETINGOS_PORT 覆寫
PREFERRED_PORT = int(os.environ.get("MEETINGOS_PORT", "8000"))
# 偏好 port 被佔用時依序嘗試的備援數量（固定順序 → 同一台機器每次落在同一個 port，
# 前端 localStorage（綁 origin）裡的主題設定才不會因 port 變動而遺失）
FALLBACK_TRIES = 10


def _port_available(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((HOST, port))
            return True
        except OSError:
            return False


def pick_port() -> int:
    """回傳第一個可綁定的 port：PREFERRED_PORT, +1, +2 ...

    例：ASUS Gear Link 等軟體會透過 http.sys 佔用 localhost:8000，
    此時 uvicorn 綁定會得到 WinError 10013。
    """
    for port in range(PREFERRED_PORT, PREFERRED_PORT + FALLBACK_TRIES + 1):
        if _port_available(port):
            if port != PREFERRED_PORT:
                logger.warning(f"Port {PREFERRED_PORT} is in use, falling back to {port}.")
            return port
    raise RuntimeError(
        f"Ports {PREFERRED_PORT}-{PREFERRED_PORT + FALLBACK_TRIES} are all in use; "
        f"set MEETINGOS_PORT to another port."
    )


def start_server(port: int):
    """在背景執行緒中啟動 FastAPI + Uvicorn"""
    import uvicorn
    from backend.main import app

    logger.info(f"Starting server on {HOST}:{port}...")
    uvicorn.run(app, host=HOST, port=port, log_level="info")


def wait_for_server(port: int, server_thread: threading.Thread, timeout=15):
    """等待 server 啟動完成。

    只認 MeetingOS 自己的 /api/status 回應，避免把佔用同一 port 的其他服務
    當成已就緒；server thread 提早結束（例如綁定失敗）時立即回報失敗。
    """
    import json
    import urllib.request
    url = f"http://{HOST}:{port}/api/status"
    start = time.time()
    while time.time() - start < timeout:
        if not server_thread.is_alive():
            return False
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if json.loads(resp.read().decode("utf-8")).get("status") == "running":
                    return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def stop_recording_on_exit(port: int, timeout: float = 120.0):
    """視窗關閉時若還在錄音：停止錄音並等最後一段轉錄完，會議才會標記為完成。

    原本直接結束程式：最後一段語音遺失，會議在資料庫裡永遠停在「錄音中」。
    """
    base = f"http://{HOST}:{port}"
    try:
        with urllib.request.urlopen(f"{base}/api/status", timeout=5) as r:
            state = json.load(r).get("recording_state")
        if state not in ("recording", "paused"):
            return
        logger.info("Window closed while recording: stopping and saving the last segment...")
        req = urllib.request.Request(f"{base}/api/local-recording/stop", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            logger.info(f"Recording saved: {json.load(r).get('meeting_id')}")
    except Exception as e:
        # 收尾失敗時，下次啟動會由後端把卡在「錄音中」的會議收尾（recover_unfinished_meetings）
        logger.warning(f"Failed to stop recording on exit: {type(e).__name__}")


def main():
    try:
        import webview
    except ImportError:
        print("="*50)
        print("需要安裝 pywebview：")
        print("  pip install pywebview")
        print("="*50)
        sys.exit(1)

    # 啟動後端 server（背景）
    port = pick_port()
    server_thread = threading.Thread(target=start_server, args=(port,), daemon=True)
    server_thread.start()

    # 等待 server 就緒
    logger.info("Waiting for server to start...")
    if not wait_for_server(port, server_thread):
        logger.error("Server failed to start (see errors above).")
        sys.exit(1)

    logger.info("Server ready. Opening window...")

    # 建立原生視窗
    window = webview.create_window(
        title="MeetingOS — 控制中心",
        url=f"http://{HOST}:{port}",
        width=1400,
        height=900,
        min_size=(1000, 600),
        text_select=True,
    )

    # 啟動 GUI 事件迴圈（阻塞直到視窗關閉）
    webview.start(
        debug=False,
        gui="edgechromium",  # Windows 上使用 Edge WebView2（最佳效能）
    )

    logger.info("Window closed. Cleaning up...")
    stop_recording_on_exit(port)



    logger.info("Shutdown complete.")


if __name__ == "__main__":
    main()
