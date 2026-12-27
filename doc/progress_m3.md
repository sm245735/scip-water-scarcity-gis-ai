# Milestone 3（v3 三園區重訓與儀表板深度精進）進度報告

- 日期：2026-12-27
- 實際呼叫外部代理：`gpt-6.3-astra`（獨立審計，產出 `doc/astra_audit_m3_v3.md`）、`mcode`（MiniMax M4：v3 儀表板精進、`tests/automation/test_m3_v3.py`、本報告）

## 一、資料快照與完整性稽核

- 不可變 v3 快照：`data/research/v3_20261227/snapshot/`（9 檔 SHA256 `manifest.json` 測試全過）。
- 水利署官方 API 回補：`automation.wra_reservoir_official_backfill` = **12,264 列**（未改動 `public.reservoir_daily`）。
- 氣象署 CODiS 全抓版：`automation.weather_daily` = **144,103 列**（審計檔 `station_count=38`，高山三站保留合法負溫合計 **415 筆**：C0H9C0 230、C0H990 164、C0T790 21）。
- 新聞通報與風險矩陣：`automation.news_bulletins` = **688 列**；`risk.matrix_5x5_daily` = **24 列**。
- 時間截斷重播（`end_to_end_replay_check.json`）：寶二在 `2018-06-30`、`2021-01-25`、`2024-05-15` 三切點 `bit_exact_all = true`（22 欄位）。
- CQD 161 筆差異追蹤（`cqd_161_resolution.csv`）：`unresolved_quarantined` 116、`resolved_within_2pp` 38、`cqd_source_outlier` 7（**不得**宣稱 161 筆全數修復）。
- 保護區稽核（全數完好）：
  - `data/recovery/20260920/manifest.json`：**22/22 SHA256 吻合**
  - `recovery_baselines_v2/COMPLETED.flag` 與 `recovery_lstm_v2/COMPLETED.flag`：皆存在未變動
  - PostgreSQL `public.reservoir_daily` = **420,784 列**、`recovery.weather` = **69,785 列**

## 二、WSL TF 2.11 全 7 特徵 v3 重訓結果（單位：RMSE / MAE，pp）

- 環境：WSL Python 3.10.12（numpy 1.24.2、pandas 1.5.3、scikit-learn 1.3.2、tensorflow 2.11.0）；訓練 2016–2022、驗證 2023、測試 2024–2025、seed=42、視窗 14 天。

| 園區 | 預測期 | 樣本數 train/val/test | Persistence 測試 (RMSE / MAE, pp) | Ridge 測試 (RMSE / MAE, pp) | Random Forest 測試 (RMSE / MAE, pp) | LSTM 測試 (RMSE / MAE, pp) |
| --- | --- | --- | --- | --- | --- | --- |
| 北科・寶二 | h7 | 516 / 116 / 108 | 5.0612 / 3.3780 | **3.6973 / 2.8251（最佳）** | 6.0195 / 3.9940 | 4.3472 / 3.5237 |
| 北科・寶二 | h14 | 508 / 123 / 108 | 7.3619 / 5.0193 | 7.4278 / 6.4363 | **6.8897 / 4.8595（最佳）** | 7.7067 / 6.3193 |
| 中科・鯉魚潭 | h7 | 2168 / 315 / 53（min2_fallback） | 2.4427 / 2.3501 | **1.0565 / 0.9277（最佳）** | 2.1494 / 1.1586 | 1.7344 / 1.3001 |
| 中科・鯉魚潭 | h14 | 2160 / 316 / 59（min2_fallback） | 5.2308 / 5.0397 | **2.3589 / 1.8468（最佳）** | 3.3204 / 2.2431 | 13.1259 / 12.5876 |
| 南科・曾文 | h7 | 708 / 142 / 118 | **4.0226 / 3.1506（最佳）** | 6.0311 / 4.6871 | 6.9655 / 5.4930 | 7.9148 / 5.8601 |
| 南科・曾文 | h14 | 708 / 135 / 125 | **7.1991 / 5.4065（最佳）** | 11.5468 / 9.2566 | 13.7663 / 10.5367 | 9.3231 / 7.1983 |

## 三、選項 A（Champion / Challenger）登錄現況（`risk.model_registry`）

