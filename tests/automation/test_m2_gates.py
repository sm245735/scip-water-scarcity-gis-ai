# -*- coding: utf-8 -*-
"""Milestone 2 gate tests (pure functions only).

涵蓋 M2 新增模組的純函式與守門條件：

* ``src/automation/qc_gates.py``            —— 6 道 QC 守門（物理範圍／時序一致／單日跳變／
                                             CQD 交叉驗證／滑動視窗隔離／時間回放）
* ``src/automation/model_registry_gate.py`` —— champion vs challenger 接班守門
* ``src/automation/fetch_news_bulletins.py``—— 真實 published_at 解析與 bulletin 校驗
* ``src/automation/score_matrix_5x5.py``    —— 蓄水率→缺水機率→五級燈號、LLM JSON 擷取
* ``src/automation/compute_kappa.py``        —— Cohen's Kappa（unweighted / linear / quadratic）
* ``src/dashboard/build_map_prototype.py``   —— 儀表板五級燈號契約（唯讀）

限制：不依賴 psycopg2 / sklearn / 外部網路 / 資料庫；全部以標準函式庫 unittest 執行。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src" / "automation"))

import compute_kappa  # noqa: E402
import fetch_news_bulletins as news  # noqa: E402
import model_registry_gate as mrg  # noqa: E402
import qc_gates  # noqa: E402
import score_matrix_5x5 as m5  # noqa: E402

BUILD_MAP_PY = REPO_ROOT / "src" / "dashboard" / "build_map_prototype.py"
DASHBOARD_HTML = REPO_ROOT / "data" / "dashboard" / "taiwan_science_parks_map.html"
SAMPLES_CSV = REPO_ROOT / "data" / "research" / "recovery_baselines_v2" / "samples.csv"


def _row(date: str, rate, **extra) -> dict:
    """組一筆最小可用的 observation row。"""
    row = {
        "data_date": date,
        "observation_time": date,
        "storage_rate": rate,
        "capacity_10k_m3": 1200.0,
        "effective_storage": 600.0,
    }
    row.update(extra)
    return row


# ---------------------------------------------------------------------------
# 1. QC gates
# ---------------------------------------------------------------------------
class TestQcGates(unittest.TestCase):
    """六道 QC 守門的純函式行為。"""

    # -- Gate 1 -----------------------------------------------------------
    def test_gate1_normal_row_passes(self):
        record = {
            "storage_rate": 55.0,
            "capacity_10k_m3": 1200.0,
            "effective_storage": 660.0,
        }
        self.assertEqual(qc_gates.gate1_physical_bounds(record), [])

    def test_gate1_storage_rate_out_of_range_fails(self):
        for bad in (-3559.22, 105.0):
            with self.subTest(storage_rate=bad):
                flags = qc_gates.gate1_physical_bounds(
                    {"storage_rate": bad, "capacity_10k_m3": 1200.0}
                )
                self.assertTrue(flags, f"storage_rate={bad} 應被擋下")

    def test_gate1_storage_rate_missing_fails(self):
        flags = qc_gates.gate1_physical_bounds(
            {"storage_rate": None, "capacity_10k_m3": 1200.0}
        )
        self.assertTrue(flags)
        self.assertIn("storage_rate_missing", flags)

    def test_gate1_storage_rate_non_finite_fails(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(storage_rate=bad):
                flags = qc_gates.gate1_physical_bounds(
                    {"storage_rate": bad, "capacity_10k_m3": 1200.0}
                )
                self.assertTrue(flags)
                self.assertIn("storage_rate_not_finite", flags)

    def test_gate1_capacity_non_positive_fails(self):
        for bad in (0, -1, -0.0):
            with self.subTest(capacity=bad):
                flags = qc_gates.gate1_physical_bounds(
                    {"storage_rate": 50.0, "capacity_10k_m3": bad}
                )
                self.assertTrue(flags)
                self.assertIn("capacity_non_positive", flags)

    def test_gate1_effective_storage_negative_fails(self):
        flags = qc_gates.gate1_physical_bounds(
            {"storage_rate": 50.0, "capacity_10k_m3": 1200.0, "effective_storage": -5}
        )
        self.assertTrue(flags)
        self.assertIn("effective_storage_negative", flags)

    # -- Gate 2 -----------------------------------------------------------
    def test_gate2_same_day_passes_with_zero_offset(self):
        flags, offset = qc_gates.gate2_temporal_consistency(
            {"data_date": "2026-12-26", "observation_time": "2026-12-26 22:00:00"}
        )
        self.assertEqual(flags, [])
        self.assertEqual(offset, 0)

    def test_gate2_month_day_swap_reports_mismatch_without_mutating_input(self):
        record = {
            "data_date": "2017-04-01",
            "observation_time": "2017-04-28 22:00:00",
        }
        snapshot = dict(record)
        flags, offset = qc_gates.gate2_temporal_consistency(record)

        self.assertIn("obs_date_mismatch", flags)
        self.assertEqual(offset, 27)
        # 守門函式不得改寫原始日期欄位
        self.assertEqual(record, snapshot)
        self.assertEqual(record["data_date"], "2017-04-01")
        self.assertEqual(record["observation_time"], "2017-04-28 22:00:00")

    def test_gate2_future_leak_when_cutoff_before_available_at(self):
        flags, _offset = qc_gates.gate2_temporal_consistency(
            {
                "data_date": "2026-12-20",
                "observation_time": "2026-12-20 10:00:00",
                "available_at": "2026-12-25",
            },
            cutoff_date="2026-12-21",
        )
        self.assertIn("future_leak", flags)

    def test_gate2_future_leak_when_cutoff_before_obs_date(self):
        flags, _offset = qc_gates.gate2_temporal_consistency(
            {
                "data_date": "2026-12-20",
                "observation_time": "2026-12-26 10:00:00",
            },
            cutoff_date="2026-12-21",
        )
        self.assertIn("future_leak", flags)

    def test_gate2_no_future_leak_when_cutoff_after_everything(self):
        flags, _offset = qc_gates.gate2_temporal_consistency(
            {
                "data_date": "2026-12-20",
                "observation_time": "2026-12-20 10:00:00",
                "available_at": "2026-12-21",
            },
            cutoff_date="2026-12-26",
        )
        self.assertNotIn("future_leak", flags)

    # -- Gate 3 -----------------------------------------------------------
    def test_gate3_bao2_12pp_jump_is_flagged(self):
        rows = [_row("2026-12-20", 50.0), _row("2026-12-21", 62.0)]
        flagged = qc_gates.gate3_single_day_jump(rows, 23)
        self.assertIn("2026-12-21", flagged)
        entry = flagged["2026-12-21"]
        self.assertTrue(entry["suspect_jump"])
        self.assertEqual(entry["threshold_pp"], 10.0)
        self.assertAlmostEqual(entry["delta_pp"], 12.0, places=6)

    def test_gate3_other_reservoir_thresholds(self):
        rows_12 = [_row("2026-12-20", 50.0), _row("2026-12-21", 62.0)]
        flagged_12 = qc_gates.gate3_single_day_jump(rows_12, 39)
        self.assertNotIn("2026-12-21", flagged_12, "12pp < 15pp 門檻，不應標記")

        rows_18 = [_row("2026-12-20", 50.0), _row("2026-12-21", 68.0)]
        flagged_18 = qc_gates.gate3_single_day_jump(rows_18, 39)
        self.assertIn("2026-12-21", flagged_18)
        self.assertTrue(flagged_18["2026-12-21"]["suspect_jump"])
        self.assertEqual(flagged_18["2026-12-21"]["threshold_pp"], 15.0)

    def test_gate3_heavy_rainfall_context_is_recorded_conservatively(self):
        rows = [
            _row("2026-12-20", 50.0),
            _row("2026-12-21", 52.0, basin_rainfall_mm=60),
        ]
        flagged = qc_gates.gate3_single_day_jump(rows, 23)
        self.assertIn("2026-12-21", flagged)
        entry = flagged["2026-12-21"]
        self.assertTrue(entry["heavy_rainfall_context"])
        self.assertFalse(entry["suspect_jump"], "雨量情境不得單獨觸發 suspect_jump")
        self.assertEqual(entry["basin_rainfall_mm"], 60.0)

    def test_gate3_is_strictly_causal(self):
        base = [_row("2026-12-20", 50.0), _row("2026-12-21", 62.0)]
        before = qc_gates.gate3_single_day_jump(base, 23)

        extended = base + [_row("2026-12-22", 5.0)]
        after = qc_gates.gate3_single_day_jump(extended, 23)

        for day in ("2026-12-20", "2026-12-21"):
            self.assertEqual(before.get(day), after.get(day))
        self.assertIn("2026-12-22", after, "未來暴跌本身應被標記")
        self.assertTrue(after["2026-12-22"]["suspect_jump"])

    # -- Gate 4 -----------------------------------------------------------
    def test_gate4_cqd_discrepancy_over_threshold_is_captured(self):
        rows = [
            {
                "data_date": "2026-12-20",
                "storage_rate": 52.5,
                "reservoir_id": 23,
                "reservoir_name": "寶山第二水庫",
            }
        ]
        cqd = {"2026-12-20": 50.0}  # 差 2.5pp > 2.0pp
        found = qc_gates.gate4_cqd_crosscheck(rows, cqd)
        self.assertEqual(len(found), 1)
        self.assertAlmostEqual(found[0]["diff_pp"], 2.5, places=6)
        self.assertAlmostEqual(found[0]["abs_diff_pp"], 2.5, places=6)

    def test_gate4_cqd_discrepancy_within_threshold_is_not_captured(self):
        rows = [
            {
                "data_date": "2026-12-20",
                "storage_rate": 51.5,
                "reservoir_id": 23,
                "reservoir_name": "寶山第二水庫",
            }
        ]
        cqd = {"2026-12-20": 50.0}  # 差 1.5pp <= 2.0pp
        self.assertEqual(qc_gates.gate4_cqd_crosscheck(rows, cqd), [])

    # -- Gate 5 -----------------------------------------------------------
    def test_gate5_quarantine_inside_lookback_window_is_excluded(self):
        samples = [{"origin_date": "2021-01-22", "target_date": "2021-02-06", "horizon": 14}]
        kept, excluded = qc_gates.gate5_sliding_window_quarantine(
            samples, {"2021-01-09"}  # origin - 13d，視窗內
        )
        self.assertEqual(len(kept), 0)
        self.assertEqual(len(excluded), 1)
        self.assertIn(
            "quarantined_date_in_lookback_window", excluded[0]["quarantine_reasons"]
        )

    def test_gate5_quarantine_outside_lookback_window_is_kept(self):
        samples = [{"origin_date": "2021-01-22", "target_date": "2021-02-06", "horizon": 14}]
        kept, excluded = qc_gates.gate5_sliding_window_quarantine(
            samples, {"2021-01-08"}  # origin - 14d，視窗外
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(len(excluded), 0)

    def test_gate5_quarantine_on_target_date_is_excluded(self):
        samples = [{"origin_date": "2021-01-22", "target_date": "2021-02-06", "horizon": 14}]
        kept, excluded = qc_gates.gate5_sliding_window_quarantine(
            samples, {"2021-02-06"}
        )
        self.assertEqual(len(kept), 0)
        self.assertEqual(len(excluded), 1)
        self.assertIn("target_date_quarantined", excluded[0]["quarantine_reasons"])

    @unittest.skipUnless(SAMPLES_CSV.exists(), "samples.csv 尚未產出")
    def test_gate5_v2_bao2_isolation_reduces_1107_to_1077(self):
        result = qc_gates.verify_v2_bao2_isolation(SAMPLES_CSV)
        self.assertTrue(result["file_exists"])
        self.assertEqual(result["status"], "ok", msg=str(result.get("failures")))
        self.assertTrue(result["passed"], msg=str(result.get("failures")))
        self.assertEqual(result["total_samples"], 1107)
        self.assertEqual(result["kept_samples"], 1077)
        self.assertEqual(result["removed_total"], 30)
        self.assertEqual(result["removed_by_horizon"].get("7"), 15)
        self.assertEqual(result["removed_by_horizon"].get("14"), 15)

    # -- Gate 6 -----------------------------------------------------------
    def test_gate6_time_replay_is_bit_exact(self):
        rows = [
            _row("2026-12-18", 48.0, basin_rainfall_mm=3.0),
            _row("2026-12-19", 50.5, basin_rainfall_mm=0.0),
            _row("2026-12-20", 44.0, basin_rainfall_mm=55.0),
            _row("2026-12-21", 47.25, basin_rainfall_mm=1.5),
            _row("2026-12-22", 39.0, basin_rainfall_mm=0.0),
        ]
        result = qc_gates.gate6_time_replay_test(
            rows, 23, ["2026-12-19", "2026-12-20", "2026-12-21", "2026-12-22"]
        )
        self.assertTrue(result["all_bit_exact"], msg=str(result["cutoff_results"]))
        self.assertTrue(all(r["all_bit_exact"] for r in result["cutoff_results"]))
        self.assertEqual(result["n_rows"], len(rows))
        for entry in result["cutoff_results"]:
            self.assertIsNone(entry["first_divergence"])


# ---------------------------------------------------------------------------
# 2. 模型接班守門
# ---------------------------------------------------------------------------
class TestModelRegistryGate(unittest.TestCase):
    """``evaluate_challenger_promotion`` 的純守門邏輯。"""

    CHAMPION = {"model_version": "recovery_lstm_v2_frozen", "val_rmse": 4.0}

    def _challenger(self, **overrides) -> dict:
        base = {
            "model_version": "candidate_v3",
            "qc_passed": True,
            "diverged": False,
            "val_rmse": 3.0,
        }
        base.update(overrides)
        return base

    def test_qc_failure_is_rejected(self):
        approved, reason = mrg.evaluate_challenger_promotion(
            self._challenger(qc_passed=False), self.CHAMPION
        )
        self.assertFalse(approved)
        self.assertEqual(reason, "qc_failed")

    def test_diverged_forecast_is_rejected(self):
        approved, reason = mrg.evaluate_challenger_promotion(
            self._challenger(diverged=True), self.CHAMPION
        )
        self.assertFalse(approved)
        self.assertEqual(reason, "forecast_diverged")

    def test_invalid_val_rmse_is_rejected(self):
        for bad in (None, 0, -1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(val_rmse=bad):
                approved, reason = mrg.evaluate_challenger_promotion(
                    self._challenger(val_rmse=bad), self.CHAMPION
                )
                self.assertFalse(approved)
                self.assertTrue(
                    reason.startswith("missing_or_invalid_val_rmse"),
                    msg=f"unexpected reason: {reason}",
                )

    def test_rmse_regression_is_rejected(self):
        approved, reason = mrg.evaluate_challenger_promotion(
            self._challenger(val_rmse=4.5), self.CHAMPION
        )
        self.assertFalse(approved)
        self.assertTrue(reason.startswith("rmse_regressed"), msg=reason)

    def test_equal_rmse_is_approved(self):
        approved, reason = mrg.evaluate_challenger_promotion(
            self._challenger(val_rmse=4.0), self.CHAMPION
        )
        self.assertTrue(approved, msg=reason)
        self.assertTrue(reason.startswith("approved:"), msg=reason)

    def test_better_rmse_is_approved(self):
        approved, reason = mrg.evaluate_challenger_promotion(
            self._challenger(val_rmse=3.0), self.CHAMPION
        )
        self.assertTrue(approved, msg=reason)
        self.assertTrue(reason.startswith("approved:"), msg=reason)

    def test_phase_a_baseline_without_metrics_requires_explicit_flag(self):
        challenger = {
            "model_version": "phase_a_storage_prob_baseline_v1",
            "qc_passed": True,
            "diverged": False,
            "val_rmse": None,
        }
        champion = {"model_version": "phase_a_storage_prob_baseline_v1", "val_rmse": None}

        approved, reason = mrg.evaluate_challenger_promotion(challenger, champion)
        self.assertFalse(approved)
        self.assertTrue(
            reason.startswith("missing_or_invalid_val_rmse"), msg=reason
        )

        approved, reason = mrg.evaluate_challenger_promotion(
            challenger, champion, allow_no_metrics_initial=True
        )
        self.assertTrue(approved, msg=reason)
        self.assertIn("phase_a_baseline_initialized", reason)

    def test_no_metrics_initial_flag_does_not_bypass_for_other_models(self):
        challenger = {
            "model_version": "candidate_v3",
            "qc_passed": True,
            "val_rmse": None,
        }
        approved, _reason = mrg.evaluate_challenger_promotion(
            challenger, {"val_rmse": None}, allow_no_metrics_initial=True
        )
        self.assertFalse(approved)


# ---------------------------------------------------------------------------
# 3. 新聞／公告
# ---------------------------------------------------------------------------
class TestNewsBulletins(unittest.TestCase):
    """真實 published_at 解析、bulletin 校驗與冪等雜湊。"""

    def test_parse_published_at_supported_formats(self):
        cases = {
            "Sat, 26 Dec 2026 10:00:00 +0800": (2026, 12, 26),
            "2026-12-26T10:00:00+08:00": (2026, 12, 26),
            "2026-12-26 10:00:00": (2026, 12, 26),
            "2026/12/26": (2026, 12, 26),
            "2026年12月26日": (2026, 12, 26),
            "115/12/26": (2026, 12, 26),
            "115-12-26": (2026, 12, 26),
            "115年12月26日": (2026, 12, 26),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                parsed = news.parse_published_at(raw)
                self.assertIsNotNone(parsed, msg=f"{raw} 應可解析")
                self.assertEqual(
                    (parsed.year, parsed.month, parsed.day), expected, msg=raw
                )

    def test_parse_published_at_returns_none_for_unusable_input(self):
        for raw in (None, "", "   ", "bad", "1999-01-01", "2030-01-01"):
            with self.subTest(raw=raw):
                parsed = news.parse_published_at(raw)
                self.assertIsNone(
                    parsed, msg=f"{raw!r} 必須回傳 None（絕不可回傳 now()）"
                )
                if parsed is not None:
                    self.assertNotEqual(parsed.date().isoformat(), "2026-12-26")

    def test_validate_bulletin_record_requires_real_published_at(self):
        base = {
            "park_id": "hsinchu",
            "source_type": "wra_bulletin",
            "published_at": "2026-12-26 10:00:00",
            "title": "新竹科學園區水情公告",
            "url": "https://example.invalid/bulletin/1",
            "content_sha256": "a" * 64,
        }
        ok, reason = news.validate_bulletin_record(base)
        self.assertTrue(ok, msg=reason)

        for bad_value in (None, "", "   ", "bad"):
            with self.subTest(published_at=bad_value):
                record = dict(base)
                record["published_at"] = bad_value
                ok, reason = news.validate_bulletin_record(record)
                self.assertFalse(ok)
                self.assertIn("published_at", reason)

    def test_validate_bulletin_record_rejects_invalid_park_and_source(self):
        base = {
            "park_id": "hsinchu",
            "source_type": "wra_bulletin",
            "published_at": "2026-12-26 10:00:00",
            "title": "標題",
            "url": "https://example.invalid/bulletin/1",
            "content_sha256": "a" * 64,
        }
        record = dict(base, park_id="nowhere")
        ok, reason = news.validate_bulletin_record(record)
        self.assertFalse(ok)
        self.assertIn("invalid_park_id", reason)

        record = dict(base, source_type="blog_post")
        ok, reason = news.validate_bulletin_record(record)
        self.assertFalse(ok)
        self.assertIn("invalid_source_type", reason)

    def test_compute_content_sha256_is_stable_and_title_sensitive(self):
        first = news.compute_content_sha256(
            "wra_bulletin", "hsinchu", "2026-12-26", "標題", "https://example.invalid/a"
        )
        second = news.compute_content_sha256(
            "wra_bulletin", "hsinchu", "2026-12-26", "標題", "https://example.invalid/a"
        )
        self.assertEqual(first, second)
        self.assertRegex(first, r"^[0-9a-f]{64}$")

        changed = news.compute_content_sha256(
            "wra_bulletin", "hsinchu", "2026-12-26", "不同標題", "https://example.invalid/a"
        )
        self.assertNotEqual(first, changed)
        self.assertRegex(changed, r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# 4. 5×5 矩陣、機率分級與 Kappa
# ---------------------------------------------------------------------------
class TestScoreMatrixAndKappa(unittest.TestCase):
    """評分純函式與一致性統計。"""

    def test_storage_to_scarcity_prob_is_monotonic_decreasing(self):
        values = [m5.storage_to_scarcity_prob(p) for p in (0, 5, 10, 20, 30, 40, 60, 80, 100)]
        for lhs, rhs in zip(values, values[1:]):
            self.assertGreaterEqual(lhs, rhs, msg=f"蓄水率越高機率應遞減：{values}")
        self.assertGreater(values[0], values[-1])

    def test_storage_to_scarcity_prob_anchor_points(self):
        self.assertAlmostEqual(m5.storage_to_scarcity_prob(30.0), 50.0, places=6)

        prob_full = m5.storage_to_scarcity_prob(100.0)
        self.assertEqual(m5.prob_to_likelihood(prob_full), 1, "100% 蓄水率 → L1")

        prob_10 = m5.storage_to_scarcity_prob(10.0, horizon=7)
        self.assertGreater(prob_10, 80.0, "10% 蓄水率（h7）應為高機率")
        self.assertEqual(m5.prob_to_likelihood(prob_10), 5, "10% 蓄水率（h7）→ L5")

    def test_prob_to_likelihood_boundaries(self):
        cases = {
            0: 1,
            19.99: 1,
            20: 2,
            39.99: 2,
            40: 3,
            59.99: 3,
            60: 4,
            79.99: 4,
            80: 5,
            100: 5,
        }
        for prob, expected in cases.items():
            with self.subTest(prob=prob):
                self.assertEqual(m5.prob_to_likelihood(prob), expected)

    def test_score_to_light_bands(self):
        cases = {
            1: "藍燈",
            4: "藍燈",
            5: "綠燈",
            9: "綠燈",
            10: "黃燈",
            14: "黃燈",
            15: "橘燈",
            19: "橘燈",
            20: "紅燈",
            25: "紅燈",
        }
        for score, expected in cases.items():
            with self.subTest(score=score):
                self.assertEqual(m5.score_to_light(score), expected)

    def test_extract_json_array_from_plain_fenced_and_surrounded_text(self):
        expected = [{"bulletin_id": 1, "impact_level": 3}]

        self.assertEqual(m5.extract_json_array('[{"bulletin_id": 1, "impact_level": 3}]'), expected)

        fenced = "```json\n[{\"bulletin_id\": 1, \"impact_level\": 3}]\n```"
        self.assertEqual(m5.extract_json_array(fenced), expected)

        noisy = (
            "以下為評分結果：\n"
            '[{"bulletin_id": 1, "impact_level": 3}]\n'
            "以上，謝謝。"
        )
        self.assertEqual(m5.extract_json_array(noisy), expected)

    def test_extract_json_array_raises_value_error_on_bad_payload(self):
        for bad in ("", "   ", "not json at all", "{[oops"):
            with self.subTest(payload=bad):
                with self.assertRaises(ValueError):
                    m5.extract_json_array(bad)

    def test_compute_cohen_kappa_perfect_agreement(self):
        ratings = [1, 2, 3, 4, 5, 3, 2, 1]
        for weights in (None, "linear", "quadratic"):
            with self.subTest(weights=weights):
                kappa = compute_kappa.compute_cohen_kappa(
                    ratings, list(ratings), (1, 2, 3, 4, 5), weights
                )
                self.assertAlmostEqual(kappa, 1.0, places=9)

    def test_compute_cohen_kappa_complete_reversal(self):
        a = [1, 2, 3, 4, 5]
        b = [5, 4, 3, 2, 1]
        self.assertAlmostEqual(
            compute_kappa.compute_cohen_kappa(a, b, (1, 2, 3, 4, 5), None), 0.0, places=9
        )
        self.assertAlmostEqual(
            compute_kappa.compute_cohen_kappa(a, b, (1, 2, 3, 4, 5), "linear"),
            -0.5,
            places=9,
        )
        self.assertAlmostEqual(
            compute_kappa.compute_cohen_kappa(a, b, (1, 2, 3, 4, 5), "quadratic"),
            -1.0,
            places=9,
        )

    def test_compute_cohen_kappa_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            compute_kappa.compute_cohen_kappa([1, 2, 3], [1, 2], (1, 2, 3, 4, 5), None)
        with self.assertRaises(ValueError):
            compute_kappa.compute_cohen_kappa([1, 9], [1, 2], (1, 2, 3, 4, 5), None)
        with self.assertRaises(ValueError):
            compute_kappa.compute_cohen_kappa([1, 2], [1, 2], (1, 2, 3, 4, 5), "cubic")
        with self.assertRaises(ValueError):
            compute_kappa.compute_cohen_kappa([], [], (1, 2, 3, 4, 5), None)


# ---------------------------------------------------------------------------
# 5. 儀表板契約（唯讀）
# ---------------------------------------------------------------------------
_JS_BRANCH_RE = re.compile(
    r"if\s*\(\s*score\s*>=\s*(\d+)\s*\)\s*return\s*\{\s*label:\s*'([^']+)'"
)
_JS_FALLBACK_RE = re.compile(r"^\s*return\s*\{\s*label:\s*'([^']+)'", re.MULTILINE)


def _js_light_of_table(source: str) -> tuple[list[tuple[int, str]], str | None]:
    """從 ``lightOf(score)`` 抽出 (門檻, 燈號) 分支與 fallback 燈號。"""
    start = source.find("function lightOf")
    if start == -1:
        return [], None
    end = source.find("\n}", start)
    body = source[start : end if end != -1 else len(source)]

    branches = [(int(thr), label) for thr, label in _JS_BRANCH_RE.findall(body)]
    fallback = None
    for match in _JS_FALLBACK_RE.finditer(body):
        line_start = body.rfind("\n", 0, match.start()) + 1
        if body[line_start : match.start()].strip() == "":
            fallback = match.group(1)
    return branches, fallback


def _js_light(score: int, branches: list[tuple[int, str]], fallback: str | None) -> str | None:
    """模擬 JS ``lightOf`` 的分支語意（先到先得，門檻由高到低）。"""
    for threshold, label in sorted(branches, key=lambda x: -x[0]):
        if score >= threshold:
            return label
    return fallback


class TestDashboardContract(unittest.TestCase):
    """儀表板前端必須與 M2 五級燈號契約一致，且不得依賴外部 CDN。"""

    @classmethod
    def setUpClass(cls):
        cls.source = BUILD_MAP_PY.read_text(encoding="utf-8") if BUILD_MAP_PY.exists() else ""
        cls.branches, cls.fallback = _js_light_of_table(cls.source)

    def test_park_risk_labels(self):
        self.assertIn(".map-lbl-park-score", self.source)
        self.assertIn(".map-lbl-park.sim-park-lbl", self.source)
        self.assertRegex(
            self.source,
            r"#map\.map-overview-zoom \.map-lbl-park\.lbl-park-southern\s*\{\s*"
            r"transform: translate\(calc\(-100% - 6px\), 62%\) !important;",
        )
        labels = self.source.split("const labelsParks = [];")[1].split("labelsParks.push(mk)")[0]
        self.assertIn("const seenParkIds = new Set()", labels)
        self.assertIn("if (!pid || seenParkIds.has(pid)) return;", labels)
        self.assertIn("seenParkIds.add(pid)", labels)
        self.assertIn("riskOf(parkById[pid]).score", labels)
        self.assertIn("parkLabelIcon(pid, shortPark, col, liveScore, false)", labels)

    def test_park_label_colors(self):
        signature = "function parkLabelIcon(pid, shortPark, borderCol, score, isSim) {"
        self.assertIn(signature, self.source)
        body = self.source.split(signature, 1)[1].split("\n}", 1)[0]
        self.assertIn("const light = lightOf(safeScore);", body)
        self.assertIn("const nameInk = safeScore >= 10 && safeScore < 15 ? '#92400e' : light.color;", body)
        self.assertIn("border-color:${light.color};color:${nameInk};", body)
        self.assertNotIn("borderCol", body)
        self.assertNotRegex(
            self.source,
            r"(?i)\.map-lbl-park\.sim-park-lbl\s*\{[^}]*border-color\s*:\s*#b42318\s*!\s*important",
        )

    def test_park_risk_simulation_and_restore(self):
        sim = self.source.split("window.applySimToMap = function")[1].split("function syncSimToMap")[0]
        restore, update = sim.split("const storage = Number(simState.storage)")
        for branch, args in ((restore, "mk._park_color, mk._live_score, false"),
                             (update, "color, score, true")):
            body = branch.split("eachLayerOf(layers.labelsParks, mk => {")[1].split("});")[0]
            self.assertIn(f"mk.setIcon(parkLabelIcon(mk._park_id, mk._short, {args}))", body)

    def test_build_map_prototype_exists(self):
        self.assertTrue(BUILD_MAP_PY.exists(), f"找不到 {BUILD_MAP_PY}")

    def test_source_defines_unified_five_level_light_function(self):
        self.assertTrue(
            self.branches, "build_map_prototype.py 必須定義統一五級燈號函式 lightOf()"
        )
        labels = {label for _thr, label in self.branches}
        if self.fallback:
            labels.add(self.fallback)
        self.assertEqual(
            labels, {"藍燈", "綠燈", "黃燈", "橘燈", "紅燈"}, msg=f"燈號集合不正確：{labels}"
        )

    def test_source_documents_unified_five_level_light_contract(self):
        """前端必須以註解明示統一五級燈號契約（1–4 藍 / 5–9 綠 / 10–14 黃 / 15–19 橘 / 20–25 紅）。"""
        dash = r"[-–—~]"
        self.assertRegex(
            self.source,
            r"1\s*" + dash + r"\s*4\s*藍燈",
            msg="前端需註解說明 1–4 為藍燈",
        )
        self.assertRegex(
            self.source,
            r"5\s*" + dash + r"\s*9\s*綠燈",
            msg="前端需註解說明 5–9 為綠燈",
        )
        self.assertIn("score_to_light", self.source, "前端需對齊 score_matrix_5x5.py::score_to_light")

    def test_source_light_mapping_matches_canonical_contract(self):
        """score >= 5 → 綠燈；1–4 → 藍燈（與 score_matrix_5x5.score_to_light 同一契約）。"""
        self.assertTrue(self.branches, "找不到 lightOf() 分支")
        self.assertEqual(
            _js_light(5, self.branches, self.fallback), "綠燈", "score >= 5 應為綠燈"
        )
        self.assertEqual(
            _js_light(9, self.branches, self.fallback), "綠燈", "5–9 應為綠燈"
        )
        for score in (1, 4):
            self.assertEqual(
                _js_light(score, self.branches, self.fallback),
                "藍燈",
                f"1–4 應為藍燈（score={score}）",
            )

    def test_source_light_mapping_matches_python_score_to_light(self):
        """前端燈號不得與後端 score_to_light 分歧（1–4 藍 / 5–9 綠 / 10–14 黃 / 15–19 橘 / 20–25 紅）。"""
        self.assertTrue(self.branches, "找不到 lightOf() 分支")
        mismatches = []
        for score in range(1, 26):
            js = _js_light(score, self.branches, self.fallback)
            py = m5.score_to_light(score)
            if js != py:
                mismatches.append(f"score={score}: js={js} != py={py}")
        self.assertEqual(mismatches, [], msg="前端燈號與 score_to_light 不一致：" + "; ".join(mismatches))

    def test_source_title_is_not_legacy_phase0_title(self):
        titles = re.findall(r"<title>(.*?)</title>", self.source, flags=re.DOTALL)
        self.assertTrue(titles, "build_map_prototype.py 應有 <title>")
        for title in titles:
            self.assertNotIn("phase0", title.lower())
            self.assertNotIn("圖台雛型", title)
            self.assertNotIn("雛型", title)

    # -- 產出 HTML（若已產出） ---------------------------------------------
    @unittest.skipUnless(DASHBOARD_HTML.exists(), "dashboard HTML 尚未產出")
    def test_dashboard_html_has_no_external_cdn_dependency(self):
        html = DASHBOARD_HTML.read_text(encoding="utf-8", errors="replace")
        self.assertNotIn('<script src="http', html)
        self.assertNotIn('<link rel="stylesheet" href="http', html)

    def test_dashboard_html_contains_m2_data_keys(self):
        if not DASHBOARD_HTML.exists():
            self.skipTest("dashboard HTML 尚未產出")
        html = DASHBOARD_HTML.read_text(encoding="utf-8", errors="replace")
        m2_markers = ("model_registry_by_park", "matrix_5x5_latest", "matrix_5x5", "model_registry")
        if not any(marker in html for marker in m2_markers):
            self.skipTest(
                "dashboard HTML 尚未以 M2 資料重新產出（現有檔案仍為 phase0 舊版）"
            )
        self.assertIn("model_registry_by_park", html)
        self.assertIn("matrix_5x5_latest", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
