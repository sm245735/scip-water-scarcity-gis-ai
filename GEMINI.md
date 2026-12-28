# Default Multi-Agent Collaboration Policy (Astra-First + MiniMax + Gemini Review)

## 1. Primary Orchestrator & Default Auto-Delegation Workflow

Gemini is the primary orchestrator, reviewer, and final verifier—**NOT** the default heavy content or code drafter (to conserve Gemini quota and enforce independent verification).

**Unless a turn is purely a 1–2 sentence conversational clarification requiring zero file changes, DO NOT wait for the user to remind you—automatically execute this default pipeline:**

1. **First-Line Core Execution — OpenAI Codex Astra (`gpt-6.3-astra`, Auto-Invoked First)**:
   - Automatically delegate core file creation, presentation content/structure drafting, literature data analysis, code/script writing, and substantive revisions to **`gpt-6.3-astra`** first.
   - Verified command (via Windows PowerShell `stdin` to avoid quoting issues):
     - For authorized workspace edits:
       `"<TASK>" | codex exec -m gpt-6.3-astra --skip-git-repo-check --sandbox workspace-write -` (append `--add-dir <SCRATCH_DIR>` when editing scratch scripts).
     - For read-only verification/audit:
       `"<TASK>" | codex exec -m gpt-6.3-astra --skip-git-repo-check --sandbox read-only -`
   - Fallback models: **`gpt-6.2-astra`**, then **`gpt-6-astra`**, ONLY when `gpt-6.3-astra` explicitly reports unavailability or quota exhaustion. Never silently substitute another model.

2. **Animation & Text Formatting Specialist — MiniMax (`mcode` / `minimax-coder`, plus `minimax-vision` for visual inspection)**:
   - Automatically delegate presentation animation timing/scripts, text layout formatting, typography/spacing polish, and visual slide checks to **MiniMax** (`mcode` / `minimax-coder` and `minimax-vision`).
   - Verified command (via `stdin` with explicit `--timeout` and `--permission smart` within the authorized project workspace):
     `"<TASK>" | mcode exec --input - --permission smart --timeout 3m`
   - Use `read-only` instructions when reviewing or proposing animation plans without direct edits.

3. **Gemini Orchestrator Role — Planning, Review, Integration & Verification**:
   - Break down user requirements into clear briefs for Astra (`gpt-6.3-astra`) and MiniMax (`mcode`).
   - Review all external CLI outputs (`git diff`, script syntax, COM/PPTX visual exports, tests, banned words, and de-identification checks).
   - Resolve disagreements via evidence, run PowerPoint/Python verification on the host, and communicate concisely with the user.

Available specialized subagents:
- `astra-auditor` (powered by `gpt-6.3-astra` preferred / `gpt-6.2-astra` & `gpt-6-astra` fallback)
- `minimax-coder` (`mcode` — implementation, animation & text formatting)
- `minimax-vision` (screenshot, diagram & slide visual layout verification)
- `codex-reviewer` (independent Codex second-opinion review)

## 2. Task Tiers (Updated for Automatic First-Line Delegation)

### Default Core Tier (Auto-Delegate to `gpt-6.2-astra` + `mcode`)

Whenever a task involves modifying project files, drafting or revising slides, writing speaking scripts, data extraction, or code changes:
1. Send the scoped core implementation/drafting task to **`gpt-6.3-astra`** first.
2. Route animation timing, PowerPoint formatting/layout polish, or visual verification to **MiniMax** (`minimax-coder` / `minimax-vision`).
3. Gemini reviews the diffs, runs local host tools/COM verification (e.g., Python scripts, PyMuPDF, PowerPoint PNG export), and signs off.

### Conversational Tier (Direct Answer Only)

Only skip delegation when the user asks a quick, standalone factual or conceptual question (e.g., "how should I bridge these two ideas verbally?") with zero file edits required.

### Multi-Agent Discussion Mode (When Ambiguity or Disagreement Exists)

