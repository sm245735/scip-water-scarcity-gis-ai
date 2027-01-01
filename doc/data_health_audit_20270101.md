# **資料健康稽核報告｜2027-01-01**

## **一、執行摘要與修復前後總覽**

臺北時間 09:54:49 的基線判定為 **FAIL**，10:00:23 複驗為 **WARN**。水庫缺口由 25 庫日降至 0，測站整月缺測與水庫越界值則在查證來源、確認隔離後改列警示。複驗仍有 6 項待追蹤，不能據此宣稱歷史序列完整。

| 檢查結果 | 修復前 | 複驗 |
|---|---:|---:|
| PASS | 20 | 26 |
| WARN | 9 | 6 |
| FAIL | 3 | 0 |
| SKIP | 0 | 0 |
| 合計 | 32 | 32 |

**證據範圍**　統計取自同日的[基線報表](../data/automation/health_check/baseline_health_report_20270101.json)與[複驗報表](../data/automation/health_check/latest_health_report.json)，依檢查 ID 配對。程式參數、處置經過與資料使用規範依專案實機查證紀錄補述。複驗檔會隨排程更新，引用時應核對 checked_at_taipei。

## **二、7 大維度 × 32 項檢查逐項對照**

D1 為新鮮度與排程連動，D2 為時間軸缺洞與覆蓋率（2016–2026），D3 為物理邊界與缺測碼洩漏，D4 為跨來源交叉對帳，D5 為文本品質與防未來洩漏，D6 為設定檔、DB、GIS 與模型一致性，D7 為保護區與可重現性。

摘要相同時僅列一次，箭頭依序表示基線與複驗。pp 表示百分點。SKIP 總數按檢查項目計算，個別測站略過比對另列於 D4。

