# Docker 部署指南 — 水資源供需 GIS／AI 論文系統

本文件說明如何用 Docker 啟動、發布與移交本專案的網頁服務。全文以繁體中文（台灣用語）撰寫，命令可直接複製貼上到 PowerShell／CMD 執行。

---

## 1. 架構總覽

整個系統由四層組成，前端與後端都在容器內執行，資料庫沿用既有 PostgreSQL。

```
┌──────────────┐   HTTP :8780   ┌────────────────────┐   內部 :8000   ┌────────────────────┐   :5432   ┌──────────────┐
│   使用者瀏覽器 │ ────────────► │  Nginx 反向代理      │ ────────────► │  Python Web 應用   │ ────────► │  PostgreSQL   │
│  (Chrome/Edge) │              │  thesis-water-web   │               │  thesis-water-web   │            │ thesis-recovery-db-1 │
└──────────────┘               │  對外僅開 8780      │               │  對外不開 ports   │            │  僅內網可達   │
                                └────────────────────┘               └────────────────────┘            └──────────────┘
                                       ▲
                                       │  保護區：唯讀掛載（:ro）
                                       ▼
                            資料、模型、報告等資料夾（只讀）
```

**重點原則**

| 項目 | 做法 | 原因 |
| --- | --- | --- |
| 對外入口 | 只開 Nginx 的 `8780` | Python 應用不直接暴露，統一由 Nginx 做反向代理、靜態資源與 HTTPS 終端 |
| 資料庫 | `db:5432` 只在 Docker 內部網路可達 | PostgreSQL 不對主機與區網開放埠，避免外部直接連線 |
| 保護區資料 | 以 `:ro`（唯讀）掛載進容器 | 容器內的程式只能讀取資料夾，無法竄改或刪除原始資料與成果檔 |
| `docker.sock` | **絕對不要掛載** | 一旦把 Docker socket 掛進容器，等於交出整台主機的 root 權限，風險極高 |

**本專案刻意不採用的做法**：不把 `docker.sock` 掛載到 Web 容器內，也不讓 Web 容器直接碰 Docker API。所有需要用 Docker 做的事情（例如資料庫重置、容器重建），一律由管理員在主機上以 `docker compose` 指令執行。

---

## 2. 本機一鍵啟動

### 2.1 啟動方式（最簡單）

雙擊：

```
D:\master_thesis\啟動Docker網頁服務.bat
```

批次檔會自動依序：

1. 確認 Docker Desktop 已啟動（必要時等待引擎就緒）。
2. 讀取 `.env.recovery` 與 `.env.web` 兩個環境變數檔。
3. 以 `compose.yaml` + `compose.web.yaml` 合併啟動資料庫與網頁服務。
4. 開啟瀏覽器導向 `http://localhost:8780/`。

若需要自行在命令提示字元執行，等價指令如下：

```powershell
cd D:\master_thesis\scip-water-scarcity-gis-ai-main
docker compose --env-file .env.recovery --env-file .env.web -f compose.yaml -f compose.web.yaml up -d --build
```

### 2.2 登入與修改密碼

* 初始帳密寫在 `.env.web`，請用文字編輯器開啟該檔即可取得帳號與密碼。
* 登入後，點右上角的 **「🔑 改密碼」** 即可**立即更改**初始密碼。請在系統正式上線前完成此步驟，初始密碼視同已外洩。
* 建議做法：每位使用者各自建立帳號，不要多人共用同一組帳密。

### 2.3 停止與重設

停止服務並移除容器（保留資料庫內容）：

```powershell
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml down
```

補充說明：

| 指令 | 效果 |
| --- | --- |
| `down` | 停止並刪除容器、網路，**不會**刪除具名 volume 內的資料庫內容 |
| `down -v` | 連同 volume 一起刪除，資料庫會被清空，請三思 |
| `up -d` | 背景啟動，日誌可用 `docker compose logs -f` 查看 |

### 2.4 常用維運指令速查

```powershell
# 查看所有容器狀態
docker ps -a

# 即時查看網頁服務日誌
docker logs -f thesis-water-web

# 只看最近 100 行
docker logs --tail 100 thesis-water-web

# 進入容器內部 Shell（除錯用）
docker exec -it thesis-water-web sh

# 重新啟動單一服務
docker restart thesis-water-web
```

### 2.5 Docker 每日排程

