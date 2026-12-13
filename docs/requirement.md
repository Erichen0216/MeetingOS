# MeetingOS 需求規格（Requirement）

> **最後更新**：2026-12-01
> **對應版本**：後端 API v0.1.0（`backend/main.py`）
> **範圍**：描述**目前程式碼已實作**的行為與執行需求。規劃中但未實作的項目列在 §7，完整藍圖見 [design-blueprint.md](design-blueprint.md)。
> **相關文件**：[architecture.md](architecture.md)

---

## 1. 產品定位

在 Windows 個人電腦上執行的本機會議記錄工具：同時錄下「自己的麥克風」與「電腦播放的聲音（遠端與會者）」，
即時轉成繁體中文逐字稿，會後可匯出、產生摘要，並以 AI 對歷次會議內容問答。

**使用情境**：使用者在 Google Meet / Teams / Discord 等任何軟體開會，MeetingOS 在同一台電腦上旁聽錄音，不需整合會議平台。

---

## 2. 執行環境需求

### 2.1 作業系統與硬體

| 項目 | 需求 | 說明 |
| --- | --- | --- |
| 作業系統 | **Windows 10 / 11（必要）** | 系統音訊收音依賴 WASAPI loopback（PyAudioWPatch）、視窗列舉依賴 pywin32、桌面殼使用 Edge WebView2 |
| Python | 3.11 以上（開發環境 3.13.5；CI 3.11） | 程式使用 `list[str \| None]` 等 3.10+ 語法 |
| RAM | 建議 16 GB | 實測開發機 15.6 GB；Whisper + embedding 模型 + 瀏覽器同時載入 |
| GPU | 選用，NVIDIA + CUDA，或 Intel 內顯（OpenVINO） | 沒有 NVIDIA 顯示卡時自動改用 Intel 內顯（Breeze 正確率不變），都沒有時用 CPU（small） |
| 磁碟 | 數 GB | Whisper 模型、embedding 模型（首次執行自動下載）、會議資料 |
| 網路 | 首次執行需要 | 從 Hugging Face 下載 Whisper 與 `intfloat/multilingual-e5-base`；使用雲端 LLM 時持續需要 |
| HTTPS 憑證 | 使用系統憑證庫（`truststore`） | 防毒軟體 SSL 掃描（實測 Avast Web/Mail Shield）或公司 proxy 會重簽 HTTPS 憑證；未用系統憑證庫時模型檢查與 LLM 呼叫全部 SSL 失敗 |

**Whisper 模型 VRAM 實測**（RTX 4050 Laptop 6 GB，`experiments/results/exp1_vram_20260415_150430.json`）：

| 模型 | 模型佔用 VRAM | 平均推論 | 建議 |
| --- | --- | --- | --- |
| tiny | ~207 MB | ~185 ms | 測試用 |
| small | ~607 MB | ~310 ms | **6 GB 顯卡建議預設** |
| medium | ~1.9 GB | ~505 ms | |
| large-v3 | ~3.9 GB | ~477 ms | 需 ≥ 6 GB 且無其他大型 GPU 負載 |
| **breeze-asr-25**（int8） | ~1.7 GB | 10 秒語音 ~1.4 s、15 秒 ~1.7 s（beam 5） | **預設**；台灣華語、中英夾雜最準（見下表） |

**辨識正確率實測**（2026-12-04，RTX 4050 Laptop，依程式實際的切句方式；正確率 = 1 − MER，中文逐字、英文逐詞，忽略標點）：

| 模型 | 台大 ML 2021 課程（2 堂 35 分鐘，中英夾雜） | Common Voice 25 台灣中文（300 句） | FormosaSpeech（40 段朗讀小說 / 新聞，含加噪） |
| --- | --- | --- | --- |
| small（舊預設） | 80.9% | — | — |
| medium | 80.7% | — | — |
| large-v3 | 90.7% | 88.9% | 77.1% |
| large-v3-turbo | 89.3% | 79.2% | 75.9% |
| **breeze-asr-25**（目前設定：不加中文提示詞、每段最長 15 秒） | **95.3%** | **91.5%** | **80.4%** |

Breeze 的訓練資料含同一門課（台大 ML 2021）的其他部分，課程一欄可能偏高；另兩欄與其訓練資料無關，仍是最準。
課程一欄若忽略「他 / 它」、語助詞（呢、啊…）與數字寫法差異，為 96.1%。

CPU 模式（small / int8）實測額外佔用 RAM 約 460 MB（`exp5_cpu_gpu_*.json`）。

### 2.2 外部服務（皆為選用）

| 服務 | 用途 | 未啟用時的行為 |
| --- | --- | --- |
| Ollama（`http://localhost:11434`） | 即時逐字稿糾錯（`ENABLE_CORRECTION=True`） | 糾錯呼叫失敗即保留原文，不影響轉錄 |
| OpenRouter / OpenAI 相容 API（如 MiniMax） | 會議摘要、AI 問答 | 摘要退回本地關鍵字抽取；AI 問答回覆「請先設定 API Key」 |

### 2.3 Python 依賴

完整清單見 [backend/requirements.txt](../backend/requirements.txt)（生產）與 [backend/requirements-dev.txt](../backend/requirements-dev.txt)（測試 / 掃描）。主要套件：

| 類別 | 套件 |
| --- | --- |
| Web | fastapi、uvicorn、websockets、python-multipart、httpx、truststore |
| 繁體中文 | opencc |
| STT | faster-whisper |
| LLM | openai |
| RAG | chromadb、sentence-transformers（含 torch）、rank-bm25 |
| DB | sqlalchemy |
| Windows 專用 | PyAudioWPatch、pywin32、pywebview |
| 其他 | numpy、psutil、screeninfo |

