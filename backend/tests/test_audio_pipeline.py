"""
Audio Pipeline 單元測試
"""

import sys
import os
import numpy as np
import pytest

# 確保 backend 可被 import
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from backend.core.stt_quality_guard import STTQualityGuard


class TestSTTQualityGuard:
    """STTQualityGuard 品質守門員測試"""

    def setup_method(self):
        self.guard = STTQualityGuard()

    def _make_audio(self, duration=3.0, amplitude=0.5, sr=16000):
        """生成測試音訊"""
        t = np.linspace(0, duration, int(sr * duration), dtype=np.float32)
        return amplitude * np.sin(2 * np.pi * 440 * t)

    def _make_silent(self, duration=3.0, sr=16000):
        """生成靜音"""
        return np.zeros(int(sr * duration), dtype=np.float32)

    # ── 靜音偵測 ──────────────────────────

    def test_is_silent_with_silence(self):
        audio = self._make_silent()
        assert self.guard.is_silent(audio) is True

    def test_is_silent_with_speech(self):
        audio = self._make_audio(amplitude=0.3)
        assert self.guard.is_silent(audio) is False

    def test_is_silent_with_empty(self):
        audio = np.array([], dtype=np.float32)
        assert self.guard.is_silent(audio) is True

    def test_quiet_speech_is_not_silent(self):
        """小聲的語音（實測 TTS 音量 55% 經系統音訊錄到 rms≈0.0014）不可在轉錄前被丟棄"""
        audio = self._make_audio(amplitude=0.0014 * np.sqrt(2))   # 正弦波 rms = 振幅 / √2
        assert self.guard.is_silent(audio) is False

    # ── 幻覺偵測 ──────────────────────────

    def test_no_hallucination_on_normal_text(self):
        audio = self._make_audio()
        result = self.guard.detect_hallucination("這是一段正常的會議對話", audio)
        assert result == ""

    def test_repeat_hallucination(self):
        audio = self._make_audio()
        # 大量重複字元 — Whisper 幻覺常見模式
        text = "啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊"
        result = self.guard.detect_hallucination(text, audio)
        assert result == "repeat_hallucination"

    def test_volume_hallucination(self):
        audio = self._make_audio(duration=1.0)  # 1 秒音訊
        # 超長輸出（每秒 > 15 字）
        text = "這是一段非常非常非常非常非常非常非常非常長的文字輸出"
        result = self.guard.detect_hallucination(text, audio)
        assert result == "volume_hallucination"

    def test_no_hallucination_on_short_text(self):
        audio = self._make_audio()
        result = self.guard.detect_hallucination("好", audio)
        assert result == ""

    # ── 綜合品質檢查 ──────────────────────

    def test_check_passes_normal(self):
        audio = self._make_audio()
        result = self.guard.check("正常的會議對話", audio)
        assert result["passed"] is True
        assert result["issues"] == []
        assert result["text"] == "正常的會議對話"

    def test_check_fails_on_repeat(self):
        audio = self._make_audio()
        result = self.guard.check("啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊", audio)
        assert result["passed"] is False
        assert "repeat_hallucination" in result["issues"]
        assert result["text"] == ""

    def test_slow_inference_keeps_text(self):
        """轉錄很慢（弱 CPU 跑大模型）不是品質問題：保留文字，只提出警告。
        原本列為 timeout 整段丟棄，已經轉好的內容白白遺失"""
        audio = self._make_audio()
        result = self.guard.check("正常文字", audio, inference_time_sec=100.0)
        assert result["passed"] is True
        assert result["text"] == "正常文字"
        assert result["warnings"] == ["slow"]
        assert self.guard.check("正常文字", audio, inference_time_sec=1.0)["warnings"] == []

    def test_check_fails_on_silent_hallucination(self):
        audio = self._make_silent()
        result = self.guard.check("這不應該在靜音中出現的長文字", audio)
        assert result["passed"] is False
        assert "silent_hallucination" in result["issues"]

    def test_check_passes_silent_with_no_text(self):
        audio = self._make_silent()
        result = self.guard.check("", audio)
        assert result["passed"] is True


