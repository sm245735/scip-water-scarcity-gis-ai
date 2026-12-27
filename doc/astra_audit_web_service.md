# 網頁服務系統獨立安全審計報告

**審計日期：** 2026-12-27  
**審計範圍：** 指定之七個檔案  
**審計方式：** 唯讀靜態原始碼與部署配置審查  
**檔案修改：** 無  
**總體判定：🔴 不通過（阻斷正式對外部署）**

目前已具備完整的認證與授權基礎，但仍有密碼生命週期、交易一致性、時序防護及敏感資訊揭露問題。

本次未啟動容器、連接資料庫或執行攻擊測試。以下行號均以實際讀取的檔案為準。

---

## 一、審計結果總覽

| 審計項目 | 判定 | 摘要 |
|---|---|---|
| PBKDF2-SHA256 | ✅ 通過 | 預設 600,000 次 |
| 隨機 Salt | ✅ 通過 | 16 bytes |
| Constant-time 比對 | ✅ 通過 | `hmac.compare_digest` |
| Session token 儲存 | ✅ 通過 | SHA-256 雜湊 |
| Cookie 安全屬性 | ⚠️ 有條件通過 | Secure 取決於部署 |
| 登入失敗鎖定 | ⚠️ 有條件通過 | 5 次、15 分鐘，存在併發問題 |
| 登入時序防護 | ❌ 不通過 | Dummy hash 格式錯誤 |
| SQL 字面值處理 | ⚠️ 有條件通過 | 未全面參數化 |
| 管理員自鎖保護 | ✅ 通過 | 交易內二次檢查 |
| 最後管理員保護 | ✅ 通過 | 表鎖與交易內計數 |
| `update_user` 整體交易一致性 | ❌ 不通過 | 部分決策使用鎖前資料 |
| 密碼雜湊回傳防護 | ⚠️ 有條件通過 | 正常回應安全，例外處理不足 |
| CSRF Session 綁定 | ✅ 通過 | 受保護 POST 有綁定 |
| Host／Origin | ⚠️ 有條件通過 | 未嚴格限制完整來源 |
| 認證閘門 | ✅ 通過 | Compose 強制啟用 |
| 強制變更密碼 | ❌ 不通過 | 未見後端強制限制 |
| RBAC | ✅ 通過 | 路由權限矩陣符合要求 |
| Docker 保護區 | ✅ 通過 | 四處均為唯讀掛載 |
| Docker 非 root | ✅ 通過 | Web 使用 `appuser` |
| Nginx 安全標頭 | ⚠️ 有條件通過 | 基礎標頭完整，未配置 TLS |

---

## 二、P0／P1 阻斷項

**P0：未確認 P0 等級問題。** 此結論不代表已排除所有重大風險。

### P1-01｜強制修改密碼缺乏後端執行

- `admin_server.py:1349、1688–1699、1730–1756`
- `auth_service.py:468–478、1109–1139`

系統具備 `must_change_password` 欄位，但認證閘門未依此欄位限制一般功能。前端提示無法代替後端授權控制。

**修復建議：** 在共用認證閘門強制檢查，僅允許查詢自身資訊、修改密碼及登出，其他操作回傳 `403`。

### P1-02｜初始管理員密碼輸出至日誌

- `auth_service.py:463–472、513–524`
- `compose.web.yaml:24–26`

當未設定初始密碼時，程式會產生密碼並輸出至 stdout，可能被容器日誌及集中式日誌系統保存。

**修復建議：** 使用 Docker Secrets 或受控的初始化程序，禁止輸出明文密碼。若曾使用此初始化流程，應輪替初始憑證。

### P1-03｜密碼更新與 Session 撤銷缺乏交易原子性

- `auth_service.py:615–625、719–744`
- `auth_service.py:1124–1136、1232–1242`
- `db_bridge.py:305–326`

密碼更新、Session 撤銷及登入建立 Session 分別執行，未形成完整的交易一致性保證。

**修復建議：** 將密碼更新與撤銷納入同一資料庫交易，登入建立 Session 時重新確認帳號與憑證狀態。可增加憑證版本欄位管理既有 Session。

### P1-04｜`update_user` 仍存在 TOCTOU 一致性問題

- `auth_service.py:979–1019、1022–1068`

交易內確實重新檢查自鎖及最後管理員條件，但以下資料仍在取得表鎖前決定：

- 原始角色及啟用狀態。
- 未指定欄位的預設回寫值。
- `role_changed`、`deactivated`、`revoke_all`。

因此無法認定整個更新流程已消除競態。

**修復建議：** 取得鎖後重新讀取目標及操作者狀態，在同一交易內完成授權確認、欄位更新與 Session 撤銷。

### P1-05｜正式部署缺乏強制安全傳輸

- `admin_server.py:1418–1439`
- `nginx.conf:9、34`
- `compose.web.yaml:28、57`

目前 Nginx 僅監聽 HTTP，`COOKIE_SECURE=auto` 依賴轉送協定。預設綁定本機降低暴露範圍，但尚不符合直接公開部署要求。

**修復建議：** 對外部署前配置 HTTPS、強制 `COOKIE_SECURE=true`，並確認 TLS 終止代理與可信任轉送標頭設定。

---

