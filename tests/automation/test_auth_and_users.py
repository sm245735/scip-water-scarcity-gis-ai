# -*- coding: utf-8 -*-
"""
test_auth_and_users.py

專題「水資源稀缺 GIS × AI」後端認證與使用者管理的自動化測試。

涵蓋範圍：
  1. 密碼雜湊（PBKDF2-SHA256，600000 迭代）與工作階段權杖雜湊。
  2. 使用者名稱／密碼強度／角色格式驗證。
  3. RBAC 權限矩陣（admin / analyst / viewer）與管理員自我鎖防護。
  4. Docker 部署檔案的安全設定（唯讀掛載、非 root 容器、健康檢查、NGINX 設定）。

設計原則：
  * 僅使用 Python 標準庫 `unittest`，不需安裝任何第三方套件。
  * 檔案以 UTF-8 編碼儲存，註解與說明採繁體中文。
  * 全程不連線資料庫、不啟動任何網路服務；僅進行純函式呼叫與靜態檔案內容檢查。
  * 測試只讀取本機檔案內容，不會修改任何既有檔案。
"""

from __future__ import annotations

import hashlib
import importlib
import inspect
import re
import sys
import unittest
from pathlib import Path

# ---------------------------------------------------------------------------
# 路徑設定
# ---------------------------------------------------------------------------
# tests/automation/test_auth_and_users.py → parents[2] = 專案根目錄
REPO = Path(__file__).resolve().parents[2]
DASHBOARD_DIR = REPO / "src" / "dashboard"

# 將 dashboard 模組路徑插入 sys.path，以便 import 後端認證模組
sys.path.insert(0, str(DASHBOARD_DIR))

# 認證相關模組候選名稱（依序嘗試，命中第一個提供該函式者）
_MODULE_CANDIDATES = (
    "auth",
    "auth_utils",
    "auth_service",
    "auth_core",
    "auth_manager",
    "security",
    "rbac",
    "permissions",
    "users",
    "user_service",
)

# 既有 Docker 啟動批次檔（位於專案根目錄的上一層）
LAUNCH_BAT = Path(r"D:\master_thesis\啟動Docker網頁服務.bat")


def _load_candidate_modules():
    """嘗試載入候選模組；單一模組載入失敗不影響其他模組。"""
    loaded = []
    for name in _MODULE_CANDIDATES:
        try:
            loaded.append(importlib.import_module(name))
        except Exception:  # noqa: BLE001 - 單一模組失敗不應中止整體測試
            continue
    return loaded


_MODULES = _load_candidate_modules()


def _require_callable(name: str):
    """取得模組中提供的函式；找不到則以清楚的訊息跳過該組測試。"""
    for module in _MODULES:
        candidate = getattr(module, name, None)
        if callable(candidate):
            return candidate
    raise unittest.SkipTest(
        f"找不到可呼叫的 {name}()：已嘗試模組 {_MODULE_CANDIDATES}，"
        f"搜尋路徑 {DASHBOARD_DIR}。若認證函式位於其他模組，"
        f"請將該模組名稱加入 _MODULE_CANDIDATES。"
    )


def _truthy(result) -> bool:
    """驗證函式可能回傳 bool 或 (bool, message)；此處統一取布林語意。"""
    if isinstance(result, tuple) and result:
        result = result[0]
    return bool(result)


def _can_access(fn, role: str, permission: str) -> bool:
    """呼叫 can_access；相容 (role, permission) 與 (permission, role) 兩種簽章。"""
    for args in ((role, permission), (permission, role)):
        try:
            result = fn(*args)
        except Exception:  # noqa: BLE001 - 換另一種參數順序試試
            continue
        if isinstance(result, (set, frozenset, list, tuple)) and all(
            isinstance(item, str) for item in result
        ):
            return permission in result
        return bool(result)
    return False


