"""
語句切段測試（backend/core/segmenter.py）

以能量門檻的假 VAD 取代 Silero，結果可預期；不需要麥克風或模型檔。
"""

import asyncio

import numpy as np
import pytest

from backend.core.segmenter import RATE, SpeechSegmenter, convertible_bytes, to_16k_mono

SPEECH_AMP = 0.3


def fake_vad(audio, frame=160, min_gap=0.2):
    """|振幅| > 0.05 的 10ms frame 視為人聲；間隔短於 min_gap 秒的區段合併"""
    n = len(audio) // frame
    if n == 0:
        return []
    active = np.abs(audio[: n * frame]).reshape(n, frame).max(axis=1) > 0.05
    segs, start = [], None
    for i, a in enumerate(active):
        if a and start is None:
            start = i
        elif not a and start is not None:
            segs.append([start * frame, i * frame]); start = None
    if start is not None:
        segs.append([start * frame, n * frame])
    merged = []
    for s, e in segs:
        if merged and s - merged[-1][1] < min_gap * RATE:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    return [tuple(x) for x in merged]


def speech(sec):
    t = np.arange(int(sec * RATE)) / RATE
    return (SPEECH_AMP * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def silence(sec, noise=0.004):
    """沒有人說話時麥克風 / 系統音訊仍持續送出的低雜訊"""
    rng = np.random.default_rng(int(sec * 1000))
    return rng.normal(0, noise, int(sec * RATE)).astype(np.float32)


def feed_in_pieces(seg, audio, piece_sec=0.2):
    """模擬切段執行緒每 0.2 秒送入一次並檢查"""
    out, step = [], int(piece_sec * RATE)
    for i in range(0, len(audio), step):
        seg.feed(audio[i:i + step])
        out += seg.poll()
    return out


def make(silence_sec=1.5, max_chunk_sec=10.0):
    return SpeechSegmenter(silence_sec, max_chunk_sec, vad_fn=fake_vad)


# ── 停頓切段 ──────────────────────────

def test_continuous_background_noise_never_flushes_and_stays_small():
    """舊版問題：資料一直進來 → 永遠等不到「停頓」，只能每 10 秒硬切"""
    seg = make()
    out = feed_in_pieces(seg, silence(30))
    assert out == []
    assert seg.buffered_sec <= 0.5                        # 沒有人聲的音訊不會一直累積


def test_sentence_is_sent_after_pause_even_with_continuous_data():
    seg = make()
    out = feed_in_pieces(seg, np.concatenate([silence(3), speech(2.5), silence(2.0), silence(5)]))
    assert len(out) == 1
    chunk, ago = out[0]
    assert 2.5 <= len(chunk) / RATE <= 2.5 + 0.3 + 0.2 + 0.01   # 語音 + 開頭保留 + 結尾補白
    # 送出時機：說完後停頓 1.5 秒左右（不是等滿 10 秒）
    assert out and ago == pytest.approx(2.5 + 0.3 + 1.5, abs=0.3)


def test_no_flush_before_pause_is_long_enough():
    seg = make(silence_sec=1.5)
    out = feed_in_pieces(seg, np.concatenate([speech(2.0), silence(1.0)]))
    assert out == []


def test_two_sentences_are_split_at_the_pause():
    seg = make()
    out = feed_in_pieces(seg, np.concatenate([speech(2), silence(2), speech(3), silence(2)]))
    # 第一句從緩衝開頭開始（沒有前置保留）；第二句 = 開頭保留 0.3 + 語音 3 + 結尾補白 0.2
    assert [round(len(c) / RATE, 2) for c, _ in out] == [2.2, 3.5]


# ── 連續說話超過上限 ──────────────────────

def test_long_speech_is_cut_at_breathing_gaps_without_overlap():
    seg = make(max_chunk_sec=10.0)
    parts = []
    for _ in range(8):                                    # 8 × (3 秒語音 + 0.4 秒換氣) ≈ 27 秒
        parts += [speech(3.0), silence(0.4, noise=0.0)]
    audio = np.concatenate(parts + [silence(2.0)])
    out = feed_in_pieces(seg, audio)
    assert len(out) >= 3
    assert all(len(c) / RATE <= 10.0 + 1e-6 for c, _ in out)
    # 切點落在換氣空檔：每段的開頭與結尾都不是說話中
    for c, _ in out[:-1]:
        assert np.abs(c[-80:]).max() < 0.05
    # 不重疊、不遺失：所有語音樣本都剛好出現一次
    total_speech = sum(int(np.sum(np.abs(c) > 0.05)) for c, _ in out)
    assert total_speech == int(np.sum(np.abs(audio) > 0.05))


def test_long_speech_without_any_gap_is_still_bounded():
    seg = make(max_chunk_sec=10.0)
    out = feed_in_pieces(seg, np.concatenate([speech(25), silence(2)]))
    assert all(len(c) / RATE <= 10.0 + 1e-6 for c, _ in out)
    assert sum(len(c) for c, _ in out) / RATE == pytest.approx(25 + 0.2, abs=0.05)


# ── 停止 / 暫停 ──────────────────────────

def test_finish_sends_last_sentence_without_waiting():
    seg = make()
    assert feed_in_pieces(seg, np.concatenate([silence(1), speech(2)])) == []
    out = seg.finish()
    assert len(out) == 1 and len(out[0][0]) / RATE == pytest.approx(2.3, abs=0.05)
    assert seg.buffered_sec == 0


def test_finish_drops_buffer_without_speech():
    seg = make()
    feed_in_pieces(seg, silence(3))
    assert seg.finish() == []


# ── 音訊格式換算 ──────────────────────────

def _pcm(freq, rate, sec, channels):
    t = np.arange(int(rate * sec)) / rate
    mono = (0.5 * np.sin(2 * np.pi * freq * t) * 32767).astype(np.int16)
    return np.repeat(mono[:, None], channels, axis=1).tobytes()


def _dominant_freq(audio):
    spec = np.abs(np.fft.rfft(audio))
    return np.argmax(spec) * RATE / len(audio)


@pytest.mark.parametrize("rate,channels", [(48000, 2), (44100, 2), (16000, 1), (32000, 1)])
def test_resample_keeps_duration_and_pitch(rate, channels):
    """舊版把 44100 Hz 當成 48000 Hz 除以 3：輸出 14.7 kHz 卻標成 16 kHz，語速快約 9%"""
    out = to_16k_mono(_pcm(440, rate, 2.0, channels), rate, channels)
    assert len(out) / RATE == pytest.approx(2.0, abs=0.01)
    assert _dominant_freq(out) == pytest.approx(440, abs=3)


def test_convertible_bytes_aligns_frames():
    assert convertible_bytes(1000, 48000, 2) == 996          # 12 bytes = 3 frames × 2ch × 2B
    assert convertible_bytes(1000, 44100, 2) == 1000
    assert convertible_bytes(1001, 16000, 1) == 1000


# ── 時間戳記 ──────────────────────────

def test_pipeline_timestamp_is_when_speech_started():
    from backend.config import Settings
    from backend.core.audio_pipeline import AudioPipeline

    async def run():
        stamps = []

        async def on_transcript(r):
            stamps.append(r.timestamp)

        p = AudioPipeline(Settings(whisper_device="cpu"), on_transcript=on_transcript)
        p.transcriber.load = lambda: None
        p.transcriber.transcribe = lambda a: ("測試", -0.1, "zh")
        p.quality_guard.is_silent = lambda a: False
        p.quality_guard.check = lambda *a, **k: {"passed": True, "issues": [], "text": ""}
        p.start(asyncio.get_running_loop())
        p._meeting_start_time -= 30                        # 會議已進行 30 秒
        p.push_chunk(speech(1), "local_mic", "我", start_ago=6.0)
        p.push_chunk(speech(1), "local_mic", "我", start_ago=99.0)   # 不可為負
        await p.stop(drain=True)
        return stamps

    stamps = asyncio.run(run())
    assert stamps[0] == pytest.approx(24.0, abs=0.2)
    assert stamps[1] == 0.0


# ── 系統完全安靜時 loopback 不送資料 ──────────────────

def _capture(monkeypatch, clock):
    import backend.core.local_audio as la
    monkeypatch.setattr(la.time, "time", lambda: clock["t"])
    cap = la.LocalAudioCapture()
    cap._loopback_stream = object()                       # 假裝系統音訊軌已開啟
    cap._segmenters = {t: make(silence_sec=1.5) for t in ("mic", "system")}
    cap._reset_idle_clock()
    return cap


def test_no_data_while_silent_still_ends_the_sentence(monkeypatch):
    """說完後 loopback 不再送資料：仍要在停頓後送出，不能卡到下一句或停止錄音"""
    clock = {"t": 1000.0}
    cap = _capture(monkeypatch, clock)
    seg = cap._segmenters["system"]
    seg.feed(speech(2.0))
    clock["t"] += 2.0
    cap._last_data["system"] = clock["t"]                 # 最後一筆資料：說完那一刻
    assert seg.poll() == []
    clock["t"] += 1.8                                     # 之後 1.8 秒完全沒有資料
    cap._pad_idle("system")
    out = seg.poll()
    assert len(out) == 1
    chunk, ago = out[0]
    assert len(chunk) / RATE == pytest.approx(2.2, abs=0.05)
    assert ago == pytest.approx(2.0 + 1.8, abs=0.05)      # 時間軸與實際時間一致


def test_no_padding_while_paused_or_track_closed(monkeypatch):
    clock = {"t": 1000.0}
    cap = _capture(monkeypatch, clock)
    clock["t"] += 5
    cap._paused = True
    cap._pad_idle("system")
    assert cap._segmenters["system"].buffered_sec == 0
    cap._paused = False
    cap._pad_idle("mic")                                  # 麥克風軌沒有開
    assert cap._segmenters["mic"].buffered_sec == 0


# ── 喇叭回音：系統音訊那句要先送出 ──────────────────

def test_pending_speech_ago_tracks_unsent_speech():
    seg = make()
    feed_in_pieces(seg, silence(2))
    assert seg.pending_speech_ago is None
    feed_in_pieces(seg, speech(1.5))
    assert seg.pending_speech_ago == pytest.approx(1.5, abs=0.05)
    feed_in_pieces(seg, silence(2))                       # 停頓夠久 → 送出後就沒有待送的人聲
    assert seg.pending_speech_ago is None


def test_pending_audio_is_the_unsent_sentence():
    seg = make()
    feed_in_pieces(seg, silence(2))
    assert seg.pending_audio() is None
    feed_in_pieces(seg, speech(1.5))
    audio, ago = seg.pending_audio()
    assert ago == pytest.approx(len(audio) / RATE)
    assert 1.5 <= ago <= 1.5 + 0.3 + 0.05                  # 這句 + 開頭保留的 preroll
    assert np.abs(audio[-RATE:]).max() > 0.2               # 結尾是正在說的聲音
    feed_in_pieces(seg, silence(2))                        # 送出後就沒有暫定的語句
    assert seg.pending_audio() is None


def _echo_capture(monkeypatch, clock):
    cap = _capture(monkeypatch, clock)
    cap._mic_stream = object()
    cap.ACOUSTIC_ECHO_SCORE = None        # 這幾項測順序；轉錄前的聲音比對另外測（見下方 _sound_capture）
    sent = []
    cap.on_chunk = lambda track, audio, name, ago, forced=False: sent.append((track, round(len(audio) / RATE, 1), ago))
    return cap, sent


def _tick(cap, clock, mic=None, system=None, sec=0.2):
    """模擬切段執行緒的一次檢查：兩軌各送入 sec 秒"""
    clock["t"] += sec
    for track, audio in (("mic", mic), ("system", system)):
        cap._segmenters[track].feed(audio if audio is not None else silence(sec, noise=0.0))
        cap._last_data[track] = clock["t"]
    cap._segment_tick(set())


def test_mic_waits_for_overlapping_system_sentence(monkeypatch):
    """麥克風那句先說完（回音較小聲，尾音被切掉），系統那句隨後才送出 → 系統先進佇列"""
    clock = {"t": 1000.0}
    cap, sent = _echo_capture(monkeypatch, clock)
    talk = speech(3.0)
    for i in range(0, len(talk), int(0.2 * RATE)):
        piece = talk[i:i + int(0.2 * RATE)]
        _tick(cap, clock, mic=piece * (i < 2.6 * RATE), system=piece)
    for _ in range(10):                                   # 停頓 2 秒
        _tick(cap, clock)
    assert [t for t, _, _ in sent] == ["system", "mic"]
    # 暫緩期間經過的時間要加回去：時間戳記仍是開口說話的時間
    assert sent[1][2] == pytest.approx(sent[0][2], abs=0.35)


def test_mic_is_not_held_when_system_is_silent(monkeypatch):
    clock = {"t": 1000.0}
    cap, sent = _echo_capture(monkeypatch, clock)
    _tick(cap, clock, mic=speech(2.0), sec=2.0)
    for _ in range(9):
        _tick(cap, clock)
    assert [t for t, _, _ in sent] == ["mic"]


def test_mic_waits_until_system_is_force_split(monkeypatch):
    """對方一直說話（沒有停頓）：系統那句到強行截斷才送出。麥克風那句要等到那時
    （原本只等 3 秒就先送出，沒有文字可比對，回音被記成「我」說的），且有上限"""
    clock = {"t": 1000.0}
    cap, sent = _echo_capture(monkeypatch, clock)
    _tick(cap, clock, mic=speech(2.0), system=speech(2.0), sec=2.0)
    ticks = 0
    while "mic" not in [t for t, _, _ in sent] and ticks < 100:
        _tick(cap, clock, system=speech(0.2))
        ticks += 1
    assert [t for t, _, _ in sent] == ["system", "mic"]
    assert 3.0 < ticks * 0.2 <= 10.0 + cap.MIC_HOLD_EXTRA_SEC     # 強行截斷 10 秒（make 的預設）


def test_turn_taking_does_not_wait_for_the_other_sentence(monkeypatch):
    """你說完對方馬上接話（只重疊一點點）：不用等對方那句說完才出現你的話"""
    clock = {"t": 1000.0}
    cap, sent = _echo_capture(monkeypatch, clock)
    for i in range(15):                                   # 你說 3 秒；最後 0.4 秒對方開始說
        _tick(cap, clock, mic=speech(0.2), system=speech(0.2) if i >= 13 else None)
    ticks = 0
    while "mic" not in [t for t, _, _ in sent] and ticks < 60:
        _tick(cap, clock, system=speech(0.2))             # 對方一直說
        ticks += 1
    assert [t for t, _, _ in sent] == ["mic"]             # 對方那句還沒說完
    assert ticks * 0.2 <= 1.5 + 0.5                       # 停頓 1.5 秒後就送出


def test_mic_hold_has_an_upper_bound(monkeypatch):
    """系統那句因故一直沒送出時，麥克風那句最多等「強行截斷秒數 + MIC_HOLD_EXTRA_SEC」"""
    clock = {"t": 1000.0}
    cap, sent = _echo_capture(monkeypatch, clock)
    cap._held_mic = [(speech(2.0), 3.5, clock["t"], False)]   # 2 秒的一句，3.5 秒前開始說
    system = cap._segmenters["system"]
    system._buf = np.zeros(RATE * 30, dtype=np.float32)
    system._speech_start = 0                              # 系統音訊有 30 秒前就開始、還沒送出的語音
    waited = 0.0
    while cap._held_mic and waited < 30:
        clock["t"] += 0.2
        waited += 0.2
        cap._release_held_mic()
    assert [t for t, _, _ in sent] == ["mic"]
    assert waited <= cap._mic_hold_max_sec() + 0.25


def test_stop_sends_system_before_held_mic(monkeypatch):
    clock = {"t": 1000.0}
    cap, sent = _echo_capture(monkeypatch, clock)
    _tick(cap, clock, mic=speech(2.0), system=speech(2.0), sec=2.0)
    for _ in range(9):
        _tick(cap, clock, system=speech(0.2))             # 麥克風那句在等系統那句
    assert sent == []
    cap._finish_all()
    assert [t for t, _, _ in sent] == ["system", "mic"]


# ── 邊說邊出字：暫定片段 ──────────────────────

def _partial_capture(monkeypatch, clock):
    cap, sent = _echo_capture(monkeypatch, clock)
    partials = []
    cap.on_partial = lambda track, audio, name, ago: partials.append(
        (track, name, round(len(audio) / RATE, 1), round(ago, 1)))
    return cap, sent, partials


def _talk(cap, clock, sec, mic=False, system=False):
    talk = speech(sec)
    step = int(0.2 * RATE)
    for i in range(0, len(talk), step):
        piece = talk[i:i + step]
        _tick(cap, clock, mic=piece if mic else None, system=piece if system else None)


def test_partial_is_sent_about_every_second_while_talking(monkeypatch):
    clock = {"t": 1000.0}
    cap, sent, partials = _partial_capture(monkeypatch, clock)
    _talk(cap, clock, 4.0, mic=True)
    assert sent == []                                     # 還沒說完：沒有正式語句
    assert [p[0] for p in partials] == ["mic"] * len(partials)
    assert 3 <= len(partials) <= 4                        # 說了 1 秒以後，約每秒一次
    lengths = [p[2] for p in partials]
    assert lengths == sorted(lengths)                     # 每次都是到目前為止的整句
    assert all(p[3] == pytest.approx(p[2], abs=0.05) for p in partials)
    assert partials[0][1] == "我"
    for _ in range(10):                                   # 說完、停頓 → 正式送出，不再有暫定片段
        _tick(cap, clock)
    n = len(partials)
    assert [t for t, _, _ in sent] == ["mic"]
    for _ in range(10):
        _tick(cap, clock)
    assert len(partials) == n


def test_no_partial_in_the_first_second(monkeypatch):
    clock = {"t": 1000.0}
    cap, sent, partials = _partial_capture(monkeypatch, clock)
    _talk(cap, clock, 0.6, system=True)
    assert partials == []


def test_mic_partial_is_suppressed_while_system_is_talking(monkeypatch):
    """對方正在說：麥克風可能只是喇叭回音，只送系統音訊的暫定片段"""
    clock = {"t": 1000.0}
    cap, sent, partials = _partial_capture(monkeypatch, clock)
    _talk(cap, clock, 3.0, mic=True, system=True)
    assert partials and {p[0] for p in partials} == {"system"}


def test_no_partials_without_callback(monkeypatch):
    clock = {"t": 1000.0}
    cap, sent = _echo_capture(monkeypatch, clock)
    _talk(cap, clock, 3.0, mic=True)                      # 未設定 on_partial：不出錯
    assert sent == []


@pytest.mark.parametrize("max_chunk_sec", [0.0, -5.0, 0.5, 1.0, float("nan"), float("-inf")])
def test_invalid_max_chunk_does_not_hang(max_chunk_sec):
    """強行截斷 ≤ 1 秒 / nan：原本切點 = 起點，poll() 無窮迴圈 → 按停止永遠不回應"""
    import threading
    result = {}

    def run():
        seg = SpeechSegmenter(1.5, max_chunk_sec, vad_fn=fake_vad)
        out = feed_in_pieces(seg, speech(12.0))
        out += seg.finish()
        result["out"] = out

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=20)
    assert not t.is_alive(), "切段卡在無窮迴圈"
    chunks = result["out"]
    assert chunks and all(len(c) >= RATE for c, _ in chunks[:-1])   # 每段至少 1 秒，沒有切出空段
    assert abs(sum(len(c) for c, _ in chunks) - 12.0 * RATE) < 0.5 * RATE   # 語音沒有遺失


