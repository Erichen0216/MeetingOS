"""
實驗 5：Whisper CPU vs GPU 延遲基準測試
目的：測量 whisper-small 在 CPU (int8) 和 GPU (float16) 上的推論延遲差異，
      幫助決定「邊打遊戲邊錄音」場景下是否適合用 CPU。

測試項目：
  - 3 秒 / 5 秒 / 10 秒合成語音的轉錄延遲
  - RAM / VRAM 佔用
  - 10 次平均延遲 + 標準差
"""

import gc
import io
import os
import sys
import json
import time
import subprocess
import statistics
from datetime import datetime
from pathlib import Path

import numpy as np

# 修正 Windows 編碼
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

RESULTS_DIR = Path(__file__).parent / "results"
RESULTS_DIR.mkdir(exist_ok=True)


def get_system_ram_mb():
    """取得目前 Python 程序的 RAM 使用量 (MB)"""
    try:
        import psutil
        proc = psutil.Process(os.getpid())
        return round(proc.memory_info().rss / 1024 / 1024, 1)
    except ImportError:
        return 0.0


def get_vram_mb():
    """取得 GPU VRAM 使用量 (MB)"""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        return float(result.stdout.strip().split("\n")[0])
    except Exception:
        return 0.0


def generate_test_audio(duration_sec: float, sr: int = 16000) -> np.ndarray:
    """
    生成模擬語音的測試音訊。
    使用多頻率疊加 + 噪音，比純正弦波更接近真實語音的頻譜。
    """
    t = np.linspace(0, duration_sec, int(sr * duration_sec), dtype=np.float32)
    # 多頻率疊加模擬人聲
    audio = (
        0.3 * np.sin(2 * np.pi * 200 * t) +  # 基頻
        0.2 * np.sin(2 * np.pi * 400 * t) +  # 第一泛音
        0.1 * np.sin(2 * np.pi * 800 * t) +  # 第二泛音
        0.05 * np.sin(2 * np.pi * 1600 * t)  # 高頻
    )
    # 加一點噪音
    noise = np.random.normal(0, 0.02, len(t)).astype(np.float32)
    audio = audio + noise
    # 正規化
    audio = audio / np.max(np.abs(audio)) * 0.8
    return audio


def benchmark_single(model, audio: np.ndarray, language: str = "zh") -> dict:
    """執行單次轉錄並回傳結果"""
    t0 = time.perf_counter()
    # ⚠️ 關閉 VAD filter — 合成音訊會被 VAD 跳過，導致假的低延遲
    # 實際應用中會開啟 VAD，但基準測試需要強制 Whisper 跑完整個 decoder
    segments, info = model.transcribe(
        audio,
        language=language,
        beam_size=5,
        vad_filter=False,
    )
    # 強制消耗 generator
    text_parts = []
    for seg in segments:
        text_parts.append(seg.text)
    elapsed = time.perf_counter() - t0
    text = " ".join(text_parts).strip()
    return {
        "latency_ms": round(elapsed * 1000, 1),
        "text": text,
        "text_len": len(text),
    }


def run_benchmark(device: str, compute_type: str, model_name: str = "small",
                  durations: list = None, rounds: int = 10) -> dict:
    """
    對指定裝置 (cpu/cuda) 執行完整基準測試。
    """
    if durations is None:
        durations = [3.0, 5.0, 10.0]

    print(f"\n{'='*60}")
    print(f"  Whisper-{model_name} on {device.upper()} ({compute_type})")
    print(f"  Rounds: {rounds} | Durations: {durations}")
    print(f"{'='*60}")

    # 測量載入前的基線
    ram_before = get_system_ram_mb()
    vram_before = get_vram_mb()

    # 載入模型
    from faster_whisper import WhisperModel

    print(f"\n[1/3] 載入模型...")
    t_load_start = time.perf_counter()
    model = WhisperModel(
        model_name,
        device=device,
        compute_type=compute_type,
    )
    t_load = time.perf_counter() - t_load_start

    ram_after = get_system_ram_mb()
    vram_after = get_vram_mb()

    print(f"  載入耗時: {t_load:.2f}s")
    print(f"  RAM:  {ram_before:.0f} → {ram_after:.0f} MB (Δ {ram_after - ram_before:.0f} MB)")
    print(f"  VRAM: {vram_before:.0f} → {vram_after:.0f} MB (Δ {vram_after - vram_before:.0f} MB)")

    result = {
        "device": device,
        "compute_type": compute_type,
        "model": model_name,
        "load_time_sec": round(t_load, 2),
        "ram_delta_mb": round(ram_after - ram_before, 1),
        "vram_delta_mb": round(vram_after - vram_before, 1),
        "benchmarks": {},
    }

    # 暖機 (第一次推論通常會慢)
    print(f"\n[2/3] 暖機中...")
    warmup_audio = generate_test_audio(2.0)
    benchmark_single(model, warmup_audio)
    print(f"  暖機完成。")

    # 正式測試
    print(f"\n[3/3] 正式測試...")
    for dur in durations:
        audio = generate_test_audio(dur)
        latencies = []
        texts = []

        for r in range(rounds):
            res = benchmark_single(model, audio)
            latencies.append(res["latency_ms"])
            texts.append(res["text"])
            sys.stdout.write(f"\r  Duration={dur}s | Round {r+1}/{rounds} | "
                           f"Latency={res['latency_ms']:.0f}ms")
            sys.stdout.flush()

        avg = statistics.mean(latencies)
        std = statistics.stdev(latencies) if len(latencies) > 1 else 0
        p95 = sorted(latencies)[int(len(latencies) * 0.95)]
        min_lat = min(latencies)
        max_lat = max(latencies)
        rtf = avg / (dur * 1000)  # Real-Time Factor

        bench = {
            "audio_duration_sec": dur,
            "rounds": rounds,
            "avg_ms": round(avg, 1),
            "std_ms": round(std, 1),
            "min_ms": round(min_lat, 1),
            "max_ms": round(max_lat, 1),
            "p95_ms": round(p95, 1),
            "rtf": round(rtf, 4),
            "sample_text": texts[-1][:100],
        }
        result["benchmarks"][f"{dur}s"] = bench

        status = "✅" if rtf < 1.0 else "⚠️"
        print(f"\n  {status} {dur}s: avg={avg:.0f}ms  std={std:.0f}ms  "
              f"p95={p95:.0f}ms  RTF={rtf:.3f}")

    # 清理
    del model
    gc.collect()

    return result


