"""
MeetingOS Local Audio Capture — 雙軌錄音模組
Track 1: 麥克風（你自己）
Track 2: 系統音訊 WASAPI Loopback（其他人）

用法：
    capture = LocalAudioCapture(on_chunk=callback)
    devices = capture.list_devices()
    capture.start(mic_index=1, loopback_index=3, my_name="陳大明")
    ...
    capture.stop()
"""

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
from backend.config import load_settings
from backend.core import echo_filter
from backend.core.segmenter import SpeechSegmenter, convertible_bytes, to_16k_mono

logger = logging.getLogger("meetingos.local_audio")

try:
    import pyaudiowpatch as pyaudio
except ImportError:
    # 非 Windows 環境（如 CI ubuntu runner）裝不了 PyAudioWPatch。
    # 延後到實際列裝置 / 開始收音時才報錯，讓 app 其餘功能可以載入。
    pyaudio = None


def _require_pyaudio():
    if pyaudio is None:
        raise ImportError("請安裝 PyAudioWPatch（僅支援 Windows）: pip install PyAudioWPatch")


@dataclass
class AudioDevice:
    """音訊裝置資訊"""
    index: int
    name: str
    channels: int
    sample_rate: int
    is_input: bool        # 麥克風
    is_loopback: bool     # WASAPI Loopback
    host_api: str


