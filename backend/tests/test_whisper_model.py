"""
Whisper 模型載入：具名模型（Breeze-ASR-25）與 CPU 的模型選擇（不下載、不載入真的模型）
"""

import faster_whisper
import numpy as np
import pytest

from backend.config import Settings
from backend.core import openvino_whisper
import backend.core.audio_pipeline as apm
from backend.core.audio_pipeline import MODEL_ALIASES, WhisperTranscriber


@pytest.fixture(autouse=True)
def isolated_hardware(monkeypatch):
    """測試結果不隨執行的電腦改變：預設「有 NVIDIA、沒有 Intel 內顯、CPU 精度固定、不下載 OpenVINO 模型」。
    （CI 沒有 NVIDIA：未隔離時以 cuda 建立的 Breeze 會退回 CPU small，本機有顯示卡則照常，結果不一致）
    需要其他硬體情境的測試在 loads / ov fixture 中覆寫"""
    def no_download(name):
        raise RuntimeError("tests must not download OpenVINO models")

    monkeypatch.setattr(apm, "_cuda_available", lambda: True)
    monkeypatch.setattr(apm, "_cpu_compute_types", lambda: {"int8", "int8_float32", "int16", "float32"})
    monkeypatch.setattr(openvino_whisper, "intel_gpu", lambda: None)
    monkeypatch.setattr(openvino_whisper, "model_dir", no_download)


@pytest.fixture
def loads(monkeypatch):
    """記錄 WhisperModel 的呼叫；fail_on 中的裝置載入時丟出例外（模擬沒有 CUDA）"""
    calls, fail_on = [], set()

    class FakeModel:
        def __init__(self, name, device="auto", compute_type="default", revision=None, **kw):
            # 固定版本的內建模型（PINNED_MODELS）記成設定名稱，讓下面的測試專注在裝置選擇；
            # 版本固定本身由 test_audio_pipeline.test_models_are_downloaded_at_pinned_revision 測
            name, revision = _PINNED_NAMES.get((name, revision), (name, revision))
            calls.append((name, device, compute_type, revision))
            if device in fail_on:
                raise RuntimeError("CUDA driver not found")

        def encode(self, features):
            return features

        def detect_language(self, audio=None, features=None, **kw):
            return "zh", 1.0, []

    def no_openvino_model(name):
        raise RuntimeError("OpenVINO model not available in tests")

    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeModel)
    monkeypatch.setattr(openvino_whisper, "intel_gpu", lambda: None)   # 不偵測本機硬體
    monkeypatch.setattr(openvino_whisper, "model_dir", no_openvino_model)   # 不下載
    monkeypatch.setattr(openvino_whisper, "available", lambda: True)
    monkeypatch.setattr(apm, "_cuda_available", lambda: "cuda" not in fail_on)   # 不偵測本機顯示卡
    return calls, fail_on


_PINNED_NAMES = {spec: (name, None) for name, spec in apm.PINNED_MODELS.items()}


def _load(model, device="cuda", compute="int8_float16"):
    WhisperTranscriber(Settings(whisper_model=model, whisper_device=device,
                                whisper_compute_type=compute)).load()


def test_breeze_alias_uses_pinned_repo_revision(loads):
    calls, _ = loads
    _load("breeze-asr-25")
    repo, rev = MODEL_ALIASES["breeze-asr-25"]
    assert calls == [(repo, "cuda", "int8_float16", rev)]
    assert len(rev) == 40                                 # 固定到 commit，不跟著 main 變動


def test_plain_model_name_is_passed_through(loads):
    """使用者自訂的模型名稱（不在 MODEL_ALIASES / PINNED_MODELS）照原樣交給 faster-whisper"""
    calls, _ = loads
    _load("medium")
    assert calls == [("medium", "cuda", "int8_float16", None)]


def test_large_model_falls_back_to_small_when_cuda_unavailable(loads):
    """大模型在 CPU 上跟不上即時轉錄"""
    calls, fail_on = loads
    fail_on.add("cuda")
    _load("breeze-asr-25")
    assert calls[-1] == ("small", "cpu", "int8", None)


def test_small_model_keeps_its_size_on_cpu_fallback(loads):
    calls, fail_on = loads
    fail_on.add("cuda")
    _load("medium")
    assert calls[-1] == ("medium", "cpu", "int8", None)