---

## 3. 安裝與啟動

所有指令在 **repo 根目錄**執行（程式碼一律以 `backend.` 為 import 前綴）。

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r backend/requirements.txt
copy backend\.env.example backend\.env      # 再依 §4 調整

# 方式 A：桌面視窗（建議）
python app.py

# 方式 B：只啟動後端，以瀏覽器開 http://127.0.0.1:8000
python -m backend.main
```

`app.py` 預設使用 port 8000；被佔用時依序改用 8001～8010（固定順序，同一台機器每次落在同一個 port），
也可用環境變數 `MEETINGOS_PORT` 指定。已知會佔用 8000 的軟體：ASUS Gear Link（`GearLink_KBService.exe`，透過 http.sys 註冊 `http://localhost:8000/`）。

輔助工具：

| 指令 | 用途 |
| --- | --- |
| `python scripts/list_devices.py` | 列出音訊裝置 index，填入 `MIC_DEVICE_INDEX` / `LOOPBACK_DEVICE_INDEX` |
| `node scripts/dev/check_ui_syntax.js` | 檢查 `frontend/index.html` 內 JS 語法 |
| `pytest backend/tests` | 執行測試（需先 `pip install -r backend/requirements-dev.txt`） |
| `git config core.hooksPath scripts/git-hooks` | 啟用提交前個資 / 金鑰檢查（每個複本做一次）；擋下 `.env`、會議資料、金鑰實際值、個人 email |

---

## 4. 設定項（`backend/.env`）

範本：[backend/.env.example](../backend/.env.example)。解析器**不支援行尾註解**。

| Key | 預設值（`config.py`） | 生效時機 | 說明 |
| --- | --- | --- | --- |
| `WHISPER_MODEL` | `breeze-asr-25` | 下次開始錄音 | breeze-asr-25 / large-v3-turbo / large-v3 / medium / small / base / tiny。breeze-asr-25 = Breeze-ASR-25 int8（固定模型庫版本，首次使用下載約 1.6 GB）。通常由設定頁「語音辨識模式」寫入（FR-7.5） |
| `WHISPER_DEVICE` | `cuda` | 下次開始錄音 | cuda / igpu / cpu；cuda 載入失敗（沒有 NVIDIA 顯示卡）時依序改用 Intel 內顯（OpenVINO，僅 breeze-asr-25）、CPU small int8。cpu + breeze-asr-25 以 OpenVINO 在 CPU 執行（失敗時改用 small），其他 large 類模型在 CPU 上改用 small |
| `WHISPER_COMPUTE_TYPE` | `int8_float16` | 下次開始錄音 | |
| `WHISPER_LANGUAGE` | `auto` | 下次開始錄音 | `zh,en` 會雙語各轉一次取信心較高者 |
| `WHISPER_INITIAL_PROMPT` | 空 | 下次開始錄音 | 專有名詞提示（設定面板可改），例：「ChatGPT、自然語言處理」。一般 Whisper 模型在中文 / auto 時另外自動前綴「請使用繁體中文（台灣）輸出」；breeze-asr-25 不前綴（本身以繁體訓練，前綴反而略降） |
| `SILENCE_THRESHOLD_SEC` | `1.5` | 下次開始錄音 | 停頓斷句秒數 |
| `MAX_CHUNK_DURATION_SEC` | `15.0` | 下次開始錄音 | 連續說話時的切片上限（在換氣空檔切開、不重疊）。較長的切片上下文較多：breeze-asr-25 由 10 秒改 15 秒正確率 +0.2%；即時感由暫定文字提供（FR-2.5） |
| `MIC_DEVICE_INDEX` / `LOOPBACK_DEVICE_INDEX` | `-1`（自動） | 下次開始錄音 | 裝置 index 會因插拔 / 重開機改變；指定的 index 已失效時自動改用 Windows 預設裝置並記 warning |
| `MY_SPEAKER_NAME` | `我` | 下次開始錄音 | 麥克風軌的講者名稱；系統音訊軌固定為「系統音訊」 |
| `LLM_PROVIDER` | `extractive` | 即時 | extractive / openrouter / openai_compatible |
| `LLM_API_KEY` / `LLM_MODEL` / `LLM_BASE_URL` | 空 / `gpt-4o-mini` / 空 | 即時 | |
| `ENABLE_CORRECTION` | `False` | 即時 | 預設關閉，原因見 FR-3.0 |
| `SETUP_COMPLETED` | `False` | 即時 | 第一次開啟的設定視窗是否已完成或略過（見 FR-7.4） |
| `ASR_SETUP_COMPLETED` | `False` | 即時 | 是否已在彈窗中選過語音辨識模式（見 FR-7.5）；舊使用者更新後會被問一次 |
| `CORRECTION_PROVIDER` / `CORRECTION_MODEL` | `ollama` / `qwen3.5:4b` | 即時 | 目前僅支援 ollama |
| `DB_URL` | `backend/data/meetings.db` 絕對路徑 | 重啟 | |
| `API_HOST` / `API_PORT` | `127.0.0.1` / `8000` | 重啟 | 僅 `python -m backend.main` 使用；`app.py` 固定綁 `127.0.0.1`，port 見 §3。主持人入口不對外：區網的人一律從區網共用的共用入口進來（FR-10） |

設定可在前端設定面板修改（`PUT /api/settings` 寫回 `.env`；寫入時去除換行與前後空白）。設定面板顯示的值一律取自程式實際使用的設定（`config.Settings`），不另寫預設值。