`thesis-water-scheduler` 會在 `web` 通過健康檢查後啟動。預設每天台北時間 22:30 抓取寶二水庫資料、NOAA ONI 與新聞，計算 I1–I5 評分，並更新 5×5 風險矩陣與儀表板。

若要改為每天 21:00 執行，請在 `.env.web` 設定 `SCHEDULER_TIME=21:00`（24 小時制）。`SCHEDULER_ENABLED=true` 啟用每日排程，`SCHEDULER_RUN_ON_START=false` 表示容器啟動時不立即執行。修改後請在專案根目錄執行下列第一行套用設定。

```powershell
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml up -d scheduler

# 即時查看排程日誌（按 Ctrl+C 結束追蹤）
docker logs -f thesis-water-scheduler

# 手動立即執行一次
docker exec thesis-water-scheduler python -u src/automation/docker_scheduler.py --run-now
```

---

## 3. 兩級角色權限（RBAC）

系統採兩級角色權限模型，登入後依角色決定可見的功能選單與可用操作。

### 3.1 角色權限表

| 功能／頁面 | `admin` 管理人員 | `user` 一般使用者 |
| --- | :---: | :---: |
| 風險監控地圖與 5×5 風險矩陣 | ✅ | ✅ |
| ML 模型透視／LLM 文本透視／水庫測站明細 | ✅ | ✅ |
| 缺水情境模擬器（What-If）與離線匯出（JSON／CSV） | ✅ | ✅ |
| 論文資料視覺化儀表板（`/thesis`） | ✅ | ✅ |
| 修改個人密碼 | ✅ | ✅ |
| 進入後台管理選單（模型訓練／資料管線／使用者管理） | ✅ | ❌ |
| 查詢後台狀態／模型登錄表／任務列表（`/api/status`, `/api/models`, `/api/jobs`） | ✅ | ❌（403） |
| 執行手動重訓／爬蟲／品質閘門／重建儀表板（`POST /api/jobs/run`） | ✅ | ❌（403） |
| 晉升或強制覆寫模型（`POST /api/models/promote`） | ✅ | ❌（403） |
| 管理使用者帳號、重設他人密碼、解鎖與查看稽核日誌 | ✅ | ❌（403） |

> 簡化記憶：**一般使用者（`user`）只能看結果及做分析；管理人員（`admin`）才有後台與系統管理權限。**

### 3.2 密碼強度規範

管理員建立或修改帳密時，系統會強制檢查：

* 密碼長度**至少 10 碼**。
* 必須**同時包含英文與數字**（例：`water2026gis`）。
* 不得使用常見密碼（如 `1234567890`、`password`）。
* 新密碼不得與最近使用過的密碼相同。

### 3.3 防暴力破解機制

| 項目 | 設定 |
| --- | --- |
| 密碼錯誤鎖定次數 | 連續輸入錯誤 **5 次** |
| 鎖定時間 | **15 分鐘** |
| 自鎖保護 | 使用者自行將密碼改成不符合規範時，系統拒絕儲存，避免把自己鎖在門外 |
| 最後管理員保護 | 系統**不允許**降級、停用或刪除最後一位 `admin` 帳號，避免全體失去管理權 |
| 登入失敗紀錄 | 寫入稽核日誌，便於追蹤異常嘗試 |

鎖定期間即使輸入正確密碼也會被拒絕，必須等待 15 分鐘自動解除。管理員可在「使用者管理」中主動解除鎖定（此操作僅限 `admin`）。

### 3.4 公開環境的強制設定

在區網或公網發布時，請務必設定：

```ini
# .env.web
COOKIE_SECURE=auto
ADMIN_INIT_MUST_CHANGE_PASSWORD=true
```

* `COOKIE_SECURE=auto`：有 HTTPS 時自動為 Cookie 加上 `Secure` 旗標，避免 Session Cookie 在明文連線中被攔截。
* `ADMIN_INIT_MUST_CHANGE_PASSWORD=true`：強制管理員在**首次登入後立刻改密碼**，不得繼續使用 `.env.web` 裡的初始密碼。

---

## 4. 發布成正式網頁服務（區網／公網 HTTPS）

### 4.1 區網發布（同實驗室／校園網）

編輯 `.env.web`，確認以下兩項：

```ini
WEB_BIND_IP=0.0.0.0
PUBLIC_HOSTS=localhost,127.0.0.1,192.168.1.100,thesis.local
```

