# REPORT 2026-12-04 — 辨識速度與正確率：邊說邊出字 + Breeze-ASR-25

## 目標（使用者需求）
體感即時（邊說邊出字），正確率 ≥ 95%。

## 驗收方式
- 正確率：有人工逐字稿的公開資料，依程式實際切句方式轉錄，1 − MER（中文逐字、英文逐詞，忽略標點）。
  主測：台大 ML 2021 課程（台灣華語、中英夾雜講課，最接近會議）；為避免只對單一資料有效，
  另測 Common Voice 25 台灣中文、FormosaSpeech 兩套與 Breeze 訓練資料無關的資料。
- 即時感：即時模擬（課程音訊以真實時間速度送進程式真正的 LocalAudioCapture → AudioPipeline），
  量「畫面暫定文字落後說話幾秒」。不用喇叭播放（上次實機測試錄到旁人對話）。
- 前端：無視窗 Edge 開啟 frontend/index.html，呼叫真正的 handleWSMessage 驗證畫面。

## 結果
| 模型 | ML 課程 | CV25 台灣中文 | FormosaSpeech |
| --- | --- | --- | --- |
| small（舊預設） | 80.9% | — | — |
| large-v3 | 90.7% | 88.9% | 77.1% |
| large-v3-turbo | 89.3% | 79.2% | 75.9% |
| breeze-asr-25（最終設定） | **95.3%** | **91.5%** | **80.4%** |

- 調參（breeze，ML 課程）：10 秒切片 94.7% → 15 秒 94.9% → 不加中文提示詞 95.25%。
  強制 zh 無差；加前一句上下文 +0.06%（有誤刪重複句的風險，不採用）；關內層 VAD +0.04%（保留，擋雜音幻覺）。
- 即時模擬（16.6 分鐘）：正式文字 95.0%；暫定文字落後說話 1.3 秒（中位數，p90 2.0 秒），每 1.15 秒更新；
  正式文字在每段說完後約 2.4 秒出現（連續講課每段 15 秒）。
- 速度：Breeze 每段 1.4～1.7 秒（10～15 秒語音）；greedy 只比 beam 5 快 10～20%（逐字解碼為主）。顯示卡記憶體約 1.7 GB。
- 數據：experiments/results/exp6_asr_summary_20261204.json；方法：experiments/exp6_asr_accuracy.py。

## 改動
- 邊說邊出字：segmenter.pending_audio、LocalAudioCapture.on_partial（每 1 秒，說話滿 1 秒才送；對方說話時不送麥克風）、
  AudioPipeline.push_partial / transcribe_fast（正式語句優先、每人只留最新、過時丟棄、無正式文字時清除）、
  WebSocket transcript_partial、前端淡色斜體一行 / 人。
- 模型：預設 breeze-asr-25（MODEL_ALIASES 固定 phate334/Breeze-ASR-25-int8-CT2 的 commit）；
  CPU 時 large 類一律改 small；Breeze 不加中文提示詞；字幕風格輸出補標點（zh_text.punctuate_spaced）。
- 預設 MAX_CHUNK_DURATION_SEC 10 → 15。設定面板可改專有名詞提示（WHISPER_INITIAL_PROMPT，下次錄音生效）。

## 剩餘風險 / 限制
- Breeze 訓練資料含同門課其他部分，ML 課程數字可能偏高；獨立資料仍最準，但這兩套是朗讀，不是會議。
- 使用者自己的 NLP 課程影片沒有標準答案：術語明顯改善（natural language processing、fine-tune、World Wide Web），
  但 ChatGPT 仍會聽錯（ShareGPT）；填入專有名詞提示後「自然語言處理」4/4 正確。
- 首次使用下載約 1.6 GB；開始錄音 3 秒後提示「語音模型載入中」。
- 暫定文字讓 GPU 幾乎持續工作（筆電耗電較高）；兩人同時說話時暫定文字輪流更新。
- 未做實機（喇叭 / 麥克風）驗收：需使用者重開程式後實際開一場會確認。