@pytest.mark.parametrize("silence_sec", [0.0, -1.0, float("nan")])
def test_invalid_silence_falls_back(silence_sec):
    seg = SpeechSegmenter(silence_sec, 10.0, vad_fn=fake_vad)
    assert seg.silence == int(1.5 * RATE)


class _BrokenStream:
    """裝置被拔除：讀取時丟出例外（PyAudio 實際為 OSError: Unanticipated host error）"""
    def get_read_available(self):
        return 4096

    def read(self, n, exception_on_overflow=False):
        raise OSError("Unanticipated host error")


@pytest.mark.parametrize("track, reader, attr", [
    ("mic", "_read_mic", "_mic_stream"),
    ("system", "_read_loopback", "_loopback_stream"),
])
def test_device_error_is_reported(track, reader, attr):
    """錄音中裝置讀取失敗：通知上層（畫面提示），原本只寫 log、畫面仍顯示錄音中"""
    import backend.core.local_audio as la
    errors = []
    cap = la.LocalAudioCapture(on_device_error=errors.append)
    setattr(cap, attr, _BrokenStream())
    cap._running = True
    getattr(cap, reader)()                     # 讀取迴圈遇到例外後結束
    assert errors == [track]


def test_device_error_after_stop_is_not_reported():
    """停止錄音時關閉串流造成的讀取錯誤不算裝置故障"""
    import backend.core.local_audio as la
    errors = []
    cap = la.LocalAudioCapture(on_device_error=errors.append)
    cap._mic_stream = _BrokenStream()
    cap._running = False
    cap._read_mic()
    assert errors == []


