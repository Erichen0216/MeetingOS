# MeetingOS 系統架構書 (最新修訂版)

> **最後更新**：2026-12
> **狀態**：核心架構與 LLM 多供應商整合 (v2.0)
> **相關文件**：[requirement.md](requirement.md)（需求與環境）、[design-blueprint.md](design-blueprint.md)（早期完整設計藍圖，多數章節尚未實作）

---

## 1. 系統概覽

MeetingOS 是一套**本地優先、輕量級且具備高隱私性**的智能會議紀錄與問答平台。系統以 Python FastAPI 作為核心後端，搭配單頁式 (SPA) 的輕量化 HTML/JS 前端，提供極低延遲的語音轉文字、即時 AI 糾錯、自動會議摘要與 RAG (檢索增強生成) 會議問答功能。

核心設計理念圍繞在：**「隱私安全（語音資料不出本地）、彈性擴充（支援多種雲端/本地 LLM），以及極致輕量的前端體驗」**。

---

## 2. 核心功能規格

1. **即時語音轉錄 (Local STT)**
   - 透過本地 `Faster-Whisper` 進行音訊串流轉錄，保證語音原始檔不外流。
   - 支援動態靜音偵測 (VAD) 與語意切片，優化斷句邏輯。
2. **即時 AI 糾錯 (Local LLM Guard)**
   - 使用本地端 `Ollama` 部署輕量級模型（如 `qwen3.5:4b`）即時進行錯字糾正。
   - 具備防護機制（當模型回覆過長或格式錯誤時自動捨棄，保障錄音文字完整性）。
3. **多來源 LLM 整合與問答 (RAG Chat)**
   - 後端利用 ChromaDB（向量）+ BM25（關鍵字）混合檢索，以 RRF 融合排序。
   - 支援對話上下文檢索 (RAG) 以進行即時會議問答。
   - 支援切換多種大語言模型：
     - **Extractive** (純本地演算法提取)
     - **OpenRouter** (統一 API 聚合層)
     - **OpenAI 相容 API** (支援 MiniMax 國際版等自訂 Base URL)
4. **動態設定**
   - 設定面板寫入 `backend/.env`。LLM 相關設定每次呼叫時重新讀取，立即生效；
     Whisper 參數與 `ENABLE_CORRECTION` 在啟動時載入，變更後需重啟後端。

---

## 3. 系統架構圖 (Architecture)

```mermaid
graph TD
    Shell[Desktop Shell: app.py / pywebview] --> UI
    UI[Frontend: frontend/index.html] <-->|REST / WebSocket 逐字稿 / SSE 問答| API[Backend: backend/main.py]

    subgraph Backend API [api/ — HTTP / WS 路由層]
        API --> RecAPI[recording.py / system.py]
        API --> ChatAPI[chat.py]
        API --> OtherAPI[meetings.py / files.py / settings.py / transcript.py]
    end

    subgraph Service [services/ — 應用流程與狀態]
        RecAPI --> RecSvc[recording.py: 錄音狀態 + 轉錄回調]
    end

    subgraph Audio Processing [core/ — 語音處理]
        RecSvc --> LocalAudio[local_audio.py: 麥克風 + WASAPI Loopback]
        RecSvc --> AudioCore[audio_pipeline.py: Faster-Whisper STT]
        AudioCore --> QualityGuard[stt_quality_guard.py]
        RecSvc -.->|錯字糾正| Ollama[Local Ollama: qwen]
    end

    subgraph AI & Knowledge [core/ — AI 與知識庫]
        ChatAPI --> RAG[rag.py: ChromaDB + BM25 + RRF]
        ChatAPI --> LLMCore[llm.py]
        LLMCore --> OpenRouter[OpenRouter Cloud API]
        LLMCore --> CustomLLM[OpenAI-Compatible API / MiniMax]
    end

    subgraph Data Persistence [資料持久層 backend/data/]
        RecSvc --> SQLite[(SQLite: meetings.db)]
        RecSvc --> RAG
        RAG --> ChromaDB[(ChromaDB: chroma/)]
        OtherAPI --> FS[recordings/ audio/ transcripts/]
        OtherAPI <--> EnvFile[backend/.env]
    end
```

---

## 4. 目錄結構與模組說明