class _UserStub(dict):
    """同時支援 dict 取值與屬性取值的使用者物件，供簽章不明時的備援呼叫使用。"""

    def __init__(self, uid, role: str, is_active: bool = True, username: str = "tester"):
        super().__init__(
            id=uid,
            user_id=uid,
            uid=uid,
            role=role,
            is_active=is_active,
            active=is_active,
            username=username,
            name=username,
        )

    def __getattr__(self, item):
        try:
            return self[item]
        except KeyError as exc:  # pragma: no cover - 防禦性程式碼
            raise AttributeError(item) from exc

    def __eq__(self, other):
        if isinstance(other, _UserStub):
            return self.get("id") == other.get("id")
        return dict.__eq__(self, other)

    def __hash__(self):
        return hash(self.get("id"))


def _map_lockout_arguments(fn, *, current, target, role, active, count):
    """依 check_admin_self_lockout 的實際簽章，組出對應的呼叫參數。

    回傳 (positional_args, keyword_args)。
    """
    signature = inspect.signature(fn)
    params = [
        p
        for p in signature.parameters.values()
        if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
    ]
    lowered = {p.name: p.name.lower() for p in params}

    # 先辨識「識別碼類」參數（目前管理員 / 被操作對象）
    id_params = [
        p.name
        for p in params
        if "id" in lowered[p.name]
        or lowered[p.name].endswith("user")
        or lowered[p.name] in ("actor", "target")
    ]
    target_names, current_names, ambiguous = [], [], []
    for name in id_params:
        low = lowered[name]
        if any(k in low for k in ("target", "subject", "other", "modified", "victim")):
            target_names.append(name)
        elif any(k in low for k in ("current", "actor", "admin", "operator", "acting", "self")):
            current_names.append(name)
        else:
            ambiguous.append(name)

    # 命名不明者：依宣告順序，第一個視為目前管理員，其餘視為被操作對象
    for index, name in enumerate(ambiguous):
        if index == 0 and not current_names:
            current_names.append(name)
        else:
            target_names.append(name)

    values = {}
    for param in params:
        low = lowered[param.name]
        if param.name in target_names:
            values[param.name] = target
        elif param.name in current_names:
            values[param.name] = current
        elif "role" in low:
            values[param.name] = role
        elif "count" in low:
            values[param.name] = count
        elif "active" in low and "admin" not in low:
            values[param.name] = active
        elif "is_admin" in low or ("admin" in low and "id" not in low):
            values[param.name] = str(role).lower() == "admin"
        else:
            values[param.name] = None

    positional, keyword = [], {}
    for param in params:
        value = values.get(param.name)
        if value is None:
            continue
        if param.kind is param.POSITIONAL_ONLY:
            positional.append(value)
        else:
            keyword[param.name] = value
    return positional, keyword


def _invoke_lockout(fn, *, current_admin_id, target_id, target_role,
                    target_is_active, active_admin_count):
    """呼叫 check_admin_self_lockout；先以純 ID 呼叫，失敗再以使用者物件重試。"""
    attempts = (
        dict(current=current_admin_id, target=target_id, role=target_role,
             active=target_is_active, count=active_admin_count),
        dict(
            current=_UserStub(current_admin_id, "admin", True),
            target=_UserStub(target_id, target_role, target_is_active),
            role=target_role,
            active=target_is_active,
            count=active_admin_count,
        ),
    )
    last_error = None
    for attempt in attempts:
        try:
            positional, keyword = _map_lockout_arguments(fn, **attempt)
        except Exception:  # noqa: BLE001 - 簽章解析失敗時換下一種嘗試
            continue
        try:
            return fn(*positional, **keyword)
        except ValueError:
            raise  # 預期中的保護機制例外，直接往外拋
        except (TypeError, AttributeError, KeyError) as exc:
            last_error = exc
            continue
    if last_error is not None:
        raise last_error
    raise TypeError("無法以合理簽章呼叫 check_admin_self_lockout()")


def _read_text(path: Path) -> str:
    """讀取文字檔；容忍 BOM 與編碼雜訊。"""
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _find_first(candidates):
    """回傳第一個存在的路徑；若皆不存在則回傳主要候選（供斷言提示用）。"""
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