def test_forced_split_is_marked():
    """連續說話超過上限而強行切開的片段標記 forced（轉錄後不加句號）；停頓切出的不標記"""
    seg = make(silence_sec=1.5, max_chunk_sec=10.0)
    chunks = feed_in_pieces(seg, np.concatenate([speech(25.0), silence(2.0)]))
    assert len(chunks) >= 3
    assert [getattr(c, "forced", False) for c in chunks[:-1]] == [True] * (len(chunks) - 1)
    assert getattr(chunks[-1], "forced", False) is False          # 最後一段以停頓結束
    audio, ago = chunks[0]                                          # 仍可當兩個元素的 tuple 拆開
    assert len(audio) > 0 and ago > 0
    assert all(getattr(c, "forced", False) is False for c in make().finish())


def test_forced_flag_reaches_on_chunk():
    """forced 旗標經由收音模組送到上層（含暫緩送出的麥克風語句）"""
    import backend.core.local_audio as la
    from backend.core.segmenter import Chunk
    sent = []
    cap = la.LocalAudioCapture(on_chunk=lambda track, audio, name, ago, forced=False: sent.append((track, forced)))
    cap._held_mic = [(speech(1.0), 2.0, 0.0, True), (speech(1.0), 1.0, 0.0, False)]
    cap._segmenters = {}
    cap._release_held_mic(force=True)
    cap._emit("system", *Chunk(speech(1.0), 1.0, True), forced=True)
    assert sent == [("mic", True), ("mic", False), ("system", True)]


