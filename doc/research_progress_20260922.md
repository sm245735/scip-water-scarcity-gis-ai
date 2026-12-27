# 自主研究續行進度：2026-09-22（Asia/Taipei）

## 本輪完成

- P0 擴至 **7 個研究站、13 個站日、44 個 starred cells**。所有指定 PP01 類別均至少有 pilot 日。
- 加入 rain-only hourly CSV 支援；必須有 `觀測時間(hour)`，拒絕把只有01–24日的月報誤認逐時。
- 逐時 provenance 同時查 station/date/status/SHA256 與實際表格，不只相信 sidecar 的成功標籤。
- 明確區分 numeric slots 與時間完整率。遇到 hourly `&` 的 starred 日值不進 evidence-gated S1–S3。
- 新增官方 `Common/global.js` 的 SpecialVal 明文程式證據，含原始JS與完整下載manifest。
- P4 經主審查修正後重產於20260922目錄，另測日期分量假說：258/268符合，10不符合；不修改日期。
- P5 selection-bias 與P6三種hold-out已有機器可讀counts；P7只做train-only持續性診斷。
- 最終離線 recovery/research 測試 **147 passed**；DB/冪等測試透過既有Compose **11 passed**。
- 原始來源與正式snapshot/code SHA256驗證 **944/944 passed**。兩次驗證之間v2各檔hash完全一致。

## 新發現與優先序

1. 官方UI標籤與SpecialVal連起來：缺漏註記開啟且`欄位f > 0`才加星號。
   因為關閉開關可隱藏標記，不能把無星號直接等同沒有缺漏；後端f的粒度仍未知。
2. 13個目的性PP01例子，missing numeric slots有1、2、4、9、13小時。
   所有13例的已知數值和與日starred值一致；其中8例有`&`，不是可自動採用的證據。
3. 72D080 2018-01-01 TX01：日`*12.8`但逐時平均12.69565，不在±0.05內；保留不吻合，不改容差。
4. S1–S3最新均1107；舊r3的1133忽略了`&`時間覆蓋風險，**不作最終結論**。
5. 原本認為無Git；後在`/tmp/opencode/thesis-publish`發現鏡像history，tracked內容與工作區一致
   （主要只有檔案mode差異）。使用隔離clone及明確work-tree建立本機commits，不改原mirror。

## Local commits（研究實作）

- `81e170a` — audit: 驗證 CWA 星號逐時證據並加入唯讀樣本情境
- `78e9128` — audit: 追溯寶二觀測日期異常並驗證日期分量假說
- `f9efe0d` — audit: 量化樣本選擇偏差並設計時序合法乾旱保留集
- 最終交接文件commit及完整commit清單見 `data/recovery/session_handoff_20260922/local_commits.txt`。

## 未解決／風險

P0是可重現的pilot稽核，不是全量完整率調查；44/3407 selected star cells有逐時對照。
仍無門檻採用決策；S4=4033只是假設上限，不是候選正式資料集。
P3僅本地bounded盤點，未全面解壓ZIP或解碼所有Excel，不能宣稱2014–2015完全不存在。
下載子代理造成的既有72D080 HTML快照遺失仍未恢復；詳見session報告。
不繼續大批下載、重訓或建立v3；本輪剩餘context用於完整驗收、保存與交接。
