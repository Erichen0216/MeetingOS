"""
語音辨識模式（GPU / CPU × 速度最快 / 平衡 / 準確度最高）：對應、建議、依硬體的可用性與提醒
"""

import pytest

from backend.core import asr_presets
from backend.core.asr_presets import PRESETS, match, presets_for, recommended, recommended_by_hardware


def hw(nvidia=False, intel_gpu=False, threads=20, vendor="intel"):
    return {"nvidia": nvidia, "intel_gpu": intel_gpu, "intel_gpu_name": "Intel Iris Xe" if intel_gpu else None,
            "cpu_name": "Test CPU", "cpu_threads": threads, "cpu_vendor": vendor}


def by_id(items):
    return {p["id"]: p for p in items}


def test_three_levels_for_each_hardware():
    """CPU：速度最快 / 平衡 / 準確度最高；GPU 上三種出字速度差不多，第三種為省資源"""
    levels = lambda side: sorted(p["level"] for p in PRESETS if p["hardware"] == side)
    assert levels("cpu") == ["accurate", "balanced", "fast"]
    assert levels("gpu") == ["accurate", "fast", "light"]


def test_every_preset_has_complete_description():
    for p in PRESETS:
        for k in ("label", "accuracy", "live", "delay", "usage", "download", "summary"):
            assert p[k] and "__" not in p[k], (p["id"], k)


def test_cpu_presets_use_int8_and_gpu_presets_use_int8_float16():
    for p in PRESETS:
        assert p["compute"] == ("int8" if p["hardware"] == "cpu" else "int8_float16"), p["id"]


@pytest.mark.parametrize("p", PRESETS, ids=lambda p: p["id"])
def test_preset_round_trips_through_saved_settings(p):
    assert match(p["model"], p["device"]) == p["id"]


def test_intel_gpu_device_counts_as_gpu_accurate():
    assert match("breeze-asr-25", "igpu") == "gpu-accurate"


@pytest.mark.parametrize("model, device", [("medium", "cuda"), ("large-v3", "cpu"), ("small", "mps")])
def test_hand_edited_settings_are_custom(model, device):
    assert match(model, device) is None


def test_recommendation_follows_hardware():
    assert recommended(hw(nvidia=True)) == "gpu-accurate"
    assert recommended(hw(intel_gpu=True)) == "gpu-accurate"
    assert recommended(hw(threads=20)) == "cpu-balanced"
    assert recommended(hw(threads=4)) == "cpu-fast"
    assert recommended_by_hardware(hw(threads=20)) == {"gpu": None, "cpu": "cpu-balanced"}


def test_intel_gpu_only_supports_accurate():
    """OpenVINO 版只有 Breeze：Intel 內顯只能選 GPU・準確度最高"""
    ps = by_id(presets_for(hw(intel_gpu=True)))
    assert not ps["gpu-light"]["available"] and not ps["gpu-fast"]["available"]
    assert ps["gpu-accurate"]["available"]
    assert any("Intel 內顯" in n for n in ps["gpu-accurate"]["notes"])
    intel_vals = next(p for p in PRESETS if p["id"] == "gpu-accurate")["intel"]
    for k, v in intel_vals.items():                          # 顯示內顯的實測值，不是 NVIDIA 的
        assert ps["gpu-accurate"][k] == v
    nv = by_id(presets_for(hw(nvidia=True, intel_gpu=True)))
    assert nv["gpu-accurate"]["live"] == "落後約 0.9 秒" and "intel" not in nv["gpu-accurate"]


def test_nvidia_has_all_gpu_presets_without_notes():
    ps = by_id(presets_for(hw(nvidia=True)))
    for i in ("gpu-light", "gpu-fast", "gpu-accurate"):
        assert ps[i]["available"] and ps[i]["notes"] == []


def test_no_gpu_disables_gpu_presets():
    ps = by_id(presets_for(hw()))
    assert not any(ps[i]["available"] for i in ("gpu-light", "gpu-fast", "gpu-accurate"))
    assert all(ps[i]["available"] for i in ("cpu-fast", "cpu-balanced", "cpu-accurate"))


def test_cpu_notes_depend_on_thread_count():
    strong = by_id(presets_for(hw(threads=20)))
    assert strong["cpu-accurate"]["notes"] == [] and strong["cpu-balanced"]["notes"] == []
    mid = by_id(presets_for(hw(threads=8)))
    assert any("8 執行緒" in n for n in mid["cpu-accurate"]["notes"]) and mid["cpu-balanced"]["notes"] == []
    weak = by_id(presets_for(hw(threads=4)))
    assert weak["cpu-balanced"]["notes"] and weak["cpu-fast"]["notes"] == []


def test_amd_cpu_accurate_is_flagged_untested():
    ps = by_id(presets_for(hw(vendor="amd")))
    assert any("AMD" in n for n in ps["cpu-accurate"]["notes"])


def test_detect_hardware_survives_missing_libraries(monkeypatch):
    """沒有 CUDA / OpenVINO 時不丟例外"""
    import ctranslate2
    asr_presets.detect_hardware.cache_clear()
    monkeypatch.setattr(ctranslate2, "get_cuda_device_count", lambda: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setattr(asr_presets.openvino_whisper, "intel_gpu", lambda: None)
    try:
        d = asr_presets.detect_hardware()
        assert d["nvidia"] is False and d["intel_gpu"] is False and d["cpu_threads"] >= 1
    finally:
        asr_presets.detect_hardware.cache_clear()