```
.
├── app.py                     # 桌面啟動器：背景啟動 uvicorn + pywebview 原生視窗（127.0.0.1:8000，被佔用時改 8001～8010）
├── frontend/
│   └── index.html             # 單檔前端（HTML + CSS + Vanilla JS），由 GET / 提供
├── backend/
│   ├── main.py                # FastAPI 組裝：logging、lifespan、CORS、路由註冊、前端 UI
│   ├── config.py              # 讀取 backend/.env → Settings dataclass
│   ├── .env.example           # 設定範本（.env 本身不進版控）
│   ├── requirements.txt       # 生產依賴
│   ├── requirements-dev.txt   # 測試 / 掃描 / lint 工具
│   ├── api/                   # HTTP / WebSocket 路由層（薄層，只做參數處理與回應組裝）
│   │   ├── recording.py       #   /api/audio-devices、/api/local-recording/start|stop
│   │   ├── system.py          #   /api/status、/api/sources
│   │   ├── meetings.py        #   /api/meetings/*（列表、逐字稿、匯出、下載）
│   │   ├── transcript.py      #   /ws/transcript + 廣播函式
│   │   ├── chat.py            #   /api/chat/*（RAG 問答、SSE 串流、索引管理）
│   │   ├── files.py           #   /api/files/*（錄影 / 錄音 / 逐字稿檔案）
│   │   └── settings.py        #   /api/settings/*（讀寫 .env、OpenRouter 模型列表）
│   ├── services/              # 應用層流程：持有狀態、編排 core 元件
│   │   └── recording.py       #   錄音狀態、on_transcript（DB → RAG → WS → 糾錯）
│   ├── core/                  # 核心演算法 / 引擎，不依賴 FastAPI
│   │   ├── local_audio.py     #   PyAudioWPatch 雙軌收音
│   │   ├── segmenter.py       #   人聲偵測切句（Silero VAD）、重取樣至 16 kHz
│   │   ├── echo_filter.py     #   喇叭回音過濾（麥克風收到的系統音訊）
│   │   ├── audio_pipeline.py  #   asyncio queue + Faster-Whisper 推論
│   │   ├── stt_quality_guard.py # Whisper 幻覺偵測
│   │   ├── llm.py             #   LLM 供應商統一介面、摘要、糾錯、串流
│   │   ├── rag.py             #   ChromaDB 向量 + BM25 + RRF
│   │   ├── export.py          #   逐字稿 txt / json 匯出 + 摘要
│   │   ├── zh_text.py         #   繁體中文輸出保證：簡轉繁（OpenCC）+ 中文標點正規化
│   │   └── timeutil.py        #   時間格式：DB 存 UTC，輸出標時區 / 換算本機時間
│   ├── db/                    # SQLAlchemy engine / session / ORM models
│   ├── integrations/          # 平台整合插件介面（目前僅 base.py 抽象類別）
│   ├── schemas/               # （預留）Pydantic schemas
│   ├── tests/                 # pytest
│   └── data/                  # 執行期資料（不進版控）：meetings.db、chroma/、recordings/、audio/、transcripts/
├── scripts/
│   ├── list_devices.py        # 列出本機音訊裝置 index（設定 MIC/LOOPBACK_DEVICE_INDEX 用）
│   ├── convert_db_to_traditional.py # 一次性：既有逐字稿轉繁體 + 重建索引（預設預覽）
│   ├── git-hooks/pre-commit   # 提交前個資 / 金鑰檢查（git config core.hooksPath scripts/git-hooks）
│   ├── dev/check_private_files.py # 個資 / 金鑰檢查（hook 與 CI 共用）
│   └── dev/check_ui_syntax.js # 檢查 frontend/index.html 內 JS 語法
├── experiments/               # Whisper VRAM / 併發 / 穩定性 / CPU vs GPU 實驗與結果
├── docs/
│   ├── architecture.md        # 本文件（現況架構）
│   ├── requirement.md         # 需求與環境規格
│   └── design-blueprint.md    # 早期完整設計藍圖（加密、Discord、Meet 等多數未實作）
└── .github/workflows/ci.yml   # CI：測試、PII / secret 掃描、OpenAPI 產生
```

**分層依賴方向**：`api → services → core → db`。`core` 不 import `api` / `services`；
例外是 `services/recording.py` 透過 `api/transcript.py` 的廣播函式推送 WebSocket 訊息。

---

## 5. 模組詳細設計與流程