class TestAuthCryptoAndValidation(unittest.TestCase):
    """密碼雜湊、密碼學工具與輸入欄位驗證。"""

    @classmethod
    def setUpClass(cls):
        cls.hash_password = staticmethod(_require_callable("hash_password"))
        cls.verify_password = staticmethod(_require_callable("verify_password"))
        cls.validate_username = staticmethod(_require_callable("validate_username"))
        cls.validate_password_strength = staticmethod(_require_callable("validate_password_strength"))
        cls.validate_role = staticmethod(_require_callable("validate_role"))
        cls.hash_session_token = staticmethod(_require_callable("hash_session_token"))

        cls.sample_password = "StrongPass123!"
        cls.sample_hash = cls.hash_password(cls.sample_password)
        # 判定 verify_password 的參數順序：(password, hash) 或 (hash, password)
        cls.password_first = True
        for password_first in (True, False):
            args = (
                (cls.sample_password, cls.sample_hash)
                if password_first
                else (cls.sample_hash, cls.sample_password)
            )
            try:
                if bool(cls.verify_password(*args)):
                    cls.password_first = password_first
                    break
            except Exception:  # noqa: BLE001 - 順序不符時跳過
                continue

    def _verify(self, password, stored_hash) -> bool:
        """以固定參數順序呼叫 verify_password；拋出例外視為驗證未通過。"""
        args = (
            (password, stored_hash)
            if self.password_first
            else (stored_hash, password)
        )
        try:
            return bool(self.verify_password(*args))
        except Exception:  # noqa: BLE001 - 不允許例外被當成 True
            return False

    # -- 密碼雜湊 ---------------------------------------------------------
    def test_password_hash_uses_pbkdf2_sha256_with_600000_iterations(self):
        """hash_password 必須輸出 pbkdf2_sha256$600000$<salt>$<hash> 格式。"""
        hashed = self.hash_password(self.sample_password)

        self.assertIsInstance(hashed, str, "hash_password 必須回傳字串")
        parts = hashed.split("$")
        self.assertEqual(
            len(parts), 4,
            f"雜湊值應有四段（演算法/迭代次數/salt/hash），實際為：{hashed!r}",
        )
        self.assertEqual(parts[0], "pbkdf2_sha256", "演算法必須為 pbkdf2_sha256")
        self.assertEqual(parts[1], "600000", "PBKDF2 迭代次數必須為 600000")
        self.assertTrue(parts[2], "salt 不得為空字串")
        self.assertTrue(parts[3], "hash 不得為空字串")
        self.assertRegex(
            hashed,
            r"^pbkdf2_sha256\$600000\$[^$]+\$[^$]+$",
            "雜湊格式不符 pbkdf2_sha256$600000$<salt>$<hash>",
        )

    def test_verify_password_accepts_correct_password(self):
        """正確密碼必須驗證成功。"""
        self.assertTrue(
            self._verify(self.sample_password, self.sample_hash),
            "正確密碼應驗證通過",
        )

    def test_verify_password_rejects_wrong_password(self):
        """錯誤密碼必須驗證失敗。"""
        self.assertFalse(
            self._verify("WrongPassword999!", self.sample_hash),
            "錯誤密碼不應驗證通過",
        )

    def test_verify_password_rejects_malformed_hash(self):
        """雜湊值格式損毀時必須回傳 False。"""
        for malformed in (
            "not-a-hash",
            "pbkdf2_sha256$600000$",
            "pbkdf2_sha256$600000$onlysalt",
            "plaintext_password",
            "",
        ):
            with self.subTest(malformed=malformed):
                self.assertFalse(
                    self._verify(self.sample_password, malformed),
                    f"格式非法的雜湊值不應驗證通過：{malformed!r}",
                )

    def test_verify_password_rejects_non_string_input(self):
        """非字串輸入（整數、None、列表）必須回傳 False。"""
        for invalid in (12345, None, ["StrongPass123!"], {"pwd": "x"}):
            with self.subTest(invalid=invalid):
                self.assertFalse(
                    self._verify(invalid, self.sample_hash),
                    f"非字串密碼不應驗證通過：{invalid!r}",
                )

    def test_same_password_yields_different_hashes(self):
        """同一密碼雜湊兩次結果必須不同（salt 隨機）。"""
        first = self.hash_password(self.sample_password)
        second = self.hash_password(self.sample_password)

        self.assertNotEqual(first, second, "相同密碼的雜湊值必須因隨機 salt 而不同")
        self.assertNotEqual(
            first.split("$")[2],
            second.split("$")[2],
            "兩次雜湊的 salt 必須不同",
        )
        # 兩份雜湊皆應可驗證通過
        self.assertTrue(self._verify(self.sample_password, first))
        self.assertTrue(self._verify(self.sample_password, second))

    # -- 使用者名稱驗證 ---------------------------------------------------
    def test_validate_username_accepts_valid_names(self):
        """合法使用者名稱應被接受。"""
        for username in ("admin", "prof.wang_01"):
            with self.subTest(username=username):
                self.assertTrue(
                    _truthy(self.validate_username(username)),
                    f"合法使用者名稱應通過驗證：{username!r}",
                )

    def test_validate_username_rejects_invalid_names(self):
        """太短、含空白或含非法字元的使用者名稱應被拒絕。"""
        cases = {
            "ab": "長度不足",
            "bad name": "含空白",
            "a;drop": "含非法字元",
        }
        for username, reason in cases.items():
            with self.subTest(username=username):
                with self.assertRaises(ValueError, msg=f"使用者名稱應被拒絕（{reason}）：{username!r}"):
                    self.validate_username(username)

    # -- 密碼強度驗證 -----------------------------------------------------
    def test_validate_password_strength_accepts_strong_password(self):
        """符合規範的強密碼應被接受（合法時不拋例外）。"""
        self.assertIsNone(self.validate_password_strength("Thesis2027!"))

    def test_validate_password_strength_rejects_weak_passwords(self):
        """過短、缺數字、缺英文字母的密碼應被拒絕。"""
        cases = {
            "short1A": "長度不足 10 碼",
            "onlylettersxx": "缺少數字",
            "123456789012": "缺少英文字母",
        }
        for password, reason in cases.items():
            with self.subTest(password=password):
                with self.assertRaises(ValueError, msg=f"密碼應被拒絕（{reason}）：{password!r}"):
                    self.validate_password_strength(password)

    # -- 角色驗證（兩級：admin / user） ------------------------------------
    def test_validate_role_accepts_known_roles(self):
        """admin / USER 皆為合法角色（大小寫正規化為小寫）。"""
        for role in ("admin", "ADMIN", "user", "USER"):
            with self.subTest(role=role):
                self.assertEqual(self.validate_role(role), role.lower())

    def test_validate_role_rejects_unknown_role(self):
        """已淘汰角色（analyst / viewer）或未定義角色（superadmin）必須被拒絕。"""
        for bad in ("analyst", "viewer", "superadmin"):
            with self.subTest(role=bad):
                with self.assertRaises(ValueError):
                    self.validate_role(bad)

    # -- 工作階段權杖 -----------------------------------------------------
    def test_hash_session_token_returns_sha256_hex(self):
        """hash_session_token 必須輸出 64 碼小寫十六進位 SHA-256，且不同於明文。"""
        token = self.hash_session_token("abc")

        self.assertIsInstance(token, str, "hash_session_token 必須回傳字串")
        self.assertRegex(token, r"^[0-9a-f]{64}$", "必須為 64 碼小寫 hex")
        self.assertEqual(
            token,
            hashlib.sha256(b"abc").hexdigest(),
            "必須等於 SHA-256('abc') 的小寫 hex 值",
        )
        self.assertNotEqual(token, "abc", "雜湊後不得與明文相同")

        # 相同輸入必須產生相同輸出（可重現的雜湊）
        self.assertEqual(token, self.hash_session_token("abc"))