---

## 5. 功能需求（已實作）

### FR-1 本機雙軌錄音
- FR-1.1 列出本機麥克風與 WASAPI loopback 裝置，並提供建議預設值：Windows 目前的預設錄音裝置、預設播放裝置的 loopback（`GET /api/audio-devices`）。
- FR-1.2 開始錄音時建立一筆會議記錄（`platform=local`），同時開啟麥克風軌與系統音訊軌（`POST /api/local-recording/start`），回應附上實際開啟的裝置名稱（`devices`）。
- FR-1.2a 設定的裝置 index 已失效時改用預設裝置；兩軌都無法開啟時回傳 `ok: false` 並撤銷該筆會議，不得假裝錄音中。
- FR-1.2b 首次錄音載入 Whisper 期間，後端其他 API 與 WebSocket 仍須正常回應。
- FR-1.3 兩軌各自依停頓斷句，轉為 16 kHz mono；RMS 過低的片段直接丟棄。
- FR-1.4 停止錄音時等待收音執行緒結束、送出剩餘緩衝，並等最後一段語音轉錄完（最多 60 秒）才回應，將會議狀態設為 `completed` 並記錄 `stopped_at` 與 `duration_sec`（`POST /api/local-recording/stop`）。
- FR-1.5 同一時間只允許一場錄音（含「載入模型中」重複按開始）。
- FR-1.6 暫停 / 繼續（`POST /api/local-recording/pause`、`/resume`）：暫停前已收到的語音先送出轉錄，暫停期間的聲音不收錄；會議狀態改為 `paused` 並廣播 `meeting_pause` / `meeting_resume`；`/api/status` 回報 `recording_state`（idle / recording / paused）。
- FR-1.7 會議時間軸不含暫停期間：逐字稿時間戳與 `duration_sec` 皆扣除暫停時間，與前端計時器一致。

### FR-2 即時轉錄
- FR-2.1 以 Faster-Whisper 轉錄每個片段，GPU 同一時間只跑一個推論。
- FR-2.2 品質守門：重複 bigram 比例 > 50%、每秒字數 > 25、靜音卻輸出 > 5 字、推論 > 30 秒的結果丟棄；
  Whisper 把 `initial_prompt` 原樣吐出的段落（≥ 80% 字元依序出現在 prompt 中）丟棄。
- FR-2.3 通過的段落寫入 SQLite、經 WebSocket `/ws/transcript` 推送 `transcript` 事件，並在背景執行緒索引至 ChromaDB（不阻塞推送）。
- FR-2.4 段落時間戳為相對會議開始的秒數。
- FR-2.5 邊說邊出字：還在說話時，約每 1 秒以 greedy 解碼轉錄「到目前為止的這一句」，經 WebSocket 推送 `transcript_partial`（不寫入 DB、不建 RAG 索引）；前端每位說話者一行淡色斜體，收到該說話者的正式文字時取代。正式語句一律優先；對方正在說話時不顯示麥克風的暫定文字（可能只是喇叭回音）；這句最後沒有正式文字時推送空字串讓畫面清除。
  實測（即時模擬，台大 ML 課程 16.6 分鐘、breeze-asr-25）：畫面文字落後說話 1.3 秒（中位數，90% ≤ 2.0 秒），每 1.15 秒更新；正式文字正確率 95.0%，連續講課時每段在說完後約 2.4 秒出現。
- FR-2.6 breeze-asr-25 以字幕風格輸出（無標點、以空白分隔停頓）：中文之間的空白轉為「，」，句末補「。」（「嗎」結尾補「？」），中英之間的空白保留。

### FR-3 即時糾錯（選用，預設關閉）
- FR-3.0 預設關閉（`ENABLE_CORRECTION=False`）。2026-12-01 實測本地小模型糾錯不可靠：qwen3.5:2b 在 8 句測試中改壞 4 句正常句子，qwen3.5:4b 搭配加強提示詞仍會把「下周五」改成「本週五」；且糾錯結果直接覆蓋原文、無法還原。若要重新啟用，需先具備保留原文與限制改動範圍的防護。
- FR-3.1 每個段落送本地 Ollama（原生 `/api/chat`，關閉思考）修正同音錯字，逾時 10 秒、不重試；連不上 Ollama 時暫停 60 秒。
- FR-3.2 模型輸出長度 > 原文 2 倍 + 10 字、或只有思考內容時，保留原文。
- FR-3.3 有修正時更新 DB、以修正後文字覆寫 ChromaDB 索引，並推送 `transcript_correction` 事件。

### FR-4 會議管理與匯出
- FR-4.1 會議列表（分頁）、單筆會議、完整逐字稿（`/api/meetings/*`）。
- FR-4.2 匯出逐字稿為 `.txt` 與 `.json`，存於 `backend/data/transcripts/`，並可下載。檔名與檔頭時間為本機時間。
- FR-4.4 時間格式：資料庫以 UTC 儲存；API 與 JSON 匯出一律帶時區標記（`+00:00`），由前端換算顯示為本機時間。
- FR-4.3 匯出時附摘要：設定雲端 LLM 時由 LLM 產生（參與者發言、關鍵議題、待辦事項）；否則以本地關鍵字抽取產生。

### FR-5 AI 會議問答
- FR-5.1 可選定單場、多場或全部會議作為問答範圍。
- FR-5.2 檢索採混合式：ChromaDB 向量（multilingual-e5-base, cosine）+ BM25，以 RRF（k=60）融合。
- FR-5.3 支援非串流與 SSE 串流回覆；串流時先送引用來源（`sources`），再逐段送回覆，最後送 `done`。
- FR-5.4 過濾推理模型輸出中的 `<think>…</think>` 思考鏈（串流與非串流、摘要、糾錯皆適用）。
- FR-5.5 可手動重建單場或全部會議的索引，並查詢索引統計。