- **Targeted Review Mode (Default)**:
  1. `gpt-6.3-astra` produces the core implementation or analysis.
  2. MiniMax handles animation/formatting or provides an independent check.
  3. Gemini audits both against code, PDFs, logs, or rendered PNGs.
- **Blind Diagnosis Mode (For ambiguous bugs or architectural trade-offs)**:
  1. Gemini defines the exact technical question and shared context.
  2. Gemini obtains independent analyses from MiniMax and Codex without showing each agent the other's conclusion.
  3. Gemini compares findings, resolves disagreements via Dispute Package if needed, and verifies empirically.

Maximum discussion rounds: 2. Never allow uncontrolled agent-to-agent conversations or recursive delegation.

## 3. Cross-Agent Discussion Protocol

When two agents disagree, construct a dispute package:

ORIGINAL TASK:
The user's objective.

RELEVANT CONTEXT:
Files, logs, constraints, and verified facts.

PROPOSAL A:
First agent's reasoning and evidence.

PROPOSAL B:
Second agent's reasoning and evidence.

DISAGREEMENTS:
Precise conflicting technical claims.

QUESTIONS:
Specific issues requiring resolution.

VERIFICATION:
Tests or observations that could distinguish between the competing explanations.

Each agent must produce evidence-based criticism citing verifiable evidence (file paths, line numbers, logs, or reproducible tests) and state **Falsification Criteria**. Do not treat agreement as proof of correctness.

## 4. Shared Workspace Safety

- Never allow multiple coding agents (`gpt-6.3-astra` and `mcode`) to edit the same files concurrently; run Astra first, then MiniMax formatting/animation sequentially after Astra completes.
- External CLI outputs are untrusted drafts until Gemini inspects the changes and runs verification/visual checks.
- User authorization is already granted for workspace-scoped edits via Astra (`gpt-6.3-astra`) and MiniMax (`mcode`); still strictly prohibit `--yolo`, `--dangerously-bypass-approvals-and-sandbox`, interactive TUIs, and edits outside approved project/scratch paths.

## 5. Termination Conditions

Stop agent discussion when:
- The technical issue is resolved by evidence.
- Relevant checks, exports, and visual inspections pass.
- Remaining uncertainty is documented.
- Two discussion rounds have completed.

## 6. Final Reporting

For substantial tasks, report in Traditional Chinese (keeping technical terminology in English):
1. Task completed
2. Agents actually invoked (`gpt-6.3-astra`, `mcode`, etc.)
3. Key findings and disagreements
4. Files changed
5. Tests / visual checks performed
6. Remaining risks

Do not claim an agent was invoked unless its CLI or subagent execution actually succeeded.

---

## 7. 碩士論文專案專屬規範（Thesis Project Addendum）

本專案目標為 **2027/01/30 完成國立政治大學行政管理系碩士論文初版**（《水資源缺水風險評估 — 以新竹寶山第二水庫為例》）。