* `WEB_BIND_IP=0.0.0.0`：讓 Nginx 監聽所有網路介面卡，而非只綁 `127.0.0.1`。**未設定時，其他電腦連不到。**
* `PUBLIC_HOSTS`：以逗號分隔的白名單，加入所有可能造訪的內網 IP 與主機名稱。用瀏覽器或 `ipconfig` 查出各機器的區網 IP。

套用設定：

```powershell
cd D:\master_thesis\scip-water-scarcity-gis-ai-main
docker compose --env-file .env.recovery --env-file .env.web -f compose.yaml -f compose.web.yaml up -d --build
```

區網其他使用者以 `http://<主機區網IP>:8780/` 進入，例如 `http://192.168.1.100:8780/`。

> **注意**：區網 HTTP 傳輸的帳密是明文。區域網路若不完全受信任，仍建議改走 4.2 節的 HTTPS 方案。

### 4.2 公網 HTTPS（正式對外發布）

**強烈建議不要直接把 HTTP 的 `8780` 裸露在公網**：帳密、查詢條件與下載的資料會在傳輸途中被明文讀取。

推薦做法是使用 **Cloudflare Tunnel** 或 **Caddy** 作為反向代理，讓 Nginx 只在內部提供 HTTP，由外部服務負責 TLS 憑證與 HTTPS。

#### 方案 A：Cloudflare Tunnel（推薦！免開防火牆、免暴露家裡 IP、免管憑證）

專案已內建兩種 Cloudflare Tunnel profile（皆位於 `compose.web.yaml`，僅連內部 `web_net`、完全不對外開埠）：

- **模式 A（Quick Tunnel：免帳號、免買網域，一鍵臨時展示）**：
  - 雙擊 **`D:\master_thesis\開啟公網HTTPS連結.bat`** → 自動啟動並產生正式 `https://<隨機>.trycloudflare.com` 網址（含全球信任綠鎖頭），並自動複製到剪貼簿。
  - 展示結束後，雙擊 **`D:\master_thesis\關閉公網HTTPS連結.bat`** → 立即收起通道並把 `ALLOW_TRYCLOUDFLARE` 恢復為 `false`（本機 `http://localhost:8780/` 照常運作）。
- **模式 B（Named Tunnel：固定專屬網域，長期對外發布）**：
  1. 在 Cloudflare Zero Trust → Networks → Tunnels 建立 Tunnel，取得 `CLOUDFLARE_TUNNEL_TOKEN`，並把 Public Hostname（例如 `water.yourdomain.com`）指向 `http://nginx:80`。
  2. 在 `.env.web` 填入：
     ```ini
     PUBLIC_HOSTS=localhost,127.0.0.1,water.yourdomain.com
     COOKIE_SECURE=true
     ALLOW_TRYCLOUDFLARE=false
     ADMIN_INIT_MUST_CHANGE_PASSWORD=true
     CLOUDFLARE_TUNNEL_TOKEN=<你的TunnelToken>
     ```
  3. 啟動指令：
     ```powershell
     docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml --profile tunnel-named up -d
     ```

#### 方案 B：Caddy 反向代理

`Caddyfile` 範例：

```
gis.example.edu.tw {
    reverse_proxy thesis-water-web:8000
    header Strict-Transport-Security "max-age=31536000; includeSubDomains"
}
```

Caddy 會自動申請並續期 Let's Encrypt 憑證，同樣將後端指向容器名稱 `thesis-water-web:8000`。

#### 兩方案共同的檢查清單

- [ ] `COOKIE_SECURE=auto`（HTTPS 下 Cookie 自動加上 Secure）
- [ ] `ADMIN_INIT_MUST_CHANGE_PASSWORD=true`（首次登入強制改密）
- [ ] `PUBLIC_HOSTS` 已加入正式網域
- [ ] 主機防火牆對**外**僅開放 80／443，**不對外**開放 `8780` 與 `5432`
- [ ] PostgreSQL 僅綁 `127.0.0.1` 或僅 Docker 內部網路
- [ ] 每位使用者都有個別帳號，無共用帳密
- [ ] 已確認資料卷與保護區資料夾為唯讀掛載
- [ ] 未掛載 `docker.sock`（再次確認）

---

## 5. 移交指導教授電腦

### 5.1 完整啟動步驟

