"""
系統設定 API — 讀取/更新 MeetingOS 設定
前端設定面板透過此 API 與 .env 互動
"""

import os
import logging
import time
from pathlib import Path
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.config import (BACKEND_ROOT, DATA_DIR, MAX_CHUNK_DURATION_RANGE,
                            SILENCE_THRESHOLD_RANGE, load_settings)
from backend.core import asr_presets

logger = logging.getLogger("meetingos.settings")

router = APIRouter(prefix="/api/settings", tags=["settings"])

ENV_PATH = BACKEND_ROOT / ".env"


# ── 數據模型 ──────────────────────────

class SettingsResponse(BaseModel):
    # 儲存路徑
    recordings_dir: str
    audio_dir: str
    transcripts_dir: str

    # LLM
    llm_provider: str        # "extractive" | "openai" | "gemini" | "minimax"
    llm_api_key: str         # 遮蔽後的 key
    llm_api_key_set: bool    # 是否已設定金鑰（前端不需知道金鑰內容）
    llm_model: str
    llm_base_url: str

    # Whisper
    whisper_model: str
    whisper_device: str      # "cpu" | "cuda"
    whisper_compute_type: str  # "int8" | "float16" | "float32"
    whisper_language: str
    whisper_initial_prompt: str  # 專有名詞提示（例：ChatGPT、自然語言處理）

    # 語意切片
    silence_threshold_sec: float
    max_chunk_duration_sec: float

    # 即時糾錯
    enable_correction: bool
    correction_provider: str
    correction_model: str

    # 會後自動分辨說話者
    auto_diarization: bool
    room_diarization: bool
    # 會議輸出資料夾（空白＝預設）；meeting_output_dir_effective 是實際使用的位置
    meeting_output_dir: str
    meeting_output_dir_effective: str
    # 即時字幕（關閉：會後才轉逐字稿）
    live_transcription: bool

    # 本機錄音
    mic_device_index: int
    loopback_device_index: int
    my_speaker_name: str

    # 第一次開啟的設定視窗是否已完成 / 略過
    setup_completed: bool
    # 語音辨識模式（GPU / CPU × 速度最快 / 平衡 / 準確度最高）是否已選過：
    # 舊版已完成首次設定的使用者，更新後也會詢問一次
    asr_setup_completed: bool


# 限定範圍的數值欄位（不接受 nan / inf）；超出範圍回 422，不寫入 .env
SilenceSec = Annotated[float, Field(ge=SILENCE_THRESHOLD_RANGE[0], le=SILENCE_THRESHOLD_RANGE[1], allow_inf_nan=False)]
MaxChunkSec = Annotated[float, Field(ge=MAX_CHUNK_DURATION_RANGE[0], le=MAX_CHUNK_DURATION_RANGE[1], allow_inf_nan=False)]


class SettingsUpdate(BaseModel):
    # 儲存路徑
    recordings_dir: Optional[str] = None
    audio_dir: Optional[str] = None
    transcripts_dir: Optional[str] = None

    # LLM
    llm_provider: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_model: Optional[str] = None
    llm_base_url: Optional[str] = None

    # Whisper
    whisper_model: Optional[str] = None
    whisper_device: Optional[str] = None
    whisper_compute_type: Optional[str] = None
    whisper_language: Optional[str] = None
    whisper_initial_prompt: Optional[str] = None

    # 語意切片
    silence_threshold_sec: Optional[SilenceSec] = None
    max_chunk_duration_sec: Optional[MaxChunkSec] = None

    # 即時糾錯
    enable_correction: Optional[bool] = None
    correction_provider: Optional[str] = None
    correction_model: Optional[str] = None

    auto_diarization: Optional[bool] = None
    room_diarization: Optional[bool] = None
    meeting_output_dir: Optional[str] = Field(default=None, max_length=400)
    live_transcription: Optional[bool] = None

    # 本機錄音
    mic_device_index: Optional[int] = None
    loopback_device_index: Optional[int] = None
    my_speaker_name: Optional[str] = None

    setup_completed: Optional[bool] = None
    asr_setup_completed: Optional[bool] = None


# ── 工具函數 ──────────────────────────

def _read_env() -> dict:
    """讀取 .env 為 dict"""
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key, _, value = stripped.partition("=")
                env[key.strip()] = value.strip()
    return env