def test_finish_keeps_forced_flag():
    """停止 / 暫停時 finish() 內的 poll() 切出的強行截斷半句：標記要送到上層（AGY 審查 2026-12-07）"""
    import backend.core.local_audio as la
    from backend.core.segmenter import Chunk
    sent = []
    cap = la.LocalAudioCapture(on_chunk=lambda track, audio, name, ago, forced=False: sent.append((track, forced)))

    class Seg:
        def finish(self):
            return [Chunk(speech(1.0), 2.0, True), Chunk(speech(1.0), 1.0, False)]
    cap._segmenters = {"system": Seg()}
    cap._feed = lambda track: None
    cap._finish_all()
    assert sent == [("system", True), ("system", False)]


# ── 喇叭回音：轉錄前比對兩軌的音量起伏 ──────────────────

def syllables(sec, seed, amp=0.3):
    """像說話一樣有起伏的聲音：80～300 ms 的音節與停頓交錯"""
    rng = np.random.default_rng(seed)
    n = int(sec * RATE)
    env = np.zeros(n, dtype=np.float32)
    i = 0
    while i < n:
        on = int(rng.uniform(0.08, 0.3) * RATE)
        env[i:i + on] = rng.uniform(0.5, 1.0)
        i += on + int(rng.uniform(0.05, 0.25) * RATE)
    return (rng.normal(0, amp, n) * env).astype(np.float32)