### FR-6 檔案管理
- FR-6.1 上傳 / 列出 / 播放 / 刪除錄影（.webm .mp4 .mkv）、錄音（.wav .webm .mp3 .ogg .flac）、逐字稿（.txt .json）。
- FR-6.2 同名檔案自動加序號，不覆蓋。
- FR-6.3 下載 / 刪除只接受該資料夾內的單一檔名；含路徑、`..`、磁碟代號者一律 404。

### FR-7 設定
- FR-7.1 讀取設定時 API Key（長度 ≥ 12）遮蔽為前 4 + 後 4 碼；前端回傳遮蔽值時不覆寫原 Key。
- FR-7.2 回報變更是否需要重啟。Whisper 模型 / 裝置 / 精度不需重啟：下次開始錄音時重新載入（回報 `asr_changed`）。
- FR-7.3 代理查詢 OpenRouter 模型列表。
- FR-7.4 第一次開啟時跳出設定視窗：AI 問答與摘要（預設「不使用」，金鑰預設為空；選用時說明逐字稿會傳送到該服務）、AI 即時校正（預設不勾選，附改變原意的風險說明）。按「儲存」或「略過」後寫入 `SETUP_COMPLETED=True`，之後不再出現。
- FR-7.5 語音辨識模式：第一次開啟的視窗（`ASR_SETUP_COMPLETED` 未設定時，舊使用者也會被問一次）與設定頁提供「顯示卡（GPU）/ 只用 CPU」各三種模式（`core/asr_presets.py`）：CPU 為速度最快、平衡、準確度最高；GPU 為省資源、速度最快、準確度最高（NVIDIA 上三種出字速度差不多，以顯示卡記憶體區分）。每個模式並列正確率、邊說邊出字落後、說完多久出字、佔用、下載大小與一句說明。
  - 偵測這台電腦的 NVIDIA 顯示卡、Intel 內顯、CPU 型號與執行緒數：預選建議模式（有顯示卡 → GPU 準確度最高；只有 CPU → 8 執行緒以上平衡、以下速度最快）；不能用的模式停用並說明原因（Intel 內顯只支援準確度最高）；可能跟不上的模式加註提醒（CPU 準確度最高 < 12 執行緒、平衡 < 8 執行緒、AMD CPU 未實測）。
  - 只寫入 `WHISPER_MODEL` / `WHISPER_DEVICE` / `WHISPER_COMPUTE_TYPE`；手動改過而對不上任何模式時顯示為自訂，未重新選擇時存檔不改動。
  - 只有一個選擇（最後點選的卡片）；切換 GPU / CPU 分頁只是查看，不會改變選擇。第一次開啟的視窗在硬體偵測完成、且選定模式前不能儲存。

### FR-9 輸出語言：一律繁體中文
- FR-9.1 所有呈現給使用者的文字一律為繁體中文（台灣字形）：逐字稿、即時糾錯結果、會議摘要、AI 問答（串流與非串流）、API 錯誤訊息、匯出檔。
- FR-9.2 不只靠提示詞要求：Whisper 的 `initial_prompt` 與 LLM 提示詞（`ZH_TW_RULE`）之外，輸出端一律經 `backend/core/zh_text.py` 轉換保底（實測使用者明確要求簡體時仍輸出繁體）。
- FR-9.3 只轉換判定為簡體的文字；已是繁體、日文、英文的文字不得被改動（例：回天、北斗、台灣、支持、導入、残り 皆維持原樣）。轉換採 OpenCC `s2tw`（字形），不做詞彙替換（`s2twp` 會把「支持」改成「支援」）。
- FR-9.4 逐字稿標點正規化為全形：不成對的全形括號「（」「）」→「，」（Whisper 常拿來當逗號，成對的保留）；`,?!;:` 及 Whisper 的小型變體標點（`﹐﹑`）→ `，？！；：、`；中文後的 `．` → `。`；不動數字、小數、英文中的半形標點。
- FR-9.5 例外：人名、專有名詞、英文原文（含英文發言的逐字稿）保留原文；英文發言不翻譯。
- FR-9.6 後端 log 為開發者用途，維持英文。
- FR-9.7 既有資料以 `scripts/convert_db_to_traditional.py` 一次性轉換（預設預覽；`--apply` 先備份 DB 再寫入並重建索引）。

### FR-8 桌面殼
- FR-8.1 `app.py` 背景啟動後端，15 秒內就緒後開啟 1400×900 原生視窗（最小 1000×600）。
- FR-8.2 偏好 port 被佔用時自動改用備援 port；只把 MeetingOS 自己的 `/api/status` 回應視為就緒，後端啟動失敗時立即結束。