def _write_env(env: dict):
    """將 dict 寫回 .env，保留註解和結構"""
    lines = []
    if ENV_PATH.exists():
        existing = ENV_PATH.read_text(encoding="utf-8").splitlines()
    else:
        existing = []

    written_keys = set()

    for line in existing:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key, _, _ = stripped.partition("=")
            key = key.strip()
            if key in env:
                lines.append(f"{key}={env[key]}")
                written_keys.add(key)
            else:
                lines.append(line)
        else:
            lines.append(line)

    # 新增的 key
    for key, value in env.items():
        if key not in written_keys:
            lines.append(f"{key}={value}")

    # 先寫暫存檔再取代：寫到一半當機 / 斷電時 .env 不會只剩一半（設定與金鑰遺失）
    tmp = ENV_PATH.with_name(ENV_PATH.name + ".tmp")
    try:
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        # Windows：.env 正被其他執行緒 / 防毒軟體讀取時取代會失敗（PermissionError），稍後重試
        for attempt in range(5):
            try:
                os.replace(tmp, ENV_PATH)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1)
    except BaseException:
        tmp.unlink(missing_ok=True)       # 暫存檔含金鑰，不留在磁碟上
        raise


def _output_root() -> Path:
    from backend.services.meeting_files import output_root
    return output_root()


def _check_output_dir(value: str) -> str:
    """會議輸出資料夾：空白＝預設；否則必須是完整路徑（例如 D 槽的資料夾）且建立得了"""
    value = value.strip().strip('"')
    if not value:
        return ""
    path = Path(value)
    if not path.is_absolute():
        raise HTTPException(status_code=422, detail="會議輸出資料夾要填完整路徑，例如 D:\\會議紀錄")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise HTTPException(status_code=422, detail="無法建立這個資料夾，請確認路徑與權限")
    return str(path)


def _mask_key(key: str) -> str:
    """遮蔽 API key，只顯示前 4 + 後 4 碼；少於 12 字整個遮蔽（原本直接回傳原文）"""
    if not key:
        return key
    if len(key) < 12:
        return "****"
    return key[:4] + "****" + key[-4:]


# ── API 端點 ──────────────────────────

@router.get("", response_model=SettingsResponse)
async def get_settings():
    """取得目前設定"""
    # 數值一律取自程式實際使用的設定（config.Settings），不另寫預設值：
    # 原本這裡各自寫了一份預設值，與 config.py 不一致（例：顯示 small / cpu，實際用 large-v3 / cuda）
    s = load_settings()
    env = _read_env()

    return SettingsResponse(
        recordings_dir=env.get("RECORDINGS_DIR", str(DATA_DIR / "recordings")),
        audio_dir=env.get("AUDIO_DIR", str(DATA_DIR / "audio")),
        transcripts_dir=env.get("TRANSCRIPTS_DIR", str(DATA_DIR / "transcripts")),

        llm_provider=s.llm_provider,
        llm_api_key=_mask_key(s.llm_api_key),
        llm_api_key_set=bool(s.llm_api_key),
        llm_model=s.llm_model,
        llm_base_url=s.llm_base_url,

        whisper_model=s.whisper_model,
        whisper_device=s.whisper_device,
        whisper_compute_type=s.whisper_compute_type,
        whisper_language=s.whisper_language,
        whisper_initial_prompt=s.whisper_initial_prompt,

        silence_threshold_sec=s.silence_threshold_sec,
        max_chunk_duration_sec=s.max_chunk_duration_sec,

        enable_correction=s.enable_correction,
        correction_provider=s.correction_provider,
        correction_model=s.correction_model,
        auto_diarization=s.auto_diarization,
        room_diarization=s.room_diarization,
        meeting_output_dir=s.meeting_output_dir,
        meeting_output_dir_effective=str(_output_root()),
        live_transcription=s.live_transcription,

        mic_device_index=s.mic_device_index,
        loopback_device_index=s.loopback_device_index,
        my_speaker_name=s.my_speaker_name,

        setup_completed=s.setup_completed,
        asr_setup_completed=s.asr_setup_completed,
    )


@router.get("/asr-presets")
def get_asr_presets():
    """語音辨識模式選項、偵測到的硬體、目前對應的模式（對不上 = 自訂）與建議模式。
    同步函式：硬體偵測（OpenVINO）第一次約需 1 秒，由 FastAPI 放到背景執行緒"""
    s = load_settings()
    hardware = asr_presets.detect_hardware()
    return {
        "presets": asr_presets.presets_for(hardware),
        "hardware": hardware,
        "current": asr_presets.match(s.whisper_model, s.whisper_device),
        "recommended": asr_presets.recommended(hardware),
        "recommended_by_hardware": asr_presets.recommended_by_hardware(hardware),
    }


