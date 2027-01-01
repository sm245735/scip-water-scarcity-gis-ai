"""Batch 3C：全系統資料健康檢查（data_health_check）離線單元測試。

所有測試純離線：不連網、不連真實 PostgreSQL、不啟動 Docker；
所有對外行為（psql / 子流程）一律以 mock 攔截。
"""
import io
import json
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from src.automation import data_health_check as dhc
from src.automation import fetch_wra_official_backfill as wra
from src.automation import run_daily_pipeline as pipeline
from src.dashboard import admin_server as admin

ROOT = Path(__file__).resolve().parents[2]

NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=dhc.TAIPEI)


def _fake_audit(**kwargs):
    """建立最小可用的 Audit 替身（避免觸碰 DB）。"""
    return SimpleNamespace(now=NOW, skip_gis=True, api=None, **kwargs)


def _coverage(missing_combined=(), missing_automation=(), partial_combined=None,
              partial_automation=None, first_month=None):
    """建立 coverage 結構（對應 Audit.coverage）。"""
    def source(missing, partial):
        return {
            "start": first_month or "2016-01",
            "monthly": {},
            "missing": list(missing),
            "partial": dict(partial or {}),
            "first_month": first_month,
        }
    return {
        "combined": source(missing_combined, partial_combined),
        "automation": source(missing_automation, partial_automation),
    }


# ---------------------------------------------------------------------------
# 1. 新鮮度與排程連動規則
# ---------------------------------------------------------------------------
class FreshnessRuleTests(unittest.TestCase):
    def test_classify_freshness_boundaries(self):
        self.assertEqual(dhc.classify_freshness(None), "FAIL")
        self.assertEqual(dhc.classify_freshness(None, missing="WARN"), "WARN")
        self.assertEqual(dhc.classify_freshness(0), "PASS")
        self.assertEqual(dhc.classify_freshness(2), "PASS")
        self.assertEqual(dhc.classify_freshness(3), "WARN")
        self.assertEqual(dhc.classify_freshness(5), "WARN")
        self.assertEqual(dhc.classify_freshness(6), "FAIL")
        self.assertEqual(dhc.classify_freshness(-1), "WARN")

    def test_classify_freshness_custom_thresholds(self):
        self.assertEqual(dhc.classify_freshness(30, warn_after=30, fail_after=60), "PASS")
        self.assertEqual(dhc.classify_freshness(31, warn_after=30, fail_after=60), "WARN")
        self.assertEqual(dhc.classify_freshness(61, warn_after=30, fail_after=60), "FAIL")

    def _heartbeat(self, delta_seconds=None):
        """回傳心跳落點 delta（正數=未來）對應的狀態。"""
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "automation"
            base.mkdir(parents=True)
            state = {}
            if delta_seconds is not None:
                state["heartbeat_at"] = (NOW + timedelta(seconds=delta_seconds)).isoformat()
            (base / "scheduler_state.json").write_text(
                json.dumps(state), encoding="utf-8")
            with patch.object(dhc, "DATA", Path(tmp)):
                status, _summary, metrics, _details = dhc.d1_scheduler_heartbeat(
                    _fake_audit())
            return status, metrics

    def test_scheduler_heartbeat_pass_window(self):
        for delta in (-179, -100, -1, 0, 5):
            with self.subTest(delta=delta):
                status, metrics = self._heartbeat(delta)
                self.assertEqual(status, "PASS")
                self.assertGreaterEqual(metrics["age_sec"], 0)

    def test_scheduler_heartbeat_warn_window(self):
        for delta in (-599, -500, -180, 5.1, 30, 60):
            with self.subTest(delta=delta):
                status, _ = self._heartbeat(delta)
                self.assertEqual(status, "WARN")

    def test_scheduler_heartbeat_fail_window(self):
        for delta in (-600, -1000, 61):
            with self.subTest(delta=delta):
                status, _ = self._heartbeat(delta)
                self.assertEqual(status, "FAIL")

    def test_scheduler_heartbeat_missing_fails(self):
        status, metrics = self._heartbeat(None)
        self.assertEqual(status, "FAIL")
        self.assertIsNone(metrics["age_sec"])


