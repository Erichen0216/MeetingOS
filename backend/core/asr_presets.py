"""
語音辨識模式：GPU / CPU 各三種（速度最快、平衡、準確度最高）

設定頁與第一次開啟的視窗由這裡取得選項；選擇後只寫入既有的 WHISPER_MODEL / WHISPER_DEVICE /
WHISPER_COMPUTE_TYPE，不另存「模式」——手動改過 .env 的設定若對不上任何模式，就顯示為自訂。

數字為實測（2026-12-04，i7-13700H 20 執行緒 + RTX 4050 Laptop / Iris Xe，台大 ML 課程）：
  正確率   = 1 − 混合錯誤率（34.6 分鐘完整課程）
  其餘為 5 分鐘即時模擬（連續講課、停頓 2 秒算說完），中位數：
  邊說邊出字 = 暫定文字落後說話多久
  說完出字   = 句子結束到正式文字出現（含等待停頓確認說完；以下一句開始時間近似句尾）
  佔用       = 模擬期間平均使用的 CPU 核心數
詳見 .claude/REPORT-2026-12-04-asr-presets.md。
"""

import os
from functools import lru_cache

from backend.core import openvino_whisper

GPU_COMPUTE = "int8_float16"
CPU_COMPUTE = "int8"

# 依執行緒數（邏輯處理器）推估跟不跟得上即時說話：實測機器 20 執行緒時，
# CPU 準確度最高約佔 5 核心、處理時間約為語音長度的一半；平衡約佔 3.4 核心。
# 以下門檻是由此推估（未在較弱的電腦實測），只用來提醒與建議，不會擋下選擇。
CPU_ACCURATE_MIN_THREADS = 12
CPU_BALANCED_MIN_THREADS = 8

# hardware: gpu / cpu
# level: CPU 為 fast / balanced / accurate；GPU 為 light / fast / accurate——
#   實測 NVIDIA 上三種模型出字速度差不多（small 每次運算 0.52 秒，反而比 turbo 的 0.48 秒慢），
#   差別主要在正確率與顯示卡記憶體，所以 GPU 的第三種是「省資源」而不是「平衡」
#   （準確度最高只比速度最快慢約 1 秒，即為建議的平衡選擇）
# nvidia_only: Intel 內顯無法執行（OpenVINO 版目前只有 Breeze）
PRESETS: list[dict] = [
    {
        "id": "gpu-light", "hardware": "gpu", "level": "light", "label": "省資源",
        "model": "small", "device": "cuda", "compute": GPU_COMPUTE, "nvidia_only": True,
        "accuracy": "約 81%", "live": "落後約 0.3 秒", "delay": "約 4.5 秒", "usage": "顯示卡記憶體最少",
        "download": "0.5 GB",
        "summary": "給顯示卡記憶體只有 2～4 GB 的舊顯示卡；錯字較多。",
    },
    {
        "id": "gpu-fast", "hardware": "gpu", "level": "fast", "label": "速度最快",
        "model": "large-v3-turbo", "device": "cuda", "compute": GPU_COMPUTE, "nvidia_only": True,
        "accuracy": "約 89%", "live": "落後約 0.4 秒", "delay": "約 3.5 秒", "usage": "顯示卡記憶體中等",
        "download": "1.6 GB",
        "summary": "出字最快；通用多語模型，台灣口音與中英夾雜不如 Breeze。",
    },
    {
        "id": "gpu-accurate", "hardware": "gpu", "level": "accurate", "label": "準確度最高",
        "model": "breeze-asr-25", "device": "cuda", "compute": GPU_COMPUTE, "nvidia_only": False,
        "accuracy": "約 95%", "live": "落後約 0.9 秒", "delay": "約 5 秒", "usage": "顯示卡記憶體最多",
        "download": "1.6 GB",
        "summary": "台灣口音、中英夾雜最準，只比速度最快慢約 1 秒。NVIDIA 與 Intel 內顯都能用。",
        # 只有 Intel 內顯時改顯示內顯的實測值（Iris Xe）
        "intel": {"live": "落後約 4 秒", "delay": "約 10 秒", "usage": "CPU 約 1 核心",
                  "summary": "台灣口音、中英夾雜最準；在 Intel 內顯上執行，幾乎不佔 CPU。"},
    },
    {
        "id": "cpu-fast", "hardware": "cpu", "level": "fast", "label": "速度最快",
        "model": "base", "device": "cpu", "compute": CPU_COMPUTE, "nvidia_only": False,
        "accuracy": "約 75%", "live": "落後約 0.6 秒", "delay": "約 4 秒", "usage": "約 3 核心", "download": "0.15 GB",
        "summary": "每次運算只有平衡的約 1/4，適合較舊或核心少的電腦；錯字最多。",
    },
    {
        "id": "cpu-balanced", "hardware": "cpu", "level": "balanced", "label": "平衡",
        "model": "small", "device": "cpu", "compute": CPU_COMPUTE, "nvidia_only": False,
        "accuracy": "約 81%", "live": "落後約 2.3 秒", "delay": "約 7 秒", "usage": "約 3.4 核心", "download": "0.5 GB",
        "summary": "一般筆電可順跑；專有名詞與英文常聽錯。",
    },
    {
        "id": "cpu-accurate", "hardware": "cpu", "level": "accurate", "label": "準確度最高",
        "model": "breeze-asr-25", "device": "cpu", "compute": CPU_COMPUTE, "nvidia_only": False,
        "accuracy": "約 95%", "live": "幾乎沒有", "delay": "約 13 秒", "usage": "約 5 核心", "download": "1.6 GB",
        "summary": "和顯示卡一樣準，但多半說完才整句出字，可能拖慢視訊會議軟體。",
    },
]

