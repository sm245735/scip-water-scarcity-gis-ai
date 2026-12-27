# Autonomous Research Session — 2026-09-22

本對話跨2026-09-20 UTC至2026-09-21 UTC，使用者續行後最後產物日期採Asia/Taipei 2026-09-22。
先前階段進度另見 `research_progress_20260921.md`，最終以本文件及20260922目錄為準。

# Executive Summary

完成一輪「來源盤點 → hourly pilot → 官方證據 → sensitivity counts → 日期異常 → selection bias →
乾旱設計 → train-only持續性診斷 → 測試與本機提交」。沒有训练任何研究模型或建立v3。

**P0已具可重現pilot，不是全量完成。** 原始3424個starred欄位全部有inventory；
去來源重複／連至正式snapshot後3407欄位，只有44欄位（7站13日）取得逐時驗證。
因此不能由此宣稱星號「通常」只缺幾小時，更不能訂可用threshold。

**重大安全事故：** 下載子代理違反指示，覆寫後刪除既有
`data/recovery/cwa_downloads/72D080_last_page.html`。目前無bit-exact副本可恢復。
此事故由本session負責，不以「測試通過」掩蓋。詳見Safety Confirmation。

# Commits

工作區沒有`.git`。後找到既有本機mirror `/tmp/opencode/thesis-publish`（HEAD `044264c`），
只讀比對確認tracked內容相符，保留它不變。新建**隔離本機clone**：

```
Git directory: /tmp/opencode/thesis-audit-20260922/.git
Explicit work-tree: /mnt/d/master_thesis/scip-water-scarcity-gis-ai-main
Branch: audit/autonomous-20260922
Base: 044264c
```

研究實作commits：

| Commit | 內容 |
|---|---|
| 81e170a | CWA hourly下載、官方證據、starred稽核、count-only情境、安全hash與測試 |
| 78e9128 | observation_time稽核、來源追溯、日期分量假說與測試 |
| f9efe0d | selection-bias、乾旱hold-out設計、train-only持續性分析與測試 |

包含本文件的最後docs commit及所有完整hash，記於
`data/recovery/session_handoff_20260922/local_commits.txt`。
可攜commit bundle：同目錄 `changes.bundle`（含base以後commits，需base歷史）。
**没有 push、merge、rebase，也沒有將工作區接到臨時.git指標。**

前次工作已存在、但mirror未追蹤的`src/recovery/cwa_quality_audit.py`、其test與CWA品質稽核文件
未混入本次commit。本次hourly/scenario程式會使用該既有helper；僅從舊mirror+bundle建新環境時
需一併保留這項前置檔案，而非假設bundle自帶整個資料工作區。handoff的`prerequisites/`
另有該helper及原test的只讀封存副本與hash，供重建核對。原始資料與大型產物亦不在Git內。

# Research Findings

## 1. 星號官方與empirical證據

- 本地原有CWA資料是日聚合，不是逐時。重用既有Playwright選站工具後才取得hourly。
- 官方PDF Readme Ver.2026.3.27定義T/x/&/V///--，沒有完整星號規則。
- 官方UI保存檔有`mark_empty: 缺漏值註記*`。
- 另保存官方 `https://codis.cwa.gov.tw/Common/global.js?06231715`：
  `SpecialVal`在缺漏註記開啟且相應`…f > 0`時加入星號前綴。
  這是**官方顯示機制的直接證據**，但不能把f當缺測小時數，亦無最低可用率規範。
- 開關關閉可能隱藏星號；無星號不是完整率證明。
- PP01 13個purposeful pilot均與已知numeric sum相符；此和不是全天真實降雨。

