import sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
"""
實驗 1：VRAM 壓力測試 (v2 — nvidia-smi 量測)
目標：找出 Whisper 各模型在 RTX 4050 (6GB) 上的 VRAM 實際佔用
方法：用 nvidia-smi 量測真實 GPU memory（ctranslate2 不走 torch.cuda）
"""

import gc
import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import psutil

RESULTS_DIR = Path(__file__).parent / "results"
RESULTS_DIR.mkdir(exist_ok=True)


def get_vram_mb() -> float:
    """用 nvidia-smi 取得當前 GPU memory used (MB)"""
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            text=True, timeout=5
        )
        return float(out.strip())
    except Exception:
        return 0.0


def get_gpu_info() -> dict:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free,driver_version",
             "--format=csv,noheader"],
            text=True, timeout=5
        )
        parts = [p.strip() for p in out.strip().split(",")]
        return {
            "gpu_name": parts[0],
            "vram_total": parts[1],
            "vram_used": parts[2],
            "vram_free": parts[3],
            "driver": parts[4],
        }
    except Exception as e:
        return {"error": str(e)}


def generate_fake_audio(duration_sec=3.0, sample_rate=16000):
    t = np.linspace(0, duration_sec, int(sample_rate * duration_sec), dtype=np.float32)
    signal = (
        0.3 * np.sin(2 * np.pi * 200 * t) +
        0.2 * np.sin(2 * np.pi * 500 * t) +
        0.1 * np.sin(2 * np.pi * 1200 * t) +
        0.05 * np.random.randn(len(t))
    ).astype(np.float32)
    return signal


# ── Phase A: 逐一載入各 Whisper 模型 ─────────────────

def test_whisper_model(model_size: str) -> dict:
    from faster_whisper import WhisperModel

    gc.collect()
    time.sleep(2)  # 等 GPU 釋放
    baseline = get_vram_mb()

    print(f"  Loading faster-whisper {model_size}...")
    start = time.time()
    try:
        model = WhisperModel(model_size, device="cuda", compute_type="float16")
        load_time = time.time() - start
        time.sleep(1)
        after_load = get_vram_mb()

        # 做 3 次推論確保穩定
        inf_times = []
        for i in range(3):
            audio = generate_fake_audio(3.0)
            t0 = time.time()
            segments, info = model.transcribe(audio, language="zh")
            text = " ".join(s.text for s in segments)
            inf_times.append(time.time() - t0)

        time.sleep(1)
        after_infer = get_vram_mb()

        result = {
            "model": f"whisper-{model_size}",
            "status": "OK",
            "load_time_sec": round(load_time, 2),
            "vram_baseline_mb": round(baseline, 1),
            "vram_after_load_mb": round(after_load, 1),
            "vram_after_infer_mb": round(after_infer, 1),
            "vram_model_mb": round(after_infer - baseline, 1),
            "inference_avg_ms": round(np.mean(inf_times) * 1000, 1),
            "inference_times_ms": [round(t * 1000, 1) for t in inf_times],
            "sample_output": text[:100] if text else "(empty)",
        }
        del model
        gc.collect()
        time.sleep(2)
        after_cleanup = get_vram_mb()
        result["vram_after_cleanup_mb"] = round(after_cleanup, 1)
        result["vram_released_mb"] = round(after_infer - after_cleanup, 1)
        return result

    except Exception as e:
        gc.collect()
        return {
            "model": f"whisper-{model_size}",
            "status": f"FAIL: {type(e).__name__}: {e}",
            "vram_baseline_mb": round(baseline, 1),
        }


# ── Phase B: 持續推論 VRAM 洩漏 ──────────────────────

def test_sustained(model_size: str, duration_min: float = 2.0) -> dict:
    from faster_whisper import WhisperModel

    gc.collect()
    time.sleep(2)
    baseline = get_vram_mb()

    print(f"  Loading whisper {model_size} for {duration_min} min sustained test...")
    try:
        model = WhisperModel(model_size, device="cuda", compute_type="float16")
    except Exception as e:
        return {"test": f"sustained-{model_size}", "status": f"FAIL on load: {e}"}

    time.sleep(1)
    after_load = get_vram_mb()
    vram_timeline = []
    successful = 0
    start = time.time()
    end_time = start + (duration_min * 60)

    while time.time() < end_time:
        audio = generate_fake_audio(3.0)
        t0 = time.time()
        try:
            segments, _ = model.transcribe(audio, language="zh")
            _ = list(segments)
        except Exception:
            continue
        inf_ms = round((time.time() - t0) * 1000)
        successful += 1

        if successful % 5 == 0:
            vram_now = get_vram_mb()
            elapsed = round(time.time() - start, 1)
            vram_timeline.append({"elapsed_sec": elapsed, "vram_mb": vram_now, "inf_ms": inf_ms})
            print(f"    [{elapsed:.0f}s] VRAM: {vram_now:.0f} MB, inf: {inf_ms} ms, ok: {successful}")

    del model
    gc.collect()
    time.sleep(2)

    if len(vram_timeline) >= 2:
        vram_start = vram_timeline[0]["vram_mb"]
        vram_end = vram_timeline[-1]["vram_mb"]
        vram_max = max(v["vram_mb"] for v in vram_timeline)
        leak = vram_end - vram_start
    else:
        vram_start = vram_end = vram_max = leak = 0

    avg_inf = round(np.mean([v["inf_ms"] for v in vram_timeline])) if vram_timeline else 0

    return {
        "test": f"sustained-{model_size}",
        "status": "OK",
        "duration_min": duration_min,
        "total_inferences": successful,
        "vram_baseline_mb": round(baseline, 1),
        "vram_after_load_mb": round(after_load, 1),
        "vram_model_mb": round(after_load - baseline, 1),
        "vram_max_mb": round(vram_max, 1),
        "vram_leak_mb": round(leak, 1),
        "avg_inference_ms": avg_inf,
        "vram_timeline_sampled": vram_timeline[:3] + (["..."] if len(vram_timeline) > 6 else []) + vram_timeline[-3:],
    }