class TestRBACAndLockout(unittest.TestCase):
    """角色權限矩陣與管理員自我鎖防護。"""

    @classmethod
    def setUpClass(cls):
        cls.can_access = staticmethod(_require_callable("can_access"))
        cls.check_admin_self_lockout = staticmethod(_require_callable("check_admin_self_lockout"))

    def test_admin_has_all_permissions(self):
        """admin（管理人員）應擁有全部 7 項權限。"""
        permissions = (
            "view_dashboard",
            "analyze_data",
            "access_admin",
            "run_jobs",
            "promote_model",
            "override_promote",
            "manage_users",
        )
        for permission in permissions:
            with self.subTest(permission=permission):
                self.assertTrue(
                    _can_access(self.can_access, "admin", permission),
                    f"admin 應擁有 {permission} 權限",
                )

    def test_user_permissions(self):
        """user（一般使用者）僅可檢視結果與分析，不可進入後台或操作管理功能。"""
        for permission in ("view_dashboard", "analyze_data"):
            with self.subTest(permission=permission):
                self.assertTrue(
                    _can_access(self.can_access, "user", permission),
                    f"user 應擁有 {permission} 權限",
                )
        for permission in (
            "access_admin",
            "run_jobs",
            "promote_model",
            "override_promote",
            "manage_users",
        ):
            with self.subTest(permission=permission):
                self.assertFalse(
                    _can_access(self.can_access, "user", permission),
                    f"user 不應擁有 {permission} 權限",
                )

    def test_legacy_roles_denied_all(self):
        """舊角色 analyst / viewer 不再享有任何權限。"""
        for old_role in ("analyst", "viewer"):
            for permission in ("view_dashboard", "access_admin", "run_jobs", "manage_users"):
                with self.subTest(role=old_role, permission=permission):
                    self.assertFalse(_can_access(self.can_access, old_role, permission))

    # -- 自我鎖防護 -------------------------------------------------------
    def test_admin_cannot_deactivate_self(self):
        """管理員不得停用自己，否則可能造成無人可管理。"""
        with self.assertRaises(ValueError):
            _invoke_lockout(
                self.check_admin_self_lockout,
                current_admin_id=1,
                target_id=1,
                target_role="admin",
                target_is_active=False,
                active_admin_count=2,
            )

    def test_admin_cannot_demote_self(self):
        """管理員不得降級自己的角色（自我降權）。"""
        with self.assertRaises(ValueError):
            _invoke_lockout(
                self.check_admin_self_lockout,
                current_admin_id=1,
                target_id=1,
                target_role="user",
                target_is_active=True,
                active_admin_count=2,
            )

    def test_cannot_deactivate_last_active_admin(self):
        """當活躍管理員僅剩一位時，不得停用該位管理員。"""
        with self.assertRaises(ValueError):
            _invoke_lockout(
                self.check_admin_self_lockout,
                current_admin_id=1,
                target_id=2,
                target_role="admin",
                target_is_active=False,
                active_admin_count=1,
            )

    def test_can_deactivate_another_admin_when_two_admins_remain(self):
        """仍有兩位活躍管理員時，允許停用另一位管理員。"""
        result = _invoke_lockout(
            self.check_admin_self_lockout,
            current_admin_id=1,
            target_id=2,
            target_role="admin",
            target_is_active=False,
            active_admin_count=2,
        )
        # 若函式回傳布林值，代表 True 為允許
        if isinstance(result, bool):
            self.assertTrue(result, "仍有兩位管理員時應允許停用其他管理員")

    def test_can_deactivate_user(self):
        """停用一般使用者（user）不受此保護限制。"""
        result = _invoke_lockout(
            self.check_admin_self_lockout,
            current_admin_id=1,
            target_id=3,
            target_role="user",
            target_is_active=False,
            active_admin_count=2,
        )
        if isinstance(result, bool):
            self.assertTrue(result, "停用 viewer 應被允許")