| 站／日 | PP01 | numeric hours | 缺少numeric slots | 說明 |
|---|---|---:|---:|---|
| 72D080 / 2018-01-01 | *0.0 | 23 | 1 | 有效降雨均0，但缺時未知 |
| 72D080 / 2017-04-11 | *0.5 | 11 | 13 | X；缺54.17%，反例否定「必定僅缺1–2小時」 |
| 72D080 / 2016-02-05 | *5.0 | 23 | 1 | observed_partial_sum=5，不是true_daily_total |
| C0D580 / 2016-01-26 | *0.0 | 23 | 1 | &累積至後續；時間覆蓋未確認 |
| C0D550 / 2020-03-08 | *0.0 | 20 | 4 | &；16.67% slots非numeric |
| C0D550 / 2020-05-07 | *0.5 | 23 | 1 | & |
| C0D550 / 2022-05-03 | *5.0 | 23 | 1 | & |
| C0D760 / 2026-04-07 | *12.0 | 23 | 1 | & |
| C1D410 / 2026-04-02 | *9.0 | 23 | 1 | &；雨量站只有Precp欄 |
| C1D420 / 2026-01-21 | *2.5 | 22 | 2 | & |
| C1D420 / 2026-01-22 | *1.5 | 23 | 1 | & |
| C2D790 / 2026-03-16 | *0.0 | 15 | 9 | --；37.5%，設站起日的部分日覆蓋 |
| C2D790 / 2026-04-16 | *1.0 | 23 | 1 | -- |

4個`*0.0`例子中有效降雨全0為4/4，但不能推論缺時也無雨。
各類平均缺測、median/P90/P95在`starred_pp01_summary.csv`；n多為1–4，不作母體推論。
PP01 selected日母體829日，pilot只有13日。完整率分布中未抓的日期明列unknown，不當24小時皆missing。

重要不吻合：72D080 2018-01-01 TX01日`*12.8`，hourly mean=12.695652，差-0.104348；
超過顯示精度±0.05，因此保留False。可能統計方式／資料修訂不同，未證實，不放寬容差。
WD01映射WS風速；但hourly WS是整點前10分鐘平均，daily aggregation尚未確立。
TX02日絕對最高溫也不以hourly點觀測max冒充。兩者只產diagnostics，不宣稱daily equality。

## 2. Count-only sensitivity（最終20260922版）

所有情境 candidates=7306、storage-window排除857，維持station history、原視窗、原split。

| 情境 | weather排除 | target排除 | kept | h7 train/val/test | h14 train/val/test |
|---|---:|---:|---:|---|---|
| Strict | 5323 | 19 | 1107 | 366/111/79 | 354/118/79 |
| S1 pilot≤5% | 5323 | 19 | 1107 | 366/111/79 | 354/118/79 |
| S2 pilot≤10% | 5323 | 19 | 1107 | 366/111/79 | 354/118/79 |
| S3 pilot≤20% | 5323 | 19 | 1107 | 366/111/79 | 354/118/79 |
| S4 未驗證numeric上限 | 2361 | 55 | 4033 | 1403/256/366 | 1381/261/366 |

S1/S2/S3分別只在記憶體暫保留17/17/19個有對照且符合條件的欄位；無證據者仍missing，
WD01/TX02無公式證據者及hourly含`&`者不保留。S4暫保留3407欄，僅上限估計、不是批准政策。
無改寫weather、無輸出新模型資料集、無訓練。舊20260921_r3曾得1133，因未隔離`&`風險而被新版取代。

## 3. Observation-time mismatch

- 總3757列，mismatch=268；向前34、向後234。
- offset：-4=228，-2=1，-1=5，+24=4，+26=15，+27=14，+3752=1。
- 按data_date年：2016=157、2017=105、2019=1、2020=2、2023=3。
- 268/268的legacy observation_time（解析後）與storage_rate均和snapshot相同，異常在原匯出已存在。
- 「減4日、但只取日而保留原年月」模式符合258/268，10筆不符合。
  **不是已確認root cause，也不可逆套修日期。** 現有parser未找到該實作，缺mutation log。
- 本地WRA HTML對照是10個unique XLS(HTML)來源加10個已抽取複本，不是20個獨立證據。
- 2014–2015僅bounded文字／檔案inventory；ZIP內部與部分Excel未深入，不能宣稱不存在。
  搜得的水情預警事件表不是structured daily storage，未merge。

## 4. Selection bias與乾旱設計

