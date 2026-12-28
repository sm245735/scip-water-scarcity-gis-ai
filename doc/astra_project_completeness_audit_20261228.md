# 三園區缺水風險系統完整性總審核｜2026-12-28

## 1. 範圍與結論

本次檢查 DB 呼叫、排程狀態、容器設定、權限、矩陣證據選取、後台顯示與移交文件。五項交付已實作，**完整驗收尚未通過**。未啟動正式管線、重訓模型或重算研究成果。

依 [M1](progress_m1_20261224.md)、[M2](progress_m2.md) 與 [M3](progress_m3.md) 既有紀錄，WRA 正本 12,264 列、CODiS 144,103 列（38/39 站），新聞盲測 28/30 一致，未加權 κ=0.9134。石鹿 C2D790 為 2026 年新設站，須區分歷史未設站和觀測缺漏。以上數字未重新查詢正式庫。

## 2. 缺口、修補與驗證

| 項目 | 變更與查核證據 |
|---|---|
| 容器連線 | `src/automation/` 下的 `qc_gates.py`、`init_schema.py`、`import_wra_warnings.py`、`import_cqd_weekly_ref.py` 依 PGHOST 選原生 psql 或 Docker。保留 QC 的 `_run_psql` 介面、逾時與輸出格式。模擬 subprocess 驗證空白主機、預設值、自訂值及密碼不入 argv。 |
| 心跳 | `src/automation/docker_scheduler.py` 寫入前讀取既有狀態，以 UTC 比較並保留較新的四個結果欄位。各行程使用獨立暫存檔。`tests/automation/test_docker_scheduler.py` 驗證空值、時區差與較新記憶體結果。 |
| 門面與權限 | `README.md` 更新三園區、六道閘門、風險與啟動方式。`doc/docker_deploy_guide.md` 第 3 節依 `src/dashboard/auth_schema.sql` 的 CHECK 與 `auth_service.py` 的 ROLES 對齊 admin 管理人員、user 一般使用者。 |
| 回歸測試 | `tests/automation/test_completeness_m3_ux.py` 涵蓋官方與規則分級、雜訊、證據排序、南部水庫、五支腳本 argv、中文摘要、心跳降級及兩種括號。使用暫存目錄與模擬程序。 |
| 移交 | 本報告記錄驗證界線、啟動檢核與 M4 待辦。 |

### 驗證結果

- 七個 Python 檔均通過 `python -m py_compile`。
- `python -m unittest discover -s tests/automation -p "test_*.py"` 通過 153/153。
- `python -m unittest discover -s tests/recovery -p "test_*.py"` 未通過。預設 Python 缺依賴，改以 Python 3.10 搭配本機 psycopg 及隔離連線複驗。unittest 回報 Ran 41、errors=8。34 項通過，4 個模組載入失敗（pytest、joblib），3 項需 DB，另有 1 個 setUpClass 錯誤未計入 Ran，該類別 6 項未執行。
- `tests/recovery/test_import_downloads.py` 使用 autocommit 呼叫匯入。不得為求通過而連正式庫。需具測試資料的獨立 PostgreSQL、唯讀下載掛載及完整研究依賴。另用 pytest 收集函式型案例。
- 靜態核對 `docker/web.Dockerfile`、`compose.web.yaml`、`.env.web.example`。已有 postgresql-client、requests、非 root 使用者、兩服務共用 PG 設定與排程預設值。自動化腳本未引用 bs4。歷史快照與列出的 v2/v3 目錄掛載為唯讀，下載目錄未掛入。此次未改 Compose，未執行容器整合驗證。

## 3. 剩餘風險

- `src/automation/run_daily_pipeline.py` 執行日常增量作業。`fetch_codis_all_parks.py` 的跨站歷史擷取耗時且受外部服務影響，`src/research/build_v3_snapshot.py` 固定研究版本，兩者保留宿主機手動操作，避免每日重抓或改變實驗基準。
- 狀態檔原子替換防止讀到半份 JSON。兩個行程若同時讀取後交錯寫入，仍有競爭窗口。心跳健康也不代表最近一次作業成功。
- 宿主機掛載權限、Tunnel 網域、登入與正式資料完整性仍須移交實測。未變更原始資料、既有模型、私密環境檔或正式資料表。

## 4. 指導教授電腦啟動檢查表

- [ ] 安裝 Docker Compose，確認磁碟空間、已還原資料庫與受保護目錄。確認私下移交的 `.env.recovery`、`.env.web` 已就位，不列印內容。
- [ ] 依序執行下列 PowerShell 指令。先啟動 db 建立共用網路，等待資料庫就緒後再啟動 Web。

```powershell
docker compose --env-file .env.recovery -f compose.yaml up -d db
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml config -q
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml up -d --build
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml ps
Invoke-RestMethod http://localhost:8780/api/health
```

- [ ] 確認 Nginx 可開啟首頁、web 與 scheduler 健康。以兩級角色分別驗證後台存取，確認一般使用者無管理權限。
- [ ] 確認 `thesis-water-scheduler` 心跳小於 180 秒，下次執行為台灣時間 22:30。隔日核對最近結果與資料日期。
- [ ] 若需遠端展示，依[部署指南](docker_deploy_guide.md)啟用具名 HTTPS Tunnel，驗證登入與登出。

## 5. M4 初稿前待辦

1. 在隔離測試庫完成 recovery 驗證，記錄依賴版本、資料版本及測試輸出。
2. 固定三園區訓練、驗證、測試日期及樣本數，說明中科樣本限制與南科持續性基準優勢。
3. 分開呈現蓄水率預測誤差、P(E) 校準及新聞標註一致性。補充 30 筆盲測的分歧案例與限制。
4. 附上六道閘門淘汰數、代表證據與燈號推導案例，核對圖表來源及快照版本。