### FR-10 區網共用（2026-12-12；規格 `.claude/SPEC-2026-12-12-lan-sharing.md`）
- FR-10.1 主持人在設定開啟「區網共用」並設定共用密碼（至少 8 字，只存 scrypt 雜湊於 `backend/data/sharing.json`）後，另開共用入口（預設 port 8765，綁 0.0.0.0）。從共用入口進來的請求一律是檢視者，不看來源 IP（`backend/api/viewer_gate.py`）。
- FR-10.2 檢視者需登入（HttpOnly、SameSite=Strict cookie，12 小時）；同一 IP 連續輸錯 5 次鎖 5 分鐘；改密碼、關閉共用、程式重開都會讓所有檢視者登出。
- FR-10.3 檢視者只能用白名單內的功能：看分享的會議（清單、逐字稿、錄音中的即時逐字稿）、問 AI 助手（檢索範圍只限分享的會議）、下載分享會議的匯出檔（txt / json）。錄音控制、設定、檔案、編輯、刪除、錄音檔與錄影檔等其餘 API 一律 403。
- FR-10.4 新錄音預設分享（可在設定關閉）；上傳檔案轉的逐字稿與既有的舊會議預設不分享；主持人可在歷史會議逐場切換（👥 / 🔒）。
- FR-10.5 檢視者畫面隱藏所有控制，標示「👀 檢視模式」；錄音中晚到會先補上從頭的逐字稿再即時更新；手機等窄螢幕以分頁切換逐字稿與 AI 助手。主持人停止時，其他畫面（含主持人的其他分頁）只更新畫面，不再送出停止或匯出。

### FR-11 外出連線（2026-12-13；規格 `.claude/SPEC-2026-12-13-external-access.md`）
- FR-11.1 主持人在設定的「🌍 外出連線」以 Cloudflare 通道產生 HTTPS 網址：臨時網址（免帳號，每次不同）或固定網址（使用者自己的通道金鑰與網域）。權限與區網檢視者相同。
- FR-11.2 通道只接到外部入口（預設 port 8766，綁 127.0.0.1）。只有外部入口以 `CF-Connecting-IP` 作為來源 IP（登入鎖定依此計算）並視為 HTTPS（cookie 加 Secure）；區網入口不讀這個標頭。
- FR-11.3 開啟外出連線時檢視者密碼至少 12 字；外部登入另有總量鎖定（10 分鐘內錯 30 次 → 暫停外部登入 10 分鐘）。檢視者的回應都加上 X-Frame-Options: DENY、nosniff、no-referrer。
- FR-11.4 不會在程式啟動時自動開啟；關閉區網共用、密碼改短、程式結束時一併關閉。通道金鑰存於 `backend/data/sharing.json`，不經 API 回傳，以環境變數傳給 cloudflared。
- FR-11.5 臨時網址不支援 SSE：從臨時網址進來的檢視者，AI 助手改為整段回覆。
- FR-11.6 找不到 cloudflared 時可一鍵下載（GitHub 官方 release，與 GitHub API 公布的 SHA256 比對，不符即刪除）。

### FR-12 會後自動分辨說話者（`backend/services/diarization.py`、`backend/core/diarization.py`）
- FR-12.1 設定「自動分辨說話者」（`AUTO_DIARIZATION`，預設開）：錄音停止、檔案轉完後在背景分析，系統音訊（線上的對方）與匯入檔案的段落改成「說話者 1」「說話者 2」…；使用者已改過名稱的段落不覆蓋；只分出一位時維持原名稱。語句暫存於 `backend/data/speech_tmp/`，分析完刪除。
- FR-12.2 會議室模式（`ROOM_DIARIZATION`，預設關；2026-12-13）：麥克風是實體會議室多人共用時開啟，麥克風那一軌也分析，段落改成「現場 1」「現場 2」…，與線上對方的「說話者 N」分開。只改仍是錄音當時「你的名稱」的段落。
- FR-12.3 程式在分析完成前被關閉：下次啟動接著分析；會議已刪除或已關閉功能時刪除暫存（關閉會議室模式時只刪現場的暫存）。
- FR-12.4 分析改了名稱、且這場已有匯出檔（停止錄音時自動匯出的檔案在分析完成之前產生）：自動重新匯出（2026-12-13）。沒有匯出過的會議不主動產生匯出檔。匯出一次只執行一份，最後寫入的一定是最新的名稱。

### FR-13 參與者名單與人員進出紀錄（2026-12-13；規格 `.claude/SPEC-2026-12-13-participants.md`）
- FR-13.1 檢視者登入時必填名稱（1～30 字），瀏覽器記住名稱下次自動帶入；後端依 User-Agent 判斷裝置（手機／平板／電腦／其他）、瀏覽器、作業系統（iPad 以觸控螢幕判斷）。
- FR-13.2 標題列「👥 參與者 N」（檢視者一律顯示；主持人開啟區網共用時顯示），人數即時更新；按下顯示名單。主持人看名稱、角色、裝置、瀏覽器／系統、連線方式（區網／外出）、IP、進入時間；檢視者只看名稱、角色、裝置、進入時間，自己標示「（你）」（`GET /api/participants`）。
- FR-13.3 在會議裡＝頁面的即時推送連著；同一次登入多個分頁算一位；斷線 20 秒內回來不算離開；頁面每 15 秒送 ping，檢視者 45 秒沒有訊息即視為離開；離開頁面時主動關閉連線。
- FR-13.4 錄音中的進出寫入 `meeting_attendance`（主持人也記一筆；開始時已在線上的人從開始時間算起，停止時仍在的人以停止時間結束，寬限時間中的人以斷線時間結束）；不存 IP、瀏覽器、系統；刪除會議時一併刪除。
- FR-13.5 匯出的 txt 加上「👥 人員進出紀錄」（名稱｜角色｜裝置｜進入｜離開｜停留；只有主持人時不加），json 加上 `attendance`。
- FR-13.6 登出、改密碼、關閉共用、登入到期：已連著的檢視者即時推送立即中斷並從名單移除（修正原本改密碼後仍會收到即時逐字稿）。