| 維度 | 檢查項目與 ID | 基線 | 複驗 | 報表摘要 |
|---|---|---|---|---|
| D1 | 八庫三來源最新日 <br> <code>d1_reservoir_8_freshness</code> | WARN | PASS | 跨來源最新日合格 7/8，寶二日表僅適用 23 → 跨來源最新日合格 8/8，寶二日表僅適用 23 |
| D1 | 23 站最新觀測日 <br> <code>d1_station_23_freshness</code> | PASS | PASS | 23 項中 0 項逾期、缺失或日期超前 |
| D1 | 三園區七日預報 <br> <code>d1_cwa_forecast_freshness</code> | PASS | PASS | 3 項中 0 項逾期、缺失或日期超前 |
| D1 | 三園區水情新聞 <br> <code>d1_news_freshness</code> | PASS | PASS | 3 項中 0 項逾期、缺失或日期超前 |
| D1 | NOAA ONI 最新季 <br> <code>d1_noaa_oni_freshness</code> | PASS | PASS | 1 項中 0 項逾期、缺失或日期超前 |
| D1 | 三園區用水月報 <br> <code>d1_nstc_usage_freshness</code> | PASS | PASS | 3 項中 0 項逾期、缺失或日期超前 |
| D1 | 最近七次每日流程 <br> <code>d1_crawl_runs_health</code> | PASS | PASS | 成功 7/7，最近 success |
| D1 | 排程器心跳 <br> <code>d1_scheduler_heartbeat</code> | WARN | PASS | 心跳距今 0 秒 → 心跳距今 3 秒 |
| D2 | 逐站雙來源月覆蓋率 <br> <code>d2_station_monthly_gaps</code> | FAIL | WARN | 合併缺 1 站月，單表缺 0 站月 → 合併缺 1 站月（官方 1、未驗證 0），單表缺 0 站月 |
| D2 | 不足 20 天的測站月份 <br> <code>d2_station_partial_months</code> | WARN | WARN | 合併後 1 站月不足 20 天 → 排除首月後不足 20 天：合併 0、單表 1 站月 |
| D2 | 八庫每日缺口 <br> <code>d2_reservoir_daily_gaps</code> | FAIL | PASS | 缺 25 庫日，分界後 25 庫日 → 缺 0 庫日，分界後 0 庫日 |
| D2 | ONI 歷年季序 <br> <code>d2_noaa_oni_continuity</code> | PASS | PASS | 0 年缺季，2026 已發布至第 10 季 |
| D3 | 蓄水率與有效容量 <br> <code>d3_reservoir_bounds</code> | FAIL | WARN | 越界 44 項，空值 813 筆 → 未隔離異常 0 項，已隔離越界 44 筆，官方標記空值 819 筆，寶二日表空值 0 筆 |
| D3 | 相鄰日蓄水率跳動 <br> <code>d3_reservoir_jumps</code> | WARN | WARN | 異常跳動 79 次 → 異常跳動 22 次 |
| D3 | 六變數缺測碼 <br> <code>d3_weather_sentinel_leak</code> | PASS | PASS | 全表異常 0 個觀測值 |
| D3 | 全表與 23 站物理範圍 <br> <code>d3_weather_physical_bounds</code> | PASS | PASS | 全表異常 0 個觀測值 |
| D3 | 測站類型與氣溫 <br> <code>d3_weather_station_class_consistency</code> | PASS | PASS | 0 站異常 |
| D4 | 逐站降雨與氣溫 MAE <br> <code>d4_weather_auto_vs_recovery</code> | WARN | PASS | 5 站有重疊日 → 5 站有重疊日，略過 18 站 |
| D4 | 寶二回補與日表 <br> <code>d4_reservoir_backfill_vs_bao2</code> | PASS | PASS | 差異超過 2 pp 共 0/3 筆 → 差異超過 2 pp 共 0/5 筆 |
| D4 | 寶二回補與 CQD 週表 <br> <code>d4_reservoir_vs_cqd_weekly</code> | WARN | WARN | 差異超過 2 pp 共 11/205 筆 |
| D4 | 八庫回補與歷史表 <br> <code>d4_reservoir_backfill_vs_public</code> | WARN | WARN | 差異超過 2 pp 共 874/4148 筆，可能含 public 2016–2017 日期錯位或 2021-01-22 舊錯 |
| D5 | 新聞發布時間可信度 <br> <code>d5_news_timestamps</code> | PASS | PASS | 異常時間 0 項 |
| D5 | 內容雜湊與同日標題重複 <br> <code>d5_news_duplicates</code> | WARN | PASS | 重複雜湊 0 筆，同日同園區標題 198 筆 → content_sha256 雜湊重複（實質重複）0 筆，同日同園區同標題 198 筆（可能為不同媒體轉載或來源更新） |
| D5 | 長期工程新聞干擾 <br> <code>d5_news_infra_noise</code> | WARN | PASS | 需複核 7 篇 → 需複核 0 篇 |
| D5 | 5×5 分數、燈號與評估日 <br> <code>d5_matrix_5x5_integrity</code> | PASS | PASS | 錯誤 0/24 筆，日期一致 |
| D6 | 設定檔與資料庫覆蓋 <br> <code>d6_config_db_parity</code> | PASS | PASS | 有資料的關鍵水庫 8/8，測站 23/23 |
| D6 | GIS 站號與官方集水區 <br> <code>d6_gis_watershed_containment</code> | PASS | PASS | 站號一致，集水區內 23/23 |
| D6 | v4、v5 摘要及 v5 站集 <br> <code>d6_model_summaries_validity</code> | PASS | PASS | 合法摘要 2/2，v5 使用 11/11 站 |
| D6 | 即時 API 健康狀態 <br> <code>d6_api_live_health</code> | PASS | PASS | HTTP 200，ok=True |
| D7 | 20260920 保護區 SHA256 <br> <code>d7_protected_manifest_20260920</code> | PASS | PASS | 雜湊相符 22/22 |
| D7 | v2 實驗完成旗標 <br> <code>d7_v2_completed_flags</code> | PASS | PASS | 非空旗標 2/2 |
| D7 | 模型登錄與品質檢核 <br> <code>d7_model_registry_status</code> | PASS | PASS | 登錄 12 筆，QC 通過 12 筆 |

## **三、已修復之關鍵根因與處置**

**水庫每日更新。** 基線中寶山（22）缺 4 日，其餘各庫缺 3 日。依回補紀錄，缺口集中在年底多庫同步漏收，寶山另缺一日。於 `fetch_wra_official_backfill.py` 保留原回補方式並新增 `--recent-days 7`，由每日流程重抓近期官方資料。複驗以庫別及日期核對，8/8 庫新鮮度合格，全期與分界後缺口均為 0。重抓範圍含既有日期，寫入列數不能當作補齊的庫日數。

**農業氣象站。** 先前回補流程漏判 `stn_type=agr`，影響 72D080 桃改五峰分場及 C2D790 石鹿。依專案紀錄，修正已於基線前完成（`e7aadc3`），兩站均納入每日更新。因此基線與複驗的 23 站新鮮度皆為 PASS，歷史覆蓋率另由 D2 判讀。

**公關新聞。** 長期供水工程與防減災宣導曾被賦予即時影響等級。基線列出的 ID 為 1852、1860、1865、1879、3213、3235、3284。處置時清空 `impact_level`、`impact_light`，標記 `impact_source='filtered_long_term_infra'` 並保留原列。複驗待複核篇數由 7 降至 0。

**規則誤報。** 同日同園區同標題仍有 198 筆，內容雜湊重複為 0 筆。標題相同可能源於轉載或更新，故以 `content_sha256` 判定內容重複。氣象對帳則區分無重疊資料與觀測值不一致。排程心跳另有取樣時差，基線 `age_sec` 為 -0.986696，摘要顯示 0 秒，複驗為 3.080096 秒。兩次快照不足以判定曾經停機。

