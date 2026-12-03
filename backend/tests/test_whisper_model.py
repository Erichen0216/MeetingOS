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
