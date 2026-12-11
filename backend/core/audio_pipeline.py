"""
MeetingOS Audio Pipeline — VAD → STT → 品質檢查 → 推送
核心音訊處理管線，對應 docs/design-blueprint.md §6.1

流程：
  Audio Chunk (PCM 16kHz)
    → Silero VAD（靜音過濾）
    → Whisper STT（語音→文字）
    → STTQualityGuard（幻覺偵測）
    → Callback（WebSocket 推送 + DB 寫入）
"""

import asyncio
import io
import logging
import re
import time
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from backend.config import Settings
from backend.core import openvino_whisper
from backend.core.echo_filter import EchoFilter, normalize_text, ordered_match_ratio
from backend.core.stt_quality_guard import STTQualityGuard
from backend.core.zh_text import punctuate_spaced, to_traditional_transcript

logger = logging.getLogger("meetingos.audio")


# 佇列終止記號：stop(drain=True) 送入，worker 處理完它之前的片段後結束
_STOP = object()
# 「有新的暫定片段」記號：暫定片段本身存在 AudioPipeline._partials（每位說話者只留最新一份）
_PARTIAL = object()


# 本機雙軌錄音的 speaker_id（見 services/recording.py 的 on_local_audio_chunk）：
# 麥克風轉錄若只是系統音訊從喇叭播出後被收到的回音，不記錄
ECHO_REFERENCE_ID = "local_system"
ECHO_TARGET_ID = "local_mic"


_CLAUSE_SPLIT = re.compile(r"[，。、！？；：,.!?;:\s]+")


def is_prompt_echo(segment_text: str, prompt: str,
                   min_len: int = 4, threshold: float = 0.8) -> bool:
    """判斷 Whisper 輸出的段落是否只是 initial_prompt 的回聲（幻覺）。

    以「段落字元中，依序出現在 prompt 裡的比例」判斷，
    可涵蓋 Whisper 吐出 prompt 時漏字 / 改標點的變體，例如
    「請務必使用繁體中文）輸出。」。

    Whisper 也會把 prompt 的片段重複吐好幾次（實測「請務必使用繁體中文，請務必使用
    繁體中文，請務必使用繁體中文，」），整段與 prompt 比對的比例因此偏低；
    所以再逐子句檢查：每個子句都是 prompt 的回聲（很短的子句須完整出現在 prompt 中），
    整段才算回聲。任何一個子句不是（如「好的，我們開始吧，請務必使用繁體中文」）就保留。
    """
    ref = normalize_text(prompt)
    seg = normalize_text(segment_text)
    if len(seg) < min_len or not ref:
        return False
    if ordered_match_ratio(seg, ref) >= threshold:
        return True
    clauses = [normalize_text(c) for c in _CLAUSE_SPLIT.split(segment_text)]
    clauses = [c for c in clauses if c]
    if len(clauses) < 2:
        return False
    for c in clauses:
        need = threshold if len(c) >= min_len else 1.0
        if ordered_match_ratio(c, ref) < need:
            return False
    return True


@dataclass
class TranscriptResult:
    """單一轉錄結果"""
    speaker_id: str
    speaker_name: str
    text: str
    timestamp: float      # 相對會議開始的秒數
    confidence: float
    language: str
    inference_ms: float
    audio: Optional[np.ndarray] = field(default=None, repr=False, compare=False)   # 這句的音訊（會後分辨說話者用）


@dataclass
class PartialTranscript:
    """還在說的這一句的暫定文字（邊說邊出字；不寫入資料庫，說完後由正式文字取代）

    text 為空字串代表「清除這位說話者的暫定文字」（這句最後沒有產生正式文字，
    例如被判定為回音或雜音）。
    """
    speaker_id: str
    speaker_name: str
    text: str
    timestamp: float


# 具名模型：設定值 → (HuggingFace 模型庫, 固定版本)
# 這些模型以字幕風格輸出：不加標點、以空白分隔停頓（轉錄後由 punctuate_spaced 補上標點）
# Breeze-ASR-25（聯發科，Whisper large-v2 針對台灣華語、中英夾雜微調）的 CTranslate2 int8 版本。
# 實測（2026-12-04，程式實際的切句方式）：台大 ML 課程 94.7%、Common Voice 台灣中文 91.3%，
# 兩者皆優於 large-v3（90.7% / 88.9%）；速度與 large-v3 相同。
# 固定版本：模型庫日後若被更新或替換，不會自動改用未驗證過的檔案。
MODEL_ALIASES = {
    "breeze-asr-25": ("phate334/Breeze-ASR-25-int8-CT2", "94e2fbe7140d7b8094e47352ad0e8a338c4317c6"),  # pragma: allowlist secret（模型庫的公開 commit 版本，不是金鑰）
}

