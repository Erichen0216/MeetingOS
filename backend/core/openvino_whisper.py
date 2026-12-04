"""
OpenVINO 版 Whisper：沒有 NVIDIA 顯示卡時，用 Intel 內顯（或 CPU）跑 Breeze-ASR-25

實測（2026-12-04，i7-13700H + Iris Xe，台大 ML 課程 34.6 分鐘，程式實際的切句方式）：
  - Iris Xe 內顯：正確率 95.19%（NVIDIA 上 95.25%），處理時間約為語音長度的 0.34，只佔約 1 個 CPU 核心
  - 只用 CPU：95.22%，約 0.48，佔約 5 個核心
  - 每段固定成本高（模型一律處理 30 秒視窗）：內顯 2 秒短句約 2.4 秒、15 秒長句約 4.4 秒
詳見 .claude/RESEARCH-2026-12-04-intel-amd-acceleration.md。

OpenVINOWhisper.transcribe 的介面與 faster_whisper.WhisperModel.transcribe 相容（只實作本程式用到的部分），
WhisperTranscriber 不必區分兩種引擎。
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

logger = logging.getLogger("meetingos.audio")

# 具名模型 → (Hugging Face 模型庫, 固定版本)
# 由 MediaTek-Research/Breeze-ASR-25 以 optimum-intel 轉為 OpenVINO 格式（int8 權重，約 1.55 GB）
OPENVINO_MODELS: dict = {
    "breeze-asr-25": ("EricChen2005/Breeze-ASR-25-int8-ov",
                      "e6eb70075cda5618dbc1de52434544bb97339bfd"),  # pragma: allowlist secret
}

# 內顯第一次載入要編譯約 30 秒；編譯結果存在這裡，之後約 3 秒
_CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "openvino_cache"


@dataclass
class _Segment:
    text: str
    avg_logprob: float


@dataclass
class _Info:
    language: str


def _core():
    import openvino as ov
    return ov.Core()


def available() -> bool:
    """有沒有安裝 openvino-genai（只檢查套件存在，不載入）"""
    import importlib.util
    return importlib.util.find_spec("openvino_genai") is not None


def intel_gpu() -> Optional[str]:
    """回傳 Intel 顯示晶片的 OpenVINO 裝置名稱（例如 GPU.0）；沒有、或沒裝 OpenVINO 時回傳 None"""
    try:
        core = _core()
        for dev in core.available_devices:
            if dev.startswith("GPU") and "intel" in core.get_property(dev, "FULL_DEVICE_NAME").lower():
                return dev
    except Exception as e:   # 沒裝 openvino、驅動程式異常
        logger.info(f"OpenVINO GPU not available: {e}")
    return None


def model_dir(name: str) -> str:
    """下載（或直接使用本機資料夾的）OpenVINO 模型，回傳資料夾路徑"""
    repo, revision = OPENVINO_MODELS[name]
    if Path(repo).is_dir():
        return repo
    from huggingface_hub import snapshot_download
    return snapshot_download(repo, revision=revision)


def _speech_only(audio: np.ndarray, vad_parameters: Optional[dict]) -> np.ndarray:
    """與 faster-whisper 的 vad_filter 相同：只留下人聲部分（去掉句中較長的停頓）"""
    from faster_whisper.vad import VadOptions, collect_chunks, get_speech_timestamps
    chunks = get_speech_timestamps(audio, VadOptions(**(vad_parameters or {})))
    if not chunks:
        return audio[:0]
    pieces, _ = collect_chunks(audio, chunks)
    return np.concatenate(pieces)


class OpenVINOWhisper:
    """以 openvino_genai.WhisperPipeline 執行 Whisper。

    一律 greedy 解碼：實測 Iris Xe 上 int8 權重 + beam search 的正確率異常（4 分鐘樣本 75.6%，
    同設定在 CPU 為 92.7%），而 greedy 在完整課程已有 95.19%。
    OpenVINO 的 greedy 不提供逐字機率，avg_logprob 一律為 0（只用於存檔與雙語模式比較）。
    """

    def __init__(self, path: str, device: str):
        import openvino_genai as og
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.device = device
        self._pipe = og.WhisperPipeline(path, device, CACHE_DIR=str(_CACHE_DIR))

    def transcribe(self, audio: np.ndarray, language: Optional[str] = None,
                   initial_prompt: Optional[str] = None, vad_filter: bool = False,
                   vad_parameters: Optional[dict] = None, **_ignored):
        """回傳 (segments 迭代器, info)，同 faster-whisper；其餘參數（beam_size 等）不適用，忽略"""
        audio = np.asarray(audio, dtype=np.float32)
        if vad_filter:
            audio = _speech_only(audio, vad_parameters)
        if len(audio) == 0:
            return iter([]), _Info(language or "zh")
        cfg = self._pipe.get_generation_config()
        cfg.task = "transcribe"
        cfg.num_beams = 1
        # 需要時間戳記才會在停頓處分段（Breeze 為字幕風格：分段之間沒有標點，由 punctuate_spaced 補上）
        cfg.return_timestamps = True
        cfg.language = f"<|{language}|>" if language else None
        cfg.initial_prompt = initial_prompt or None
        result = self._pipe.generate(audio.tolist(), cfg)
        texts = [c.text for c in (result.chunks or [])] or list(result.texts[:1])
        segments = [_Segment(t, 0.0) for t in texts if t.strip()]
        return iter(segments), _Info(result.language or language or "zh")
