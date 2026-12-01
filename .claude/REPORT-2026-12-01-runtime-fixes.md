# REPORT — 2026-12-01 CI 影響評估 + 實際執行除錯

接續 [REPORT-2026-12-01-restructure.md](REPORT-2026-12-01-restructure.md)。

## A. 上一輪遺留的三個風險

| # | 風險 | 評估 | 處理 |
| --- | --- | --- | --- |
| 1 | CI test matrix 從 6 group 縮為 2 | 被拿掉的 4 group 指向不存在的檔案，原本只會讓 CI 必紅，沒有任何實際覆蓋被移除。本機模擬 CI：PII grep 0、detect-secrets 0、bandit HIGH 0（MEDIUM 1：`API_HOST` 預設 0.0.0.0，非阻擋） | 維持；新增 `llm` group |
| 2 | ubuntu 上 `import backend.main` 失敗 | 確認：`local_audio.py` 在 import 時硬性要求 PyAudioWPatch。api-docs job 不在 ci-status gate 內，不會讓 CI 紅，但 OpenAPI 產物會缺 | `pyaudiowpatch` 改延後檢查；模擬無 PyAudioWPatch 環境 import + OpenAPI 產生成功 |
| 3 | 刪除的除錯腳本不可復原 | 無任何檔案引用它們 | 從 git dangling blob 全數救回到 `.local-archive/2026-12-01-debug-scripts/`（已 gitignore），行數逐一比對一致 |

另驗證：所有 Python 檔在 Python 3.11.9（CI 版本）下語法編譯通過。

## B. 實際執行 `app.py` 發現並修正的問題

| # | 現象（實測） | 根因 | 修正 | 驗證 |
| --- | --- | --- | --- | --- |
| B1 | `app.py` 啟動 15 秒後失敗 | ASUS Gear Link（`GearLink_KBService.exe`）透過 http.sys 佔用 `localhost:8000`，uvicorn 綁定 WinError 10013；`wait_for_server` 把 http.sys 的 400 當未就緒繼續等 | `app.py`：port 8000 → 8001…8010 固定順序備援、`MEETINGOS_PORT` 覆寫、只認 MeetingOS `/api/status`、server thread 死掉立即失敗 | 視窗在 8001 正常開啟，UI / WS 正常 |
| B2 | 錄音回 `ok:true` 但沒有任何聲音被收到 | `.env` 的 `MIC_DEVICE_INDEX=29` / `LOOPBACK_DEVICE_INDEX=34` 已不存在（目前最大 28）；失敗只記 log | 失效 index → 改用自動選擇；兩軌都開不了 → 回 `ok:false` 並刪除該會議；回應附 `devices` | log 顯示 fallback 並成功開啟兩軌 |
| B3 | 自動選擇挑到遠端桌面軟體的虛擬麥克風 + 螢幕的 HDMI 音訊 | 取清單第一個符合條件的裝置 | 優先使用 Windows WASAPI 預設錄音裝置與 `get_default_wasapi_loopback()` | 選到內建麥克風 + 耳機（= 系統預設） |
| B4 | **停止錄音時整個程序崩潰（exit 139）** | `stop()` 在讀取執行緒仍在 `stream.read()` 時 `close()` stream → access violation（faulthandler 第 1 次迭代即重現）。WASAPI loopback 無聲時 `read()` 會無限期阻塞 | 讀取迴圈改「`get_read_available()` 足夠才 read」；`stop()` 先 join 執行緒再 flush / close | 重現腳本 10/10 次通過（stop 0.04s）；e2e 停止無崩潰 |
| B5 | 會議無結束時間、時長 0 | 寫入不存在的欄位 `ended_at` | 改 `stopped_at` 並計算 `duration_sec` | e2e：`duration_sec=26.2` |
| B6 | 開始錄音期間後端無回應約 12 秒 | async handler 內同步 import + 載入 Whisper | 模型載入移到 executor；加 `asyncio.Lock` 防重複開始 | 開始錄音期間 `/api/status` 0.21s 回應 |
| B7 | 首段逐字稿推送延遲約 9 秒 | `on_transcript` 在事件迴圈內同步載入 embedding 模型並索引 | 索引改在單一 worker thread（保序、避免模型並行載入）；糾錯後以修正文字覆寫索引 | e2e：逐字稿即時推送，embedding 背景載入 |
| B8 | 逐字稿出現「請務必使用繁體中文（台灣）輸出。」 | 麥克風低音量雜訊段，Whisper 吐出 `initial_prompt` | `is_prompt_echo()`：段落 ≥80% 字元依序出現在 prompt 中即丟棄 | 7 個新單元測試（含實測兩種變體 + 正常語句不誤殺） |
| B9 | AI 問答 500；LLM 摘要失敗退回關鍵字抽取 | Avast Web/Mail Shield 重簽 HTTPS，certifi 不信任 → HuggingFace 檢查 / MiniMax 全部 SSL 失敗；hf_hub 隨後以 `client has been closed` 崩潰，沒退回本機快取 | 新依賴 `truststore`，`backend/main.py` 最早期 `inject_into_ssl()` | HF / MiniMax / OpenRouter 連線 200；e2e 問答正確回答並附來源 |
| B10 | 匯出摘要開頭是 MiniMax 的英文 `<think>…</think>` 推理 | 只有串流路徑過濾 think，非串流（摘要、問答、糾錯）沒有 | `llm._strip_think()` 套用到所有非串流回覆 | 7 個單元測試；e2e 匯出摘要乾淨 |

## C. 最終驗收
- `pytest backend/tests`：40 passed（原 26 + prompt echo 7 + strip_think 7）
- 端到端（實際 app.py 視窗 + TTS 播放語音經 loopback 收音）：開始 → 即時轉錄（文字完全正確）→ WS 推送 → 停止 → 匯出 / 下載 → 非串流問答 → SSE 串流問答 → RAG 統計，全部 200，server log 除 Ollama 連線錯誤外無 ERROR / Traceback
- 無 PyAudioWPatch 環境：`backend.main` 可 import、OpenAPI 可產生

## D. 未修（列入 docs/requirement.md §7.1，需產品決策或範圍較大）
- 時區：DB 存 UTC 無時區資訊，匯出檔顯示 UTC 時間
- 前端「暫停」只改畫面，後端持續收音
- 使用喇叭時麥克風二次收音（遠端聲音被歸到「我」）
- `/api/chat` 首次問答同步載入 embedding 模型
- `ENABLE_CORRECTION=True` 但 Ollama 未啟動 → 每段重試 + 錯誤 log
- 使用者 `.env` 的裝置 index（29 / 34）已失效，目前靠 fallback 運作，建議改為 -1 或重新選擇

## E. 測試產生的資料（未刪除，待使用者決定）
- meetings：`caa20d8a…`（0 段）、`b71421e8…`（崩潰當下，狀態卡 `recording`）、`892a8ad4…`、`51319f5d…`
- `backend/data/transcripts/local_20261201_083854.*`、`local_20261201_084040.*`
- ChromaDB 新增 5 筆索引