# ---------------------------------------------------------------------------
# 2. 時間軸缺洞與覆蓋率
# ---------------------------------------------------------------------------
class CoverageRuleTests(unittest.TestCase):
    def test_find_monthly_gaps_missing_and_partial(self):
        result = dhc.find_monthly_gaps(
            {"2025-01": 31, "2025-02": 15, "2025-04": 28}, first_month="2025-01")
        self.assertEqual(result["start"], "2025-01")
        self.assertIn("2025-03", result["missing"])
        self.assertNotIn("2025-02", result["missing"])
        self.assertEqual(result["partial"]["2025-02"], 15)
        self.assertNotIn("2025-01", result["partial"])
        self.assertEqual(result["monthly"]["2025-03"]["coverage"], 0.0)
        self.assertAlmostEqual(result["monthly"]["2025-02"]["coverage"], 15 / 28, places=4)

    def test_find_monthly_gaps_full_month_not_partial(self):
        result = dhc.find_monthly_gaps({"2025-01": 31}, first_month="2025-01")
        self.assertEqual(result["partial"], {})
        self.assertNotIn("2025-01", result["missing"])

    def test_station_monthly_gaps_official_limitation_is_warn(self):
        a = _fake_audit(coverage={"C0D760": _coverage(
            missing_combined=["2025-03"], missing_automation=["2025-03"])},
            station_summary={})
        status, summary, metrics, details = dhc.d2_station_monthly_gaps(a)
        self.assertEqual(status, "WARN")
        self.assertEqual(metrics["unverified_gaps"], [])
        self.assertEqual(len(metrics["official_limitation_gaps"]), 1)
        self.assertEqual(metrics["official_limitation_gaps"][0]["stno"], "C0D760")
        self.assertEqual(metrics["official_limitation_gaps"][0]["month"], "2025-03")
        self.assertIn("2025-03", details["C0D760"]["official_limitation_gaps"])
        self.assertIn("官方停測證實 1", summary)

    def test_station_monthly_gaps_unverified_is_fail(self):
        a = _fake_audit(coverage={"C1D000": _coverage(
            missing_combined=["2025-05"], missing_automation=[])},
            station_summary={})
        status, _summary, metrics, _details = dhc.d2_station_monthly_gaps(a)
        self.assertEqual(status, "FAIL")
        self.assertEqual(len(metrics["unverified_gaps"]), 1)
        self.assertEqual(metrics["unverified_gaps"][0], dict(stno="C1D000", month="2025-05"))
        self.assertEqual(metrics["official_limitation_gaps"], [])

    def test_station_partial_months_excludes_opening_month(self):
        a = _fake_audit(coverage={"C0D760": _coverage(
            partial_combined={"2025-01": 5, "2025-04": 10},
            partial_automation={"2025-01": 5},
            first_month="2025-01")})
        status, _summary, counts, details = dhc.d2_station_partial_months(a)
        self.assertEqual(status, "WARN")
        self.assertEqual(counts, dict(combined=1, automation=0))
        self.assertEqual(details["C0D760"]["opening_months"]["combined"], {"2025-01": 5})
        self.assertEqual(details["C0D760"]["combined"], {"2025-04": 10})

    def test_station_partial_months_passes_when_only_opening_month(self):
        a = _fake_audit(coverage={"C0D760": _coverage(
            partial_combined={"2025-01": 5}, partial_automation={},
            first_month="2025-01")})
        status, _summary, counts, _details = dhc.d2_station_partial_months(a)
        self.assertEqual(status, "PASS")
        self.assertEqual(counts, dict(combined=0, automation=0))

    def test_daily_gaps_counts_missing_and_longest_run(self):
        days = {datetime(2025, 1, d).date() for d in (1, 2, 5, 6, 10)}
        result = dhc.daily_gaps(days, datetime(2025, 1, 1).date(),
                                datetime(2025, 1, 10).date())
        self.assertEqual(result["missing_days"], 5)
        self.assertEqual(result["longest_gap"], 3)

    def test_daily_gaps_complete_series(self):
        days = {datetime(2025, 1, d).date() for d in range(1, 11)}
        result = dhc.daily_gaps(days, datetime(2025, 1, 1).date(),
                                datetime(2025, 1, 10).date())
        self.assertEqual(result, dict(missing_days=0, longest_gap=0))