### FR-14 錄影、錄音檔、與逐字稿同步、會議資料夾（2026-12-13；規格 `.claude/SPEC-2026-12-13-recording-and-folders.md`）
- FR-14.1 每場會議一個資料夾（預設 `backend/data/meetings/`，設定 `MEETING_OUTPUT_DIR` 可改，只影響之後的會議）：名稱為本機開始時間＋會議名稱，路徑存在 `meetings.folder`；改會議名稱時資料夾一起改（錄音、背景轉逐字稿進行中不改）。匯出的 `逐字稿.txt` / `逐字稿.json`、`人員進出紀錄.csv`（有檢視者時）、`錄音.m4a`、`錄影.mp4` 都放在這裡。舊的匯出檔（`backend/data/transcripts/`）仍可下載。
- FR-14.2 錄音檔：收音模組送給切句器的 16 kHz 聲音（含補的靜音、扣除暫停）同時寫入暫存，停止後兩軌混音並編碼為 AAC。錄音檔第 0 秒對應的會議時間記為 `audio_offset`。
- FR-14.3 錄影：錄音中按「🎥 錄影」，以瀏覽器的 `getDisplayMedia` 讓使用者選整個螢幕或某個視窗，MediaRecorder 編碼（優先 H.264 mp4，否則 webm），每 5 秒上傳一段；暫停、停止與錄音同步；可分多段。停止錄音後在背景把錄音中對應的時段合進影片（不重新編碼畫面），合併失敗保留原始錄影；停止後才到的上傳一律拒絕；程式當機留下的暫存在下次啟動時補做。
- FR-14.4 回放同步：「📂 歷史」打開會議時顯示錄影（沒有則錄音）播放器；點段落時間跳到「段落時間 − 錄影 offset」（錄音為 − `audio_offset`），播放時標示目前的段落。
- FR-14.5 刪除會議時可選擇一併刪除資料夾裡程式產生的檔案；使用者自己放的檔案保留，資料夾空了才刪。
- FR-14.6 錄影、錄音、資料夾相關 API 只限主持人（守門層與處理函式都擋檢視者）；檢視者仍只能下載分享會議的逐字稿 txt / json，回應不含伺服器上的路徑。
- FR-14.7 錄音中的主畫面（2026-12-13 起取代原本的浮動字幕）：主持人畫面顯示錄影畫面（有錄影時是正在錄的螢幕或視窗，沒有時黑底），最新 2 句字幕與暫定文字疊在底部；完整逐字稿框錄音中預設關閉，「📝 逐字稿」按鈕（Ctrl+Shift+S）開關，停止錄音與開啟歷史會議時打開。檢視者不變（一律顯示逐字稿）。設定「即時字幕」改名「即時轉錄」（`LIVE_TRANSCRIPTION` 不變）。
- FR-14.8 回放字幕與字幕檔：回放時字幕疊在影片底部（只有錄音時在播放列上方）；每段錄影旁存同名 `.srt`（UTF-8 BOM、「說話者：文字」、時間換成錄影的時間，只放錄影期間出現的句子）。每句結束時間＝開始＋字數÷4＋1 秒（2～10 秒），不超過下一句開始，被錄影起訖切到不足 0.3 秒的不放；錄影合併完成與每次匯出時重寫，錄影期間沒有任何一句時刪除。

---

## 6. 非功能需求

| 編號 | 類別 | 需求 | 現況 |
| --- | --- | --- | --- |
| NFR-1 | 隱私 | 原始音訊不離開本機 | ✅ STT 全在本機 |
| NFR-2 | 隱私 | 逐字稿文字送往外部服務需由使用者明確選擇 | ⚠️ 選擇 openrouter / openai_compatible 後，摘要與問答會把逐字稿內容送到該服務 |
| NFR-3 | 安全 | 主持人入口僅供本機存取，拒絕其他網站的請求；區網的人只能從需要登入的共用入口進來 | ✅ 跨站 HTTP / WebSocket 一律拒絕；`app.py` 綁 127.0.0.1，`backend.main` 的 `API_HOST` 預設也改為 127.0.0.1（2026-12-12）。區網共用見 FR-10。⚠️ 區網內傳輸未加密（HTTP）；外出存取經 Cloudflare 通道為 HTTPS（FR-11，資料經過 Cloudflare） |
| NFR-4 | 機密 | API Key 與個資不進版控、不出現在前端 | ✅ `.gitignore` 排除 `.env` 與 `backend/data/`；提交前 git hook 與 CI 以 `scripts/dev/check_private_files.py` 檢查檔案、金鑰值與個人 email；前端只拿到遮蔽值 |
| NFR-5 | 延遲 | 說話後 2 秒內在畫面看到文字（暫定文字） | ✅ breeze-asr-25 即時模擬：落後 1.3 秒（中位數），90% ≤ 2.0 秒（FR-2.5） |
| NFR-5c | 延遲 / 正確率（Intel 內顯） | 沒有 NVIDIA 顯示卡、有 Intel 內顯時維持 Breeze 的正確率 | ✅ Iris Xe（OpenVINO）：完整課程 95.10%；5 分鐘即時模擬暫定文字落後 4.1 秒、正式文字從開口算中位數 21.8 秒、約佔 1 個 CPU 核心 |
| NFR-5b | 延遲（只用 CPU） | 沒有 NVIDIA 顯示卡時仍能邊說邊出字，且不把 CPU 佔滿 | ⚠️ small、i7-13700H 只用 CPU 即時模擬：暫定文字落後 2.3 秒（改版前 3.6 秒）、約每 2.7 秒更新（3.0 秒）、正式文字最慢一成 26.5 秒（29.8 秒）、佔用約 3.4 核心（4 核心全滿）；正確率仍是 small 的水準（約 81%）。Breeze 在 CPU 上處理短句仍比說話慢，未採用 |
| NFR-5a | 正確率 | 台灣華語、中英夾雜會議 ≥ 95% | ✅ 台大 ML 課程 95.3%（離線）/ 95.0%（即時模擬）；其他資料見 §2.1 正確率表 |
| NFR-6 | 穩定 | 長時間錄音不洩漏 VRAM | ✅ small 模型 2 分鐘連續推論 VRAM 無成長（exp1 / exp4） |
| NFR-7 | 容錯 | RAG 索引、糾錯、LLM 失敗不中斷轉錄 | ✅ 皆為 non-fatal |
| NFR-8 | 資料 | 執行期資料集中於 `backend/data/`，不進版控 | ✅ |
| NFR-9 | 隱私 | 日誌不得寫入會議內容（逐字稿、摘要、問答），只記長度、講者、耗時等資訊 | ✅ 由 `test_no_content_logging.py` 檢查 |