# 設定頁提供的其他模型：faster-whisper 內建名稱 → (模型庫, 固定版本)，原因同上。
# 與 MODEL_ALIASES 分開：這些是原版 Whisper（有標點、需要繁體提示詞），不能套用 Breeze 的處理。
# large-v3-turbo 的模型庫已由 mobiuslabsgmbh 改名為 dropbox-dash（2026-12-07 確認，版本與改名前相同）。
# 不在這裡的名稱（使用者自訂）照 faster-whisper 原本的方式下載最新版。
PINNED_MODELS = {
    "small": ("Systran/faster-whisper-small", "536b0662742c02347bc0e980a01041f333bce120"),  # pragma: allowlist secret
    "base": ("Systran/faster-whisper-base", "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66"),  # pragma: allowlist secret
    "large-v3-turbo": ("dropbox-dash/faster-whisper-large-v3-turbo",
                       "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"),  # pragma: allowlist secret
}

# 大模型在 CPU 上跟不上即時轉錄（每秒語音需要超過 1 秒運算）；
# 改用 CPU 時一律換成 small
_CPU_MODEL = "small"

# 只用 CPU 時，暫定文字每算一次（花 d 秒）至少休息 d × 這個倍數才算下一次。
# 不休息時 CPU 整段會議被暫定文字佔滿（實測 4 核心全滿）：正式文字要排在暫定文字後面，
# 視訊會議軟體等其他程式也會被拖慢。顯示卡上暫定文字很快，不休息。
# 實測（small、i7-13700H 只用 CPU、5 分鐘即時模擬）：0.5 倍時暫定文字約每 2.7 秒更新、
# 正式文字最慢一成 26.5 秒、約佔 3.4 核心，各項都優於改版前（3.0 秒 / 29.8 秒 / 4 核心全滿）；
# 1.0 倍更省 CPU（3.0 核心），但暫定文字更新變慢（3.4 秒）。
CPU_PARTIAL_REST_RATIO = 0.5
RESTING_DEVICES = {"cpu", "openvino-cpu"}   # 暫定文字要休息的裝置（WhisperTranscriber.device）


def _is_large_model(name: str) -> bool:
    return name in MODEL_ALIASES or "large" in name


def _cuda_available() -> bool:
    """有沒有可用的 NVIDIA 顯示卡（CUDA）；無法判斷時當作有，照常嘗試載入"""
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return True


def _cpu_compute_types() -> set:
    """CPU 支援的精度（例：int8、int8_float32、float32；不含 int8_float16 / float16）"""
    try:
        import ctranslate2
        return set(ctranslate2.get_supported_compute_types("cpu"))
    except Exception:
        return {"int8", "float32"}


def share_detection_encoding(model) -> None:
    """自動偵測語言時，讓「偵測語言」與「轉錄第一個 30 秒視窗」共用同一次編碼器運算。

    faster-whisper（1.2）在 language=None 時先把音訊送進編碼器判斷語言，轉錄時又把
    同一段音訊再編碼一次（偵測的結果沒有傳給轉錄）。編碼器是大模型在 CPU 上最花時間的部分：
    實測 Breeze-ASR-25 在 CPU（4 執行緒）編碼一個視窗約 4.8 秒，5 秒語音整段轉錄要 12 秒。

    做法（只改這個模型物件，不改套件）：
      - 偵測語言時去掉特徵最後多出的一格（轉錄時本來就不含這一格），
        兩次送進編碼器的輸入因此完全相同；
      - 偵測時的編碼結果記下來，緊接著的下一次編碼若輸入完全相同就直接沿用。
    輸入完全相同才沿用，結果與重新計算一致；套件日後改版、輸入不同時就照常重新計算。
    """
    if not (callable(getattr(model, "encode", None)) and callable(getattr(model, "detect_language", None))):
        return   # 套件介面不同：不做最佳化，照常轉錄
    orig_encode, orig_detect = model.encode, model.detect_language
    state = {"detecting": False, "saved": None}

    def encode(features):
        saved, state["saved"] = state["saved"], None   # 只給緊接著的下一次編碼用
        if (saved is not None and saved[0].shape == features.shape
                and np.array_equal(saved[0], features)):
            return saved[1]
        out = orig_encode(features)
        if state["detecting"]:
            state["saved"] = (features, out)
        return out

    def detect_language(audio=None, features=None, **kwargs):
        if features is not None and features.shape[-1] > 1:
            features = features[..., :-1]
        state["detecting"] = True
        try:
            return orig_detect(audio=audio, features=features, **kwargs)
        finally:
            state["detecting"] = False

    model.encode = encode
    model.detect_language = detect_language


