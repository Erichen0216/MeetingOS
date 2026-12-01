import sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
"""
實驗 2：多人並發 STT 吞吐量測試
目標：找出 N 人同時說話時的崩潰點
方法：模擬 1/2/3/4 人同時發送音訊 chunk 給同一個 Whisper 實例

量測：
  (a) 平均推論延遲
  (b) 佇列深度 / 排隊等待時間
  (c) chunk 丟棄率
  (d) VRAM 峰值
  (e) 是否 OOM

硬體：RTX 4050 Laptop (6 GB VRAM)
"""

import asyncio
import gc
import json
import subprocess
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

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


def generate_speech_audio(duration_sec=3.0, sr=16000, speaker_id=0):
    """Generate varied synthetic audio per speaker"""
    t = np.linspace(0, duration_sec, int(sr * duration_sec), dtype=np.float32)
    f0 = 120 + speaker_id * 40  # different base freq per speaker
    signal = (
        0.35 * np.sin(2 * np.pi * f0 * t) +
        0.25 * np.sin(2 * np.pi * f0 * 2 * t) +
        0.15 * np.sin(2 * np.pi * f0 * 3 * t) +
        0.10 * np.sin(2 * np.pi * (f0 * 5) * t) +
        0.05 * np.random.randn(len(t))
    ).astype(np.float32)
    return signal


@dataclass
class SpeakerStats:
    speaker_id: int
    chunks_submitted: int = 0
    chunks_completed: int = 0
    chunks_dropped: int = 0
    total_inference_ms: float = 0
    total_wait_ms: float = 0
    inference_times: list = field(default_factory=list)
    wait_times: list = field(default_factory=list)
    errors: list = field(default_factory=list)


class ConcurrentSTTBenchmark:
    """
    Simulates N speakers sending audio chunks concurrently to a single Whisper instance.
    Uses a semaphore to limit GPU concurrency (just like the proposed ConcurrentSTTManager).
    """

    def __init__(self, model, max_gpu_concurrent: int = 1, queue_limit: int = 10):
        self.model = model
        self.semaphore = threading.Semaphore(max_gpu_concurrent)
        self.queue_limit = queue_limit
        self.pending_count = 0
        self.lock = threading.Lock()
        self.global_dropped = 0

    def transcribe_chunk(self, audio: np.ndarray, speaker_id: int,
                          stats: SpeakerStats) -> Optional[str]:
        """Submit a chunk — may block waiting for semaphore, or drop if queue full."""
        stats.chunks_submitted += 1

        # Check queue depth
        with self.lock:
            if self.pending_count >= self.queue_limit:
                stats.chunks_dropped += 1
                self.global_dropped += 1
                return None
            self.pending_count += 1

        wait_start = time.time()

        # Wait for GPU access
        self.semaphore.acquire()
        wait_ms = (time.time() - wait_start) * 1000
        stats.wait_times.append(wait_ms)
        stats.total_wait_ms += wait_ms

        try:
            t0 = time.time()
            segments, _ = self.model.transcribe(
                audio, language="zh", beam_size=5, vad_filter=True
            )
            text = " ".join(s.text for s in segments)
            inf_ms = (time.time() - t0) * 1000
            stats.inference_times.append(inf_ms)
            stats.total_inference_ms += inf_ms
            stats.chunks_completed += 1
            return text
        except Exception as e:
            stats.errors.append(str(e))
            return None
        finally:
            self.semaphore.release()
            with self.lock:
                self.pending_count -= 1


def simulate_speaker(benchmark: ConcurrentSTTBenchmark, speaker_id: int,
                     duration_sec: float, chunk_interval_sec: float = 0.3) -> SpeakerStats:
    """Simulate one speaker continuously sending chunks."""
    stats = SpeakerStats(speaker_id=speaker_id)
    end_time = time.time() + duration_sec

    chunk_id = 0
    while time.time() < end_time:
        chunk_id += 1
        audio = generate_speech_audio(3.0, speaker_id=speaker_id + chunk_id * 7)
        benchmark.transcribe_chunk(audio, speaker_id, stats)
        # Small sleep to simulate real-time audio buffering interval
        time.sleep(chunk_interval_sec)

    return stats