在教授的電腦上，依序啟動「資料庫」與「網頁服務」兩個 compose 檔：

```powershell
cd D:\master_thesis\scip-water-scarcity-gis-ai-main
docker compose --env-file .env.recovery --env-file .env.web -f compose.yaml -f compose.web.yaml up -d --build
```

此合併指令會同時拉起：

1. `compose.yaml` → `thesis-recovery-db-1`（PostgreSQL，既有資料庫）
2. `compose.web.yaml` → `thesis-water-web`（Nginx + Python 應用）

若想分開啟動、方便觀察日誌，也可依序執行：

```powershell
# 第一步：資料庫
docker compose --env-file .env.recovery -f compose.yaml up -d

# 第二步：網頁服務
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml up -d --build
```

### 5.2 交機前檢查表

- [ ] Docker Desktop 已安裝並已啟動，開機自動啟動已勾選
- [ ] `.env.recovery` 與 `.env.web` 已隨專案一併複製
- [ ] 資料庫 volume（`thesis-recovery-db-1` 對應的具名 volume）已一併備份／搬移
- [ ] `WEB_BIND_IP=0.0.0.0` 已設定，區網才能連線
- [ ] `PUBLIC_HOSTS` 已加入教授電腦的區網 IP
- [ ] 教授首次登入後已點右上角「🔑 改密碼」
- [ ] 若有特殊環境變數（資料路徑、連線埠），已記錄在交接說明中

### 5.3 在容器內執行完整 LSTM 重訓（選用）

一般情況下容器內僅提供推論（inference）服務。若需要在移交後於容器內**直接執行完整的 LSTM 重新訓練**，建置時必須帶上 `INSTALL_TF=true`：

```powershell
docker compose --env-file .env.recovery --env-file .env.web -f compose.yaml -f compose.web.yaml up -d --build --build-arg INSTALL_TF=true
```

說明與注意事項：

* `INSTALL_TF=true` 會在建置階段安裝 TensorFlow 及其相依套件，**映像體積明顯變大、建置時間變長**（可能需 10 分鐘以上）。
* 若不需要重訓，請**不要**使用這個參數，維持輕量映像。
* 確認 GPU／記憶體容量足夠；LSTM 訓練屬於吃資源的作業，建議在低峰期執行。
* 重訓完成後確認模型檔案已正確寫入保護區掛載路徑，且該路徑對 Web 容器保持 `:ro` 唯讀。

---

## 6. 常見排錯

### 6.1 網頁打不開或顯示「連線被拒絕」

依序檢查：

```powershell
# 1. 所有容器是否都在跑
docker ps -a

# 2. 查看網頁服務日誌（最關鍵）
docker logs --tail 200 thesis-water-web

# 3. 確認資料庫容器 thesis-recovery-db-1 是否在跑
docker ps --filter "name=thesis-recovery-db-1"

# 4. 確認連接埠綁定
docker port thesis-water-web
```

常見原因與對策：

| 徵狀 | 原因 | 對策 |
| --- | --- | --- |
| `8780` 連不上，但容器狀態為 Up | `WEB_BIND_IP` 仍是 `127.0.0.1` | 改為 `0.0.0.0` 後 `up -d --force-recreate` |
| 頁面顯示 502 Bad Gateway | Python 應用尚未啟動完成或已崩潰 | 看 `docker logs thesis-water-web` 找 Python traceback |
| 連線緩慢／讀取資料失敗 | `thesis-recovery-db-1` 沒在跑或尚未 ready | `docker ps` 確認；若沒跑，先 `docker compose -f compose.yaml up -d` |
| 資料庫連線錯誤 `could not translate host name "db"` | `db` 服務不在同一 compose 網路 | 確認 `-f compose.yaml` 與 `-f compose.web.yaml` 是**同時**下發的 |
| `port is already allocated` | 8780 已被其他程式占用 | `netstat -ano | findstr :8780` 找出占用程序，或修改對外連接埠 |

### 6.2 查看網頁服務日誌

```powershell
# 即時追蹤
docker logs -f thesis-water-web

# 只看最後 200 行（最快定位問題）
docker logs --tail 200 thesis-water-web

# 帶時間戳
docker logs --timestamps --tail 100 thesis-water-web

# 只看錯誤訊息
docker logs thesis-water-web 2>&1 | findstr /I "error exception traceback failed"
```

常見日誌訊息與意義：