2024–2025每horizon為79/731 usable（10.807%），excluded652。
target平均storage：h7 usable **62.7446%**、excluded **89.4214%**；
h14 usable **61.3035%**、excluded **89.5960%**。日曆代表性顯著有限，但未由此推斷指標偏誤方向。
2025只保留h7=1、h14=3個target日；其餘大多来自2024（78/76）。
天氣比較逐項列出observed/missing分母，缺值不填0；target-day天氣僅作回顧性分析，不加入feature。

strict storage<30%日數：2019=17、2021=150、2024=1、2026截至4/14=22；其餘所列年為0。
v2 val/test retained<30%仍為0，不能聲稱已驗證乾旱預警。
三種hold-out先定義而未訓練，並purge origin早於前split標籤截止日的樣本：

| 方案 | train/val/test年份 | h7 train/val/test | h14 train/val/test | test<30% h7/h14 |
|---|---|---|---|---|
| A | 2016–19 / 2020 / 2021 | 38/41/158 | 35/39/158 | 121/115 |
| B | 2016–18 / 2019 / 2020–21 | 27/11/203 | 25/10/201 | 121/119 |
| C | 2016–19 / 2020 / 2021–22 | 38/41/283 | 35/39/276 | 121/115 |

早年train太少是重要限制。2021已在v2訓練看過，只能叫retrospective temporal stress test，
不能追溯聲稱完全untouched test。還需明定資料發布延遲／預報發出時間。

## 5. Persistence診斷（只讀train）

全strict train(2016–2022) exact-calendar storage pairs：
lag1 r=0.999162(n2272)、lag7 r=0.981508(n2234)、lag14 r=0.940643(n2198)。
保留train樣本則h7 r=0.990334(n366)、h14 r=0.970577(n354)。
說明storage level有強持續性；不能直接证明h14 test優勢的原因或LSTM只是persistence。
保留train的<30%比例33.06%/33.62%，不是把2021子集的73–75%誤當整個train。
已寫storage-only/weather ablation與delta-target之預先固定設計，沒有執行模型。

# Data Changes

新增／最終引用：

```
data/recovery/cwa_hourly_downloads/               # 13份新raw CSV及sidecars、log、diagnostic DOM
data/recovery/starred_hourly_audit_20260922/       # 全3424 raw cells、13日pilot、summaries、XML tests、安全hash
data/recovery/starred_quality_scenarios_20260922/
data/recovery/cwa_official_evidence_20260921/      # 2份官方PDF、抽取文字、manifest
data/recovery/cwa_frontend_evidence_20260922/      # 官方JS及證據說明
data/recovery/observation_time_audit_20260922/     # 經主審查版及可否證日期模式
data/recovery/selection_design_audit_20260921/     # calendar bias與holdout方案
data/recovery/storage_dynamics_audit_20260922/
data/recovery/session_handoff_20260922/           # Git bundle、commit清單及manifest
```

本次中間版本保留但不推薦引用：starred_hourly_audit_20260921及_r2/_r3、
starred_quality_scenarios_20260921及_r3、observation_time_audit_20260920。
初版starred selected lineage誤用了來源路徑base；r2以後已修正。
初版safety_verification.json的58個missing是/app相對路徑解析錯誤，
不是資料消失；corrected_paths及最終檔944/944均通過。

# Tests

| 類別 | 結果 | 說明 |
|---|---|---|
| 離線recovery/research | **147 passed, 0 failed, 0 skipped** | 最終`offline_tests.xml`可驗證 |
| recovery DB unittest | **5 passed** | 既有Compose recovery工具容器 |
| import-downloads unittest | **6 passed** | 冪等重跑0新增、58 already present |
| source/snapshot/code hash | **944 passed, 0 mismatched** | 922 source +19 snapshot +3 code/schema |
| v2兩次查核間hash | passed | 不假裝這是session開始前就取得的hash |
| browser live pilot | 13日成功 | 其後C0D550三日resume=cache、attempts=0 |
| Git staged diff | check passed | 只加入本次code/tests/docs，沒有raw或secret |

歷史失敗分類：