def clean_transcript_text(text: str, continues: bool = False) -> str:
    """轉錄結果的後處理（即時錄音與檔案轉錄共用）：一律繁體中文 + 全形標點
    （Whisper 即使有 initial_prompt 仍會輸出簡體）；強行切開的半句去掉結尾補上的「。」"""
    text = to_traditional_transcript(text.strip())
    if continues and text.endswith("。") and len(text) > 1:
        # 原本結尾被補上「。」，句子在中間被斷開；下一段接著說
        text = text[:-1]
    return text.strip()


class WhisperTranscriber:
    """
    faster-whisper 封裝。
    使用 Semaphore 確保 GPU 單一存取（實驗 2 驗證的架構）。
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self._model = None
        self._lock = threading.Semaphore(1)  # GPU 單一存取
        self._loaded = False
        self._model_name: Optional[str] = None   # 實際載入的模型（CPU 時可能改用 small）
        self.device: Optional[str] = None        # 實際使用的裝置：cuda / igpu / cpu / openvino-cpu

    def load(self):
        """載入 Whisper 模型（取得轉錄鎖）。

        原本不持鎖：即時錄音開始時套用新設定（apply_settings 把模型換成 None）的同時，
        檔案轉錄可能正要使用模型 → AttributeError；兩邊同時載入時也會各載一份（約 1.6 GB）"""
        with self._lock:
            self._load_locked()

    def _load_locked(self):
        """懶載入 Whisper 模型（呼叫前必須持有 self._lock）

        裝置（WHISPER_DEVICE）：
          cuda：NVIDIA 顯示卡；載入失敗（沒有 NVIDIA 顯示卡 / CUDA）時依序改用 Intel 內顯、CPU，
                避免第一次使用就無法錄音
          igpu：Intel 內顯（OpenVINO，見 core/openvino_whisper.py）；沒有 Intel 內顯或模型不支援時改用 CPU
          cpu ：CPU。Breeze 以 OpenVINO 在 CPU 執行（設定頁「CPU・準確度最高」，使用者明確選擇才會用）；
                其他大模型跟不上即時，改用 small
        """
        if self._loaded:
            return
        name = self.settings.whisper_model
        device = self.settings.whisper_device
        if device == "cpu":
            if not self._load_openvino(name, "CPU"):
                self._load_cpu(name)
        elif device == "igpu":
            if not self._load_openvino(name, openvino_whisper.intel_gpu()):
                self._load_cpu(name)
        else:
            try:
                # 沒有 NVIDIA 時不要先試：faster-whisper 會先下載 CT2 模型（大模型約 1.6 GB）才發現沒有 CUDA
                if device == "cuda" and not _cuda_available():
                    raise RuntimeError("no CUDA device detected")
                self._load_ct2(name, device, self.settings.whisper_compute_type)
            except Exception as e:
                logger.warning(f"Failed to load Whisper on {device} ({e}); trying Intel GPU, then CPU.")
                if not self._load_openvino(name, openvino_whisper.intel_gpu()):
                    self._load_cpu(name)
        share_detection_encoding(self._model)
        self._loaded = True
        logger.info(f"Whisper model loaded ({self._model_name} on {self.device}).")

    def apply_settings(self, model: str, device: str, compute_type: str) -> bool:
        """設定頁改了模型 / 裝置 / 精度：下次 load() 改用新設定（不必重啟程式）。
        在開始錄音前、於背景執行緒呼叫；回傳是否有變更。
        取得轉錄鎖：上一場停止時若等待逾時，仍在執行的轉錄會先完成，才換掉模型"""
        s = self.settings
        if (s.whisper_model, s.whisper_device, s.whisper_compute_type) == (model, device, compute_type):
            return False
        with self._lock:
            logger.info(f"Whisper settings changed: {s.whisper_model}/{s.whisper_device} -> {model}/{device}")
            s.whisper_model, s.whisper_device, s.whisper_compute_type = model, device, compute_type
            self._model, self._loaded, self._model_name, self.device = None, False, None, None
            import gc
            gc.collect()   # 先釋放舊模型（顯示卡記憶體），再載入新模型
        return True

    def _load_ct2(self, name: str, device: str, compute_type: str):
        """faster-whisper（CTranslate2）"""
        from faster_whisper import WhisperModel
        repo, revision = MODEL_ALIASES.get(name) or PINNED_MODELS.get(name) or (name, None)
        logger.info(f"Loading faster-whisper {name} (device={device}, compute={compute_type}); "
                    f"first use of a model downloads it (large models ~1.6 GB)")
        self._model = WhisperModel(repo, revision=revision, device=device, compute_type=compute_type)
        self._model_name, self.device = name, device

    def _load_cpu(self, name: str):
        if _is_large_model(name):
            logger.warning(f"{name} is too slow for real-time transcription on CPU; using {_CPU_MODEL}.")
            name = _CPU_MODEL
        # 使用者指定 CPU 時依設定的精度；從其他裝置退回時一律 int8。
        # CPU 不支援的精度（int8_float16 / float16，GPU 用的預設值）會讓載入直接失敗，改用 int8
        compute = self.settings.whisper_compute_type if self.settings.whisper_device == "cpu" else "int8"
        if compute not in _cpu_compute_types():
            logger.warning(f"compute_type {compute} is not supported on CPU; using int8.")
            compute = "int8"
        self._load_ct2(name, "cpu", compute)

    def _load_openvino(self, name: str, ov_device: Optional[str]) -> bool:
        """OpenVINO（ov_device 例：GPU.0 / CPU）；沒有裝置、模型不支援或載入失敗時回傳 False"""
        if not ov_device or name not in openvino_whisper.OPENVINO_MODELS:
            return False
        if not openvino_whisper.available():   # 沒裝 openvino-genai：不要先下載 1.55 GB 才失敗
            logger.warning("openvino-genai is not installed; skipping OpenVINO.")
            return False
        try:
            logger.info(f"Loading OpenVINO {name} on {ov_device}; first use downloads ~1.6 GB "
                        f"and compiles the model (GPU ~30 s, cached afterwards)")
            self._model = openvino_whisper.OpenVINOWhisper(openvino_whisper.model_dir(name), ov_device)
        except Exception as e:
            logger.warning(f"Failed to load OpenVINO {name} on {ov_device}: {e}")
            return False
        self._model_name = name
        self.device = "igpu" if ov_device.startswith("GPU") else "openvino-cpu"
        return True

    def _parse_languages(self) -> list[str | None]:
        """
        解析語言設定。
        - "zh"       → ["zh"]
        - "zh,en"    → ["zh", "en"]  (dual-pass)
        - "auto" / "" → [None]       (auto-detect)
        """
        raw = self.settings.whisper_language.strip()
        if not raw or raw == "auto":
            return [None]
        langs = [l.strip() for l in raw.split(",") if l.strip()]
        return langs if langs else [None]

    def _transcribe_single(self, audio: np.ndarray, language: str | None,
                           fast: bool = False) -> tuple[str, float, str]:
        """單一語言轉錄，回傳 (text, avg_logprob, detected_language)

        fast=True：暫定文字用的 greedy 解碼。實測（Breeze-ASR-25，RTX 4050）只比 beam search
        快 10～20%（2 秒語音約 0.7 秒、10 秒約 1.2 秒）：時間主要花在逐字解碼，
        與 beam 寬度關係不大。正式文字一律用 beam search。
        """
        prompt = self.settings.whisper_initial_prompt or ""
        # Breeze-ASR-25 本身以繁體中文訓練，不需要（實測加了反而略降：95.25% → 94.94%）
        if (("zh" in str(language) or str(language) == "None")
                and self._model_name not in MODEL_ALIASES):
            # 強制繁體中文的魔法咒語
            prompt = "以下是一段會議記錄對話，請務必使用繁體中文（台灣）輸出。" + prompt
            
        prompt = prompt if prompt else None

        decoding = (dict(beam_size=1, best_of=1) if fast
                    else dict(beam_size=5, best_of=3, patience=1.5))
        segments, info = self._model.transcribe(
            audio,
            language=language,
            **decoding,
            initial_prompt=prompt,
            vad_filter=True,
            vad_parameters=dict(
                min_silence_duration_ms=500,
                speech_pad_ms=200,
            ),
            no_speech_threshold=0.6,
            log_prob_threshold=-1.0,
            condition_on_previous_text=False,
        )

        text_parts = []
        log_probs = []
        for seg in segments:
            # 低音量 / 雜訊片段時 Whisper 常把 initial_prompt 原樣吐出來當逐字稿
            if prompt and is_prompt_echo(seg.text, prompt):
                logger.info(f"Dropped prompt-echo segment ({len(seg.text.strip())} chars)")
                continue
            text_parts.append(seg.text)
            log_probs.append(seg.avg_logprob)
        text = " ".join(text_parts).strip()
        if self._model_name in MODEL_ALIASES:
            text = punctuate_spaced(text)
        avg_lp = sum(log_probs) / len(log_probs) if log_probs else -float("inf")
        detected = info.language or language or "zh"
        return text, avg_lp, detected

    def transcribe(self, audio: np.ndarray) -> tuple[str, float, str]:
        """
        轉錄音訊。
        若 WHISPER_LANGUAGE=zh,en → dual-pass，各轉一次取 avg_logprob 最高者。
        Returns: (text, avg_log_prob, language)
        """
        self._lock.acquire()
        try:
            if not self._loaded:
                self._load_locked()
            languages = self._parse_languages()

            if len(languages) == 1:
                # 單語言或 auto-detect
                return self._transcribe_single(audio, languages[0])

            # ── dual-pass：多語言競逐 ──────────────
            best_text, best_lp, best_lang = "", -float("inf"), "zh"
            for lang in languages:
                text, lp, detected = self._transcribe_single(audio, lang)
                if not text:
                    continue
                logger.debug(f"  [{lang}] logprob={lp:.3f} chars={len(text)}")
                if lp > best_lp:
                    best_text, best_lp, best_lang = text, lp, detected

            return best_text, best_lp, best_lang
        finally:
            self._lock.release()

    def transcribe_fast(self, audio: np.ndarray) -> tuple[str, float, str]:
        """暫定文字用的快速轉錄（只用第一個語言設定、greedy 解碼）"""
        with self._lock:
            if not self._loaded:
                self._load_locked()
            return self._transcribe_single(audio, self._parse_languages()[0], fast=True)

    def unload(self):
        """釋放模型"""
        if self._model:
            del self._model
            self._model = None
            self._loaded = False
            import gc
            gc.collect()
            logger.info("Whisper model unloaded.")


class AudioPipeline:
    """
    核心音訊處理管線。
    
    使用方法：
        pipeline = AudioPipeline(settings, on_transcript=callback)
        pipeline.start()
        pipeline.push_chunk(audio_pcm, speaker_id, speaker_name)
        ...
        pipeline.stop()
    """

    def __init__(self, settings: Settings,
                 on_transcript: Optional[Callable] = None,
                 on_partial: Optional[Callable] = None,
                 transcriber: Optional["WhisperTranscriber"] = None):
        self.settings = settings
        self.on_transcript = on_transcript  # async callback(TranscriptResult)
        self.on_partial = on_partial        # async callback(PartialTranscript)；None = 不做暫定文字
        # transcriber：共用另一條管線的模型（會後轉錄與即時錄音共用同一份，不重複載入）
        self.transcriber = transcriber or WhisperTranscriber(settings)
        # 不即時轉錄（只錄音）時：說完的語句交給它存到硬碟，停止後才轉（services/post_transcription.py）
        self.spool: Optional[Callable] = None
        self._inflight = None               # worker 正在轉錄、還沒存下的語句（停止時交棒用）
        self.quality_guard = STTQualityGuard()
        self.echo_filter = EchoFilter()
        self._running = False
        self._meeting_start_time: float = 0.0
        self._paused_total: float = 0.0               # 已結束的暫停累計秒數
        self._pause_started: Optional[float] = None   # 目前這次暫停的開始時間（None = 未暫停）
        self._queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # 暫定文字狀態（只在事件迴圈執行緒存取）
        self._partials: dict = {}        # speaker_id → ((audio, speaker_id, name, 會議時間), 擷取時的 final 序號)
        self._final_seq: dict = {}       # speaker_id → 已排入佇列的正式語句數
        self._finals_waiting = 0         # 佇列中還沒處理的正式語句數
        self._partial_shown: set = set() # 畫面上目前有暫定文字的 speaker_id
        self.partial_rest_ratio = 0.0    # 暫定文字算完後的休息倍數（start() 依裝置設定）
        self._partial_rest_until = 0.0   # time.monotonic()：休息到這個時間才算下一份暫定文字
        self._partial_timer: Optional[asyncio.TimerHandle] = None

    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None, spool: Optional[Callable] = None):
        """啟動管線

        spool：不即時轉錄（只錄音）。說完的語句交給 spool(語句) 存起來，不轉錄、不做暫定文字，
            也不載入語音模型（開會期間不佔 CPU 與記憶體）。
        """
        self.spool = spool
        self._inflight = None
        if spool is None:
            self.transcriber.load()
        self._running = True
        self._meeting_start_time = time.time()
        self._paused_total = 0.0
        self._pause_started = None
        self.echo_filter.reset()
        # 每場重新建立佇列：避免上一場未處理完的片段被算進這一場
        self._queue = asyncio.Queue()
        self._partials, self._final_seq = {}, {}
        self._finals_waiting = 0
        self._partial_shown = set()
        self.partial_rest_ratio = (CPU_PARTIAL_REST_RATIO
                                   if getattr(self.transcriber, "device", None) in RESTING_DEVICES else 0.0)
        self._partial_rest_until = 0.0
        if self._partial_timer:
            self._partial_timer.cancel()
        self._partial_timer = None
        self._loop = loop or asyncio.get_event_loop()
        self._worker_task = self._loop.create_task(self._worker())
        logger.info("AudioPipeline started.")

    async def stop(self, drain: bool = True, drain_timeout: float = 60.0) -> list:
        """停止管線。回傳還沒轉錄的語句（只有等候逾時才會有；其餘情況為空串列）

        drain=True（停止錄音）：先把佇列中剩下的片段轉錄完再停止。
            收音模組停止時才送出的最後一段語音也在佇列裡，若直接取消 worker，
            會議的最後一句就會遺失。
            等了 drain_timeout 秒還沒轉完（電腦跟不上講話速度，佇列累積了很多句）：不再等，
            剩下的語句（含正在轉錄的那一句）回傳給呼叫端在背景接著轉。原本直接丟棄，
            實測低階電腦 23 句只留下 13～14 句。
        drain=False（關閉程式、開始失敗）：立即停止，不回傳。
        """
        task = self._worker_task
        timed_out = False
        if task and not task.done() and drain and self._loop:
            # 終止記號用 call_soon 排入：與 push_chunk 的 call_soon_threadsafe 走同一個
            # 先進先出佇列，保證排在收音模組停止時送出的最後片段之後
            self._loop.call_soon(self._queue.put_nowait, _STOP)
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=drain_timeout)
            except asyncio.TimeoutError:
                timed_out = True
            except asyncio.CancelledError:
                pass
        self._running = False
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._partial_timer:
            self._partial_timer.cancel()
            self._partial_timer = None
        leftovers = self._take_leftovers() if timed_out else []
        self._inflight = None
        if timed_out:
            logger.warning(f"Pipeline drain timed out after {drain_timeout}s; "
                           f"{len(leftovers)} chunk(s) handed over to be transcribed in the background.")
        logger.info("AudioPipeline stopped.")
        return leftovers

    def _take_leftovers(self) -> list:
        """取出還沒轉錄的正式語句（依原本順序）：正在轉錄的那一句排第一"""
        items = [self._inflight] if self._inflight is not None else []
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if item is not _STOP and item is not _PARTIAL:
                items.append(item)
        self._finals_waiting = 0
        self._partials.clear()
        return items

    async def transcribe_item(self, item) -> bool:
        """轉錄一句已切好的語句並回調（會後轉錄用，不經過佇列）。回傳是否產生了正式文字"""
        self._loop = asyncio.get_running_loop()
        audio, speaker_id, speaker_name, timestamp, *rest = item
        return await self._handle_final(audio, speaker_id, speaker_name, timestamp,
                                        continues=bool(rest and rest[0]))

    # ── 暫停 / 會議時間 ─────────────────
    # 會議時間軸扣除暫停期間（與前端計時器一致：暫停時計時器停止）

    def pause(self):
        if self._pause_started is None:
            self._pause_started = time.time()

    def resume(self):
        if self._pause_started is not None:
            self._paused_total += time.time() - self._pause_started
            self._pause_started = None

    def elapsed(self, now: Optional[float] = None) -> float:
        """會議開始至今的秒數，不含暫停期間"""
        now = time.time() if now is None else now
        paused = self._paused_total
        if self._pause_started is not None:
            paused += now - self._pause_started
        return max(0.0, now - self._meeting_start_time - paused)

    def push_chunk(self, audio: np.ndarray, speaker_id: str, speaker_name: str,
                   start_ago: float = 0.0, continues: bool = False):
        """推入音訊 chunk（非同步安全）

        start_ago：這句開頭距離現在幾秒。時間戳記標在開口說話的時間，
        而不是切段送出的時間（句子結束再加上停頓秒數）。
        continues：連續說話超過上限而強行切開，這句還沒說完 → 轉錄結果結尾不加句號。
        """
        if not self._running:
            return
        try:
            if self._loop and self._loop.is_running():
                # 在推入當下就換算成會議時間：若在佇列中排隊時剛好暫停 / 繼續，時間戳仍正確
                self._loop.call_soon_threadsafe(
                    self._enqueue_final,
                    (audio, speaker_id, speaker_name, max(0.0, self.elapsed() - start_ago), continues)
                )
        except Exception as e:
            logger.warning(f"Failed to push chunk: {e}")

    def push_partial(self, audio: np.ndarray, speaker_id: str, speaker_name: str,
                     start_ago: float = 0.0):
        """推入還沒說完的這一句（到目前為止），產生暫定文字（非同步安全）

        暫定文字優先順序低於正式語句：佇列中有正式語句時先不處理；
        同一位說話者只保留最新一份，處理不及的舊片段直接丟棄。
        """
        if not self._running or self.on_partial is None or self.spool is not None:
            return
        try:
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(
                    self._enqueue_partial,
                    (audio, speaker_id, speaker_name, max(0.0, self.elapsed() - start_ago))
                )
        except Exception as e:
            logger.warning(f"Failed to push partial: {e}")

    def _enqueue_final(self, item):
        if self.spool is not None:
            try:
                self.spool(item)
            except Exception as e:
                logger.error(f"Failed to keep speech for transcription after the meeting: {type(e).__name__}")
            return
        speaker_id = item[1]
        self._final_seq[speaker_id] = self._final_seq.get(speaker_id, 0) + 1
        self._finals_waiting += 1
        self._partials.pop(speaker_id, None)   # 這句已說完，還沒處理的暫定片段已過時
        self._queue.put_nowait(item)

    def _enqueue_partial(self, item):
        speaker_id = item[1]
        self._partials[speaker_id] = (item, self._final_seq.get(speaker_id, 0))
        self._queue.put_nowait(_PARTIAL)

    async def _worker(self):
        """背景 worker：從 queue 取出 chunk → 轉錄 → 回調"""
        logger.info("AudioPipeline worker started.")
        while True:
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if not self._running:
                    break
                continue
            except asyncio.CancelledError:
                break

            if item is _STOP:  # stop(drain=True)：佇列中在它之前的片段都已處理完
                break

            if item is _PARTIAL:
                if not self._partials:
                    continue
                if self._finals_waiting:
                    # 正式語句優先：排到佇列尾端，等排隊中的正式語句處理完再做
                    self._queue.put_nowait(_PARTIAL)
                    continue
                rest = self._partial_rest_until - time.monotonic()
                if rest > 0:
                    # 休息中（只用 CPU 時）：休息結束再處理；期間新的暫定片段會取代舊的
                    if self._partial_timer is None:
                        self._partial_timer = self._loop.call_later(rest, self._wake_partial)
                    continue
                speaker_id = next(iter(self._partials))
                partial, seq = self._partials.pop(speaker_id)
                await self._handle_partial(partial, seq)
                continue

            self._finals_waiting -= 1
            audio, speaker_id, speaker_name, timestamp, *rest = item  # timestamp：會議時間（秒，不含暫停）
            self._inflight = item
            emitted = await self._handle_final(audio, speaker_id, speaker_name, timestamp,
                                               continues=bool(rest and rest[0]))
            self._inflight = None
            if emitted:
                self._partial_shown.discard(speaker_id)   # 畫面收到正式文字時會一併移除暫定文字
            elif speaker_id in self._partial_shown:
                # 這句最後沒有正式文字（雜音、回音…）：畫面上的暫定文字要清掉
                self._partial_shown.discard(speaker_id)
                await self._send_partial(PartialTranscript(speaker_id, speaker_name, "",
                                                           round(timestamp, 2)))

    def _wake_partial(self):
        self._partial_timer = None
        self._queue.put_nowait(_PARTIAL)

    async def _handle_partial(self, partial, seq: int):
        """產生並送出一份暫定文字"""
        audio, speaker_id, speaker_name, timestamp = partial
        if self.quality_guard.is_silent(audio):
            return
        try:
            t0 = time.time()
            text, _, _ = await self._loop.run_in_executor(None, self.transcriber.transcribe_fast, audio)
            inference_ms = (time.time() - t0) * 1000
        except Exception as e:
            logger.warning(f"Partial transcription error: {e}")
            return
        finally:
            self._partial_rest_until = (time.monotonic()
                                        + (time.time() - t0) * self.partial_rest_ratio)
        # 辨識期間這句已經說完並排入正式轉錄：暫定文字已過時
        if self._final_seq.get(speaker_id, 0) != seq or not self._running:
            return
        text = (text or "").strip()
        if not text or not self.quality_guard.check(text, audio, inference_time_sec=inference_ms / 1000)["passed"]:
            return
        text = to_traditional_transcript(text)
        end = timestamp + len(audio) / 16000
        if speaker_id == ECHO_TARGET_ID and self.echo_filter.is_echo(timestamp, end, text):
            return
        self._partial_shown.add(speaker_id)
        await self._send_partial(PartialTranscript(speaker_id, speaker_name, text, round(timestamp, 2)))

    async def _send_partial(self, partial: PartialTranscript):
        try:
            await self.on_partial(partial)
        except Exception as e:
            logger.error(f"Partial callback error: {e}")

    async def _handle_final(self, audio, speaker_id, speaker_name, timestamp, continues: bool = False) -> bool:
        """轉錄一句正式語句並回調；回傳是否產生了正式文字"""
        # 靜音過濾
        if self.quality_guard.is_silent(audio):
            logger.info(f"Silent chunk dropped before transcription "
                        f"({len(audio) / 16000:.1f}s, {speaker_name})")
            return False

        # 轉錄（在 executor 中執行，避免阻塞事件迴圈）
        try:
            t0 = time.time()
            text, confidence, language = await self._loop.run_in_executor(
                None, self.transcriber.transcribe, audio
            )
            inference_ms = (time.time() - t0) * 1000
        except Exception as e:
            logger.error(f"Transcription error: {e}")
            return False
        # 已轉錄完：之後停止交棒時不必重轉這一句（下面的存檔不會被中斷，見 shield）
        self._inflight = None

        if not text or len(text.strip()) < 1:
            return False

        # 品質檢查
        check_result = self.quality_guard.check(
            text, audio, inference_time_sec=inference_ms / 1000
        )
        if not check_result["passed"]:
            logger.warning(f"Quality check failed for {speaker_name}: {check_result['issues']}")
            return False
        if "slow" in check_result.get("warnings", ()):
            logger.warning(f"Slow transcription: {inference_ms / 1000:.1f}s for {len(audio) / 16000:.1f}s of audio "
                           f"(text kept; consider a faster speech recognition mode)")

        text = clean_transcript_text(text, continues)

        # 喇叭回音：麥克風收到的系統音訊（系統那句已先轉錄，見 echo_filter.py）
        end = timestamp + len(audio) / 16000
        if speaker_id == ECHO_REFERENCE_ID:
            self.echo_filter.add_reference(timestamp, end, text)
        elif speaker_id == ECHO_TARGET_ID and self.echo_filter.is_echo(timestamp, end, text):
            logger.info(f"[{timestamp:.1f}s] Speaker echo of system audio dropped "
                        f"({speaker_name}, {len(text)} chars)")
            return False

        # 建構結果
        # timestamp 已在 push_chunk 換算為會議時間
        result = TranscriptResult(
            speaker_id=speaker_id,
            speaker_name=speaker_name,
            text=text.strip(),
            timestamp=round(timestamp, 2),
            confidence=confidence,
            language=language,
            inference_ms=round(inference_ms, 1),
            audio=audio,
        )

        logger.info(f"[{timestamp:.1f}s] {speaker_name}: {len(text.strip())} chars, {inference_ms:.0f} ms")

        # 回調
        if self.on_transcript:
            try:
                # shield：停止時等候逾時會取消 worker；已轉好的這句仍要存完（存檔、廣播、索引）
                await asyncio.shield(self.on_transcript(result))
            except Exception as e:
                logger.error(f"Transcript callback error: {e}")
        return True