class TestDockerDeploymentSecurity(unittest.TestCase):
    """Docker 與 Nginx 部署設定的安全檢查（純靜態檔案內容檢查）。"""

    @classmethod
    def setUpClass(cls):
        cls.compose_file = _find_first([
            REPO / "compose.web.yaml",
            REPO / "deploy" / "compose.web.yaml",
            REPO / "docker" / "compose.web.yaml",
        ])
        cls.dockerfile = _find_first([
            REPO / "docker" / "web.Dockerfile",
            REPO / "deploy" / "docker" / "web.Dockerfile",
        ])
        cls.nginx_conf = _find_first([
            REPO / "docker" / "nginx.conf",
            REPO / "deploy" / "docker" / "nginx.conf",
        ])
        cls.schema_sql = _find_first([
            REPO / "src" / "dashboard" / "auth_schema.sql",
            DASHBOARD_DIR / "auth_schema.sql",
        ])

    # -- compose.web.yaml -------------------------------------------------
    def test_compose_file_exists(self):
        """compose.web.yaml 必須存在。"""
        self.assertTrue(
            self.compose_file.exists(),
            f"找不到 compose.web.yaml（預期路徑：{self.compose_file}）",
        )

    def test_compose_file_does_not_mount_docker_socket(self):
        """不得掛載 docker.sock，避免容器逃逸。"""
        self.assertTrue(self.compose_file.exists(), "compose.web.yaml 不存在")
        content = _read_text(self.compose_file)
        self.assertNotIn(
            "docker.sock",
            content,
            "compose.web.yaml 不得掛載 /var/run/docker.sock",
        )

    def test_compose_file_marks_data_volumes_read_only(self):
        """指定的資料與模型掛載皆須以 :ro 唯讀方式掛載。"""
        self.assertTrue(self.compose_file.exists(), "compose.web.yaml 不存在")
        content = _read_text(self.compose_file)
        lines = content.splitlines()
        ro_lines = [line for line in lines if ":ro" in line]

        for tag in ("20260920", "recovery_baselines_v2", "recovery_lstm_v2", "v3_20261227"):
            with self.subTest(tag=tag):
                matched = [line for line in lines if tag in line]
                self.assertTrue(
                    matched,
                    f"compose.web.yaml 中找不到 {tag} 的相關設定",
                )
                self.assertTrue(
                    any(":ro" in line for line in matched)
                    or any(tag in line for line in ro_lines),
                    f"{tag} 對應的掛載未標記 :ro 唯讀",
                )

    # -- Dockerfile -------------------------------------------------------
    def test_web_dockerfile_exists(self):
        """docker/web.Dockerfile 必須存在。"""
        self.assertTrue(
            self.dockerfile.exists(),
            f"找不到 web.Dockerfile（預期路徑：{self.dockerfile}）",
        )

    def test_web_dockerfile_runs_as_non_root_user(self):
        """容器必須以非 root 的 appuser 身分執行。"""
        self.assertTrue(self.dockerfile.exists(), "web.Dockerfile 不存在")
        content = _read_text(self.dockerfile)
        self.assertRegex(
            content,
            r"(?im)^\s*USER\s+appuser\b",
            "Dockerfile 必須包含 USER appuser（非 root 執行）",
        )

    def test_web_dockerfile_defines_healthcheck(self):
        """Dockerfile 必須定義 HEALTHCHECK。"""
        self.assertTrue(self.dockerfile.exists(), "web.Dockerfile 不存在")
        content = _read_text(self.dockerfile)
        self.assertRegex(
            content,
            r"(?im)^\s*HEALTHCHECK\b",
            "Dockerfile 缺少 HEALTHCHECK 指令",
        )

    # -- nginx.conf -------------------------------------------------------
    def test_nginx_conf_exists(self):
        """docker/nginx.conf 必須存在。"""
        self.assertTrue(
            self.nginx_conf.exists(),
            f"找不到 nginx.conf（預期路徑：{self.nginx_conf}）",
        )

    def test_nginx_conf_hides_server_tokens(self):
        """nginx 必須關閉 server_tokens 以隱藏版本資訊。"""
        self.assertTrue(self.nginx_conf.exists(), "nginx.conf 不存在")
        content = _read_text(self.nginx_conf)
        self.assertRegex(
            content,
            r"(?i)server_tokens\s+off\s*;",
            "nginx.conf 必須設定 server_tokens off;",
        )

    def test_nginx_conf_proxies_to_thesis_web(self):
        """nginx 必須將流量反向代理至 thesis_web 服務。"""
        self.assertTrue(self.nginx_conf.exists(), "nginx.conf 不存在")
        content = _read_text(self.nginx_conf)
        self.assertIn(
            "proxy_pass http://thesis_web",
            content,
            "nginx.conf 必須包含 proxy_pass http://thesis_web",
        )

    def test_nginx_conf_sets_x_forwarded_proto(self):
        """nginx 必須傳遞 X-Forwarded-Proto 標頭。"""
        self.assertTrue(self.nginx_conf.exists(), "nginx.conf 不存在")
        content = _read_text(self.nginx_conf)
        self.assertIn(
            "X-Forwarded-Proto",
            content,
            "nginx.conf 必須設定 X-Forwarded-Proto",
        )

    # -- Windows 啟動批次檔 ----------------------------------------------
    def test_launch_bat_exists_and_uses_compose_web(self):
        """啟動 Docker 網頁服務的批次檔必須存在並使用 compose.web.yaml。"""
        self.assertTrue(
            LAUNCH_BAT.exists(),
            f"找不到啟動批次檔：{LAUNCH_BAT}",
        )
        content = _read_text(LAUNCH_BAT)
        self.assertIn(
            "compose.web.yaml",
            content,
            "啟動批次檔必須引用 compose.web.yaml",
        )

    # -- auth_schema.sql --------------------------------------------------
    def test_auth_schema_sql_exists(self):
        """src/dashboard/auth_schema.sql 必須存在。"""
        self.assertTrue(
            self.schema_sql.exists(),
            f"找不到 auth_schema.sql（預期路徑：{self.schema_sql}）",
        )

    def test_auth_schema_sql_contains_expected_objects(self):
        """auth_schema.sql 必須建立 auth schema 與三個資料表。"""
        self.assertTrue(self.schema_sql.exists(), "auth_schema.sql 不存在")
        content = _read_text(self.schema_sql)
        self.assertIn(
            "CREATE SCHEMA IF NOT EXISTS auth",
            content,
            "缺少 CREATE SCHEMA IF NOT EXISTS auth",
        )
        for table in ("auth.users", "auth.sessions", "auth.audit_logs"):
            with self.subTest(table=table):
                self.assertIn(table, content, f"auth_schema.sql 缺少 {table}")