- **environment failure，已排除**：缺joblib/psycopg；安裝既有指定研究依賴後通過。
- **environment failure，已排除**：Chromium缺libnspr4等；改用現有`/tmp/opencode/browser-libs`後成功。
- **environment/configuration failure，已排除**：主機pytest未指定DB連線，初次3 failed+6 setup errors；
  Compose DB一直healthy，改由既有Compose工具環境測試後全通過，不能記為parser失敗。
- **code defects，已修正**：來源base路徑、unsafe overwrite/resume、空日期UI驗證、validator狀態未檢查、
  hourly/monthly雨量欄辨識、`&`情境、mismatch輸出路徑與方向分類。無未處理的最終測試失敗。
- **external service failure**：本輪未見403/429/captcha阻擋；有遇阻即停的程式防線，不作壓力測試。

未訓練新模型；既有research tests僅測函式／契約，不重跑正式v2訓練。

# Metrics / Counts

核心數字已於Research Findings完整列出，CSV均保留分母與unknown。
不要將3424 raw cells、3407 selected cells、829個PP01日、13個下載日混用。
所有sampling／threshold scenarios只做availability simulation；不是正式資料採用決策。

# Open Questions

1. 官方`f`粒度及每變數日統計公式、缺漏門檻；無星號資料的display設定provenance。
2. `&`累積時間區間是否跨日，未知時不能拆回過去或提升完整率。
3. TX01 pilot不吻合是否因歷史daily/hourly版本修訂或統計規則不同。
4. 如何預先分層抽樣以估計母體完整率（目前purposeful pilot不能代表全體）。
5. 2014–2015尚未充分解碼檢查的本地archives；268日期異常的真正上游寫入流程。
6. 極少train與沒有low-storage validation時，論文應界定regression與drought warning研究目標。

# Blockers

- **需要人工備份資訊**：能否從使用者備份／同步版本恢復遺失的72D080舊HTML。
  本session沒有bit-exact備份，不拿新HTML冒充。
- 工作區缺原Git metadata；本次已以獨立local clone+bundle保存commits。
  正式工作目錄的Git恢復／接回哪一個remote，由使用者後續確認，不在此更動remote。
- P0全量／代表性完整率仍未完成，不能據pilot開啟v3。這是研究證據缺口，不是假裝API封鎖。
- 目前沒有必須提供CWA帳號才能繼續的小量公開下載阻礙。

# Recommended Next Step

先查舊HTML備份並恢復正式Git來源；研究首要是以已鎖定分層抽樣計畫擴大hourly、
同時保留正常值control與daily下載版本資訊，而不是直接去星號重訓。
先追`f`/`&`及TX01不吻合，再產完整率分布與樣本情境。新輸出用新日期／版本目錄。

本輪停止是剩餘context需要保留完整驗收與交接，**不是所有研究工作已完成**。
沒有啟動無法在本輪驗收的大量下載或長模型訓練。

# Safety Confirmation

- 正式`data/recovery/20260920/`未覆蓋：19檔對既有manifest hash全部吻合；code/schema3檔亦吻合。
- 922個已登錄原始source檔與既有content SHA256全部吻合，原始CSV未修改／刪除。
- `recovery_baselines_v2`、`recovery_lstm_v2`沒有重跑或覆蓋；兩次本session查核間逐檔hash相同。
- 沒有以test調參、挑seed、fit scaler或回填feature；test-day比較僅描述性audit，原split未動。
- 沒有push、merge、force-push、shared rebase、刪branch、reset --hard、clean -fd、down -v、修改credential。
- **不能確認「完全沒有破壞來源」：代理確實覆寫後刪除了舊HTML。**
  代理回報刪除UTC2026-09-20T16:38:19，原316828 bytes／mtime2026-09-20 07:25:12 +08:00。
  舊PNG仍在；新`cwa_hourly_downloads/_html_snapshots/`不是復原檔。
  原helper可能append legacy log的副作用亦已在新wrapper隔離。主代理已禁止代理再操作來源。
  因此本session有一項未恢復的安全事故，不能給出「所有安全限制均滿足」的驗收結論。
