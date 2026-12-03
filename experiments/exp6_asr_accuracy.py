"""
實驗 6：語音辨識正確率與速度（依程式實際的切句方式）
目的：比較 Whisper 模型 / 參數在台灣華語、中英夾雜情境的正確率，並估計出字延遲。

做法：
  - 測試資料：HuggingFace 上有人工逐字稿的公開資料集（parquet），例如
      generative-fusion-decoding/ml-lecture-2021-long（台大 ML 2021 課程，欄位 transcription）
      OpenFormosa/common_voice_25_zh-TW（台灣中文短句，欄位 sentence）
      MediaTek-Research/formosaspeech（朗讀小說 / 新聞，欄位 text）
    請自行下載 parquet 檔到 repo 以外的資料夾後以 --files 指定（不要放進版控）。
  - 每筆音訊以 0.2 秒為單位送進 SpeechSegmenter（與錄音時相同），
    每句交給程式的 WhisperTranscriber 轉錄，再經 to_traditional_transcript。
  - 正確率 = 1 − MER：中文逐字、英文逐詞，兩邊都轉簡體、轉小寫、忽略標點後計算編輯距離。
  - 延遲：模擬即時處理（一句送出後依序轉錄），記錄「開口 → 正式文字」與「送出 → 正式文字」。

需要：pip install pyarrow rapidfuzz（不在 requirements.txt 內）
用法：
  python experiments/exp6_asr_accuracy.py --model breeze-asr-25 --files D:/asr/test-00000.parquet --text transcription
"""

import argparse
import io
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:   # 與 backend/main.py 相同：HTTPS 用系統憑證庫（防毒軟體 SSL 掃描環境下載模型）
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

import numpy as np
import opencc
import pyarrow.parquet as pq
from faster_whisper import decode_audio
from rapidfuzz.distance import Levenshtein

from backend.config import Settings
from backend.core.audio_pipeline import WhisperTranscriber
from backend.core.segmenter import RATE, SpeechSegmenter
from backend.core.zh_text import to_traditional_transcript

RESULTS_DIR = Path(__file__).parent / "results"
_T2S = opencc.OpenCC("t2s")
_TOKEN = re.compile(r"[a-z0-9']+|[\u4e00-\u9fff]")


def tokens(text: str) -> list:
    """中文逐字、英文 / 數字逐詞（轉簡體、小寫，忽略標點）"""
    return _TOKEN.findall(_T2S.convert(text).lower())


def segment(audio: np.ndarray, silence: float, max_chunk: float, tick: float = 0.2):
    """與錄音時相同的切句：回傳 [(語句音訊, 開口秒數, 送出秒數)]"""
    seg = SpeechSegmenter(silence, max_chunk)
    step = int(tick * RATE)
    out = []
    for i in range(0, len(audio), step):
        seg.feed(audio[i:i + step])
        now = min(len(audio), i + step) / RATE
        out += [(chunk, now - ago, now) for chunk, ago in seg.poll()]
    now = len(audio) / RATE
    out += [(chunk, now - ago, now) for chunk, ago in seg.finish()]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="breeze-asr-25")
    ap.add_argument("--files", nargs="+", required=True, help="parquet 檔（含 audio 欄位）")
    ap.add_argument("--text", default="transcription", help="標準答案欄位名稱")
    ap.add_argument("--n", type=int, default=0, help="每個檔案最多取幾筆（0 = 全部）")
    ap.add_argument("--silence", type=float, default=2.0)
    ap.add_argument("--max-chunk", type=float, default=15.0)
    ap.add_argument("--language", default="auto")
    ap.add_argument("--prompt", default="", help="專有名詞提示（WHISPER_INITIAL_PROMPT）")
    args = ap.parse_args()

    tr = WhisperTranscriber(Settings(whisper_model=args.model, whisper_device="cuda",
                                     whisper_compute_type="int8_float16", whisper_language=args.language,
                                     whisper_initial_prompt=args.prompt))
    tr.load()
    tr.transcribe(np.zeros(RATE, dtype=np.float32))          # 暖機

    err = ref_n = 0
    audio_sec = infer_sec = 0.0
    lag_start, lag_sent = [], []
    for f in args.files:
        rows = pq.read_table(f, columns=["audio", args.text]).to_pylist()
        for row in rows[: args.n or None]:
            audio = decode_audio(io.BytesIO(row["audio"]["bytes"]), sampling_rate=RATE)
            hyp, gpu_free = [], 0.0
            for chunk, start, sent in segment(audio, args.silence, args.max_chunk):
                t = time.time()
                text, _, _ = tr.transcribe(chunk)
                d = time.time() - t
                infer_sec += d
                gpu_free = max(sent, gpu_free) + d
                lag_start.append(gpu_free - start)
                lag_sent.append(gpu_free - sent)
                if text:
                    hyp.append(to_traditional_transcript(text.strip()))
            ref_t = tokens(row[args.text])
            err += Levenshtein.distance(ref_t, tokens("".join(hyp)))
            ref_n += len(ref_t)
            audio_sec += len(audio) / RATE

    q = lambda xs, p: round(sorted(xs)[min(len(xs) - 1, int(len(xs) * p))], 2)
    result = {
        "model": args.model, "files": [Path(f).name for f in args.files], "language": args.language,
        "silence_sec": args.silence, "max_chunk_sec": args.max_chunk, "prompt": bool(args.prompt),
        "audio_min": round(audio_sec / 60, 1),
        "accuracy_pct": round(100 - err / ref_n * 100, 2),
        "rtf": round(infer_sec / audio_sec, 3),
        "final_after_speech_start_p50_sec": q(lag_start, .5),
        "final_after_sent_p50_sec": q(lag_sent, .5),
    }
    print(json.dumps(result, ensure_ascii=False))
    RESULTS_DIR.mkdir(exist_ok=True)
    out = RESULTS_DIR / f"exp6_asr_{args.model}_{datetime.now():%Y%m%d_%H%M%S}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
