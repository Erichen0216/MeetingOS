# MeetingOS — 智能會議紀錄系統 架構設計書

> **版本**：v1.6  
> **日期**：2026-04-10  
> **狀態**：架構確認階段（v1.6 — Google Meet 整合取代 Google Classroom）

> ⚠️ **這是早期的完整設計藍圖，不代表目前實作。** 加密（SQLCipher / 欄位加密）、Celery、Discord、Google Meet、
> 多用戶認證等章節尚未實作；文中的目錄結構（§10）與 API 清單（§8）也與現況不同。
> 現況架構請看 [architecture.md](architecture.md)，需求與環境請看 [requirement.md](requirement.md)。

---

## 目錄

1. [系統概覽](#1-系統概覽)
2. [核心功能規格](#2-核心功能規格)
3. [部署模式架構](#3-部署模式架構)
4. [技術棧總覽](#4-技術棧總覽)
5. [多重加密架構](#5-多重加密架構)
6. [各模組詳細設計](#6-各模組詳細設計)
7. [資料庫 Schema](#7-資料庫-schema)
8. [API 設計](#8-api-設計)
9. [平台整合設計](#9-平台整合設計)
10. [專案目錄結構](#10-專案目錄結構)
11. [開發階段規劃](#11-開發階段規劃)
12. [驗證計劃](#12-驗證計劃)

---

## 1. 系統概覽

### 1.1 定位

MeetingOS 是一套**本地優先、支援多部署模式**的智能會議紀錄平台。核心能力包括：

- 即時語音轉文字 + 說話者識別
- AI 驅動的會議摘要生成
- 即時 RAG 知識庫（會議進行中即可查詢）
- 多媒體捕捉（攝影機 / 投影片 / 螢幕）
- 多平台整合（Discord / LINE / Google Meet）
- 三層加密保護

### 1.2 設計原則

| 原則 | 說明 |
|------|------|
| **本地優先** | 預設所有資料 + AI 推論在本地執行，不依賴外部服務 |
| **安全至上** | 三層加密 + 零信任架構，敏感資料永不明文落地 |
| **彈性部署** | 同一份 codebase 支援單機 / 區網 / 雲端三種模式 |
| **即時性** | 從語音到可查詢知識，延遲 < 90 秒 |
| **可擴展** | 整合層採 Plugin 架構，日後新增平台不動核心 |

### 1.3 系統全景圖

```
┌─────────────────────────────────────────────────────────────────────────┐
│                          MeetingOS System                               │
│                                                                         │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │                      Presentation Layer                            │  │
│  │  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌───────────┐            │  │
│  │  │ Live View│ │ Archive  │ │ RAG Chat │ │ Settings  │            │  │
│  │  │ (即時)   │ │ (歷史)   │ │ (問答)   │ │ (設定)    │            │  │
│  │  └──────────┘ └──────────┘ └──────────┘ └───────────┘            │  │
│  │  ┌──────────────────────────────────────────────────────────────┐ │  │
│  │  │ Deployment Shell: Electron (單機) │ Browser (區網/雲端)      │ │  │
│  │  └──────────────────────────────────────────────────────────────┘ │  │
│  └────────────────────────────────────────────────────────────────────┘  │
│                                    │                                     │
│                                    ▼                                     │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │                       API Gateway Layer                            │  │
│  │              FastAPI + WebSocket + JWT/OAuth2                      │  │
│  └────────────────────────────────────────────────────────────────────┘  │
│                                    │                                     │
│            ┌───────────────────────┼───────────────────────┐             │
│            ▼                       ▼                       ▼             │
│  ┌──────────────────┐  ┌──────────────────┐  ┌──────────────────────┐   │
│  │  Audio Pipeline  │  │  Media Pipeline  │  │ Integration Engine   │   │
│  │  ┌────────────┐  │  │  ┌────────────┐  │  │  ┌────────────────┐  │   │
│  │  │ VAD        │  │  │  │ Screen Cap │  │  │  │ Discord Bot    │  │   │
│  │  │ (Silero)   │  │  │  │ (mss/OBS)  │  │  │  │ (discord.py)  │  │   │
│  │  ├────────────┤  │  │  ├────────────┤  │  │  ├────────────────┤  │   │
│  │  │ STT        │  │  │  │ Camera Cap │  │  │  │ LINE Webhook   │  │   │
│  │  │ (Whisper)  │  │  │  │ (OpenCV)   │  │  │  │ (line-bot-sdk) │  │   │
│  │  ├────────────┤  │  │  ├────────────┤  │  │  ├────────────────┤  │   │
│  │  │ Diarize +  │  │  │  │ OCR        │  │  │  │ Google         │  │   │
│  │  │ Speaker ID │  │  │  │ (Tesseract)│  │  │  │ Classroom      │  │   │
│  │  └────────────┘  │  │  └────────────┘  │  │  ├────────────────┤  │   │
│  └──────────────────┘  └──────────────────┘  │  │ Plugin API     │  │   │
│                                               │  │ (自訂整合)     │  │   │
│            ┌──────────────────────────────┐   │  └────────────────┘  │   │
│            │        AI Engine             │   └──────────────────────┘   │
│            │  ┌────────────┐ ┌─────────┐  │                             │
│            │  │ Summarizer │ │ RAG Q&A │  │                             │
│            │  │ (即時/全文) │ │ (Live)  │  │                             │
│            │  └────────────┘ └─────────┘  │                             │
│            │  ┌────────────────────────┐   │                             │
│            │  │ LLM Client             │   │                             │
│            │  │ Ollama (local)         │   │                             │
│            │  │ + OpenAI/Gemini (opt)  │   │                             │
│            │  └────────────────────────┘   │                             │
│            └──────────────────────────────┘                             │
│                                    │                                     │
│                                    ▼                                     │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │                    Encrypted Data Layer                            │  │
│  │  ┌─────────────────────────────┐  ┌─────────────────────────────┐ │  │
│  │  │  Relational DB              │  │  Vector Store               │ │  │
│  │  │  SQLite/SQLCipher (單機)    │  │  ChromaDB (embedded/client) │ │  │
│  │  │  PostgreSQL+pgcrypto (雲端) │  │                             │ │  │
│  │  └─────────────────────────────┘  └─────────────────────────────┘ │  │
│  │  ┌─────────────────────────────┐  ┌─────────────────────────────┐ │  │
│  │  │  Media Storage              │  │  Key Management             │ │  │
│  │  │  Encrypted File System      │  │  Vault / KMS / Local Keyring│ │  │
│  │  └─────────────────────────────┘  └─────────────────────────────┘ │  │
│  └────────────────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 2. 核心功能規格

### F1：即時會議紀錄

| 項目 | 規格 |
|------|------|
| 輸入源 | 本地麥克風、Discord 語音頻道、系統音訊 |
| STT 引擎 | faster-whisper (CTranslate2)，支援繁體中文 |
| 延遲 | 語音 → 文字顯示 < 3 秒 |
| 說話者識別 | Discord: 帳號名稱自動對應 / 本地: pyannote diarization + 手動指派 |
| 即時輸出 | WebSocket 串流至前端 Live View |
| 持久化 | 加密寫入資料庫，每句帶 timestamp + speaker info |

### F2：AI 摘要

| 項目 | 規格 |
|------|------|
| 即時摘要 | 每 5 分鐘自動觸發，生成階段重點 |
| 全文摘要 | 會議結束後，生成結構化報告（重點 / 決議 / 行動項目 / 待辦） |
| 自訂 Prompt | 使用者可自訂摘要格式模板 |
| 多語言 | 輸入繁中，可指定輸出語言 |

### F3：即時 RAG 知識庫 (Conversational Live RAG)

#### 核心功能

| 項目 | 規格 |
|------|------|
| 即時匯入 | 轉錄文字每 30-60 秒自動 chunk + embedding → 寫入 ChromaDB |
| 查詢延遲 | 從「說出來」到「可查詢」< 90 秒 |
| 跨會議查詢 | 可選擇查詢範圍：當前會議 / 指定歷史會議 / 全部會議 |
| 回答格式 | 答案 + 引用來源（哪場會議、誰說的、什麼時間） |
| OCR 整合 | 投影片截圖 OCR 文字也納入 RAG 索引 |
| **對話記憶** | **支援多輪追問**，系統記住同一 session 的對話歷史，可用「他」「那個」等代詞追問 |
| **自動追問建議** | 每次回答後自動提供 2-3 個可能的追問問題（類似 NotebookLM） |

#### Session 管理

每個使用者可擁有多個獨立的對話 Session，完整 CRUD 操作：

| 操作 | 說明 |
|------|------|
| **建立** | 開啟新對話，可指定查詢範圍（當前會議 / 全部） |
| **命名** | 自訂 session 名稱（如「預算討論」），或系統自動根據首次問題生成 |
| **切換** | 在多個 session 之間切換，各自保持獨立的對話歷史 |
| **釘選** | 釘選重要的 session 到頂部，避免被淹沒 |
| **刪除** | 刪除單一 session（含所有對話歷史） |
| **清空** | 清除 session 內的對話歷史但保留 session |
| **匯出** | 匯出整個 session 的問答紀錄為 Markdown / PDF |
| **持久化** | 對話歷史加密儲存到 DB，下次開 app 可繼續之前的對話 |
| **自動過期** | 可設定自動過期時間（如 7 天 / 30 天 / 永不過期） |

#### 各平台 Session 策略

| 平台 | 策略 |
|------|--------|
| **前端 UI** | 側邊欄顯示 session 列表，可新增/切換/重命名/刪除。類似 ChatGPT 的多對話管理 |
| **Discord** | 每場會議自動建立一個專屬 session。`/m ask` 在同一會議內共享上下文。`/m chat new` 可手動新增 |
| **LINE** | 每個 LINE 用戶 = 一個預設 session。24 小時無互動自動過期。傳「新對話」可重置 |
| **Electron** | 支援快捷鍵 `Ctrl+Shift+N` 新增 session |

### F4：說話者標記系統

| 項目 | 規格 |
|------|------|
| 自動標記 | Discord：直接使用帳號 display name |
| 自動標記 | 本地麥克風：pyannote 產生 SPEAKER_00, SPEAKER_01... |
| 手動修改 | **隨時可改**，UI 上點擊任一句的 speaker label 即可修改 |
| 批量修改 | 可將「SPEAKER_00」全部重新指派為「王大明」，歷史記錄同步更新 |
| 名單管理 | 可預設常用參與者名單，下次會議自動帶入 |
| 合併/拆分 | 若 diarization 誤判，可合併兩個 speaker 或拆分一個 speaker |

### F5：媒體捕捉（雙功能拆分）

媒體捕捉拆分為兩個獨立子功能：

#### F5a：參與者鏡頭 / 投影畫面選擇

選擇**要錄製哪些人的視訊畫面**以及**哪些投影/分享畫面**。

| 項目 | 規格 |
|------|------|
| 參與者鏡頭 | 列出所有參與者的攝影機 feed，可逐一勾選要錄製哪些人 |
| Discord 場景 | 自動列出語音頻道中開啟視訊的用戶，帶帳號名 + 頭像預覽 |
| 本地場景 | 列出所有已連接的攝影機裝置（USB/內建），可多選 |
| 投影/分享畫面 | 偵測正在進行的螢幕分享 (Discord screen share / 本地投影)，可選擇是否錄製 |
| 即時切換 | **會議進行中**可隨時新增/移除錄製的鏡頭或畫面，無需中斷錄製 |
| 預覽 | 勾選前可在 UI 上看到即時縮圖預覽 |
| 布局模式 | 錄製多路畫面時可選：獨立檔案 / 拼接成格狀畫面 (grid layout) |

#### F5b：錄製畫面範圍自訂

選定錄製源後，可**自訂錄製區域的範圍**（裁切/框選）。支援三種操作方式：

**UI 拖曳（前端）：**

| 項目 | 規格 |
|------|------|
| 全螢幕 | 預設錄製完整的螢幕/視窗/鏡頭畫面 |
| 自訂區域 | 用滑鼠在預覽畫面上拖曳一個矩形框，只錄製該區域 |
| 預設區域模板 | 常用比例快速選擇：全畫面 / 左半 / 右半 / 上半 / 下半 / 自訂 |
| 動態調整 | **會議進行中**可隨時拖曳修改錄製範圍，即時生效 |
| 多區域 | 同一個畫面可框選多個不同區域，各自獨立儲存 |
| 解析度鎖定 | 可鎖定輸出解析度（如 1080p / 720p），自動縮放裁切區域 |
| OCR 整合 | 僅對錄製區域內的畫面做 OCR → 減少雜訊，提升 RAG 品質 |

**Discord Slash Commands（無前端時的替代方案）：**

| 指令 | 說明 | 範例 |
|------|------|------|
| `/m region <來源> <模板>` | 套用預設模板裁切 | `/m region screen1 left_half` |
| `/m region <來源> <x> <y> <w> <h>` | 以像素座標精確設定 | `/m region screen1 100 200 1280 720` |
| `/m region <來源> full` | 還原全畫面 | `/m region ppt full` |
| `/m region list` | 顯示目前所有來源的錄製範圍設定 | `/m region list` |
| `/m region reset` | 重置所有來源為全畫面 | `/m region reset` |

預設模板清單：

| 模板名稱 | 裁切區域 | 適用場景 |
|---------|---------|--------|
| `full` | 100% 完整畫面（預設） | 任何場景 |
| `left_half` | 左側 50% | 雙欄 PPT / 側邊欄 |
| `right_half` | 右側 50% | 右側內容 / 筆記 |
| `top_half` | 上側 50% | 長頁內容擷取 |
| `bottom_half` | 下側 50% | 字幕區域 / 底部資訊列 |
| `center_75` | 中央 75%（去邊框） | 去除視窗邊框 |
| `top_bar` | 上方 15%（標題列） | 僅擷取標題 |
| `content_area` | 中央 80%（去除 title+footer） | 投影片主體 |

**LINE 指令（無前端時的替代方案）：**

| 指令 | 說明 |
|------|------|
| `範圍 <來源> <模板>` 或 `/region <來源> <模板>` | 套用模板（同 Discord 模板清單） |
| `範圍列表` 或 `/region list` | 顯示目前各來源的範圍設定 |
| `範圍重置` 或 `/region reset` | 還原所有來源為全畫面 |

#### 通用規格

| 項目 | 規格 |
|------|------|
| 錄製模式 | 定時截圖（每 N 秒）或持續錄影 |
| 時間軸同步 | 媒體與 transcript 以 timestamp 對齊，可在回放時同步跳轉 |
| 儲存 | 媒體檔案 AES-256-GCM 加密後分 chunk 儲存 |

### F6：平台整合

| 平台 | 功能 | 優先序 |
|------|------|--------|
| **Discord** | Bot 進語音頻道錄音、自動取得帳號名、slash command 查詢摘要/RAG | Phase 3 **(最優先)** |
| **LINE** | 官方帳號 webhook、推播摘要、指令查詢 | Phase 3 |
| **Google Meet** | Chrome Extension 截取音訊 + DOM 說話者識別 + CC 字幕優先 + 會後錄影同步；Calendar 自動偵測會議觸發 | Phase 4 |
| **Webhook 通用** | 任意第三方平台透過 HTTP callback | Phase 4 |
| **Zoom / Teams** | SDK 整合（進階） | Phase 5+ |

### F7：統一控制介面（UI + 簡易指令）

所有功能可透過**兩種方式**操作，使用者自由選擇：

#### 方式 A：前端 UI 控制中心

一個圖形化的控制面板，作為**所有操作的主入口**，涵蓋系統啟動、模式選擇、整合管理等完整控制：

| 區塊 | 功能 |
|------|------|
| **頂部狀態列** | 系統啟動/關閉按鈕、目前部署模式標示、一鍵切換模式（彈窗確認） |
| **整合管理列** | Discord / LINE / Google Meet 的連線開關，點擊展開設定（Token 填寫、授權） |
| **錄製控制列** | 一鍵開始/暫停/停止錄製，顯示錄製時長、狀態燈號 |
| **參與者面板** | 顯示所有說話者頭像/名稱，可拖曳排列，點擊修改名稱 |
| **鏡頭/畫面選擇器** | 勾選要錄製的攝影機/分享畫面（F5a），附即時縮圖預覽 |
| **區域框選器** | 在預覽畫面上拖曳矩形設定錄製範圍（F5b），支援預設模板按鈕 |
| **AI 助手** | 側邊欄 RAG 聊天窗、Session 列表切換、即時摘要顯示 |
| **快捷鍵** | 全域快捷鍵（如 Ctrl+Shift+R 開始錄製） |

```
┌──────────────────────────────────────────────────────────────────────┐
│  MeetingOS                                              [─][□][×]   │
├──────────────────────────────────────────────────────────────────────┤
│  🖥  模式: [● Standalone ▼]  [🔴 系統已停止]  [▶ 啟動系統]           │
│                                                                      │
│  整合:  [Discord 🔴 OFF ▶連線]  [LINE 🟢 ON ■關閉]  [Meet 🔴 OFF ▶連線] │
├───────────────────────────────────────┬──────────────────────────────┤
│                                       │  💬 AI 助手 (Session: 預算討論)│
│  ● 錄製中  00:23:45  [⏸暫停][⏹停止]  │  ┌──────────────────────────┐│
│                                       │  │ Session: [預算討論 ▼] [+]││
│  ┌─────────── 即時轉錄 ─────────────┐ │  ├──────────────────────────┤│
│  │ [王大明] 14:23:15               │ │  │ Q: 剛剛誰提到預算？      ││
│  │   我覺得這個方案可以...          │ │  │ A: 王大明在3分鐘前       ││
│  │ [李小華] 14:23:28               │ │  │    提到預算約200萬        ││
│  │   但是預算的部分...              │ │  │ 💡 追問：他說用在哪？    ││
│  └─────────────────────────────────┘ │  ├──────────────────────────┤│
│                                       │  │ 輸入問題... [送出]        ││
│  ┌──── 鏡頭/畫面 (F5a) ───────────┐  │  └──────────────────────────┘│
│  │ ☑ 王大明 (webcam) [縮圖][框選]  │  │                              │
│  │ ☑ 李小華 (webcam) [縮圖][框選]  │  │  📋 即時摘要                 │
│  │ ☐ 螢幕 1         [縮圖][框選]  │  │  ┌──────────────────────────┐│
│  │ ☑ 投影片(PPT)    [縮圖][框選]  │  │  │ • 討論 Q2 預算分配       ││
│  └─────────────────────────────────┘ │  │ • 方案 A 票數較多        ││
│                                       │  │ • 待確認：供應商報價      ││
│  ┌──── 錄製範圍 (F5b) ────────────┐  │  └──────────────────────────┘│
│  │ 投影片(PPT): [全畫面▼]  [自訂]  │  │                              │
│  │ 王大明:      [全畫面▼]  [自訂]  │  │                              │
│  │ [全畫面][左半][右半][上半][下半] │  │                              │
│  └─────────────────────────────────┘ │                              │
└───────────────────────────────────────┴──────────────────────────────┘
```

**模式切換流程：**

```
點擊 [● Standalone ▼]
  ↓
┌─────────────────────────────┐
│  切換部署模式               │
│                             │
│  ● Standalone (單機)        │  ← 目前
│  ○ LAN (區網伺服器)         │
│  ○ Cloud (雲端)             │
│                             │
│  ⚠️ 切換將重啟後端服務       │
│  目前會議資料將自動儲存      │
│                             │
│  [取消]          [確認切換]  │
└─────────────────────────────┘
```

**整合選擇器（點擊 ▶連線 後展開）：**

```
┌─────────────── Discord 設定 ──────────────────┐
│  Bot Token:  [••••••••••••••••••] [貼上][驗證]  │
│  Guild ID:   [123456789012345678]               │
│  語音頻道:  [自動偵測 ▼]                        │
│  狀態: ⚪ 未連線                               │
│                          [取消]  [✓ 連線 Discord] │
└───────────────────────────────────────────────┘

┌─────────────── LINE 設定 ─────────────────────┐
│  Channel Secret: [••••••••••••••] [驗證]        │
│  Access Token:   [••••••••••••••]               │
│  Webhook URL:  https://your-host/webhook/line   │
│  (需將此 URL 填入 LINE Developers 後台)         │
│  狀態: 🟢 已連線 ✓                              │
│                          [中斷連線]  [儲存]      │
└───────────────────────────────────────────────┘
```

#### 方式 B：平台簡易指令

在各整合平台上使用**簡短指令**快速操作，無需開啟前端 UI：

**Discord Slash Commands：**

| 指令 | 說明 | 範例 |
|------|------|------|
| `/m start` | 開始錄製當前語音頻道 | `/m start` |
| `/m stop` | 停止錄製 + 自動生成摘要 | `/m stop` |
| `/m pause` | 暫停錄製 | `/m pause` |
| `/m resume` | 繼續錄製 | `/m resume` |
| `/m summary` | 取得目前即時摘要 | `/m summary` |
| `/m ask <問題>` | RAG 查詢 | `/m ask 剛剛誰提到預算？` |
| `/m cam <on/off> [@user]` | 開啟/關閉指定用戶的鏡頭錄製 | `/m cam on @王大明` |
| `/m screen <on/off>` | 開啟/關閉螢幕分享錄製 | `/m screen on` |
| `/m speaker <@user> <名稱>` | 修改說話者名稱 | `/m speaker @user1 王大明` |
| `/m status` | 顯示錄製狀態、已錄時長、已識別說話者 | `/m status` |
| `/m export <格式>` | 匯出會議紀錄 | `/m export pdf` |

**LINE 指令（文字訊息）：**

| 指令 | 說明 |
|------|------|
| `摘要` 或 `/summary` | 取得最近一場會議摘要 |
| `問 <問題>` 或 `/ask <問題>` | RAG 查詢 |
| `狀態` 或 `/status` | 查看錄製狀態 |
| `匯出` 或 `/export` | 傳送 PDF 摘要檔案 |
| `新對話` 或 `/new` | 重置 RAG 對話上下文 |
| `範圍 <來源> <模板>` 或 `/region <來源> <模板>` | 設定錄製範圍（同 Discord 模板） |
| `範圍列表` 或 `/region list` | 查看目前各來源錄製範圍 |
| `範圍重置` 或 `/region reset` | 還原所有來源為全畫面 |
| `幫助` 或 `/help` | 顯示所有指令說明 |

**全域快捷鍵（Electron 桌面 App）：**

| 快捷鍵 | 功能 |
|--------|------|
| `Ctrl+Shift+R` | 開始/停止錄製 |
| `Ctrl+Shift+P` | 暫停/繼續錄製 |
| `Ctrl+Shift+S` | 即時摘要 |
| `Ctrl+Shift+A` | 開啟 RAG 問答 |
| `Ctrl+Shift+C` | 開啟鏡頭/畫面選擇器（F5a） |
| `Ctrl+Shift+Z` | 開啟區域框選器（F5b） |
| `Ctrl+Shift+M` | 切換部署模式（需確認） |
| `Ctrl+Shift+T` | 切換深色/淺色主題 |

**主題切換設計：**

本系統支援深色（預設）與淺色主題全面切換，基於 CSS Custom Properties 實作，切換無需重載頁面：

| 項目 | 規格 |
|------|------|
| **實作方式** | `<html data-theme="light">` 屬性切換，CSS Custom Properties 自動覆鎋 |
| **平滐動畫** | 所有背景、文字、邊框 0.25s `ease` 要封轉換 |
| **持久化** | `localStorage` 記录用戶選擇，下次開啟自動套用 |
| **首次預設** | 讀取 `prefers-color-scheme` OS 系統偏好，未手動設定前危跟隨系統變化 |
| **切換入口** | 頂部列 🌙/☀️ 滑動按鈕 + `Ctrl+Shift+T` 快捷鍵 |
| **Token 架構** | 深色和淺色各自定義完整一套 CSS 變數，新元件只需使用 `var()` 即自動支援兩主題 |

```css
/* 深色主題（預設）*/
:root {
  --bg-900: #0a0c12;   --text-primary: #e8eaf6;
  --accent:  #6378ff;  --border: rgba(99,120,255,0.15);
}

/* 淺色主題 */
[data-theme="light"] {
  --bg-900: #f0f2f8;   --text-primary: #1a1f3c;
  --accent:  #4f63e8;  --border: rgba(99,120,255,0.18);
}

/* 元件不需修改，直接使用 var() */
.titlebar { background: var(--bg-800); color: var(--text-primary); }
```

---

## 3. 部署模式架構

系統以**同一份 codebase** 支援三種部署模式，透過環境設定切換。

### 3.1 模式 A — 單機本地 (Standalone)

```
┌──────────────────────────────────────┐
│          使用者的電腦                 │
│                                      │
│  ┌──────────────────────────────┐    │
│  │  Electron App                │    │
│  │  ┌────────┐  ┌────────────┐  │    │
│  │  │Next.js │  │  FastAPI    │  │    │
│  │  │Frontend│  │  Backend    │  │    │
│  │  │(render)│  │  (localhost)│  │    │
│  │  └────────┘  └──────┬─────┘  │    │
│  └──────────────────────┼───────┘    │
│                         │            │
│  ┌──────────────────────▼─────────┐  │
│  │  SQLite + SQLCipher (加密DB)   │  │
│  │  ChromaDB (embedded, in-proc)  │  │
│  │  Ollama (本地 LLM)             │  │
│  │  Media Files (本地加密儲存)    │  │
│  └────────────────────────────────┘  │
└──────────────────────────────────────┘
```

| 項目 | 規格 |
|------|------|
| 資料庫 | SQLite + SQLCipher |
| 向量庫 | ChromaDB embedded mode (in-process) |
| LLM | Ollama 本地 |
| 認證 | 本地密碼 + Argon2id 衍生金鑰 |
| 網路需求 | **零**（完全離線可用） |
| 適用情境 | 個人使用、高機密場景 |

### 3.2 模式 B — 區域網路多機 (LAN Server)

```
┌──────────────────────────────────────────────────────────┐
│                    區域網路 (LAN)                         │
│                                                          │
│  ┌─────────────────────────┐     ┌────────────────────┐  │
│  │  Host 主機               │     │  Client (瀏覽器)   │  │
│  │  ┌───────────────────┐   │     │  ┌──────────────┐  │  │
│  │  │ FastAPI Server    │◄──┼─────┼──│ Next.js SPA  │  │  │
│  │  │ (0.0.0.0:8000)   │   │     │  │ (browser)    │  │  │
│  │  └───────┬───────────┘   │     │  └──────────────┘  │  │
│  │  ┌───────▼───────────┐   │     └────────────────────┘  │
│  │  │ SQLite + SQLCipher│   │     ┌────────────────────┐  │
│  │  │ ChromaDB          │   │     │  Client 2          │  │
│  │  │ Ollama            │   │     │  (瀏覽器)          │  │
│  │  └───────────────────┘   │     └────────────────────┘  │
│  └─────────────────────────┘     ┌────────────────────┐  │
│                                   │  Client 3          │  │
│                                   │  (手機瀏覽器)      │  │
│                                   └────────────────────┘  │
└──────────────────────────────────────────────────────────┘
```

| 項目 | 規格 |
|------|------|
| 資料庫 | SQLite + SQLCipher（**WAL 模式** + 連線池，寫入鎖由 FastAPI 統一管理） |
| 向量庫 | ChromaDB client-server mode |
| LLM | Ollama 在主機跑 |
| 認證 | JWT token + 使用者帳號系統 |
| 網路需求 | 僅需區域網路 |
| 即時同步 | WebSocket broadcast，所有 client 同步看到即時轉錄 |
| 適用情境 | 會議室、教室、小型團隊 |

> [!WARNING]
> **SQLite 併發限制**：SQLite 是單寫入者模型，啟用 WAL 模式可大幅改善讀取併發，但多人同時觸發寫入操作（即時轉錄 + RAG 查詢 + Session CRUD）時仍可能遇到 `database is locked`。
> - **≤ 3 人**：WAL + 連線池足夠應對
> - **4-10 人**：建議切換 `DB_BACKEND=postgresql`（仍在 LAN 主機本地跑 PostgreSQL）
> - **> 10 人**：建議直接採用 Cloud 模式

### 3.3 模式 C — 雲端多人 (Cloud)

```
┌──────────────────────────────────────────────────────────────────┐
│                         Cloud (AWS / GCP / Azure)                 │
│                                                                   │
│  ┌──────────────────┐  ┌──────────────────┐  ┌────────────────┐  │
│  │  Load Balancer   │  │  FastAPI Cluster  │  │  Worker Nodes  │  │
│  │  (nginx/ALB)     │──│  (Gunicorn ×N)    │  │  (STT/AI 任務) │  │
│  └──────────────────┘  └────────┬─────────┘  └────────────────┘  │
│                                 │                                 │
│  ┌──────────────────────────────▼──────────────────────────────┐  │
│  │  PostgreSQL + pgcrypto    │  ChromaDB Server  │  Redis      │  │
│  │  (RDS / Cloud SQL)        │  (向量搜尋)       │  (快取/佇列)│  │
│  └────────────────────────────────────────────────────────────┘  │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │  S3 / GCS (加密媒體檔案儲存)                                 │  │
│  └──────────────────────────────────────────────────────────────┘  │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │  KMS (AWS KMS / GCP KMS) — 金鑰管理                          │  │
│  └──────────────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────┘
         │                    │                    │
    ┌────▼─────┐        ┌────▼─────┐        ┌────▼─────┐
    │  Web App │        │  Mobile  │        │  Desktop │
    │ (瀏覽器) │        │  (PWA)   │        │(Electron)│
    └──────────┘        └──────────┘        └──────────┘
```

| 項目 | 規格 |
|------|------|
| 資料庫 | PostgreSQL + pgcrypto（欄位加密） |
| 向量庫 | ChromaDB server 或 Pinecone/Weaviate |
| LLM | OpenAI / Gemini API（或自建 GPU 節點跑 Ollama） |
| 認證 | OAuth2 (Google/Discord/LINE login) + JWT + RBAC |
| 媒體 | S3/GCS + CDN，加密 at-rest |
| 金鑰管理 | 雲端 KMS，per-user encryption key |
| 適用情境 | 企業/學校部署、跨地域團隊 |

### 3.4 模式切換機制

透過 `.env` 環境變數控制：

```env
# .env

# 部署模式: standalone | lan | cloud
DEPLOY_MODE=standalone

# 資料庫
DB_BACKEND=sqlite          # sqlite | postgresql
DB_URL=./data/meetings.db  # 或 postgresql://...
DB_ENCRYPTION_KEY=...      # SQLCipher key (standalone/lan)

# 向量庫
VECTOR_BACKEND=embedded    # embedded | client-server
CHROMA_HOST=localhost       # client-server 模式的 host

# LLM
LLM_BACKEND=ollama         # ollama | openai | gemini
OLLAMA_BASE_URL=http://localhost:11434
OPENAI_API_KEY=...         # cloud 模式可選

# 認證
AUTH_MODE=local             # local | jwt | oauth2
JWT_SECRET=...

# 媒體儲存
MEDIA_STORAGE=local         # local | s3
S3_BUCKET=...
```

核心程式碼透過 **Factory Pattern** 根據設定自動注入對應實作：

```python
# core/factory.py

class ServiceFactory:
    """根據 DEPLOY_MODE 建立對應的 service 實例"""

    @staticmethod
    def create_db() -> DatabaseBackend:
        if settings.DB_BACKEND == "sqlite":
            return SQLCipherDatabase(settings.DB_URL, settings.DB_ENCRYPTION_KEY)
        return PostgresDatabase(settings.DB_URL)

    @staticmethod
    def create_vector_store() -> VectorStore:
        if settings.VECTOR_BACKEND == "embedded":
            return ChromaEmbedded(persist_dir="./data/chroma")
        return ChromaClient(host=settings.CHROMA_HOST)

    @staticmethod
    def create_llm() -> LLMClient:
        match settings.LLM_BACKEND:
            case "ollama":  return OllamaClient(settings.OLLAMA_BASE_URL)
            case "openai":  return OpenAIClient(settings.OPENAI_API_KEY)
            case "gemini":  return GeminiClient(settings.GEMINI_API_KEY)

    @staticmethod
    def create_auth() -> AuthBackend:
        match settings.AUTH_MODE:
            case "local":   return LocalAuth()
            case "jwt":     return JWTAuth(settings.JWT_SECRET)
            case "oauth2":  return OAuth2Auth(settings.OAUTH_PROVIDERS)
```

---

## 4. 技術棧總覽

```mermaid
graph TD
    subgraph Frontend
        A[Next.js 14 App Router]
        B[Electron 30 Shell]
        C[React Components]
        D[TanStack Query]
    end

    subgraph Backend
        E[FastAPI]
        F[WebSocket Manager]
        G[Celery Task Queue]
    end

    subgraph AI_Pipeline
        H[faster-whisper CTranslate2]
        I[pyannote.audio 3.x]
        J[Ollama / OpenAI / Gemini]
        K[nomic-embed-text]
    end

    subgraph Data
        L[SQLite+SQLCipher / PostgreSQL]
        M[ChromaDB]
        N[Encrypted File Storage]
    end

    subgraph Integrations
        O[discord.py]
        P[line-bot-sdk]
        Q[Google API Client]
    end

    A --> E
    B --> A
    E --> H & I & J & K
    E --> L & M & N
    E --> O & P & Q
```

| 層級 | 技術 | 版本 | 理由 |
|------|------|------|------|
| **前端框架** | Next.js | 14+ | App Router, Server Components, 成熟生態 |
| **桌面殼層** | Electron | 30+ | 跨平台，可存取麥克風/螢幕/系統音訊 |
| **狀態管理** | TanStack Query + Zustand | latest | 伺服器狀態 + 客戶端狀態分離 |
| **後端框架** | FastAPI | 0.110+ | 高效能 async, 自動 OpenAPI docs |
| **任務佇列** | Celery + Redis | 5.x | 背景 AI 任務（摘要、embedding）|
| **STT** | faster-whisper | latest | CTranslate2 加速，比原版快 4x |
| **VAD** | Silero VAD | latest | 輕量，CPU 即可跑 |
| **Speaker ID** | pyannote.audio | 3.x | SOTA diarization |
| **LLM** | Ollama | latest | 本地 Llama 3 / Mistral / Qwen |
| **Embedding** | nomic-embed-text | v1.5 | 本地生成向量，支援 8192 tokens |
| **向量資料庫** | ChromaDB | 0.5+ | 輕量 local-first，支援持久化 |
| **關聯式資料庫** | SQLite+SQLCipher / PostgreSQL | - | 依部署模式切換 |
| **加密** | cryptography (Python) | latest | AES-256-GCM, RSA-4096, Argon2id |
| **OCR** | Tesseract OCR | 5.x | 投影片文字擷取 |
| **螢幕捕捉** | mss + OpenCV | - | 多螢幕截圖 + 攝影機 |
| **Discord** | discord.py | 2.x | 語音頻道錄音 + slash commands |
| **LINE** | line-bot-sdk | 3.x | Webhook + Push message |
| **Google Meet** | Chrome Extension (Manifest V3) + Meet REST API v2 | latest | tabCapture 音訊截取 + DOM 說話者識別 + 會後錄影同步 |

---

## 5. 多重加密架構

### 5.1 加密層次

```
                    使用者密碼 (User Password)
                           │
                           ▼
                ┌─────────────────────┐
                │  Argon2id KDF       │
                │  (time=3, mem=64MB, │
                │   parallelism=4)    │
                └──────────┬──────────┘
                           │
                           ▼
                   Master Key (256-bit)
                           │
              ┌────────────┼────────────┐
              ▼            ▼            ▼
    ┌──────────────┐ ┌──────────┐ ┌──────────────┐
    │ DB Encryption│ │ Field    │ │ Media File   │
    │ Key (DEK-DB) │ │Encryption│ │ Encryption   │
    │              │ │Key(DEK-F)│ │ Key (DEK-M)  │
    └──────┬───────┘ └────┬─────┘ └──────┬───────┘
           │              │              │
           ▼              ▼              ▼
   ┌──────────────┐ ┌──────────┐ ┌──────────────┐
   │Layer 1       │ │Layer 2   │ │Layer 3       │
   │SQLCipher     │ │AES-256   │ │AES-256-GCM   │
   │全資料庫加密  │ │-GCM 欄位 │ │分 chunk 加密 │
   │(at-rest)     │ │級加密    │ │每 chunk 獨立 │
   └──────────────┘ └──────────┘ │IV + Auth Tag │
                                 └──────────────┘
```

### 5.2 三層加密詳細說明

#### Layer 1：靜態加密 (At-Rest Encryption)

```python
# SQLCipher 全資料庫加密
# 資料庫檔案本身就是 AES-256 加密的，無法用任何工具直接讀取

class SQLCipherDatabase:
    def connect(self, db_path: str, passphrase: str):
        # 驗證 passphrase 為合法 hex key 或字串
        if not passphrase or not isinstance(passphrase, str):
            raise ValueError("Invalid passphrase")

        conn = sqlcipher.connect(db_path)
        # ⚠️ 使用 parameterized 方式設定金鑰，避免 SQL 注入
        conn.execute("PRAGMA key = ?", (passphrase,))
        conn.execute("PRAGMA cipher_page_size = 4096")
        conn.execute("PRAGMA kdf_iter = 256000")
        conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512")

        # 驗證金鑰是否正確（開啟失敗時 SQLCipher 不會報錯，但讀取會失敗）
        try:
            conn.execute("SELECT count(*) FROM sqlite_master")
        except Exception:
            conn.close()
            raise ValueError("Database decryption failed: invalid passphrase")

        return conn
```

#### Layer 2：欄位級加密 (Field-Level Encryption)

```python
# 即使資料庫被解密，敏感欄位仍然是密文
# 每個欄位使用獨立 IV，防止模式分析

class FieldEncryptor:
    def encrypt_field(self, plaintext: str, dek: bytes) -> EncryptedField:
        iv = os.urandom(12)  # 96-bit IV for GCM
        cipher = AES_GCM(key=dek, nonce=iv)
        ciphertext, tag = cipher.encrypt_and_digest(plaintext.encode('utf-8'))
        return EncryptedField(
            iv=base64(iv),
            ciphertext=base64(ciphertext),
            auth_tag=base64(tag),
            algorithm="AES-256-GCM"
        )
```

#### Layer 3：媒體檔案 Chunk 加密

```python
# 大型媒體檔案分 chunk 加密
# 每個 chunk 獨立 IV + 認證標籤
# 好處：支援串流解密，不需全部載入記憶體

class MediaEncryptor:
    CHUNK_SIZE = 1024 * 1024  # 1MB per chunk

    def encrypt_media(self, file_path: str, dek: bytes) -> List[EncryptedChunk]:
        chunks = []
        with open(file_path, 'rb') as f:
            index = 0
            while block := f.read(self.CHUNK_SIZE):
                iv = os.urandom(12)
                cipher = AES_GCM(key=dek, nonce=iv)
                ciphertext, tag = cipher.encrypt_and_digest(block)
                chunks.append(EncryptedChunk(
                    index=index,
                    iv=iv, ciphertext=ciphertext, tag=tag
                ))
                index += 1
        return chunks
```

### 5.3 金鑰封裝（分享場景）

```python
# 多用戶存取同一場會議時，使用 RSA 封裝 Session Key

class KeyWrapper:
    def wrap_session_key(self, session_key: bytes, recipient_public_key: RSAPublicKey) -> bytes:
        """用接收者的 RSA 公鑰封裝 session key"""
        return recipient_public_key.encrypt(
            session_key,
            padding=OAEP(
                mgf=MGF1(algorithm=SHA256()),
                algorithm=SHA256(),
                label=None
            )
        )

    def unwrap_session_key(self, wrapped_key: bytes, private_key: RSAPrivateKey) -> bytes:
        """用自己的 RSA 私鑰解封裝"""
        return private_key.decrypt(wrapped_key, OAEP(...))
```

### 5.4 金鑰管理策略

| 部署模式 | 金鑰儲存位置 | 說明 |
|----------|-------------|------|
| 單機 | OS Keyring (Windows Credential Manager) | 使用者密碼衍生 Master Key，DEK 加密後存 keyring |
| 區網 | Host 主機 keyring + 每用戶 RSA keypair | Session Key 用 RSA 封裝發給各 client |
| 雲端 | AWS KMS / GCP Cloud KMS | 硬體 HSM 等級保護，per-tenant key hierarchy |

### 5.5 向量庫加密策略（ChromaDB）

> [!WARNING]
> ChromaDB 預設將文件原文（document）+ metadata 以明文儲存在 Parquet 檔案中。
> 若僅依賴 SQLCipher 加密 relational DB，攻擊者仍可直接讀取 `./data/chroma/` 取得轉錄原文。

#### 加密方案

採用**雙層防護**：

| 層級 | 做法 | 適用模式 |
|------|------|----------|
| **Layer A: 檔案系統加密** | ChromaDB persist 目錄放在加密卷內 | Standalone / LAN |
| **Layer B: Application 層加密** | document 欄位加密後存入，metadata 僅保留 chunk_id | Cloud（必須） + 可選其他模式 |

```python
class EncryptedVectorStore:
    """
    對 ChromaDB 的 document 欄位進行 AES-256-GCM 加密
    embedding 向量保持明文（必須明文才能做相似度搜尋）
    """

    def __init__(self, collection, field_encryptor: FieldEncryptor, dek: bytes):
        self.collection = collection
        self.encryptor = field_encryptor
        self.dek = dek

    async def add(self, chunk_id: str, document: str,
                  embedding: List[float], metadata: dict):
        """加密 document 後寫入"""
        # 加密原文（搜尋時不靠原文，靠 embedding）
        encrypted_doc = self.encryptor.encrypt_field(document, self.dek)

        # metadata 中移除敏感欄位，保留搜尋用的非敏感 filter
        safe_metadata = {
            "meeting_id": metadata["meeting_id"],
            "start_time": metadata["start_time"],
            "end_time": metadata["end_time"],
            "type": metadata["type"],
            "chunk_id": chunk_id,
            # speaker_name 等敏感欄位不存入 ChromaDB
            # 查詢結果時從加密 DB 的 chunk_id 反查
        }

        self.collection.add(
            ids=[chunk_id],
            embeddings=[embedding],
            documents=[encrypted_doc.to_json()],  # 密文 JSON
            metadatas=[safe_metadata]
        )

    async def query(self, query_embedding: List[float],
                    n_results: int, where: dict = None) -> List[DecryptedResult]:
        """查詢後解密 document"""
        results = self.collection.query(
            query_embeddings=[query_embedding],
            n_results=n_results,
            where=where
        )

        decrypted = []
        for doc_json, metadata in zip(
            results["documents"][0], results["metadatas"][0]
        ):
            encrypted_field = EncryptedField.from_json(doc_json)
            plaintext = self.encryptor.decrypt_field(encrypted_field, self.dek)

            # 從加密 DB 反查 speaker 等敏感 metadata
            full_metadata = await self.db.get_chunk_metadata(
                metadata["chunk_id"]
            )

            decrypted.append(DecryptedResult(
                document=plaintext,
                metadata={**metadata, **full_metadata}
            ))

        return decrypted
```

#### 各模式加密配置

```python
# config.py — 向量庫加密設定

class VectorEncryptionConfig:
    """根據部署模式決定向量庫加密策略"""

    @staticmethod
    def get_strategy(deploy_mode: str) -> str:
        match deploy_mode:
            case "standalone":
                # 檔案系統加密（VeraCrypt / BitLocker）+ 可選 app 層加密
                return "filesystem"
            case "lan":
                # 檔案系統加密 + app 層加密
                return "filesystem+app"
            case "cloud":
                # 必須 app 層加密（S3 上的 ChromaDB 資料）
                return "app"
```

> **Trade-off**：embedding 向量本身保持明文（否則無法做相似度搜尋）。理論上可從 embedding 反推部分語義，但成本極高且無法還原原文。這是所有 encrypted vector DB 的共同取捨。

---

## 6. 各模組詳細設計

### 6.1 Audio Pipeline — 即時轉錄 + 說話者識別

```mermaid
sequenceDiagram
    participant Mic as 音訊來源
    participant VAD as Silero VAD
    participant Buffer as Audio Buffer
    participant STT as faster-whisper
    participant Diarize as pyannote / Platform ID
    participant DB as Encrypted DB
    participant WS as WebSocket
    participant RAG as ChromaDB

    Mic->>VAD: Raw audio stream (16kHz)
    VAD->>Buffer: Voice segments only
    Buffer->>STT: 每 2-3 秒送出 audio chunk
    STT->>Diarize: 文字 + timestamps
    Diarize->>DB: {text, speaker, timestamp} 加密寫入
    Diarize->>WS: 即時推送至前端
    
    loop 每 30-60 秒
        DB->>RAG: 新 chunks → embedding → ChromaDB
    end
```

#### 說話者識別決策流程

```python
class SpeakerIdentifier:
    """
    統一介面：根據音訊來源決定 speaker 識別策略
    """

    def identify(self, audio_source: AudioSource) -> SpeakerStrategy:
        match audio_source.type:
            case "discord":
                # Discord 提供每個用戶的獨立音訊流
                # 直接使用帳號名稱，不需要 diarization
                return DiscordSpeakerStrategy(audio_source.guild)

            case "local_mic":
                # 本地麥克風只有混合音訊
                # 使用 pyannote diarization + 手動名稱對應
                return LocalSpeakerStrategy(diarizer=pyannote_pipeline)

            case "system_audio":
                # 系統音訊（錄螢幕的聲音）
                # 標記為 "SYSTEM_AUDIO"，用戶可後續指派
                return SystemAudioStrategy()


class DiscordSpeakerStrategy:
    """Discord: 每個用戶的音訊流自帶 user_id"""

    def get_speaker(self, user_id: int) -> Speaker:
        member = self.guild.get_member(user_id)
        return Speaker(
            id=str(user_id),
            display_name=member.display_name,  # Discord 帳號名稱
            source="discord",
            editable=True  # 仍然可以手動修改
        )


class LocalSpeakerStrategy:
    """本地麥克風: pyannote diarization → 手動指派"""

    def get_speaker(self, segment: DiarizedSegment) -> Speaker:
        speaker_label = segment.label  # "SPEAKER_00"
        # 查詢是否已有手動指派
        mapped_name = self.speaker_map.get(speaker_label)
        return Speaker(
            id=speaker_label,
            display_name=mapped_name or speaker_label,
            source="diarization",
            editable=True
        )
```

#### 說話者名稱修改 API

```python
# 隨時修改說話者名稱，支援單筆和批量

@router.put("/meetings/{meeting_id}/speakers/{speaker_id}")
async def update_speaker_name(
    meeting_id: str,
    speaker_id: str,
    body: UpdateSpeakerRequest
):
    """
    修改說話者顯示名稱
    
    - 單筆修改：只改這一句的 speaker
    - 批量修改：body.apply_to_all=True → 
      該場會議所有 speaker_id 匹配的記錄全部更新
    - 跨會議修改：body.apply_globally=True →
      所有會議中該 speaker_id 都更新（建立全域對應表）
    """
    if body.apply_globally:
        await db.update_global_speaker_map(speaker_id, body.new_name)
    elif body.apply_to_all:
        await db.update_meeting_speaker(meeting_id, speaker_id, body.new_name)
    else:
        await db.update_segment_speaker(body.segment_id, body.new_name)

@router.post("/meetings/{meeting_id}/speakers/merge")
async def merge_speakers(meeting_id: str, body: MergeSpeakersRequest):
    """合併兩個 speaker（diarization 誤判時使用）"""
    await db.merge_speakers(
        meeting_id, 
        source_id=body.merge_from, 
        target_id=body.merge_into
    )

@router.post("/meetings/{meeting_id}/speakers/split")
async def split_speaker(meeting_id: str, body: SplitSpeakerRequest):
    """拆分一個 speaker 的特定段落到新的 speaker"""
    await db.split_speaker(
        meeting_id,
        speaker_id=body.speaker_id,
        segment_ids=body.segment_ids,
        new_speaker_name=body.new_name
    )
```

### 6.2 Conversational Live RAG Engine — 帶記憶的即時知識庫

```mermaid
graph TD
    A[即時轉錄文字] -->|每 30-60 秒| B[Semantic Chunker]
    B -->|sliding window, 50% overlap| C[Chunk Queue]
    C --> D[nomic-embed-text]
    D --> E[ChromaDB Write]
    
    F[使用者問題] --> G{"Session 有歷史?"}
    G -->|有| H[Contextual Rewrite]
    G -->|無| I[Direct Query]
    H --> I
    I --> J[Query Embedding]
    J --> K[ChromaDB Similarity Search]
    K -->|top-k chunks| L[Context Assembly]
    L --> M["LLM Generation<br/>(對話歷史 + 會議 chunks)"]
    M --> N["答案 + 引用來源"]
    M --> O["自動追問建議 x3"]
    N --> P[儲存到 Session 歷史]
    
    Q[OCR 文字] -->|投影片截圖| B
    
    style E fill:#2d5a27
    style N fill:#1a3a5c
    style O fill:#5a2d27
```

#### 6.2.1 Session 管理器

```python
@dataclass
class ChatSession:
    """RAG 對話 Session"""
    id: str
    user_id: str
    name: str                           # 自訂名稱或自動生成
    scope: QueryScope                   # 查詢範圍
    meeting_ids: List[str]              # 綁定的會議（scope=SPECIFIC 時）
    messages: List[ChatMessage] = []    # 對話歷史
    pinned: bool = False                # 是否釘選
    created_at: datetime = None
    updated_at: datetime = None
    expires_at: datetime = None         # 自動過期時間，None = 永不過期
    platform: str = "web"               # web | discord | line


@dataclass
class ChatMessage:
    """Session 內的單則訊息"""
    id: str
    role: str                           # user | assistant
    content: str
    sources: List[Source] = None        # 引用來源（僅 assistant）
    suggested_questions: List[str] = None  # 追問建議（僅 assistant）
    timestamp: datetime = None


class SessionManager:
    """
    Session CRUD 管理器
    所有 session 加密儲存到 DB，支援跨裝置存取（cloud 模式）
    """

    async def create_session(
        self, user_id: str, name: str = None,
        scope: QueryScope = QueryScope.CURRENT_MEETING,
        meeting_ids: List[str] = None,
        platform: str = "web"
    ) -> ChatSession:
        """建立新 session"""
        session = ChatSession(
            id=uuid4().hex,
            user_id=user_id,
            name=name or "",  # 空名稱會在首次提問後自動命名
            scope=scope,
            meeting_ids=meeting_ids or [],
            created_at=datetime.now(),
            updated_at=datetime.now(),
            platform=platform
        )
        await self.db.save_session(session)
        return session

    async def rename_session(self, session_id: str, new_name: str):
        """重新命名 session"""
        session = await self.db.get_session(session_id)
        session.name = new_name
        session.updated_at = datetime.now()
        await self.db.save_session(session)

    async def delete_session(self, session_id: str):
        """刪除 session + 所有對話歷史"""
        await self.db.delete_session(session_id)
        await self.db.delete_messages_by_session(session_id)

    async def clear_session(self, session_id: str):
        """清空對話歷史但保留 session"""
        await self.db.delete_messages_by_session(session_id)
        session = await self.db.get_session(session_id)
        session.messages = []
        session.updated_at = datetime.now()
        await self.db.save_session(session)

    async def pin_session(self, session_id: str, pinned: bool):
        """釘選/取消釘選"""
        session = await self.db.get_session(session_id)
        session.pinned = pinned
        await self.db.save_session(session)

    async def list_sessions(
        self, user_id: str, platform: str = None
    ) -> List[ChatSession]:
        """列出用戶的所有 session（釘選的排最前，再按更新時間降序）"""
        sessions = await self.db.list_sessions(user_id, platform)
        now = datetime.now()
        active = []
        for s in sessions:
            if s.expires_at and s.expires_at < now:
                await self.delete_session(s.id)
            else:
                active.append(s)
        return sorted(active, key=lambda s: (not s.pinned, -(s.updated_at.timestamp())))

    async def export_session(
        self, session_id: str, format: str = "markdown"
    ) -> str:
        """匯出 session 的問答紀錄"""
        session = await self.db.get_session(session_id)
        messages = await self.db.get_messages(session_id)
        if format == "markdown":
            lines = [f"# {session.name or 'RAG 對話紀錄'}\n"]
            for msg in messages:
                prefix = "🗣️ **問題**" if msg.role == "user" else "🤖 **回答**"
                lines.append(f"### {prefix}\n{msg.content}\n")
                if msg.sources:
                    lines.append("**來源：**")
                    for s in msg.sources:
                        lines.append(f"- {s.speaker} @ {s.timestamp}: {s.excerpt}")
                    lines.append("")
                if msg.suggested_questions:
                    lines.append("**建議追問：**")
                    for q in msg.suggested_questions:
                        lines.append(f"- {q}")
                    lines.append("")
            return "\n".join(lines)
```

#### 6.2.2 Conversational RAG Engine

```python
class ConversationalRAGEngine:
    """
    帶記憶的 RAG：支援多輪追問 + 自動追問建議
    """

    def __init__(self):
        self.chroma = chromadb.Client()
        self.embedder = OllamaEmbeddings(model="nomic-embed-text")
        self.session_manager = SessionManager()
        self.chunk_buffer: List[str] = []
        self.buffer_start_time: float = time.time()

    # ── 即時匯入（與之前相同）─────────────────────────

    async def ingest_segment(self, segment: TranscriptSegment):
        """接收每一句轉錄文字，累積到 buffer"""
        self.chunk_buffer.append(
            f"[{segment.speaker_name} @ {segment.timestamp}] {segment.text}"
        )
        elapsed = time.time() - self.buffer_start_time
        total_chars = sum(len(s) for s in self.chunk_buffer)
        if elapsed >= 30 or total_chars >= 300:
            await self._flush_buffer()

    async def _flush_buffer(self):
        """
        將 buffer 內容 flush 到兩條管線：
        1. 同步：加密寫入 DB（保證資料不丟失）
        2. 非同步：Celery 背景任務做 embedding → 寫入 ChromaDB
        
        這樣即使 Ollama 慢了或 GPU 滿了，也不會堵住轉錄串流
        """
        if not self.chunk_buffer:
            return

        chunk_text = "\n".join(self.chunk_buffer)
        chunk_id = f"chunk_{uuid4().hex[:8]}_{int(time.time())}"

        metadata = {
            "meeting_id": self.meeting_id,
            "start_time": self.buffer_start_time,
            "end_time": time.time(),
            "speakers": list(set(
                s.speaker_name for s in self._parse_speakers(chunk_text)
            )),
            "type": "live_transcript"
        }

        # ── 同步路徑：加密寫入 relational DB ──────────
        # 即使 embedding 失敗，原文也不會丟失
        await self.db.save_chunk(
            chunk_id=chunk_id,
            text=chunk_text,
            metadata=metadata,
            status="pending_embedding"
        )

        # ── 非同步路徑：背景做 embedding ──────────────
        # 不阻塞主流程，轉錄串流可繼續推送前端
        embed_and_index_chunk.delay(
            chunk_id=chunk_id,
            chunk_text=chunk_text,
            metadata=metadata
        )

        half = len(self.chunk_buffer) // 2
        self.chunk_buffer = self.chunk_buffer[half:]
        self.buffer_start_time = time.time()


# ── Celery 背景任務 ──────────────────────────────────
@celery_app.task(
    bind=True,
    max_retries=5,
    default_retry_delay=10,
    acks_late=True  # 確保失敗時任務不會丟失
)
def embed_and_index_chunk(self, chunk_id: str,
                          chunk_text: str, metadata: dict):
    """
    背景任務：embedding → 加密 → 寫入 ChromaDB
    失敗時自動重試，最多 5 次（10s, 20s, 40s, 80s, 160s）
    """
    try:
        embedding = embedder.embed_sync(chunk_text)
        encrypted_vector_store.add(
            chunk_id=chunk_id,
            document=chunk_text,
            embedding=embedding,
            metadata=metadata
        )
        # 更新 DB 狀態
        db.update_chunk_status(chunk_id, "indexed")
    except Exception as exc:
        logger.warning(
            f"Embedding 任務失敗 (chunk={chunk_id}): {exc}，"
            f"重試 {self.request.retries}/{self.max_retries}"
        )
        raise self.retry(exc=exc, countdown=10 * (2 ** self.request.retries))

    # ── 帶記憶的查詢 ─────────────────────────────────────

    async def query(
        self,
        question: str,
        session_id: str,
        scope: QueryScope = None
    ) -> RAGResponse:
        """
        帶對話記憶的查詢
        
        流程：
        1. 查找 session 歷史
        2. 若有歷史，用 LLM 改寫追問為獨立問題
        3. 用改寫後的問題做向量搜尋
        4. 將對話歷史 + 會議 chunks 一起送給 LLM
        5. 生成回答 + 追問建議
        6. 儲存到 session 歷史
        """
        session = await self.session_manager.db.get_session(session_id)
        history = session.messages
        effective_scope = scope or session.scope

        # ── Step 1: Contextual Rewrite（有歷史時）───────
        if history:
            standalone_question = await self.llm.generate(
                system_prompt=(
                    "你是問題改寫器。根據對話歷史，將使用者的追問改寫為一個"
                    "獨立、完整、可以單獨理解的問題。只輸出改寫後的問題，不要其他內容。"
                ),
                user_prompt=(
                    f"對話歷史：\n{self._format_history(history[-6:])}\n\n"
                    f"最新問題：{question}\n\n"
                    f"改寫為獨立問題："
                )
            )
        else:
            standalone_question = question

        # ── Step 2: 向量搜尋 ───────────────────────────
        query_embedding = await self.embedder.embed(standalone_question)
        where_filter = self._build_filter(effective_scope, session.meeting_ids)
        results = self.collection.query(
            query_embeddings=[query_embedding],
            n_results=10,
            where=where_filter
        )
        context = self._assemble_context(results)

        # ── Step 3: 帶對話歷史的 LLM 生成 ──────────────
        messages = [
            {"role": "system", "content": RAG_SYSTEM_PROMPT},
            {"role": "system", "content": f"相關會議記錄：\n{context}"},
            *[{"role": m.role, "content": m.content} for m in history[-10:]],
            {"role": "user", "content": question}
        ]
        answer = await self.llm.chat(messages)

        # ── Step 4: 生成追問建議 ───────────────────────
        suggested = await self._generate_suggestions(question, answer, context)

        # ── Step 5: 組裝來源 ──────────────────────────
        sources = [
            Source(
                meeting_id=m["meeting_id"],
                timestamp=m["start_time"],
                speakers=m["speakers"],
                excerpt=doc[:200]
            )
            for doc, m in zip(results["documents"][0], results["metadatas"][0])
        ]

        # ── Step 6: 儲存到 session 歷史 ───────────────
        user_msg = ChatMessage(
            id=uuid4().hex, role="user", content=question,
            timestamp=datetime.now()
        )
        assistant_msg = ChatMessage(
            id=uuid4().hex, role="assistant", content=answer,
            sources=sources, suggested_questions=suggested,
            timestamp=datetime.now()
        )
        await self.session_manager.db.save_message(session_id, user_msg)
        await self.session_manager.db.save_message(session_id, assistant_msg)

        # 首次提問時自動命名 session
        if not session.name and len(history) == 0:
            auto_name = await self._auto_name_session(question)
            await self.session_manager.rename_session(session_id, auto_name)

        return RAGResponse(
            answer=answer,
            sources=sources,
            suggested_questions=suggested,
            session_id=session_id
        )

    # ── 追問建議生成 ───────────────────────────────────

    async def _generate_suggestions(
        self, question: str, answer: str, context: str
    ) -> List[str]:
        """
        根據當前問答 + 會議內容，生成 2-3 個追問建議
        類似 NotebookLM 的「你可能還想問」
        """
        raw = await self.llm.generate(
            system_prompt=(
                "根據以下問答內容和會議記錄，生成 3 個使用者可能會想追問的問題。"
                "問題應該與會議內容相關且有價值。"
                "每行一個問題，不要編號，不要其他內容。"
            ),
            user_prompt=(
                f"問題：{question}\n"
                f"回答：{answer}\n"
                f"會議內容摘錄：{context[:2000]}"
            )
        )
        suggestions = [q.strip() for q in raw.strip().split("\n") if q.strip()]
        return suggestions[:3]

    async def _auto_name_session(self, first_question: str) -> str:
        """根據首次問題自動生成 session 名稱"""
        name = await self.llm.generate(
            system_prompt="用 5 個字以內為以下問題取一個簡短標題。只輸出標題，不要其他。",
            user_prompt=first_question
        )
        return name.strip()[:20]

    def _format_history(self, messages: List[ChatMessage]) -> str:
        """格式化對話歷史用於 LLM prompt"""
        lines = []
        for m in messages:
            role = "使用者" if m.role == "user" else "AI"
            lines.append(f"{role}: {m.content}")
        return "\n".join(lines)
```

#### 6.2.3 實際對話範例

```
── Session: "預算討論" ──────────────────────────────────

Q1: 誰提到了預算？
A1: 王大明在 14:23 提到「Q2 預算大概是 200 萬」...
   ﾠ來源: [王大明 @ 14:23:15]
   ﾠ建議追問:
     • 預算分配到哪些項目？
     • 與上季預算相比如何？
     • 有誰對預算提出異議？

Q2: 他說分配到哪些項目？          ← 「他」= 王大明（由對話歷史推斷）
   ↓
   [Contextual Rewrite] → "王大明提到的預算分配到哪些項目？"
   ↓
   [ChromaDB Search] → 精確命中相關 chunks
   ↓
A2: 王大明提到預算分配如下：行銷 80萬、研發 70萬、營運 50萬...
   ﾠ建議追問:
     • 行銷預算的具體用途？
     • 有人對分配比例提出意見嗎？
     • 這次的研發預算比上季多還是少？

Q3: 有誰反對這個分配？      ← 「這個分配」= Q2 討論的預算分配
A3: 李小華在 14:28 提出異議，認為研發預算應該更高...
```

### 6.3 AI 摘要引擎

```python
class SummaryEngine:
    """
    兩種模式：即時摘要（會議中）+ 全文摘要（會議後）
    """

    # ── 即時摘要（每 5 分鐘觸發）──────────────────────

    async def generate_interim_summary(
        self, meeting_id: str, since_last_summary: datetime
    ) -> InterimSummary:
        """會議進行中，每 5 分鐘自動生成階段摘要"""
        recent_segments = await self.db.get_segments_since(
            meeting_id, since_last_summary
        )
        transcript_block = self._format_segments(recent_segments)

        summary = await self.llm.generate(
            system_prompt=INTERIM_SUMMARY_PROMPT,
            user_prompt=f"以下是過去 5 分鐘的會議內容：\n\n{transcript_block}"
        )
        return InterimSummary(
            period_start=since_last_summary,
            period_end=datetime.now(),
            summary=summary
        )

    # ── 全文摘要（會議結束後）──────────────────────────

    async def generate_full_summary(self, meeting_id: str) -> FullSummary:
        """
        會議結束後生成完整結構化摘要
        
        若 transcript 過長，使用 Map-Reduce 策略：
        1. Map: 每 ~4000 tokens 生成一段摘要
        2. Reduce: 將所有段落摘要整合成最終報告
        """
        all_segments = await self.db.get_all_segments(meeting_id)
        total_tokens = self._estimate_tokens(all_segments)

        if total_tokens <= 8000:
            # 短會議：直接一次摘要
            return await self._single_pass_summary(all_segments)
        else:
            # 長會議：Map-Reduce
            return await self._map_reduce_summary(all_segments)

    async def _map_reduce_summary(self, segments) -> FullSummary:
        # Map phase
        chunks = self._split_into_chunks(segments, max_tokens=4000)
        partial_summaries = await asyncio.gather(*[
            self.llm.generate(
                system_prompt=MAP_SUMMARY_PROMPT,
                user_prompt=chunk
            )
            for chunk in chunks
        ])

        # Reduce phase
        combined = "\n\n---\n\n".join(partial_summaries)
        final = await self.llm.generate(
            system_prompt=REDUCE_SUMMARY_PROMPT,
            user_prompt=f"整合以下段落摘要為最終會議報告：\n\n{combined}"
        )

        return FullSummary.parse(final)  # 結構化: 重點/決議/行動項目/待辦
```

### 6.4 Media Pipeline — 雙功能架構

媒體管線拆為兩層：**來源選擇層**（F5a）和**區域裁切層**（F5b），可獨立配置、疊加使用。

```mermaid
graph TD
    A["F5a: 來源選擇器"] --> B["列出參與者鏡頭"]
    A --> C["列出投影/分享畫面"]
    A --> D["列出螢幕/視窗"]
    B --> E{"使用者勾選"}
    C --> E
    D --> E
    E --> F["F5b: 區域裁切器"]
    F --> G["全畫面"]
    F --> H["自訂矩形區域"]
    F --> I["預設模板"]
    G --> J["CaptureTask"]
    H --> J
    I --> J
    J --> K["OCR → RAG"]
    J --> L["加密儲存"]
    J --> M["時間軸同步"]
```

#### 6.4.1 來源選擇器（F5a）

```python
@dataclass
class CaptureSource:
    id: str                    # 唯一識別碼
    type: SourceType           # participant_cam | screen_share | screen | window | camera
    name: str                  # 顯示名稱（帳號名或裝置名）
    resolution: Tuple[int, int]
    participant_id: str = None # Discord user_id 等（僅 participant_cam 類型）
    platform: str = None       # discord | local | zoom
    is_active: bool = True     # 是否正在串流
    thumbnail: bytes = None    # 即時縮圖預覽


class SourceSelector:
    """F5a: 統一列出所有可錄製的來源，含參與者鏡頭"""

    async def list_all_sources(self, meeting_id: str) -> List[CaptureSource]:
        sources = []

        # ── 1. 參與者鏡頭（Discord 場景）────────────────
        if self.discord_vc:
            for member in self.discord_vc.channel.members:
                if member.voice and member.voice.self_video:
                    sources.append(CaptureSource(
                        id=f"participant_{member.id}",
                        type=SourceType.PARTICIPANT_CAM,
                        name=f"{member.display_name} 的鏡頭",
                        resolution=(1280, 720),
                        participant_id=str(member.id),
                        platform="discord",
                        thumbnail=await self._grab_discord_video_thumb(member.id)
                    ))
                # 螢幕分享
                if member.voice and member.voice.self_stream:
                    sources.append(CaptureSource(
                        id=f"share_{member.id}",
                        type=SourceType.SCREEN_SHARE,
                        name=f"{member.display_name} 的分享畫面",
                        resolution=(1920, 1080),
                        participant_id=str(member.id),
                        platform="discord"
                    ))

        # ── 2. 本地攝影機 ──────────────────────────────
        for i in range(10):
            cap = cv2.VideoCapture(i)
            if cap.isOpened():
                w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                _, frame = cap.read()
                sources.append(CaptureSource(
                    id=f"camera_{i}",
                    type=SourceType.CAMERA,
                    name=f"本地攝影機 {i}",
                    resolution=(w, h),
                    thumbnail=self._frame_to_thumbnail(frame)
                ))
                cap.release()

        # ── 3. 螢幕 ───────────────────────────────────
        for i, monitor in enumerate(mss.mss().monitors[1:]):
            sources.append(CaptureSource(
                id=f"screen_{i}",
                type=SourceType.SCREEN,
                name=f"螢幕 {i+1} ({monitor['width']}x{monitor['height']})",
                resolution=(monitor['width'], monitor['height'])
            ))

        # ── 4. 應用程式視窗 (Windows) ──────────────────
        import win32gui
        def enum_windows(hwnd, results):
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd)
                if title:
                    results.append(CaptureSource(
                        id=f"window_{hwnd}",
                        type=SourceType.WINDOW,
                        name=title,
                        resolution=self._get_window_size(hwnd)
                    ))
        windows = []
        win32gui.EnumWindows(enum_windows, windows)
        sources.extend(windows)

        return sources

    async def toggle_source(self, source_id: str, enabled: bool):
        """即時開啟/關閉某個來源的錄製（會議中可隨時切換）"""
        if enabled:
            await self.pipeline.add_source(source_id)
        else:
            await self.pipeline.remove_source(source_id)
```

#### 6.4.2 區域裁切器（F5b）

```python
@dataclass
class CaptureRegion:
    """定義錄製區域範圍"""
    x: int              # 左上角 X
    y: int              # 左上角 Y
    width: int          # 裁切寬度
    height: int         # 裁切高度
    label: str = ""     # 區域標籤（如 "投影片區域"）

    @classmethod
    def full_frame(cls, source: CaptureSource) -> 'CaptureRegion':
        """全畫面（預設）"""
        return cls(x=0, y=0, width=source.resolution[0], height=source.resolution[1])

    @classmethod
    def from_template(cls, source: CaptureSource, template: str) -> 'CaptureRegion':
        """預設模板"""
        w, h = source.resolution
        templates = {
            "full":         cls(0, 0, w, h),
            "left_half":    cls(0, 0, w // 2, h),
            "right_half":   cls(w // 2, 0, w // 2, h),
            "top_half":     cls(0, 0, w, h // 2),
            "bottom_half":  cls(0, h // 2, w, h // 2),
            "center_4_3":   cls((w - w*3//4)//2, (h - h*3//4)//2, w*3//4, h*3//4),
        }
        return templates.get(template, cls.full_frame(source))


@dataclass
class CaptureConfig:
    """一個錄製源的完整設定"""
    source: CaptureSource
    regions: List[CaptureRegion]        # 可設多個區域
    mode: CaptureMode                    # screenshot | video
    interval_seconds: int = 10           # screenshot 模式
    output_resolution: Tuple[int, int] = None  # 鎖定輸出解析度，None = 原始大小


class RegionCropper:
    """F5b: 從原始畫面裁切指定區域"""

    def crop_frame(self, frame: np.ndarray, region: CaptureRegion) -> np.ndarray:
        """裁切單一區域"""
        cropped = frame[region.y:region.y+region.height, 
                        region.x:region.x+region.width]
        return cropped

    def crop_multi_regions(
        self, frame: np.ndarray, regions: List[CaptureRegion]
    ) -> List[Tuple[CaptureRegion, np.ndarray]]:
        """同一畫面裁切多個區域"""
        return [(r, self.crop_frame(frame, r)) for r in regions]

    async def update_region(
        self, source_id: str, region_index: int, new_region: CaptureRegion
    ):
        """即時更新錄製區域（會議中拖曳修改時呼叫）"""
        config = self.active_configs[source_id]
        config.regions[region_index] = new_region
        # 不中斷錄製，下一幀自動套用新區域
```

#### 6.4.3 整合的 Media Pipeline

```python
class MediaPipeline:
    """
    整合 F5a (來源選擇) + F5b (區域裁切) 的完整媒體管線
    """

    def __init__(self):
        self.source_selector = SourceSelector()
        self.region_cropper = RegionCropper()
        self.active_configs: Dict[str, CaptureConfig] = {}
        self.active_tasks: Dict[str, asyncio.Task] = {}

    async def start_capture(self, config: CaptureConfig, meeting_id: str):
        """開始錄製一個來源（含區域設定）"""
        self.active_configs[config.source.id] = config

        task = asyncio.create_task(
            self._capture_loop(config, meeting_id)
        )
        self.active_tasks[config.source.id] = task

    async def add_source(self, source_id: str, config: CaptureConfig = None):
        """會議中途新增錄製源"""
        if config is None:
            source = await self.source_selector.get_source(source_id)
            config = CaptureConfig(
                source=source,
                regions=[CaptureRegion.full_frame(source)],
                mode=CaptureMode.SCREENSHOT
            )
        await self.start_capture(config, self.current_meeting_id)

    async def remove_source(self, source_id: str):
        """會議中途移除錄製源（不中斷其他錄製）"""
        if source_id in self.active_tasks:
            self.active_tasks[source_id].cancel()
            del self.active_tasks[source_id]
            del self.active_configs[source_id]

    async def update_region(
        self, source_id: str, region_index: int, region: CaptureRegion
    ):
        """即時修改錄製區域（前端拖曳框選時呼叫）"""
        self.active_configs[source_id].regions[region_index] = region

    async def _capture_loop(self, config: CaptureConfig, meeting_id: str):
        """錄製迴圈"""
        while True:
            try:
                frame = self._grab_frame(config.source)

                # F5b: 逐區域裁切
                for i, region in enumerate(config.regions):
                    cropped = self.region_cropper.crop_frame(frame, region)

                    # 如果設定輸出解析度，則縮放
                    if config.output_resolution:
                        cropped = cv2.resize(cropped, config.output_resolution)

                    # OCR（僅裁切後的區域）→ 減少雜訊
                    ocr_text = pytesseract.image_to_string(
                        cropped, lang='chi_tra+eng'
                    )

                    # 加密儲存
                    encrypted = self.encryptor.encrypt_media(cropped.tobytes())

                    captured = CapturedFrame(
                        timestamp=time.time(),
                        source_id=config.source.id,
                        region_index=i,
                        region_label=region.label,
                        encrypted_data=encrypted,
                        ocr_text=ocr_text,
                        meeting_id=meeting_id
                    )

                    # 寫入 DB + 送 OCR 文字到 RAG
                    await self._persist_and_index(captured)

                await asyncio.sleep(config.interval_seconds)

            except asyncio.CancelledError:
                break  # 來源被移除
```

### 6.5 錯誤處理與韌性設計

#### 6.5.1 重試策略

```python
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

class RetryPolicy:
    """統一的重試策略配置"""

    # LLM 呼叫：Ollama OOM、API timeout 等
    LLM = retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type((ConnectionError, TimeoutError)),
        before_sleep=lambda state: logger.warning(
            f"LLM 呼叫失敗，{state.attempt_number}/3 次重試中..."
        )
    )

    # Embedding 生成
    EMBEDDING = retry(
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=0.5, min=1, max=15),
        retry=retry_if_exception_type((ConnectionError, TimeoutError))
    )

    # ChromaDB 寫入
    VECTOR_WRITE = retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, min=1, max=10)
    )

    # STT 轉錄
    STT = retry(
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1, min=1, max=5)
    )


# 使用範例
class ConversationalRAGEngine:

    @RetryPolicy.LLM
    async def _call_llm(self, messages: list) -> str:
        return await self.llm.chat(messages)

    @RetryPolicy.EMBEDDING
    async def _embed(self, text: str) -> List[float]:
        return await self.embedder.embed(text)
```

#### 6.5.2 Circuit Breaker

```python
class CircuitBreaker:
    """
    防止故障級聯：連續失敗 N 次後暫停呼叫一段時間
    適用於：LLM API、外部服務（Ollama）
    """

    def __init__(self, failure_threshold: int = 5,
                 recovery_timeout: float = 60.0):
        self.failure_count = 0
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.state = "CLOSED"  # CLOSED | OPEN | HALF_OPEN
        self.last_failure_time: float = 0

    async def call(self, func, *args, **kwargs):
        if self.state == "OPEN":
            if time.time() - self.last_failure_time > self.recovery_timeout:
                self.state = "HALF_OPEN"
            else:
                raise ServiceUnavailableError(
                    f"Circuit breaker OPEN，服務暫停中。"
                    f"將在 {int(self.recovery_timeout - (time.time() - self.last_failure_time))}s 後重試"
                )

        try:
            result = await func(*args, **kwargs)
            if self.state == "HALF_OPEN":
                self.state = "CLOSED"
                self.failure_count = 0
            return result
        except Exception as e:
            self.failure_count += 1
            self.last_failure_time = time.time()
            if self.failure_count >= self.failure_threshold:
                self.state = "OPEN"
                logger.error(f"Circuit breaker 觸發 OPEN：連續失敗 {self.failure_count} 次")
            raise


# 全域 circuit breaker 實例
llm_breaker = CircuitBreaker(failure_threshold=5, recovery_timeout=60)
embedding_breaker = CircuitBreaker(failure_threshold=10, recovery_timeout=30)
```

#### 6.5.3 Graceful Shutdown

```python
class ShutdownManager:
    """
    確保異常關閉時不丟失資料：
    - 即時 flush RAG chunk buffer 到 ChromaDB
    - 儲存進行中的錄製 metadata
    - 正確關閉音訊/媒體串流
    """

    def __init__(self, rag_engine, audio_pipeline, media_pipeline):
        self.rag = rag_engine
        self.audio = audio_pipeline
        self.media = media_pipeline
        self._register_handlers()

    def _register_handlers(self):
        import signal
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        signal.signal(signal.SIGINT, self._handle_shutdown)
        # Windows 特殊處理
        if sys.platform == "win32":
            import win32api
            win32api.SetConsoleCtrlHandler(self._handle_shutdown, True)

    def _handle_shutdown(self, *args):
        logger.warning("收到關閉信號，開始 graceful shutdown...")
        asyncio.get_event_loop().run_until_complete(self._shutdown())

    async def _shutdown(self):
        try:
            # 1. 強制 flush RAG buffer
            if self.rag.chunk_buffer:
                logger.info(f"Flushing {len(self.rag.chunk_buffer)} 個 RAG chunks...")
                await self.rag._flush_buffer()

            # 2. 標記會議為 interrupted（而非 completed）
            if self.audio.active_meeting_id:
                await self.db.update_meeting_status(
                    self.audio.active_meeting_id, "interrupted"
                )

            # 3. 關閉音訊串流
            await self.audio.stop()

            # 4. 關閉媒體捕捉
            for task in self.media.active_tasks.values():
                task.cancel()

            logger.info("Graceful shutdown 完成")
        except Exception as e:
            logger.error(f"Shutdown 過程中發生錯誤: {e}")


class StartupRecovery:
    """
    啟動時檢查上次是否異常結束 → 自動復原
    """

    async def check_and_recover(self):
        interrupted = await self.db.get_meetings_by_status("interrupted")
        for meeting in interrupted:
            logger.warning(f"偵測到未正常結束的會議: {meeting.id[:8]}")
            # 重建 ChromaDB index（從加密 DB 的 segments 重新 embed）
            segments = await self.db.get_segments(meeting.id)
            for seg in segments:
                await self.rag.ingest_segment(seg)
            await self.db.update_meeting_status(meeting.id, "recovered")
            logger.info(f"會議 {meeting.id[:8]} 已復原")
```

#### 6.5.4 Dead Letter Queue

```python
class DeadLetterQueue:
    """
    失敗任務暫存（所有重試都失敗後）
    定期重新嘗試或人工處理
    """

    async def enqueue(self, task_type: str, payload: dict, error: str):
        await self.db.save_dead_letter({
            "id": uuid4().hex,
            "task_type": task_type,     # "embedding" | "llm_summary" | "ocr"
            "payload": payload,
            "error": str(error),
            "attempts": 0,
            "created_at": datetime.now(),
            "status": "pending"
        })

    async def retry_pending(self, max_count: int = 50):
        """排程定期執行（如每 10 分鐘）"""
        pending = await self.db.get_dead_letters(status="pending", limit=max_count)
        for item in pending:
            try:
                await self._dispatch(item)
                await self.db.update_dead_letter(item["id"], status="resolved")
            except Exception:
                item["attempts"] += 1
                if item["attempts"] >= 5:
                    await self.db.update_dead_letter(item["id"], status="abandoned")
                else:
                    await self.db.update_dead_letter(item["id"], attempts=item["attempts"])
```

#### 6.5.5 Log PII 過濾

```python
import re
import logging

class PIISanitizer(logging.Filter):
    """
    防止敏感內容（轉錄原文、問答內容、密碼）洩漏到 log 檔案中
    套用到所有 logger，包含 FastAPI 預設的 request/response log
    """

    SENSITIVE_PATTERNS = [
        # JSON 欄位值
        (r'"(text|content|question|answer|passphrase|password|transcript)"\s*:\s*"[^"]*"',
         lambda m: f'"{m.group(1)}": "[REDACTED]"'),
        # Bearer token
        (r'Bearer\s+[A-Za-z0-9\-._~+/]+=*',
         lambda m: 'Bearer [REDACTED]'),
        # DB encryption key
        (r'PRAGMA key\s*=\s*[\'"][^\'"]*[\'"]',
         lambda m: 'PRAGMA key = [REDACTED]'),
    ]

    def filter(self, record):
        msg = str(record.msg)
        for pattern, replacement in self.SENSITIVE_PATTERNS:
            msg = re.sub(pattern, replacement, msg)
        record.msg = msg
        return True


# FastAPI middleware：攔截 request body 中的敏感欄位
from starlette.middleware.base import BaseHTTPMiddleware

class RequestSanitizerMiddleware(BaseHTTPMiddleware):
    """確保 FastAPI 的 access log 不洩漏 request body 中的敏感內容"""

    SENSITIVE_FIELDS = {"text", "content", "question", "answer", "passphrase"}

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        return response

    @staticmethod
    def sanitize_for_log(body: dict) -> dict:
        """產生 safe-to-log 的 request body 副本"""
        sanitized = {}
        for key, value in body.items():
            if key in RequestSanitizerMiddleware.SENSITIVE_FIELDS:
                sanitized[key] = f"[REDACTED, {len(str(value))} chars]"
            else:
                sanitized[key] = value
        return sanitized


# 初始化時套用
def setup_logging():
    sanitizer = PIISanitizer()
    for handler in logging.root.handlers:
        handler.addFilter(sanitizer)
    # 特別處理 uvicorn 的 access log
    logging.getLogger("uvicorn.access").addFilter(sanitizer)
    logging.getLogger("uvicorn.error").addFilter(sanitizer)
```

#### 6.5.6 Rate Limiting

```python
from fastapi import HTTPException
from collections import defaultdict

class RateLimiter:
    """
    API 層限流保護，防止 AI 操作被濫用
    策略根據 endpoint 類型分級
    """

    LIMITS = {
        "rag_query":     {"max_calls": 30, "period": 60},    # 每分鐘 30 次
        "summary":       {"max_calls": 10, "period": 60},    # 每分鐘 10 次
        "export":        {"max_calls": 5,  "period": 300},   # 每 5 分鐘 5 次
        "session_crud":  {"max_calls": 60, "period": 60},    # 每分鐘 60 次
        "default":       {"max_calls": 120, "period": 60},   # 預設
    }

    def __init__(self):
        self.requests: dict = defaultdict(list)  # user_id → [timestamps]

    async def check(self, user_id: str, endpoint_type: str = "default"):
        limit = self.LIMITS.get(endpoint_type, self.LIMITS["default"])
        key = f"{user_id}:{endpoint_type}"
        now = time.time()

        # 清除過期的紀錄
        self.requests[key] = [
            t for t in self.requests[key]
            if now - t < limit["period"]
        ]

        if len(self.requests[key]) >= limit["max_calls"]:
            raise HTTPException(
                status_code=429,
                detail=f"請求過於頻繁，請 {limit['period']}秒 後再試"
            )

        self.requests[key].append(now)


# 使用範例
rate_limiter = RateLimiter()

@router.post("/rag/query")
async def rag_query(body: RAGQueryRequest, user=Depends(get_current_user)):
    await rate_limiter.check(user.id, "rag_query")
    ...
```

---

## 7. 資料庫 Schema

### 7.1 ER Diagram

```mermaid
erDiagram
    USERS ||--o{ MEETING_PARTICIPANTS : joins
    MEETINGS ||--o{ MEETING_PARTICIPANTS : has
    MEETINGS ||--o{ TRANSCRIPT_SEGMENTS : contains
    MEETINGS ||--o{ MEDIA_CAPTURES : has
    MEETINGS ||--o{ SUMMARIES : generates
    MEETINGS ||--o{ MEETING_KEYS : secured_by
    USERS ||--o{ MEETING_KEYS : holds
    SPEAKERS ||--o{ TRANSCRIPT_SEGMENTS : speaks
    MEETINGS ||--o{ SPEAKERS : identifies
    SPEAKER_MAP ||--o{ SPEAKERS : aliases
    USERS ||--o{ CHAT_SESSIONS : owns
    CHAT_SESSIONS ||--o{ CHAT_MESSAGES : contains
    CHAT_SESSIONS }o--o{ MEETINGS : scoped_to

    USERS {
        uuid id PK
        text username
        text display_name
        blob password_hash "Argon2id"
        blob public_key "RSA-4096"
        blob encrypted_private_key "AES-256-GCM wrapped"
        text auth_provider "local|discord|google"
        text external_id "Discord user_id 等"
        timestamp created_at
    }

    MEETINGS {
        uuid id PK
        blob title_encrypted "AES-256-GCM"
        text status "recording|paused|completed"
        text source "local|discord|line"
        text deploy_mode "standalone|lan|cloud"
        timestamp started_at
        timestamp ended_at
        text settings_json "capture settings etc"
    }

    MEETING_PARTICIPANTS {
        uuid id PK
        uuid meeting_id FK
        uuid user_id FK
        text role "host|participant|viewer"
        timestamp joined_at
    }

    SPEAKERS {
        uuid id PK
        uuid meeting_id FK
        text platform_id "SPEAKER_00 or discord_user_id"
        text display_name "可隨時修改"
        text source "diarization|discord|manual"
        float confidence
        timestamp created_at
        timestamp updated_at
    }

    SPEAKER_MAP {
        uuid id PK
        text platform "discord|local|line"
        text platform_user_id
        text default_display_name "全域預設名稱"
        uuid linked_user_id FK "可選: 連結到系統用戶"
    }

    TRANSCRIPT_SEGMENTS {
        uuid id PK
        uuid meeting_id FK
        uuid speaker_id FK
        blob text_encrypted "AES-256-GCM"
        float start_time
        float end_time
        float confidence
        text language "zh-TW|en|..."
        boolean is_indexed "已送入 RAG?"
        timestamp created_at
    }

    MEDIA_CAPTURES {
        uuid id PK
        uuid meeting_id FK
        text source_type "participant_cam|screen_share|screen|window|camera"
        text source_name
        text participant_id "說話者ID, 可為空"
        text capture_mode "screenshot|video"
        text file_path "加密檔案路徑"
        blob ocr_text_encrypted "OCR 結果, AES-256-GCM"
        integer region_x "裁切區域 X"
        integer region_y "裁切區域 Y"
        integer region_w "裁切區域寬"
        integer region_h "裁切區域高"
        text region_label "區域標籤"
        float timestamp
        integer chunk_count "加密 chunk 數量"
        boolean is_indexed "OCR 文字已送入 RAG?"
    }

    SUMMARIES {
        uuid id PK
        uuid meeting_id FK
        text type "interim|full"
        blob content_encrypted "AES-256-GCM"
        float period_start
        float period_end
        text model_used
        timestamp generated_at
    }

    MEETING_KEYS {
        uuid id PK
        uuid meeting_id FK
        uuid user_id FK
        blob wrapped_session_key "RSA-4096 封裝的 session key"
        timestamp granted_at
        uuid granted_by FK
    }

    CHAT_SESSIONS {
        uuid id PK
        uuid user_id FK
        blob name_encrypted "AES-256-GCM, session 名稱"
        text scope "current_meeting|specific_meetings|all_meetings"
        text meeting_ids_json "綁定的會議 ID 列表"
        text platform "web|discord|line"
        boolean pinned "是否釘選"
        text expiry_policy "never|7d|30d|custom"
        timestamp expires_at "自動過期時間"
        timestamp created_at
        timestamp updated_at
    }

    CHAT_MESSAGES {
        uuid id PK
        uuid session_id FK
        text role "user|assistant"
        blob content_encrypted "AES-256-GCM, 訊息內容"
        blob sources_json_encrypted "AES-256-GCM, 引用來源"
        blob suggestions_encrypted "AES-256-GCM, 追問建議"
        integer sequence "在 session 內的序號"
        timestamp created_at
    }
```

### 7.2 向量索引 Schema (ChromaDB)

```python
# ChromaDB Collection Schema

collection_name = "meeting_knowledge"

# Document format (stored as string):
# "[王大明 @ 2024-01-15 14:32:15] 我們這季的預算大概是兩百萬..."

# Metadata schema per document:
metadata = {
    "meeting_id": "uuid",           # 哪場會議
    "speaker_name": "str",          # 說話者名稱 (跟隨 SPEAKERS 表更新)
    "speaker_id": "uuid",           # FK to SPEAKERS
    "start_time": "float",          # chunk 開始時間
    "end_time": "float",            # chunk 結束時間
    "type": "str",                  # "live_transcript" | "ocr_slide" | "summary"
    "source": "str",                # "local" | "discord" | "line"
    "chunk_index": "int",           # 在該會議中的 chunk 序號
    "is_live": "bool",              # 是否為即時匯入的 chunk
}
```

---

## 8. API 設計

### 8.1 REST API 總覽

```
Base URL: /api/v1

# ── 會議管理 ──────────────────────────────────────────
POST   /meetings                          # 建立新會議
GET    /meetings                          # 列出所有會議 (分頁/篩選)
GET    /meetings/{id}                     # 取得會議詳情
PUT    /meetings/{id}                     # 更新會議設定
DELETE /meetings/{id}                     # 刪除會議
POST   /meetings/{id}/start              # 開始錄製
POST   /meetings/{id}/pause              # 暫停錄製
POST   /meetings/{id}/resume             # 繼續錄製
POST   /meetings/{id}/stop               # 停止錄製

# ── 轉錄 ──────────────────────────────────────────────
GET    /meetings/{id}/transcript          # 取得完整轉錄
GET    /meetings/{id}/transcript/stream   # SSE 即時串流

# ── 說話者管理 ────────────────────────────────────────
GET    /meetings/{id}/speakers            # 取得說話者列表
PUT    /meetings/{id}/speakers/{sid}      # 修改說話者名稱
POST   /meetings/{id}/speakers/merge      # 合併說話者
POST   /meetings/{id}/speakers/split      # 拆分說話者
GET    /speaker-map                       # 取得全域說話者對應表
PUT    /speaker-map/{platform}/{pid}      # 更新全域對應

# ── AI 功能 ───────────────────────────────────────────
POST   /meetings/{id}/summary             # 生成/重新生成摘要
GET    /meetings/{id}/summaries           # 取得已生成的摘要
POST   /rag/query                         # RAG 問答 (body 含 session_id)
POST   /rag/query/stream                  # RAG 問答 (SSE 串流, 含 session_id)

# ── RAG Session 管理 ───────────────────────────────
POST   /rag/sessions                      # 建立新 session
GET    /rag/sessions                      # 列出用戶所有 sessions
GET    /rag/sessions/{sid}                # 取得 session 詳情 + 對話歷史
PUT    /rag/sessions/{sid}                # 更新 session (命名/scope/過期設定)
DELETE /rag/sessions/{sid}                # 刪除 session + 所有歷史
POST   /rag/sessions/{sid}/clear          # 清空對話歷史但保留 session
PUT    /rag/sessions/{sid}/pin            # 釘選/取消釘選
POST   /rag/sessions/{sid}/export         # 匯出 session 問答紀錄 (PDF/MD)
GET    /rag/sessions/{sid}/messages       # 取得 session 內所有訊息 (分頁)
DELETE /rag/sessions/{sid}/messages/{mid} # 刪除單則訊息

# ── 媒體捕捉 (F5a: 來源選擇 + F5b: 區域裁切) ─────────
GET    /capture/sources                   # 列出所有可用來源 (含參與者鏡頭)
GET    /capture/sources/{sid}/thumbnail   # 取得來源即時縮圖預覽
POST   /meetings/{id}/capture/start       # 開始捕捉 (body: source_ids + regions)
POST   /meetings/{id}/capture/stop        # 停止捕捉
POST   /meetings/{id}/capture/toggle      # 即時新增/移除錄製源
PUT    /meetings/{id}/capture/region      # 即時修改錄製區域 (拖曳框選)
GET    /meetings/{id}/capture/config      # 取得當前錄製設定
GET    /meetings/{id}/media               # 取得媒體列表
GET    /meetings/{id}/media/{mid}         # 取得特定媒體 (解密串流)

# ── 整合 ──────────────────────────────────────────────
GET    /integrations                      # 列出已設定的整合
POST   /integrations/discord/setup        # 設定 Discord Bot
POST   /integrations/line/setup           # 設定 LINE Webhook
POST   /integrations/meet/setup           # 設定 Google Meet OAuth2 + Extension token
GET    /integrations/meet/spaces          # 列出已授權的 Meet spaces
GET    /integrations/meet/calendar        # 取得即將到來的 Meet 會議（未來 24hr）
POST   /integrations/meet/sync/{space_id} # 手動觸發會後錄影同步

# ── 使用者/認證 ───────────────────────────────────────
POST   /auth/register                     # 註冊 (cloud mode)
POST   /auth/login                        # 登入
POST   /auth/unlock                       # 解鎖 (standalone mode)
GET    /auth/me                           # 當前使用者資訊

# ── 匯出 ──────────────────────────────────────────────
POST   /meetings/{id}/export              # 匯出 (PDF/Markdown/JSON)
```

### 8.2 WebSocket Endpoints

```
# 即時轉錄串流
WS  /ws/meetings/{id}/live
    → Server 推送: { type: "segment", data: { text, speaker, timestamp } }
    → Server 推送: { type: "interim_summary", data: { summary } }
    → Client 送出: { type: "speaker_update", data: { segment_id, new_name } }

# RAG 查詢串流 (帶 session 支援)
WS  /ws/rag/chat
    → Client 送出: { type: "query", data: { question, session_id } }
    → Server 推送: { type: "token", data: "..." }  (逐 token 串流)
    → Server 推送: { type: "sources", data: [...] }
    → Server 推送: { type: "suggestions", data: ["...", "...", "..."] }  (追問建議)
    → Server 推送: { type: "done" }
    → Client 送出: { type: "new_session", data: { scope, meeting_ids } }  (新增 session)
    → Client 送出: { type: "switch_session", data: { session_id } }       (切換 session)

# 媒體捕捉控制 + 預覽串流
WS  /ws/meetings/{id}/capture
    → Server 推送: { type: "thumbnail", data: { source_id, image_base64 } }  (即時預覽)
    → Server 推送: { type: "source_update", data: { sources: [...] } }       (來源變動)
    → Client 送出: { type: "toggle_source", data: { source_id, enabled } }   (即時切換)
    → Client 送出: { type: "update_region", data: { source_id, region } }    (拖曳區域)

# Google Meet Chrome Extension 音訊推送
WS  /ws/meet-audio
    → Client 送出: <binary PCM 16kHz>                                        (混合音訊串流)
    → Client 送出: { type: "speaker_change", speaker, participant_id, timestamp }  (DOM 說話者事件)
    → Client 送出: { type: "caption_segment", speaker, text, timestamp }     (CC 字幕，優先使用)
    → Client 送出: { type: "participants_update", participants: [...] }       (參與者清單更新)
    → Server 推送: { type: "ack", chunk_id }                                  (確認收到)
    → Server 推送: { type: "error", message }                                 (錯誤回報)
```

---

## 9. 平台整合設計

### 9.1 Plugin 架構

```python
class IntegrationPlugin(ABC):
    """所有平台整合的統一介面"""

    @abstractmethod
    async def setup(self, config: dict) -> bool:
        """設定整合（API keys, webhooks 等）"""

    @abstractmethod
    async def start_recording(self, meeting_id: str) -> bool:
        """開始從該平台錄製"""

    @abstractmethod
    async def stop_recording(self, meeting_id: str) -> bool:
        """停止錄製"""

    @abstractmethod
    async def get_participants(self) -> List[Participant]:
        """取得參與者列表 + 帳號資訊"""

    @abstractmethod
    async def push_summary(self, meeting_id: str, summary: str) -> bool:
        """推播摘要到該平台"""

    @abstractmethod
    async def handle_command(self, command: str, args: dict) -> str:
        """處理該平台上的使用者指令"""
```

### 9.2 Discord 整合（Phase 3 最優先）

```python
class DiscordIntegration(IntegrationPlugin):
    """
    Discord Bot 功能：
    1. 加入語音頻道 → 錄音 → 即時轉錄
    2. 每個用戶獨立音訊流 → 自動帳號名稱標記
    3. Slash commands: /meeting start|stop|summary|ask
    """

    async def start_recording(self, meeting_id: str):
        voice_channel = self.bot.get_channel(self.voice_channel_id)
        vc = await voice_channel.connect()

        # discord.py 的 AudioSink 可以接收每個用戶的獨立音訊
        sink = PerUserAudioSink(
            meeting_id=meeting_id,
            on_audio_chunk=self._process_user_audio
        )
        vc.start_recording(sink)

    async def _process_user_audio(
        self, user_id: int, audio_data: bytes
    ):
        """每個用戶的音訊獨立處理"""
        member = self.guild.get_member(user_id)
        speaker = Speaker(
            platform_id=str(user_id),
            display_name=member.display_name,  # 帳號名稱
            source="discord",
            editable=True
        )

        # STT 轉錄（不需要 diarization！）
        text = await self.stt.transcribe(audio_data)

        segment = TranscriptSegment(
            text=text,
            speaker=speaker,
            timestamp=time.time()
        )

        # 寫入加密 DB + 推送 WebSocket + 匯入 RAG
        await self.pipeline.process_segment(segment)

    # ── Slash Commands ────────────────────────────────

    # ── 簡易 Slash Commands（/m 指令系列）────────────────

    @app_commands.command(name="m", description="MeetingOS 快速指令")
    @app_commands.describe(
        action="操作: start|stop|pause|resume|summary|ask|cam|screen|speaker|status|export",
        args="參數（如問題、@用戶、格式）"
    )
    async def m_command(
        self, interaction, action: str, args: str = None
    ):
        match action:
            case "start":
                meeting = await self.create_meeting(interaction.channel)
                await self.start_recording(meeting.id)
                await interaction.response.send_message(
                    f"🔴 開始錄製會議\n"
                    f"📎 ID: `{meeting.id[:8]}`\n"
                    f"👥 語音頻道: {interaction.user.voice.channel.name}"
                )

            case "stop":
                await self.stop_recording(self.active_meeting_id)
                summary = await self.summary_engine.generate_full_summary(
                    self.active_meeting_id
                )
                await interaction.response.send_message(
                    f"⏹️ 會議結束\n\n**📋 摘要：**\n{summary.content}"
                )

            case "pause":
                await self.pause_recording(self.active_meeting_id)
                await interaction.response.send_message("⏸️ 錄製已暫停")

            case "resume":
                await self.resume_recording(self.active_meeting_id)
                await interaction.response.send_message("▶️ 錄製已繼續")

            case "summary":
                summary = await self.summary_engine.generate_interim_summary(
                    self.active_meeting_id
                )
                await interaction.response.send_message(
                    f"📋 **即時摘要：**\n{summary.content}"
                )

            case "ask":
                if not args:
                    await interaction.response.send_message("❓ 請提供問題！用法: `/m ask 你的問題`")
                    return
                await interaction.response.defer()  # RAG 可能需要幾秒

                # 取得或建立此會議的 Discord session（同一會議共享上下文）
                session = await self.rag_engine.session_manager.get_or_create_session(
                    user_id=str(interaction.user.id),
                    platform="discord",
                    scope=QueryScope.CURRENT_MEETING,
                    meeting_ids=[self.active_meeting_id]
                )

                answer = await self.rag_engine.query(
                    question=args,
                    session_id=session.id
                )
                sources_text = "\n".join(
                    f"- {s.speaker} @ {s.timestamp}: _{s.excerpt}_"
                    for s in answer.sources[:3]
                )
                # 追問建議
                suggestions_text = ""
                if answer.suggested_questions:
                    suggestions_text = "\n\n💡 **建議追問：**\n" + "\n".join(
                        f"• {q}" for q in answer.suggested_questions
                    )
                await interaction.followup.send(
                    f"💬 **回答：**\n{answer.answer}\n\n"
                    f"📎 **來源：**\n{sources_text}"
                    f"{suggestions_text}"
                )

            case "chat":
                # /m chat new  → 手動建立新 session（重置對話上下文）
                # /m chat clear → 清空當前 session
                sub = (args or "new").lower()
                if sub == "new":
                    session = await self.rag_engine.session_manager.create_session(
                        user_id=str(interaction.user.id),
                        platform="discord",
                        scope=QueryScope.CURRENT_MEETING,
                        meeting_ids=[self.active_meeting_id]
                    )
                    await interaction.response.send_message(
                        f"🆕 已建立新對話 session（之前的追問上下文已重置）"
                    )
                elif sub == "clear":
                    session = await self.rag_engine.session_manager.get_or_create_session(
                        user_id=str(interaction.user.id),
                        platform="discord"
                    )
                    await self.rag_engine.session_manager.clear_session(session.id)
                    await interaction.response.send_message("🗑️ 已清空對話歷史")

            case "cam":
                # /m cam on @王大明  或  /m cam off @王大明
                parts = (args or "").split()
                toggle = parts[0] if parts else "on"
                user_mention = parts[1] if len(parts) > 1 else None
                user_id = self._parse_mention(user_mention)
                source_id = f"participant_{user_id}"

                enabled = toggle.lower() == "on"
                await self.media_pipeline.source_selector.toggle_source(
                    source_id, enabled
                )
                status = "開啟" if enabled else "關閉"
                await interaction.response.send_message(
                    f"📹 已{status} {user_mention or '你'} 的鏡頭錄製"
                )

            case "screen":
                toggle = (args or "on").lower()
                enabled = toggle == "on"
                # 找到所有 screen_share 類型的來源
                sources = await self.media_pipeline.source_selector.list_all_sources(
                    self.active_meeting_id
                )
                for s in sources:
                    if s.type == SourceType.SCREEN_SHARE:
                        await self.media_pipeline.source_selector.toggle_source(
                            s.id, enabled
                        )
                status = "開啟" if enabled else "關閉"
                await interaction.response.send_message(
                    f"🖥️ 已{status}螢幕分享錄製"
                )

            case "speaker":
                # /m speaker @user1 王大明
                parts = (args or "").split(maxsplit=1)
                if len(parts) < 2:
                    await interaction.response.send_message(
                        "用法: `/m speaker @用戶 新名稱`"
                    )
                    return
                user_id = self._parse_mention(parts[0])
                new_name = parts[1]
                await self.db.update_global_speaker_map(
                    str(user_id), new_name
                )
                await interaction.response.send_message(
                    f"✏️ 已將 {parts[0]} 的說話者名稱改為 **{new_name}**"
                )

            case "status":
                meeting = await self.db.get_meeting(self.active_meeting_id)
                speakers = await self.db.get_speakers(self.active_meeting_id)
                captures = self.media_pipeline.active_configs
                duration = time.time() - meeting.started_at.timestamp()
                mins = int(duration // 60)
                secs = int(duration % 60)
                status_text = (
                    f"📊 **錄製狀態**\n"
                    f"狀態: {'🔴 錄製中' if meeting.status == 'recording' else '⏸️ 暫停'}\n"
                    f"時長: {mins:02d}:{secs:02d}\n"
                    f"說話者: {', '.join(s.display_name for s in speakers)}\n"
                    f"錄製畫面: {len(captures)} 個來源"
                )
                await interaction.response.send_message(status_text)

            case "export":
                fmt = (args or "pdf").lower()
                file_path = await self.export_engine.export(
                    self.active_meeting_id, format=fmt
                )
                await interaction.response.send_message(
                    f"📁 已匯出為 {fmt.upper()}",
                    file=discord.File(file_path)
                )
```

### 9.3 LINE 整合

```python
class LINEIntegration(IntegrationPlugin):
    """
    LINE 官方帳號：
    - Webhook 接收使用者訊息 (指令模式，支援中文+英文指令)
    - 推播會議摘要
    - Conversational RAG（每個 LINE 用戶一個 session，24hr 自動過期）
    - 不支援語音錄製（LINE 無此 API），僅作互動介面
    """

    # 中文指令對應表
    COMMAND_MAP = {
        "摘要": "summary", "/summary": "summary",
        "問": "ask", "/ask": "ask",
        "狀態": "status", "/status": "status",
        "匯出": "export", "/export": "export",
        "新對話": "new_chat", "/new": "new_chat",
        "幫助": "help", "/help": "help",
    }

    async def handle_webhook(self, event: MessageEvent):
        text = event.message.text.strip()
        user_id = event.source.user_id

        # 解析指令
        cmd, arg = self._parse_command(text)

        match cmd:
            case "summary":
                meeting_id = self._extract_meeting_id(arg)
                summary = await self.db.get_latest_summary(meeting_id)
                await self.line_bot.reply_message(
                    event.reply_token,
                    TextSendMessage(text=f"📋 會議摘要\n\n{summary.content}")
                )

            case "ask":
                if not arg:
                    await self.line_bot.reply_message(
                        event.reply_token,
                        TextSendMessage(text="❓ 請提供問題\n用法：問 你的問題")
                    )
                    return

                # 取得或建立此用戶的 LINE session（24hr 過期）
                session = await self.rag_engine.session_manager.get_or_create_session(
                    user_id=user_id,
                    platform="line",
                    scope=QueryScope.ALL_MEETINGS,
                    expiry_hours=24
                )

                answer = await self.rag_engine.query(
                    question=arg,
                    session_id=session.id
                )

                sources_text = "\n".join(
                    f"📎 {s.speaker} @ {s.timestamp}: {s.excerpt}"
                    for s in answer.sources[:3]
                )
                suggestions_text = ""
                if answer.suggested_questions:
                    suggestions_text = "\n\n💡 你可能還想問：\n" + "\n".join(
                        f"• {q}" for q in answer.suggested_questions
                    )

                await self.line_bot.reply_message(
                    event.reply_token,
                    TextSendMessage(
                        text=(
                            f"💬 {answer.answer}\n\n"
                            f"📎 來源：\n{sources_text}"
                            f"{suggestions_text}"
                        )
                    )
                )

            case "status":
                meeting = await self.db.get_active_meeting()
                if not meeting:
                    await self.line_bot.reply_message(
                        event.reply_token,
                        TextSendMessage(text="ℹ️ 目前沒有進行中的會議")
                    )
                    return
                duration = time.time() - meeting.started_at.timestamp()
                mins = int(duration // 60)
                await self.line_bot.reply_message(
                    event.reply_token,
                    TextSendMessage(
                        text=(
                            f"📊 錄製狀態\n"
                            f"狀態：{'🔴 錄製中' if meeting.status == 'recording' else '⏸️ 暫停'}\n"
                            f"時長：{mins} 分鐘"
                        )
                    )
                )

            case "export":
                meeting_id = self._extract_meeting_id(arg)
                file_path = await self.export_engine.export(
                    meeting_id, format="pdf"
                )
                # LINE 傳送 PDF 檔案
                upload_url = await self._upload_to_temp_storage(file_path)
                await self.line_bot.reply_message(
                    event.reply_token,
                    TextSendMessage(text=f"📁 會議紀錄已匯出：\n{upload_url}")
                )

            case "new_chat":
                # 重置 RAG 對話上下文
                session = await self.rag_engine.session_manager.get_or_create_session(
                    user_id=user_id, platform="line"
                )
                await self.rag_engine.session_manager.clear_session(session.id)
                await self.line_bot.reply_message(
                    event.reply_token,
                    TextSendMessage(text="🆕 已重置對話�| 測試場景 | 步驟 | 預期結果 |
|----------|------|----------|
| 本地會議 | 用麦克風說話 3 分鐘 | 即時顯示轉錄，speaker label 可修改 |
| Discord 會議 | Bot 進語音頻道，2 人對話 | 帳號名稱自動標記，轉錄正確 |
| 即時 RAG | 會議中途提問「剛剛誰提到了什麼？」 | 搜尋到 90 秒內的內容並正確回答 |
| **多輪 RAG** | Q1:「誰提到預算」→ Q2:「他說多少」 | Q2 正確解析「他」= Q1 提到的人 |
| **Session 持久化** | 問答 3 輪 → 關閉 app → 重新開啟 | 歷史完整保留，可繼續追問 |
| **Session 管理** | 建立 → 命名 → 釘選 → 刪除 | CRUD 全部正常，刪除後歷史清除 |
| **自動追問建議** | 任意提問 | 回答後附帶 2-3 個相關追問建議 |
| **跨平台 Session** | Discord `/m ask` 多次提問 | 同一會議內 session 共享上下文 |
| **LINE 中文指令** | 傳 `問 誰提到預算` 到 LINE Bot | 正確辨識為 RAG 查詢、返回帶來源的回答 |
| 全文摘要 | 結束會議 → 生成摘要 | 結構化報告含重點/決議/行動項目 |
| 螢幕捕捉 | 選擇投影片視窗 → 開始截圖 | OCR 文字進入 RAG 可被查詢 |
| 加密安全 | 用 hex editor 開 SQLite 檔案 | 全部密文，無任何可讀內容 |
| 模式切換 | .env 改 DEPLOY_MODE=lan | 伺服器啟動，其他設備可連入 |
| **Graceful 關閉** | 錄製中 Ctrl+C 關閉 → 重啟 | buffer 已 flush、會議標記 interrupted、啟動自動復原 |
| **Rate Limiting** | 連續快速發送 50 次 /rag/query | 第 31 次收到 429 Too Many Requests |
| **Google Meet 即時** | Extension 連線後，2 人 Meet 進行對話 | 有 CC 時說話者名稱正確；無 CC 時 DOM fallback 正確率≥ 85% |
| **Google Meet CC 优先級** | 開啟 CC 字幕再提問 | 轉錄 source 標記為 `google_meet_cc`，confidence=1.0 |
| **Google Meet 會後同步** | 會議結束，呼叫 /integrations/meet/sync/{space_id} | Workspace 誌得 transcript；非企業版自動下載錄影用 Whisper 轉錄 |
| **Calendar 偵測** | 建立有 Meet 連結的日曆活動 | MeetingOS 後端自動建立會議記錄 + 5 分鐘前推送提醒 |on(
                    user_id=user_id, platform="line",
                    scope=QueryScope.ALL_MEETINGS, expiry_hours=24
                )
                answer = await self.rag_engine.query(
                    question=text, session_id=session.id
                )
                await self.line_bot.reply_message(
                    event.reply_token,
                    TextSendMessage(text=f"💬 {answer.answer}")
                )

    def _parse_command(self, text: str) -> Tuple[str, str]:
        """解析中文/英文指令"""
        for keyword, cmd in self.COMMAND_MAP.items():
            if text.startswith(keyword):
                arg = text[len(keyword):].strip()
                return cmd, arg
        return "default_ask", text  # 未匹配 → 當作提問
```

### 9.4 Google Meet 整合

Google Meet 整合採**雙軌架構**：Chrome Extension 負責即時音訊截取與說話者識別，Meet REST API v2 負責會後錄影同步與官方 transcript 補全。

#### 架構全景

```
┌─────────────────────────────────────────────────────────┐
│                 Google Meet 整合層                        │
│                                                          │
│  ┌─────────────────────────────────────────────────┐    │
│  │  Chrome Extension (meet-companion)               │    │
│  │                                                  │    │
│  │  ① tabCapture API → 混合音訊串流                 │    │
│  │  ② DOM Observer → speakerIndicator 說話者事件    │    │
│  │  ③ CC 字幕截取 (最高精度，有名字)                │    │
│  │  ④ 參與者清單 → 帶入 speaker_map                │    │
│  └──────────────────────────┬──────────────────────┘    │
│                              │ WS /ws/meet-audio         │
│  ┌───────────────────────────▼──────────────────────┐    │
│  │  GoogleMeetIntegration (IntegrationPlugin)        │    │
│  │    ├── AudioReceiver        (PCM 接收 → STT)      │    │
│  │    ├── SpeakerTimeline      (說話者事件對齊)       │    │
│  │    ├── MeetSpeakerStrategy  (三層 fallback)        │    │
│  │    ├── MeetAPIClient        (REST v2，會後)        │    │
│  │    └── CalendarWatcher      (Calendar 事件偵測)    │    │
│  └──────────────────────────────────────────────────┘    │
│                                                          │
│  ┌─────────────────────────────────────────────────┐    │
│  │  Google Meet REST API v2 — 會後處理              │    │
│  │  ├── 取得錄影下載連結                            │    │
│  │  ├── 取得官方 transcript (Workspace 企業版)       │    │
│  │  └── 同步出席者名單 → speaker map               │    │
│  └─────────────────────────────────────────────────┘    │
└─────────────────────────────────────────────────────────┘
```

#### Chrome Extension

**`manifest.json`**

```json
{
  "manifest_version": 3,
  "name": "MeetingOS Companion",
  "permissions": ["tabCapture", "activeTab", "scripting", "storage", "identity"],
  "host_permissions": ["https://meet.google.com/*"],
  "background": { "service_worker": "background.js" },
  "content_scripts": [{
    "matches": ["https://meet.google.com/*"],
    "js": ["content.js"],
    "run_at": "document_idle"
  }],
  "action": { "default_popup": "popup.html" }
}
```

**`content.js` — DOM 觀察器（說話者識別 + CC 字幕）**

```javascript
class MeetSpeakerTracker {
  constructor(wsClient) {
    this.wsClient = wsClient;
    this.currentSpeaker = null;
    this.participantMap = new Map();  // participant_id → display_name
  }

  start() {
    this._buildParticipantMap();
    this._observeSpeakerIndicator();
    this._observeClosedCaptions();
  }

  /** 從 Meet DOM 解析參與者清單 */
  _buildParticipantMap() {
    const observer = new MutationObserver(() => {
      document.querySelectorAll('[data-participant-id]').forEach(el => {
        const id = el.getAttribute('data-participant-id');
        const nameEl = el.querySelector('[data-self-name], .zWGUib');
        if (nameEl && id) {
          const name = nameEl.textContent.trim();
          if (this.participantMap.get(id) !== name) {
            this.participantMap.set(id, name);
            this.wsClient.send(JSON.stringify({
              type: 'participants_update',
              participants: [...this.participantMap.entries()].map(
                ([id, name]) => ({ participant_id: id, name })
              )
            }));
          }
        }
      });
    });
    observer.observe(document.body, { childList: true, subtree: true });
  }

  /** 監聽說話者指示燈 */
  _observeSpeakerIndicator() {
    const observer = new MutationObserver(() => {
      const speakingEl = document.querySelector(
        '[data-is-muted="false"] .speaking-indicator-active, ' +
        '[jscontroller].rG0ybd [aria-label*="speaking"]'
      );
      if (speakingEl) {
        const participantEl = speakingEl.closest('[data-participant-id]');
        const pid = participantEl?.getAttribute('data-participant-id');
        const name = this.participantMap.get(pid) || 'Unknown';
        if (name !== this.currentSpeaker) {
          this.currentSpeaker = name;
          this.wsClient.send(JSON.stringify({
            type: 'speaker_change',
            speaker: name,
            participant_id: pid,
            timestamp: Date.now()
          }));
        }
      }
    });
    observer.observe(document.body, {
      attributeFilter: ['class', 'aria-label', 'data-is-muted'],
      subtree: true
    });
  }

  /** CC 字幕截取（最高精度：帶真實名稱） */
  _observeClosedCaptions() {
    const ccObserver = new MutationObserver(() => {
      document.querySelectorAll('.a4cQT .TBMuR').forEach(caption => {
        const speakerEl = caption.querySelector('.zs7s8d');
        const textEl = caption.querySelector('.bj2F7');
        if (speakerEl && textEl && textEl.textContent.trim()) {
          this.wsClient.send(JSON.stringify({
            type: 'caption_segment',
            speaker: speakerEl.textContent.trim(),
            text: textEl.textContent.trim(),
            timestamp: Date.now()
          }));
        }
      });
    });
    const ccContainer = document.querySelector('.a4cQT');
    if (ccContainer) {
      ccObserver.observe(ccContainer, { childList: true, subtree: true });
    }
  }
}
```

**`background.js` — 音訊截取 + WebSocket**

```javascript
class MeetAudioCapture {
  constructor(meetingOsWsUrl) {
    this.wsUrl = meetingOsWsUrl;
    this.ws = null;
    this.audioContext = null;
    this.processor = null;
  }

  async startCapture(tabId, meetingId) {
    this.ws = new WebSocket(`${this.wsUrl}?meeting_id=${meetingId}`);
    await new Promise(resolve => this.ws.addEventListener('open', resolve));

    const stream = await new Promise((resolve, reject) =>
      chrome.tabCapture.capture({ audio: true, video: false },
        s => s ? resolve(s) : reject(chrome.runtime.lastError))
    );

    this.audioContext = new AudioContext({ sampleRate: 16000 });
    const source = this.audioContext.createMediaStreamSource(stream);
    this.processor = this.audioContext.createScriptProcessor(4096, 1, 1);

    this.processor.onaudioprocess = (e) => {
      const pcm = e.inputBuffer.getChannelData(0);
      const int16 = new Int16Array(pcm.length);
      for (let i = 0; i < pcm.length; i++)
        int16[i] = Math.max(-32768, Math.min(32767, pcm[i] * 32768));
      if (this.ws.readyState === WebSocket.OPEN)
        this.ws.send(int16.buffer);
    };

    source.connect(this.processor);
    this.processor.connect(this.audioContext.destination);
  }

  async stopCapture() {
    this.processor?.disconnect();
    await this.audioContext?.close();
    this.ws?.close();
  }
}
```

#### Backend Plugin

```python
# integrations/google_meet.py

class GoogleMeetIntegration(IntegrationPlugin):
    """
    Google Meet 整合：
    - 即時路徑：Extension 推送 PCM + 說話者事件 → STT → RAG
    - 會後路徑：Meet REST API 下載錄影 / 官方 transcript 補全
    - Calendar：自動偵測即將開始的 Meet 會議，提前準備錄製
    """

    platform = "google_meet"

    @router.websocket("/ws/meet-audio")
    async def receive_audio_stream(
        self, ws: WebSocket,
        meeting_id: str = Query(...),
        token: str = Query(...)
    ):
        """接收 Chrome Extension 推送的 PCM 音訊與說話者事件"""
        await self._verify_token(token)
        await ws.accept()
        speaker_timeline = SpeakerTimeline()

        async for data in ws.iter_bytes():
            if isinstance(data, bytes):
                # PCM binary → VAD → STT pipeline，speaker 由 SpeakerTimeline 解析
                await self.audio_pipeline.push_chunk(
                    pcm=data,
                    meeting_id=meeting_id,
                    speaker_resolver=speaker_timeline.resolve
                )
            else:
                event = json.loads(data)
                await self._handle_extension_event(event, speaker_timeline, meeting_id)
                await ws.send_json({"type": "ack"})

    async def _handle_extension_event(
        self, event: dict,
        speaker_timeline: "SpeakerTimeline",
        meeting_id: str
    ):
        match event["type"]:
            case "speaker_change":
                speaker_timeline.record(
                    timestamp=event["timestamp"] / 1000,
                    speaker_name=event["speaker"],
                    participant_id=event.get("participant_id")
                )

            case "caption_segment":
                # CC 字幕精度最高，直接建立 segment，跳過 Whisper STT
                await self.rag_engine.ingest_segment(TranscriptSegment(
                    text=event["text"],
                    speaker_name=event["speaker"],
                    timestamp=datetime.fromtimestamp(event["timestamp"] / 1000),
                    source="google_meet_cc",
                    meeting_id=meeting_id
                ))

            case "participants_update":
                for p in event["participants"]:
                    await self.db.upsert_speaker_map(
                        platform="google_meet",
                        platform_user_id=p["participant_id"],
                        default_display_name=p["name"]
                    )

    # ── 說話者事件時間軸 ──────────────────────────────────

    class SpeakerTimeline:
        """將 STT 結果的 timestamp 對齊到 DOM 說話者切換事件"""

        def __init__(self):
            self.events: list[tuple[float, str]] = []

        def record(self, timestamp: float, speaker_name: str, **kwargs):
            self.events.append((timestamp, speaker_name))
            self.events.sort(key=lambda x: x[0])

        def resolve(self, segment_start: float, segment_end: float) -> str:
            if not self.events:
                return "Unknown"
            speaker = self.events[0][1]
            for ts, name in self.events:
                if ts <= segment_start:
                    speaker = name
                else:
                    break
            return speaker

    # ── 會後路徑：Meet REST API ───────────────────────────

    async def post_meeting_sync(self, space_id: str):
        """
        會議結束後，從 Meet REST API 拉取錄影 + 官方 transcript
        補全即時路徑可能遺漏的內容
        """
        client = MeetAPIClient(credentials=self._get_credentials())

        # 1. 嘗試取得官方 transcript（Workspace 企業版）
        try:
            transcript = await client.get_transcript(space_id)
            for entry in transcript.entries:
                await self.rag_engine.ingest_segment(TranscriptSegment(
                    text=entry.text,
                    speaker_name=entry.participant_name,
                    timestamp=entry.start_time,
                    source="google_meet_official_transcript",
                    meeting_id=self.active_meeting_id
                ))
            logger.info(f"官方 transcript 同步完成，{len(transcript.entries)} 筆")
        except PermissionError:
            # 非企業版 → fallback：下載錄影用 Whisper 轉錄
            recordings = await client.list_recordings(space_id)
            for rec in recordings:
                if rec.state == "ENDED":
                    video_url = await client.get_recording_download_url(rec.name)
                    await self.media_pipeline.process_remote_video(
                        url=video_url,
                        meeting_id=self.active_meeting_id,
                        source="google_meet_recording"
                    )


class MeetSpeakerStrategy:
    """
    說話者識別三層 fallback:
    1. CC 字幕 (最高精度，帶真實名稱)
    2. DOM speakerIndicator (~0.5s 延遲)
    3. pyannote diarization (不知道名字，需手動指派)
    """

    async def get_speaker(
        self,
        segment: AudioSegment,
        speaker_timeline: "SpeakerTimeline",
        cc_segment: Optional[dict] = None
    ) -> Speaker:

        # 優先級 1：CC 字幕（時間差 < 1 秒視為同一句）
        if cc_segment and abs(cc_segment["timestamp"] / 1000 - segment.start_time) < 1.0:
            return Speaker(
                display_name=cc_segment["speaker"],
                source="google_meet_cc",
                confidence=1.0,
                editable=True
            )

        # 優先級 2：DOM speakerIndicator
        dom_speaker = speaker_timeline.resolve(segment.start_time, segment.end_time)
        if dom_speaker != "Unknown":
            return Speaker(
                display_name=dom_speaker,
                source="google_meet_dom",
                confidence=0.85,
                editable=True
            )

        # 優先級 3：diarization fallback（與本地錄音相同流程）
        return Speaker(
            display_name=f"SPEAKER_{segment.diarize_label}",
            source="diarization",
            confidence=0.5,
            editable=True
        )
```

#### Meet REST API Client

```python
# integrations/meet_api_client.py

class MeetAPIClient:
    """
    Google Meet REST API v2 封裝
    Ref: https://developers.google.com/meet/api/reference/rest
    """
    BASE = "https://meet.googleapis.com/v2"
    SCOPES = [
        "https://www.googleapis.com/auth/meetings.space.readonly",
        "https://www.googleapis.com/auth/meetings.space.created",
        "https://www.googleapis.com/auth/drive.readonly",
    ]

    async def get_space(self, space_id: str) -> dict:
        """取得 Meet 空間資訊（名稱、參與者）"""
        return await self._get(f"/spaces/{space_id}")

    async def list_recordings(self, space_id: str) -> list:
        data = await self._get(f"/spaces/{space_id}/recordings")
        return data.get("recordings", [])

    async def get_recording_download_url(self, recording_name: str) -> str:
        """取得錄影 Google Drive download URL"""
        data = await self._get(f"/{recording_name}")
        return data["driveDestination"]["exportUri"]

    async def get_transcript(self, space_id: str) -> "MeetTranscript":
        """
        取得官方逐字稿（需 Workspace 企業版 + 授權）
        會自動分頁處理長 transcript
        """
        entries, page_token = [], None
        while True:
            params = {"pageToken": page_token} if page_token else {}
            data = await self._get(f"/spaces/{space_id}/transcripts", params=params)
            for t in data.get("transcripts", []):
                entries_data = await self._get(f"/{t['name']}/entries")
                for entry in entries_data.get("entries", []):
                    entries.append(TranscriptEntry(
                        text=entry["text"],
                        participant_name=entry["participant"]["displayName"],
                        start_time=parse_datetime(entry["startTime"]),
                        end_time=parse_datetime(entry["endTime"])
                    ))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return MeetTranscript(entries=entries)

    async def create_space(self) -> str:
        """建立新的 Meet 空間，返回會議連結"""
        data = await self._post("/spaces", body={})
        return data["meetingUri"]
```

#### Calendar 自動偵測

```python
# integrations/calendar_watcher.py

class GoogleCalendarWatcher:
    """
    透過 Google Calendar Push Notification 訂閱日曆異動，
    在 Meet 開始前自動建立 MeetingOS 會議記錄 + 提醒使用者啟動 Extension
    """

    async def setup_watch(self):
        """訂閱 Calendar Push Notification（有效期 7 天，需定期更新）"""
        await self.calendar_api.events().watch(
            calendarId="primary",
            body={
                "id": str(uuid4()),
                "type": "web_hook",
                "address": f"{settings.PUBLIC_URL}/webhook/calendar",
                "expiration": str(int((datetime.now() + timedelta(days=7)).timestamp() * 1000))
            }
        )

    @router.post("/webhook/calendar")
    async def on_calendar_push(self, request: Request):
        """Calendar 推送 → 查詢即將開始（5分鐘內）的 Meet 會議"""
        upcoming = await self._get_upcoming_meets(minutes_ahead=5)
        for event in upcoming:
            await self._prepare_meeting(event)

    async def _prepare_meeting(self, event: CalendarEvent):
        """提前建立 MeetingOS 會議記錄並通知使用者"""
        space_id = self._extract_space_id(event.hangout_link)
        if not space_id:
            return

        meeting = await self.db.get_or_create_meeting(
            title=event.summary,
            scheduled_at=event.start_time,
            platform="google_meet",
            meet_url=event.hangout_link,
            space_id=space_id,
            participants=[a.email for a in event.attendees]
        )

        # 推送通知到前端（WebSocket broadcast）
        await self.ws_manager.broadcast({
            "type": "meeting_reminder",
            "meeting_id": meeting.id,
            "title": event.summary,
            "meet_url": event.hangout_link,
            "starts_in_minutes": int(
                (event.start_time - datetime.now()).total_seconds() / 60
            ),
            "message": "請確認 MeetingOS Extension 已在 Chrome 中啟用"
        })

    def _extract_space_id(self, hangout_link: str) -> Optional[str]:
        """從 https://meet.google.com/xxx-yyyy-zzz 提取 space code"""
        match = re.search(r'meet\.google\.com/([a-z]+-[a-z]+-[a-z]+)', hangout_link)
        return match.group(1) if match else None

    async def _get_upcoming_meets(self, minutes_ahead: int) -> list[CalendarEvent]:
        now = datetime.utcnow()
        time_max = now + timedelta(minutes=minutes_ahead)
        events = await self.calendar_api.events().list(
            calendarId="primary",
            timeMin=now.isoformat() + "Z",
            timeMax=time_max.isoformat() + "Z",
            singleEvents=True,
            orderBy="startTime"
        )
        return [
            CalendarEvent.from_google(e)
            for e in events.get("items", [])
            if e.get("hangoutLink")
        ]
```

#### 整合設定 UI 展開器

```
┌─────────────── Google Meet 設定 ────────────────────────┐
│  Google 帳號:  [已登入: user@gmail.com ✓]               │
│  OAuth2 範圍:  ✓ meetings.space.readonly                 │
│               ✓ drive.readonly                           │
│               ✓ calendar.readonly                        │
│                                                          │
│  Extension 配對碼: [A3F9-K2P7]  [重新產生]              │
│  (在 Extension popup 中輸入此配對碼完成連線)             │
│                                                          │
│  Calendar 自動偵測: [● 開啟]  提前 [5▼] 分鐘提醒        │
│  會後錄影同步:      [● 開啟]  (需 Google Workspace)     │
│                                                          │
│  狀態: 🟢 Extension 已連線  ✓ Calendar 訂閱中            │
│                     [中斷連線]  [儲存]                   │
└─────────────────────────────────────────────────────────┘
```

#### 說話者識別比較

| 項目 | Discord | Google Meet |
|------|---------|-------------|
| 每人獨立音訊 | ✅ 原生支援 | ❌ 混合音訊（Extension tabCapture）|
| 說話者識別 | ✅ 帳號名直接取得 | ⚠️ 三層 fallback（CC > DOM > diarize）|
| 即時字幕 | ❌ | ✅ CC 開啟時最高精度 |
| 錄影存取 | ❌ | ✅ Workspace 方案可取得 |
| 官方 transcript | ❌ | ✅ Workspace 企業版 |
| 安裝門檻 | 低（Bot 邀請）| 中（需安裝 Chrome Extension）|
| DOM 維護成本 | 低 | 高（Meet 前端改版即失效，需 selector 熱更新機制）|

---

## 10. 專案目錄結構

```
c:\Users\user\Project\會議記錄\
│
├── backend/                          # Python FastAPI 後端
│   ├── main.py                       # FastAPI app 入口
│   ├── config.py                     # 環境設定 / .env 讀取
│   ├── dependencies.py               # DI container / ServiceFactory
│   │
│   ├── api/                          # API 路由層
│   │   ├── __init__.py
│   │   ├── meetings.py               # 會議 CRUD
│   │   ├── transcript.py             # 轉錄 API + WebSocket
│   │   ├── speakers.py               # 說話者管理
│   │   ├── ai.py                     # 摘要 + RAG API
│   │   ├── sessions.py               # ★ RAG Session 管理 API
│   │   ├── media.py                  # 媒體捕捉 API
│   │   ├── integrations.py           # 整合設定 API
│   │   ├── auth.py                   # 認證 API
│   │   └── export.py                 # 匯出 API
│   │
│   ├── core/                         # 核心業務邏輯
│   │   ├── __init__.py
│   │   ├── audio_pipeline.py         # 音訊處理 (VAD → STT → Diarize)
│   │   ├── speaker_identifier.py     # 說話者識別策略
│   │   ├── media_pipeline.py         # 螢幕/鏡頭捕捉
│   │   ├── encryption.py             # 多重加密引擎
│   │   ├── encrypted_vector_store.py  # ★ 加密向量庫包裝器
│   │   ├── key_manager.py            # 金鑰管理
│   │   ├── rag_engine.py             # ★ Conversational RAG 引擎
│   │   ├── session_manager.py        # ★ RAG Session CRUD
│   │   ├── summary_engine.py         # AI 摘要引擎
│   │   └── llm_client.py             # LLM 統一介面 (Ollama/OpenAI/Gemini)
│   │
│   ├── integrations/                 # 平台整合插件
│   │   ├── __init__.py
│   │   ├── base.py                   # IntegrationPlugin ABC
│   │   ├── discord_bot.py            # Discord Bot
│   │   ├── line_webhook.py           # LINE Webhook
│   │   ├── google_meet.py            # ★ Google Meet 整合 Plugin
│   │   ├── meet_api_client.py        # ★ Meet REST API v2 封裝
│   │   └── calendar_watcher.py       # ★ Google Calendar 會議偵測
│   │
│   ├── db/                           # 資料層
│   │   ├── __init__.py
│   │   ├── models.py                 # SQLAlchemy ORM models
│   │   ├── repositories.py           # Repository pattern
│   │   ├── sqlite_backend.py         # SQLCipher 實作
│   │   ├── postgres_backend.py       # PostgreSQL 實作
│   │   ├── vector_store.py           # ChromaDB 操作
│   │   └── migrations/               # Alembic migrations
│   │
│   ├── schemas/                      # Pydantic request/response schemas
│   │   ├── meeting.py
│   │   ├── transcript.py
│   │   ├── speaker.py
│   │   ├── ai.py
│   │   ├── session.py               # ★ Session 相關 schemas
│   │   └── media.py
│   │
│   ├── tests/                        # 測試
│   │   ├── test_encryption.py
│   │   ├── test_encrypted_vector.py  # ★ 向量庫加密測試
│   │   ├── test_audio_pipeline.py
│   │   ├── test_rag_engine.py
│   │   ├── test_conversational_rag.py # ★ 多輪對話測試
│   │   ├── test_session_manager.py   # ★ Session CRUD 測試
│   │   ├── test_speaker_id.py
│   │   ├── test_api_meetings.py
│   │   ├── test_discord_bot.py
│   │   ├── test_google_meet.py       # ★ Meet 整合 + 說話者識別測試
│   │   └── test_calendar_watcher.py  # ★ Calendar 偵測觸發測試
│   │
│   ├── requirements.txt
│   └── Dockerfile
│
├── frontend/                         # Next.js 前端
│   ├── app/
│   │   ├── layout.tsx                # Root layout
│   │   ├── page.tsx                  # Dashboard
│   │   ├── meetings/
│   │   │   ├── page.tsx              # 會議列表
│   │   │   └── [id]/
│   │   │       ├── page.tsx          # 會議詳情 / 回放
│   │   │       └── live/
│   │   │           └── page.tsx      # 即時記錄畫面
│   │   ├── chat/
│   │   │   └── page.tsx              # RAG 問答介面
│   │   └── settings/
│   │       ├── page.tsx              # 通用設定
│   │       └── integrations/
│   │           └── page.tsx          # 整合設定
│   │
│   ├── components/
│   │   ├── ui/                       # 基礎 UI 元件
│   │   ├── ControlCenter.tsx         # ★ 主控制中心 (統一操作入口)
│   │   ├── RecordingBar.tsx          # 錄製控制列 (開始/暫停/停止/狀態)
│   │   ├── TranscriptView.tsx        # 轉錄顯示 (含 speaker label 可編輯)
│   │   ├── SpeakerManager.tsx        # 說話者管理面板
│   │   ├── SourceSelector.tsx        # ★ F5a 鏡頭/畫面來源勾選器 (含即時縮圖)
│   │   ├── RegionSelector.tsx        # ★ F5b 錄製區域框選器 (拖曳矩形)
│   │   ├── CapturePreview.tsx        # ★ 錄製預覽畫面 (多格 grid)
│   │   ├── RAGChat.tsx               # RAG 聊天側邊欄 (含追問建議按鈕)
│   │   ├── SessionList.tsx           # ★ Session 列表側邊欄 (切換/釘選)
│   │   ├── SessionActions.tsx        # ★ Session 操作 (重命名/刪除/匯出)
│   │   ├── SummaryView.tsx           # 摘要顯示
│   │   ├── IntegrationStatus.tsx     # 平台連線狀態列
│   │   └── TimelineSync.tsx          # 時間軸同步播放器
│   │
│   ├── lib/
│   │   ├── api.ts                    # API client
│   │   ├── websocket.ts             # WebSocket manager
│   │   └── encryption.ts            # 前端加密 (unlock flow)
│   │
│   ├── styles/
│   │   └── globals.css
│   │
│   ├── package.json
│   └── next.config.js
│
├── electron/                         # Electron 桌面殼層
│   ├── main.js                       # Main process
│   ├── preload.js                    # Preload script
│   └── package.json
│
├── docker-compose.yml                # 容器化部署 (LAN/Cloud)
├── docker-compose.cloud.yml          # Cloud 模式額外服務
├── .env.example                      # 環境變數範本
├── .env                              # 本地環境設定
└── README.md
```

---

## 11. 開發階段規劃

### Phase 1 — Core Infrastructure （預估 2-3 週）

| # | 任務 | 產出 |
|---|------|------|
| 1.1 | FastAPI 骨架 + 設定系統 + ServiceFactory | 可切換部署模式的後端框架 |
| 1.2 | 多重加密模組 (encryption.py + key_manager.py) | 完整的三層加密 + 金鑰管理 |
| 1.3 | 向量庫加密包裝器 (encrypted_vector_store.py) | ChromaDB document 加密 + 解密查詢 |
| 1.4 | 資料庫模組 (SQLCipher + PostgreSQL 雙後端) | ORM models + migrations（含 CHAT_SESSIONS/CHAT_MESSAGES 表） |
| 1.5 | 認證模組 (本地密碼 / JWT / OAuth2) | 三種模式的認證流程 |
| 1.6 | 加密往返測試 + DB 操作測試 + 向量庫加密測試 | test_encryption.py, test_db.py, test_encrypted_vector.py |

### Phase 2 — Audio & Live Transcript （預估 2-3 週）

| # | 任務 | 產出 |
|---|------|------|
| 2.1 | Audio Pipeline (VAD → STT → 文字) | 本地麥克風即時轉錄 |
| 2.2 | Speaker Identification (pyannote + 手動指派) | 說話者識別 + 可編輯 |
| 2.3 | WebSocket 即時推送 | 前端收到即時轉錄串流 |
| 2.4 | Next.js 前端: Live View + Archive | 基本 UI |
| 2.5 | 測試: 錄一段假會議，驗證轉錄精準度 | test_audio_pipeline.py |

### Phase 3 — AI + Conversational RAG + Discord （預估 4-5 週）

| # | 任務 | 產出 |
|---|------|------|
| 3.1 | Ollama LLM 整合 (統一介面) | llm_client.py |
| 3.2 | Conversational RAG Engine (即時匯入 + contextual rewrite + 多輪查詢) | rag_engine.py |
| 3.3 | Session Manager (CRUD + 加密持久化 + 過期清理) | session_manager.py |
| 3.4 | 追問建議生成 + Session 自動命名 | rag_engine.py 內建 |
| 3.5 | AI 摘要引擎 (即時 + 全文) | summary_engine.py |
| 3.6 | RAG 問答 UI + Session 管理介面 (列表/切換/重命名/刪除/匯出) | chat/page.tsx, SessionList.tsx |
| 3.7 | **Discord Bot** (語音錄音 + 帳號名稱 + `/m` 指令含 session) | discord_bot.py |
| 3.8 | 測試: 多輪對話正確性 + Session CRUD + Discord 完整流程 | test_conversational_rag.py, test_session_manager.py, test_discord_bot.py |

### Phase 4 — Media & More Integrations （預估 3-4 週）

| # | 任務 | 產出 |
|---|------|------|
| 4.1 | 螢幕/攝影機捕捉 + OCR | media_pipeline.py |
| 4.2 | 時間軸同步播放器 | TimelineSync.tsx |
| 4.3 | LINE Webhook 整合 | line_webhook.py |
| 4.4 | **Google Meet 整合** | |
| 4.4.1 |  Chrome Extension (meet-companion) 開發 | background.js + content.js |
| 4.4.2 |  Backend Plugin (GoogleMeetIntegration + SpeakerTimeline) | google_meet.py |
| 4.4.3 |  Meet REST API Client + 會後錄影同步 | meet_api_client.py |
| 4.4.4 |  Calendar Push Notification 訂閱 + 會議偵測 | calendar_watcher.py |
| 4.4.5 |  Extension 配對流程 + UI 設定面板 | IntegrationStatus.tsx |
| 4.4.6 |  測試:說話者三層 fallback + Calendar 觸發 + 會後同步 | test_google_meet.py, test_calendar_watcher.py |
| 4.5 | 匯出功能 (PDF / Markdown / JSON) | export.py |

### Phase 5 — Polish & Deploy （預估 1-2 週）

| # | 任務 | 產出 |
|---|------|------|
| 5.1 | Electron 打包 (Windows/Mac) | 桌面安裝程式 |
| 5.2 | Docker Compose (LAN + Cloud) | 容器化部署腳本 |
| 5.3 | 前端 UI 打磨 (動畫/深色模式/RWD) | 最終 UI |
| 5.4 | 安全審計 (無明文洩漏) | 安全報告 |
| 5.5 | 文件撰寫 | README + API docs |

---

## 12. 驗證計劃

### 12.1 自動化測試

```bash
# 加密模組：加密 → 解密往返測試
pytest backend/tests/test_encryption.py -v

# 向量庫加密：document 加密/解密 + 查詢解密正確性
pytest backend/tests/test_encrypted_vector.py -v

# 音訊管線：測試 VAD + STT 精準度
pytest backend/tests/test_audio_pipeline.py -v

# RAG 引擎：測試即時匯入 + 查詢正確性
pytest backend/tests/test_rag_engine.py -v

# Conversational RAG：多輪對話 contextual rewrite 正確性
pytest backend/tests/test_conversational_rag.py -v

# Session 管理：CRUD + 過期清理 + 加密持久化
pytest backend/tests/test_session_manager.py -v

# 說話者識別：測試修改/合併/拆分
pytest backend/tests/test_speaker_id.py -v

# API 整合測試
pytest backend/tests/test_api_meetings.py -v

# Discord Bot 模擬測試
pytest backend/tests/test_discord_bot.py -v

# Google Meet 整合：SpeakerTimeline 對齊 + CC 字幕呪先級 + 會後同步
pytest backend/tests/test_google_meet.py -v

# Calendar 偵測：Push Notification 觸發 + space_id 解析
pytest backend/tests/test_calendar_watcher.py -v
```

### 12.2 端對端測試

| 測試場景 | 步驟 | 預期結果 |
|----------|------|----------|
| 本地會議 | 用麥克風說話 3 分鐘 | 即時顯示轉錄，speaker label 可修改 |
| Discord 會議 | Bot 進語音頻道，2 人對話 | 帳號名稱自動標記，轉錄正確 |
| 即時 RAG | 會議中途提問「剛剛誰提到了什麼？」 | 搜尋到 90 秒內的內容並正確回答 |
| **多輪 RAG** | Q1:「誰提到預算」→ Q2:「他說多少」 | Q2 正確解析「他」= Q1 提到的人 |
| **Session 持久化** | 問答 3 輪 → 關閉 app → 重新開啟 | 歷史完整保留，可繼續追問 |
| **Session 管理** | 建立 → 命名 → 釘選 → 刪除 | CRUD 全部正常，刪除後歷史清除 |
| **自動追問建議** | 任意提問 | 回答後附帶 2-3 個相關追問建議 |
| **跨平台 Session** | Discord `/m ask` 多次提問 | 同一會議內 session 共享上下文 |
| **LINE 中文指令** | 傳 `問 誰提到預算` 到 LINE Bot | 正確辨識為 RAG 查詢、返回帶來源的回答 |
| 全文摘要 | 結束會議 → 生成摘要 | 結構化報告含重點/決議/行動項目 |
| 螢幕捕捉 | 選擇投影片視窗 → 開始截圖 | OCR 文字進入 RAG 可被查詢 |
| 加密安全 | 用 hex editor 開 SQLite 檔案 | 全部密文，無任何可讀內容 |
| 模式切換 | .env 改 DEPLOY_MODE=lan | 伺服器啟動，其他設備可連入 |
| **Graceful 關閉** | 錄製中 Ctrl+C 關閉 → 重啟 | buffer 已 flush、會議標記 interrupted、啟動自動復原 |
| **Rate Limiting** | 連續快速發送 50 次 /rag/query | 第 31 次收到 429 Too Many Requests |

### 12.3 安全審計清單

- [ ] 資料庫檔案 binary inspection → 無明文
- [ ] **ChromaDB persist 目錄 inspection** → document 欄位為密文、metadata 不含 speaker_name
- [ ] 記憶體 dump → 金鑰僅在使用時存在
- [ ] /tmp 目錄 → 無暫存明文檔案
- [ ] API response → 不洩漏加密金鑰或內部結構
- [ ] **Log 檔案 → 驗證 PIISanitizer 運作**：grep transcript/question/answer 關鍵字 → 應為 `[REDACTED]`
- [ ] **Session 歷史加密** → CHAT_MESSAGES 的 content_encrypted 欄位為密文
- [ ] SQLCipher PRAGMA key 使用 parameterized query → 驗證無 f-string 拼接
- [ ] **Google Meet Extension 配對 token** → WebSocket 連線需帶有效 token，拒絕未授權的 Extension
- [ ] **Meet 音訊 WS 金鑰驗證** → `/ws/meet-audio` 連線不帶 token 時必須回傳 401 並斷開
- [ ] **selectors.json 熱更新** → Meet DOM selector 變更後，可透過 API 推送新設定到 Extension，不需重新發布

---

## 13. 系統效能限制、硬體需求與已知風險

> **本章目的**：前述章節描述「系統做什麼」，本章說明「系統跑得動嗎」。
> 這裡定義硬體分級、VRAM 預算、吞吐量上限、RAG 品質目標，以及目前已知但尚無完美解的工程風險。

### 13.1 分級硬體需求

架構書迴避了一個本質問題：**本地優先 + 即時性 + 多模型並跑**三件事在中低端設備上無法同時滿足。以下分層明確定義各硬體等級的能力邊界：

| 等級 | GPU | VRAM | RAM | 支援模式 | 限制 |
|------|-----|------|-----|----------|------|
| **Tier 0 — CPU Only** | 無 / 內顯 | — | ≥ 16 GB | 純錄音 + 雲端 STT API | 無法本地跑 Whisper / LLM / embedding，**所有 AI 管線必須 offload 到雲端或 LAN 伺服器** |
| **Tier 1 — 入門** | GTX 1660 / RTX 3060 | 6 GB | ≥ 16 GB | 本地 Whisper (small) + 雲端 LLM | Whisper 限 `small` 模型、embedding 排隊跑、**不支援本地 LLM**、RAG 延遲 > 120 秒 |
| **Tier 2 — 標準** | RTX 3060 12GB / RTX 4060 Ti | 8-12 GB | ≥ 32 GB | 本地 Whisper (medium) + 本地 LLM (7B Q4) | 需 VRAM 分時複用（見 13.2），同時跑 Whisper + LLM 有 OOM 風險，**建議不超過 2 人同時發話** |
| **Tier 3 — 推薦** | RTX 4070 Ti / RTX 4080 | 12-16 GB | ≥ 32 GB | 全本地管線穩定運行 | Whisper `large-v3` + 7B LLM + embedding 可同時跑，4 人以內安全 |
| **Tier 4 — 理想** | RTX 4090 / A6000 | 24 GB+ | ≥ 64 GB | 全功能 + 多人並發 | 支援 13B LLM、6+ 人並發 STT、RAG 延遲 < 60 秒 |

> **⚠️ 重點**：架構書中描述的「< 90 秒 RAG 延遲」隱含假設為 **Tier 3 以上**設備。Tier 1/2 裝置上此目標不可達。

#### 部署模式與硬體的關係

```
Tier 0 ──→ 只能用 Cloud / LAN 模式（AI 跑在伺服器端）
Tier 1 ──→ Standalone 可用但功能受限（Whisper small + 外部 LLM API）
Tier 2 ──→ Standalone 可用但需排隊（VRAM mutex，見下方）
Tier 3 ──→ Standalone 推薦配置
Tier 4 ──→ 可同時當 LAN 伺服器服務多台客戶端
```

### 13.2 VRAM 預算模型

多模型並行是 OOM 的根本原因。以下是各模型的 VRAM 佔用（**實測值來自 RTX 4050 Laptop 6GB，見 experiments/results/**）：

| 模型 | 精度 | VRAM 佔用 | 實測值 | 常駐？ | 說明 |
|------|------|-----------|--------|--------|------|
| faster-whisper `tiny` | float16 | ~0.2 GB | **207 MB** ✅ | ✅ 錄音期間常駐 | 品質差，僅 fallback 用 |
| faster-whisper `small` | float16 | ~0.6 GB | **607 MB** ✅ | ✅ 錄音期間常駐 | 足夠中文，WER 約 15-20% |
| faster-whisper `medium` | float16 | ~2.0 GB | **1,931 MB** ✅ | ✅ 錄音期間常駐 | WER 約 10-15% |
| faster-whisper `large-v3` | float16 | ~4.0 GB | **3,907 MB** ✅ | ✅ 錄音期間常駐 | WER 約 5-10%，推薦 |
| pyannote/speaker-diarization-3.1 | float32 | ~0.8 GB | 待測 | ✅ 本地模式常駐 | Discord 模式不需要 |
| nomic-embed-text (ONNX) | float16 | ~0.3 GB | 待測 | ⚡ 每 30-60s 觸發 | embedding 生成 |
| Ollama Llama 3 8B Q4_K_M | int4 | ~5.0 GB | 待測 | ⚡ 查詢/摘要時載入 | 本地 LLM |
| Ollama Qwen2 7B Q4_K_M | int4 | ~4.5 GB | 待測 | ⚡ 查詢/摘要時載入 | 中文較優 |
| CUDA runtime + overhead | — | ~1.0 GB | **~1,050 MB** ✅ | ✅ 永久 | 含 driver + 其他行程佔用 |

#### 場景 VRAM 計算

```
場景 A：本地會議，2 人，Tier 2 (8 GB VRAM)  [已根據實測修正]
  Whisper medium (2.0) + pyannote (0.8) + overhead (1.0) = 3.8 GB 常駐
  → 剩餘 4.2 GB → embedding 可跑 (0.3)，LLM 需 offload 或用 API
  → ⚠️ 嘗試本地 LLM (5.0 GB) → 3.8 + 5.0 = 8.8 GB → 直接 OOM
  → ✅ 改用 small (0.6) → 0.6 + 0.8 + 1.0 = 2.4 GB → 剩 5.6 GB 可裝 LLM

場景 B：Discord 4 人，Tier 3 (16 GB VRAM)  [已根據實測修正]
  Whisper large-v3 (4.0) + overhead (1.0) = 5.0 GB 常駐
  (Discord 模式不需 pyannote)
  → 4 路 STT 並發：須用信號量限制同時跑 2 路，其餘排隊
  → embedding (0.3) + LLM (5.0) = 5.3 GB on-demand
  → 合計峰值 5.0 + 5.3 = 10.3 GB → 安全（16 GB 仍有餘裕）

場景 C：全功能 demo，Tier 4 (24 GB VRAM)  [已根據實測修正]
  Whisper large-v3 (4.0) + pyannote (0.8) + embedding (0.3) 
  + LLM 13B Q4 (8.0) + overhead (1.0) = 14.1 GB
  → 餘裕充足，可同時跑所有管線

場景 D：RTX 4050 Laptop (6 GB VRAM — 實測)  [新增]
  系統閒置佔用 ~1.05 GB
  Whisper small (0.6) → 總佔用 1.65 GB → ✅ 安全，剩 4.5 GB
  Whisper medium (2.0) → 總佔用 3.0 GB → ⚠️ 可跑，但無法同時載 LLM
  Whisper large-v3 (4.0) → 總佔用 5.0 GB → ⚠️ 能載入，剩 1.1 GB
  small + LLM 7B Q4 (5.0) → 0.6 + 5.0 + 1.0 = 6.6 GB → ❌ OOM
  → 結論：6 GB 設備上 Whisper small + 雲端 LLM API 是唯一穩定配置
```

#### VRAM Scheduler（分時複用機制）

Tier 2/3 裝置上需要強制排隊，防止 OOM：

```python
class VRAMScheduler:
    """
    GPU 顯存分時排程器
    確保 Whisper（常駐）和 LLM/embedding（按需）不同時佔滿顯存
    """
    
    def __init__(self, total_vram_gb: float):
        self.total = total_vram_gb
        self.reserved = 0.0  # 常駐模型佔用
        self.lock = asyncio.Semaphore(1)  # 一次只允許一個 on-demand 任務
        self.model_registry: dict[str, float] = {}
    
    async def acquire(self, model_name: str, vram_gb: float) -> bool:
        """嘗試取得 VRAM 配額，不足時排隊等待"""
        async with self.lock:
            available = self.total - self.reserved - 0.5  # 保留 0.5GB 安全餘量
            if vram_gb > available:
                logger.warning(
                    f"VRAM 不足：{model_name} 需要 {vram_gb:.1f}GB，"
                    f"可用 {available:.1f}GB → 降級到 API 模式"
                )
                return False
            self.model_registry[model_name] = vram_gb
            self.reserved += vram_gb
            return True
    
    async def release(self, model_name: str):
        """釋放 VRAM 配額"""
        if model_name in self.model_registry:
            self.reserved -= self.model_registry.pop(model_name)
    
    def get_recommended_whisper_model(self) -> str:
        """根據總 VRAM 自動選擇 Whisper 模型大小"""
        if self.total >= 16:
            return "large-v3"
        elif self.total >= 10:
            return "medium"
        elif self.total >= 6:
            return "small"
        else:
            return "tiny"  # CPU fallback
```

### 13.3 RAG 品質目標（擊中率）

架構書定義了大量功能，但從未定義最關鍵的指標 — **RAG 查詢的擊中率**。沒有這個指標，系統做得再精美也可能「查不到東西」。

#### KPI 定義

| 指標 | 定義 | 目標值 | 量測方法 |
|------|------|--------|----------|
| **Hit Rate@5** | 查詢返回 top-5 chunks 中至少包含正確答案的比率 | ≥ 85% | 人工標註 50 組 QA pair |
| **MRR (Mean Reciprocal Rank)** | 正確 chunk 在返回結果中的平均排名倒數 | ≥ 0.70 | 同上 |
| **端到端正確率** | LLM 根據 RAG 結果生成的答案是否正確 | ≥ 75% | 人工評判 |
| **召回即時性** | 一句話從「說出口」到「可被 RAG 查到」的延遲 | < 90s (Tier 3+) | 自動化 benchmark |
| **跨會議召回** | 查詢 3 場歷史會議時擊中至少其中正確的那場 | ≥ 90% | 跨 meeting_id 查詢 |

#### 影響擊中率的已知風險

| 風險源 | 具體問題 | 對策 |
|--------|----------|------|
| **STT 錯字** | Whisper 轉錄錯字率 5-20%，導致 embedding 偏移，查詢找不到 | ① 使用 char-level ngram embedding 容忍錯字 ② 建立常見錯字→正確詞的映射表 ③ 查詢時同時搜原文和正規化文本 |
| **Chunk 切割斷句** | semantic chunker 在句子中段切斷，導致語意不完整 | ① 50% overlap sliding window ② 以 speaker turn 切分而非純字數 |
| **語言混用** | 中英夾雜（台灣常見），embedding 模型對混合語言表現差 | ① 選用多語言 embedding 模型 ② 查詢前做語言偵測 + 翻譯 align |
| **專業術語** | 領域詞彙（如「KPI」「OKR」「sprint」）Whisper 常轉錯 | ① Whisper `initial_prompt` 注入領域詞彙表 ② RAG 查詢自動做 fuzzy match |

#### 基準測試流程

```
1. 收集 5 場真實會議錄音（每場 30-60 分鐘）
2. 人工轉錄 ground truth（各 100 segment）
3. 設計 50 組 QA pair（覆蓋：人名、數字、時間、決議、多人對話交叉引用）
4. 用 Whisper 轉錄 → chunk → embedding → ChromaDB
5. 對 50 組 QA 逐一查詢，紀錄 Hit Rate@5 和 MRR
6. 標註失敗 case → 分類原因 → 迭代改進
```

### 13.4 faster-whisper 穩定性與品質問題

#### 已知問題（實測）

| 問題 | 現象 | 發生率 | 影響 |
|------|------|--------|------|
| **突然卡死** | 推論卡在某一 chunk 不返回，整條管線阻塞 | 偶發（1-2 次/小時） | 後續所有音訊堆積，最終 OOM |
| **幻覺重複** | 輸出瘋狂重複某一句話或某個詞 | 偶發 | 污染 RAG index |
| **靜音幻覺** | 輸入接近靜音時仍輸出大量文字 | 常見 | 大量垃圾進入 transcript |
| **中文語碼切換** | 中英夾雜時隨機切換到純英文或純日文模式 | 常見 | 嚴重影響可讀性 |
| **VRAM 洩漏** | 長時間運行後 VRAM 逐漸增長不釋放 | 罕見（60 分鐘+） | 累計到 OOM |

#### 6.5.1 已覆蓋 vs 未覆蓋

```
已有機制（6.5.1 RetryPolicy + 6.5.2 CircuitBreaker）：
  ✅ Whisper 進程崩潰 → 自動重啟 (retry)
  ✅ 連續崩潰 → 暫停呼叫 (circuit breaker)
  
未覆蓋的「品質爛掉但沒崩潰」場景：
  ❌ 卡死（hang）→ 沒有超時機制強制殺掉
  ❌ 幻覺重複 → 輸出了但內容是垃圾
  ❌ 靜音幻覺 → VAD 已過但 Whisper 仍產出
  ❌ VRAM 洩漏 → 緩慢劣化，無法用 circuit breaker 偵測
```

#### 新增：STT 品質守門員

```python
class STTQualityGuard:
    """
    Whisper 輸出品質即時偵測器
    處理「沒崩潰但品質爛掉」的情況
    """
    
    # ── 超時保護 ──
    STT_TIMEOUT_SECONDS = 15  # 單次推論最長 15 秒，超過強制殺
    
    # ── 幻覺偵測 ──
    MAX_REPEAT_RATIO = 0.5     # 輸出中重複 n-gram 超過 50% 判定為幻覺
    MAX_OUTPUT_RATIO = 10.0    # 輸出字數 / 輸入秒數 > 10 判定為幻覺
    MIN_INPUT_ENERGY = 0.001   # 輸入音訊能量低於此值視為靜音
    
    async def transcribe_with_guard(
        self, 
        audio_chunk: np.ndarray,
        model: WhisperModel
    ) -> Optional[str]:
        """帶品質保護的轉錄"""
        
        # 1. 靜音檢查（VAD 之後的二次確認）
        energy = np.sqrt(np.mean(audio_chunk ** 2))
        if energy < self.MIN_INPUT_ENERGY:
            return None  # 直接跳過，不送 Whisper
        
        # 2. 超時保護
        try:
            result = await asyncio.wait_for(
                self._run_whisper(model, audio_chunk),
                timeout=self.STT_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            logger.error("Whisper 推論超時 (>15s)，強制跳過此 chunk")
            self._record_incident("timeout")
            await self._maybe_restart_model(model)
            return None
        
        # 3. 幻覺偵測
        if self._is_hallucination(result, audio_chunk):
            logger.warning(f"偵測到 Whisper 幻覺輸出，丟棄: {result[:50]}...")
            self._record_incident("hallucination")
            return None
        
        return result
    
    def _is_hallucination(self, text: str, audio: np.ndarray) -> bool:
        """偵測重複文字幻覺和靜音幻覺"""
        if not text or len(text) < 5:
            return False
        
        # 重複 n-gram 偵測
        words = list(text)
        bigrams = [f"{words[i]}{words[i+1]}" for i in range(len(words)-1)]
        if bigrams:
            most_common_count = max(bigrams.count(bg) for bg in set(bigrams))
            if most_common_count / len(bigrams) > self.MAX_REPEAT_RATIO:
                return True
        
        # 輸出量 vs 輸入時長比對
        audio_seconds = len(audio) / 16000
        chars_per_second = len(text) / max(audio_seconds, 0.1)
        if chars_per_second > self.MAX_OUTPUT_RATIO:
            return True
        
        return False
    
    def _record_incident(self, incident_type: str):
        """紀錄品質事件，累積到閾值觸發模型重啟"""
        self.incidents.append({
            "type": incident_type,
            "timestamp": time.time()
        })
        # 5 分鐘內 3 次以上 → 觸發模型重載
        recent = [i for i in self.incidents 
                  if time.time() - i["timestamp"] < 300]
        if len(recent) >= 3:
            logger.error(f"5 分鐘內 {len(recent)} 次品質事件，排程模型重載")
            asyncio.create_task(self._reload_model())
    
    async def _maybe_restart_model(self, model):
        """超時後嘗試重載模型以清除 VRAM 洩漏"""
        # 偵測 VRAM 使用量
        vram_used = torch.cuda.memory_allocated() / 1024**3
        vram_total = torch.cuda.get_device_properties(0).total_mem / 1024**3
        usage_ratio = vram_used / vram_total
        
        if usage_ratio > 0.90:
            logger.warning(f"VRAM 使用率 {usage_ratio:.0%}，強制重載模型")
            del model
            torch.cuda.empty_cache()
            gc.collect()
            # 重新載入（由上層 AudioPipeline 處理）
```

#### AI 補正器的困境（誠實承認）

> **推測性方案**：用小型 LLM（如 Qwen2-1.5B）對 Whisper 輸出做後處理修正 —— 然而：
>
> 1. 小模型**領悟不了語境**：「我們的 OKR 要對齊 North Star Metric」這種句子，1.5B 模型無法判斷是否正確
> 2. **額外 VRAM 佔用**：1.5B Q4 仍需 ~1.2 GB，在 Tier 2 設備上已經無餘裕
> 3. **延遲增加**：每個 chunk 多加一次二階推論，即時性進一步惡化
> 4. **錯上加錯風險**：如果 Whisper 輸出的錯誤恰好「看起來合理」，小模型會保留錯誤並強化它
>
> **結論**：目前沒有好解。建議策略為：
> - **短期**：用規則式修正（常見錯字表、專有名詞強制替換）+ 品質守門員丟棄垃圾 chunk
> - **中期**：等待 faster-whisper 社群修復幻覺問題（主要是 CTranslate2 的 beam search 實作）
> - **長期**：評估 Whisper V4 或 Google Chirp 等次世代 STT 模型的本地部署可行性

### 13.5 多人並發 STT 吞吐量分析

#### Discord N 人同時發話場景

Discord Bot 模式下，每位用戶有獨立音訊流，N 人同時說話 = N 條 STT 並發。

```
並發模型：
  Buffer 累積 → 每 2-3 秒送出 1 個 chunk → Whisper 推論

Whisper 推論耗時（實測估計值，RTX 4070 Ti, large-v3）：
  3 秒音訊 → 推論約 0.8-1.2 秒

理論上限：
  1 個 Whisper 實例，推論 1 秒/chunk
  → 每秒可處理 ~1 chunk
  → 每 3 秒可處理 ~3 chunks
  → 最多 3 人同時講話不掉 chunk

實際安全邊界（含排隊 + jitter）：
  2 人 → 穩定
  3 人 → 偶爾延遲堆積
  4 人 → 開始丟 chunk 或延遲失控
  6 人 → 必須使用 small 模型或分批排隊
```

#### 並發控制策略

```python
class ConcurrentSTTManager:
    """
    多人同時發話時的 STT 排程器
    防止 N 條音訊同時搶 GPU
    """
    
    def __init__(self, max_concurrent: int = 2):
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self.active_count = 0
        self.dropped_chunks = 0
    
    async def submit(self, user_id: str, audio_chunk: bytes, 
                     priority: int = 0) -> Optional[str]:
        """
        提交 STT 請求
        priority: 0=正常, -1=高優先(目前說話者), 1=低優先(已靜音)
        """
        # 佇列超過上限 → 丟棄最舊的低優先 chunk
        if self.queue.qsize() > 10:
            self.dropped_chunks += 1
            logger.warning(
                f"STT 佇列溢出 (size={self.queue.qsize()})，"
                f"丟棄 user={user_id} 的 chunk "
                f"(累計丟棄: {self.dropped_chunks})"
            )
            return None
        
        async with self.semaphore:
            self.active_count += 1
            try:
                return await self.stt_engine.transcribe(audio_chunk)
            finally:
                self.active_count -= 1
    
    def get_stats(self) -> dict:
        return {
            "active_stt_tasks": self.active_count,
            "queue_depth": self.queue.qsize(),
            "total_dropped": self.dropped_chunks
        }
```

#### 各 Tier 的並發上限建議

| Tier | Whisper 模型 | 推薦最大並發人數 | 超過時行為 |
|------|-------------|-----------------|-----------|
| Tier 1 (6 GB) | small | 1 人（無並發） | 排隊，延遲 > 5 秒 |
| Tier 2 (8-12 GB) | medium | 2 人 | 第 3 人開始排隊 |
| Tier 3 (12-16 GB) | large-v3 | 3-4 人 | 第 5 人開始丟 chunk |
| Tier 4 (24 GB+) | large-v3 | 6 人 | 第 7 人開始排隊 |

#### 實測結果（RTX 4050 Laptop 6GB, whisper-small, 每組 60 秒）

| 並發人數 | 提交 chunks | 丟棄率 | 推論 mean | 推論 p95 | 等待 mean | 等待 max | VRAM peak |
|---------|-----------|--------|----------|---------|----------|---------|----------|
| 1 人 | 177 | **0%** | 32 ms | 22 ms | 0 ms | 0 ms | 1,605 MB |
| 2 人 | 366 | **0%** | 19 ms | 19 ms | 5 ms | 507 ms | 1,770 MB |
| 3 人 | 548 | **0%** | 17 ms | 17 ms | 7 ms | 465 ms | 1,690 MB |
| 4 人 | 713 | **0%** | 18 ms | 17 ms | 16 ms | 871 ms | 1,742 MB |

> **⚠️ 重要限制**：上述推論延遲偏低（mean 17-32ms），因為合成正弦波音訊觸發 VAD filter 直接跳過完整解碼。
> 真實語音的推論延遲約 160-500ms（見實驗 1 Phase A），屆時 4 人並發的等待時間將大幅上升。
> 等待時間的**趨勢**仍具參考價值：1→4 人時 wait mean 從 0→16ms 線性增長，max 從 0→871ms。

### 13.6 本質矛盾 — 不可能三角

```
          本地優先 (Local-First)
             /\
            /  \
           /    \
          / 選二  \
         /________\
  即時性            多模型並跑
(Real-Time)     (Multi-Model)
```

**三種取捨路徑：**

| 路徑 | 犧牲項 | 具體做法 | 適用場景 |
|------|--------|---------|---------|
| **A: 本地+即時** | 犧牲模型大小 | Whisper small + 不跑本地 LLM，RAG/摘要用雲端 API | Tier 1/2 用戶 |
| **B: 本地+多模型** | 犧牲即時性 | Whisper large + LLM 本地跑，但 VRAM 分時複用，RAG 延遲 > 3 分鐘 | 重隱私需求 |
| **C: 即時+多模型** | 犧牲本地 | 全部 offload 到 LAN/Cloud 伺服器 | 企業/教室環境，有可控的伺服器 |

#### 自動模式選擇器

系統啟動時應根據偵測到的硬體自動選擇路徑，而非讓使用者自己判斷：

```python
class PerformanceProfiler:
    """
    啟動時偵測硬體能力，自動決定運行模式
    """
    
    @staticmethod
    async def detect_and_configure() -> "SystemProfile":
        gpu = torch.cuda.get_device_properties(0) if torch.cuda.is_available() else None
        ram_gb = psutil.virtual_memory().total / (1024 ** 3)
        
        if gpu is None or gpu.total_mem < 4 * 1024**3:
            # Tier 0: CPU only
            return SystemProfile(
                tier=0,
                whisper_model=None,  # 必須用雲端 STT
                llm_mode="cloud_api",
                embedding_mode="cpu",  # nomic-embed CPU 仍可跑
                max_concurrent_stt=0,
                rag_target_latency_sec=None,  # 取決於 API 延遲
                warnings=["無 GPU：STT 和 LLM 必須使用雲端 API"]
            )
        
        vram_gb = gpu.total_mem / (1024 ** 3)
        
        if vram_gb < 8:
            # Tier 1
            return SystemProfile(
                tier=1,
                whisper_model="small",
                llm_mode="cloud_api",
                embedding_mode="gpu_shared",
                max_concurrent_stt=1,
                rag_target_latency_sec=120,
                warnings=[
                    f"VRAM {vram_gb:.0f}GB：Whisper 限 small 模型",
                    "LLM 必須使用雲端 API (OpenAI/Gemini)",
                    "不建議超過 2 人同時發話"
                ]
            )
        
        elif vram_gb < 14:
            # Tier 2
            return SystemProfile(
                tier=2,
                whisper_model="medium",
                llm_mode="local_exclusive",  # VRAM mutex
                embedding_mode="gpu_shared",
                max_concurrent_stt=2,
                rag_target_latency_sec=90,
                warnings=[
                    f"VRAM {vram_gb:.0f}GB：LLM 與 Whisper 需分時運行",
                    "摘要生成時 STT 將暫時降速"
                ]
            )
        
        elif vram_gb < 20:
            # Tier 3
            return SystemProfile(
                tier=3,
                whisper_model="large-v3",
                llm_mode="local_concurrent",
                embedding_mode="gpu",
                max_concurrent_stt=3,
                rag_target_latency_sec=60,
                warnings=[]
            )
        
        else:
            # Tier 4
            return SystemProfile(
                tier=4,
                whisper_model="large-v3",
                llm_mode="local_concurrent",
                embedding_mode="gpu",
                max_concurrent_stt=6,
                rag_target_latency_sec=30,
                warnings=[]
            )
```

### 13.7 必須執行的實驗

下列實驗在進入 Phase 2 開發前**必須完成**，否則架構假設無法驗證，後續開發可能全部白做。

#### 實驗 1：VRAM 壓力測試

| 項目 | 內容 |
|------|------|
| **目標** | 找出 Whisper + embedding + LLM 同時運行的 VRAM 崩潰點 |
| **方法** | 在目標硬體上同時啟動：(a) Whisper 持續轉錄 (b) 每 30 秒跑一次 embedding (c) 觸發一次 LLM 推論 |
| **量測** | `nvidia-smi` 每秒記錄 VRAM 使用量，持續 30 分鐘 |
| **預測** | 8 GB VRAM 設備上，Whisper medium + LLM 7B Q4 同時跑會觸發 OOM（~分鐘 5-10） |
| **成功標準** | 找出各 Tier 的安全配置，且 30 分鐘不 OOM |
| **硬體** | 至少在 RTX 3060 12GB 和 RTX 4070 Ti 上各跑一次 |

#### 實驗 2：多人並發 STT

| 項目 | 內容 |
|------|------|
| **目標** | 找出 N 人同時說話的崩潰點 |
| **方法** | 模擬 2/4/6 人同時發送音訊 chunk 給 Whisper large-v3 |
| **量測** | (a) 平均推論延遲 (b) 佇列深度 (c) chunk 丟棄率 (d) VRAM 峰值 |
| **成功標準** | 確定各 Tier 的 max_concurrent_stt 建議值 |
| **通過條件** | Tier 3 下 4 人並發，chunk 丟棄率 < 5%，平均延遲 < 3 秒 |

#### 實驗 3：RAG 擊中率基準

| 項目 | 內容 |
|------|------|
| **目標** | 建立 RAG 品質 baseline，確認系統「查得到東西」 |
| **方法** | 5 場錄音 × 10 組 QA = 50 組測試（見 13.3 基準測試流程） |
| **量測** | Hit Rate@5, MRR, 端到端正確率 |
| **成功標準** | Hit Rate@5 ≥ 85%, MRR ≥ 0.70 |
| **失敗處理** | 若 Hit Rate < 70% → 需重新評估 chunking 策略與 embedding 模型 |

#### 實驗 4：Whisper 60 分鐘長跑穩定性

| 項目 | 內容 |
|------|------|
| **目標** | 確認 faster-whisper 能撐完一場完整會議 |
| **方法** | 播放 60 分鐘連續音訊（真實會議錄音），持續轉錄 |
| **量測** | (a) 卡死次數 (b) 幻覺次數 (c) VRAM 變化趨勢 (d) WER 隨時間變化 |
| **成功標準** | 0 次卡死、幻覺率 < 1%、VRAM 增長 < 200 MB |
| **失敗處理** | 若卡死 > 0 → 超時守門員 (13.4) 為硬性需求而非可選 |

#### 實驗 5：端到端延遲測量

| 項目 | 內容 |
|------|------|
| **目標** | 量測「說出一句話 → RAG 可查到」的真實延遲 |
| **方法** | 在轉錄過程中每 30 秒插入一個「密碼標記句」，然後持續查詢該密碼 |
| **量測** | 從「密碼說出時間」到「RAG 查到密碼的時間」的差值 |
| **各 Tier 目標** | Tier 2: < 120s, Tier 3: < 90s, Tier 4: < 60s |
| **失敗處理** | 若 Tier 3 > 120s → chunk interval / embedding 流程需重新設計 |

#### 實驗優先序與排程

```
Phase 1 結束後、Phase 2 開始前（約第 3-4 週）：
  ┌──────────────────────┐
  │  實驗 1: VRAM 壓力    │ ✅ 完成 (2026-04-15, RTX 4050 6GB)
  │  實驗 4: Whisper 長跑  │ ✅ 完成 (10 min, PASS — 需真實音訊重測)
  └──────────┬───────────┘
             │
  ┌──────────▼───────────┐
  │  實驗 2: 並發 STT     │ ✅ 完成 (1-4 人, 0% 丟棄 — 合成音訊)
  └──────────┬───────────┘
             │
Phase 2 中期（約第 5-6 週）：
  ┌──────────▼───────────┐
  │  實驗 3: RAG 擊中率   │ ⬜ 待做（需 audio pipeline + RAG）
  │  實驗 5: 端到端延遲   │ ⬜ 待做（需完整管線）
  └──────────────────────┘
```

### 13.8 風險總覽與決策點

| # | 風險 | 嚴重度 | 發生機率 | 現有對策 | 待補 | 實驗驗證 |
|---|------|--------|----------|----------|------|---------|
| R1 | Tier 2 以下設備 OOM | 🔴 高 | 高 | 無 | **VRAMScheduler (13.2)** + **PerformanceProfiler (13.6)** | ✅ 實驗 1 已確認：6GB 上 medium+LLM 必定 OOM |
| R2 | Whisper 品質劣化但不崩潰 | 🔴 高 | 中 | RetryPolicy (6.5.1) 只處理崩潰 | **STTQualityGuard (13.4)** | ⚠️ 合成音訊未觸發，需真實音訊驗證 |
| R3 | RAG 查不到東西 | 🔴 高 | 未知 | 無量測 | **定義 KPI (13.3)** + **實驗 3** | ⬜ 待做 |
| R4 | 多人並發 STT 顯存搶奪 | 🟡 中 | 高 (4+ 人) | 無 | **ConcurrentSTTManager (13.5)** + **實驗 2** | ✅ 實驗 2：4 人 0% 丟棄（合成音訊），真實語音待驗 |
| R5 | 90 秒 RAG 延遲不可達 | 🟡 中 | 高 (Tier 1/2) | 無 | **分層目標 (13.1)** + **實驗 5** | ⬜ 待做 |
| R6 | AI 補正器品質不夠 | 🟡 中 | 高 | 無 | **誠實承認目前無好解 (13.4)**，短期用規則式修正 | — |
| R7 | VRAM 緩慢洩漏 | 🟡 中→🟢 低 | 低 | 無 | **模型定期重載機制 (13.4)** + **實驗 4** | ✅ 實驗 4：10 分鐘僅洩漏 54 MB，風險降級 |
