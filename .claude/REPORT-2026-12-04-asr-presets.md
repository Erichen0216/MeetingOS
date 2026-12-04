# REPORT 2026-12-04 — 語音辨識模式（GPU / CPU 各三種）與首次開啟彈窗

## 使用者需求
- 第一次執行跳出彈窗、設定頁也能選：CPU / GPU 版本，各有速度最快、準確度最高、平衡三種，精簡說明差異。
- 追加：設計並精簡說明 CPU 的差異——兩者都要：(1) 偵測這台電腦的 CPU 調整建議與提醒；(2) 三種模式並列比較。
- 實測發現 NVIDIA 上三種模型出字速度差不多 → 使用者選擇「重新排列」：GPU 為省資源 / 速度最快 / 準確度最高。

## 模式與實測（i7-13700H 20 執行緒、RTX 4050 Laptop、Iris Xe；台大 ML 課程）
正確率為 34.6 分鐘完整課程；其餘為 5 分鐘即時模擬（連續講課、停頓 2 秒算說完）中位數。

| 模式 | 模型 | 正確率 | 邊說邊出字落後 | 說完出字* | 佔用 |
| --- | --- | --- | --- | --- | --- |
| GPU 省資源 | small | 81% | 0.3 秒 | 4.5 秒 | 顯示卡記憶體最少 |
| GPU 速度最快 | large-v3-turbo | 89.4% | 0.4 秒 | 3.6 秒 | 中等 |
| GPU 準確度最高（建議） | breeze-asr-25 | 95.3% | 0.9 秒 | 5.1 秒 | 最多 |
| 　同上，只有 Intel 內顯 | breeze（OpenVINO） | 95.1% | 4.1 秒 | 10.2 秒 | CPU 1.1 核心 |
| CPU 速度最快 | base | 74.9% | 0.6 秒 | 4.3 秒 | 3.05 核心 |
| CPU 平衡（建議） | small | 81% | 2.3 秒 | 7.4 秒 | 3.4 核心 |
| CPU 準確度最高 | breeze（OpenVINO CPU） | 95.2% | 26 句只有 3 句有 | 12.7 秒 | 5.1 核心 |

\* 以下一句開始時間近似句尾（連續講課），含等待停頓確認說完；各模式同一段音訊，可互相比較。

- GPU：small 每次運算 0.52 秒，turbo 0.48 秒（turbo 解碼器只有 4 層）→ small 只剩「省記憶體 / 下載小」的優勢。
- CPU base：每次運算約為 small 的 1/4，但即時模擬時省下的時間拿去更常更新暫定文字，CPU 佔用與 small 相近（3.05 vs 3.4 核心）。

## 改動
- `core/asr_presets.py`：六種模式（模型 / 裝置 / 精度 + 說明數字）、`match`（目前設定 → 模式，對不上為自訂）、
  `detect_hardware`（NVIDIA、Intel 內顯名稱、CPU 型號 / 執行緒 / 廠牌，只偵測一次）、
  `recommended_by_hardware`、`presets_for`（依硬體標示可用性與提醒；只有 Intel 內顯時顯示內顯實測值）。
  - 提醒門檻（推估，未在較弱電腦實測）：CPU 準確度最高 < 12 執行緒、平衡 < 8 執行緒；AMD 跑 OpenVINO 未實測。
  - 建議：有顯示卡 → GPU 準確度最高；只有 CPU → ≥ 8 執行緒平衡，否則速度最快。
- `GET /api/settings/asr-presets`；新設定 `ASR_SETUP_COMPLETED`（舊使用者更新後也會被問一次）。
- 模型 / 裝置 / 精度不必重啟：`WhisperTranscriber.apply_settings` 於下次開始錄音前比對，變了就重新載入。
- `cpu` + breeze-asr-25 → OpenVINO CPU（失敗改 small）；原本一律改 small。
- 前端：共用元件 `renderAsrPicker`（GPU / CPU 切換、偵測結果、三張卡片並列 5 項數字 + 一句說明 + 提醒 + 建議標籤），
  用於第一次開啟的視窗與設定頁（取代原本的模型下拉選單；設定頁原本沒有裝置選項）。
  上一輪改到的是被覆蓋、不會顯示的舊設定面板（同名 `toggleSettings`），已還原；舊面板仍留著（未清理）。

## 驗收
- 測試 285 passed（新增：模式 20 項、設定 API 4 項、裝置 / 重新載入 7 項）。
- 前端語法檢查 OK；以 Edge 無頭模式渲染四種硬體情境截圖檢查（本機、切 CPU、只有 Intel 內顯、4 執行緒 CPU）。
- 本機實際偵測：NVIDIA ✓、Iris Xe ✓、i7-13700H 20 執行緒；目前設定對應「GPU 準確度最高」。
- large-v3-turbo 經程式實際流程下載（dropbox-dash/faster-whisper-large-v3-turbo，原 mobiuslabsgmbh 已改名轉址）與轉錄正常。

## 剩餘風險
- 只在一台電腦實測；執行緒門檻與 AMD 為推估。
- large-v3-turbo / small / base 沿用 faster-whisper 內建名稱下載，未固定 commit（與原本 small 相同）。
- 實際 App 內彈窗未手動點選測試（以元件截圖 + API 測試代替），請使用者實際開啟確認。
