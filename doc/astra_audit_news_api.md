## GET `/api/news` 唯讀安全快速審計

**總結：有條件通過。未發現 P0／P1，另有 2 項 P2 改善建議。**

| 審計項目 | 結果 | 說明 |
|---|---|---|
| SQL 注入防護 | ✅ 通過 | 動態字串均經 `db_bridge.sql_lit()` 處理 |
| 數值 SQL 拼接 | ✅ 通過 | `limit`、`offset` 經 `int()` 轉型後拼接，無直接注入風險 |
| ILIKE 跳脫 | ✅ 通過 | 依序跳脫 `\`、`%`、`_`，明確指定 `ESCAPE` |
| 參數白名單 | ✅ 通過 | `park`、`source_type` 均有白名單驗證 |
| 未登入攔截 | ✅ 通過 | 預設 `AUTH_REQUIRED=True`，未登入回傳 401 |
| 強制改密 | ✅ 通過 | `must_change_password=True` 回傳 403 |
| RBAC 權限 | ✅ 通過 | `view_dashboard` 允許 `admin`、`user` |
| `limit` | ✅ 通過 | 預設 40，限制 1～100 |
| `offset` | ⚠️ 有條件通過 | 僅限制 ≥ 0，未設上限 |
| `q` 長度 | ✅ 通過 | 去除首尾空白後截斷至 80 字元 |
| JSON 解析 | ✅ 通過 | 使用 `json.loads()`，僅接受字典結果 |
| 查詢逾時 | ✅ 通過 | `_psql()` 設定 30 秒逾時 |

### 風險與改善建議

- **P0：無。**
- **P1：無。**
- **P2-01（L1956）**：`offset` 無上限，大量深度分頁可能增加資料庫負載。建議上限 10,000。
- **P2-02（L2012–2016）**：查詢失敗直接回傳原始 `output`，可能洩漏資料庫內部錯誤資訊。建議對外回傳通用錯誤，詳細資訊留存伺服器日誌。

### 審計前提

- 正式環境須維持 `AUTH_REQUIRED=True`。
- SQL 跳脫判定以 PostgreSQL `standard_conforming_strings=on` 為前提。
- 本次為原始碼靜態審計，已交叉核對 `db_bridge.py`、`auth_service.py`，未執行動態測試。

**全程唯讀，未修改任何檔案。**