@router.put("")
async def update_settings(update: SettingsUpdate):
    """更新設定（寫入 .env）"""
    if update.meeting_output_dir is not None:
        update.meeting_output_dir = _check_output_dir(update.meeting_output_dir)
    env = _read_env()
    changes = []

    mapping = {
        "recordings_dir": "RECORDINGS_DIR",
        "audio_dir": "AUDIO_DIR",
        "transcripts_dir": "TRANSCRIPTS_DIR",
        "llm_provider": "LLM_PROVIDER",
        "llm_api_key": "LLM_API_KEY",  # pragma: allowlist secret（欄位名 → 環境變數名，非金鑰）
        "llm_model": "LLM_MODEL",
        "llm_base_url": "LLM_BASE_URL",
        "whisper_model": "WHISPER_MODEL",
        "whisper_device": "WHISPER_DEVICE",
        "whisper_compute_type": "WHISPER_COMPUTE_TYPE",
        "whisper_language": "WHISPER_LANGUAGE",
        "whisper_initial_prompt": "WHISPER_INITIAL_PROMPT",
        "silence_threshold_sec": "SILENCE_THRESHOLD_SEC",
        "max_chunk_duration_sec": "MAX_CHUNK_DURATION_SEC",

        "enable_correction": "ENABLE_CORRECTION",
        "correction_provider": "CORRECTION_PROVIDER",
        "correction_model": "CORRECTION_MODEL",
        "auto_diarization": "AUTO_DIARIZATION",
        "room_diarization": "ROOM_DIARIZATION",
        "meeting_output_dir": "MEETING_OUTPUT_DIR",
        "live_transcription": "LIVE_TRANSCRIPTION",

        "mic_device_index": "MIC_DEVICE_INDEX",
        "loopback_device_index": "LOOPBACK_DEVICE_INDEX",
        "my_speaker_name": "MY_SPEAKER_NAME",
        "setup_completed": "SETUP_COMPLETED",
        "asr_setup_completed": "ASR_SETUP_COMPLETED",
    }

    for field_name, env_key in mapping.items():
        value = getattr(update, field_name, None)
        if value is not None:
            # 跳過遮蔽的 key（未修改）
            if field_name == "llm_api_key" and "****" in str(value):
                continue
            # 去掉換行與前後空白：貼上金鑰常夾帶換行，會在 .env 中插入額外的設定行。
            # 用 splitlines：讀取 .env 時 splitlines 也會在  、\x85、\x0b 等字元斷行，要一併去掉
            str_value = " ".join(str(value).splitlines()).strip()
            if env.get(env_key) != str_value:
                env[env_key] = str_value
                changes.append(env_key)

    if changes:
        # 先寫檔、成功後才套用到目前的程式：原本先改環境變數，寫檔失敗時兩邊不一致
        try:
            _write_env(env)
        except OSError as e:
            logger.error(f"Failed to write settings file: {type(e).__name__}")
            raise HTTPException(status_code=500, detail="設定檔寫入失敗（檔案可能正被其他程式使用），請再試一次")
        for env_key in changes:
            os.environ[env_key] = env[env_key]
        logger.info(f"Settings updated: {', '.join(changes)}")

    return {
        "status": "ok",
        "changed": changes,
        "message": f"已更新 {len(changes)} 項設定" if changes else "沒有變更",
        # 語音辨識模型 / 裝置於下次開始錄音時重新載入（recording._start_local_recording），不必重啟
        "restart_required": False,
        "asr_changed": any(k in changes for k in [
            "WHISPER_MODEL", "WHISPER_DEVICE", "WHISPER_COMPUTE_TYPE",
        ]),
    }

import httpx
from fastapi import HTTPException

@router.get("/openrouter/models")
async def get_openrouter_models():
    """代理取得 OpenRouter 模型列表"""
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get("https://openrouter.ai/api/v1/models", timeout=10.0)
            resp.raise_for_status()
            data = resp.json()
            # 簡化回傳資料，只取需要的 id 和 name
            models = [{"id": m["id"], "name": m.get("name", m["id"])} for m in data.get("data", [])]
            return {"models": models}
    except Exception as e:
        logger.error(f"Failed to fetch OpenRouter models: {e}")
        raise HTTPException(status_code=500, detail="無法取得 OpenRouter 模型列表")