# ── Phase C: 兩模型同時載入 (小 + 大) ────────────────

def test_coexist(sizes: list) -> dict:
    """嘗試同時載入多個 Whisper 模型看 OOM"""
    from faster_whisper import WhisperModel

    gc.collect()
    time.sleep(2)
    baseline = get_vram_mb()

    print(f"  Co-loading: {' + '.join(sizes)}...")
    models = []
    vram_steps = [{"step": "baseline", "vram_mb": round(baseline, 1)}]

    for size in sizes:
        try:
            m = WhisperModel(size, device="cuda", compute_type="float16")
            models.append((size, m))
            time.sleep(1)
            v = get_vram_mb()
            vram_steps.append({"step": f"after_{size}", "vram_mb": round(v, 1)})
            print(f"    Loaded {size} -> VRAM: {v:.0f} MB (+{v - baseline:.0f} from baseline)")
        except Exception as e:
            vram_steps.append({"step": f"OOM_{size}", "vram_mb": round(get_vram_mb(), 1), "error": str(e)})
            print(f"    OOM loading {size}: {e}")
            break

    # 嘗試用所有已載入模型各做一次推論
    for size, m in models:
        try:
            audio = generate_fake_audio(3.0)
            segs, _ = m.transcribe(audio, language="zh")
            _ = list(segs)
            v = get_vram_mb()
            print(f"    Inference with {size} -> VRAM: {v:.0f} MB")
            vram_steps.append({"step": f"infer_{size}", "vram_mb": round(v, 1)})
        except Exception as e:
            vram_steps.append({"step": f"infer_fail_{size}", "error": str(e)})

    for _, m in models:
        del m
    gc.collect()
    time.sleep(2)
    final = get_vram_mb()
    vram_steps.append({"step": "cleanup", "vram_mb": round(final, 1)})

    return {
        "test": f"coexist-{'_'.join(sizes)}",
        "status": "OK" if len(models) == len(sizes) else f"OOM after {len(models)}/{len(sizes)}",
        "models_loaded": len(models),
        "models_target": len(sizes),
        "peak_vram_mb": round(max(s["vram_mb"] for s in vram_steps if "vram_mb" in s), 1),
        "steps": vram_steps,
    }


# ── Main ─────────────────────────────────────────────

def main():
    print("=" * 60)
    print("Experiment 1: VRAM Pressure Test (nvidia-smi)")
    print("=" * 60)

    gpu = get_gpu_info()
    sys_info = {
        "timestamp": datetime.now().isoformat(),
        "cpu_cores": psutil.cpu_count(),
        "ram_total_gb": round(psutil.virtual_memory().total / 1024**3, 1),
        "ram_available_gb": round(psutil.virtual_memory().available / 1024**3, 1),
        **gpu,
    }
    print(f"\nSystem: {gpu.get('gpu_name', 'N/A')} | VRAM: {gpu.get('vram_total', 'N/A')}")
    print(f"RAM: {sys_info['ram_total_gb']} GB | Idle VRAM used: {get_vram_mb()} MB")

    results = {"system_info": sys_info, "tests": []}

    # ── Phase A ──
    print(f"\n{'='*40}")
    print("Phase A: Individual model VRAM measurement")
    print(f"{'='*40}")

    for size in ["tiny", "small", "medium", "large-v3"]:
        print(f"\n[A] Whisper {size}:")
        r = test_whisper_model(size)
        results["tests"].append(r)
        if "vram_model_mb" in r:
            print(f"  => VRAM used: {r['vram_model_mb']} MB | "
                  f"Inference avg: {r.get('inference_avg_ms', '?')} ms | "
                  f"Released: {r.get('vram_released_mb', '?')} MB")
        else:
            print(f"  => {r['status']}")

    # ── Phase B ──
    print(f"\n{'='*40}")
    print("Phase B: Sustained inference (2 min) — VRAM leak check")
    print(f"{'='*40}")

    print(f"\n[B] Whisper small sustained:")
    r = test_sustained("small", duration_min=2.0)
    results["tests"].append(r)
    print(f"  => Leak: {r.get('vram_leak_mb', '?')} MB | "
          f"Peak: {r.get('vram_max_mb', '?')} MB | "
          f"Avg inf: {r.get('avg_inference_ms', '?')} ms | "
          f"Total: {r.get('total_inferences', '?')} inferences")

    # ── Phase C ──
    print(f"\n{'='*40}")
    print("Phase C: Co-loading multiple models (OOM boundary)")
    print(f"{'='*40}")

    for combo in [["tiny", "small"], ["small", "medium"], ["small", "large-v3"]]:
        print(f"\n[C] Co-load: {' + '.join(combo)}:")
        r = test_coexist(combo)
        results["tests"].append(r)
        print(f"  => Loaded: {r['models_loaded']}/{r['models_target']} | "
              f"Peak VRAM: {r['peak_vram_mb']} MB | {r['status']}")

    # ── Save ──
    fpath = RESULTS_DIR / f"exp1_vram_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)

    # ── Summary ──
    print(f"\n{'='*60}")
    print("SUMMARY")
    print(f"{'='*60}")
    for t in results["tests"]:
        name = t.get("model") or t.get("test")
        status = t.get("status", "?")
        vram = t.get("vram_model_mb") or t.get("peak_vram_mb") or "-"
        print(f"  {name:35s} | {str(status):25s} | VRAM: {vram} MB")

    print(f"\nResults saved: {fpath}")


if __name__ == "__main__":
    main()