class LocalAudioCapture:
    """
    本機雙軌音訊擷取。
    
    - mic track:      麥克風輸入 → speaker = "你的名字"
    - loopback track: 系統音訊  → speaker = "系統音訊"
    """

    TARGET_RATE = 16000       # Whisper 需要 16kHz
    CHUNK_FRAMES = 1024       # 每次讀取的 frames
    POLL_INTERVAL_SEC = 0.01  # 資料不足一個 chunk 時的輪詢間隔
    SEGMENT_INTERVAL_SEC = 0.2  # 切段判斷（人聲偵測）的執行間隔
    IDLE_GAP_SEC = 0.3          # 超過這麼久沒收到資料 → 視為靜音並補上（見 _pad_idle）
    # 麥克風語句等待同時段系統音訊語句先送出的上限 = 強行截斷秒數 + 這個秒數（見 _release_held_mic）。
    # 原本固定 3 秒：對方連續說話超過 3 秒沒停頓時（座談、簡報很常見），系統那句還沒切出來，
    # 麥克風收到的回音就先送出、沒有文字可比對 → 被記成「我」說的（網路影片模擬 20 段漏網中 8 段）。
    # 系統那句最晚在強行截斷時送出，所以等到那時一定比對得到。代價：與對方同時說話時，你的話最多晚約 17 秒出現。
    MIC_HOLD_EXTRA_SEC = 2.0
    # 轉錄前以音量起伏判斷喇叭回音的門檻（echo_filter.acoustic_echo_score）；None = 不使用
    ACOUSTIC_ECHO_SCORE: Optional[float] = echo_filter.ACOUSTIC_ECHO_SCORE
    SYSTEM_HISTORY_SEC = 60.0   # 保留最近多久的系統音訊（比對回音用；需大於暫緩上限 + 一句的長度）
    PARTIAL_INTERVAL_SEC = 1.0  # 還在說話時，每隔多久送出一次暫定片段（邊說邊出字）
    PARTIAL_MIN_SEC = 1.0       # 這句至少說了多久才送暫定片段（太短辨識不出內容）

    def __init__(self, on_chunk: Optional[Callable] = None,
                 on_partial: Optional[Callable] = None,
                 on_device_error: Optional[Callable] = None,
                 on_audio: Optional[Callable] = None):
        """
        on_chunk(track: str, audio: np.ndarray, speaker_name: str, start_ago: float, forced: bool)
          track: "mic" 或 "system"
          audio: float32 numpy array, 16kHz mono（一句話，以停頓為界）
          speaker_name: 說話者名稱
          start_ago: 這句開頭距離現在幾秒（換算會議時間戳記用）
          forced: 連續說話超過強行截斷秒數而切開（這句還沒說完，轉錄後不加句號）
        on_partial(track, audio, speaker_name, start_ago)：參數同上，audio 是還沒說完的
          這一句（到目前為止）。只用來顯示暫定文字，這句說完後仍會以 on_chunk 送出。
        on_device_error(track)：錄音中這一軌的裝置讀取失敗（拔除、停用、驅動錯誤），
          讀取執行緒已結束。原本只寫 log，畫面仍顯示錄音中、實際已收不到聲音。
        on_audio(track, audio)：送給切句器的每一段 16 kHz 聲音（含系統安靜時補的靜音、不含暫停期間），
          時間軸與逐字稿相同；用來存會議的錄音檔（services/media.py）
        """
        self.on_chunk = on_chunk
        self.on_audio = on_audio
        self.on_partial = on_partial
        self.on_device_error = on_device_error
        self._last_partial = {"mic": 0.0, "system": 0.0}   # 受 _seg_lock 保護
        settings = load_settings()
        self.silence_threshold = settings.silence_threshold_sec
        self.max_chunk_sec = settings.max_chunk_duration_sec
        
        self._pa: Optional[pyaudio.PyAudio] = None
        self._mic_stream = None
        self._loopback_stream = None
        self._running = False
        self._mic_thread: Optional[threading.Thread] = None
        self._loopback_thread: Optional[threading.Thread] = None
        self._flush_thread: Optional[threading.Thread] = None

        # 錄音狀態
        self._my_name = "我"
        # 讀取執行緒寫入的原始 PCM（受 _lock 保護）；切段執行緒定期取走、換算、交給 segmenter
        self._mic_buffer = bytearray()
        self._loopback_buffer = bytearray()
        self._lock = threading.Lock()
        self._paused = False  # 受 _lock 保護
        # 切段狀態（受 _seg_lock 保護）。鎖的順序一律 _seg_lock → _lock
        self._seg_lock = threading.Lock()
        self._segmenters: dict[str, SpeechSegmenter] = {}
        # 各軌最後收到資料的時間（受 _lock 保護）、已補靜音到哪個時間點（受 _seg_lock 保護）
        self._last_data = {"mic": 0.0, "system": 0.0}
        self._padded_until = {"mic": 0.0, "system": 0.0}
        # 暫緩送出的麥克風語句：[(audio, start_ago, 暫緩的時間)]（受 _seg_lock 保護）
        self._held_mic: list = []
        # 最近的系統音訊（16 kHz，結尾 = 現在；與系統音訊 segmenter 的時間軸相同，受 _seg_lock 保護）
        self._system_history = np.zeros(0, dtype=np.float32)

        # 裝置資訊（start 後填入）
        self._mic_rate = 16000
        self._mic_channels = 1
        self._loopback_rate = 48000
        self._loopback_channels = 2

    def list_devices(self) -> list[AudioDevice]:
        """列出所有可用音訊裝置"""
        _require_pyaudio()
        pa = pyaudio.PyAudio()
        devices = []
        
        try:
            for i in range(pa.get_device_count()):
                try:
                    info = pa.get_device_info_by_index(i)
                except Exception:
                    continue

                host_api = pa.get_host_api_info_by_index(
                    info.get("hostApi", 0)
                ).get("name", "")

                is_loopback = info.get("isLoopbackDevice", False)
                is_input = info.get("maxInputChannels", 0) > 0

                if not is_input and not is_loopback:
                    continue

                devices.append(AudioDevice(
                    index=i,
                    name=info.get("name", f"Device {i}"),
                    channels=int(info.get("maxInputChannels", 0)),
                    sample_rate=int(info.get("defaultSampleRate", 44100)),
                    is_input=is_input and not is_loopback,
                    is_loopback=is_loopback,
                    host_api=host_api,
                ))
        finally:
            pa.terminate()

        return devices

    def get_default_devices(self) -> dict:
        """取得建議的預設裝置（麥克風 + WASAPI Loopback）

        優先使用 Windows 目前的「預設錄音裝置」與「預設播放裝置的 loopback」，
        取不到時才退回清單中第一個符合條件的裝置（清單第一個常是虛擬裝置或螢幕音訊）。
        """
        devices = self.list_devices()
        by_index = {d.index: d for d in devices}

        mic = None
        loopback = None

        try:
            pa = pyaudio.PyAudio()
            try:
                wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
                cand = by_index.get(wasapi.get("defaultInputDevice", -1))
                if cand and cand.is_input:
                    mic = cand
                cand = by_index.get(pa.get_default_wasapi_loopback().get("index", -1))
                if cand and cand.is_loopback:
                    loopback = cand
            finally:
                pa.terminate()
        except Exception as e:
            logger.warning(f"Failed to query Windows default audio devices: {e}")

        if mic and loopback:
            return {"mic": mic, "loopback": loopback}

        # 找 WASAPI 麥克風
        if not mic:
            for d in devices:
                if d.is_input and "WASAPI" in d.host_api and not d.is_loopback:
                    mic = d
                    break

        # 沒有 WASAPI 麥克風就找任何麥克風
        if not mic:
            for d in devices:
                if d.is_input and not d.is_loopback:
                    mic = d
                    break

        # 找 WASAPI Loopback
        if not loopback:
            for d in devices:
                if d.is_loopback:
                    loopback = d
                    break

        return {"mic": mic, "loopback": loopback}

    def start(self, mic_index: Optional[int] = None,
              loopback_index: Optional[int] = None,
              my_name: str = "我") -> dict:
        """開始雙軌錄音

        Returns: {"mic": 裝置名稱或 None, "loopback": 裝置名稱或 None}
                 None 代表該軌沒有成功開啟。
        """
        if self._running:
            logger.warning("Already recording.")
            return {"mic": None, "loopback": None}

        self._my_name = my_name
        _require_pyaudio()

        # 驗證指定的裝置 index：裝置 index 會因插拔 / 重開機而改變，
        # 設定檔裡的舊 index 可能已不存在或指到別的裝置 → 改用自動選擇
        devices = {d.index: d for d in self.list_devices()}
        if mic_index is not None:
            d = devices.get(mic_index)
            if not d or not d.is_input:
                logger.warning(f"Mic device index {mic_index} is not a valid input device now; using auto-select.")
                mic_index = None
        if loopback_index is not None:
            d = devices.get(loopback_index)
            if not d or not d.is_loopback:
                logger.warning(f"Loopback device index {loopback_index} is not a valid loopback device now; using auto-select.")
                loopback_index = None

        self._pa = pyaudio.PyAudio()
        self._running = True
        self._paused = False
        self._mic_buffer = bytearray()
        self._loopback_buffer = bytearray()
        self._segmenters = {
            track: SpeechSegmenter(self.silence_threshold, self.max_chunk_sec)
            for track in ("mic", "system")
        }
        self._held_mic = []
        self._system_history = np.zeros(0, dtype=np.float32)
        self._reset_idle_clock()
        opened = {"mic": None, "loopback": None}

        # 自動選裝置
        if mic_index is None or loopback_index is None:
            defaults = self.get_default_devices()
            if mic_index is None and defaults["mic"]:
                mic_index = defaults["mic"].index
            if loopback_index is None and defaults["loopback"]:
                loopback_index = defaults["loopback"].index

        # 開麥克風
        if mic_index is not None:
            try:
                mic_info = self._pa.get_device_info_by_index(mic_index)
                self._mic_rate = int(mic_info["defaultSampleRate"])
                self._mic_channels = min(int(mic_info["maxInputChannels"]), 2)

                self._mic_stream = self._pa.open(
                    format=pyaudio.paInt16,
                    channels=self._mic_channels,
                    rate=self._mic_rate,
                    input=True,
                    input_device_index=mic_index,
                    frames_per_buffer=self.CHUNK_FRAMES,
                )
                self._mic_thread = threading.Thread(
                    target=self._read_mic, daemon=True
                )
                self._mic_thread.start()
                logger.info(f"Mic started: {mic_info['name']} "
                           f"({self._mic_rate}Hz, {self._mic_channels}ch)")
                opened["mic"] = mic_info["name"]
            except Exception as e:
                logger.error(f"Failed to open mic: {e}")

        # 開系統音訊 (WASAPI Loopback)
        if loopback_index is not None:
            try:
                lb_info = self._pa.get_device_info_by_index(loopback_index)
                self._loopback_rate = int(lb_info["defaultSampleRate"])
                self._loopback_channels = int(lb_info["maxInputChannels"])

                self._loopback_stream = self._pa.open(
                    format=pyaudio.paInt16,
                    channels=self._loopback_channels,
                    rate=self._loopback_rate,
                    input=True,
                    input_device_index=loopback_index,
                    frames_per_buffer=self.CHUNK_FRAMES,
                )
                self._loopback_thread = threading.Thread(
                    target=self._read_loopback, daemon=True
                )
                self._loopback_thread.start()
                logger.info(f"Loopback started: {lb_info['name']} "
                           f"({self._loopback_rate}Hz, {self._loopback_channels}ch)")
                opened["loopback"] = lb_info["name"]
            except Exception as e:
                logger.error(f"Failed to open loopback: {e}")

        # 切段 thread（人聲偵測 → 停頓即送出一句）
        self._flush_thread = threading.Thread(
            target=self._segment_loop, daemon=True
        )
        self._flush_thread.start()

        logger.info(f"Local audio capture started. Speaker: {my_name}")
        return opened

    def stop(self):
        """停止錄音"""
        self._running = False

        # 先等讀取 / 停頓偵測執行緒結束，才能關閉 stream：
        # 在其他執行緒仍處於 stream.read() 時呼叫 close() 會造成原生層
        # access violation，整個程序直接崩潰（exit code 139）。
        for t in (self._mic_thread, self._loopback_thread, self._flush_thread):
            if t and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)
                if t.is_alive():
                    logger.warning(f"Audio thread {t.name} did not exit within 2s.")

        # 送出剩餘的語音（最後一句不必等停頓）
        self._finish_all()

        # 關閉 streams
        if self._mic_stream:
            try:
                self._mic_stream.stop_stream()
                self._mic_stream.close()
            except Exception:
                pass
            self._mic_stream = None

        if self._loopback_stream:
            try:
                self._loopback_stream.stop_stream()
                self._loopback_stream.close()
            except Exception:
                pass
            self._loopback_stream = None

        if self._pa:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None

        logger.info("Local audio capture stopped.")

    def pause(self):
        """暫停收音：暫停前已收到的內容先送出轉錄，之後的聲音一律丟棄"""
        with self._lock:
            if self._paused:
                return
            self._paused = True
        self._finish_all()
        logger.info("Local audio capture paused.")

    def resume(self):
        """繼續收音"""
        with self._seg_lock, self._lock:
            if not self._paused:
                return
            self._paused = False
            self._mic_buffer = bytearray()
            self._loopback_buffer = bytearray()
            for seg in self._segmenters.values():
                seg.reset()
            self._held_mic = []
            self._system_history = np.zeros(0, dtype=np.float32)   # 暫停期間的時間不連續
            self._reset_idle_clock()
        logger.info("Local audio capture resumed.")

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def is_running(self) -> bool:
        return self._running

    # ── 內部讀取迴圈 ────────────────────

    def _read_mic(self):
        """麥克風讀取迴圈"""
        logger.info("Mic read thread started.")
        frame_count = 0
        while self._running and self._mic_stream:
            try:
                # 先確認資料足夠才 read，避免 read() 長時間阻塞導致 stop() 無法等到執行緒結束
                if self._mic_stream.get_read_available() < self.CHUNK_FRAMES:
                    time.sleep(self.POLL_INTERVAL_SEC)
                    continue
                data = self._mic_stream.read(
                    self.CHUNK_FRAMES, exception_on_overflow=False
                )
                frame_count += 1
                if frame_count % 500 == 0:
                    logger.debug(f"Mic: {frame_count} frames, buf={len(self._mic_buffer)} bytes")
                with self._lock:
                    if self._paused:
                        continue  # 暫停中：照常從裝置讀出（避免舊聲音積在裝置緩衝區），但直接丟棄
                    self._mic_buffer.extend(data)
                    self._last_data["mic"] = time.time()
            except Exception as e:
                if self._running:
                    logger.warning(f"Mic read error: {e}")
                    self._report_device_error("mic")
                break
        logger.info("Mic read thread ended.")

    def _read_loopback(self):
        """系統音訊讀取迴圈"""
        logger.info("Loopback read thread started.")
        frame_count = 0
        while self._running and self._loopback_stream:
            try:
                # WASAPI loopback 在系統沒有播放聲音時不會產生資料，read() 會無限期阻塞；
                # 先確認資料足夠才 read，stop() 才能在短時間內等到執行緒結束
                if self._loopback_stream.get_read_available() < self.CHUNK_FRAMES:
                    time.sleep(self.POLL_INTERVAL_SEC)
                    continue
                data = self._loopback_stream.read(
                    self.CHUNK_FRAMES, exception_on_overflow=False
                )
                frame_count += 1
                if frame_count % 500 == 0:
                    logger.debug(f"Loopback: {frame_count} frames, buf={len(self._loopback_buffer)} bytes")
                with self._lock:
                    if self._paused:
                        continue  # 暫停中：照常從裝置讀出，但直接丟棄
                    self._loopback_buffer.extend(data)
                    self._last_data["system"] = time.time()
            except Exception as e:
                if self._running:
                    logger.warning(f"Loopback read error: {e}")
                    self._report_device_error("system")
                break
        logger.info("Loopback read thread ended.")

    def _report_device_error(self, track: str):
        if self.on_device_error:
            try:
                self.on_device_error(track)
            except Exception as e:
                logger.error(f"Device error callback failed: {e}")

    def _segment_loop(self):
        """定期把新收到的音訊交給 segmenter；偵測到「說完並停頓」就送出一句"""
        warned = set()
        while self._running:
            self._segment_tick(warned)
            time.sleep(self.SEGMENT_INTERVAL_SEC)

    def _segment_tick(self, warned: set):
        with self._seg_lock:
            # 系統音訊先處理：同時說完的兩句，系統那句先進入轉錄佇列（喇叭回音比對需要）
            for track in ("system", "mic"):
                try:
                    self._feed(track)
                    self._pad_idle(track)
                    for chunk in self._segmenters[track].poll():
                        audio, ago = chunk
                        forced = getattr(chunk, "forced", False)
                        if track == "mic":
                            self._held_mic.append((audio, ago, time.time(), forced))
                        else:
                            self._emit(track, audio, ago, forced)
                except Exception as e:
                    # 丟掉這一軌的緩衝，避免持續出錯時無限累積；同一軌只警告一次
                    self._segmenters[track].reset()
                    if track not in warned:
                        warned.add(track)
                        logger.warning(f"Segmenter error ({track}): {e}")
            self._release_held_mic()
            self._emit_partials()

    def _emit_partials(self):
        """還在說話的軌道，每 PARTIAL_INTERVAL_SEC 秒送出一次到目前為止的這一句
        （呼叫端須持有 _seg_lock）"""
        if not self.on_partial:
            return
        now = time.time()
        system = self._segmenters.get("system")
        for track in ("system", "mic"):
            seg = self._segmenters.get(track)
            if seg is None or now - self._last_partial[track] < self.PARTIAL_INTERVAL_SEC:
                continue
            pending = seg.pending_audio()
            if pending is None or pending[1] < self.PARTIAL_MIN_SEC:
                continue
            if track == "mic" and system is not None and system.pending_speech_ago is not None:
                # 對方正在說：麥克風收到的可能只是喇叭回音。暫定文字無法做回音比對
                # （對方那句還沒轉錄），先不顯示；說完後的正式文字仍會經過回音過濾
                continue
            self._last_partial[track] = now
            audio, ago = pending
            speaker = self._my_name if track == "mic" else "系統音訊"
            try:
                self.on_partial(track, audio, speaker, ago)
            except Exception as e:
                logger.warning(f"Partial callback error ({track}): {e}")

    def _release_held_mic(self, force: bool = False):
        """送出不必再等待的麥克風語句（呼叫端須持有 _seg_lock）

        用喇叭開會時，麥克風會收到系統音訊的回音；轉錄端以「同時段系統音訊的文字」
        判斷回音（echo_filter.py），所以系統那句必須先送出。兩軌的切點不一定在
        同一次檢查中出現：系統音訊在麥克風這句結束前就已開始、但還沒送出的語音，
        先等它送出（最多「強行截斷秒數 + MIC_HOLD_EXTRA_SEC」秒：系統那句最晚在強行截斷時送出）。
        """
        now = time.time()
        system = self._segmenters.get("system")
        pending = system.pending_speech_ago if system else None
        hold_max = self._mic_hold_max_sec()
        keep = []
        for i, (audio, ago, held_at, forced) in enumerate(self._held_mic):
            waited = now - held_at
            ago_now = ago + waited
            end_ago = ago_now - len(audio) / self.TARGET_RATE
            # 系統音訊沒送出的語音與這句重疊的秒數。文字比對要求這句至少一半的時間與系統音訊重疊
            # （EchoFilter.MIN_OVERLAP），重疊太少時等了也判斷不出回音：輪流說話（你說完對方馬上接話）
            # 不必等對方那句說完。音量起伏的比對用的是原始聲音，不需要等
            overlap = min(pending, ago_now) - end_ago if pending is not None else 0.0
            if (not force and waited < hold_max
                    and overlap >= echo_filter.EchoFilter.MIN_OVERLAP * len(audio) / self.TARGET_RATE):
                keep = self._held_mic[i:]      # 依序送出：後面的語句也一起等
                break
            self._emit("mic", audio, ago_now, forced)
        self._held_mic = keep

    def _reset_idle_clock(self):
        now = time.time()
        for track in ("mic", "system"):
            self._last_data[track] = now
            self._padded_until[track] = now

    def _pad_idle(self, track: str):
        """沒有資料進來的期間補上等長的靜音（呼叫端須持有 _seg_lock）

        系統完全安靜時，WASAPI loopback 不會送出任何資料（而不是送出無聲資料）。
        segmenter 以「說完後的靜音長度」判斷一句結束；沒有資料就永遠等不到靜音，
        句子會卡到下一句或停止錄音才送出（時間戳記也跟著錯）。補上靜音後，
        segmenter 的時間軸與實際時間一致。
        """
        stream = self._mic_stream if track == "mic" else self._loopback_stream
        if stream is None:
            return
        with self._lock:
            if self._paused:
                return
            last = self._last_data[track]
        now = time.time()
        if now - last < self.IDLE_GAP_SEC:
            return
        since = max(last, self._padded_until[track])
        n = int((now - since) * self.TARGET_RATE)
        if n > 0:
            silence = np.zeros(n, dtype=np.float32)
            self._segmenters[track].feed(silence)
            self._keep_audio(track, silence)
            self._padded_until[track] = now
            if track == "system":
                self._remember_system(silence)

    def _take_raw(self, track: str) -> bytes:
        """取走可完整換算的原始 PCM（呼叫端須持有 _seg_lock）"""
        with self._lock:
            if track == "mic":
                buf, rate, ch = self._mic_buffer, self._mic_rate, self._mic_channels
            else:
                buf, rate, ch = self._loopback_buffer, self._loopback_rate, self._loopback_channels
            n = convertible_bytes(len(buf), rate, ch)
            raw = bytes(buf[:n])
            del buf[:n]
            return raw

    def _feed(self, track: str):
        raw = self._take_raw(track)
        if not raw:
            return
        if track == "mic":
            audio = to_16k_mono(raw, self._mic_rate, self._mic_channels)
        else:
            audio = to_16k_mono(raw, self._loopback_rate, self._loopback_channels)
            self._remember_system(audio)
        self._segmenters[track].feed(audio)
        self._keep_audio(track, audio)

    def _keep_audio(self, track: str, audio: np.ndarray):
        if self.on_audio is None:
            return
        try:
            self.on_audio(track, audio)
        except Exception as e:
            logger.warning(f"Audio keep callback error ({track}): {type(e).__name__}")

    def _finish_all(self):
        """停止 / 暫停：把兩軌緩衝中剩下的語音送出（系統音訊先，見 _release_held_mic）"""
        with self._seg_lock:
            for track in ("system", "mic"):
                seg = self._segmenters.get(track)
                if seg is None:
                    continue
                try:
                    self._feed(track)
                    finished = seg.finish()
                except Exception as e:
                    logger.warning(f"Segmenter finish error ({track}): {e}")
                    finished = []
                if track == "mic":
                    self._release_held_mic(force=True)
                # 停止 / 暫停時 finish() 內的 poll() 也可能切出「強行截斷」的半句：保留標記
                for chunk in finished:
                    audio, ago = chunk
                    self._emit(track, audio, ago, getattr(chunk, "forced", False))

    def _mic_hold_max_sec(self) -> float:
        system = self._segmenters.get("system")
        max_chunk = system.max_len / self.TARGET_RATE if system else self.max_chunk_sec
        return max_chunk + self.MIC_HOLD_EXTRA_SEC

    def _remember_system(self, audio: np.ndarray):
        """記下系統音訊（呼叫端須持有 _seg_lock）"""
        keep = int(self.SYSTEM_HISTORY_SEC * self.TARGET_RATE)
        self._system_history = np.concatenate([self._system_history, audio])[-keep:]

    def _acoustic_echo_score(self, audio: np.ndarray, start_ago: float) -> Optional[float]:
        """麥克風這句與同時段系統音訊的音量起伏相關係數（呼叫端須持有 _seg_lock）"""
        hist = self._system_history
        start = len(hist) - int(round(start_ago * self.TARGET_RATE))   # 這句開頭在歷史中的位置
        if start < 0 or start >= len(hist):
            return None
        lead = min(int(0.5 * self.TARGET_RATE), start)
        end = min(len(hist), start + len(audio) + int(0.5 * self.TARGET_RATE))
        return echo_filter.acoustic_echo_score(audio, hist[start - lead:end], lead)

    def _emit(self, track: str, audio: np.ndarray, start_ago: float, forced: bool = False):
        if track == "mic" and self.ACOUSTIC_ECHO_SCORE is not None:
            score = self._acoustic_echo_score(audio, start_ago)
            if score is not None and score >= self.ACOUSTIC_ECHO_SCORE:
                logger.info(f"[mic] Speaker echo dropped before transcription: "
                            f"{len(audio) / self.TARGET_RATE:.1f}s, sound match {score:.2f}")
                return
        speaker = self._my_name if track == "mic" else "系統音訊"
        rms = float(np.sqrt(np.mean(audio ** 2))) if len(audio) else 0.0
        logger.info(f"[{track}] Flushing chunk: {len(audio) / self.TARGET_RATE:.1f}s, "
                    f"rms={rms:.4f}, speaker={speaker}")
        if self.on_chunk:
            self.on_chunk(track, audio, speaker, start_ago, forced)
