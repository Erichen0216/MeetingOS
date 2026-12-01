import sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
"""
實驗 4：Whisper 長跑穩定性測試 (v2 — nvidia-smi)
目標：確認 faster-whisper 能穩定跑完一場會議
量測：卡死次數、幻覺次數、VRAM 趨勢、推論延遲穩定性

用法：
  python exp4_whisper_stability.py                    # 預設 small, 10 分鐘
  python exp4_whisper_stability.py --model medium --duration 30
  python exp4_whisper_stability.py --model small --duration 60   # 完整 1 小時
"""

import gc
import json
import subprocess
import time
import argparse
from datetime import datetime
from pathlib import Path

import numpy as np
import psutil

RESULTS_DIR = Path(__file__).parent / "results"
RESULTS_DIR.mkdir(exist_ok=True)


def get_vram_mb() -> float:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            text=True, timeout=5
        )
        return float(out.strip())
    except Exception:
        return 0.0


class STTQualityGuard:
    """Whisper output quality detector (from arch 13.4)"""
    MAX_REPEAT_RATIO = 0.5
    MAX_OUTPUT_RATIO = 10.0
    MIN_INPUT_ENERGY = 0.001

    def is_hallucination(self, text: str, audio: np.ndarray) -> str:
        if not text or len(text.strip()) < 2:
            return ""
        chars = list(text.strip())
        if len(chars) >= 4:
            bigrams = [f"{chars[i]}{chars[i+1]}" for i in range(len(chars) - 1)]
            if bigrams:
                most_common = max(bigrams.count(bg) for bg in set(bigrams))
                if most_common / len(bigrams) > self.MAX_REPEAT_RATIO:
                    return "repeat"
        audio_sec = len(audio) / 16000
        if len(text) / max(audio_sec, 0.1) > self.MAX_OUTPUT_RATIO:
            return "volume"
        return ""

    def is_silent(self, audio: np.ndarray) -> bool:
        return float(np.sqrt(np.mean(audio ** 2))) < self.MIN_INPUT_ENERGY


def generate_audio(duration_sec=3.0, sr=16000, seg_id=0):
    t = np.linspace(0, duration_sec, int(sr * duration_sec), dtype=np.float32)
    f0 = 150 + (seg_id * 17) % 200
    f1 = 400 + (seg_id * 31) % 800
    signal = (
        0.3 * np.sin(2 * np.pi * f0 * t) +
        0.2 * np.sin(2 * np.pi * f1 * t) +
        0.1 * np.sin(2 * np.pi * f1 * 2 * t) +
        0.04 * np.random.randn(len(t))
    ).astype(np.float32)
    # Every 20th segment: near-silence (tests silent hallucination)
    if seg_id % 20 == 0:
        signal *= 0.0005
    return signal


