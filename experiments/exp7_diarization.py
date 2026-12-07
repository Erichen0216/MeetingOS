"""
實驗 7：自動分辨說話者（會後分析）的準確度

工具：sherpa-onnx（Apache-2.0，不需要 torch、不需要 Hugging Face 帳號）
  - 切段：pyannote segmentation 3.0 的 ONNX 版（MIT）
    https://huggingface.co/csukuangfj/sherpa-onnx-pyannote-segmentation-3-0  → model.onnx
  - 聲紋：3D-Speaker CAM++ 中文（Apache-2.0）等
    https://huggingface.co/csukuangfj/speaker-embedding-models

評估資料：
  - AliMeeting 測試集（中文會議、2～4 人、會議室遠距收音、有人工標註）
    https://huggingface.co/datasets/ggfox00000/dia-alimeeting-test （audio/far/*.wav 取第 1 聲道、rttm/far/*.rttm）
  - 網路座談會影片（無標註；以畫面確認身分，見 .claude/REPORT-2026-12-08-diarization-eval.md）

安裝（獨立環境即可）：pip install sherpa-onnx soundfile numpy scipy

用法：
  python exp7_diarization.py run   <audio.wav|.npy> <emb.onnx> <out.json> --seg seg.onnx [--threshold 0.7] [--shift 0.5]
  python exp7_diarization.py score <ref.rttm> <hyp.json>

指標（10 ms 一格，參考答案邊界前後 0.25 秒不計）：
  der        標準的說話者分辨錯誤率（含漏判、多判、認錯人；重疊說話也算）
  single_acc 只有一個人說話的時段，標對人的比例（一個分出的群只能對應一個真人）
  pur        同上，但多個分出的群可以對應同一個真人 = 使用者把多出來的名稱改成同一個名字之後的正確率
  lost       被合併掉的真人數（兩個人被當成同一人；改名也救不回來）
"""

import argparse
import json
import sys
import time

import numpy as np

STEP = 0.01
COLLAR = 0.25


def load_audio(path: str, channel: int = 0) -> np.ndarray:
    if path.endswith(".npy"):
        return np.load(path).astype(np.float32)
    import soundfile as sf
    x, sr = sf.read(path, dtype="float32", always_2d=True)
    assert sr == 16000, "需要 16 kHz"
    return np.ascontiguousarray(x[:, channel])


def run(a):
    import sherpa_onnx
    x = load_audio(a.audio, a.channel)
    pyannote = {"model": a.seg}
    if a.shift:
        pyannote["window_shift_ratio"] = a.shift
    cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(**pyannote),
            num_threads=a.threads),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=a.emb, num_threads=a.threads),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=a.num_speakers, threshold=a.threshold),
        min_duration_on=0.3, min_duration_off=0.5)
    assert cfg.validate()
    sd = sherpa_onnx.OfflineSpeakerDiarization(cfg)
    t0 = time.time()
    res = sd.process(x).sort_by_start_time()
    segs = [(r.start, r.end, int(r.speaker)) for r in res]
    el = time.time() - t0
    json.dump({"segments": segs, "elapsed": el, "duration": len(x) / 16000}, open(a.out, "w"))
    print(f"{a.out}: {len({s for *_, s in segs})} 人，{el:.0f} 秒處理 {len(x) / 16000 / 60:.1f} 分鐘")


def load_rttm(path):
    out = []
    for line in open(path, encoding="utf-8"):
        p = line.split()
        if p and p[0] == "SPEAKER":
            out.append((float(p[3]), float(p[3]) + float(p[4]), p[7]))
    return out


def _matrix(segs, n, labels):
    m = np.zeros((n, len(labels)), bool)
    for s, e, k in segs:
        m[int(round(s / STEP)):int(round(e / STEP)), labels.index(k)] = True
    return m


def score(ref_segs, hyp_segs) -> dict:
    from scipy.optimize import linear_sum_assignment
    n = int(max(e for _, e, _ in ref_segs + hyp_segs) / STEP) + 2
    rl = sorted({k for *_, k in ref_segs})
    hl = sorted({k for *_, k in hyp_segs})
    R, H = _matrix(ref_segs, n, rl), _matrix(hyp_segs, n, hl)
    keep = np.ones(n, bool)
    c = int(COLLAR / STEP)
    for s, e, _ in ref_segs:
        for b in (int(round(s / STEP)), int(round(e / STEP))):
            keep[max(0, b - c):b + c] = False
    R, H = R[keep], H[keep]
    co = R.astype(np.int32).T @ H.astype(np.int32)
    ri, hi = linear_sum_assignment(-co)
    mapped = np.zeros_like(R)
    for r, h in zip(ri, hi):
        mapped[:, r] = H[:, h]
    nr, nh = R.sum(1), H.sum(1)
    total = nr.sum()
    miss = np.maximum(nr - nh, 0).sum()
    fa = np.maximum(nh - nr, 0).sum()
    conf = (np.minimum(nr, nh) - (R & mapped).sum(1)).sum()
    single = (nr == 1) & (nh >= 1)
    owner = co.argmax(0)
    hit = np.zeros(len(R), bool)
    for h in range(len(hl)):
        hit |= R[:, owner[h]] & H[:, h]
    return {
        "der": round(float((miss + fa + conf) / total), 3),
        "single_acc": round(float(((R & mapped).any(1) & single).sum() / max(single.sum(), 1)), 3),
        "pur": round(float((hit & single).sum() / max(single.sum(), 1)), 3),
        "lost": int(len(rl) - len(set(owner[co.sum(0) > 0.02 * co.sum()]))),
        "ref_spk": len(rl), "hyp_spk": len(hl),
    }


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("audio"); r.add_argument("emb"); r.add_argument("out")
    r.add_argument("--seg", required=True)
    r.add_argument("--threshold", type=float, default=0.7)
    r.add_argument("--shift", type=float, default=0.5, help="切段視窗每次移動視窗長度的幾分之幾（0 = 模型預設 0.1）")
    r.add_argument("--num-speakers", type=int, default=-1)
    r.add_argument("--channel", type=int, default=0)
    r.add_argument("--threads", type=int, default=4)
    s = sub.add_parser("score")
    s.add_argument("ref"); s.add_argument("hyp")
    a = ap.parse_args()
    if a.cmd == "run":
        run(a)
    else:
        hyp = [tuple(x) for x in json.load(open(a.hyp))["segments"]]
        print(json.dumps(score(load_rttm(a.ref), hyp), ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
