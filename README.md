# 台灣三大科學園區缺水風險評估與 GIS 預警系統

碩士論文研究系統｜2026-12-28

研究問題是「未來 7 天或 14 天，哪些園區值得優先關注，依據是什麼？」系統整合水庫觀測、氣象資料、官方通報與新聞，在 GIS 地圖上呈現各園區的風險與代表證據。

| 區域 | 園區 | 研究代表水庫 | v3 測試集 RMSE 最低的模型（7 天／14 天） |
|---|---|---|---|
| 北部 | 新竹科學園區（竹科） | 寶山第二水庫 | Ridge／隨機森林 |
| 中部 | 中部科學園區（中科） | 鯉魚潭水庫 | Ridge／Ridge |
| 南部 | 南部科學園區（南科） | 曾文水庫 | 持續性基準／持續性基準 |

代表水庫用於研究比較，無法涵蓋跨區調度與所有供水來源。各園區測試期間與樣本數見 [M3 成果](doc/progress_m3.md)。

## 如何讀懂燈號

**P(E) → 5×5 風險矩陣 L×I=1–25 → 水利署五級燈號**

1. 缺水事件機率 P(E) 每 20 個百分點分一級，從 L1 到 L5，達 80% 即為 L5。
2. 依官方通報與新聞判定影響程度 I1–I5，涵蓋水情正常、稍緊及一至三階限水。代表證據優先採官方通報，同級再取最新資料。
3. 將可能性 L 乘以影響程度 I，依分數顯示藍燈 1–4、綠燈 5–9、黃燈 10–14、橘燈 15–19、紅燈 20–25。研究推估沿用水利署燈色，實際供水措施以官方公告為準。

六道品質閘門依序檢查物理範圍、時間一致性、單日突變、CQD 歷史交叉比對、滑動視窗隔離與時間回放，避免異常觀測或未來資訊影響評估。

## M1–M3 驗證紀錄

- [M1 資料稽核](doc/progress_m1_20261224.md) 建立資料來源與歷史比對基礎。後續回補取得水利署（WRA）官方正本 **12,264 列**。
- [M2 品質與文本](doc/progress_m2.md) 新聞依 I1–I5 分級，30 筆盲測中 28 筆一致，未加權 Cohen’s **κ=0.9134**。這項數值衡量標註一致性。
- [M3 三園區驗證](doc/progress_m3.md) CODiS **144,103 列，涵蓋 38/39 站**。缺少的 C2D790 石鹿為 2026 年新設站，研究歷史期間缺值不補零。v3 固定快照供三園區、兩種預測期與四種模型比較。

## Docker Compose 快速啟動

需先安裝 Docker Compose，備妥已還原的研究資料庫、資料掛載目錄及私下交付的 `.env.recovery`、`.env.web`。請勿將環境檔上傳 GitHub。以下在專案根目錄以 PowerShell 執行。

```powershell
docker compose --env-file .env.recovery -f compose.yaml up -d db
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml up -d --build
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml ps
Invoke-RestMethod http://localhost:8780/api/health
```

開啟 [本機入口](http://localhost:8780/)。Nginx 代理 Web 服務。兩級 RBAC 允許 `user` 一般使用者查閱地圖、模擬與匯出，`admin` 管理人員另可管理帳號及執行後台工作。

`thesis-water-scheduler` 預設每晚台灣時間 **22:30** 執行每日管線，不需開啟瀏覽器。請保持主機與 Docker 運行。可從後台確認心跳與上次結果。

需要對外 HTTPS 展示時，先依[部署指南](doc/docker_deploy_guide.md)設定 Cloudflare 具名 Tunnel、網域與安全 Cookie，再啟用通道。

```powershell
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml --profile tunnel-named up -d
```

## 本機測試

請使用已安裝研究與測試依賴的 Python 環境，包含 pytest、NumPy、pandas、joblib、scikit-learn 及 psycopg 3。**recovery 套件含匯入整合測試**，請先將連線指向可拋棄的獨立測試資料庫，並備妥唯讀的下載資料掛載。禁止使用正式研究庫。

```powershell
python -m unittest discover -s tests/automation -p "test_*.py"
python -m unittest discover -s tests/recovery -p "test_*.py"
```

部分 recovery 測試採 pytest 函式形式，另用 `python -m pytest tests/recovery` 收集。

## 目錄與保護界線

- `src/automation/` 收錄每日擷取、品質閘門、矩陣與排程器。`data/automation/` 保存執行紀錄。
- `src/dashboard/` 提供地圖、後台與權限服務。`docker/` 保存映像及 Nginx 設定。
- `src/research/` 管理實驗與快照。`tests/` 保存回歸測試。`doc/` 收錄研究紀錄與[總審核報告](doc/astra_project_completeness_audit_20261228.md)。
- 禁止修改或刪除 `data/recovery/20260920/`、`data/recovery/cwa_downloads/`、`data/research/recovery_*_v2/`、`data/research/v3_20261227/`、PostgreSQL `public.*` 與 `recovery.*`。
- 保護 `.env.web`、`.env.recovery`，禁止覆寫或在命令列、日誌、截圖中揭露憑證。實驗另建版本，勿覆蓋既有模型。