- **hsinchu h7**：Champion 維持 `recovery_lstm_v2_frozen`（val RMSE `4.1879 pp`）；`v3_7feat_ridge_20261227`（val RMSE `4.3710 pp`）留守 challenger（退步不接班）。
- **hsinchu h14**：Champion 維持 `recovery_lstm_v2_frozen`（val RMSE `5.7080 pp`）；`v3_7feat_lstm_20261227`（val RMSE `6.3885 pp`）留守 challenger（退步不接班）。
- **central h7**：晉升 `v3_7feat_ridge_20261227`（val RMSE `2.8590 pp`），取代無指標 Phase A 基準。
- **central h14**：晉升 `v3_7feat_ridge_20261227`（val RMSE `4.8901 pp`），取代無指標 Phase A 基準。
- **southern h7**：晉升 `v3_7feat_random_forest_20261227`（val RMSE `5.7654 pp`），取代無指標 Phase A 基準。
- **southern h14**：晉升 `v3_7feat_persistence_20261227`（val RMSE `12.2826 pp`），取代無指標 Phase A 基準。

## 四、GPT-6.3 Astra 獨立審計（`doc/astra_audit_m3_v3.md`）

- 總體判定：**有條件通過**。
- 論文撰寫必須誠實揭露的四大限制：
  1. **2021 百年大旱回測不可宣稱提早 33 天預警**：三園區列出的警報日期皆晚於事件日期、`n_warnings=0`，且 2021 年落在主實驗訓練集內。
  2. **寶二 v2/v3 測試集日期不同，不可直接歸因修復**：`v2_reference` h14 測試樣本 79 筆、v3 主實驗 108 筆，無法僅憑排名變化證實由修復造成。
  3. **ONI 30 天滯後未證實穩定增益，不加固定 ENSO 乘數**：`oni_source=null`，`storage_weather_oni` 實驗缺漏，保留為未來待驗假設。
  4. **保守接班策略與選擇偏誤**：Astra 建議寶二 h7 Ridge 有條件晉升、h14 暫留 Persistence（RF 列優先候選）；中科測試樣本僅 53–59 天且有選擇偏誤（寶二與中科測試集 0% 低於 30% 事件），不可宣稱已充分驗證乾旱機率校準。

## 五、儀表板深度精進與 Playwright 前後對照

### 地圖儀表板（`臺灣北・中・南科學園區水資源風險監控儀表板.html`）

| 檢查項目 | `playwright_audit_before.json` | `playwright_audit_after.json` |
| --- | --- | --- |
| Console / Page 錯誤 | 0 / 0 | 0 / 0 |
| 外部 CDN | 0 | 0 |
| 不安全連結 | 1 | 0 |
| 互動式 SVG 時序與模擬器（What-If） | false | true（`2/ 25 分` → `25/ 25 分` → 重置 `2/ 25 分`，`reset_matches=true`） |
| 離線匯出按鈕（JSON/CSV） | false | true（`risk_summary_all.json`） |
| 無障礙 `role="tablist"` / `ESC` 關閉圖層 | false / false | true / true |
| 桌面／行動版溢出與重疊 | false / 0 衝突 | false / 0 衝突 |

### 論文資料儀表板（`論文資料視覺化儀表板.html`）

| 檢查項目 | `playwright_audit_before.json` | `playwright_audit_after.json` |
| --- | --- | --- |
| 外部 CDN | 1 | 0（Chart.js 已離線內嵌） |
| 行動版 390px 溢出 | true（424px） | false（390px） |
| 統計表數量 | 7 | 10（新增 WRA 回補、CODiS 全抓、v3 三園區結果表） |

## 六、單元測試驗證與待辦

- 單元測試（`python -m unittest tests/automation/test_m1_gates.py tests/automation/test_m2_gates.py tests/automation/test_m3_v3.py -v`）：**64/64 PASS（0.045s）**。
- 待使用者選填：`data/automation/human_gold_25.csv`（25 篇分層抽樣人工親標表單，供論文第五章信度驗證使用）。
- 後續可精進項目：補齊同測試日期消融、修正 2021 事件／警報配對定義與獨立滾動回測、補跑 `storage_weather_oni` 實驗、追查高山站 `C0H9C0` 70 筆負溫流失原因。