# ---------------------------------------------------------------------------
# 3. 物理邊界與缺測碼
# ---------------------------------------------------------------------------
class BoundsRuleTests(unittest.TestCase):
    def test_evaluate_weather_bounds_accepts_legal_values(self):
        row = {"pp01": 0, "tx01": -15, "tx02": 45, "rh01": 100, "wd01": 0, "ps01": 1100}
        self.assertEqual(dhc.evaluate_weather_bounds(row), [])

    def test_evaluate_weather_bounds_flags_violations(self):
        self.assertEqual(dhc.evaluate_weather_bounds({"pp01": -1}), ["pp01"])
        self.assertEqual(dhc.evaluate_weather_bounds({"tx01": -20}), ["tx01"])
        self.assertEqual(dhc.evaluate_weather_bounds({"rh01": 101}), ["rh01"])
        self.assertEqual(dhc.evaluate_weather_bounds({"wd01": 90}), ["wd01"])
        self.assertEqual(dhc.evaluate_weather_bounds({"ps01": 400}), ["ps01"])
        self.assertEqual(dhc.evaluate_weather_bounds({"pp01": 2000}), ["pp01"])

    def test_evaluate_weather_bounds_ignores_none(self):
        self.assertEqual(dhc.evaluate_weather_bounds(
            {"pp01": None, "tx01": None, "rh01": None}), [])

    def test_reservoir_bounds_quarantined_is_warn(self):
        rows = [
            dict(src="wra", total=100, negative=1, high=0, missing=1, excess_capacity=0,
                 quarantined_violations=1, official_nulls=1, quarantined_suspect_jumps=0, suspect_bounds=0),
            dict(src="bao2", total=10, negative=0, high=0, missing=0, excess_capacity=0,
                 quarantined_violations=0, official_nulls=0, quarantined_suspect_jumps=0, suspect_bounds=0),
        ]
        with patch.object(dhc, "query", return_value=rows):
            status, _summary, metrics, _details = dhc.d3_reservoir_bounds(_fake_audit())
        self.assertEqual(status, "WARN")
        self.assertEqual(metrics["unflagged_violations"], 0)
        self.assertEqual(metrics["quarantined_violations"], 1)

    def test_reservoir_bounds_unflagged_violation_is_fail(self):
        rows = [
            dict(src="wra", total=100, negative=0, high=0, missing=0, excess_capacity=0,
                 quarantined_violations=0, official_nulls=0, quarantined_suspect_jumps=0, suspect_bounds=0),
            dict(src="bao2", total=10, negative=0, high=1, missing=0, excess_capacity=0,
                 quarantined_violations=0, official_nulls=0, quarantined_suspect_jumps=0, suspect_bounds=0),
        ]
        with patch.object(dhc, "query", return_value=rows):
            status, _summary, metrics, _details = dhc.d3_reservoir_bounds(_fake_audit())
        self.assertEqual(status, "FAIL")
        self.assertEqual(metrics["unflagged_violations"], 1)

    def test_reservoir_bounds_missing_source_is_fail(self):
        rows = [dict(src="wra", total=1, negative=0, high=0, missing=0, excess_capacity=0,
                     quarantined_violations=0, official_nulls=0, quarantined_suspect_jumps=0, suspect_bounds=0)]
        with patch.object(dhc, "query", return_value=rows):
            status, _summary, _metrics, _details = dhc.d3_reservoir_bounds(_fake_audit())
        self.assertEqual(status, "FAIL")

    def test_reservoir_jumps_excludes_negative_sentinel(self):
        captured = {}

        def fake_query(sql):
            if "quarantined_suspect_jumps" in sql:
                return [dict(quarantined_suspect_jumps=8)]
            captured["sql"] = sql
            return [dict(src="wra", id=23, pairs=2, jumps=1, max_pp=20.0)]

        with patch.object(dhc, "query", side_effect=fake_query):
            status, _summary, metrics, _details = dhc.d3_reservoir_jumps(_fake_audit())
        sql = captured["sql"]
        self.assertIn("BETWEEN 0 AND 100", sql)
        self.assertIn("negative", sql)
        self.assertIn("suspect_jump", sql)
        self.assertIn("zero_check", sql)
        self.assertIn("missing", sql)
        self.assertIn("d-prev_date=1", sql)
        self.assertEqual(status, "WARN")
        self.assertEqual(metrics["jumps"], 1)
        self.assertEqual(metrics["quarantined_suspect_jumps"], 8)
        self.assertEqual(metrics["unverified_jumps"], 0)

    def test_reservoir_jumps_pass_when_no_jump(self):
        def fake_query(sql):
            if "quarantined_suspect_jumps" in sql:
                return [dict(quarantined_suspect_jumps=0)]
            return [dict(src="wra", id=23, pairs=2, jumps=0, max_pp=1.0)]

        with patch.object(dhc, "query", side_effect=fake_query):
            status, _summary, metrics, _details = dhc.d3_reservoir_jumps(_fake_audit())
        self.assertEqual(status, "PASS")
        self.assertEqual(metrics["jumps"], 0)


