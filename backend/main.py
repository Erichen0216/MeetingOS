"""
MeetingOS — FastAPI 入口
只負責組裝：logging、生命週期、CORS、路由註冊、前端 UI。
錄音狀態與轉錄回調在 backend/services/recording.py。
"""

import asyncio
import logging
from contextlib import asynccontextmanager

# HTTPS 改用作業系統憑證庫驗證（必須在任何網路函式庫建立連線前執行）。
# 防毒軟體的 SSL 掃描（如 Avast Web Shield）或公司 proxy 會以自簽根憑證重簽 HTTPS，
# Python 預設的 certifi 不信任它，導致 HuggingFace 模型檢查、LLM API 全部 SSL 失敗。
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

from fastapi import FastAPI, Request
from backend.api.origin_guard import SameOriginGuard
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from backend.config import PROJECT_ROOT
from backend.db.database import init_db
from backend.services import recording as recording_service
from backend.services import diarization as diarization_service
from backend.services import post_transcription as post_transcription_service
from backend.api import meetings as meetings_api
from backend.api import transcript as transcript_api
from backend.api import files as files_api
from backend.api import settings as settings_api
from backend.api import chat as chat_api
from backend.api import system as system_api
from backend.api import recording as recording_api
from backend.api import file_transcription as file_transcription_api
from backend.api import auth as auth_api
from backend.api import media as media_api
from backend.services import sharing as sharing_service
from backend.services import tunnel as tunnel_service
from backend.services import file_transcription as file_transcription_service

# ── Logging ──────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("meetingos")

settings = recording_service.settings


# ── App Lifecycle ────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI 生命週期"""
    logger.info("=" * 50)
    logger.info("MeetingOS starting...")
    logger.info(f"Deploy mode: {settings.deploy_mode}")
    logger.info(f"Whisper model: {settings.whisper_model}")
    logger.info("=" * 50)

    # 初始化 DB
    init_db()
    logger.info("Database initialized.")
    # 上次當機 / 被強制結束時沒有收尾的會議（永遠停在「錄音中」）
    recording_service.recover_unfinished_meetings()
    recording_service.index_recovered_meetings(recording_service.recovered_meeting_ids)
    # 上次沒處理完的錄音檔、錄影（會議資料夾裡的暫存）：補做完（services/media.py）
    from backend.services import media as media_service
    await asyncio.get_running_loop().run_in_executor(None, media_service.recover)

    # 初始化 Audio Pipeline
    recording_service.init_pipeline()

    # 上次轉完前被關閉：接著在背景轉逐字稿（共用上面建立的語音模型）
    post_transcription_service.resume_leftovers()
    # 上次分析完成前被關閉：接著分辨說話者（還在等轉逐字稿的會議，轉完才分析）
    diarization_service.resume_leftovers()

    # 上次當機留下的 cloudflared（外出連線）：結束它，舊的臨時網址才不會在之後重新連通
    tunnel_service.kill_leftover()
    # 區網共用：主持人開啟過就接著開放共用入口（只有檢視者權限，見 services/sharing.py）
    await sharing_service.apply_listener(app)

    yield  # App is running

    # Shutdown
    logger.info("Shutting down...")
    await tunnel_service.stop()          # 外出連線不會在下次啟動時自動開啟
    await sharing_service.stop_listener()
    file_transcription_service.shutdown()
    post_transcription_service.shutdown()
    await recording_service.shutdown_pipeline()


# ── FastAPI App ──────────────────────

app = FastAPI(
    title="MeetingOS",
    description="智能會議紀錄系統 API",
    version="0.1.0",
    lifespan=lifespan,
)

# 同源檢查：拒絕其他網站的 HTTP / WebSocket 請求（原本 CORS 為 "*"，任何網頁都能讀取會議資料）。
# 前端與 API 同源，不需要 CORS。
app.add_middleware(SameOriginGuard)


@app.exception_handler(RequestValidationError)
async def _validation_error(request, exc: RequestValidationError):
    """欄位格式錯誤回 422，只回位置與原因，不回傳送進來的值：
    原本預設會把輸入值放回 JSON，遇到 NaN 時編碼失敗變成 500；也避免把金鑰等輸入值回傳或寫進記錄"""
    detail = [{"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
              for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": detail})

# Routes
app.include_router(meetings_api.router)
app.include_router(transcript_api.router)
app.include_router(files_api.router)
app.include_router(settings_api.router)
app.include_router(chat_api.router)
app.include_router(system_api.router)
app.include_router(recording_api.router)
app.include_router(file_transcription_api.router)
app.include_router(auth_api.router)
app.include_router(media_api.router)


# ── 前端 UI ─────────────────────────

ui_path = PROJECT_ROOT / "frontend" / "index.html"


@app.get("/")
async def serve_ui(request: Request):
    """前端 UI"""
    if ui_path.exists():
        # 不使用快取的舊頁面：沒有這個標頭時，瀏覽器 / WebView 可能直接用快取的頁面，
        # 程式更新後仍顯示舊介面（實測發生過）。頁面在本機傳送，每次重新下載的成本可忽略
        if sharing_service.is_viewer(request):
            # 檢視者（區網共用）：頁面一載入就要知道角色與是否已登入，才不會先呼叫主持人才能用的 API
            logged_in = sharing_service.valid_session(request.cookies.get(sharing_service.COOKIE))
            # 臨時網址（Cloudflare Quick Tunnel）不支援 SSE → AI 助手改用整段回覆
            nostream = sharing_service.external_mode(request) == "quick"
            html = ui_path.read_text(encoding="utf-8").replace(
                "<head>", '<head><meta name="meetingos-role" content="viewer" data-logged-in="'
                + ("1" if logged_in else "0") + '" data-nostream="' + ("1" if nostream else "0") + '">', 1)
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
        return FileResponse(ui_path, media_type="text/html", headers={"Cache-Control": "no-cache"})
    return {"message": "MeetingOS API 執行中（找不到前端 frontend/index.html）", "docs": "/docs"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "backend.main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=False,
    )
