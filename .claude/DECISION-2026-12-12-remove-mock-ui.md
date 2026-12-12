# 決策：移除沒有後端的假介面（2026-12-12）

## 決定

使用者決定（2026-12-12）：「先拿掉，但要留紀錄並寫理由」。

背景：產品方向改為「給公司或團體使用；一場會議一份錄音，讓晚到的人或會後的人透過逐字稿和 AI 助手了解會議內容」。
接下來先做區網共用（見之後的 SPEC / PLAN），外部平台整合往後排。

## 移除的項目

| 項目 | 原本畫面上的樣子 | 實際狀況 | 移除理由 |
|---|---|---|---|
| 部署模式切換（標題列 Standalone ▼） | 可選 Standalone / LAN / Cloud，按「確認切換」顯示「已切換至 LAN 模式，後端重新啟動中...」 | 只改畫面上的文字，後端沒有任何變化；後端的 `DEPLOY_MODE` 只寫進啟動日誌 | 會讓人以為已經能多人共用。公司使用者若信以為真，可能在沒有權限控管的情況下把服務開放到網路上 |
| LINE（整合列） | 顯示「🟢 已連線 ✓ / ON」，欄位預先填入 `demo_secret`、`demo_token`，Webhook 為 `https://your-host/webhook/line` | 後端沒有 LINE 相關程式；「儲存」只關閉面板，「中斷連線」只改燈號 | 狀態是假的「已連線」，會誤以為摘要會推到 LINE |
| Google Classroom（整合列） | 「授權 Google 帳號」按下後顯示「✅ Google Classroom 已授權」 | 沒有 OAuth 流程，只把燈號改成綠色 | 假的授權成功訊息；設計藍圖也沒有規劃 Classroom（適合學校，不是公司情境） |
| AI 助手的對話切換選單 | 預設一個「預算討論」，按 + 可新增對話名稱 | 切換選單不會換回之前的對話（2026-12-05 稽核已列為假介面） | 會以為對話有保存。保留 + 按鈕，改為「新對話＝清空目前的對話」 |
| 第一次開啟時的範例內容 | 逐字稿（王大明、李小華、陳雅婷）、AI 問答與建議追問、即時摘要 | 寫死在 HTML 裡的示意資料，開始錄音時才被清掉 | 公司使用者第一次開啟會以為是真的會議內容；改成說明文字 |

程式上同時移除只為上述項目存在的 CSS（`.mode-*`、`.integration-*`、`.int-*`、`.overlay`）與 JavaScript
（`toggleMode`、`selectMode`、`confirmMode`、`closeMode`、`toggleIntPanel`、`closeIntPanel`、`connectIntegration`、
`disconnectIntegration`、`closeAll`、Esc 關閉、`pendingMode`、`currentMode`）。

## 找回原始碼

移除前最後一個版本是提交 `bb8892c`：

```
git show bb8892c:frontend/index.html
```

設計藍圖（[docs/design-blueprint.md](../docs/design-blueprint.md)）沒有改動：部署模式見 §3，平台整合見 §9（Discord §9.2、LINE §9.3、Google Meet §9.4）。

## 之後要真的做時需要什麼

- **部署模式**：不需要「切換」按鈕。區網共用要有登入或會議代碼、主持人與檢視者兩種權限、檢視者的唯讀畫面，並且只在設好密碼後才對區網開放（下一個工作）。
- **LINE**：需要 LINE 官方帳號（Channel Secret / Access Token 存在後端 `.env`，不能出現在前端）、對外公開的 HTTPS Webhook 網址（區網主機要透過通道服務或反向代理）、驗證 LINE 簽章。逐字稿與摘要會經過 LINE 的伺服器，和「資料不離開本機」的原則衝突，需使用者決定能否接受。
- **Google（Classroom / 日曆 / 雲端硬碟）**：需要 Google Cloud 專案、OAuth 同意畫面與回呼網址、權杖安全保存。公司情境比較可能用到 Google 日曆（自動建立會議名稱）或雲端硬碟（匯出逐字稿），不是 Classroom。
