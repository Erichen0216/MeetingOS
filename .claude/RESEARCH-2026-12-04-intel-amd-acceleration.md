# RESEARCH 2026-12-04 — 沒有 NVIDIA 顯示卡時的加速：Intel 與 AMD

## 問題
沒有 NVIDIA 顯示卡時，現行引擎（faster-whisper / CTranslate2）只能用 CPU：Breeze 跟不上即時，
所以改用 small（約 81%）。能否用 Intel / AMD 的內顯、NPU 或更好的 CPU 推論引擎跑 Breeze（約 95%）？

## 實測（本機：i7-13700H + Intel Iris Xe 內顯；AMD 硬體無法實測）
OpenVINO 2026.5 + openvino-genai WhisperPipeline，Breeze-ASR-25 由 optimum-intel 轉為 OpenVINO 格式（int8 權重）。
切句與現行程式相同（SpeechSegmenter，15 秒上限），正確率算法與先前相同（1 − MER）。

完整課程（台大 ML 2021，34.6 分鐘，180 段）：

| 方式 | 正確率 | 處理時間 ÷ 語音長度 | 佔用 CPU |
| --- | --- | --- | --- |
| NVIDIA RTX 4050 + CTranslate2（現行，beam 5） | 95.25% | 0.11 | 少 |
| NVIDIA RTX 4050 + CTranslate2（greedy） | 95.12% | 0.10 | 少 |
| **OpenVINO + Iris Xe 內顯（int8，greedy）** | **95.19%** | **0.34** | 約 1 核心 |
| **OpenVINO + CPU（int8，greedy）** | **95.22%** | **0.48** | 約 5 核心 |
| CTranslate2 + CPU（Breeze，4 執行緒，4 分鐘子集推估） | ≈ 同上 | ≈ 1.0～1.3 | 4 核心 |

各長度的處理秒數（OpenVINO int8、greedy、中位數）：

| 語音長度 | 2 秒 | 5 秒 | 10 秒 | 15 秒 |
| --- | --- | --- | --- | --- |
| Iris Xe 內顯 | 2.4 | 2.9 | 3.7 | 4.4 |
| CPU（不限執行緒，約 5 核心） | 3.3 | 4.8 | 5.6 | 6.5 |
| CPU（4 執行緒） | 5.1 | 5.1 | 5.8 | 6.5 |

- 同為 4 執行緒，OpenVINO CPU 比 CTranslate2 快約 1.4 倍（不只是多用核心）。
- Whisper 每次固定處理 30 秒視窗，短句的固定成本高：內顯約 2 秒、CPU 約 3～5 秒起跳。
- ⚠️ 內顯 + int8 + beam 5 正確率異常（4 分鐘子集 75.6%；同設定在 CPU 92.7%、內顯 fp16 92.8%）：內顯上只用 greedy 或 fp16。
- 內顯第一次載入要編譯約 30 秒，之後有快取（約 3 秒）。
- 執行期套件：openvino + openvino-genai + tokenizers 約 270 MB（CTranslate2 約 61 MB）；轉檔才需要 torch。
  模型（int8）約 1.55 GB，需另外存放轉好的檔案（目前 Hugging Face 上沒有 Breeze 的 OpenVINO 版本）。

## AMD 的路線（未實測，依官方文件與公開資料）

| 路線 | 硬體 | 現況 | 對 Breeze 的可行性 |
| --- | --- | --- | --- |
| OpenVINO CPU | 支援 AVX2 的 Ryzen | Intel 官方不保證支援 AMD，但社群實測可用（2026.4 在 Ryzen 9 9950X 正常） | 高：與 Intel CPU 同一套程式；需在 AMD 電腦驗證 |
| whisper.cpp + Vulkan | Radeon 680M / 780M 等內顯（Intel 內顯也可） | 1.8.3（2026-01）起會使用內顯（PR #3492：Radeon 680M、Arc 內顯約為純 CPU 的 3～4 倍）；官方沒有 Windows Vulkan 執行檔，需自行編譯（MSVC + Vulkan SDK） | 中：Hugging Face 已有 Breeze 的 ggml 版（f16 / q8_0 / q5_k / q4_k），量化後正確率未驗證 |
| ONNX Runtime + DirectML | 任何 DirectX 12 顯示卡 | 微軟已轉為維護模式，新功能改到 Windows ML | 中：聯發科官方有 Breeze ONNX 版（sherpa-onnx 格式） |
| Windows ML + AMD MIGraphX | Radeon（Windows 11 24H2 以上） | 2026 新推出，找不到 Whisper 在內顯上的實例 | 低：太新、資料少 |
| Ryzen AI NPU（AMD 的 whisper.cpp 分支） | 只有 Ryzen AI 300 系列 | 編碼器在 NPU、需要預先編譯的 .rai 檔；AMD 只提供原版 Whisper（tiny～large-v3 / turbo） | 低：Breeze 需自行匯出並在 Ryzen AI 300 上編譯 |
| ROCm（CTranslate2 / whisper.cpp） | 部分 Radeon | 以 Linux 為主，Windows 支援有限 | 低 |

## 結論
1. Intel 內顯：OpenVINO 實測可行，正確率 95.19%（與 NVIDIA 相同水準），長句處理約為語音長度的 1/3，CPU 幾乎空出來。
2. 只用 CPU（Intel 或 AMD）：OpenVINO CPU 讓 Breeze 正確率 95%，但短句仍慢（2 秒要 3.3 秒），
   暫定文字會很稀疏；與現行 small（約 81%、暫定文字約每 2.7 秒）是「正確率 vs 即時感」的取捨。
3. AMD 內顯：最有希望的是 whisper.cpp + Vulkan，但需要編譯流程與 AMD 電腦實測。

## 整合前需要使用者決定
- 轉好的 OpenVINO 模型放哪裡（例如使用者自己的 Hugging Face 帳號），或第一次使用時在本機轉檔（需下載 torch 約 550 MB）。
- 是否有 AMD 電腦可以實測（OpenVINO CPU、whisper.cpp Vulkan）。
- 只用 CPU 時要預設 Breeze（準但出字慢）還是維持 small（快但約 81%）。

## 參考
- whisper.cpp PR #3492（內顯支援）：https://github.com/ggml-org/whisper.cpp/pull/3492
- AMD whisper.cpp（Ryzen AI NPU）：https://github.com/amd/whisper.cpp
- Ryzen AI whisper.cpp 說明：https://ryzenai.docs.amd.com/en/latest/whisper_cpp.html
- OpenVINO 在 AMD CPU：https://www.intel.com/content/www/us/en/support/articles/000093369.html 、https://hyscaler.com/insights/openvino-tutorial/
- DirectML 維護模式 / Windows ML：https://onnxruntime.ai/docs/execution-providers/DirectML-ExecutionProvider.html 、https://learn.microsoft.com/en-in/windows/ai/new-windows-ml/supported-execution-providers
- Breeze ONNX（聯發科官方）：https://huggingface.co/MediaTek-Research/Breeze-ASR-25-onnx-250806
- Breeze ggml：https://huggingface.co/alan314159/Breeze-ASR-25-whispercpp