# ---------------------------------------------------------------------------
# 4. 跨來源交叉對帳與文本品質
# ---------------------------------------------------------------------------
class CrossSourceTests(unittest.TestCase):
    def _audit_with_stations(self):
        return _fake_audit(
            stations={"C0D760": {"station_class": "rain_only"},
                      "C1D000": {"station_class": "both"}},
            station_sql="('C0D760','C1D000')")

    def test_weather_cross_source_no_overlap_is_skip(self):
        rows = [dict(stno="C0D760", overlap=0, pp_pairs=0, tx_pairs=0,
                     pp_mae=None, tx_mae=None)]
        with patch.object(dhc, "query", return_value=rows):
            status, _summary, metrics, details = dhc.d4_weather_auto_vs_recovery(
                self._audit_with_stations())
        self.assertEqual(status, "SKIP")
        self.assertEqual(details["C0D760"]["status"], "SKIP")
        self.assertEqual(details["C1D000"]["status"], "SKIP")
        self.assertEqual(sorted(metrics["not_in_recovery"]), ["C0D760", "C1D000"])

    def test_weather_cross_source_zero_mae_is_pass_and_skip_does_not_downgrade(self):
        rows = [dict(stno="C0D760", overlap=5, pp_pairs=5, tx_pairs=0,
                     pp_mae=0, tx_mae=None)]
        with patch.object(dhc, "query", return_value=rows):
            status, _summary, _metrics, details = dhc.d4_weather_auto_vs_recovery(
                self._audit_with_stations())
        self.assertEqual(details["C0D760"]["status"], "PASS")
        self.assertEqual(details["C1D000"]["status"], "SKIP")
        self.assertEqual(status, "PASS")

    def test_weather_cross_source_large_mae_is_fail(self):
        rows = [dict(stno="C0D760", overlap=5, pp_pairs=5, tx_pairs=5,
                     pp_mae=9.0, tx_mae=1.0)]
        with patch.object(dhc, "query", return_value=rows):
            status, _summary, _metrics, _details = dhc.d4_weather_auto_vs_recovery(
                self._audit_with_stations())
        self.assertEqual(status, "FAIL")

    def test_news_duplicates_pass_and_warn(self):
        with patch.object(dhc, "query", return_value=[
                dict(hash_duplicates=0, title_duplicates=3)]):
            status, _summary, metrics, _details = dhc.d5_news_duplicates(_fake_audit())
        self.assertEqual(status, "PASS")
        self.assertEqual(metrics["hash_duplicates"], 0)

        with patch.object(dhc, "query", return_value=[
                dict(hash_duplicates=4, title_duplicates=0)]):
            status, _summary, metrics, _details = dhc.d5_news_duplicates(_fake_audit())
        self.assertEqual(status, "WARN")
        self.assertEqual(metrics["hash_duplicates"], 4)

    def test_news_infra_noise_archived_row_does_not_warn(self):
        rows = [dict(id=1, park_id="hsinchu", published_date="2026-12-30",
                     title="某某管線工程", impact_level=None,
                     impact_source="filtered_long_term_infra", recent=True)]
        with patch.object(dhc, "query", return_value=rows):
            status, _summary, metrics, hits = dhc.d5_news_infra_noise(_fake_audit())
        self.assertEqual(status, "PASS")
        self.assertEqual(hits, [])
        self.assertEqual(metrics["rated"], 0)
        self.assertEqual(metrics["archived_filtered_count"], 1)

    def test_news_infra_noise_rated_row_warns(self):
        rows = [dict(id=1, park_id="hsinchu", published_date="2026-12-30",
                     title="珍珠串管線完工", impact_level=3,
                     impact_source="manual", recent=True)]
        with patch.object(dhc, "query", return_value=rows):
            status, _summary, metrics, hits = dhc.d5_news_infra_noise(_fake_audit())
        self.assertEqual(status, "WARN")
        self.assertEqual(len(hits), 1)
        self.assertEqual(metrics["rated"], 1)


# ---------------------------------------------------------------------------
# 5. 5×5 風險矩陣
# ---------------------------------------------------------------------------
class MatrixRuleTests(unittest.TestCase):
    COLORS = {
        1: "藍", 2: "藍", 3: "藍", 4: "藍",
        5: "綠", 6: "綠", 7: "綠", 8: "綠", 9: "綠",
        10: "黃", 11: "黃", 12: "黃", 13: "黃", 14: "黃",
        15: "橘", 16: "橘", 17: "橘", 18: "橘", 19: "橘",
        20: "紅", 21: "紅", 22: "紅", 23: "紅", 24: "紅", 25: "紅",
    }

    def test_matrix_row_all_25_combinations(self):
        seen = set()
        for a in range(1, 6):
            for b in range(1, 6):
                score = a * b
                with self.subTest(a=a, b=b):
                    color = self.COLORS[score]
                    self.assertEqual(dhc.check_matrix_row(dict(
                        likelihood_level=a, impact_level=b, risk_score=score,
                        alert_light=color)), [])
                    self.assertEqual(dhc.check_matrix_row(dict(
                        likelihood_level=a, impact_level=b, risk_score=score,
                        alert_light=color + "燈")), [])
                    seen.add(color)
        self.assertEqual(seen, {"藍", "綠", "黃", "橘", "紅"})

    def test_matrix_row_wrong_light_is_flagged(self):
        errors = dhc.check_matrix_row(dict(
            likelihood_level=5, impact_level=5, risk_score=25, alert_light="藍燈"))
        self.assertIn("light", errors)
        self.assertNotIn("product", errors)

    def test_matrix_row_wrong_score_is_flagged(self):
        errors = dhc.check_matrix_row(dict(
            likelihood_level=1, impact_level=1, risk_score=2, alert_light="藍燈"))
        self.assertIn("product", errors)

    def test_matrix_row_out_of_range_levels_are_flagged(self):
        errors = dhc.check_matrix_row(dict(
            likelihood_level=9, impact_level=1, risk_score=9, alert_light="綠燈"))
        self.assertIn("product", errors)