def run_test(model_size="small", duration_min=10.0, timeout_sec=15.0):
    from faster_whisper import WhisperModel

    print(f"\n{'='*60}")
    print(f"Experiment 4: Whisper Stability ({model_size}, {duration_min} min)")
    print(f"{'='*60}")
    print(f"Timeout threshold: {timeout_sec}s per inference")

    gc.collect()
    time.sleep(2)
    baseline_vram = get_vram_mb()
    print(f"Baseline VRAM: {baseline_vram} MB")

    print(f"Loading faster-whisper {model_size}...")
    t0 = time.time()
    model = WhisperModel(model_size, device="cuda", compute_type="float16")
    load_sec = time.time() - t0
    time.sleep(1)
    loaded_vram = get_vram_mb()
    model_vram = loaded_vram - baseline_vram
    print(f"Loaded in {load_sec:.1f}s | Model VRAM: {model_vram:.0f} MB")

    guard = STTQualityGuard()

    stats = {
        "model_size": model_size,
        "duration_target_min": duration_min,
        "timeout_sec": timeout_sec,
        "baseline_vram_mb": baseline_vram,
        "model_vram_mb": round(model_vram, 1),
        "load_time_sec": round(load_sec, 1),
        "total": 0, "success": 0, "timeouts": 0,
        "hallucinations": {"repeat": 0, "volume": 0},
        "silent_skips": 0, "errors": [],
        "vram_timeline": [], "latency_timeline": [],
    }

    start = time.time()
    end = start + duration_min * 60
    seg_id = 0

    print(f"\nRunning sustained inference (3s audio chunks)...")
    print("-" * 60)

    while time.time() < end:
        seg_id += 1
        elapsed = time.time() - start
        audio = generate_audio(3.0, seg_id=seg_id)

        if guard.is_silent(audio):
            stats["silent_skips"] += 1
            continue

        stats["total"] += 1
        t0 = time.time()
        text = ""
        timed_out = False

        try:
            segments, _ = model.transcribe(audio, language="zh", beam_size=5, vad_filter=True)
            collected = []
            for s in segments:
                if time.time() - t0 > timeout_sec:
                    timed_out = True
                    break
                collected.append(s.text)
            text = " ".join(collected)
        except Exception as e:
            stats["errors"].append({"seg": seg_id, "at_sec": round(elapsed, 1), "err": str(e)})
            continue

        inf_ms = round((time.time() - t0) * 1000)

        if timed_out or inf_ms > timeout_sec * 1000:
            stats["timeouts"] += 1
            print(f"  [TIMEOUT] [{elapsed:.0f}s] {inf_ms} ms")
            continue

        h = guard.is_hallucination(text, audio)
        if h:
            stats["hallucinations"][h] = stats["hallucinations"].get(h, 0) + 1
            if stats["total"] <= 500 or stats["total"] % 50 == 0:  # don't spam
                print(f"  [HALLUCIN] [{elapsed:.0f}s] type={h}: {text[:40]}")
            continue

        stats["success"] += 1
        stats["latency_timeline"].append(inf_ms)

        # Sample VRAM every ~10s
        if seg_id % 5 == 0:
            vram = get_vram_mb()
            stats["vram_timeline"].append({"sec": round(elapsed, 1), "vram_mb": vram})

        # Print status every ~30s
        if seg_id % 15 == 0:
            vram = get_vram_mb()
            total_h = sum(stats["hallucinations"].values())
            print(f"  [{elapsed:.0f}s] VRAM={vram:.0f}MB | inf={inf_ms}ms | "
                  f"ok={stats['success']}/{stats['total']} | "
                  f"halluc={total_h} | timeout={stats['timeouts']}")

    # ── Cleanup & analyze ──
    del model
    gc.collect()
    time.sleep(2)

    actual_min = round((time.time() - start) / 60, 1)
    stats["actual_duration_min"] = actual_min

    # VRAM analysis
    vt = stats["vram_timeline"]
    if len(vt) >= 2:
        stats["vram_start_mb"] = vt[0]["vram_mb"]
        stats["vram_end_mb"] = vt[-1]["vram_mb"]
        stats["vram_max_mb"] = max(v["vram_mb"] for v in vt)
        stats["vram_leak_mb"] = round(vt[-1]["vram_mb"] - vt[0]["vram_mb"], 1)

    # Latency analysis
    lt = stats["latency_timeline"]
    if lt:
        stats["latency"] = {
            "mean_ms": round(np.mean(lt), 1),
            "median_ms": round(np.median(lt), 1),
            "p95_ms": round(np.percentile(lt, 95), 1),
            "p99_ms": round(np.percentile(lt, 99), 1),
            "max_ms": max(lt),
            "min_ms": min(lt),
        }

    # Rates
    total = max(stats["total"], 1)
    stats["success_rate_pct"] = round(stats["success"] / total * 100, 1)
    stats["halluc_rate_pct"] = round(sum(stats["hallucinations"].values()) / total * 100, 1)
    stats["timeout_rate_pct"] = round(stats["timeouts"] / total * 100, 1)

    # Trim large timelines for JSON
    if len(stats["latency_timeline"]) > 20:
        stats["latency_timeline"] = stats["latency_timeline"][:10] + ["..."] + stats["latency_timeline"][-10:]
    if len(stats["vram_timeline"]) > 20:
        stats["vram_timeline"] = stats["vram_timeline"][:5] + ["..."] + stats["vram_timeline"][-5:]

    # ── Verdict ──
    verdicts = []
    passed = True
    if stats["timeouts"] > 0:
        verdicts.append(f"FAIL: {stats['timeouts']} timeouts (target: 0)")
        passed = False
    else:
        verdicts.append("PASS: 0 timeouts")

    if stats["halluc_rate_pct"] > 1.0:
        verdicts.append(f"FAIL: halluc rate {stats['halluc_rate_pct']}% (target: <1%)")
        passed = False
    else:
        verdicts.append(f"PASS: halluc rate {stats['halluc_rate_pct']}%")

    leak = stats.get("vram_leak_mb", 0)
    if abs(leak) > 200:
        verdicts.append(f"FAIL: VRAM leak {leak} MB (target: <200MB)")
        passed = False
    else:
        verdicts.append(f"PASS: VRAM leak {leak} MB")

    stats["passed"] = passed
    stats["verdicts"] = verdicts

    # Print
    print(f"\n{'='*60}")
    print(f"RESULTS ({model_size}, {actual_min} min)")
    print(f"{'='*60}")
    print(f"  Total inferences:  {stats['total']}")
    print(f"  Success rate:      {stats['success_rate_pct']}%")
    print(f"  Timeouts:          {stats['timeouts']} ({stats['timeout_rate_pct']}%)")
    print(f"  Hallucinations:    {sum(stats['hallucinations'].values())} ({stats['halluc_rate_pct']}%)")
    print(f"    repeat: {stats['hallucinations'].get('repeat', 0)}")
    print(f"    volume: {stats['hallucinations'].get('volume', 0)}")
    print(f"  VRAM leak:         {stats.get('vram_leak_mb', 'N/A')} MB")
    print(f"  VRAM peak:         {stats.get('vram_max_mb', 'N/A')} MB")
    if "latency" in stats:
        la = stats["latency"]
        print(f"  Latency mean:      {la['mean_ms']} ms")
        print(f"  Latency p95:       {la['p95_ms']} ms")
        print(f"  Latency max:       {la['max_ms']} ms")

    print(f"\nVerdict: {'PASS' if passed else 'FAIL'}")
    for v in verdicts:
        print(f"  {v}")

    fpath = RESULTS_DIR / f"exp4_stability_{model_size}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)
    print(f"\nSaved: {fpath}")
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="small")
    parser.add_argument("--duration", type=float, default=10.0, help="minutes")
    parser.add_argument("--timeout", type=float, default=15.0, help="seconds per inference")
    args = parser.parse_args()
    run_test(args.model, args.duration, args.timeout)
