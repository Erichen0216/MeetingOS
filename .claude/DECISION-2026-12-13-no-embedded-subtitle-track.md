# 決定：錄影不內嵌字幕軌，維持外部 錄影.srt（2026-12-13）

## 背景

Windows 內建「媒體播放器」不會自動載入同名的 `錄影.srt`，要按「語言和字幕 → 選擇字幕檔案」手動選（實測，見 REPORT-2026-12-13-stage-and-subtitles.md）。
曾提議把字幕以軟字幕軌（不燒進畫面）放進 `錄影.mp4`，讓播放器選單直接可選。

## 實驗（scratchpad/subtrack_try2.py）

- PyAV 17 可以做到：`add_stream("mov_text")`、設定 `subtitle_header`（ASS 標頭）、`SubtitleSet.create()` ＋ `encode_subtitle()`，影片與聲音串流複製不重新編碼；
  產生的檔案有 mov_text 字幕軌（language=chi、名稱「逐字稿」），內容與時間正確，`{ }`、`\` 改成全形避免被當成 ASS 標記
- Windows 媒體播放器：mp4、mov、3gp 三種封裝，字幕軌設為預設（disposition default）也一樣——「語言和字幕」選單沒有這條字幕軌，播放時畫面也沒有字幕。
  結論：這台電腦的 Windows 媒體播放器不讀內嵌的 tx3g 字幕軌

## 決定（使用者同意）

不內嵌字幕軌，維持 `錄影.srt`：
- 內嵌解決不了原本的問題（Windows 媒體播放器仍要手動選字幕檔）
- VLC 本來就自動載入同名 srt，內嵌的額外好處只剩手機、Mac 播放器的選單
- 代價：每次匯出／重新匯出都要重寫整個影片檔（一小時約 0.7 GB），影片被播放器開著時會更新失敗

README 已說明 Windows 媒體播放器手動選擇字幕檔的方法。