class TestCloudflareTunnelSecurity(unittest.TestCase):
    """Cloudflare Tunnel HTTPS（trycloudflare 與 Named Tunnel）安全邊界測試。"""

    def test_trycloudflare_gate_respects_env_flag(self):
        """ALLOW_TRYCLOUDFLARE 預設拒絕；開啟時僅允許合法 https://*.trycloudflare.com。"""
        import os
        import admin_server  # noqa: E402

        old = os.environ.get("ALLOW_TRYCLOUDFLARE")
        try:
            os.environ["ALLOW_TRYCLOUDFLARE"] = "false"
            self.assertFalse(admin_server.is_allowed_host_header("abc-test.trycloudflare.com"))
            self.assertFalse(admin_server.is_allowed_origin("https://abc-test.trycloudflare.com"))

            os.environ["ALLOW_TRYCLOUDFLARE"] = "true"
            self.assertTrue(admin_server.is_allowed_host_header("abc-test.trycloudflare.com"))
            self.assertTrue(admin_server.is_allowed_origin("https://abc-test.trycloudflare.com"))
            # 嚴禁 http:// 或偽造網域
            self.assertFalse(admin_server.is_allowed_origin("http://abc-test.trycloudflare.com"))
            self.assertFalse(admin_server.is_allowed_host_header("evil-trycloudflare.com"))
            self.assertFalse(admin_server.is_allowed_host_header("a.b.trycloudflare.com"))
        finally:
            if old is None:
                os.environ.pop("ALLOW_TRYCLOUDFLARE", None)
            else:
                os.environ["ALLOW_TRYCLOUDFLARE"] = old

    def test_nginx_and_compose_cloudflare_hardening(self):
        """nginx.conf 與 compose.web.yaml 必須包含 Cloudflare HTTPS 與 HSTS 安全設定。"""
        nginx_txt = _read_text(REPO / "docker" / "nginx.conf")
        for token in ("$real_scheme", "Strict-Transport-Security", "http_cf_connecting_ip"):
            with self.subTest(nginx=token):
                self.assertIn(token, nginx_txt)
        compose_txt = _read_text(REPO / "compose.web.yaml")
        for token in ("tunnel-quick", "tunnel-named", "no-new-privileges:true", "ALLOW_TRYCLOUDFLARE"):
            with self.subTest(compose=token):
                self.assertIn(token, compose_txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