## 三、密碼與 Session 安全

| 檢查 | 程式位置 `auth_service.py` | 結果 |
|---|---|---|
| PBKDF2 預設次數 | 86、180–188 | ✅ 600,000 |
| Salt | 92、181 | ✅ `os.urandom(16)` |
| 密碼比對 | 223–226 | ✅ Constant-time |
| Token 隨機性 | 719–720 | ✅ `token_urlsafe(32)` |
| Token 雜湊 | 312–316 | ✅ SHA-256 |
| Session 到期及撤銷 | 782–797 | ✅ 有檢查 |
| 登入鎖定 | 98–101、682–697 | ✅ 5 次／15 分鐘 |
| Dummy hash | 200–204、588–590、629 | ❌ 格式不一致 |

**P2：時序防護失效。** `_DUMMY_STORED_HASH` 與正式密碼格式不一致，無法完成預期的 PBKDF2 計算。停用及鎖定帳號亦有不同的回應流程。

建議使用有效的固定 Dummy hash、統一外部失敗訊息，並限制正式環境降低 PBKDF2 次數。`auth_service.py:147–157` 目前允許環境變數降至 1,000 次。

參考 [OWASP Authentication Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html)。

## 四、SQL 與敏感資料

- `db_bridge.py:68–126` 有集中式 `sql_lit()`，處理單引號、NUL、非有限數值及不支援型別。
- `auth_service.py:355–367` 透過 `_lit()` 呼叫上述函式。
- `admin_server.py:2204–2228` 使用外部 `mrg.sql_lit`，該函式實作不在本次七檔範圍內，無法完整背書。
- `db_bridge.py:336–381` 已提供參數化介面，建議統一採用，並審查交易腳本中的動態 SQL。
- `auth_service.py:382–399、868–875` 使用安全欄位白名單，正常使用者回應未見 `password_hash`。
- **P2：** `db_bridge.py:290–301、326` 與 `admin_server.py:1902、2023、2073、2111、2232` 存在原始例外資訊回傳。建議統一回傳錯誤代碼及追蹤 ID，避免將資料庫診斷內容傳給用戶端。

**結論：** 無法保證所有 SQL 均經同一函式，也無法對所有例外路徑承諾永不揭露敏感欄位。

## 五、CSRF、認證與 RBAC

| 路徑／功能 | 未登入 | viewer | analyst | admin |
|---|---|---|---|---|
| `/` | 302 | ✅ | ✅ | ✅ |
| `/api/health` | ✅ | ✅ | ✅ | ✅ |
| `/api/status` | 401 | ✅ | ✅ | ✅ |
| `/api/jobs/run` | 401 | ❌ | ✅ | ✅ |
| `/api/jobs/*/cancel` | 401 | ❌ | ✅ | ✅ |
| 一般模型晉升 | 401 | ❌ | ✅ | ✅ |
| 強制覆寫晉升 | 401 | ❌ | ❌ | ✅ |
| 使用者管理 | 401 | ❌ | ❌ | ✅ |
| 稽核日誌 | 401 | ❌ | ❌ | ✅ |

依據 `auth_service.py:124–130`、`admin_server.py:1688–1699、1730–1803、1832–1869、1982–2157`。

- **CSRF：** `admin_server.py:1477–1488` 使用該筆 Session 的 CSRF token 與常數時間比對，符合要求。
- **P2：** `admin_server.py:1677–1685` 登出位於公開路由，未套用一般 CSRF 檢查。
- **P2：** `admin_server.py:493–514` Host／Origin 採主機名稱白名單，建議限制完整 scheme、host、port。
- **P2：** `admin_server.py:1709–1718` Health 額外揭露 `service`、`auth_required`、`db_mode`，建議公開端僅回傳 `{"ok":true}`。

## 六、Docker 與 Nginx

| 檢查項目 | 行號 | 結果 |
|---|---|---|
| `docker.sock` | Compose 30–41、58–59 | ✅ 未掛載 |
| `20260920` | Compose 32 | ✅ `:ro` |
| `recovery_baselines_v2` | Compose 33 | ✅ `:ro` |
| `recovery_lstm_v2` | Compose 34 | ✅ `:ro` |
| `v3_20261227` | Compose 35 | ✅ `:ro` |
| Web 非 root | Dockerfile 36、45 | ✅ `appuser` |
| `server_tokens off` | Nginx 1 | ✅ |
| 基礎安全標頭 | Nginx 22–25 | ✅ 四項 |

建議後續補強 `no-new-privileges`、移除不必要的 Linux capabilities、唯讀根檔案系統、CSP，以及 HTTPS 部署後的 HSTS。

---

## 七、最終判定

**🔴 不通過，暫不建議正式對外開放。**

| 優先級 | 數量 | 處置 |
|---|---:|---|
| P0 | 0 項已確認 | 尚無已確認的最高等級問題 |
| P1 | 5 項 | 正式部署前完成修復 |
| P2 | 多項 | 下一輪安全強化 |

四個研究保護區、Web 非 root 身分及基本 RBAC 均符合指定要求。建議先完成五項 P1，接著進行交易併發、Session 撤銷、強制改密碼與 HTTPS 整合測試，再重新判定是否通過。

**本次審計全程唯讀，未修改任何檔案。**