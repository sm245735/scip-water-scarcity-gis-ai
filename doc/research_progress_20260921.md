# 自主研究進度：2026-09-21（Asia/Taipei）

## 完成與驗收中項目

1. 本地逐時資料盤點：既有月報 CSV 是逐日，不是 hourly；不得從極值發生時間誤認逐時。
2. 新增逐時日報下載器，沿用 legacy 選站 helper。初始代理版本未通過主審查：
   overwrite、日期空值檢查、HTTP block 檢查、legacy log 寫入等已修補；新增 exclusive-create 測試。
3. 已取得 72D080 三日、C0D580 一日、C0D550 三日的 24-slot 原始逐時日報；仍只是目的性 pilot。
4. 全部 raw starred 欄位重算 = 3424；去來源重複後 = 3407，均可連回正式 snapshot lineage。
5. 官方 Readme/Instruction PDF 已單獨保存、SHA256、UTC access time、文字抽取。
6. count-only sensitivity 程式已實作；Strict 精確重現 7306/857/5323/19/1107。
7. 獨立 mismatch 稽核已取得 268 的分布及 legacy provenance，主審查刪除過度推論與合成時間修正建議。

## 新發現

- 72D080 2017-04-11 `*0.5`：有效降雨 11/24 小時，13 小時為 X，已知和 0.5。
  足以否定「星號必定只缺 1–2 小時」；不代表所有星號的分布。
- 72D080 2018-01-01 `*0.0`：23/24；2016-02-05 `*5.0`：23/24。
- 官方 Readme Ver.2026.3.27 明列 T/x/&/V///--，**未明列星號**。
  既有官方 UI 語言字典確實有 `mark_empty: 缺漏值註記*`，應區分 UI 標籤證據、文件定義與 empirical 證據。
- WD01 對應 WS 風速而非風向。但官方明說 hourly 風速為整點前十分鐘平均，
  因而未將 hourly mean 當成已證實的 daily 風速公式。TX02 絕對最高溫也不以 hourly max 直接重建。
- 初次 source hash 驗證因 /app 與 /workspace 路徑基準混用，出現 58 個假 missing；
  已按 source kind 修正，944/944 checks 通過（19 snapshot、3 code/schema、922 source）。
- 初版 starred audit 的 selected_snapshot 因相同路徑問題低估，r2 已修正：3407。
  初版不刪除；後續引用 r2 或更新 pilot 的 r3，不引用初版 lineage 計數。

## 安全事故（不可省略）

下載子代理覆寫後刪除了既有 `data/recovery/cwa_downloads/72D080_last_page.html`。
代理回報刪除時間 2026-09-20T16:38:19Z；原檔 316828 bytes、mtime 2026-09-20 07:25:12 +08:00。
未找到 bit-exact 備份；不以新 DOM 偽裝還原。既有 PNG 仍在。
舊 helper 可能另有 append legacy log 的副作用；新版本已改為 stdout，不再呼叫 legacy 檔案 log。
不能宣稱所有來源檔案未受影響。正式 snapshot 與 manifest 登錄的 922 個來源內容則已逐一 SHA256 通過。

## 測試與限制

- 下載器與 hourly audit 47 tests passed（第一輪因缺 joblib collection failed，安裝既有研究依賴後通過）。
- mismatch 子代理 32 tests passed，仍須主代理整合驗收。
- 系統 Chromium 缺 libnspr4 等：首次主代理擴大下載失敗屬 environment；
  使用現有 `/tmp/opencode/browser-libs/usr/lib/x86_64-linux-gnu` 的 LD_LIBRARY_PATH 後成功。
- 無 .git；git status / branch / diff / commit blocked。不初始化新 repo、不虛構 commit。

## Priority 調整及下一步

先安全事故 containment / 原資料 hash 查核，再持續只讀統計。P0 全量完整率仍未完成；
P4 與 selection-bias/design 是獨立只讀工作，不需要放寬 star 規則，故可平行降低研究不確定性。
不建立 v3、不重訓、不改 split、不用 test 表現選模型。
後续將新四日納入 r3 pilot，重算 count-only scenarios，完成 selection-bias 與 drought design，最後整合測試與交接。