# ---------------------------------------------------------------------------
# 6. psql 雙軌與 SQL 唯讀防線
# ---------------------------------------------------------------------------
class PsqlCommandTests(unittest.TestCase):
    def test_data_health_psql_uses_local_psql_when_pghost(self):
        cmd = dhc.build_psql_command({"PGHOST": "127.0.0.1", "PGPORT": "5433",
                                      "PGUSER": "alice", "PGDATABASE": "thesis"})
        self.assertEqual(cmd, ["psql", "-h", "127.0.0.1", "-p", "5433", "-U", "alice",
                               "-d", "thesis", "-v", "ON_ERROR_STOP=1", "-t", "-A"])
        self.assertNotIn("docker", cmd)

    def test_data_health_psql_uses_docker_when_no_pghost(self):
        cmd = dhc.build_psql_command({})
        self.assertEqual(cmd, ["docker", "exec", "-i", "thesis-recovery-db-1", "psql",
                               "-U", "thesis", "-d", "thesis_recovery",
                               "-v", "ON_ERROR_STOP=1", "-t", "-A"])

    def test_data_health_psql_never_leaks_password(self):
        env = {"PGHOST": "db", "PGPASSWORD": "sup3rsecret"}
        cmd = dhc.build_psql_command(env)
        joined = " ".join(cmd)
        self.assertNotIn("sup3rsecret", joined)
        self.assertNotIn("PASSWORD", joined.upper())

    def test_wra_backfill_psql_dual_track(self):
        with_host = wra.build_psql_command({"PGHOST": "db", "PGPORT": "5432",
                                            "PGUSER": "u", "PGDATABASE": "d"})
        self.assertEqual(with_host[0], "psql")
        self.assertIn("db", with_host)
        self.assertNotIn("docker", with_host)

        without_host = wra.build_psql_command({})
        self.assertEqual(without_host, ["docker", "exec", "-i", "thesis-recovery-db-1",
                                        "psql", "-U", "thesis", "-d", "thesis_recovery",
                                        "-v", "ON_ERROR_STOP=1", "-t", "-A"])

    def test_wra_backfill_psql_never_leaks_password(self):
        cmd = wra.build_psql_command({"PGHOST": "db", "PGPASSWORD": "sup3rsecret"})
        self.assertNotIn("sup3rsecret", " ".join(cmd))


class SqlGuardTests(unittest.TestCase):
    def test_readonly_guard_rejects_writes(self):
        statements = [
            "DELETE FROM public.reservoir_daily",
            "UPDATE public.reservoir_daily SET storage_rate = 0",
            "INSERT INTO public.reservoir_daily VALUES (1)",
            "DROP TABLE public.reservoir_daily",
            "SELECT 1; SELECT 2",
            "SELECT * INTO backup FROM public.reservoir_daily",
            "TRUNCATE public.reservoir_daily",
            "CREATE TABLE t (a int)",
            "MERGE INTO t USING s ON t.a = s.a",
        ]
        for sql in statements:
            with self.subTest(sql=sql), patch.object(
                    subprocess, "run", side_effect=AssertionError("不得啟動 psql")):
                with self.assertRaises(ValueError):
                    dhc.query(sql)

    def test_readonly_guard_allows_single_select(self):
        with patch.object(subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout=b'[{"a": 1}]',
                                                stderr=b"")
            rows = dhc.query("SELECT a FROM public.t")
        self.assertEqual(rows, [{"a": 1}])
        cmd = run.call_args.args[0]
        self.assertTrue(cmd[0] in ("psql", "docker"))
        self.assertNotIn(";", cmd[-1])