def echo_of(x, gain=0.4, delay_sec=0.08):
    d = int(delay_sec * RATE)
    return (np.concatenate([np.zeros(d, np.float32), x])[: len(x)] * gain).astype(np.float32)


def _sound_capture(monkeypatch, clock):
    """經過真正的收音路徑（原始 PCM → _feed）：系統音訊歷史與 segmenter 同一條時間軸"""
    cap = _capture(monkeypatch, clock)
    cap._mic_stream = object()
    cap._mic_rate = cap._loopback_rate = RATE
    cap._mic_channels = cap._loopback_channels = 1
    sent = []
    cap.on_chunk = lambda track, audio, name, ago, forced=False: sent.append(track)
    return cap, sent


def _run(cap, clock, mic, system, sec=0.2):
    step = int(sec * RATE)
    for i in range(0, max(len(mic), len(system)), step):
        clock["t"] += sec
        for buf, x in ((cap._mic_buffer, mic), (cap._loopback_buffer, system)):
            piece = x[i:i + step]
            piece = np.concatenate([piece, np.zeros(step - len(piece), np.float32)])
            buf.extend((np.clip(piece, -1, 1) * 32767).astype(np.int16).tobytes())
        cap._last_data["mic"] = cap._last_data["system"] = clock["t"]
        cap._segment_tick(set())