@pytest.mark.parametrize("model", ["breeze-asr-25", "large-v3", "large-v3-turbo"])
def test_large_model_on_cpu_setting_uses_small(loads, model):
    """沒有 OpenVINO 版（或 OpenVINO 載入失敗）的大模型，在 CPU 上改用 small"""
    calls, _ = loads
    _load(model, device="cpu", compute="int8")
    assert calls == [("small", "cpu", "int8", None)]


@pytest.mark.parametrize("model, expect_zh_prompt", [("breeze-asr-25", False), ("small", True)])
def test_traditional_chinese_prompt_only_for_generic_whisper(monkeypatch, model, expect_zh_prompt):
    """Breeze 本身以繁體訓練，加固定提示詞反而略降；一般 Whisper 需要提示詞才會輸出繁體"""
    seen = {}

    class FakeModel:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, audio, **kw):
            seen.update(kw)
            return iter([]), type("Info", (), {"language": "zh"})()

    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeModel)
    tr = WhisperTranscriber(Settings(whisper_model=model, whisper_device="cuda",
                                     whisper_language="auto", whisper_initial_prompt=""))
    tr.transcribe(np.zeros(16000, dtype=np.float32))
    prompt = seen["initial_prompt"] or ""
    assert ("繁體中文" in prompt) == expect_zh_prompt


@pytest.mark.parametrize("model, out", [
    ("breeze-asr-25", "大家好，今天討論 GPT 的訓練方式。"),       # 字幕風格 → 補上標點
    ("small", "大家好 今天討論 GPT 的訓練方式"),                  # 一般 Whisper 自己會加標點，不改動
])
def test_subtitle_style_output_gets_punctuation(monkeypatch, model, out):
    class Seg:
        def __init__(self, text):
            self.text, self.avg_logprob = text, -0.2

    class FakeModel:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, audio, **kw):
            return iter([Seg("大家好"), Seg("今天討論 GPT 的訓練方式")]), type("Info", (), {"language": "zh"})()

    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeModel)
    tr = WhisperTranscriber(Settings(whisper_model=model, whisper_device="cuda", whisper_language="auto"))
    text, _, _ = tr.transcribe(np.zeros(16000, dtype=np.float32))
    assert text == out


# ── 自動偵測語言時共用編碼器運算（share_detection_encoding） ──────────

class FakeWhisper:
    """依 faster-whisper 1.2 的呼叫順序：language=None 時先 detect_language（編碼含最後多出的
    一格特徵的前 30 秒），再逐一 30 秒視窗編碼轉錄（不含那一格）。方法都經由 self 呼叫，
    與套件相同，所以會用到 share_detection_encoding 換上的版本。"""
    WINDOW = 3000

    def __init__(self):
        self.computed = []          # 真正送進編碼器的輸入
        self.detect_inputs = []

    @staticmethod
    def _pad(x):
        return np.pad(x, ((0, 0), (0, FakeWhisper.WINDOW - x.shape[-1])))

    def encode(self, features):
        self.computed.append(features)
        return ("encoded", len(self.computed))

    def detect_language(self, audio=None, features=None, **kw):
        self.detect_inputs.append(features)
        self.encode(self._pad(features[..., : self.WINDOW]))
        return "zh", 0.9, []

    def transcribe(self, features, language=None):
        """回傳每個視窗用到的編碼結果"""
        if language is None:
            self.detect_language(features=features, language_detection_segments=1)
        content = features.shape[-1] - 1
        return [self.encode(self._pad(features[:, s: min(s + self.WINDOW, content)]))
                for s in range(0, content, self.WINDOW)]


def _features(frames, seed=0):
    return np.random.default_rng(seed).standard_normal((80, frames + 1)).astype(np.float32)


@pytest.fixture
def model():
    from backend.core.audio_pipeline import share_detection_encoding
    m = FakeWhisper()
    share_detection_encoding(m)
    return m


def test_auto_language_encodes_audio_only_once(model):
    out = model.transcribe(_features(1500))
    assert len(model.computed) == 1                         # 原本：偵測一次 + 轉錄一次
    assert out == [("encoded", 1)]                          # 轉錄沿用偵測時的編碼結果