class TestAudioPipelineConfig:
    """AudioPipeline 設定與狀態測試"""

    def test_config_loads(self):
        from backend.config import Settings
        s = Settings()
        assert s.whisper_model == "breeze-asr-25"
        assert s.audio_sample_rate == 16000
        assert s.audio_chunk_duration_sec == 3.0

    def test_pipeline_creation(self):
        from backend.config import Settings
        from backend.core.audio_pipeline import AudioPipeline
        s = Settings(whisper_device="cpu")
        pipeline = AudioPipeline(s)
        assert pipeline._running is False
        assert pipeline.transcriber._loaded is False


class TestPromptEcho:
    """Whisper initial_prompt 回聲（幻覺）偵測"""

    PROMPT = "以下是一段會議記錄對話，請務必使用繁體中文（台灣）輸出。"

    @pytest.mark.parametrize("text", [
        "請務必使用繁體中文（台灣）輸出。",   # 實測原樣吐出
        " 請務必使用繁體中文）輸出。",        # 實測漏字變體
        "以下是一段會議記錄對話",
        "請務必使用繁體中文，請務必使用繁體中文，請務必使用繁體中文，",   # 實測重複吐出
        "請務必使用繁體中文，請務必使用繁體中文，輸出。",
    ])
    def test_detects_echo(self, text):
        from backend.core.audio_pipeline import is_prompt_echo
        assert is_prompt_echo(text, self.PROMPT) is True

    @pytest.mark.parametrize("text", [
        "大家好﹐今天的會議討論第三季預算﹐請小明下周五前完成報告。",
        "請大家使用中文發言",
        "好的",   # 過短不判定
        "記錄",   # 過短不判定
        "好的，我們開始吧，請務必使用繁體中文",   # 有子句不是 prompt → 保留
        "會議記錄，請大家下週一前交給我。",
    ])
    def test_keeps_real_speech(self, text):
        from backend.core.audio_pipeline import is_prompt_echo
        assert is_prompt_echo(text, self.PROMPT) is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestPipelineMeetingTime:
    """會議時間軸：暫停期間不計入"""

    def _pipeline(self, start):
        from backend.config import Settings
        from backend.core.audio_pipeline import AudioPipeline
        p = AudioPipeline(Settings(whisper_device="cpu"))
        p._meeting_start_time = start
        return p

    def test_elapsed_without_pause(self):
        p = self._pipeline(1000.0)
        assert p.elapsed(now=1030.0) == 30.0

    def test_elapsed_excludes_pause(self, monkeypatch):
        import backend.core.audio_pipeline as ap
        clock = {"t": 1010.0}
        monkeypatch.setattr(ap.time, "time", lambda: clock["t"])
        p = self._pipeline(1000.0)
        p.pause()                                   # 第 10 秒暫停
        clock["t"] = 1040.0
        assert p.elapsed() == 10.0                  # 暫停中時間停住
        p.resume()                                  # 暫停 30 秒後繼續
        clock["t"] = 1045.0
        assert p.elapsed() == 15.0                  # 10 + 5，不含暫停的 30 秒

    def test_multiple_pauses_and_idempotent_calls(self, monkeypatch):
        import backend.core.audio_pipeline as ap
        clock = {"t": 1000.0}
        monkeypatch.setattr(ap.time, "time", lambda: clock["t"])
        p = self._pipeline(1000.0)
        for pause_at, resume_at in [(1005.0, 1015.0), (1020.0, 1050.0)]:
            clock["t"] = pause_at
            p.pause(); p.pause()                    # 重複呼叫不重算
            clock["t"] = resume_at
            p.resume(); p.resume()
        clock["t"] = 1060.0
        assert p.elapsed() == 20.0                  # 60 秒 - 暫停 10 - 暫停 30