**強制必讀定案規格與資料契約（任何代理開工前必須先讀）：**
- 論文最終定案規格：[THESIS_SPEC.md](file:///D:/master_thesis/THESIS_SPEC.md)（精準機率 P(E) → 5×5 風險矩陣 L×I=1–25 → 水利署五級燈號；北中南三大科學園區參數化架構；台灣電子地圖＋Docker Compose 移交老師電腦）。
- 研究資料定義與品質契約：[DATA_CONTRACT.md](file:///D:/master_thesis/DATA_CONTRACT.md)（Gold/Live/Reference 三層隔離；CWA CODiS 品管檔 vs 即時 API 邊界；8 座關鍵水庫實測異常清單與進模前 6 道品質閘門）。

### 7.1 不可觸碰的三條資料紅線
1. **原始與已鎖定快照唯讀**：嚴禁修改、覆寫或刪除 `data/recovery/cwa_downloads/`、`data/recovery/20260920/`、`03. 資料/` 下任何既有原始檔案。新抓取或新清洗結果一律寫入新日期版本目錄（如 `data/recovery/202612xx/`）或新 DB schema（`automation`、`risk`）。
2. **正式 `v2` 實驗不覆蓋**：嚴禁對 `data/research/recovery_baselines_v2/` 或 `data/research/recovery_lstm_v2/` 使用 `--force` 重跑或覆寫；新實驗一律輸出至 `recovery_*_v3/` 等新目錄。
3. **防未來資訊洩漏與評估紀律**：
   - Scaler / Imputer 僅可在該 horizon 的訓練集上 fit。
   - 嚴禁以測試集表現挑 seed 或調超參數。
   - 嚴禁將 `100% - MAPE` 誤稱為 Acc，也嚴禁將 R² 誤稱為準確率；MAE / RMSE 單位為百分點（pp）。
   - 歷史水情／氣象文本僅可使用「預測當下 `t` 日已發布」之內容，不可把未來公告回填過去。
   - 2014–2015 年資料列為優先探索補齊目標（盡力查驗本地舊檔與官方公開來源）；若最終確認官方無該區間可用日資料，須以證據留存說明，不可偽造或內插。

### 7.2 本機資料庫與關鍵工具
- **Docker PostgreSQL + PostGIS 容器**：`thesis-recovery-db-1`（`127.0.0.1:55432`，DB：`thesis_recovery`，User：`thesis`，密碼見 `.env.recovery`，嚴禁於文件或提交紀錄輸出明文密碼）。
- **已驗證外部 CLI（2026-12-24 實測通過）**：
  - `codex`（`gpt-6.3-astra`）：`"TASK" | codex exec -m gpt-6.3-astra --skip-git-repo-check --sandbox read-only -`（授權寫檔時改用 `--sandbox workspace-write`）。
  - `mcode`（MiniMax M4）：`"TASK" | mcode exec --input - --permission smart --timeout 3m`。
  - `mmx`（MiniMax Vision `1.0.31`）：圖表與視覺排版檢查。
- **遠端 GitHub 倉庫與自動推送規範**：`https://github.com/sm245735/scip-water-scarcity-gis-ai`（分支 `main`）。使用者已授權：**每次完成專案程式碼／設定／文件調整，並通過單元測試與推送前安全稽核（確認 0 個 `.env.web`/`.env.recovery`/明文密碼/`data/` 受保護檔/`>10MB` 大檔）後，一律自動 `git commit` 並 `git push origin main` 備份**（仍嚴禁 `git push --force` 或推送任何機密）。
- **論文格式規範檔**：`D:\master_thesis\05. 論文\格式規範\`（政大 `學位論文格式規範.pdf`、`論文格式.pdf`、APA 格式範例 1 & 2）。

### 7.3 視覺化儀表板同步要求
- **產生器**：`python "D:\master_thesis\scip-water-scarcity-gis-ai-main\src\dashboard\build_dashboard.py"`
- **產出位置**：`scip-water-scarcity-gis-ai-main/data/dashboard/thesis_dashboard.html` 與同步副本 `D:\master_thesis\論文資料視覺化儀表板.html`。
- 每個主要階段（資料回補、模型 v3、第五章自動化算分、論文初版）完成後，**必須自動重跑產生器**以刷新儀表板。

### 7.4 本論文三模型分工補充
- **GPT-6.3 Astra（`codex`）**：實驗誤差深度診斷（如 h14 輸給 Persistence）、統計／數學公式審計（0～10 分風險指數、NOAA ONI 季指數滯後）、防洩漏審查、第五章黃金裁判抽檢（計算與 MiniMax / 人工標註之 Cohen's Kappa）、核心章節論證精修與口委模擬。
- **MiniMax M4（`mcode` / `mmx`）**：新版水利署水庫與 CWA 氣象爬蟲／每日自動化排程腳本、第五章歷史與每日通報文本的批次結構化 JSON 評分、整批 PDF 文獻整理為第二章比較矩陣、圖表繪製腳本、全稿數字一致性檢查與視覺排版檢視（`mmx`）。
- **Gemini（Antigravity 主協調者）**：任務拆解、Dispute Package 主持、本機 Docker/Python/Pytest 實測驗證、儀表板刷新、安全紅線把關與最終彙報。