def test_detection_sees_exactly_the_content_frames(model):
    """去掉最後多出的一格後，偵測與轉錄送進編碼器的輸入相同"""
    feats = _features(1500)
    model.transcribe(feats)
    assert model.detect_inputs[0].shape[-1] == 1500
    np.testing.assert_array_equal(model.detect_inputs[0], feats[:, :1500])


def test_later_windows_of_long_audio_are_still_computed(model):
    out = model.transcribe(_features(4500))                 # 45 秒：兩個視窗
    assert len(model.computed) == 2
    assert out == [("encoded", 1), ("encoded", 2)]


def test_explicit_language_is_unaffected(model):
    model.transcribe(_features(1500), language="zh")
    assert len(model.computed) == 1 and not model.detect_inputs


def test_saved_result_is_not_reused_for_different_audio(model):
    model.detect_language(features=_features(1500, seed=1))
    out = model.transcribe(_features(1500, seed=2), language="zh")
    assert out == [("encoded", 2)]                          # 輸入不同 → 重新計算


def test_saved_result_is_used_at_most_once(model):
    feats = _features(1500)
    model.transcribe(feats)
    model.transcribe(feats, language="zh")                  # 同樣的音訊再轉一次：不沿用舊結果
    assert len(model.computed) == 2


def test_model_without_these_methods_is_left_alone():
    from backend.core.audio_pipeline import share_detection_encoding

    class Other:
        pass

    m = Other()
    share_detection_encoding(m)                             # 不丟例外
    assert not hasattr(m, "encode")


# ── Intel 內顯（OpenVINO）：裝置選擇 ──────────────────────────

@pytest.fixture
def ov(monkeypatch, loads):
    """假的 OpenVINO：has_gpu / fail 控制偵測結果與載入成敗；回傳建立紀錄"""
    created, state = [], {"gpu": "GPU.0", "fail": False}

    class FakeOV:
        def __init__(self, path, device):
            if state["fail"]:
                raise RuntimeError("GPU plugin error")
            created.append((path, device))

    monkeypatch.setattr(openvino_whisper, "intel_gpu", lambda: state["gpu"])
    monkeypatch.setattr(openvino_whisper, "model_dir", lambda name: f"/models/{name}")
    monkeypatch.setattr(openvino_whisper, "OpenVINOWhisper", FakeOV)
    return created, state, loads[0], loads[1]


def _tr(model, device):
    tr = WhisperTranscriber(Settings(whisper_model=model, whisper_device=device,
                                     whisper_compute_type="int8_float16"))
    tr.load()
    return tr


def test_no_nvidia_uses_intel_gpu_for_breeze(ov):
    """沒有 NVIDIA 顯示卡 → 先試 Intel 內顯（Breeze 正確率不變），不必退回 small"""
    created, _, ct2_calls, fail_on = ov
    fail_on.add("cuda")
    tr = _tr("breeze-asr-25", "cuda")
    assert created == [("/models/breeze-asr-25", "GPU.0")]
    assert tr.device == "igpu" and tr._model_name == "breeze-asr-25"
    assert ct2_calls == []                        # 偵測不到 CUDA 就不試 CT2，也沒有再載入 CPU 模型


def test_cuda_load_failure_with_device_present_still_falls_back(ov, monkeypatch):
    """偵測得到 CUDA 但載入失敗（驅動版本不符等）：照樣依序退回 Intel 內顯"""
    created, _, ct2_calls, fail_on = ov
    fail_on.add("cuda")
    monkeypatch.setattr(apm, "_cuda_available", lambda: True)
    tr = _tr("breeze-asr-25", "cuda")
    assert [c[1] for c in ct2_calls] == ["cuda"] and tr.device == "igpu"


def test_no_nvidia_and_no_intel_gpu_falls_back_to_cpu_small(ov):
    created, state, ct2_calls, fail_on = ov
    fail_on.add("cuda")
    state["gpu"] = None
    tr = _tr("breeze-asr-25", "cuda")
    assert not created
    assert ct2_calls[-1] == ("small", "cpu", "int8", None) and tr.device == "cpu"


def test_intel_gpu_load_failure_falls_back_to_cpu(ov):
    created, state, ct2_calls, fail_on = ov
    fail_on.add("cuda")
    state["fail"] = True
    tr = _tr("breeze-asr-25", "cuda")
    assert ct2_calls[-1] == ("small", "cpu", "int8", None) and tr.device == "cpu"