def test_speaker_echo_is_dropped_before_transcription(monkeypatch):
    """麥克風只收到喇叭回音：不送去轉錄（不靠文字，辨識成別的字也濾得掉）"""
    clock = {"t": 1000.0}
    cap, sent = _sound_capture(monkeypatch, clock)
    talk = syllables(6.0, seed=1)
    _run(cap, clock, mic=np.concatenate([echo_of(talk), np.zeros(RATE * 4, np.float32)]),
         system=np.concatenate([talk, np.zeros(RATE * 4, np.float32)]))
    assert sent == ["system"]


def test_own_speech_while_other_side_talks_is_kept(monkeypatch):
    """對方說話時你也在說（戴耳機、沒有回音）：音量起伏不同，照常轉錄"""
    clock = {"t": 1000.0}
    cap, sent = _sound_capture(monkeypatch, clock)
    pad = np.zeros(RATE * 4, np.float32)
    _run(cap, clock, mic=np.concatenate([syllables(6.0, seed=2), pad]),
         system=np.concatenate([syllables(6.0, seed=3), pad]))
    assert sorted(sent) == ["mic", "system"]


def test_own_speech_over_quiet_echo_is_kept(monkeypatch):
    """你說話時喇叭也有小聲的回音：以你的聲音為主，照常轉錄"""
    clock = {"t": 1000.0}
    cap, sent = _sound_capture(monkeypatch, clock)
    pad = np.zeros(RATE * 4, np.float32)
    other = syllables(6.0, seed=4)
    _run(cap, clock, mic=np.concatenate([syllables(6.0, seed=5) + echo_of(other, gain=0.1), pad]),
         system=np.concatenate([other, pad]))
    assert sorted(sent) == ["mic", "system"]


