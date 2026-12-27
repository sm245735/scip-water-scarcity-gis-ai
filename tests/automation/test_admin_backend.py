#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_admin_backend.py — 後台服務與人工重訓流程的自動化測試（繁體中文）

測試範圍
--------
1. ``TestManualRetrainValidation``：人工重訓參數解析、輸出路徑白名單、防洩漏挑模規則。
2. ``TestAdminServerSecurity``：loopback 主機白名單、WSL 路徑轉換、任務請求白名單、
   模型晉升守門（QC / 退步 / 人工覆寫）與「禁止 shell=True」靜態檢查。
3. ``TestSidebarDashboardArtifacts``：啟動批次檔與儀表板 HTML 的產出物靜態檢查。

設計原則
--------
- 僅使用 Python 標準庫 ``unittest``，不連資料庫、不啟動網路 server。
- 所有 ``ValueError`` 斷言都直接檢查例外型別，避免寬鬆的 ``assertRaises(Exception)``。
- 守門結果以 ``unittest.mock`` 注入，讓「退步 / 不退步」情境完全可重現。
"""

from __future__ import annotations

import ast
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

# ---------------------------------------------------------------------------
# 路徑設定：REPO = tests/automation/test_admin_backend.py → parents[2] 即 repo 根目錄
# ---------------------------------------------------------------------------
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src/automation"))
sys.path.insert(0, str(REPO / "src/dashboard"))

import admin_server  # noqa: E402  （需先加入 sys.path 才能匯入）
import manual_retrain  # noqa: E402

# 啟動批次檔位於 repo 根目錄的上一層（D:\master_thesis）
BAT_CANDIDATES = (
    REPO.parent / "啟動儀表板與後台.bat",
    Path("D:/master_thesis/啟動儀表板與後台.bat"),
)
DASHBOARD_HTML = REPO / "data" / "dashboard" / "taiwan_science_parks_map.html"


def _read_text(path: Path) -> str:
    """以 UTF-8 讀取文字檔（容錯 Windows 預設編碼）。"""
    return path.read_text(encoding="utf-8", errors="replace")


def _strip_docstrings_and_comments(source: str) -> str:
    """移除註解與 docstring，只留下真正的程式碼字串。"""
    tree = ast.parse(source)
    doc_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                for lineno in range(body[0].lineno, body[0].end_lineno + 1):
                    doc_lines.add(lineno)
    kept: list[str] = []
    for idx, line in enumerate(source.splitlines(), start=1):
        if idx in doc_lines:
            continue
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        kept.append(line)
    return "\n".join(kept)


class TestManualRetrainValidation(unittest.TestCase):
    """人工重訓工具（src/automation/manual_retrain.py）的輸入驗證與挑模規則。"""

    def test_parse_parks_accepts_whitelist_subset(self) -> None:
        """合法園區清單應解析成白名單子集，並保持輸入順序。"""
        self.assertEqual(manual_retrain.parse_parks("hsinchu,central"), ["hsinchu", "central"])

    def test_parse_parks_rejects_unknown_park(self) -> None:
        """非白名單園區必須直接 ValueError，避免打錯字就默默少跑一座水庫。"""
        with self.assertRaises(ValueError):
            manual_retrain.parse_parks("invalid_park")

    def test_parse_horizons_accepts_allowed_values(self) -> None:
        """合法預測窗長（7 / 14）應解析成整數清單。"""
        self.assertEqual(manual_retrain.parse_horizons("7,14"), [7, 14])

    def test_parse_horizons_rejects_out_of_range(self) -> None:
        """超出白名單的窗長（30）必須 ValueError。"""
        with self.assertRaises(ValueError):
            manual_retrain.parse_horizons("30")

    def test_validate_output_dir_allows_manual_runs(self) -> None:
        """data/research/manual_runs/ 之下的輸出目錄應被允許。"""
        target = REPO / "data" / "research" / "manual_runs" / "run_test"
        existed_before = target.exists()
        try:
            resolved = manual_retrain.validate_output_dir(target, repo_root=REPO)
            self.assertTrue(str(resolved).endswith("run_test"))
            self.assertTrue(resolved.exists())
        finally:
            # validate_output_dir 會建立目錄；測試結束後清理，避免污染 repo
            if not existed_before and target.exists():
                os.rmdir(target)

    def test_validate_output_dir_rejects_protected_paths(self) -> None:
        """受保護路徑（recovery_lstm_v2 / v3_20261227 / 20260920）一律 ValueError。"""
        forbidden = (
            REPO / "data" / "research" / "recovery_lstm_v2" / "x",
            REPO / "data" / "research" / "v3_20261227" / "x",
            REPO / "data" / "recovery" / "20260920" / "x",
        )
        for path in forbidden:
            with self.subTest(path=str(path)):
                with self.assertRaises(ValueError):
                    manual_retrain.validate_output_dir(path, repo_root=REPO)

    def test_select_best_by_val_rmse_ignores_test_metrics(self) -> None:
        """防洩漏：只以 val.rmse_pp 挑最小，test 誤差更低者不得被選中。"""
        models = {
            "ridge": {
                "val": {"rmse_pp": 4.37, "mae_pp": 3.10, "n": 100},
                "test": {"rmse_pp": 5.80, "mae_pp": 4.40, "n": 120},
            },
            "lstm": {
                # test 誤差明顯較低，但 val 較差 → 絕不可被選中
                "val": {"rmse_pp": 6.10, "mae_pp": 4.90, "n": 100},
                "test": {"rmse_pp": 3.20, "mae_pp": 2.70, "n": 120},
            },
            "random_forest": {
                "val": {"rmse_pp": 5.02, "mae_pp": 3.80, "n": 100},
                "test": {"rmse_pp": 4.90, "mae_pp": 3.90, "n": 120},
            },
        }
        best_name, best_entry = manual_retrain.select_best_by_val_rmse(models)
        self.assertEqual(best_name, "ridge")
        self.assertIs(best_entry, models["ridge"])
        # 前置條件：lstm 的 test rmse 確實更低，用來證明挑模沒有偷看 test
        self.assertLess(models["lstm"]["test"]["rmse_pp"], models["ridge"]["test"]["rmse_pp"])

    def test_select_best_by_val_rmse_skips_invalid_entries(self) -> None:
        """缺少 val.rmse_pp 或非有限值的候選應被略過；空字典回傳 (None, None)。"""
        models = {
            "no_val": {"test": {"rmse_pp": 1.0}},
            "bad_val": {"val": {"rmse_pp": "not-a-number"}},
            "good": {"val": {"rmse_pp": 4.0}, "test": {"rmse_pp": 9.9}},
        }
        best_name, best_entry = manual_retrain.select_best_by_val_rmse(models)
        self.assertEqual(best_name, "good")
        self.assertIs(best_entry, models["good"])
        self.assertEqual(manual_retrain.select_best_by_val_rmse({}), (None, None))


class TestAdminServerSecurity(unittest.TestCase):
    """後台服務（src/dashboard/admin_server.py）的安全與守門行為。"""

    def test_validate_loopback_host_accepts_local_hosts(self) -> None:
        """僅允許 loopback 主機：127.0.0.1 / localhost / ::1。"""
        for host in ("127.0.0.1", "localhost", "::1"):
            with self.subTest(host=host):
                self.assertEqual(admin_server.validate_loopback_host(host), host.lower())

    def test_validate_loopback_host_rejects_remote_hosts(self) -> None:
        """0.0.0.0 / 區網 IP / 網域名稱一律 ValueError。"""
        for host in ("0.0.0.0", "192.168.1.1", "example.com"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    admin_server.validate_loopback_host(host)

    def test_windows_to_wsl_path(self) -> None:
        """Windows 路徑應轉成 WSL 的 /mnt/<letter>/... 格式。"""
        self.assertEqual(
            admin_server.windows_to_wsl_path(Path(r"D:\master_thesis\foo\bar.py")),
            "/mnt/d/master_thesis/foo/bar.py",
        )

    def test_validate_job_request_accepts_legal_retrain(self) -> None:
        """合法 retrain_models 請求應通過，並帶回正規化後的預設值。"""
        action, params = admin_server.validate_job_request({"action": "retrain_models"})
        self.assertEqual(action, "retrain_models")
        self.assertEqual(params["parks"], list(admin_server.ALLOWED_PARKS))
        self.assertEqual(params["horizons"], list(admin_server.ALLOWED_HORIZONS))
        self.assertEqual(params["mode"], "quick")
        self.assertEqual(params["train_start_year"], 2016)
        self.assertTrue(params["auto_gate"])
        self.assertFalse(params["dry_run"])
        self.assertFalse(params["rebuild_after"])

    def test_validate_job_request_rejects_unknown_action(self) -> None:
        """未知 action（如 rm_rf）必須 ValueError。"""
        with self.assertRaises(ValueError):
            admin_server.validate_job_request({"action": "rm_rf"})

    def test_validate_job_request_rejects_illegal_mode(self) -> None:
        """非法 mode 必須 ValueError。"""
        with self.assertRaises(ValueError):
            admin_server.validate_job_request({"action": "retrain_models", "mode": "turbo"})

    def test_validate_job_request_rejects_illegal_train_start_year(self) -> None:
        """非法 train_start_year（如 2010）必須 ValueError。"""
        with self.assertRaises(ValueError):
            admin_server.validate_job_request(
                {"action": "retrain_models", "train_start_year": 2010}
            )

    def test_validate_job_request_rejects_extra_fields_for_crawl_news(self) -> None:
        """crawl_news 不接受任何額外欄位夾帶。"""
        with self.assertRaises(ValueError):
            admin_server.validate_job_request(
                {"action": "crawl_news", "shell_cmd": "rm -rf /"}
            )

    # -- 模型晉升守門 -------------------------------------------------------------

    @staticmethod
    def _challenger(**overrides) -> dict:
        """建立一個預設通過 QC 的 challenger 候選模型。"""
        target = {"role": "challenger", "qc_passed": True, "val_rmse": 4.0}
        target.update(overrides)
        return target

    def test_qc_failed_cannot_be_overridden(self) -> None:
        """QC 未通過即使 manual_override=True 也一律 409。"""
        status, body = admin_server.decide_model_promotion(
            self._challenger(qc_passed=False),
            {"val_rmse": 5.0},
            manual_override=True,
            reason="測試覆寫理由",
        )
        self.assertEqual(status, 409)
        self.assertFalse(body.get("ok", True))
        self.assertIsNot(body.get("manual_override_used"), True)

    def test_regression_without_override_requires_override(self) -> None:
        """守門退步且未人工覆寫 → 409，且 requires_override 為 True。"""
        with mock.patch.object(
            admin_server,
            "_evaluate_gate",
            return_value=(False, "rmse_regressed: challenger=5.0 > champion=4.0"),
        ):
            status, body = admin_server.decide_model_promotion(
                self._challenger(val_rmse=5.0), {"val_rmse": 4.0}
            )
        self.assertEqual(status, 409)
        self.assertTrue(body.get("requires_override"))
        self.assertIsNot(body.get("manual_override_used"), True)

    def test_regression_with_short_reason_is_rejected(self) -> None:
        """退步 + 人工覆寫但理由少於 4 字 → 仍為 409。"""
        with mock.patch.object(
            admin_server,
            "_evaluate_gate",
            return_value=(False, "rmse_regressed: challenger=5.0 > champion=4.0"),
        ):
            status, body = admin_server.decide_model_promotion(
                self._challenger(val_rmse=5.0),
                {"val_rmse": 4.0},
                manual_override=True,
                reason="短",
            )
        self.assertEqual(status, 409)
        self.assertTrue(body.get("requires_override"))

    def test_regression_with_valid_reason_is_promoted(self) -> None:
        """退步 + 人工覆寫且理由 >= 4 字 → 200，且 promoted_reason 標記 [人工覆寫]。"""
        with mock.patch.object(
            admin_server,
            "_evaluate_gate",
            return_value=(False, "rmse_regressed: challenger=5.0 > champion=4.0"),
        ):
            status, body = admin_server.decide_model_promotion(
                self._challenger(val_rmse=5.0),
                {"val_rmse": 4.0},
                manual_override=True,
                reason="測試覆寫理由",
            )
        self.assertEqual(status, 200)
        self.assertIn("[人工覆寫]", body.get("promoted_reason", ""))
        self.assertTrue(body.get("manual_override_used"))

    def test_no_regression_is_promoted_without_override(self) -> None:
        """不退步 → 200，且 manual_override_used 為 False。"""
        with mock.patch.object(
            admin_server,
            "_evaluate_gate",
            return_value=(True, "approved: challenger_val_rmse=4.0 <= champion_val_rmse=5.0"),
        ):
            status, body = admin_server.decide_model_promotion(
                self._challenger(val_rmse=4.0), {"val_rmse": 5.0}
            )
        self.assertEqual(status, 200)
        self.assertIs(body.get("manual_override_used"), False)

    def test_existing_champion_is_noop(self) -> None:
        """目標已是現任 Champion → 200 且 noop=True。"""
        status, body = admin_server.decide_model_promotion(
            {"role": "champion", "qc_passed": True, "val_rmse": 4.0}, None
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.get("noop"))

    def test_real_gate_classifies_regression_without_db(self) -> None:
        """真實守門純函式（不碰 DB）：val_rmse 變差即判退步，變好即核准。"""
        gate = admin_server.load_model_registry_gate()
        if gate is None:  # pragma: no cover - 環境未提供守門模組時略過
            self.skipTest("model_registry_gate 不可用")
        approved, reason = gate.evaluate_challenger_promotion(
            {"qc_passed": True, "val_rmse": 5.0}, {"val_rmse": 4.0}
        )
        self.assertFalse(approved)
        self.assertIn("rmse_regressed", reason)
        approved, reason = gate.evaluate_challenger_promotion(
            {"qc_passed": True, "val_rmse": 3.0}, {"val_rmse": 4.0}
        )
        self.assertTrue(approved)
        self.assertIn("approved", reason)

    # -- 靜態程式碼檢查 -----------------------------------------------------------

    def test_no_shell_true_in_backend_sources(self) -> None:
        """admin_server.py 與 manual_retrain.py 皆不得使用 shell=True（AST 層級檢查）。"""
        targets = (
            REPO / "src" / "dashboard" / "admin_server.py",
            REPO / "src" / "automation" / "manual_retrain.py",
        )
        for path in targets:
            with self.subTest(path=path.name):
                source = _read_text(path)
                tree = ast.parse(source)
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    for keyword in node.keywords:
                        if keyword.arg != "shell":
                            continue
                        value = keyword.value
                        if isinstance(value, ast.Constant) and value.value is True:
                            self.fail(f"{path.name} 出現 shell=True（第 {node.lineno} 行）")
                # 文字層級再保險：程式碼（去註解與 docstring）中不應出現 shell=True
                code_only = _strip_docstrings_and_comments(source)
                self.assertNotIn("shell=True", code_only)

    def test_admin_server_uses_list_argv(self) -> None:
        """admin_server.py 呼叫子程序時應使用 list argv，而非字串命令。"""
        source = _read_text(REPO / "src" / "dashboard" / "admin_server.py")
        self.assertIn("subprocess", source)
        code_only = _strip_docstrings_and_comments(source)
        self.assertNotIn("shell=True", code_only)
        # 不得出現以字串命令搭配 shell 執行的寫法
        self.assertNotIn("shell = True", code_only)


class TestSidebarDashboardArtifacts(unittest.TestCase):
    """啟動批次檔與儀表板 HTML 的產出物靜態檢查。"""

    def _find_bat(self) -> Path | None:
        """找出啟動批次檔（第一個存在的候選）。"""
        for candidate in BAT_CANDIDATES:
            if candidate.exists():
                return candidate
        return None

    def test_launch_bat_exists_and_targets_loopback(self) -> None:
        """啟動批次檔應存在，且綁定 127.0.0.1 並指向 admin_server.py。"""
        bat = self._find_bat()
        self.assertIsNotNone(bat, "找不到啟動儀表板與後台.bat")
        content = _read_text(bat)
        self.assertIn("127.0.0.1", content)
        self.assertIn("admin_server.py", content)

    def test_dashboard_html_contains_sidebar_admin_widgets(self) -> None:
        """儀表板 HTML 應包含側邊欄與後台管理相關元素，且不得引用外部 http 資源。"""
        if not DASHBOARD_HTML.exists():
            self.skipTest(f"儀表板 HTML 不存在：{DASHBOARD_HTML}")
        content = _read_text(DASHBOARD_HTML)
        for marker in (
            "app-sidebar",
            "view-admin-models",
            "view-admin-ops",
            "btn-start-retrain",
            "admin-models-tbody",
            "btn-detect-backend",
            "sidebar-toggle",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, content)
        self.assertNotIn('<script src="http', content)
        self.assertNotIn('<link rel="stylesheet" href="http', content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