def test_igpu_setting_uses_openvino_directly(ov):
    created, _, ct2_calls, _ = ov
    tr = _tr("breeze-asr-25", "igpu")
    assert created == [("/models/breeze-asr-25", "GPU.0")] and not ct2_calls
    assert tr.device == "igpu"


def test_igpu_setting_with_model_not_converted_uses_cpu(ov):
    """OpenVINO 只有 Breeze；其他模型改用 CPU"""
    created, _, ct2_calls, _ = ov
    tr = _tr("medium", "igpu")
    assert not created and ct2_calls == [("medium", "cpu", "int8", None)] and tr.device == "cpu"


def test_nvidia_available_does_not_touch_openvino(ov):
    created, _, ct2_calls, _ = ov
    tr = _tr("breeze-asr-25", "cuda")
    assert not created and tr.device == "cuda"


def test_cpu_setting_with_breeze_runs_openvino_on_cpu(ov):
    """設定頁「CPU・準確度最高」：Breeze 以 OpenVINO 在 CPU 執行，不改用 small"""
    created, _, ct2_calls, _ = ov
    tr = _tr("breeze-asr-25", "cpu")
    assert created == [("/models/breeze-asr-25", "CPU")] and not ct2_calls
    assert tr.device == "openvino-cpu" and tr._model_name == "breeze-asr-25"


def test_cpu_setting_with_breeze_falls_back_to_small_when_openvino_fails(ov):
    created, state, ct2_calls, _ = ov
    state["fail"] = True
    tr = _tr("breeze-asr-25", "cpu")
    assert ct2_calls == [("small", "cpu", "int8", None)] and tr.device == "cpu"   # GPU 精度在 CPU 上改 int8


@pytest.mark.parametrize("model", ["small", "base"])
def test_cpu_setting_with_small_models_uses_faster_whisper(ov, model):
    created, _, ct2_calls, _ = ov
    _tr(model, "cpu")
    assert not created and ct2_calls == [(model, "cpu", "int8", None)]


# ── 設定頁改了模式：下次開始錄音改用新設定（不必重啟）──────────

def test_apply_settings_reloads_with_new_model(ov):
    created, _, ct2_calls, _ = ov
    tr = _tr("breeze-asr-25", "cuda")
    assert tr.apply_settings("small", "cpu", "int8") is True
    assert not tr._loaded and tr._model is None
    tr.load()
    assert ct2_calls[-1] == ("small", "cpu", "int8", None) and tr.device == "cpu"


def test_apply_settings_unchanged_keeps_loaded_model(ov):
    _, _, ct2_calls, _ = ov
    tr = _tr("breeze-asr-25", "cuda")
    model = tr._model
    assert tr.apply_settings("breeze-asr-25", "cuda", "int8_float16") is False
    assert tr._loaded and tr._model is model and len(ct2_calls) == 1


# ── OpenVINOWhisper.transcribe：與 faster-whisper 相容的包裝 ──────────

class FakePipe:
    def __init__(self, chunks=None, texts=("",), language="zh"):
        self.cfgs, self.inputs = [], []
        self.result = type("R", (), {"chunks": chunks, "texts": list(texts), "language": language})()

    def get_generation_config(self):
        return type("Cfg", (), {})()

    def generate(self, audio, cfg):
        self.cfgs.append(cfg)
        self.inputs.append(audio)
        return self.result


def _ov_model(pipe):
    m = openvino_whisper.OpenVINOWhisper.__new__(openvino_whisper.OpenVINOWhisper)
    m.device, m._pipe = "GPU.0", pipe
    return m


def _chunk(text):
    return type("C", (), {"text": text})()


def test_openvino_returns_one_segment_per_timestamp_chunk():
    """分段保留，讓 Breeze 的停頓之後能補上逗號（與 faster-whisper 一致）"""
    pipe = FakePipe(chunks=[_chunk("大家好"), _chunk(" "), _chunk("今天討論 GPT")])
    segs, info = _ov_model(pipe).transcribe(np.zeros(16000, dtype=np.float32), language=None,
                                            beam_size=5, best_of=3, patience=1.5)
    assert [s.text for s in segs] == ["大家好", "今天討論 GPT"]
    assert info.language == "zh"
    cfg = pipe.cfgs[0]
    assert cfg.num_beams == 1 and cfg.return_timestamps and cfg.task == "transcribe"
    assert cfg.language is None and cfg.initial_prompt is None