class TestPipelineStopDrain:
    """停止錄音時不可遺失佇列中的最後片段"""

    def _pipeline(self, results):
        import time as _time
        from backend.config import Settings
        from backend.core.audio_pipeline import AudioPipeline

        async def on_transcript(r):
            results.append(r.text)

        p = AudioPipeline(Settings(whisper_device="cpu"), on_transcript=on_transcript)
        p.transcriber.load = lambda: None

        def fake_transcribe(audio):
            _time.sleep(0.05)                      # 模擬推論耗時
            return (f"第{int(audio[0] * 10)}段", -0.1, "zh")

        p.transcriber.transcribe = fake_transcribe
        p.quality_guard.is_silent = lambda a: False
        p.quality_guard.check = lambda *a, **k: {"passed": True, "issues": [], "text": ""}
        return p

    @staticmethod
    def _chunk(n):
        return np.full(16000, n / 10, dtype=np.float32)

    def test_stop_drains_queued_chunks(self):
        import asyncio

        async def run():
            results = []
            p = self._pipeline(results)
            p.start(asyncio.get_running_loop())
            for n in (1, 2, 3):                     # 停止前一刻才送進佇列的片段
                p.push_chunk(self._chunk(n), "local_system", "系統音訊")
            await p.stop(drain=True)
            return results

        assert asyncio.run(run()) == ["第1段", "第2段", "第3段"]

    def test_slow_transcription_is_kept(self):
        """轉錄耗時超過上限（弱 CPU）：原本整段丟棄，現在保留文字"""
        import asyncio
        from backend.core.stt_quality_guard import STTQualityGuard

        async def run():
            results = []
            p = self._pipeline(results)
            p.quality_guard = STTQualityGuard()          # 用真正的品質檢查
            p.quality_guard.MAX_INFERENCE_SEC = 0.01     # 每段推論 0.05 秒 → 都算「很慢」
            p.start(asyncio.get_running_loop())
            for n in (1, 2):
                p.push_chunk(self._chunk(n), "local_system", "系統音訊")
            await p.stop(drain=True)
            return results

        assert asyncio.run(run()) == ["第1段", "第2段"]

    def test_forced_split_has_no_trailing_period(self):
        """強行切開的半句：原本結尾被補上「。」，句子在中間被斷開；以停頓結束的句子照常保留句號"""
        import asyncio

        async def run():
            results = []
            p = self._pipeline(results)
            p.transcriber.transcribe = lambda a: ("我們今天要討論的是預算。" if a[0] < 0.15 else "分配的問題。", -0.1, "zh")
            p.start(asyncio.get_running_loop())
            p.push_chunk(self._chunk(1), "local_system", "系統音訊", continues=True)
            p.push_chunk(self._chunk(2), "local_system", "系統音訊")
            await p.stop(drain=True)
            return results

        assert asyncio.run(run()) == ["我們今天要討論的是預算", "分配的問題。"]

    def test_shutdown_does_not_wait(self):
        import asyncio

        async def run():
            results = []
            p = self._pipeline(results)
            p.start(asyncio.get_running_loop())
            for n in (1, 2, 3):
                p.push_chunk(self._chunk(n), "local_system", "系統音訊")
            await p.stop(drain=False)
            return results

        assert len(asyncio.run(run())) < 3

    def test_new_session_does_not_inherit_old_chunks(self):
        import asyncio

        async def run():
            results = []
            p = self._pipeline(results)
            p.start(asyncio.get_running_loop())
            p.push_chunk(self._chunk(9), "local_system", "系統音訊")
            await p.stop(drain=False)               # 上一場留下未處理的片段
            results.clear()
            p.start(asyncio.get_running_loop())
            p.push_chunk(self._chunk(1), "local_system", "系統音訊")
            await p.stop(drain=True)
            return results

        assert asyncio.run(run()) == ["第1段"]


# ── 語音模型的載入與使用共用一把鎖（AGY 審查 2026-12-07）──────────────────────

def _fake_transcriber(monkeypatch, load_delay=0.0, transcribe_delay=0.0):
    import threading
    import time as _time
    from types import SimpleNamespace
    import backend.core.audio_pipeline as ap
    from backend.config import Settings
    monkeypatch.setattr(ap, "share_detection_encoding", lambda m: None)
    t = ap.WhisperTranscriber(Settings())
    t.settings.whisper_device = "cpu"
    t.settings.whisper_language = "zh"
    loads, in_use = [], threading.Event()

    class Model:
        def transcribe(self, audio, **kw):
            in_use.set()
            _time.sleep(transcribe_delay)
            return [], SimpleNamespace(language="zh")

    def fake_load(name):
        _time.sleep(load_delay)
        loads.append(name)
        t._model, t._model_name, t.device = Model(), name, "cpu"
    monkeypatch.setattr(t, "_load_openvino", lambda name, dev: False)
    monkeypatch.setattr(t, "_load_cpu", fake_load)
    return t, loads, in_use


