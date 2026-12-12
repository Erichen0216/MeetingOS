"""
MeetingOS 系統設定
從 .env 讀取，提供全域 Settings 物件
"""

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

# 專案根目錄
PROJECT_ROOT = Path(__file__).parent.parent
BACKEND_ROOT = Path(__file__).parent
DATA_DIR = BACKEND_ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


# 語意切片參數的合理範圍（設定 API 與讀取 .env 共用）。
# 強行截斷 ≤ 1 秒時切段器找不到切點、無窮迴圈，按停止永遠不回應，所以一定要擋
SILENCE_THRESHOLD_RANGE = (0.3, 10.0)
MAX_CHUNK_DURATION_RANGE = (5.0, 120.0)


def _env_float(key: str, default: float, lo: float, hi: float) -> float:
    """讀數值設定：無法解析或 nan / inf 用預設值，超出範圍則夾到邊界（.env 可能被手動改壞）"""
    try:
        value = float(_env(key, str(default)))
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return min(max(value, lo), hi)


@dataclass
class Settings:
    # 部署模式
    deploy_mode: str = field(default_factory=lambda: _env("DEPLOY_MODE", "standalone"))

    # Whisper STT
    # 預設值與 backend/.env.example 一致。breeze-asr-25 = 台灣華語 / 中英夾雜微調的 large 模型
    # （見 audio_pipeline.MODEL_ALIASES）；沒有 NVIDIA 顯示卡時依序改用 Intel 內顯、CPU + small。
    # 設定頁「語音辨識模式」（core/asr_presets.py）會改寫這三項
    whisper_model: str = field(default_factory=lambda: _env("WHISPER_MODEL", "breeze-asr-25"))
    whisper_device: str = field(default_factory=lambda: _env("WHISPER_DEVICE", "cuda"))
    whisper_compute_type: str = field(default_factory=lambda: _env("WHISPER_COMPUTE_TYPE", "int8_float16"))
    whisper_language: str = field(default_factory=lambda: _env("WHISPER_LANGUAGE", "auto"))
    whisper_initial_prompt: str = field(default_factory=lambda: _env("WHISPER_INITIAL_PROMPT", ""))

    # 資料庫
    db_url: str = field(default_factory=lambda: _env("DB_URL", f"sqlite:///{(DATA_DIR / 'meetings.db').as_posix()}"))

    # API
    # 主持人入口只給本機：區網的人一律從共用入口進來（services/sharing.py，只有檢視者權限）
    api_host: str = field(default_factory=lambda: _env("API_HOST", "127.0.0.1"))
    api_port: int = field(default_factory=lambda: int(_env("API_PORT", "8000")))

    # LLM
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "extractive"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "gpt-4o-mini"))
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL", ""))

    # 即時糾錯
    # 即時糾錯預設關閉：實測本地小模型會改變原意（例：「下周五」→「本週五」）且會覆蓋原文
    enable_correction: bool = field(
        default_factory=lambda: _env("ENABLE_CORRECTION", "False").lower() in ["true", "1", "yes"]
    )
    correction_provider: str = field(default_factory=lambda: _env("CORRECTION_PROVIDER", "ollama"))
    correction_model: str = field(default_factory=lambda: _env("CORRECTION_MODEL", "qwen3.5:4b"))

    # 會後自動分辨說話者（系統音訊 / 匯入檔案；services/diarization.py）
    auto_diarization: bool = field(
        default_factory=lambda: _env("AUTO_DIARIZATION", "True").lower() in ["true", "1", "yes"]
    )
    # 會議輸出資料夾（每場會議一個子資料夾：逐字稿、錄音、錄影…；services/meeting_files.py）。
    # 空白＝backend/data/meetings
    meeting_output_dir: str = field(default_factory=lambda: _env("MEETING_OUTPUT_DIR", ""))
    # 麥克風是會議室多人共用：麥克風那一軌也分辨說話者（「現場 1」「現場 2」…）。預設關（麥克風＝我）
    room_diarization: bool = field(
        default_factory=lambda: _env("ROOM_DIARIZATION", "False").lower() in ["true", "1", "yes"]
    )

    # 即時字幕：錄音中邊錄邊轉逐字稿。關閉時開會期間只錄音，停止後才在背景轉
    # （services/post_transcription.py；給跑不動即時轉錄的電腦用）
    live_transcription: bool = field(
        default_factory=lambda: _env("LIVE_TRANSCRIPTION", "True").lower() in ["true", "1", "yes"]
    )

    # 音訊參數
    audio_sample_rate: int = 16000
    audio_chunk_duration_sec: float = 3.0  # 備用固定切片（語意切片啟用時不使用）
    vad_threshold: float = 0.5
    # 語意切片參數
    silence_threshold_sec: float = field(
        default_factory=lambda: _env_float("SILENCE_THRESHOLD_SEC", 1.5, *SILENCE_THRESHOLD_RANGE)
    )  # 停頓多久算「這句話講完了」
    max_chunk_duration_sec: float = field(
        default_factory=lambda: _env_float("MAX_CHUNK_DURATION_SEC", 15.0, *MAX_CHUNK_DURATION_RANGE)
    )  # 連續講話的最大累積長度

    # 本機錄音裝置（APP 設定後儲存，/m start 也會用）
    mic_device_index: int = field(
        default_factory=lambda: int(_env("MIC_DEVICE_INDEX", "-1"))
    )  # -1 = 自動選擇
    loopback_device_index: int = field(
        default_factory=lambda: int(_env("LOOPBACK_DEVICE_INDEX", "-1"))
    )  # -1 = 自動選擇
    my_speaker_name: str = field(
        default_factory=lambda: _env("MY_SPEAKER_NAME", "我").strip() or "我"
    )  # 空白時用「我」：逐字稿的發言者欄位不能是空的

    # 第一次開啟時的設定視窗（AI 問答金鑰、AI 即時校正）是否已完成或略過
    setup_completed: bool = field(
        default_factory=lambda: _env("SETUP_COMPLETED", "False").lower() in ["true", "1", "yes"]
    )
    # 語音辨識模式（GPU / CPU × 速度最快 / 平衡 / 準確度最高）是否已在彈窗中選過
    asr_setup_completed: bool = field(
        default_factory=lambda: _env("ASR_SETUP_COMPLETED", "False").lower() in ["true", "1", "yes"]
    )


def load_settings() -> Settings:
    """載入設定（會嘗試讀取 .env）"""
    env_path = BACKEND_ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ[key.strip()] = value.strip()
    return Settings()