### 5.1 LLM 供應商動態切換機制
系統在 `backend/core/llm.py` 中實作了統一的 `_get_openai_client` 介面：
1. 若前端選擇 **OpenRouter**，系統預設帶入 `https://openrouter.ai/api/v1` 的 Base URL。
2. 若前端選擇 **OpenAI 相容 (openai_compatible)**，系統會直接讀取 `.env` 中的 `LLM_BASE_URL` (如 `https://api.minimax.io/v1`)，相容 MiniMax、Groq 或本地 vLLM 等伺服器。
3. 若前端選擇 **Extractive**，系統不發出網路請求，直接在本地執行文本抽取。

### 5.2 語音與 AI 即時糾錯管線
1. **收音**：`core/local_audio.py` 以裝置原生取樣率擷取麥克風與 WASAPI loopback 兩軌；切段執行緒每 0.2 秒取走新資料，以 `core/segmenter.py` 轉 mono 並重取樣至 `16000Hz`（非整數倍取樣率如 44.1 kHz 用內插）。系統安靜時 loopback 不送資料，期間補上等長靜音，時間軸與實際時間一致。
2. **切片**：以 Silero VAD（faster-whisper 內建）判斷人聲，說完後停頓超過 `SILENCE_THRESHOLD_SEC`（預設 1.5 秒）即送出一句；連續說話超過 `MAX_CHUNK_DURATION_SEC`（預設 15 秒）時在換氣空檔切開，不重疊。沒有人聲的音訊直接丟棄。段落時間戳記為開口說話的時間。
   **邊說邊出字**：還在說話的軌道每 1 秒把「到目前為止的這一句」交給轉錄端（`LocalAudioCapture.on_partial`，說話滿 1 秒才開始）。對方正在說話時不送麥克風的暫定片段（可能只是喇叭回音）。
3. **STT**：`core/audio_pipeline.py` 以單一 worker 依序交由 Faster-Whisper 轉錄（Semaphore 確保 GPU 單一存取；實測兩軌同時轉錄不會更快，見 requirement.md §7.1）。預設模型 Breeze-ASR-25（台灣華語 / 中英夾雜微調，`MODEL_ALIASES` 固定模型庫版本）；一般 Whisper 模型在中文或自動偵測時注入 `initial_prompt="以下是一段會議記錄對話，請務必使用繁體中文（台灣）輸出。"`，Breeze 不注入（本身以繁體訓練，注入反而略降）。
   **沒有 NVIDIA 顯示卡**：`WHISPER_DEVICE=cuda` 載入失敗時，依序改用 Intel 內顯（`core/openvino_whisper.py`，OpenVINO GenAI 執行 Breeze 的 int8 OpenVINO 版，一律 greedy、開時間戳記分段以補標點）與 CPU（faster-whisper small）。`igpu` 可直接指定 Intel 內顯。實測 Iris Xe：完整課程 95.10%（NVIDIA 95.25%）、處理時間約為語音長度的 0.38、只佔約 1 個 CPU 核心。`cpu` + breeze-asr-25 以 OpenVINO 在 CPU 執行（設定頁「CPU・準確度最高」）。

   **語音辨識模式**（`core/asr_presets.py`）：CPU 三種（速度最快 base、平衡 small、準確度最高 breeze-asr-25 經 OpenVINO）；GPU 三種（省資源 small、速度最快 large-v3-turbo、準確度最高 breeze-asr-25——實測 NVIDIA 上三者出字速度差不多，差別在正確率與顯示卡記憶體），由 `GET /api/settings/asr-presets` 連同硬體偵測結果（NVIDIA、Intel 內顯、CPU 型號與執行緒數）、建議模式與提醒提供給第一次開啟的視窗與設定頁。選擇後只寫入 `WHISPER_MODEL` / `WHISPER_DEVICE` / `WHISPER_COMPUTE_TYPE`；`WhisperTranscriber.apply_settings` 在下次開始錄音前比對設定，有變更就釋放舊模型、重新載入，不必重啟。
   **自動偵測語言共用編碼**：faster-whisper 自動偵測語言時會把同一段音訊送進編碼器兩次（偵測一次、轉錄一次）；`share_detection_encoding` 讓兩者送進編碼器的輸入完全相同並沿用偵測時的結果，轉錄文字逐字不變。實測 CPU 上轉錄快約 33%（small / Breeze），顯示卡上快 12～16%。
   **暫定文字**：暫定片段以 greedy 解碼轉錄，經 WebSocket 推送 `transcript_partial`（不寫入 DB）；正式語句一律優先，佇列中有正式語句時暫定片段排到後面；同一說話者只處理最新一份，這句已排入正式轉錄後，過時的暫定文字丟棄。這句最後沒有正式文字（雜音、回音）時推送空的 `transcript_partial` 讓畫面清除。前端每位說話者一行淡色斜體，收到該說話者的 `transcript` 時移除。只用 CPU 時，每份暫定文字算完（花 d 秒）休息 d × `CPU_PARTIAL_REST_RATIO`（0.5）秒才算下一份，避免整段會議 CPU 被暫定文字佔滿、正式文字一直排隊；顯示卡上不休息。
