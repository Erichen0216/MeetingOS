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
from backend.core.stt_quality_guard import STTQualityGuard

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
    SILENCE_THRESHOLD = 1.5   # 停頓幾秒算一句話結束
    MAX_CHUNK_SEC = 10.0      # 最大累積時間
    # 靜音閾值（RMS 低於此值視為靜音）；與轉錄端的靜音過濾共用同一個值
    SILENCE_RMS = STTQualityGuard.MIN_INPUT_ENERGY

    def __init__(self, on_chunk: Optional[Callable] = None):
        """
        on_chunk(track: str, audio: np.ndarray, speaker_name: str)
          track: "mic" 或 "system"
          audio: float32 numpy array, 16kHz mono
          speaker_name: 說話者名稱
        """
        self.on_chunk = on_chunk
        settings = load_settings()
        self.silence_threshold = settings.silence_threshold_sec
        self.max_chunk_sec = settings.max_chunk_duration_sec
        self.overlap_sec = 1.0  # 重疊 1.0 秒
        
        self._pa: Optional[pyaudio.PyAudio] = None
        self._mic_stream = None
        self._loopback_stream = None
        self._running = False
        self._mic_thread: Optional[threading.Thread] = None
        self._loopback_thread: Optional[threading.Thread] = None
        self._flush_thread: Optional[threading.Thread] = None

        # 錄音狀態
        self._my_name = "我"
        self._mic_buffer = bytearray()
        self._loopback_buffer = bytearray()
        self._mic_last_time = time.time()
        self._loopback_last_time = time.time()
        self._lock = threading.Lock()
        self._paused = False  # 受 _lock 保護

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

        # 停頓偵測 thread
        self._flush_thread = threading.Thread(
            target=self._watch_silence, daemon=True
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

        # Flush 剩餘 buffer
        with self._lock:
            self._flush("mic")
            self._flush("system")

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
            self._flush("mic")
            self._flush("system")
        logger.info("Local audio capture paused.")

    def resume(self):
        """繼續收音"""
        with self._lock:
            if not self._paused:
                return
            self._paused = False
            self._mic_buffer = bytearray()
            self._loopback_buffer = bytearray()
            self._mic_last_time = self._loopback_last_time = time.time()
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
                    self._mic_last_time = time.time()

                    # 檢查最大切片長度，強制切片並保留 overlap
                    max_bytes = int(self._mic_rate * self._mic_channels * 2 
                                    * self.max_chunk_sec)
                    if len(self._mic_buffer) >= max_bytes:
                        keep = int(self._mic_rate * self._mic_channels * 2 * self.overlap_sec)
                        self._flush("mic", keep_bytes=keep)
            except Exception as e:
                if self._running:
                    logger.warning(f"Mic read error: {e}")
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
                    self._loopback_last_time = time.time()

                    max_bytes = int(self._loopback_rate * 2
                                    * self._loopback_channels
                                    * self.max_chunk_sec)
                    if len(self._loopback_buffer) >= max_bytes:
                        keep = int(self._loopback_rate * self._loopback_channels * 2 * self.overlap_sec)
                        self._flush("system", keep_bytes=keep)
            except Exception as e:
                if self._running:
                    logger.warning(f"Loopback read error: {e}")
                break
        logger.info("Loopback read thread ended.")

    def _watch_silence(self):
        """如果超過 silence_threshold 沒聲音就 flush，不留 overlap"""
        while self._running:
            now = time.time()
            with self._lock:
                if (len(self._mic_buffer) > 0 and 
                        now - self._mic_last_time > self.silence_threshold):
                    self._flush("mic", keep_bytes=0)

                if (len(self._loopback_buffer) > 0 and 
                        now - self._loopback_last_time > self.silence_threshold):
                    self._flush("system", keep_bytes=0)
            time.sleep(0.1)

    def _flush(self, track: str, keep_bytes: int = 0):
        """將 buffer 轉成 16kHz mono float32 觸發 callback。如果 keep_bytes > 0 則保留尾段做 overlap"""
        if track == "mic":
            raw = bytes(self._mic_buffer)
            if keep_bytes > 0 and len(self._mic_buffer) > keep_bytes:
                self._mic_buffer = bytearray(self._mic_buffer[-keep_bytes:])
            else:
                self._mic_buffer = bytearray()
            rate = self._mic_rate
            channels = self._mic_channels
            speaker = self._my_name
        elif track == "system":
            raw = bytes(self._loopback_buffer)
            if keep_bytes > 0 and len(self._loopback_buffer) > keep_bytes:
                self._loopback_buffer = bytearray(self._loopback_buffer[-keep_bytes:])
            else:
                self._loopback_buffer = bytearray()
            rate = self._loopback_rate
            channels = self._loopback_channels
            speaker = "系統音訊"
        else:
            return

        if len(raw) < 100:
            return

        # int16 → float32
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

        # stereo → mono
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)

        # 降採樣到 16kHz（block-average decimation，避免 aliasing）
        if rate != self.TARGET_RATE:
            factor = int(round(rate / self.TARGET_RATE))
            if factor > 1:
                # 截斷到 factor 的整數倍，然後做 block 平均
                trim = len(audio) - len(audio) % factor
                audio = audio[:trim].reshape(-1, factor).mean(axis=1)

        # 靜音過濾
        rms = np.sqrt(np.mean(audio ** 2))
        if rms < self.SILENCE_RMS:
            logger.debug(f"[{track}] Silence skipped (rms={rms:.6f})")
            return

        duration = len(audio) / self.TARGET_RATE
        logger.info(f"[{track}] Flushing chunk: {duration:.1f}s, rms={rms:.4f}, speaker={speaker}")

        if self.on_chunk:
            self.on_chunk(track, audio, speaker)