| 日誌片段 | 意義 |
| --- | --- |
| `waiting for database` / `could not connect to server` | 資料庫未就緒或連線資訊不符 |
| `Permission denied`（讀取資料夾） | 保護區掛載未設 `:ro`，或主機檔案權限不足 |
| `ModuleNotFoundError` | 映像建置時相依套件未安裝，需重新 `--build` |
| `Address already in use` | 應用內部連接埠被占用 |

### 6.3 確認資料庫容器是否運作

```powershell
# 檢查狀態（是否 Up、是否 healthy）
docker ps --filter "name=thesis-recovery-db-1"

# 查看資料庫日誌
docker logs --tail 100 thesis-recovery-db-1

# 確認容器內 PostgreSQL 是否可連線
docker exec thesis-recovery-db-1 pg_isready -U postgres

# 確認目前有哪些資料庫
docker exec thesis-recovery-db-1 psql -U postgres -l
```

若資料庫容器不存在或已停止：

```powershell
docker compose --env-file .env.recovery -f compose.yaml up -d
```

### 6.4 忘記管理員密碼的安全重設

**請勿刪除資料庫 volume**，使用 `docker exec` 進入容器，透過互動式輸入（不會把密碼留在命令列歷史紀錄）安全呼叫 `auth_service` 重設：

```powershell
docker exec -it thesis-water-web python -c "import getpass; from src.dashboard import auth_service as a; pw = getpass.getpass('新密碼（至少10碼含英數）: '); u = a.list_users(); t = next(x for x in u if x['username']=='admin'); a.reset_user_password(actor=t, target_id=t['user_id'], new_password=pw, must_change_password=True); print('已重設完成')"
```

> **安全提醒（對外發布必讀）**：本機測試環境預設僅綁定 `127.0.0.1:8780`（HTTP）。正式對外開放至網際網路前，務必搭配 Cloudflare Tunnel 或 Caddy 配置 **HTTPS** 並將 `.env.web` 內的 `COOKIE_SECURE` 設為 `true`。
ADMIN_RESET_PASSWORD=<一組新的臨時密碼>
```

接著重建服務：

```powershell
docker compose --env-file .env.recovery --env-file .env.web -f compose.yaml -f compose.web.yaml up -d --force-recreate
```

登入並改完密碼後，**務必從 `.env.web` 移除 `ADMIN_RESET_PASSWORD`**，再重建一次，避免臨時密碼長期留在檔案中。

#### 重設完成後

1. 用新密碼登入。
2. 立即點右上角「🔑 改密碼」改成個人密碼。
3. 檢查稽核日誌，確認是否有異常的登入失敗紀錄。
4. 若懷疑密碼已外洩，順便在「使用者管理」將該帳號的其他 Session 失效。

### 6.5 其他常見問題

| 問題 | 處理方式 |
| --- | --- |
| 容器一直重啟（Restarting） | `docker logs --tail 200 thesis-water-web` 看崩潰原因；多半是設定缺漏或資料庫未就緒 |
| 修改 `.env.web` 後沒生效 | 環境變數只在**建立容器**時讀取，需 `up -d --force-recreate`；單純 `restart` 無效 |
| 更新了程式碼但頁面還是舊的 | 重新建置：`up -d --build` |
| 磁碟空間不足 | `docker system df` 查看佔用；`docker image prune` 清除無用映像（不影響資料卷） |
| 中文顯示成方框或亂碼 | 主機 locale 與容器 locale 不一致，確認容器內有 `zh-TW` locale 或安裝對應字型 |

---

## 附錄：常用指令速查表

```powershell
# 啟動（完整）
docker compose --env-file .env.recovery --env-file .env.web -f compose.yaml -f compose.web.yaml up -d --build

# 停止（保留資料）
docker compose --env-file .env.recovery --env-file .env.web -f compose.web.yaml down

# 狀態
docker ps -a

# 日誌
docker logs -f thesis-water-web

# 資料庫健康
docker exec thesis-recovery-db-1 pg_isready -U postgres

# 重設管理員密碼
docker exec -it thesis-water-web python -m app.cli reset-admin-password --username admin

# 含 TensorFlow 的建置（可執行完整 LSTM 重訓）
docker compose --env-file .env.recovery --env-file .env.web -f compose.yaml -f compose.web.yaml up -d --build --build-arg INSTALL_TF=true
```