4. **品質檢查**：`core/stt_quality_guard.py` 過濾重複 n-gram、字數異常、靜音幻覺。
   **喇叭回音**：兩道判斷。(1) 轉錄前，收音端保留最近 60 秒的系統音訊，比對麥克風語句與同時段系統音訊的音量起伏（`echo_filter.acoustic_echo_score`，20 ms 一格的 dB 包絡、容許 -0.2～+0.5 秒時間差，相關係數 ≥ 0.8 且系統音訊這段時間有聲音）→ 視為回音、不送去轉錄；小聲的回音常被辨識成別的字甚至英文，文字比對抓不到，這道不靠文字。(2) 轉錄後，`EchoFilter` 比對麥克風語句與同時段的系統音訊文字，時間大半重疊且文字幾乎相同者不記錄。為此收音端先送出系統音訊那句：同時段系統音訊還沒送出的語音與麥克風這句重疊一半以上時，麥克風那句暫緩，最多到系統那句強行截斷（強行截斷秒數 + 2 秒）；輪流說話（重疊很少）不暫緩。
5. **落地與推送**：`services/recording.py` 寫入 SQLite、經 `/ws/transcript` 廣播 `transcript` 事件，並在單一背景執行緒索引 ChromaDB（不阻塞事件迴圈）。
6. **糾錯**：非同步呼叫 `Ollama` 修正錯字；若結果有效則更新 DB、覆寫 ChromaDB 索引並廣播 `transcript_correction`，前端附加 `✨` 提示。

### 5.3 前後端通訊
| 通道 | 用途 |
| --- | --- |
| REST `/api/*` | 會議、檔案、設定、錄音控制 |
| WebSocket `/ws/transcript` | 即時逐字稿（`transcript`）、暫定文字（`transcript_partial`）、糾錯、會議事件（server → client 推送） |
| SSE `POST /api/chat`（`stream=true`） | AI 問答串流回覆 |

---

## 6. 技術棧總覽

| 領域 | 技術與框架 | 說明 |
| --- | --- | --- |
| **Backend** | FastAPI, Python 3 | 非同步高效能 HTTP/WebSocket 框架 |
| **Frontend** | HTML5, Vanilla JS, CSS3 | 不依賴大型框架，確保啟動極快與輕量化 |
| **Desktop Shell** | pywebview (Edge WebView2) | 原生視窗包裝 |
| **STT Engine** | Faster-Whisper | 核心語音轉文字引擎 |
| **Audio Capture** | PyAudioWPatch | 麥克風 + WASAPI loopback（僅 Windows） |
| **Database** | SQLite, SQLAlchemy | 儲存會議 Metadata 與逐字稿段落 |
| **Vector DB** | ChromaDB + sentence-transformers | multilingual-e5-base embedding |
| **Keyword Search** | rank-bm25 | 與向量檢索做 RRF 融合 |
| **LLM Gateway** | OpenAI Python SDK | 通用協議，對接 OpenRouter 與第三方相容 API |
| **Local LLM** | Ollama | 負責在背景靜默處理即時糾錯（如使用 qwen 家族） |

---

## 7. 未來展望與擴展方向

1. **使用者隔離 (Multi-tenant)**：若需部署為雲端服務，需引入使用者帳戶體系與 SQLite 資料庫分離。
2. **外掛生態系 (Plugin System)**：目前已有 `integrations` 目錄，未來可擴充自動推播會議紀錄至 Slack/Discord/LINE 的模組。
3. **多模態會議 (Multimodal)**：結合截圖 (OCR) 與簡報畫面，與語音時間軸同步存入 RAG 知識庫中。
