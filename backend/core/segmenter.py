"""
MeetingOS 語句切段 — 以「有沒有人在說話」決定切點

舊做法以「多久沒收到音訊資料」判斷停頓，但麥克風、以及會議中的系統音訊會持續送出資料
（即使沒有人說話），停頓偵測從不觸發，結果每 10 秒硬切一段並重疊 1 秒：
句子被攔腰切斷、重疊處文字重複、出字延遲最長 10 秒以上。

本模組改用 Silero VAD（faster-whisper 內建）偵測人聲：
  - 說話後停頓 silence_sec 秒 → 送出這句
  - 連續說話超過 max_chunk_sec 秒 → 在最後一個換氣空檔切開（不重疊）
  - 沒有人聲的音訊直接丟棄，只保留一小段當下一句的開頭
"""

import math
from typing import Callable, List, Optional, Tuple

import numpy as np

RATE = 16000
MIN_MAX_CHUNK_SEC = 2.0

# vad_fn(audio_16k_mono) -> [(start_sample, end_sample), ...]
VadFn = Callable[[np.ndarray], List[Tuple[int, int]]]


def silero_vad(audio: np.ndarray) -> List[Tuple[int, int]]:
    """faster-whisper 內建的 Silero VAD；min_silence 設短，才找得到句中換氣的空檔"""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    opts = VadOptions(threshold=0.5, min_speech_duration_ms=250,
                      min_silence_duration_ms=200, speech_pad_ms=30)
    return [(s["start"], s["end"]) for s in get_speech_timestamps(audio, opts)]


def warmup_vad():
    """預先載入 Silero VAD 模型（首次約 3 秒）"""
    silero_vad(np.zeros(RATE, dtype=np.float32))


