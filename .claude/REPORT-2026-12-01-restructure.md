# REPORT — 2026-12-01 目錄整理 / 模組化 + requirement.md

## 目標
整理專案目錄、拆分 `backend/main.py`、更正所有指向舊路徑的引用、撰寫 `docs/requirement.md`。
**純結構重整，不改執行期行為**（已知 bug 刻意保留，列於 requirement.md §7.1）。

## 變更
| 類型 | 內容 |
| --- | --- |
| 搬移 | `docs/ui-prototype.html` → `frontend/index.html` |
| 搬移 | `docs/architecture.md` → `docs/design-blueprint.md`（加註「未實作藍圖」） |
| 搬移 | `lastest_architecture.md` → `docs/architecture.md`（更新目錄結構、修正 WS/SSE 與收音模組描述） |
| 搬移 | `list_devices.py` → `scripts/list_devices.py`；`find_err.js` → `scripts/dev/check_ui_syntax.js`（路徑改為相對腳本位置） |
| 拆分 | `backend/main.py` 462 → ~100 行；新增 `services/recording.py`（狀態 + 回調 + 錄音控制）、`api/recording.py`、`api/system.py` |
| 刪除 | 一次性除錯腳本：check.js/.py、chunk_check.js、count.js、dump.js、find.js、script0.js、scratch.js、parse_log.js/.py |
| 路徑 | `main.py` UI 路徑、core docstring 對藍圖的引用、CI 全部 `cd backend` → repo 根目錄 + `backend.` 前綴 |
| CI | test matrix 只保留存在的測試檔（audio、log-sanitizer）；pii-scan 補裝 pytest；openapi.json 輸出路徑 |
| 依賴 | `requirements.txt` 補齊實際 import 的套件，Windows 專用套件加平台標記，移除未使用的 py-cord |
| 設定 | `.env.example` 補齊全部 20 個 key、移除行尾註解（解析器不支援）、DB_URL 改為註解（原相對路徑會隨工作目錄漂移） |
| 新增 | `docs/requirement.md`、`.gitignore` |

## 驗收（全部通過）
- `pytest backend/tests`：26 passed（與重整前相同）
- 路由清單（method + path + endpoint 函式名）重整前後 diff：完全相同（33 條）
- OpenAPI spec 重整前後 diff：byte-identical
- TestClient smoke：`/`（回傳 UI）、status、meetings、settings、files/list、sources、audio-devices、chat/meetings 皆 200；WS ping/pong 正常
- `node scripts/dev/check_ui_syntax.js`：OK
- 全 repo 搜尋舊路徑引用：0 筆；docs 內相對連結：0 筆失效
- `.env.example` 以 config.py 同邏輯解析：20 key 與 config.py 完全對應，無值含 `#`

## 未做 / 剩餘風險
- 未實際啟動 `app.py` 視窗、未實際錄音（需要麥克風與人工操作）→ 待使用者手動驗收。
- CI 的 api-docs job 在 ubuntu 上仍會因 PyAudioWPatch import 失敗（requirement.md §7.1-7），屬既有問題。
- `package.json` 的 acorn 依賴原本只給已刪除的腳本使用，未移除。
- 本輪無 Codex（環境未提供 codex MCP），由 Claude Code 直接執行；未跑 AGY 異質 review。
