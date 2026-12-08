"""
自動分辨說話者（會後分析）

把一場會議中轉成逐字稿的語句（同一個收音來源：系統音訊或匯入的檔案）首尾相接，
每句之間補 0.5 秒靜音，用 sherpa-onnx 分辨說話者，再依重疊時間把每一句標給一位說話者。

評估（experiments/exp7_diarization.py、.claude/REPORT-2026-12-08-diarization-eval.md）：
- 門檻 0.7：5 場錄音（2～4 人會議室、約 12 人的座談會）都沒有把不同的人合併；
  代價是名稱可能比人多，由使用者用「全部改名」合併
- 只保留語句、首尾相接（即時錄音不保存整段音訊）：同樣沒有合併任何人；改名後正確率
  會議室 93%～99.8%、座談會 99.3%（整段音訊分析：94%～99.9%、99.8%）

模型（固定版本；授權：切段 MIT、聲紋 Apache-2.0）：
- 切段：pyannote segmentation 3.0 的 ONNX 版（6 MB）
- 聲紋：3D-Speaker CAM++ 中文（28 MB）
"""

import logging
import os
from typing import Optional, Sequence

import numpy as np

logger = logging.getLogger("meetingos.diarization")

RATE = 16000
THRESHOLD = 0.7            # 分群門檻：越大越容易把不同的人合併（0.8 以上座談會就會合併）
WINDOW_SHIFT_RATIO = 0.5   # 切段視窗每次移動視窗長度的一半：比預設（0.1）快約 5 倍，準確度相近
GAP_SEC = 0.5              # 語句之間補的靜音
MIN_TOTAL_SEC = 20.0       # 語句總長不到這麼多：不分析（太短，分不出來也不需要）

# (模型庫, 固定版本, 檔名)；固定版本是模型庫公開的 commit，不是金鑰
SEGMENTATION_MODEL = (
    "csukuangfj/sherpa-onnx-pyannote-segmentation-3-0",
    "9403a6902bb58e3d5ae8c7e77c3422de279db2e0",  # pragma: allowlist secret
    "model.onnx",
)
EMBEDDING_MODEL = (
    "csukuangfj/speaker-embedding-models",
    "7829dca2f727a909e19d85983779c16db91a8f98",  # pragma: allowlist secret
    "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
)


def available() -> bool:
    """sherpa-onnx 是否已安裝"""
    try:
        import sherpa_onnx  # noqa: F401
    except ImportError:
        return False
    return True


def _model_path(spec) -> str:
    from huggingface_hub import hf_hub_download
    repo, revision, filename = spec
    return hf_hub_download(repo, filename, revision=revision)


def _threads() -> int:
    # 只用一半的 CPU：分析期間若開始新的錄音，即時轉錄還有餘裕
    return max(1, min(4, (os.cpu_count() or 2) // 2))


def diarize(audio: np.ndarray) -> list:
    """分辨說話者：回傳 [(開始秒, 結束秒, 說話者編號)]，依開始時間排序"""
    import sherpa_onnx
    threads = _threads()
    cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=_model_path(SEGMENTATION_MODEL), window_shift_ratio=WINDOW_SHIFT_RATIO),
            num_threads=threads),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=_model_path(EMBEDDING_MODEL), num_threads=threads),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=THRESHOLD),
        min_duration_on=0.3, min_duration_off=0.5)
    if not cfg.validate():
        raise RuntimeError("speaker diarization config is invalid")
    result = sherpa_onnx.OfflineSpeakerDiarization(cfg).process(np.ascontiguousarray(audio, dtype=np.float32))
    return [(r.start, r.end, int(r.speaker)) for r in result.sort_by_start_time()]


def join_pieces(pieces: Sequence[tuple]) -> tuple:
    """[(key, 音訊)] → (首尾相接、每句之間補靜音的音訊, [(key, 開始秒, 結束秒)])

    音訊可以是 float32（-1～1）或 int16（暫存檔原樣讀出，不另外轉一份 float，省記憶體）。
    """
    gap = int(GAP_SEC * RATE)
    joined = np.zeros(sum(len(a) + gap for _, a in pieces), dtype=np.float32)
    spans, pos = [], 0
    for key, audio in pieces:
        n = len(audio)
        if audio.dtype == np.int16:
            np.multiply(audio, 1 / 32768, out=joined[pos:pos + n], casting="unsafe")
        else:
            joined[pos:pos + n] = audio
        spans.append((key, pos / RATE, (pos + n) / RATE))
        pos += n + gap
    return joined, spans


def assign(spans: Sequence[tuple], turns: Sequence[tuple]) -> dict:
    """每一句標給重疊時間最長的說話者；完全沒有重疊（太短被略過）的句子標給時間上最接近的說話者。

    spans: [(key, 開始秒, 結束秒)]；turns: diarize() 的結果。
    回傳 {key: 說話者序號}，序號依第一次出現的先後從 1 開始重新編號。
    """
    if not turns:
        return {}
    raw: dict = {}
    for key, s, e in spans:
        overlap: dict = {}
        for ts, te, spk in turns:
            o = min(e, te) - max(s, ts)
            if o > 0:
                overlap[spk] = overlap.get(spk, 0.0) + o
        if overlap:
            raw[key] = max(overlap, key=overlap.get)
        else:
            mid = (s + e) / 2
            raw[key] = min(turns, key=lambda t: 0.0 if t[0] <= mid <= t[1] else min(abs(mid - t[0]), abs(mid - t[1])))[2]
    order: dict = {}
    for key, _, _ in sorted(spans, key=lambda x: x[1]):
        order.setdefault(raw[key], len(order) + 1)
    return {key: order[spk] for key, spk in raw.items()}


def label_pieces(pieces: Sequence[tuple]) -> Optional[dict]:
    """[(key, 音訊)] → {key: 說話者序號（1 起）}；語句總長太短時回傳 None"""
    total = sum(len(a) for _, a in pieces) / RATE
    if total < MIN_TOTAL_SEC:
        return None
    joined, spans = join_pieces(pieces)
    del pieces
    turns = diarize(joined)
    return assign(spans, turns)

