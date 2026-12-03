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
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

from backend.config import Settings
from backend.core.echo_filter import EchoFilter, normalize_text, ordered_match_ratio
from backend.core.stt_quality_guard import STTQualityGuard
from backend.core.zh_text import to_traditional_transcript

logger = logging.getLogger("meetingos.audio")


# 佇列終止記號：stop(drain=True) 送入，worker 處理完它之前的片段後結束
_STOP = object()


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

    def load(self):
        """懶載入 Whisper 模型"""
        if self._loaded:
            return
        from faster_whisper import WhisperModel
        logger.info(f"Loading faster-whisper {self.settings.whisper_model} "
                     f"(device={self.settings.whisper_device}, "
                     f"compute={self.settings.whisper_compute_type})")
        try:
            self._model = WhisperModel(
                self.settings.whisper_model,
                device=self.settings.whisper_device,
                compute_type=self.settings.whisper_compute_type,
            )
        except Exception as e:
            if self.settings.whisper_device == "cpu":
                raise
            # 預設 cuda；沒有 NVIDIA 顯示卡 / CUDA 時改用 CPU，避免第一次使用就無法錄音
            logger.warning(f"Failed to load Whisper on {self.settings.whisper_device} ({e}); "
                           f"falling back to CPU (int8).")
            self._model = WhisperModel(self.settings.whisper_model, device="cpu", compute_type="int8")
        self._loaded = True
        logger.info("Whisper model loaded.")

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

    def _transcribe_single(self, audio: np.ndarray,
                           language: str | None) -> tuple[str, float, str]:
        """單一語言轉錄，回傳 (text, avg_logprob, detected_language)"""
        prompt = self.settings.whisper_initial_prompt or ""
        if "zh" in str(language) or str(language) == "None":
            # 強制繁體中文的魔法咒語
            prompt = "以下是一段會議記錄對話，請務必使用繁體中文（台灣）輸出。" + prompt
            
        prompt = prompt if prompt else None

        segments, info = self._model.transcribe(
            audio,
            language=language,
            beam_size=5,
            best_of=3,
            patience=1.5,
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
        avg_lp = sum(log_probs) / len(log_probs) if log_probs else -float("inf")
        detected = info.language or language or "zh"
        return text, avg_lp, detected

    def transcribe(self, audio: np.ndarray) -> tuple[str, float, str]:
        """
        轉錄音訊。
        若 WHISPER_LANGUAGE=zh,en → dual-pass，各轉一次取 avg_logprob 最高者。
        Returns: (text, avg_log_prob, language)
        """
        if not self._loaded:
            self.load()

        self._lock.acquire()
        try:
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
                 on_transcript: Optional[Callable] = None):
        self.settings = settings
        self.on_transcript = on_transcript  # async callback(TranscriptResult)
        self.transcriber = WhisperTranscriber(settings)
        self.quality_guard = STTQualityGuard()
        self.echo_filter = EchoFilter()
        self._running = False
        self._meeting_start_time: float = 0.0
        self._paused_total: float = 0.0               # 已結束的暫停累計秒數
        self._pause_started: Optional[float] = None   # 目前這次暫停的開始時間（None = 未暫停）
        self._queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None):
        """啟動管線"""
        self.transcriber.load()
        self._running = True
        self._meeting_start_time = time.time()
        self._paused_total = 0.0
        self._pause_started = None
        self.echo_filter.reset()
        # 每場重新建立佇列：避免上一場未處理完的片段被算進這一場
        self._queue = asyncio.Queue()
        self._loop = loop or asyncio.get_event_loop()
        self._worker_task = self._loop.create_task(self._worker())
        logger.info("AudioPipeline started.")

    async def stop(self, drain: bool = True, drain_timeout: float = 60.0):
        """停止管線

        drain=True（停止錄音）：先把佇列中剩下的片段轉錄完再停止。
            收音模組停止時才送出的最後一段語音也在佇列裡，若直接取消 worker，
            會議的最後一句就會遺失。
        drain=False（關閉程式）：立即停止。
        """
        task = self._worker_task
        if task and not task.done() and drain and self._loop:
            # 終止記號用 call_soon 排入：與 push_chunk 的 call_soon_threadsafe 走同一個
            # 先進先出佇列，保證排在收音模組停止時送出的最後片段之後
            self._loop.call_soon(self._queue.put_nowait, _STOP)
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=drain_timeout)
            except asyncio.TimeoutError:
                logger.warning(f"Pipeline drain timed out after {drain_timeout}s; remaining chunks dropped.")
            except asyncio.CancelledError:
                pass
        self._running = False
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        logger.info("AudioPipeline stopped.")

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
                   start_ago: float = 0.0):
        """推入音訊 chunk（非同步安全）

        start_ago：這句開頭距離現在幾秒。時間戳記標在開口說話的時間，
        而不是切段送出的時間（句子結束再加上停頓秒數）。
        """
        if not self._running:
            return
        try:
            if self._loop and self._loop.is_running():
                # 在推入當下就換算成會議時間：若在佇列中排隊時剛好暫停 / 繼續，時間戳仍正確
                self._loop.call_soon_threadsafe(
                    self._queue.put_nowait,
                    (audio, speaker_id, speaker_name, max(0.0, self.elapsed() - start_ago))
                )
        except Exception as e:
            logger.warning(f"Failed to push chunk: {e}")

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

            audio, speaker_id, speaker_name, timestamp = item  # timestamp：會議時間（秒，不含暫停）

            # 靜音過濾
            if self.quality_guard.is_silent(audio):
                logger.info(f"Silent chunk dropped before transcription "
                            f"({len(audio) / 16000:.1f}s, {speaker_name})")
                continue

            # 轉錄（在 executor 中執行，避免阻塞事件迴圈）
            try:
                t0 = time.time()
                text, confidence, language = await self._loop.run_in_executor(
                    None, self.transcriber.transcribe, audio
                )
                inference_ms = (time.time() - t0) * 1000
            except Exception as e:
                logger.error(f"Transcription error: {e}")
                continue

            if not text or len(text.strip()) < 1:
                continue

            # 品質檢查
            check_result = self.quality_guard.check(
                text, audio, inference_time_sec=inference_ms / 1000
            )
            if not check_result["passed"]:
                logger.warning(f"Quality check failed for {speaker_name}: {check_result['issues']}")
                continue

            # 輸出一律繁體中文 + 全形標點（Whisper 即使有 initial_prompt 仍會輸出簡體）
            text = to_traditional_transcript(text.strip())

            # 喇叭回音：麥克風收到的系統音訊（系統那句已先轉錄，見 echo_filter.py）
            end = timestamp + len(audio) / 16000
            if speaker_id == ECHO_REFERENCE_ID:
                self.echo_filter.add_reference(timestamp, end, text)
            elif speaker_id == ECHO_TARGET_ID and self.echo_filter.is_echo(timestamp, end, text):
                logger.info(f"[{timestamp:.1f}s] Speaker echo of system audio dropped "
                            f"({speaker_name}, {len(text)} chars)")
                continue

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
            )

            logger.info(f"[{timestamp:.1f}s] {speaker_name}: {len(text.strip())} chars, {inference_ms:.0f} ms")

            # 回調
            if self.on_transcript:
                try:
                    await self.on_transcript(result)
                except Exception as e:
                    logger.error(f"Transcript callback error: {e}")