def test_own_speech_while_other_side_is_silent_is_kept(monkeypatch):
    clock = {"t": 1000.0}
    cap, sent = _sound_capture(monkeypatch, clock)
    _run(cap, clock, mic=np.concatenate([syllables(5.0, seed=6), np.zeros(RATE * 4, np.float32)]),
         system=np.zeros(RATE * 9, np.float32))
    assert sent == ["mic"]


def test_echo_check_can_be_disabled(monkeypatch):
    clock = {"t": 1000.0}
    cap, sent = _sound_capture(monkeypatch, clock)
    cap.ACOUSTIC_ECHO_SCORE = None
    talk = syllables(6.0, seed=1)
    _run(cap, clock, mic=np.concatenate([echo_of(talk), np.zeros(RATE * 4, np.float32)]),
         system=np.concatenate([talk, np.zeros(RATE * 4, np.float32)]))
    assert sorted(sent) == ["mic", "system"]


def test_system_history_is_bounded_and_cleared_on_resume(monkeypatch):
    clock = {"t": 1000.0}
    cap, sent = _sound_capture(monkeypatch, clock)
    cap.SYSTEM_HISTORY_SEC = 5.0
    _run(cap, clock, mic=np.zeros(RATE * 8, np.float32), system=syllables(8.0, seed=7))
    assert len(cap._system_history) <= 5 * RATE
    cap._paused = True
    cap.resume()
    assert len(cap._system_history) == 0