def test_concurrent_load_loads_model_once(monkeypatch):
    """即時錄音與檔案轉錄同時載入：原本各載一份模型（約 1.6 GB）"""
    from concurrent.futures import ThreadPoolExecutor
    t, loads, _ = _fake_transcriber(monkeypatch, load_delay=0.2)
    with ThreadPoolExecutor(3) as ex:
        list(ex.map(lambda f: f(), [t.load, t.load, lambda: t.transcribe(np.zeros(1600, dtype=np.float32))]))
    assert len(loads) == 1


def test_switching_model_waits_for_transcription_in_progress(monkeypatch):
    """檔案轉錄正在使用模型時開始錄音並換了模型設定：換模型要等這段轉完，
    之後的轉錄自動載入新模型（原本模型可能在使用前被換成 None → AttributeError）"""
    import threading
    t, loads, in_use = _fake_transcriber(monkeypatch, transcribe_delay=0.3)
    t.load()
    errors = []

    def transcribe_twice():
        try:
            for _ in range(2):
                t.transcribe(np.zeros(1600, dtype=np.float32))
        except Exception as e:      # noqa: BLE001
            errors.append(e)
    th = threading.Thread(target=transcribe_twice)
    th.start()
    in_use.wait(2)
    assert t.apply_settings("small", "cpu", "int8") is True
    th.join(5)
    assert errors == []
    t.transcribe(np.zeros(1600, dtype=np.float32))     # 換模型後第一次使用：自動載入新模型
    assert t._loaded and loads[-1] == "small"


@pytest.mark.parametrize("name, repo, revision", [
    ("breeze-asr-25", "phate334/Breeze-ASR-25-int8-CT2", "94e2fbe7140d7b8094e47352ad0e8a338c4317c6"),  # pragma: allowlist secret
    ("small", "Systran/faster-whisper-small", "536b0662742c02347bc0e980a01041f333bce120"),  # pragma: allowlist secret
    ("base", "Systran/faster-whisper-base", "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66"),  # pragma: allowlist secret
    ("large-v3-turbo", "dropbox-dash/faster-whisper-large-v3-turbo", "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"),  # pragma: allowlist secret
    ("medium", "medium", None),          # 使用者自訂的名稱：照 faster-whisper 原本的方式
])
def test_models_are_downloaded_at_pinned_revision(monkeypatch, name, repo, revision):
    """設定頁提供的模型都固定版本：模型庫日後更新或被替換時，不會自動改用未驗證過的檔案"""
    import sys as _sys
    from types import ModuleType
    from backend.core import audio_pipeline as ap
    from backend.config import Settings
    calls = []
    fake = ModuleType("faster_whisper")
    fake.WhisperModel = lambda repo, **kw: calls.append((repo, kw["revision"])) or object()
    monkeypatch.setitem(_sys.modules, "faster_whisper", fake)
    t = ap.WhisperTranscriber(Settings())
    t._load_ct2(name, "cpu", "int8")
    assert calls == [(repo, revision)]
    assert t._model_name == name


def test_pinned_models_keep_whisper_text_handling():
    """固定版本的原版 Whisper 模型仍要加繁體提示詞、不套用 Breeze 的補標點"""
    from backend.core import audio_pipeline as ap
    for name in ap.PINNED_MODELS:
        assert name not in ap.MODEL_ALIASES
    assert not ap._is_large_model("small") and not ap._is_large_model("base")
    assert ap._is_large_model("large-v3-turbo")      # CPU 上仍改用 small


def test_embedding_model_is_pinned(monkeypatch):
    from backend.core import rag
    seen = {}

    class FakeEF:
        def __init__(self, **kw):
            seen.update(kw)

    class FakeClient:
        def get_or_create_collection(self, **kw):
            return "collection"
    monkeypatch.setattr(rag, "_collection", None)
    monkeypatch.setattr(rag, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(rag.embedding_functions, "SentenceTransformerEmbeddingFunction", FakeEF)
    assert rag._get_collection() == "collection"
    assert seen == {"model_name": "intfloat/multilingual-e5-base",
                    "revision": "d128750597153bb5987e10b1c3493a34e5a4502a"}  # pragma: allowlist secret
