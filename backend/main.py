"""
MeetingOS — FastAPI 入口
只負責組裝：logging、生命週期、CORS、路由註冊、前端 UI。
錄音狀態與轉錄回調在 backend/services/recording.py。
"""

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

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from backend.config import PROJECT_ROOT
from backend.db.database import init_db
from backend.services import recording as recording_service
from backend.api import meetings as meetings_api
from backend.api import transcript as transcript_api
from backend.api import files as files_api
from backend.api import settings as settings_api
from backend.api import chat as chat_api
from backend.api import system as system_api
from backend.api import recording as recording_api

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

    # 初始化 Audio Pipeline
    recording_service.init_pipeline()

    yield  # App is running

    # Shutdown
    logger.info("Shutting down...")
    await recording_service.shutdown_pipeline()


# ── FastAPI App ──────────────────────

app = FastAPI(
    title="MeetingOS",
    description="智能會議紀錄系統 API",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routes
app.include_router(meetings_api.router)
app.include_router(transcript_api.router)
app.include_router(files_api.router)
app.include_router(settings_api.router)
app.include_router(chat_api.router)
app.include_router(system_api.router)
app.include_router(recording_api.router)


# ── 前端 UI ─────────────────────────

ui_path = PROJECT_ROOT / "frontend" / "index.html"


@app.get("/")
async def serve_ui():
    """前端 UI"""
    if ui_path.exists():
        return FileResponse(ui_path, media_type="text/html")
    return {"message": "MeetingOS API 執行中（找不到前端 frontend/index.html）", "docs": "/docs"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "backend.main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=False,
    )