## **四、剩餘 6 項 WARN 之實證說明與口試重點**

### **D2｜整月缺測與部分月份**

**測站整月缺口（OFFICIAL_LIMITATION）。** 合併後唯一缺月為 C0D760 大坪苗圃 2025-03。CODiS 重抓回應 HTTP 200，`metadata.count=0`、`data=[]`，且 `recovery.weather_daily` 同月也無資料。可確認官方未提供該月觀測，無法僅憑空回應判定停測原因。未驗證缺口為 0，原缺月仍列計。口試時可由缺口仍存在說明處置方式，保留缺測，不填零、不內插、不偽造觀測。

**不足 20 天的站月。** C0V820 小林 2018-12 有 12 天，C2D790 石鹿 2026-03 有 16 天，均屬設站首月。排除首月後，合併資料不足門檻者為 0，automation 單表仍有 C0D760 在 2025-04 僅 6 天。此警示反映單表覆蓋不足，與前月整月無資料分列。合併後達門檻也不代表逐日齊全。

### **D3｜物理邊界與相鄰日變動**

**水庫越界值。** WRA 的 44 筆負值依匯入紀錄均屬永和山（49），已標記 `qc_flag='negative'`。原值保留供追溯，分析層排除。複驗已隔離 44 筆，未隔離 0 筆，另有官方標記空值 819 筆。口試時應區分「有當日紀錄」與「有可用蓄水率」，庫日缺口歸零不表示每列都能用於訓練。

**相鄰日蓄水率跳動。** 警示由 79 次降至 22 次，其中 WRA 庫號 39 有 11 次，庫號 22 最大變動達 100 pp。應優先核對原始觀測時點、同期降雨與入流。報表未提供逐次成因，不能直接判為錯值，也不據此平滑序列。

### **D4｜跨來源對帳**

**寶二與 CQD 週表。** 205 筆重疊觀測中有 11 筆差異超過 2 pp。依報表所載先前稽核，這些差異方向一致，WRA 低於 CQD 2.09–2.88 pp。有效容量分母與觀測時點是待核對的假說。口試時應說明偏差方向及適用樣本，避免將其推廣為全期固定校正量。

**WRA 與 public 舊表。** 4,148 筆重疊觀測中有 874 筆差異超過 2 pp。唯讀舊表 `public.reservoir_daily` 已知有 2016–2017 年日期錯位及 2021-01-22 異常，尚無逐筆證據將全部差異歸因於此。正式訓練與服務統一採用 `automation.wra_reservoir_official_backfill`，舊表僅供對帳。

**氣象對帳的證據界線。** C0D550、C0D760、C1D410、C1D420、C2D790 的雨量 MAE 均為 0。C1D410、C1D420 的氣溫配對數為 0，故 `tx_mae=null`，其餘可計算的氣溫 MAE 均為 0。另有 18 站無 recovery 對照。這些結果支持重疊觀測一致。缺月處置採零偽造、零內插，兩份報表本身無法單獨證明全部歷史資料的產製過程。

## **五、每日 22:30 自動化監控架構**

`run_daily_pipeline.py` → `data_health_check.py` → 後台 `GET/POST /api/data-health` → 紅綠燈面板

每日流程納入水庫近期回補與氣象站更新，健康檢查彙整各維度狀態及明細，後台透過 GET 讀取結果、POST 觸發複驗。面板以綠燈表示 PASS、黃燈表示 WARN、紅燈表示 FAIL，SKIP 另列。追查時應同時查看檢查時間、來源最新日與缺口明細。

複驗時排程已啟用，下一次執行時間為臺北時間 2027-01-01 22:30。最近 7/7 次爬取成功。當日上午複驗反映當時狀態，當晚執行結果仍須以後續紀錄確認。

## **六、三模型分工與不可觸碰紅線確認**

**分工界線。** 本次由 Codex（`gpt-6.3-astra`，依任務指定名稱）負責報表核對與附錄撰寫。建議由 MiniMax M4（`mcode`）複核回補程式與排程參數，Gemini 獨立審閱統計解讀與口試論證。兩份 JSON 未記載模型執行履歷，後兩項分工尚無簽核依據。

| 保護範圍 | 複驗證據與結論 |
|---|---|
| `20260920` 封存區 | SHA256 清單 22/22 相符，清單涵蓋檔案完整。 |
| `v2`–`v5` | v2 完成旗標 2/2 非空，模型摘要 2/2 合法，v5 使用 11/11 站，模型登錄 QC 通過 12/12。各版本均維持保護，檢查結果限於上述項目。 |
| `public.*`、`recovery.*` | 僅作歷史對照，禁止回寫。跨來源差異保留供稽核，報表未提供全庫異動紀錄。 |

本次文件作業僅讀取指定報表，未進入受保護目錄，未改動模型、封存資料或資料庫。