# 外部 AI CLI 安全協作紅線與預設授權分工

本檔案定義跨代理的共通安全紅線與本工作區授權範圍；詳細分工順序與爭議討論協議，統一以 `GEMINI.md` 與 `.agents/agents/*.md` 為單一事實來源（Single Source of Truth）。

1. **禁止互動與繞過沙盒（保留最高安全紅線）**：
   - 嚴禁啟動互動式 TUI，也嚴禁使用 `--yolo`、`--dangerously-bypass-approvals-and-sandbox` 或任何停用沙盒／跳過核准的危險旗標。
   - **工作區預授權分工**：本工作區已獲使用者明確授權，優先以 **OpenAI Codex `gpt-6.2-astra`**（`--sandbox workspace-write`＋必要 `--add-dir`）自動執行第一線核心檔案／簡報／腳本修改，再由 **MiniMax `mcode`**（`--permission smart --timeout 3m`）接手動畫與文字格式處理，兩者**嚴禁並發修改同一檔案**；純審查或未經授權跨出專案範圍之操作，一律維持唯讀（`read-only`）。

2. **傳遞路徑與長 Prompt 處理**：
   - 直接傳遞檔案路徑讓外部 CLI 自行讀取，避免將整份程式碼貼進命令列參數。
   - 傳遞多行長 Prompt 或 Dispute Package 時，優先透過 `stdin` 輸入，避免 Windows PowerShell 引號跳脫錯誤。

3. **外部輸出須經主代理審核與實測**：
   - 外部 CLI（Astra 與 MiniMax）的修改與輸出須由主代理（Gemini）檢視差異、驗證語法、執行相關測試或 PowerPoint COM／視覺截圖檢查後，再向使用者回報定案。