def run_concurrent_test(model_size: str = "small",
                        speaker_counts: list = None,
                        duration_per_test_sec: float = 60.0,
                        max_gpu_concurrent: int = 1,
                        queue_limit: int = 10):
    from faster_whisper import WhisperModel

    if speaker_counts is None:
        speaker_counts = [1, 2, 3, 4]

    print(f"\n{'='*60}")
    print(f"Experiment 2: Concurrent STT Throughput")
    print(f"Model: {model_size} | Duration: {duration_per_test_sec}s per test")
    print(f"GPU concurrency limit: {max_gpu_concurrent} | Queue limit: {queue_limit}")
    print(f"{'='*60}")

    gc.collect()
    time.sleep(2)
    baseline_vram = get_vram_mb()

    print(f"\nLoading whisper {model_size}...")
    model = WhisperModel(model_size, device="cuda", compute_type="float16")
    time.sleep(1)
    model_vram = get_vram_mb()
    print(f"Model loaded. VRAM: {model_vram:.0f} MB (+{model_vram - baseline_vram:.0f} from baseline)")

    all_results = {
        "model_size": model_size,
        "gpu_concurrency": max_gpu_concurrent,
        "queue_limit": queue_limit,
        "duration_per_test_sec": duration_per_test_sec,
        "baseline_vram_mb": baseline_vram,
        "model_vram_mb": model_vram,
        "tests": []
    }

    for n_speakers in speaker_counts:
        print(f"\n{'─'*50}")
        print(f"Testing {n_speakers} concurrent speaker(s)...")
        print(f"{'─'*50}")

        benchmark = ConcurrentSTTBenchmark(
            model=model,
            max_gpu_concurrent=max_gpu_concurrent,
            queue_limit=queue_limit
        )

        # Record VRAM during test
        vram_samples = []
        vram_stop = threading.Event()

        def vram_monitor():
            while not vram_stop.is_set():
                vram_samples.append(get_vram_mb())
                time.sleep(2)

        vram_thread = threading.Thread(target=vram_monitor, daemon=True)
        vram_thread.start()

        # Launch N speaker threads
        start = time.time()
        with ThreadPoolExecutor(max_workers=n_speakers) as pool:
            futures = [
                pool.submit(simulate_speaker, benchmark, i, duration_per_test_sec)
                for i in range(n_speakers)
            ]
            speaker_stats = [f.result() for f in futures]

        elapsed = time.time() - start
        vram_stop.set()
        vram_thread.join(timeout=3)

        # Aggregate
        total_submitted = sum(s.chunks_submitted for s in speaker_stats)
        total_completed = sum(s.chunks_completed for s in speaker_stats)
        total_dropped = sum(s.chunks_dropped for s in speaker_stats)
        total_errors = sum(len(s.errors) for s in speaker_stats)

        all_inf_times = []
        all_wait_times = []
        for s in speaker_stats:
            all_inf_times.extend(s.inference_times)
            all_wait_times.extend(s.wait_times)

        drop_rate = total_dropped / max(total_submitted, 1) * 100
        vram_peak = max(vram_samples) if vram_samples else 0

        result = {
            "n_speakers": n_speakers,
            "elapsed_sec": round(elapsed, 1),
            "total_submitted": total_submitted,
            "total_completed": total_completed,
            "total_dropped": total_dropped,
            "drop_rate_pct": round(drop_rate, 1),
            "total_errors": total_errors,
            "vram_peak_mb": round(vram_peak, 1),
            "vram_delta_mb": round(vram_peak - model_vram, 1),
        }

        if all_inf_times:
            result["inference"] = {
                "mean_ms": round(np.mean(all_inf_times), 1),
                "median_ms": round(np.median(all_inf_times), 1),
                "p95_ms": round(np.percentile(all_inf_times, 95), 1),
                "p99_ms": round(np.percentile(all_inf_times, 99), 1),
                "max_ms": round(max(all_inf_times), 1),
            }

        if all_wait_times:
            result["wait"] = {
                "mean_ms": round(np.mean(all_wait_times), 1),
                "median_ms": round(np.median(all_wait_times), 1),
                "p95_ms": round(np.percentile(all_wait_times, 95), 1),
                "max_ms": round(max(all_wait_times), 1),
            }

        # Per-speaker breakdown
        result["per_speaker"] = []
        for s in speaker_stats:
            ps = {
                "id": s.speaker_id,
                "submitted": s.chunks_submitted,
                "completed": s.chunks_completed,
                "dropped": s.chunks_dropped,
            }
            if s.inference_times:
                ps["inf_mean_ms"] = round(np.mean(s.inference_times), 1)
            if s.wait_times:
                ps["wait_mean_ms"] = round(np.mean(s.wait_times), 1)
            result["per_speaker"].append(ps)

        all_results["tests"].append(result)

        # Print
        print(f"\n  Speakers:    {n_speakers}")
        print(f"  Submitted:   {total_submitted}")
        print(f"  Completed:   {total_completed}")
        print(f"  Dropped:     {total_dropped} ({drop_rate:.1f}%)")
        print(f"  VRAM peak:   {vram_peak:.0f} MB")
        if "inference" in result:
            inf = result["inference"]
            print(f"  Inference:   mean={inf['mean_ms']}ms, p95={inf['p95_ms']}ms, max={inf['max_ms']}ms")
        if "wait" in result:
            w = result["wait"]
            print(f"  Wait:        mean={w['mean_ms']}ms, p95={w['p95_ms']}ms, max={w['max_ms']}ms")

        for s in speaker_stats:
            inf_avg = round(np.mean(s.inference_times), 1) if s.inference_times else 0
            wait_avg = round(np.mean(s.wait_times), 1) if s.wait_times else 0
            print(f"    Speaker {s.speaker_id}: done={s.chunks_completed} drop={s.chunks_dropped} "
                  f"inf={inf_avg}ms wait={wait_avg}ms")

        # Brief cleanup between tests
        gc.collect()
        time.sleep(3)

    # Cleanup
    del model
    gc.collect()

    # ── Verdict ──
    print(f"\n{'='*60}")
    print("SUMMARY")
    print(f"{'='*60}")
    print(f"{'Speakers':>8} {'Submitted':>10} {'Completed':>10} {'Dropped':>8} {'Drop%':>6} "
          f"{'Inf_mean':>9} {'Inf_p95':>8} {'Wait_mean':>10} {'VRAM_peak':>10}")
    print("-" * 95)

    for t in all_results["tests"]:
        inf = t.get("inference", {})
        w = t.get("wait", {})
        print(f"{t['n_speakers']:>8} {t['total_submitted']:>10} {t['total_completed']:>10} "
              f"{t['total_dropped']:>8} {t['drop_rate_pct']:>5.1f}% "
              f"{inf.get('mean_ms', '-'):>8} {inf.get('p95_ms', '-'):>8} "
              f"{w.get('mean_ms', '-'):>9} {t['vram_peak_mb']:>9.0f}")

    # Save
    fpath = RESULTS_DIR / f"exp2_concurrent_{model_size}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(all_results, f, ensure_ascii=False, indent=2)
    print(f"\nSaved: {fpath}")

    return all_results


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="small")
    parser.add_argument("--duration", type=float, default=60.0, help="seconds per speaker-count test")
    parser.add_argument("--speakers", default="1,2,3,4", help="comma-separated speaker counts")
    parser.add_argument("--gpu-concurrent", type=int, default=1, help="max simultaneous GPU inferences")
    parser.add_argument("--queue-limit", type=int, default=10)
    args = parser.parse_args()

    counts = [int(x) for x in args.speakers.split(",")]
    run_concurrent_test(
        model_size=args.model,
        speaker_counts=counts,
        duration_per_test_sec=args.duration,
        max_gpu_concurrent=args.gpu_concurrent,
        queue_limit=args.queue_limit,
    )
