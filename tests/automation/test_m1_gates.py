# -*- coding: utf-8 -*-
"""Milestone 1 Astra 審計閘門單元測試（F02 / F03 / F05）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src" / "automation"))

import fetch_noaa_oni as oni  # noqa: E402
import import_cqd_weekly_ref as cqd  # noqa: E402


class TestMilestone1Gates(unittest.TestCase):
    def test_f02_noaa_12_seasons_and_922_rows(self) -> None:
        self.assertEqual(len(oni.SEASON_ORDER), 12)
        local = oni.default_local_path()
        rows = oni.parse_oni_file(local)
        self.assertEqual(len(rows), 922, f"Expected 922 NOAA rows, got {len(rows)}")
        self.assertEqual({r["season"] for r in rows}, set(oni.SEASON_ORDER))
        last = rows[-1]
        self.assertEqual((last["year"], last["season"], last["anom"]), (2026, "SON", 2.73))

    def test_f03_season_span_leap_and_cross_year(self) -> None:
        # 閏年 DJF 2024 截止 2024-02-29
        s, e = oni.season_span(2024, "DJF")
        self.assertEqual((s.isoformat(), e.isoformat()), ("2023-12-01", "2024-02-29"))
        # 平年 DJF 2025 截止 2025-02-28
        s, e = oni.season_span(2025, "DJF")
        self.assertEqual((s.isoformat(), e.isoformat()), ("2024-12-01", "2025-02-28"))
        # NDJ 跨至次年 1 月
        s, e = oni.season_span(2025, "NDJ")
        self.assertEqual((s.isoformat(), e.isoformat()), ("2025-11-01", "2026-01-31"))

    def test_f03_detect_official_events_rules(self) -> None:
        # 五季全暖（跨年 OND→NDJ→DJF→JFM→FMA）應命中
        warm = [
            {"year": 2023, "season": "OND", "anom": 0.8},
            {"year": 2023, "season": "NDJ", "anom": 1.0},
            {"year": 2024, "season": "DJF", "anom": 1.2},
            {"year": 2024, "season": "JFM", "anom": 0.9},
            {"year": 2024, "season": "FMA", "anom": 0.6},
        ]
        ev_w = oni.detect_official_events(warm)
        self.assertEqual(len(ev_w), 1)
        self.assertEqual(ev_w[0]["event"], "El Nino")

        # 五季全冷應命中
        cold = [{**r, "anom": -r["anom"]} for r in warm]
        ev_c = oni.detect_official_events(cold)
        self.assertEqual(len(ev_c), 1)
        self.assertEqual(ev_c[0]["event"], "La Nina")

        # 混合正負應排除
        mixed = [dict(r) for r in warm]
        mixed[2]["anom"] = -0.9
        self.assertEqual(oni.detect_official_events(mixed), [])

        # 缺季（跳過 DJF）應排除
        gapped = warm[:2] + warm[3:] + [{"year": 2024, "season": "MAM", "anom": 0.7}]
        self.assertEqual(oni.detect_official_events(gapped), [])

        # 一季未達 0.5 應排除
        weak = [dict(r) for r in warm]
        weak[4]["anom"] = 0.4
        self.assertEqual(oni.detect_official_events(weak), [])

    def test_f05_cqd_negative_outlier_isolated(self) -> None:
        p = REPO_ROOT / "data" / "automation" / "20261224" / "cqd_reservoir_history" / "2018.tsv"
        rows = cqd.parse_tsv(p)
        d1201 = [r for r in rows if r["obs_date"] == "2018-12-01"]
        self.assertEqual(len(d1201), 1)
        self.assertIsNone(d1201[0]["storage_rate_pct"])
        self.assertTrue(
            d1201[0]["raw_ratio_pct"] is None
            or d1201[0]["raw_ratio_pct"] < 0
            or d1201[0]["effective_capacity"] <= 0
        )


if __name__ == "__main__":
    unittest.main()