# ---------------------------------------------------------------------------
# 7. 報告結構、原子寫入與 CLI 結束碼
# ---------------------------------------------------------------------------
class ReportStructureTests(unittest.TestCase):
    def test_run_audit_report_structure(self):
        with patch.object(dhc, "query", return_value=[]):
            report = dhc.run_audit(skip_gis=True)
        self.assertEqual(report["schema_version"], "1.0")
        self.assertIn("checked_at", report)
        self.assertEqual(len(report["dimensions"]), 7)
        self.assertEqual([d["id"] for d in report["dimensions"]], list("D1 D2 D3 D4 D5 D6 D7".split()))
        for dim in report["dimensions"]:
            self.assertEqual(set(dim) >= {"id", "title", "status", "counts", "checks"}, True)
            self.assertIn(dim["status"], ("PASS", "WARN", "FAIL", "SKIP"))

        checks = report["checks"]
        self.assertEqual(len(checks), 32)
        self.assertEqual(len({c["id"] for c in checks}), 32)
        for check in checks:
            self.assertEqual(set(check) >= {"id", "dimension", "dimension_title", "title",
                                            "status", "severity", "summary", "metrics",
                                            "actionable_fix", "details"}, True)
            self.assertIn(check["status"], ("PASS", "WARN", "FAIL", "SKIP"))
            self.assertEqual(check["dimension"], check["id"][:2].upper())

        self.assertEqual(report["counts"]["total"], 32)
        self.assertEqual(report["overall_status"],
                         dhc.worst([c["status"] for c in checks]))
        self.assertEqual(sum(report["counts"][k] for k in ("pass", "warn", "fail", "skip")), 32)

    def test_run_audit_dimension_counts_match_checks(self):
        with patch.object(dhc, "query", return_value=[]):
            report = dhc.run_audit(skip_gis=True)
        for dim in report["dimensions"]:
            self.assertEqual(dim["counts"]["total"], len(dim["checks"]))
            self.assertEqual(dim["counts"]["total"],
                             len([c for c in report["checks"] if c["dimension"] == dim["id"]]))

    def test_write_report_is_atomic_and_leaves_no_temp(self):
        payload = b'{"overall_status": "PASS"}\n'
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "nested" / "report.json"
            dhc.write_report(out, payload)
            self.assertTrue(out.is_file())
            self.assertEqual(out.read_bytes(), payload)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")),
                             {"overall_status": "PASS"})
            leftovers = [p for p in out.parent.iterdir() if p.suffix == ".tmp"]
            self.assertEqual(leftovers, [])

    def test_write_report_refuses_protected_directories(self):
        for target in (ROOT / "src" / "x.json", ROOT / "config" / "x.json"):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    dhc.write_report(target, b"{}")

    def test_main_writes_report_and_fail_on_error_exit_code(self):
        fake = {"schema_version": "1.0", "overall_status": "FAIL",
                "counts": {"total": 0, "pass": 0, "warn": 0, "fail": 0, "skip": 0},
                "dimensions": [], "checks": []}
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            with patch.object(dhc, "run_audit", return_value=fake):
                self.assertEqual(dhc.main(["--output", str(out), "--quiet"]), 0)
                self.assertEqual(dhc.main(["--output", str(out), "--quiet", "--fail-on-error"]), 1)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["overall_status"], "FAIL")

    def test_main_fail_on_error_returns_zero_on_pass(self):
        fake = {"schema_version": "1.0", "overall_status": "PASS",
                "counts": {"total": 0, "pass": 0, "warn": 0, "fail": 0, "skip": 0},
                "dimensions": [], "checks": []}
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            with patch.object(dhc, "run_audit", return_value=fake):
                self.assertEqual(dhc.main(["--output", str(out), "--quiet", "--fail-on-error"]), 0)


# ---------------------------------------------------------------------------
# 8. fetch_wra_official_backfill
# ---------------------------------------------------------------------------
class WraBackfillTests(unittest.TestCase):
    def test_select_recent_days_returns_seven_days(self):
        import datetime as dt
        result = wra.select_recent_days(7, today=dt.date(2027, 1, 1))
        self.assertEqual(len(result), 7)
        self.assertEqual(min(result), "2026-12-26")
        self.assertEqual(max(result), "2027-01-01")
        self.assertEqual(set(result.values()), {wra.REASON_RECENT_DAILY})
        self.assertEqual(sorted(result), [
            "2026-12-26", "2026-12-27", "2026-12-28", "2026-12-29",
            "2026-12-30", "2026-12-31", "2027-01-01"])

    def test_select_recent_days_rejects_non_positive(self):
        import datetime as dt
        for days in (0, -1):
            with self.subTest(days=days):
                with self.assertRaises(ValueError):
                    wra.select_recent_days(days, today=dt.date(2027, 1, 1))