---

## 7. 已知限制與尚未實作

### 7.1 已知缺陷（待修）
目前沒有。

不修：兩軌共用單一轉錄 worker（雙方同時說話時後到的一段需等前一段）。實測（RTX 4050、small、兩段約 11 秒語音）：
輪流轉錄 0.45 / 0.9 秒完成，同時轉錄（num_workers=2）兩段都 0.93 秒、顯示卡記憶體多 160 MiB；CPU 上輪流 3.3 / 6.7 秒、同時 5.5 / 5.5 秒。
同一裝置上並行沒有加速，只把延遲平均掉，因此維持輪流。

### 7.1a 已修正（2026-12-01，詳見 `.claude/REPORT-2026-12-01-runtime-fixes.md`）
- Whisper 重複吐出提示詞（實測「請務必使用繁體中文，請務必使用繁體中文，請務必使用繁體中文，」，既有資料 327 段中 1 段）未被提示詞回聲偵測擋下：整段比對時重複使比例偏低。改為再逐子句檢查，每個子句都是提示詞片段才丟棄；以既有資料驗證，只多擋下這 1 段。
- 用喇叭開會時，對方的聲音被麥克風再收一次、記在「我」名下（既有資料 72 段麥克風段落中 4 段與同時段系統音訊幾乎同字）。改為比對文字（`backend/core/echo_filter.py`）：麥克風一句的時間有一半以上與系統音訊語句重疊、且文字依序相同的比例 ≥ 50%（少於 8 字需 ≥ 90%，少於 4 字不判斷）才視為回音、不記錄。收音端在系統音訊同時段還有未送出的語音時，暫緩送出麥克風那句（最多 3 秒），確保系統那句先轉錄。以課程錄影前 / 中 / 後各 2 分鐘實測（Whisper small）：自己說話 85 段無一誤刪（相似度最高 0.36），回音（比底噪高約 10 dB）扣除 Whisper 幻覺後全數濾除；實機錄到的真人對話也無誤刪。限制：回音小聲到被轉成完全不同的文字、或 Whisper 對回音產生「Thank you.」等幻覺時，仍會留下。
- （2026-12-07）網路影片模擬（座談會影片當系統音訊、麥克風 = 喇叭回音 8% 音量 + 底噪 + 自己插話 3 次，Breeze、語言自動）發現 25 段「我」之中 19 段是回音：8 段因對方連續說話超過 3 秒、系統那句還沒切出來（暫緩上限太短）；12 段是小聲回音被辨識成別的字或英文（文字相似度 0.2～0.5，與自己說話的 0.1～0.45 重疊，文字無法區分）。改為：(1) 轉錄前比對兩軌音量起伏（相關係數 ≥ 0.8 視為回音）；(2) 暫緩上限改為「強行截斷秒數 + 2 秒」，只在系統音訊未送出的語音與麥克風這句重疊一半以上時暫緩。離線評估（各 400 句 2～15 秒，回音模擬延遲、去低頻、殘響、底噪）：回音判出 98.8%（比底噪還小聲的回音 69%）；自己說話（對方安靜 / 戴耳機）誤判 0%；自己說話時同時有回音誤判 2.8%，全部發生在回音只比自己小 6 dB（喇叭很大聲）的情況，回音小 14 dB 以上時 0%。同一段模擬重跑：漏網的回音 19 段 → 1 段（「I think.」，太短無法判斷），自己插話 3 次全部保留；自己說的話從開口到出現中位數 16.5 秒（對方 16.3 秒），輪流說話不因暫緩變慢。
- 切句從未依停頓觸發（2026-12-03 實測）：以「多久沒收到資料」判斷停頓，但麥克風、以及會議中的系統音訊（會議軟體持續送出無聲音訊）一直有資料，結果每 10 秒硬切一段並重疊 1 秒。既有資料中，系統音訊 73%、麥克風 45% 的相鄰段落間隔約 10 秒，系統音訊 76/234 段結尾被攔腰切斷、28 段與下一段開頭重複。改用 Silero VAD 判斷人聲（`backend/core/segmenter.py`）：實測每句一段、說完約 1.7 秒出字（原 4.4～5.8 秒，最後一句要等停止），不再重複。同時修正：段落時間戳記改為開口說話的時間（原為切段時間，晚 8～10 秒）；44.1 kHz 裝置降採樣錯誤（輸出 14.7 kHz 卻當 16 kHz，語速快約 9%）；轉錄端靜音門檻降為 0.001（實測 rms 0.0014 的語音可正確辨識，20 秒無人說話不產生任何段落）。
- 小聲的語音整句遺失（2026-12-03 全功能複查時實測）：收音端以 RMS ≥ 0.002 切段送出，轉錄端卻以 < 0.005 判為靜音直接丟棄且不留紀錄；喇叭音量小、說話小聲時整句消失（實測 rms 0.0048、0.0024 的句子都被丟掉）。兩端改用同一個門檻常數，轉錄端丟棄時記錄長度與講者。
- 問答阻塞整個後端（實測第一次問答期間其他請求等待 20.9 秒，含即時逐字稿推送）：檢索、LLM 呼叫、串流迭代改在執行緒執行（修正後最長等待 0.42 秒）；embedding 模型初始化加鎖，避免問答與錄音索引同時載入兩次。
- 設定面板顯示的預設值與程式實際使用的不一致（顯示 small / cpu / int8 / zh，實際 large-v3 / cuda / int8_float16 / auto）。改為一律讀取 `config.Settings`；預設 Whisper 模型改為 small；cuda 失敗時自動改用 CPU。
- 【安全】下載端點路徑跳脫（實測）：`GET /api/meetings/{id}/download/..%5C..%5C.env` 可讀到 `backend/.env`（含 API 金鑰）。所有下載 / 刪除端點改為只接受資料夾內的單一檔名（`backend/core/safe_path.py`）。
- 【安全】CORS 為 `*`：瀏覽器中任何網頁都能讀取本服務的會議資料、發出開始錄音等請求；WebSocket 不受 CORS 限制，任何網頁都能接收即時逐字稿。改為同源檢查中介層（`backend/api/origin_guard.py`），HTTP 與 WebSocket 的跨站請求一律 403。
- 日誌寫入會議內容：每段逐字稿全文、糾錯前後文字、提示詞回聲段落以 INFO 寫進日誌。改為只記長度 / 講者 / 耗時；新增 `test_no_content_logging.py` 以語法樹掃描所有日誌語句（CI 的關鍵字規則抓不到這類語句）。
- Whisper 以不成對的全形括號「（」「）」代替逗號（既有資料約 5% 段落）：不成對者改為「，」，成對者保留；既有 16 段已轉換。
- 即時糾錯從未成功：Ollama 未啟動時每段重試 3 次（約 30 秒）並洗出錯誤 log；Ollama 啟動時 qwen3.5 推理模型先輸出大量思考（實測 87 秒仍無答案）必定逾時。改用 Ollama 原生 API 並關閉思考（約 1～3 秒），連不上時暫停 60 秒且只記一次警告。
- 停止錄音時最後一句遺失（實測重現）：收音停止時送出的最後片段，轉錄 worker 隨即被取消而未處理。改為先轉錄完佇列再停止；前端改為等停止完成才匯出；每場重建轉錄佇列，避免上一場殘留片段混入下一場；開始 / 停止互斥。
- 時區：DB 存 UTC 但輸出未標時區，前端把 16:40 的會議顯示成 08:40；匯出檔頭與檔名、前端錄影預設檔名皆為 UTC。改為 API / JSON 輸出加 `+00:00`，匯出檔與檔名用本機時間（`backend/core/timeutil.py`）。
- 前端「暫停」只改畫面、後端照常收錄；新增後端暫停 / 繼續，時間軸扣除暫停期間。
- 前端開始錄製時計時器被啟動兩次（兩倍速、停止後仍在跑）；在暫停狀態下停止，下次錄製按鈕仍顯示「繼續」。
- 停止錄音時與收音執行緒競態，原生層 access violation 導致整個程序崩潰（exit 139），會議狀態卡在 `recording`。
- 停止錄音未記錄 `stopped_at` / `duration_sec`（寫到不存在的欄位 `ended_at`）。
- 設定檔裝置 index 失效時兩軌都開不起來，API 仍回傳 `ok: true`；自動選擇挑到虛擬裝置 / 螢幕音訊。
- 首次錄音同步載入 Whisper、首次索引同步載入 embedding 模型，阻塞整個後端。
- 糾錯後 ChromaDB 索引未更新。
- Whisper `initial_prompt` 回聲被當成逐字稿。
- 非串流 LLM 回覆（會議摘要等）未移除 `<think>` 思考鏈。
- 防毒 SSL 掃描環境下所有 HTTPS 失敗（AI 問答 500、LLM 摘要退回關鍵字抽取）。
- ASUS Gear Link 佔用 port 8000 時 `app.py` 無法啟動。
- `backend.main` 在非 Windows 環境無法 import（CI api-docs job 失敗）。

### 7.2 規劃中（見 design-blueprint.md）
- 資料加密（SQLCipher、欄位加密、向量庫加密）
- Discord / LINE / Google Meet 平台整合（`backend/integrations/` 目前只有介面）。畫面上原本的 LINE、Google Classroom、部署模式切換是沒有後端的假介面，2026-12-12 已移除（理由與找回方式見 `.claude/DECISION-2026-12-12-remove-mock-ui.md`）
- 會議錄影（螢幕／鏡頭）與錄製範圍：畫面上原本的「鏡頭/畫面來源」「錄製範圍」與「系統執行中／啟動系統」是沒有作用的假介面，2026-12-13 已移除（見 `.claude/DECISION-2026-12-13-remove-mock-ui-2.md`）
- 說話者辨識：會後自動分辨已實作（FR-12）；即時（錄音中）分辨尚未規劃
- 個人帳號（目前檢視者共用一組密碼，見 FR-10、FR-11）
- 對應 CI 中的 encryption / rag / session / api / discord 測試群組
