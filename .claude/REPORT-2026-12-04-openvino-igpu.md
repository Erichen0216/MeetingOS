# REPORT 2026-12-04 — Intel 內顯（OpenVINO）跑 Breeze

## 使用者決定
1. 轉好的 OpenVINO 模型放 Hugging Face（EricChen2005/Breeze-ASR-25-int8-ov，公開，程式不需金鑰下載）。
2. AMD 先不實測。
3. 只用 CPU 時要不要改跑 Breeze：先看「出字慢」的具體數字再決定（數字見下）。

## 改動
- `core/openvino_whisper.py`：OpenVINO GenAI WhisperPipeline 包成與 faster-whisper 相同的 transcribe 介面；
  greedy、開時間戳記分段（讓 Breeze 的停頓能補上逗號）、送進模型前用 Silero VAD 去掉句中停頓（同 vad_filter）。
- `WhisperTranscriber.load`：cuda 載入失敗 → Intel 內顯（僅 breeze-asr-25）→ CPU small；新增 `WHISPER_DEVICE=igpu`。
  任何一步失敗都退回下一步，不會因為沒有模型或驅動程式而無法錄音。
- 只用 CPU 的 OpenVINO（`openvino-cpu`）暫定文字同樣休息；內顯不休息。
- 設定頁面、requirements（openvino-genai，約 270 MB）、.env.example、architecture / requirement 文件。

## 驗收
- 完整課程（34.6 分鐘，走程式實際流程）：Iris Xe 95.10%（NVIDIA 95.25%），處理時間 ÷ 語音長度 0.375。
- 5 分鐘即時模擬（連續講課，對排隊最不利）：

| | CPU small（現行） | Intel 內顯 Breeze | CPU Breeze（OpenVINO） | NVIDIA（16.6 分鐘模擬） |
| --- | --- | --- | --- | --- |
| 正確率（這段 5 分鐘） | 82.6% | 91.5% | 91.5% | — |
| 有暫定文字的句子 | 24/26 | 16/26 | 3/26 | 84/86 |
| 暫定文字落後說話 | 2.3 秒 | 4.1 秒 | 5.6 秒 | 1.3 秒 |
| 正式文字（開口起算，中位數 / 最慢一成） | 18.9 / 26.5 秒 | 21.8 / 23.7 秒 | 24.0 / 27.6 秒 | 17.4 秒 |
| 佔用 CPU | 3.4 核心 | 1.1 核心 | 5.1 核心 | 少 |

  內顯休息 0.5 倍：落後 4.1 秒、更新間隔 5.3 秒（不休息 3.8 秒）、正式文字中位數 20.2 秒，差異不大 → 不休息。
- 測試：254 passed（新增裝置選擇 6 項、OpenVINO 包裝 5 項、休息 1 項；模型載入測試改為不偵測本機硬體）。

## 上傳
- 已上傳公開模型庫 `EricChen2005/Breeze-ASR-25-int8-ov`，commit `e6eb70075cda5618dbc1de52434544bb97339bfd`，已固定到 `OPENVINO_MODELS`。
- 上傳前已把 `openvino_config.json` 中轉換時的本機暫存路徑改成 `MediaTek-Research/Breeze-ASR-25`；編譯快取（cache_*）不上傳。
- 驗收：以程式本身的 `model_dir` 從 Hugging Face 下載固定版本（304 秒）→ Iris Xe 載入 6.7 秒 → 前 5 段轉錄正常。

## 剩餘風險 / 待辦
- 只在 Iris Xe（96EU）實測；較舊的 Intel UHD 內顯會更慢。
- OpenVINO greedy 沒有逐字機率：avg_logprob 一律 0，雙語模式（zh,en）在內顯上會取第一個有結果的語言。
- 執行期多約 270 MB 套件，NVIDIA 使用者也會安裝。