# ---------------------------------------------------------------------------
# 9. run_daily_pipeline
# ---------------------------------------------------------------------------
class DailyPipelineTests(unittest.TestCase):
    def test_fetch_steps_include_required_sources(self):
        self.assertIn("fetch_wra_8reservoirs", pipeline.FETCH_STEPS)
        self.assertIn("fetch_codis_weather", pipeline.FETCH_STEPS)

    def _run_main(self, argv):
        calls = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        out = io.StringIO()
        with patch.object(subprocess, "run", side_effect=fake_run), \
                patch.object(pipeline, "_run_risk_scores",
                             return_value=({"rows_upserted": 0},
                                           {"step": "compute_baseline_risk_scores",
                                            "exit": 0, "status": "ok"})), \
                patch.object(pipeline, "_record_crawl_run"), \
                patch.object(sys, "argv", argv), \
                patch.object(sys, "stdout", out):
            code = pipeline.main()
        return code, calls, out.getvalue()

    def test_dry_run_does_not_execute_health_check(self):
        code, calls, printed = self._run_main(
            ["run_daily_pipeline.py", "--dry-run", "--skip-dashboards"])
        self.assertEqual(code, 0)
        for cmd in calls:
            self.assertNotIn("data_health_check.py", " ".join(cmd))
        self.assertIn("[data_health_check]", printed)
        self.assertIn("--dry-run", printed)

    def test_pipeline_invokes_data_health_check_script(self):
        code, calls, _printed = self._run_main(
            ["run_daily_pipeline.py", "--skip-dashboards"])
        self.assertEqual(code, 0)
        health = [cmd for cmd in calls if "data_health_check.py" in " ".join(cmd)]
        self.assertEqual(len(health), 1)
        self.assertIn("--quiet", health[0])

    def test_pipeline_source_contains_health_check_hook(self):
        source = (ROOT / "src" / "automation" / "run_daily_pipeline.py").read_text(
            encoding="utf-8")
        self.assertIn("data_health_check.py", source)


# ---------------------------------------------------------------------------
# 10. admin_server /api/data-health 權限與行為
# ---------------------------------------------------------------------------
class AdminDataHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), admin.AdminHandler)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, method, path, role=None, token=None):
        session = None
        csrf = token or "unit-test-csrf"
        if role is not None:
            session = {"user": {"role": role, "must_change_password": False},
                       "csrf_token": csrf}
        headers = {}
        if role is not None:
            headers["X-Admin-Token"] = csrf
        with patch.object(admin, "AUTH_REQUIRED", True), \
                patch.object(admin.AdminHandler, "_load_session", return_value=session), \
                patch.object(admin.AdminHandler, "log_message"):
            conn = HTTPConnection(*self.server.server_address, timeout=10)
            try:
                if method == "POST":
                    headers["Content-Type"] = "application/json"
                    conn.request(method, path, body=b"", headers=headers)
                else:
                    conn.request(method, path, headers=headers)
                res = conn.getresponse()
                return res.status, res.read()
            finally:
                conn.close()

    def test_unauthenticated_returns_401(self):
        for method, path in (("GET", "/api/data-health"),
                             ("POST", "/api/data-health/run")):
            with self.subTest(path=path):
                status, body = self.request(method, path)
                self.assertEqual(status, 401)
                self.assertFalse(json.loads(body)["ok"])

    def test_viewer_is_forbidden(self):
        status, body = self.request("GET", "/api/data-health", role="user")
        self.assertEqual(status, 403)
        payload = json.loads(body)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["required_permission"], "access_admin")

        status, body = self.request("POST", "/api/data-health/run", role="user")
        self.assertEqual(status, 403)
        payload = json.loads(body)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["required_permission"], "run_jobs")

    def test_admin_get_report_exists(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps({"overall_status": "PASS",
                                        "counts": {"total": 32}}), encoding="utf-8")
            with patch.object(admin, "DATA_HEALTH_REPORT_PATH", path):
                status, body = self.request("GET", "/api/data-health", role="admin")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["exists"])
        self.assertEqual(payload["report"]["overall_status"], "PASS")

    def test_admin_get_report_missing(self):
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.json"
            with patch.object(admin, "DATA_HEALTH_REPORT_PATH", missing):
                status, body = self.request("GET", "/api/data-health", role="admin")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["exists"])
        self.assertIsNone(payload["report"])
        self.assertIn("message", payload)

    def test_admin_run_health_check_mocked(self):
        report = {"overall_status": "PASS", "counts": {"total": 32, "pass": 32}}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            audited = []
            with patch.object(admin, "DATA_HEALTH_REPORT_PATH", path), \
                    patch.object(subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout="", stderr="")) as run, \
                    patch.object(admin.AdminHandler, "_audit",
                                 side_effect=lambda *a, **k: audited.append((a, k))):
                status, body = self.request("POST", "/api/data-health/run", role="admin")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["exists"])
        self.assertEqual(payload["report"]["overall_status"], "PASS")
        self.assertEqual(len(audited), 1)
        self.assertEqual(audited[0][0][0], "data_health_run")
        self.assertEqual(audited[0][1]["target_type"], "health_check")

    def test_admin_run_health_check_conflict_409(self):
        admin._DATA_HEALTH_LOCK.acquire()
        try:
            status, body = self.request("POST", "/api/data-health/run", role="admin")
        finally:
            admin._DATA_HEALTH_LOCK.release()
        self.assertEqual(status, 409)
        payload = json.loads(body)
        self.assertFalse(payload["ok"])
        self.assertIn("message", payload)