def main():
    print("╔══════════════════════════════════════════════════╗")
    print("║   實驗 5：Whisper CPU vs GPU 延遲基準測試       ║")
    print("╚══════════════════════════════════════════════════╝")

    all_results = {
        "experiment": "exp5_cpu_vs_gpu_latency",
        "timestamp": datetime.now().isoformat(),
        "configs": [],
    }

    # ── Test 1: CPU int8 ──────────────────────
    try:
        cpu_result = run_benchmark(
            device="cpu",
            compute_type="int8",
            model_name="small",
            durations=[3.0, 5.0, 10.0],
            rounds=10,
        )
        all_results["configs"].append(cpu_result)
    except Exception as e:
        print(f"\n❌ CPU 測試失敗: {e}")

    # ── Test 2: GPU float16 ──────────────────
    try:
        import torch
        if torch.cuda.is_available():
            gpu_result = run_benchmark(
                device="cuda",
                compute_type="float16",
                model_name="small",
                durations=[3.0, 5.0, 10.0],
                rounds=10,
            )
            all_results["configs"].append(gpu_result)
        else:
            print("\n⚠️ CUDA 不可用，跳過 GPU 測試。")
    except ImportError:
        print("\n⚠️ torch 未安裝，跳過 GPU 測試。")
    except Exception as e:
        print(f"\n❌ GPU 測試失敗: {e}")

    # ── 比較表 ────────────────────────────────
    if len(all_results["configs"]) >= 2:
        print(f"\n\n{'='*60}")
        print(f"  📊 CPU vs GPU 比較表")
        print(f"{'='*60}")
        cpu = all_results["configs"][0]
        gpu = all_results["configs"][1]

        print(f"\n  {'項目':<20} {'CPU (int8)':<18} {'GPU (float16)':<18} {'倍率':<10}")
        print(f"  {'─'*20} {'─'*18} {'─'*18} {'─'*10}")
        print(f"  {'模型載入':<20} {cpu['load_time_sec']:<18.2f} {gpu['load_time_sec']:<18.2f}")
        print(f"  {'RAM Δ':<20} {cpu['ram_delta_mb']:<18.1f} {gpu['ram_delta_mb']:<18.1f}")
        print(f"  {'VRAM Δ':<20} {cpu['vram_delta_mb']:<18.1f} {gpu['vram_delta_mb']:<18.1f}")

        for dur in ["3.0s", "5.0s", "10.0s"]:
            if dur in cpu["benchmarks"] and dur in gpu["benchmarks"]:
                c = cpu["benchmarks"][dur]["avg_ms"]
                g = gpu["benchmarks"][dur]["avg_ms"]
                ratio = c / g if g > 0 else 0
                print(f"  {dur + ' avg latency':<20} {c:<18.0f} {g:<18.0f} {ratio:<10.1f}x")

    # 存檔
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = RESULTS_DIR / f"exp5_cpu_gpu_{ts}.json"
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(all_results, f, ensure_ascii=False, indent=2)
    print(f"\n📁 結果已儲存: {output_path}")

    # 結論
    if all_results["configs"]:
        cpu_data = all_results["configs"][0]
        if "3.0s" in cpu_data["benchmarks"]:
            avg_3s = cpu_data["benchmarks"]["3.0s"]["avg_ms"]
            rtf = cpu_data["benchmarks"]["3.0s"]["rtf"]
            print(f"\n💡 結論:")
            print(f"   CPU (int8) 轉錄 3 秒音訊平均 {avg_3s:.0f}ms (RTF={rtf:.3f})")
            if rtf < 0.5:
                print(f"   → 非常快！即時轉錄完全沒問題 🚀")
            elif rtf < 1.0:
                print(f"   → 可以即時，但延遲稍高，字幕會慢 {avg_3s/1000:.1f} 秒顯示")
            else:
                print(f"   → ⚠️ RTF > 1 表示轉錄速度跟不上講話速度，"
                      f"建議改用 tiny 模型或增加 chunk 長度")


if __name__ == "__main__":
    main()
