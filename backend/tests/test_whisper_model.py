"""
Whisper 模型載入：具名模型（Breeze-ASR-25）與 CPU 的模型選擇（不下載、不載入真的模型）
"""

import faster_whisper
import numpy as np
import pytest

from backend.config import Settings
from backend.core.audio_pipeline import MODEL_ALIASES, WhisperTranscriber


@pytest.fixture
def loads(monkeypatch):
    """記錄 WhisperModel 的呼叫；fail_on 中的裝置載入時丟出例外（模擬沒有 CUDA）"""
    calls, fail_on = [], set()

    class FakeModel:
        def __init__(self, name, device="auto", compute_type="default", revision=None, **kw):
            calls.append((name, device, compute_type, revision))
            if device in fail_on:
                raise RuntimeError("CUDA driver not found")

        def encode(self, features):
            return features

        def detect_language(self, audio=None, features=None, **kw):
            return "zh", 1.0, []

    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeModel)
    return calls, fail_on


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
    calls, _ = loads
    _load("small")
    assert calls == [("small", "cuda", "int8_float16", None)]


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


@pytest.mark.parametrize("model", ["breeze-asr-25", "large-v3"])
def test_large_model_on_cpu_setting_uses_small(loads, model):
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