_GPU_DEVICES = {"cuda", "igpu"}


def match(model: str, device: str) -> str | None:
    """目前的模型 + 裝置對應到哪個模式；對不上（手動改過）回傳 None"""
    hardware = "gpu" if device in _GPU_DEVICES else "cpu" if device == "cpu" else None
    for p in PRESETS:
        if p["hardware"] == hardware and p["model"] == model:
            return p["id"]
    return None


def _cpu_name() -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:  # pragma: allowlist secret（Windows 登錄檔路徑，不是金鑰）
            return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
    except Exception:
        import platform
        return platform.processor() or "未知的 CPU"


@lru_cache(maxsize=1)
def detect_hardware() -> dict:
    """偵測 NVIDIA 顯示卡、Intel 內顯與 CPU（程式執行期間不會變，只偵測一次）"""
    nvidia = False
    try:
        import ctranslate2
        nvidia = ctranslate2.get_cuda_device_count() > 0
    except Exception:
        pass
    intel_name = None
    dev = openvino_whisper.intel_gpu()
    if dev:
        try:
            intel_name = openvino_whisper._core().get_property(dev, "FULL_DEVICE_NAME")
        except Exception:
            intel_name = "Intel 內顯"
    cpu = _cpu_name()
    low = cpu.lower()
    return {
        "nvidia": nvidia,
        "intel_gpu": dev is not None,
        "intel_gpu_name": intel_name,
        "cpu_name": cpu,
        "cpu_threads": os.cpu_count() or 1,
        "cpu_vendor": "intel" if "intel" in low else "amd" if "amd" in low else "other",
    }


def recommended_by_hardware(hw: dict) -> dict:
    """GPU / CPU 各自建議的模式：GPU → 準確度最高（沒有顯示卡為 None）；
    CPU → 依執行緒數選平衡或速度最快（準確度最高在 CPU 上出字太慢，不主動建議）"""
    return {
        "gpu": "gpu-accurate" if hw.get("nvidia") or hw.get("intel_gpu") else None,
        "cpu": "cpu-balanced" if hw.get("cpu_threads", 0) >= CPU_BALANCED_MIN_THREADS else "cpu-fast",
    }


def recommended(hw: dict) -> str:
    """整體建議：有顯示卡用 GPU，否則用 CPU 的建議模式"""
    by = recommended_by_hardware(hw)
    return by["gpu"] or by["cpu"]


def _availability(p: dict, hw: dict) -> tuple[bool, list[str]]:
    """這台電腦能不能用這個模式、要提醒什麼"""
    notes: list[str] = []
    threads = hw.get("cpu_threads", 0)
    if p["hardware"] == "gpu":
        if not hw.get("nvidia") and not hw.get("intel_gpu"):
            return False, ["沒有偵測到可用的顯示卡"]
        if not hw.get("nvidia"):
            if p["nvidia_only"]:
                return False, ["需要 NVIDIA 顯示卡（Intel 內顯只支援「準確度最高」）"]
            notes.append("沒有 NVIDIA 顯示卡，會用 Intel 內顯執行")
        return True, notes
    if p["level"] == "accurate":
        if threads < CPU_ACCURATE_MIN_THREADS:
            notes.append(f"這台 CPU 只有 {threads} 執行緒，可能跟不上說話速度，文字會越來越慢")
        if hw.get("cpu_vendor") == "amd":
            notes.append("AMD CPU 尚未實測（使用 Intel 的 OpenVINO 執行）")
    elif p["level"] == "balanced" and threads < CPU_BALANCED_MIN_THREADS:
        notes.append(f"這台 CPU 只有 {threads} 執行緒，可能跟不上，建議改用「速度最快」")
    return True, notes


def presets_for(hw: dict) -> list[dict]:
    """附上這台電腦能否使用（available）與提醒（notes）"""
    out = []
    intel_only = hw.get("intel_gpu") and not hw.get("nvidia")
    for p in PRESETS:
        available, notes = _availability(p, hw)
        item = {k: v for k, v in p.items() if k != "intel"}
        if intel_only and "intel" in p:
            item.update(p["intel"])
        out.append({**item, "available": available, "notes": notes})
    return out
