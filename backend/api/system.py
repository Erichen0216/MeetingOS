"""
系統 API — 系統狀態 + 可錄製來源（螢幕 / 視窗）偵測
"""

from fastapi import APIRouter, Request

from backend.services import post_transcription
from backend.services import recording as recording_service
from backend.services import sharing

router = APIRouter()


@router.get("/api/status")
async def system_status(request: Request):
    """系統狀態"""
    state = recording_service.recording_state()
    if sharing.is_viewer(request):
        return _viewer_status(state)
    return {
        "status": "running",
        "whisper_model": recording_service.settings.whisper_model,

        "current_meeting_id": recording_service.current_meeting_id,
        "recording_state": state,  # idle | recording | paused
        # 這場已錄的秒數（不含暫停）：重新整理頁面時恢復計時
        "elapsed_sec": (round(recording_service.audio_pipeline.elapsed(), 1)
                        if state != "idle" and recording_service.audio_pipeline else None),
        # 這場是否即時轉錄（關閉即時字幕時只錄音）
        "live_transcription": recording_service.is_live() if state != "idle" else None,
        # 停止後在背景轉逐字稿的進度：重新整理頁面時恢復進度列
        "post_transcription": post_transcription.status(),
    }


def _viewer_status(state: str) -> dict:
    """檢視者（區網共用）：只回傳錄音狀態；沒分享的會議不給 ID（畫面顯示「錄音中，未分享」）。
    不含語音模型、裝置等主持人電腦的資訊"""
    mid = recording_service.current_meeting_id if state != "idle" else None
    shared = sharing.is_shared(mid)
    post = post_transcription.status()
    if not sharing.is_shared(post.get("meeting_id")):
        post = {"state": "idle"}
    return {
        "status": "running",
        "role": "viewer",
        "recording_state": state,
        "current_meeting_id": mid if shared else None,
        "current_meeting_shared": shared,
        "elapsed_sec": (round(recording_service.audio_pipeline.elapsed(), 1)
                        if shared and recording_service.audio_pipeline else None),
        "live_transcription": recording_service.is_live() if shared else None,
        "post_transcription": post,
    }


@router.get("/api/sources")
async def get_sources():
    """取得目前可用的錄製來源（語音頻道成員 + 螢幕）"""
    members = []
    channel_name = None

    # 偵測本機螢幕
    screens = []
    try:
        from screeninfo import get_monitors
        for i, mon in enumerate(get_monitors()):
            label = mon.name or f"螢幕 {i + 1}"
            screens.append({
                "id": f"screen_{i}",
                "name": f"{label} ({mon.width}×{mon.height})",
                "type": "display",
                "width": mon.width,
                "height": mon.height,
                "x": mon.x,
                "y": mon.y,
                "is_primary": getattr(mon, "is_primary", i == 0),
            })
    except Exception:
        screens = [{"id": "screen_0", "name": "螢幕 1", "type": "display"}]

    # 偵測可見視窗
    windows = []
    try:
        import win32gui
        import win32process

        SKIP_TITLES = {
            "", "Program Manager", "MSCTFIME UI", "Default IME",
            "Windows Input Experience", "Windows 輸入體驗",
            "設定", "Settings",
        }
        SKIP_CLASSES = {
            "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
            "IME", "MSCTFIME UI", "tooltips_class32",
        }
        SKIP_PROCESSES = {
            "TextInputHost.exe", "SystemSettings.exe", "SearchHost.exe",
            "StartMenuExperienceHost.exe", "ShellExperienceHost.exe",
            "LockApp.exe", "WidgetService.exe",
        }
        seen_titles = set()

        def _enum_cb(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return
            title = win32gui.GetWindowText(hwnd)
            if not title or title in SKIP_TITLES or title in seen_titles:
                return
            cls = win32gui.GetClassName(hwnd)
            if cls in SKIP_CLASSES:
                return

            # 取得視窗大小，過濾太小的
            try:
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                w, h = right - left, bottom - top
                if w < 200 or h < 150:
                    return
            except Exception:
                w, h = 0, 0

            # 取得程序名
            proc_name = ""
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                import psutil
                proc_name = psutil.Process(pid).name()
                if proc_name in SKIP_PROCESSES:
                    return
            except Exception:
                pass

            seen_titles.add(title)
            # 截短標題
            display_title = title if len(title) <= 50 else title[:47] + "..."
            windows.append({
                "id": f"window_{hwnd}",
                "hwnd": hwnd,
                "name": display_title,
                "type": "window",
                "process": proc_name,
                "width": w,
                "height": h,
            })

        win32gui.EnumWindows(_enum_cb, None)
    except Exception:
        pass

    return {
        "channel_name": channel_name,
        "members": members,
        "screens": screens,
        "windows": windows,
        "connected": len(members) > 0,
    }
