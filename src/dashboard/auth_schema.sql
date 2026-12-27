-- =============================================================================
-- auth_schema.sql
-- 目標資料庫：PostgreSQL 16
-- 編碼：UTF-8
-- 說明：本檔案僅建立 auth schema 及其內部物件（users / sessions / audit_logs）。
--       所有 DDL 皆為冪等（IF NOT EXISTS），可重複執行而不會產生錯誤。
--       本檔案「絕不」建立、修改或刪除 public / recovery / automation / risk
--       等任何既有 schema 的物件，亦不對既有物件做任何 DROP 或改寫。
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. 建立 auth schema（冪等）
-- -----------------------------------------------------------------------------
CREATE SCHEMA IF NOT EXISTS auth;

COMMENT ON SCHEMA auth IS '認證、授權與稽核軌跡（users / sessions / audit_logs）';


-- =============================================================================
-- 2. auth.users — 系統使用者帳號
-- =============================================================================
CREATE TABLE IF NOT EXISTS auth.users (
    user_id             SERIAL PRIMARY KEY,
    username           TEXT        NOT NULL,
    display_name       TEXT        NOT NULL DEFAULT '',
    email              TEXT        NOT NULL DEFAULT '',
    -- 僅存放密碼雜湊（argon2 / bcrypt / pbkdf2 等），絕不存放明文密碼
    password_hash      TEXT        NOT NULL,
    role               TEXT        NOT NULL
                       CHECK (role IN ('admin', 'user')),
    is_active          BOOLEAN     NOT NULL DEFAULT TRUE,
    must_change_password BOOLEAN   NOT NULL DEFAULT FALSE,
    failed_attempts    INTEGER     NOT NULL DEFAULT 0
                       CHECK (failed_attempts >= 0),
    locked_until       TIMESTAMPTZ,
    last_login_at      TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE  auth.users                IS '系統使用者帳號';
COMMENT ON COLUMN auth.users.user_id       IS '使用者主鍵（自動遞增序號）';
COMMENT ON COLUMN auth.users.username     IS '登入帳號，於 LOWER(username) 上建唯一索引以避免大小寫重複';
COMMENT ON COLUMN auth.users.display_name  IS '顯示名稱';
COMMENT ON COLUMN auth.users.email         IS '電子郵件';
COMMENT ON COLUMN auth.users.password_hash IS '密碼雜湊值，絕不儲存明文密碼';
COMMENT ON COLUMN auth.users.role          IS '角色：admin（管理人員）/ user（一般使用者）';
COMMENT ON COLUMN auth.users.is_active     IS '帳號是否啟用';
COMMENT ON COLUMN auth.users.must_change_password IS '下次登入時是否強制變更密碼';
COMMENT ON COLUMN auth.users.failed_attempts       IS '連續登入失敗次數，非負整數';
COMMENT ON COLUMN auth.users.locked_until  IS '帳號鎖定到期時間，NULL 表示未鎖定';
COMMENT ON COLUMN auth.users.last_login_at IS '最後一次成功登入時間';
COMMENT ON COLUMN auth.users.created_at    IS '建立時間';
COMMENT ON COLUMN auth.users.updated_at    IS '最後更新時間';

-- 使用者名稱大小寫不敏感的唯一性（避免 "Admin" 與 "admin" 同時存在）
CREATE UNIQUE INDEX IF NOT EXISTS idx_auth_users_username_lower
    ON auth.users (LOWER(username));


-- =============================================================================
-- 3. auth.sessions — 工作階段（登入後的驗證 Token）
-- =============================================================================
CREATE TABLE IF NOT EXISTS auth.sessions (
    session_id  BIGSERIAL PRIMARY KEY,
    user_id     INTEGER     NOT NULL
                REFERENCES auth.users (user_id) ON DELETE CASCADE,
    -- 僅存放 session token 的 SHA-256 雜湊，絕不存放明文 token
    token_hash  TEXT        NOT NULL UNIQUE,
    csrf_token  TEXT        NOT NULL,
    client_ip   TEXT        NOT NULL DEFAULT '',
    user_agent  TEXT        NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL,
    revoked_at  TIMESTAMPTZ
);

COMMENT ON TABLE  auth.sessions                IS '使用者工作階段（登入驗證 Token）';
COMMENT ON COLUMN auth.sessions.session_id    IS '工作階段主鍵（自動遞增序號）';
COMMENT ON COLUMN auth.sessions.user_id       IS '所屬使用者；使用者刪除時連帶刪除工作階段';
COMMENT ON COLUMN auth.sessions.token_hash    IS 'session token 的 SHA-256 雜湊（十六進位字串），絕不儲存明文 token';
COMMENT ON COLUMN auth.sessions.csrf_token    IS '用於表單提交的 CSRF 防護 token';
COMMENT ON COLUMN auth.sessions.client_ip     IS '建立工作階段時的來源 IP';
COMMENT ON COLUMN auth.sessions.user_agent    IS '建立工作階段時的 User-Agent';
COMMENT ON COLUMN auth.sessions.created_at    IS '工作階段建立時間';
COMMENT ON COLUMN auth.sessions.expires_at    IS '工作階段到期時間';
COMMENT ON COLUMN auth.sessions.revoked_at    IS '工作階段被撤銷的時間，NULL 表示仍有效';

CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_id
    ON auth.sessions (user_id);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires
    ON auth.sessions (expires_at);


-- =============================================================================
-- 4. auth.audit_logs — 稽核日誌（登入、權限變更等事件）
-- =============================================================================
CREATE TABLE IF NOT EXISTS auth.audit_logs (
    log_id         BIGSERIAL PRIMARY KEY,
    -- 使用者被刪除後仍保留稽核紀錄，僅將操作者 ID 設為 NULL
    actor_user_id  INTEGER
                   REFERENCES auth.users (user_id) ON DELETE SET NULL,
    actor_username TEXT        NOT NULL DEFAULT '',
    event_type     TEXT        NOT NULL,
    target_type    TEXT        NOT NULL DEFAULT '',
    target_id      TEXT        NOT NULL DEFAULT '',
    detail_json    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    client_ip      TEXT        NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE  auth.audit_logs                IS '系統稽核日誌';
COMMENT ON COLUMN auth.audit_logs.log_id        IS '稽核紀錄主鍵（自動遞增序號）';
COMMENT ON COLUMN auth.audit_logs.actor_user_id IS '操作者使用者 ID；使用者刪除後設為 NULL 但保留紀錄';
COMMENT ON COLUMN auth.audit_logs.actor_username IS '操作者帳號名稱快照（即使使用者被刪除仍可追溯）';
COMMENT ON COLUMN auth.audit_logs.event_type    IS '事件類型，例如 login_success / login_failure / logout';
COMMENT ON COLUMN auth.audit_logs.target_type   IS '受影響物件的類型';
COMMENT ON COLUMN auth.audit_logs.target_id     IS '受影響物件的識別碼';
COMMENT ON COLUMN auth.audit_logs.detail_json   IS '事件詳細內容（JSON 物件）';
COMMENT ON COLUMN auth.audit_logs.client_ip     IS '事件發生的來源 IP';
COMMENT ON COLUMN auth.audit_logs.created_at    IS '事件發生時間';

CREATE INDEX IF NOT EXISTS idx_auth_audit_created_at
    ON auth.audit_logs (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_auth_audit_event_type
    ON auth.audit_logs (event_type);


-- =============================================================================
-- 完成：以上 DDL 皆為冪等，可安全重複執行。
-- =============================================================================