class DualTrackTests(unittest.TestCase):
    def test_issue_origins(self):
        classify = dhc.classify_issue_origin
        for status in ("PASS", "SKIP"):
            self.assertEqual(classify("d3_reservoir_jumps", status, True), ("none", ""))
        self.assertEqual(classify("d3_reservoir_jumps", "WARN", True),
                         ("official_limitation", "官方資料限制"))
        for name in ("d2_station_partial_months", "d3_reservoir_jumps", "d4_weather_auto_vs_recovery",
                     "d4_reservoir_backfill_vs_bao2", "d4_reservoir_vs_cqd_weekly",
                     "d4_reservoir_backfill_vs_public", "d5_news_duplicates", "d5_news_infra_noise"):
            self.assertEqual(classify(name, "FAIL", False), ("pending_review", "待人工檢核異常"))
        for name in ("d2_station_monthly_gaps", "d3_reservoir_bounds", "d5_news_timestamps"):
            self.assertEqual(classify(name, "WARN", False), ("automation_issue", "自動化／系統異常"))

    def test_official_only(self):
        check = dict(dimension="D3", status="WARN", issue_origin="official_limitation")
        report = dhc.build_summary([check])
        self.assertEqual(report["overall_status"], "WARN")
        self.assertEqual(report["dual_track"], dict(
            automation_status="PASS", automation_issue_count=0, pending_review_count=0,
            official_limitation_count=1, data_audit_status="WARN",
            automation_headline="自動化管線運作正常（0 項系統異常）",
            data_audit_headline="0 項待人工檢核異常｜1 項官方資料限制留存備查"))

    def test_independent_statuses(self):
        for status, audit in (("WARN", "FAIL"), ("FAIL", "WARN")):
            system = dict(dimension="D1", status=status, issue_origin="automation_issue")
            pending = dict(dimension="D4", status=audit, issue_origin="pending_review")
            self.assertEqual(dhc.build_summary([system])["dual_track"]["data_audit_status"], "PASS")
            track = dhc.build_summary([system, pending])["dual_track"]
            self.assertEqual(track["automation_status"], status)
            self.assertEqual(track["data_audit_status"], audit)
            self.assertEqual(track["automation_issue_count"], 1)
            self.assertEqual(track["pending_review_count"], 1)
            self.assertEqual(track["automation_headline"], "發現 1 項自動化／系統異常，請優先處理")
            self.assertEqual(track["data_audit_headline"], "1 項待人工檢核異常｜0 項官方資料限制留存備查")

    def jump_check(self, events):
        results = [[dict(jumps=len(events) or 1)], [dict(quarantined_suspect_jumps=8)], events]
        with patch.object(dhc, "query", side_effect=results):
            return dhc.make_check(dhc.d3_reservoir_jumps, "", "", *dhc.d3_reservoir_jumps(_fake_audit()))

    def test_known_jumps_and_empty_details(self):
        events = [dict(reservoir_id=i, obs_date=d) for i, d in dhc.VERIFIED_HYDRO_JUMPS]
        for rows, count in ((events, 11), ([], 0)):
            check = self.jump_check(rows)
            self.assertEqual(check["metrics"]["verified_hydro_jumps"], count)
            self.assertEqual(check["metrics"]["unverified_jumps"], 0)
            self.assertTrue(check["is_official_limitation"])
            self.assertEqual(check["issue_origin"], "official_limitation")

    def test_new_jump_requires_review_even_with_known_jump(self):
        new = dict(reservoir_id=23, obs_date="2027-01-05")
        check = self.jump_check([dict(reservoir_id=39, obs_date="2024-07-25"), new])
        self.assertEqual(check["metrics"]["verified_hydro_jumps"], 1)
        self.assertEqual(check["metrics"]["unverified_jumps"], 1)
        self.assertEqual(check["details"]["unverified_jump_events"], [new])
        self.assertFalse(check["is_official_limitation"])
        self.assertEqual(check["issue_origin"], "pending_review")
        self.assertEqual(check["issue_origin_label"], "待人工檢核異常")
        self.assertIn("未查證暴跳", check["summary"])
        self.assertIn("人工檢核", check["actionable_fix"])


if __name__ == "__main__":
    unittest.main()