def to_16k_mono(raw: bytes, rate: int, channels: int) -> np.ndarray:
    """int16 PCM → 16 kHz 單聲道 float32

    rate 為 16000 的整數倍時用區塊平均降採樣；否則（如 44100 Hz）以線性內插重取樣。
    舊做法把 44100 Hz 也當成整數倍（除以 3），輸出其實是 14.7 kHz，語速快了約 9%。
    """
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio[: len(audio) // channels * channels].reshape(-1, channels).mean(axis=1)
    if rate == RATE or len(audio) == 0:
        return audio.astype(np.float32)
    if rate % RATE == 0:
        f = rate // RATE
        audio = audio[: len(audio) // f * f]
        return audio.reshape(-1, f).mean(axis=1).astype(np.float32)
    # 先做簡單低通（移動平均）減少混疊，再線性內插
    width = max(1, int(round(rate / RATE)))
    if width > 1:
        audio = np.convolve(audio, np.ones(width, dtype=np.float32) / width, mode="same")
    n_out = int(len(audio) * RATE / rate)
    x = np.arange(n_out, dtype=np.float64) * (rate / RATE)
    return np.interp(x, np.arange(len(audio)), audio).astype(np.float32)


def convertible_bytes(n_bytes: int, rate: int, channels: int) -> int:
    """可以完整換算的位元組數（整數個 frame；整數倍降採樣時再對齊到倍數）"""
    frame = 2 * channels
    if rate != RATE and rate % RATE == 0:
        frame *= rate // RATE
    return n_bytes - n_bytes % frame


class Chunk(tuple):
    """一句語音：(audio, start_ago)；forced = 連續說話超過上限而強行切開（這句其實還沒說完）。
    維持兩個元素的 tuple，原本 `audio, ago = chunk` 的寫法不受影響。"""

    def __new__(cls, audio: np.ndarray, start_ago: float, forced: bool = False):
        obj = super().__new__(cls, (audio, start_ago))
        obj.forced = forced
        return obj


class SpeechSegmenter:
    """把連續送入的 16 kHz 單聲道音訊切成以停頓為界的語句"""

    def __init__(self, silence_sec: float = 1.5, max_chunk_sec: float = 10.0,
                 vad_fn: Optional[VadFn] = None,
                 preroll_sec: float = 0.3, tail_pad_sec: float = 0.2):
        # 最後一道防線（設定 API 與 config 已檢查範圍）：強行截斷必須明顯大於
        # _split_point 的最短片段 1 秒，否則切點 = 起點、poll() 無窮迴圈
        if not math.isfinite(silence_sec) or silence_sec <= 0:
            silence_sec = 1.5
        if not math.isfinite(max_chunk_sec):
            max_chunk_sec = 10.0
        max_chunk_sec = max(max_chunk_sec, MIN_MAX_CHUNK_SEC)
        self.silence = int(silence_sec * RATE)
        self.max_len = int(max_chunk_sec * RATE)
        self.preroll = int(preroll_sec * RATE)
        self.tail_pad = int(tail_pad_sec * RATE)
        self.min_eval = int(0.3 * RATE)
        self._vad = vad_fn or silero_vad
        self._buf = np.zeros(0, dtype=np.float32)
        self._speech_start: Optional[int] = None   # 緩衝區內尚未送出的人聲起點（上次 poll 的結果）

    @property
    def buffered_sec(self) -> float:
        return len(self._buf) / RATE

    @property
    def pending_speech_ago(self) -> Optional[float]:
        """尚未送出的人聲從幾秒前開始；沒有則為 None（依上次 poll 的偵測結果）"""
        if self._speech_start is None:
            return None
        return (len(self._buf) - self._speech_start) / RATE

    def pending_audio(self) -> Optional[Tuple[np.ndarray, float]]:
        """還在說、尚未送出的這一句：(audio, start_ago_sec)；沒有則 None

        供「邊說邊出字」的暫定文字使用。poll() 遇到未說完的語句時已把緩衝區開頭
        裁到這句的起點（含 preroll），所以整個緩衝區就是這一句。
        """
        if self._speech_start is None:
            return None
        return self._buf.copy(), len(self._buf) / RATE

    def reset(self):
        self._buf = np.zeros(0, dtype=np.float32)
        self._speech_start = None

    def feed(self, audio: np.ndarray):
        if len(audio):
            self._buf = np.concatenate([self._buf, audio.astype(np.float32, copy=False)])

    def poll(self) -> List[Tuple[np.ndarray, float]]:
        """回傳已完成的語句：[(audio, start_ago_sec)]

        start_ago_sec：這句開頭距離目前緩衝區結尾（≈ 現在）幾秒，供換算會議時間戳記。
        """
        out = []
        self._speech_start = None
        while len(self._buf) >= self.min_eval:
            segs = self._vad(self._buf)
            n = len(self._buf)
            if not segs:
                # 沒有人聲：只留最後一小段，當下一句的開頭（避免切掉第一個字）
                self._buf = self._buf[-self.preroll:].copy()
                break
            start = max(0, segs[0][0] - self.preroll)
            last_end = segs[-1][1]
            if n - last_end >= self.silence:
                # 說完並停頓夠久 → 送出這句
                end = min(n, last_end + self.tail_pad)
                out.append(self._emit(start, end))
                continue
            if n - start >= self.max_len:
                # 連續說話太久 → 在換氣空檔切開
                cut, mid_speech = self._split_point(segs, start)
                out.append(self._emit(start, cut, forced=mid_speech))
                continue
            if start > 0:
                # 人聲之前的靜音不必保留
                self._buf = self._buf[start:].copy()
            self._speech_start = segs[0][0] - start
            break
        return out

    def finish(self) -> List[Tuple[np.ndarray, float]]:
        """停止 / 暫停：送出緩衝區內剩下的語音（不必等停頓）"""
        out = self.poll()
        if len(self._buf):
            segs = self._vad(self._buf)
            if segs:
                start = max(0, segs[0][0] - self.preroll)
                out.append(self._emit(start, len(self._buf)))
        self.reset()
        return out

    # ── 內部 ──────────────────────────

    def _emit(self, start: int, end: int, forced: bool = False) -> Chunk:
        n = len(self._buf)
        chunk = self._buf[start:end].copy()
        self._buf = self._buf[end:].copy()
        return Chunk(chunk, (n - start) / RATE, forced)

    def _split_point(self, segs: List[Tuple[int, int]], start: int) -> Tuple[int, bool]:
        """在 [start, start + max_len] 內找切點：優先選最後一個換氣空檔的中點，
        找不到（一口氣沒停）就選最後 2 秒內能量最低的位置。

        回傳 (切點, 是否切在說話中途)：已經說完只是停頓不夠久時切在說話結束處，不算中途。
        """
        limit = start + self.max_len
        min_cut = start + RATE  # 至少 1 秒，避免切出太短的片段
        last_end = segs[-1][1]
        if min_cut <= last_end and last_end + self.tail_pad <= limit:
            # 已經說完、只是停頓還不夠久 → 在說話結束處切
            return last_end + self.tail_pad, False
        for (_, e1), (s2, _) in reversed(list(zip(segs, segs[1:]))):
            mid = (e1 + s2) // 2
            if min_cut <= mid <= limit:
                return mid, True
        lo = max(min_cut, limit - 2 * RATE)
        win = int(0.03 * RATE)
        region = self._buf[lo:limit]
        if len(region) <= win:
            return limit, True
        energy = np.convolve(region ** 2, np.ones(win, dtype=np.float32), mode="valid")
        return lo + int(np.argmin(energy)) + win // 2, True
