# -*- coding: utf-8 -*-
"""
認證、授權與稽核服務（auth_service）
==================================

本模組為 Dashboard 的後端認證核心，負責：

1. **密碼雜湊**：PBKDF2-HMAC-SHA256（``pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>``），
   正式環境預設 600,000 次迭代，鹽值取自 ``os.urandom(16)``。
2. **輸入驗證純函式**：使用者名稱、密碼強度、角色、電子郵件、session token 雜湊，
   皆為「不碰資料庫」的純函式，可直接 import 進行單元測試。
3. **RBAC 授權矩陣**：以 ``RBAC_MATRIX`` 定義角色對權限的對應關係。
4. **資料庫存取**：所有動態值一律經由 ``db_bridge.sql_lit()`` 轉為安全 SQL 字面值後
   才寫入查詢字串，**絕無未跳脫的字串拼接**。

設計原則
--------
* 僅使用 Python 標準庫 + 同目錄 ``db_bridge``（依賴 psycopg2 者僅為 db_bridge 選用）。
* 密碼與 session token **絕不**以明文形式落地：使用者表只存雜湊值，
  sessions 表只存 token 的 SHA-256 雜湊。
* 所有對外回傳的字典均經 ``_safe_user()`` 過濾，**永遠不含 ``password_hash``**。
* 註解使用繁體中文。

作者註：本檔案為自動產生的基礎設施模組。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import secrets
import string
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 0. 載入 db_bridge（支援不同 import 路徑）
# ---------------------------------------------------------------------------

try:  # 情境一：以專案根目錄為套件來源（``from src.dashboard import auth_service``）
    from src.dashboard import db_bridge  # type: ignore
except ImportError:  # 情境二：直接於 src/dashboard 目錄內執行
    import db_bridge  # type: ignore

__all__ = [
    "PBKDF2_ITERATIONS",
    "SESSION_TTL_HOURS",
    "MAX_FAILED_ATTEMPTS",
    "LOCKOUT_MINUTES",
    "RBAC_MATRIX",
    "ROLES",
    "hash_password",
    "verify_password",
    "validate_username",
    "validate_password_strength",
    "validate_role",
    "validate_email",
    "hash_session_token",
    "can_access",
    "check_admin_self_lockout",
    "ensure_schema_and_bootstrap_admin",
    "write_audit_log",
    "authenticate",
    "get_session_user",
    "revoke_session",
    "revoke_user_sessions",
    "list_users",
    "create_user",
    "update_user",
    "reset_user_password",
    "unlock_user",
    "change_own_password",
    "list_audit_logs",
]


# ---------------------------------------------------------------------------
# 1. 安全參數常數
# ---------------------------------------------------------------------------

#: PBKDF2 正式預設迭代次數（**切勿**在正式環境下調低；僅測試環境可由
#: ``AUTH_PBKDF2_ITERATIONS`` 環境變數覆寫，且設有下限保護）
PBKDF2_ITERATIONS = 600_000

#: 雜湊演算法標籤（寫入雜湊字串的第一段）
PBKDF2_ALGORITHM = "pbkdf2_sha256"

#: 鹽值長度（bytes）
SALT_BYTES = 16

#: Session 有效期限（小時）
SESSION_TTL_HOURS = 12

#: 連續登入失敗達此次數即鎖定帳號
MAX_FAILED_ATTEMPTS = 5

#: 帳號鎖定分鐘數
LOCKOUT_MINUTES = 15

#: 允許的系統角色（兩級：管理人員 admin / 一般使用者 user）
ROLES = ("admin", "user")

#: 使用者名稱長度限制
USERNAME_MIN_LEN = 3
USERNAME_MAX_LEN = 32

#: 密碼長度限制
PASSWORD_MIN_LEN = 10
PASSWORD_MAX_LEN = 128

#: 電子郵件長度限制
EMAIL_MAX_LEN = 120

#: 使用者名稱允許字元（英數字、底線、句點、連字號）
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")

#: 電子郵件基本格式檢查（僅做基本結構驗證，不追求完整 RFC 5322）
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")

#: 角色 → 權限對應矩陣（管理人員管理後台；一般使用者僅看結果與分析）
RBAC_MATRIX: Dict[str, frozenset] = {
    "view_dashboard": frozenset({"admin", "user"}),
    "analyze_data": frozenset({"admin", "user"}),
    "access_admin": frozenset({"admin"}),
    "run_jobs": frozenset({"admin"}),
    "promote_model": frozenset({"admin"}),
    "override_promote": frozenset({"admin"}),
    "manage_users": frozenset({"admin"}),
}


# ---------------------------------------------------------------------------
# 2. 密碼雜湊（PBKDF2-HMAC-SHA256）
# ---------------------------------------------------------------------------

def _resolve_iterations(iterations: Optional[int] = None) -> int:
    """決定本次雜湊所使用的迭代次數。

    優先序：
    1. 呼叫端明確指定的 ``iterations``。
    2. 環境變數 ``AUTH_PBKDF2_ITERATIONS``（**僅供測試環境加速使用**）。
    3. 正式預設 ``PBKDF2_ITERATIONS``（600,000）。

    環境變數設有下限（1000），避免正式環境被誤設成極低迭代數。
    """
    if iterations is not None:
        value = int(iterations)
        if value < 1:
            raise ValueError("迭代次數必須為正整數")
        return value

    raw = (os.environ.get("AUTH_PBKDF2_ITERATIONS", "") or "").strip()
    if raw.isdigit() and int(raw) >= 1000:
        return int(raw)

    return PBKDF2_ITERATIONS


def hash_password(password: str, iterations: Optional[int] = None) -> str:
    """計算密碼雜湊。

    回傳格式::

        pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>

    參數:
        password: 明文密碼。
        iterations: 迭代次數；``None`` 表示採環境變數或正式預設。

    錯誤:
        TypeError: ``password`` 不是字串。
        ValueError: 密碼為空字串。
    """
    if not isinstance(password, str):
        raise TypeError("password 必須是字串")
    if not password:
        raise ValueError("密碼不可為空字串")

    iters = _resolve_iterations(iterations)
    salt = os.urandom(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return "{}${}${}${}".format(
        PBKDF2_ALGORITHM,
        iters,
        salt.hex(),
        dk.hex(),
    )


def verify_password(password: str, stored: str) -> bool:
    """比對明文密碼與已儲存的雜湊字串。

    比對採 ``hmac.compare_digest``（定時安全）。格式不符、欄位非法或
    ``password`` / ``stored`` 不是字串時，一律回傳 ``False``（不拋例外）。
    """
    if not isinstance(password, str) or not isinstance(stored, str):
        return False

    parts = stored.split("$")
    if len(parts) != 4:
        return False

    algorithm, iter_text, salt_hex, hash_hex = parts
    if algorithm != PBKDF2_ALGORITHM:
        return False
    if not iter_text.isdigit():
        return False

    iterations = int(iter_text)
    if iterations < 1:
        return False

    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except ValueError:
        return False

    if not salt or not expected:
        return False

    candidate = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(candidate, expected)


# ---------------------------------------------------------------------------
# 3. 輸入驗證（純函式，可直接單元測試）
# ---------------------------------------------------------------------------

def validate_username(username: str) -> str:
    """驗證並正規化使用者名稱。

    規則：去除前後空白後長度須為 3–32 碼，且僅允許英數字與 ``_`` ``.`` ``-``。

    回傳: 正規化後的使用者名稱。
    錯誤: ``ValueError``（格式或長度不合法）。
    """
    if not isinstance(username, str):
        raise ValueError("使用者名稱必須是字串")

    cleaned = username.strip()
    if not (USERNAME_MIN_LEN <= len(cleaned) <= USERNAME_MAX_LEN):
        raise ValueError(
            "使用者名稱長度必須介於 {}–{} 碼".format(USERNAME_MIN_LEN, USERNAME_MAX_LEN)
        )
    if not USERNAME_PATTERN.match(cleaned):
        raise ValueError("使用者名稱僅可包含英文字母、數字、底線、句點與連字號")
    return cleaned


def validate_password_strength(password: str) -> None:
    """檢查密碼強度。

    規則：長度 10–128 碼，且**同時**包含英文字母與數字。

    通過時回傳 ``None``；不符時拋出 ``ValueError``。
    """
    if not isinstance(password, str):
        raise ValueError("密碼必須是字串")

    if not (PASSWORD_MIN_LEN <= len(password) <= PASSWORD_MAX_LEN):
        raise ValueError(
            "密碼長度必須介於 {}–{} 碼".format(PASSWORD_MIN_LEN, PASSWORD_MAX_LEN)
        )
    if not any(ch.isalpha() and ch.isascii() for ch in password):
        raise ValueError("密碼必須至少包含一個英文字母")
    if not any(ch.isdigit() for ch in password):
        raise ValueError("密碼必須至少包含一個數字")
    return None


def validate_role(role: str) -> str:
    """驗證角色並正規化為小寫。

    允許值：``admin`` / ``analyst`` / ``viewer``。
    """
    if not isinstance(role, str):
        raise ValueError("角色必須是字串")

    normalized = role.strip().lower()
    if normalized not in ROLES:
        raise ValueError("不支援的角色：{}（允許：{}）".format(role, ", ".join(ROLES)))
    return normalized


def validate_email(email: str) -> str:
    """驗證電子郵件。

    允許空字串（表示未填）；非空時須符合基本 ``local@domain.tld`` 格式且長度
    不超過 120 碼。

    回傳: 去除前後空白後的電子郵件字串。
    """
    if email is None:
        return ""
    if not isinstance(email, str):
        raise ValueError("電子郵件必須是字串")

    cleaned = email.strip()
    if not cleaned:
        return ""
    if len(cleaned) > EMAIL_MAX_LEN:
        raise ValueError("電子郵件長度不可超過 {} 碼".format(EMAIL_MAX_LEN))
    if not EMAIL_PATTERN.match(cleaned):
        raise ValueError("電子郵件格式不正確")
    return cleaned


def hash_session_token(token: str) -> str:
    """計算 session token 的 SHA-256 十六進位雜湊（資料庫僅存此值）。"""
    if not isinstance(token, str):
        raise TypeError("token 必須是字串")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def can_access(role: str, permission: str) -> bool:
    """依 RBAC 矩陣判斷角色是否具備指定權限。"""
    if not isinstance(role, str) or not isinstance(permission, str):
        return False
    allowed = RBAC_MATRIX.get(permission)
    if not allowed:
        return False
    return role.strip().lower() in allowed


def check_admin_self_lockout(actor_id: int, target_id: int, target_current_role: str,
                             new_role: str, new_active: bool,
                             active_admin_count: int) -> None:
    """防止管理員把自己鎖在系統之外。

    條件一：操作者就是目標，且（將停用 或 角色不再是 admin）→ 拒絕。
    條件二：目標目前為 admin，且（將停用 或 角色不再是 admin），
            而啟用中的管理員總數 <= 1 → 拒絕。

    通過時回傳 ``None``；否則拋出 ``ValueError``。
    """
    demoting = (not new_active) or (new_role != "admin")

    if actor_id == target_id and demoting:
        raise ValueError("不可停用或降級自己的管理員帳號")

    if target_current_role == "admin" and demoting and active_admin_count <= 1:
        raise ValueError("系統至少須保留一位啟用中的管理員")

    return None


# ---------------------------------------------------------------------------
# 4. db_bridge 薄封裝（所有動態值一律經 sql_lit）
# ---------------------------------------------------------------------------

def _lit(value: Any) -> str:
    """將任意 Python 值轉為安全的 SQL 字面值（委派 db_bridge.sql_lit）。"""
    return db_bridge.sql_lit(value)


def _exec(sql: str) -> str:
    """執行 SQL（DML / DDL / 交易），回傳 psql stdout。"""
    return db_bridge.exec_sql(sql)


def _query_json(sql: str) -> Any:
    """執行查詢並解析 JSON 回應。"""
    return db_bridge.query_json(sql)


def _query_one(sql: str) -> Optional[Dict[str, Any]]:
    """查詢單一列（回傳 dict 或 ``None``）。"""
    data = _query_json(sql)
    return data if isinstance(data, dict) else None


def _query_all(sql: str) -> List[Dict[str, Any]]:
    """查詢多列（回傳 list[dict]，無資料時為空清單）。"""
    data = _query_json(sql)
    return data if isinstance(data, list) else []


def _safe_user(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """過濾使用者資料，**移除** ``password_hash`` 等敏感欄位。"""
    if not isinstance(row, dict):
        return {}
    return {
        "user_id": row.get("user_id"),
        "username": row.get("username"),
        "display_name": row.get("display_name", ""),
        "email": row.get("email", ""),
        "role": row.get("role"),
        "is_active": row.get("is_active", True),
        "must_change_password": row.get("must_change_password", False),
        "failed_attempts": row.get("failed_attempts", 0),
        "locked_until": row.get("locked_until"),
        "last_login_at": row.get("last_login_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _now_iso() -> str:
    """目前 UTC 時間的 ISO-8601 字串。"""
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _generate_strong_password(length: int = 16) -> str:
    """產生符合強度要求的隨機密碼（確保含大寫、小寫與數字）。"""
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    symbols = "!@#$%^&*_-+="
    alphabet = upper + lower + digits + symbols

    while True:
        chars = [secrets.choice(alphabet) for _ in range(length)]
        has_upper = any(c in upper for c in chars)
        has_lower = any(c in lower for c in chars)
        has_digit = any(c in digits for c in chars)
        if has_upper and has_lower and has_digit:
            return "".join(chars)


# ---------------------------------------------------------------------------
# 5. Schema 建立與初始管理員
# ---------------------------------------------------------------------------

def ensure_schema_and_bootstrap_admin() -> Dict[str, Any]:
    """冪等建立 auth schema，並在無任何使用者時建立初始管理員。

    回傳:
        dict，內容包含 ``schema_ready``、``user_count``、``bootstrap_admin_created``、
        ``username``、``must_change_password``。

    注意:
        * ``auth.users`` **非空時絕不覆寫既有密碼**。
        * 自動產生的初始密碼**僅**於 stdout 印出一次，不會出現在回傳字典中。
    """
    schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auth_schema.sql")
    with open(schema_path, "r", encoding="utf-8") as handle:
        schema_sql = handle.read()
    _exec(schema_sql)

    count_row = _query_one(
        "SELECT to_jsonb(t) FROM (SELECT COUNT(*)::int AS cnt FROM auth.users) t"
    )
    user_count = int((count_row or {}).get("cnt") or 0)

    result: Dict[str, Any] = {
        "schema_ready": True,
        "user_count": user_count,
        "bootstrap_admin_created": False,
        "username": "",
        "must_change_password": False,
    }

    if user_count > 0:
        # 已有使用者：不得覆寫任何既有密碼，直接回傳
        return result

    # --- 初始管理員建立流程 ---------------------------------------------
    init_user = validate_username(os.environ.get("ADMIN_INIT_USER", "admin"))
    init_pw = (os.environ.get("ADMIN_INIT_PASSWORD", "") or "").strip()

    must_change = False
    generated = False

    if not init_pw:
        raise RuntimeError(
            "尚未設定 ADMIN_INIT_PASSWORD，請於 .env.web 設定至少 10 碼含英數之初始密碼"
        )
    else:
        # 有提供密碼：檢查強度
        validate_password_strength(init_pw)
        must_change = (
            os.environ.get("ADMIN_INIT_MUST_CHANGE_PASSWORD", "false") or ""
        ).strip().lower() == "true"

    password_hash = hash_password(init_pw)

    _exec(
        "INSERT INTO auth.users "
        "(username, display_name, email, password_hash, role, is_active, "
        " must_change_password, failed_attempts) VALUES ("
        "{username}, {display_name}, {email}, {password_hash}, {role}, TRUE, "
        "{must_change}, 0"
        ")".format(
            username=_lit(init_user),
            display_name=_lit("Administrator"),
            email=_lit(""),
            password_hash=_lit(password_hash),
            role=_lit("admin"),
            must_change=_lit(bool(must_change)),
        )
    )

    write_audit_log(
        actor_user_id=None,
        actor_username="system",
        event_type="bootstrap_admin",
        target_type="user",
        target_id=init_user,
        detail={
            "username": init_user,
            "role": "admin",
            "must_change_password": bool(must_change),
            "password_generated": bool(generated),
        },
        client_ip="",
    )

    result["bootstrap_admin_created"] = True
    result["username"] = init_user
    result["must_change_password"] = bool(must_change)
    return result


# ---------------------------------------------------------------------------
# 6. 稽核日誌
# ---------------------------------------------------------------------------

def write_audit_log(actor_user_id: Optional[int], actor_username: str,
                     event_type: str, target_type: str = "", target_id: str = "",
                     detail: Optional[Any] = None, client_ip: str = "") -> None:
    """寫入一筆稽核紀錄至 ``auth.audit_logs``。

    ``detail`` 會以 ``json.dumps(..., ensure_ascii=False)`` 序列化後，
    經 ``sql_lit`` 轉為安全字面值並加上 ``::jsonb`` 轉型寫入。
    """
    payload = json.dumps(detail if detail is not None else {}, ensure_ascii=False)

    _exec(
        "INSERT INTO auth.audit_logs "
        "(actor_user_id, actor_username, event_type, target_type, target_id, "
        " detail_json, client_ip) VALUES ("
        "{actor_user_id}, {actor_username}, {event_type}, {target_type}, "
        "{target_id}, {detail}::jsonb, {client_ip}"
        ")".format(
            actor_user_id=_lit(int(actor_user_id)) if actor_user_id is not None else "NULL",
            actor_username=_lit(actor_username or ""),
            event_type=_lit(event_type),
            target_type=_lit(target_type or ""),
            target_id=_lit(str(target_id) if target_id is not None else ""),
            detail=_lit(payload),
            client_ip=_lit(client_ip or ""),
        )
    )


def list_audit_logs(limit: int = 50) -> List[Dict[str, Any]]:
    """列出最近的稽核紀錄（預設 50 筆，上限 200 筆）。"""
    try:
        capped = int(limit)
    except (TypeError, ValueError):
        capped = 50
    capped = max(1, min(capped, 200))

    rows = _query_all(
        "SELECT COALESCE(json_agg(t), '[]'::json) FROM ("
        "SELECT log_id, actor_user_id, actor_username, event_type, target_type, "
        "       target_id, detail_json, client_ip, created_at "
        "FROM auth.audit_logs ORDER BY created_at DESC, log_id DESC "
        "LIMIT {limit}) t".format(limit=capped)
    )
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# 7. 登入 / 登出 / Session
# ---------------------------------------------------------------------------

#: 用於「帳號不存在」時的虛擬比對目標（格式合法但永遠比對失敗），
#: 以此讓未知帳號與已知帳號花費近似時間，避免帳號列舉的時序差異。
_DUMMY_STORED_HASH = "{}${}${}${}".format(
    PBKDF2_ALGORITHM, PBKDF2_ITERATIONS, "00" * SALT_BYTES, "00" * 32
)

#: 使用者資料表選取欄位（**不含** password_hash）
_USER_COLUMNS = (
    "user_id, username, display_name, email, role, is_active, "
    "must_change_password, failed_attempts, locked_until, last_login_at, "
    "created_at, updated_at"
)


def authenticate(username: str, password: str, *, client_ip: str = "",
                 user_agent: str = "") -> Tuple[bool, Dict[str, Any]]:
    """驗證帳號密碼並建立工作階段。

    回傳:
        ``(True, {...})`` 登入成功，回傳 token / csrf_token / expires_at / user。
        ``(False, {...})`` 失敗，錯誤字典含 ``error`` 與 ``message`` 兩個鍵。

    安全特性：
        * 帳號不存在時仍執行一次虛擬 ``verify_password``，避免明顯時序差異。
        * 連續失敗達 ``MAX_FAILED_ATTEMPTS`` 次即鎖定 ``LOCKOUT_MINUTES`` 分鐘。
        * 資料庫僅存 token 的 SHA-256 雜湊，明文 token 只回傳給呼叫端一次。
    """
    username_text = username if isinstance(username, str) else ""
    password_text = password if isinstance(password, str) else ""

    row = _query_one(
        "SELECT to_jsonb(t) FROM ("
        "SELECT user_id, username, display_name, email, password_hash, role, "
        "       is_active, must_change_password, failed_attempts, locked_until, "
        "       (locked_until IS NOT NULL AND locked_until > NOW()) AS is_locked, "
        "       to_char(locked_until, 'YYYY-MM-DD HH24:MI:SS') AS locked_until_text, "
        "       last_login_at, created_at, updated_at "
        "FROM auth.users WHERE LOWER(username) = LOWER({username})"
        ") t".format(username=_lit(username_text))
    )

    # --- 情形一：帳號不存在 ---------------------------------------------
    if not row:
        verify_password(password_text, _DUMMY_STORED_HASH)  # 虛擬比對，維持時序一致
        write_audit_log(
            actor_user_id=None,
            actor_username=username_text,
            event_type="login_failed_unknown",
            target_type="user",
            target_id=username_text,
            detail={"reason": "unknown_username"},
            client_ip=client_ip,
        )
        return False, {
            "error": "invalid_credentials",
            "message": "帳號或密碼錯誤",
        }

    user_id = int(row.get("user_id") or 0)
    stored_hash = row.get("password_hash") or ""

    # --- 情形二：帳號已停用 ---------------------------------------------
    if not row.get("is_active", True):
        write_audit_log(
            actor_user_id=user_id,
            actor_username=row.get("username", username_text),
            event_type="login_failed_disabled",
            target_type="user",
            target_id=user_id,
            detail={"reason": "account_disabled"},
            client_ip=client_ip,
        )
        return False, {
            "error": "account_disabled",
            "message": "帳號已停用，請聯絡管理員",
        }

    # --- 情形三：帳號遭鎖定 ---------------------------------------------
    if row.get("is_locked"):
        locked_str = row.get("locked_until_text") or "稍後"
        write_audit_log(
            actor_user_id=user_id,
            actor_username=row.get("username", username_text),
            event_type="login_failed_locked",
            target_type="user",
            target_id=user_id,
            detail={"reason": "account_locked", "locked_until": locked_str},
            client_ip=client_ip,
        )
        return False, {
            "error": "account_locked",
            "message": "錯誤次數過多，帳號暫時鎖定至 {}".format(locked_str),
        }

    # --- 情形四：密碼錯誤 -----------------------------------------------
    if not verify_password(password_text, stored_hash):
        attempts = int(row.get("failed_attempts") or 0) + 1
        will_lock = attempts >= MAX_FAILED_ATTEMPTS

        _exec(
            "UPDATE auth.users SET "
            " failed_attempts = CASE WHEN failed_attempts + 1 >= {limit} "
            "                         THEN 0 ELSE failed_attempts + 1 END, "
            " locked_until = CASE WHEN failed_attempts + 1 >= {limit} "
            "                        THEN NOW() + INTERVAL '{minutes} minutes' "
            "                        ELSE locked_until END, "
            " updated_at = NOW() "
            "WHERE user_id = {user_id}".format(
                limit=MAX_FAILED_ATTEMPTS,
                minutes=LOCKOUT_MINUTES,
                user_id=_lit(user_id),
            )
        )

        write_audit_log(
            actor_user_id=user_id,
            actor_username=row.get("username", username_text),
            event_type="login_failed",
            target_type="user",
            target_id=user_id,
            detail={
                "reason": "invalid_password",
                "failed_attempts": attempts if not will_lock else 0,
                "locked": bool(will_lock),
            },
            client_ip=client_ip,
        )
        return False, {
            "error": "invalid_credentials",
            "message": "帳號或密碼錯誤",
        }

    # --- 情形五：驗證成功 -----------------------------------------------
    token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    token_hash = hash_session_token(token)

    _exec(
        "UPDATE auth.users SET failed_attempts = 0, locked_until = NULL, "
        "last_login_at = NOW(), updated_at = NOW() WHERE user_id = {user_id}".format(
            user_id=_lit(user_id)
        )
    )

    _exec(
        "INSERT INTO auth.sessions "
        "(user_id, token_hash, csrf_token, client_ip, user_agent, expires_at) "
        "VALUES ({user_id}, {token_hash}, {csrf_token}, {client_ip}, {user_agent}, "
        "        NOW() + INTERVAL '{ttl} hours')".format(
            user_id=_lit(user_id),
            token_hash=_lit(token_hash),
            csrf_token=_lit(csrf_token),
            client_ip=_lit(client_ip or ""),
            user_agent=_lit(user_agent or ""),
            ttl=SESSION_TTL_HOURS,
        )
    )

    expires_row = _query_one(
        "SELECT to_jsonb(t) FROM ("
        "SELECT expires_at FROM auth.sessions WHERE token_hash = {token_hash}"
        ") t".format(token_hash=_lit(token_hash))
    )
    expires_at = (expires_row or {}).get("expires_at") or _now_iso()

    write_audit_log(
        actor_user_id=user_id,
        actor_username=row.get("username", username_text),
        event_type="login_success",
        target_type="user",
        target_id=user_id,
        detail={"client_ip": client_ip or ""},
        client_ip=client_ip,
    )

    return True, {
        "token": token,
        "csrf_token": csrf_token,
        "expires_at": expires_at,
        "user": _safe_user(row),
    }


def get_session_user(token: str) -> Optional[Dict[str, Any]]:
    """由 session token 取得目前登入者資訊。

    僅回傳有效（未撤銷、未到期）且帳號仍啟用的 session。
    回傳字典包含使用者欄位、``csrf_token``、``session_id``、``expires_at``，
    **不含** ``password_hash``。
    """
    if not isinstance(token, str) or not token:
        return None

    token_hash = hash_session_token(token)

    row = _query_one(
        "SELECT to_jsonb(t) FROM ("
        "SELECT s.session_id, s.csrf_token, s.expires_at, s.client_ip, "
        "       u.user_id, u.username, u.display_name, u.email, u.role, "
        "       u.is_active, u.must_change_password, u.failed_attempts, "
        "       u.locked_until, u.last_login_at, u.created_at, u.updated_at "
        "FROM auth.sessions s "
        "JOIN auth.users u ON u.user_id = s.user_id "
        "WHERE s.token_hash = {token_hash} "
        "  AND s.revoked_at IS NULL "
        "  AND s.expires_at > NOW() "
        "  AND u.is_active = TRUE"
        ") t".format(token_hash=_lit(token_hash))
    )

    if not row:
        return None

    return {
        "session_id": row.get("session_id"),
        "csrf_token": row.get("csrf_token"),
        "expires_at": row.get("expires_at"),
        "client_ip": row.get("client_ip", ""),
        "user": _safe_user(row),
    }


def revoke_session(token: str, *, actor: Optional[Dict[str, Any]] = None,
                   client_ip: str = "") -> bool:
    """撤銷單一工作階段（登出）。

    回傳: ``True`` 表示确有撤銷到一筆 session；``False`` 表示本來就無效或已撤銷。
    """
    if not isinstance(token, str) or not token:
        return False

    token_hash = hash_session_token(token)

    owner = _query_one(
        "SELECT to_jsonb(t) FROM ("
        "SELECT s.user_id, u.username FROM auth.sessions s "
        "JOIN auth.users u ON u.user_id = s.user_id "
        "WHERE s.token_hash = {token_hash}"
        ") t".format(token_hash=_lit(token_hash))
    )

    output = _exec(
        "UPDATE auth.sessions SET revoked_at = NOW() "
        "WHERE token_hash = {token_hash} AND revoked_at IS NULL "
        "RETURNING session_id".format(token_hash=_lit(token_hash))
    )

    revoked = bool(str(output or "").strip())
    if revoked:
        actor_info = actor or {}
        write_audit_log(
            actor_user_id=actor_info.get("user_id"),
            actor_username=actor_info.get("username", ""),
            event_type="logout",
            target_type="session",
            target_id=(owner or {}).get("session_id", ""),
            detail={"user_id": (owner or {}).get("user_id")},
            client_ip=client_ip,
        )
    return revoked


def revoke_user_sessions(user_id: int, *, keep_token_hash: Optional[str] = None) -> None:
    """撤銷指定使用者的全部工作階段（可保留指定 token）。"""
    if user_id is None:
        return

    sql = (
        "UPDATE auth.sessions SET revoked_at = NOW() "
        "WHERE user_id = {user_id} AND revoked_at IS NULL"
    ).format(user_id=_lit(int(user_id)))

    if keep_token_hash:
        sql += " AND token_hash <> {keep}".format(keep=_lit(keep_token_hash))

    _exec(sql)


# ---------------------------------------------------------------------------
# 8. 使用者管理
# ---------------------------------------------------------------------------

def list_users() -> List[Dict[str, Any]]:
    """列出所有使用者（**絕不**回傳 ``password_hash``）。"""
    rows = _query_all(
        "SELECT COALESCE(json_agg(t), '[]'::json) FROM ("
        "SELECT {columns} FROM auth.users ORDER BY user_id"
        ") t".format(columns=_USER_COLUMNS)
    )
    return [_safe_user(row) for row in rows]


def _fetch_user_row(user_id: int) -> Optional[Dict[str, Any]]:
    """取得單一使用者列（含密碼雜湊，僅供內部流程使用）。"""
    return _query_one(
        "SELECT to_jsonb(t) FROM ("
        "SELECT user_id, username, display_name, email, password_hash, role, "
        "       is_active, must_change_password, failed_attempts, locked_until, "
        "       last_login_at, created_at, updated_at "
        "FROM auth.users WHERE user_id = {user_id}"
        ") t".format(user_id=_lit(int(user_id)))
    )


def create_user(*, actor: Dict[str, Any], username: str, display_name: str,
                email: str, role: str, password: str,
                must_change_password: bool = False, client_ip: str = "") -> Dict[str, Any]:
    """建立新使用者。

    錯誤:
        ``ValueError``: 欄位驗證失敗或帳號名稱已存在。
    """
    clean_username = validate_username(username)
    clean_role = validate_role(role)
    clean_email = validate_email(email)
    validate_password_strength(password)

    name = (display_name or "").strip() if isinstance(display_name, str) else ""
    if len(name) > 120:
        raise ValueError("顯示名稱長度不可超過 120 碼")

    dup = _query_one(
        "SELECT to_jsonb(t) FROM ("
        "SELECT COUNT(*)::int AS cnt FROM auth.users "
        "WHERE LOWER(username) = LOWER({username})"
        ") t".format(username=_lit(clean_username))
    )
    if int((dup or {}).get("cnt") or 0) > 0:
        raise ValueError("使用者名稱已存在")

    password_hash = hash_password(password)

    _exec(
        "INSERT INTO auth.users "
        "(username, display_name, email, password_hash, role, is_active, "
        " must_change_password, failed_attempts) VALUES ("
        "{username}, {display_name}, {email}, {password_hash}, {role}, TRUE, "
        "{must_change}, 0"
        ")".format(
            username=_lit(clean_username),
            display_name=_lit(name),
            email=_lit(clean_email),
            password_hash=_lit(password_hash),
            role=_lit(clean_role),
            must_change=_lit(bool(must_change_password)),
        )
    )

    created = _query_one(
        "SELECT to_jsonb(t) FROM ("
        "SELECT {columns} FROM auth.users WHERE LOWER(username) = LOWER({username})"
        ") t".format(columns=_USER_COLUMNS, username=_lit(clean_username))
    )
    safe = _safe_user(created)

    write_audit_log(
        actor_user_id=(actor or {}).get("user_id"),
        actor_username=(actor or {}).get("username", ""),
        event_type="user_created",
        target_type="user",
        target_id=safe.get("user_id", clean_username),
        detail={
            "username": clean_username,
            "role": clean_role,
            "email": clean_email,
            "must_change_password": bool(must_change_password),
        },
        client_ip=client_ip,
    )

    return safe


def update_user(*, actor: Dict[str, Any], target_id: int,
                display_name: Optional[str] = None, email: Optional[str] = None,
                role: Optional[str] = None, is_active: Optional[bool] = None,
                client_ip: str = "") -> Dict[str, Any]:
    """更新使用者資料（顯示名稱 / 電子郵件 / 角色 / 啟用狀態）。

    安全設計：
        * 整個更新以**單一交易**執行，並先 ``LOCK TABLE auth.users IN SHARE ROW
          EXCLUSIVE MODE``，避免併發修改造成競態。
        * 更新前呼叫 ``check_admin_self_lockout()`` 防止管理員把自己鎖在系統外。
        * 若停用帳號或降級角色，則於同一交易內一併撤銷該使用者的全部 session。

    錯誤:
        ``ValueError``: 欄位驗證失敗、找不到使用者或觸發管理員自我鎖定防護。
    """
    target_user_id = int(target_id)
    actor_info = actor or {}
    actor_id = actor_info.get("user_id")
    actor_id = int(actor_id) if actor_id is not None else 0

    current = _fetch_user_row(target_user_id)
    if not current:
        raise ValueError("找不到指定使用者")

    current_role = current.get("role") or ""
    current_active = bool(current.get("is_active", True))

    new_role = validate_role(role) if role is not None else current_role
    new_active = bool(is_active) if is_active is not None else current_active

    new_display_name = current.get("display_name", "")
    if display_name is not None:
        new_display_name = (display_name or "").strip()
        if len(new_display_name) > 120:
            raise ValueError("顯示名稱長度不可超過 120 碼")

    new_email = current.get("email", "")
    if email is not None:
        new_email = validate_email(email)

    # --- 管理員自我鎖定防護（Python 端檢查） --------------------------
    admin_count_row = _query_one(
        "SELECT to_jsonb(t) FROM ("
        "SELECT COUNT(*)::int AS cnt FROM auth.users "
        "WHERE role = 'admin' AND is_active = TRUE"
        ") t"
    )
    active_admin_count = int((admin_count_row or {}).get("cnt") or 0)

    check_admin_self_lockout(
        actor_id,
        target_user_id,
        current_role,
        new_role,
        new_active,
        active_admin_count,
    )

    role_changed = new_role != current_role
    deactivated = (not new_active) and current_active
    revoke_all = role_changed or deactivated or (not new_active)

    # --- 單一交易：取得表鎖後再重讀狀態、檢查自鎖／最後管理員、更新與撤銷 session ---
    new_display_sql = _lit((display_name or "").strip()) if display_name is not None else "NULL"
    new_email_sql = _lit(validate_email(email)) if email is not None else "NULL"
    new_role_sql = _lit(validate_role(role)) if role is not None else "NULL"
    new_active_sql = _lit(bool(is_active)) if is_active is not None else "NULL"

    script = "\n".join([
        "BEGIN;",
        "LOCK TABLE auth.users IN SHARE ROW EXCLUSIVE MODE;",
        "DO $do_block$ "
        "DECLARE "
        "  v_role TEXT; v_active BOOLEAN; v_admins INT; "
        "  v_new_role TEXT; v_new_active BOOLEAN; "
        "  v_new_display TEXT; v_new_email TEXT; "
        "BEGIN "
        "  SELECT role, is_active, display_name, email "
        "    INTO v_role, v_active, v_new_display, v_new_email "
        "    FROM auth.users WHERE user_id = {target}; "
        "  IF NOT FOUND THEN RAISE EXCEPTION '找不到指定使用者'; END IF; "
        "  v_new_role := COALESCE({new_role}, v_role); "
        "  v_new_active := COALESCE({new_active}, v_active); "
        "  v_new_display := COALESCE({new_display}, v_new_display); "
        "  v_new_email := COALESCE({new_email}, v_new_email); "
        "  SELECT COUNT(*)::int INTO v_admins FROM auth.users "
        "   WHERE role = 'admin' AND is_active = TRUE; "
        "  IF {actor} = {target} AND (NOT v_new_active OR v_new_role <> 'admin') THEN "
        "    RAISE EXCEPTION '不可停用或降級自己的管理員帳號'; "
        "  END IF; "
        "  IF v_role = 'admin' AND (NOT v_new_active OR v_new_role <> 'admin') "
        "     AND v_admins <= 1 THEN "
        "    RAISE EXCEPTION '系統至少須保留一位啟用中的管理員'; "
        "  END IF; "
        "  UPDATE auth.users SET display_name = v_new_display, email = v_new_email, "
        "    role = v_new_role, is_active = v_new_active, updated_at = NOW() "
        "   WHERE user_id = {target}; "
        "  IF (NOT v_new_active) OR (v_new_role <> v_role) THEN "
        "    UPDATE auth.sessions SET revoked_at = NOW() "
        "     WHERE user_id = {target} AND revoked_at IS NULL; "
        "  END IF; "
        "END $do_block$;".format(
            target=_lit(target_user_id),
            actor=_lit(actor_id),
            new_role=new_role_sql,
            new_active=new_active_sql,
            new_display=new_display_sql,
            new_email=new_email_sql,
        ),
        "COMMIT;",
    ])
    revoke_all = False  # 供稽核摘要計算（以下以更新前後差異為準）
    updated_after = None

    try:
        _exec(script)
    except RuntimeError as exc:
        message = str(exc)
        if "管理員" in message:
            raise ValueError(
                "不可停用或降級自己的管理員帳號"
                if "自己的" in message
                else "系統至少須保留一位啟用中的管理員"
            ) from exc
        if "找不到指定使用者" in message:
            raise ValueError("找不到指定使用者") from exc
        raise
    updated_after = _fetch_user_row(target_user_id)
    if updated_after:
        new_role = updated_after.get("role", new_role)
        new_active = bool(updated_after.get("is_active", new_active))
        new_display_name = updated_after.get("display_name", new_display_name)
        new_email = updated_after.get("email", new_email)
        revoke_all = (not new_active) or (new_role != current_role)

    updated = _fetch_user_row(target_user_id)
    safe = _safe_user(updated)

    write_audit_log(
        actor_user_id=actor_id or None,
        actor_username=actor_info.get("username", ""),
        event_type="user_updated",
        target_type="user",
        target_id=target_user_id,
        detail={
            "before": {
                "display_name": current.get("display_name", ""),
                "email": current.get("email", ""),
                "role": current_role,
                "is_active": current_active,
            },
            "after": {
                "display_name": new_display_name,
                "email": new_email,
                "role": new_role,
                "is_active": new_active,
            },
            "sessions_revoked": bool(revoke_all),
        },
        client_ip=client_ip,
    )

    return safe


def reset_user_password(*, actor: Dict[str, Any], target_id: int, new_password: str,
                        must_change_password: bool = True,
                        client_ip: str = "") -> Dict[str, Any]:
    """重設指定使用者的密碼，並清除鎖定、撤銷其全部工作階段。"""
    target_user_id = int(target_id)
    actor_info = actor or {}

    validate_password_strength(new_password)

    current = _fetch_user_row(target_user_id)
    if not current:
        raise ValueError("找不到指定使用者")

    password_hash = hash_password(new_password)

    _exec(
        "BEGIN;\n"
        "UPDATE auth.users SET password_hash = {password_hash}, "
        "must_change_password = {must_change}, failed_attempts = 0, "
        "locked_until = NULL, updated_at = NOW() "
        "WHERE user_id = {target};\n"
        "UPDATE auth.sessions SET revoked_at = NOW() "
        "WHERE user_id = {target} AND revoked_at IS NULL;\n"
        "COMMIT;".format(
            password_hash=_lit(password_hash),
            must_change=_lit(bool(must_change_password)),
            target=_lit(target_user_id),
        )
    )

    updated = _fetch_user_row(target_user_id)
    safe = _safe_user(updated)

    write_audit_log(
        actor_user_id=actor_info.get("user_id"),
        actor_username=actor_info.get("username", ""),
        event_type="password_reset",
        target_type="user",
        target_id=target_user_id,
        detail={
            "username": current.get("username", ""),
            "must_change_password": bool(must_change_password),
            "sessions_revoked": True,
        },
        client_ip=client_ip,
    )

    return safe


def unlock_user(*, actor: Dict[str, Any], target_id: int,
                client_ip: str = "") -> Dict[str, Any]:
    """解除帳號鎖定（失敗次數歸零、清除鎖定時間）。"""
    target_user_id = int(target_id)
    actor_info = actor or {}

    current = _fetch_user_row(target_user_id)
    if not current:
        raise ValueError("找不到指定使用者")

    _exec(
        "UPDATE auth.users SET failed_attempts = 0, locked_until = NULL, "
        "updated_at = NOW() WHERE user_id = {target}".format(
            target=_lit(target_user_id)
        )
    )

    updated = _fetch_user_row(target_user_id)
    safe = _safe_user(updated)

    write_audit_log(
        actor_user_id=actor_info.get("user_id"),
        actor_username=actor_info.get("username", ""),
        event_type="user_unlocked",
        target_type="user",
        target_id=target_user_id,
        detail={
            "username": current.get("username", ""),
            "was_locked": bool(current.get("locked_until")),
        },
        client_ip=client_ip,
    )

    return safe


def change_own_password(*, user: Dict[str, Any], current_password: str,
                         new_password: str, keep_token: Optional[str] = None,
                         client_ip: str = "") -> Dict[str, Any]:
    """變更自己的密碼。

    流程：驗證舊密碼 → 檢查新密碼強度 → 更新雜湊並將 ``must_change_password``
    設為 FALSE → 撤銷其他工作階段（可保留 ``keep_token`` 對應的那一個）。

    錯誤:
        ``ValueError``: 舊密碼不正確、新密碼強度不足或找不到使用者。
    """
    user_info = user or {}
    user_id = user_info.get("user_id")
    if user_id is None:
        raise ValueError("缺少使用者資訊（user_id）")
    user_id = int(user_id)

    current = _fetch_user_row(user_id)
    if not current:
        raise ValueError("找不到指定使用者")

    if not verify_password(current_password if isinstance(current_password, str) else "",
                           current.get("password_hash") or ""):
        write_audit_log(
            actor_user_id=user_id,
            actor_username=current.get("username", ""),
            event_type="password_change_failed",
            target_type="user",
            target_id=user_id,
            detail={"reason": "current_password_mismatch"},
            client_ip=client_ip,
        )
        raise ValueError("目前密碼不正確")

    validate_password_strength(new_password)

    password_hash = hash_password(new_password)

    keep_hash = hash_session_token(keep_token) if keep_token else None
    keep_clause = (
        " AND token_hash <> {}".format(_lit(keep_hash)) if keep_hash else ""
    )
    _exec(
        "BEGIN;\n"
        "UPDATE auth.users SET password_hash = {password_hash}, "
        "must_change_password = FALSE, failed_attempts = 0, locked_until = NULL, "
        "updated_at = NOW() WHERE user_id = {target};\n"
        "UPDATE auth.sessions SET revoked_at = NOW() "
        "WHERE user_id = {target} AND revoked_at IS NULL{keep};\n"
        "COMMIT;".format(
            password_hash=_lit(password_hash),
            target=_lit(user_id),
            keep=keep_clause,
        )
    )

    updated = _fetch_user_row(user_id)
    safe = _safe_user(updated)

    write_audit_log(
        actor_user_id=user_id,
        actor_username=current.get("username", ""),
        event_type="password_changed",
        target_type="user",
        target_id=user_id,
        detail={"other_sessions_revoked": True},
        client_ip=client_ip,
    )

    return {
        "ok": True,
        "message": "密碼已更新",
        "user": safe,
    }


if __name__ == "__main__":  # pragma: no cover - 手動測試用
    print(json.dumps(ensure_schema_and_bootstrap_admin(), ensure_ascii=False, indent=2))