def test_openvino_language_and_prompt_are_passed():
    pipe = FakePipe(chunks=[_chunk("hello")], language="en")
    _, info = _ov_model(pipe).transcribe(np.zeros(16000, dtype=np.float32), language="en",
                                         initial_prompt="ChatGPT、自然語言處理")
    assert pipe.cfgs[0].language == "<|en|>"
    assert pipe.cfgs[0].initial_prompt == "ChatGPT、自然語言處理"
    assert info.language == "en"


def test_openvino_uses_full_text_when_no_chunks():
    pipe = FakePipe(chunks=None, texts=["大家好今天討論"])
    segs, _ = _ov_model(pipe).transcribe(np.zeros(16000, dtype=np.float32))
    assert [s.text for s in segs] == ["大家好今天討論"]


def test_openvino_skips_model_when_vad_finds_no_speech(monkeypatch):
    monkeypatch.setattr(openvino_whisper, "_speech_only", lambda a, p: a[:0])
    pipe = FakePipe(chunks=[_chunk("幻覺")])
    segs, _ = _ov_model(pipe).transcribe(np.zeros(16000, dtype=np.float32), vad_filter=True)
    assert list(segs) == [] and not pipe.inputs


def test_transcriber_output_on_openvino_matches_breeze_style(monkeypatch):
    """經 WhisperTranscriber：Breeze 在 OpenVINO 上一樣不加中文提示詞、一樣補標點"""
    monkeypatch.setattr(openvino_whisper, "_speech_only", lambda a, p: a)   # 測試音訊是靜音
    pipe = FakePipe(chunks=[_chunk("大家好"), _chunk("今天討論 GPT 的訓練方式")])
    tr = WhisperTranscriber(Settings(whisper_model="breeze-asr-25", whisper_language="auto",
                                     whisper_initial_prompt=""))
    tr._model, tr._model_name, tr.device, tr._loaded = _ov_model(pipe), "breeze-asr-25", "igpu", True
    text, _, _ = tr.transcribe(np.zeros(16000, dtype=np.float32))
    assert text == "大家好，今天討論 GPT 的訓練方式。"
    assert pipe.cfgs[0].initial_prompt is None


# ── AGY 審查後修正 ──────────────────────────

def test_no_cuda_device_skips_ct2_attempt(ov):
    """沒有 NVIDIA 時不先試 CT2：faster-whisper 會先下載 1.6 GB 才發現沒有 CUDA"""
    created, _, ct2_calls, fail_on = ov
    fail_on.add("cuda")
    tr = _tr("breeze-asr-25", "cuda")
    assert ct2_calls == [] and created == [("/models/breeze-asr-25", "GPU.0")] and tr.device == "igpu"


@pytest.mark.parametrize("compute, expect", [("int8_float16", "int8"), ("float16", "int8"),
                                             ("float32", "float32"), ("int8", "int8")])
def test_cpu_uses_supported_compute_type(loads, compute, expect):
    """CPU 不支援 int8_float16 / float16（實測 CTranslate2 直接丟 ValueError、無法錄音）"""
    calls, _ = loads
    _load("small", device="cpu", compute=compute)
    assert calls == [("small", "cpu", expect, None)]


def test_openvino_not_installed_skips_download(ov, monkeypatch):
    created, _, ct2_calls, _ = ov
    asked = []
    monkeypatch.setattr(openvino_whisper, "available", lambda: False)
    monkeypatch.setattr(openvino_whisper, "model_dir", lambda name: asked.append(name) or "/x")
    tr = _tr("breeze-asr-25", "cpu")
    assert asked == [] and not created and ct2_calls[-1][0] == "small" and tr.device == "cpu"


def test_apply_settings_waits_for_running_transcription(ov):
    """上一場停止逾時、轉錄還在跑：換模型要等它做完（取得轉錄鎖）"""
    import threading
    tr = _tr("breeze-asr-25", "cuda")
    tr._lock.acquire()                                   # 模擬轉錄中
    done = threading.Event()
    t = threading.Thread(target=lambda: (tr.apply_settings("small", "cpu", "int8"), done.set()))
    t.start()
    assert not done.wait(0.2) and tr._loaded             # 還在等，舊模型不動
    tr._lock.release()
    t.join(2)
    assert done.is_set() and not tr._loaded and tr.settings.whisper_model == "small"
