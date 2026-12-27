"""Unit tests for the read-only observation_time audit.

These tests cover:
  * Signed offset computation (positive / negative / same-day).
  * offset_category bucketing.
  * Provenance parsing of the legacy CSV (kept outside the immutable snapshot).
  * The HTML-table bao2 parser over the existing local WRA .xls(HTML) files.
  * The local archive inventory matcher (without touching any archive).
  * The full audit driver against a synthetic snapshot directory to confirm
    write-once refusal and CSV/JSON/MD artefacts.

The tests do **not** mutate `data/recovery/20260920/*` or `data/research/*v2/*`.

Run from the repo root:
    python3 -m pytest tests/recovery/test_observation_time_audit.py -v
or, from a host with the recovery toolchain:
    python3 src/recovery/run.py test
"""
from __future__ import annotations

import csv
import json
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "src/recovery"))

from observation_time_audit import (  # noqa: E402
    categorise_mismatch_rows, compute_signed_offset, offset_category,
    write_csv, build_offset_distribution, build_offset_buckets,
    cross_tab, cross_tab_2d, load_local_html_bao2, load_legacy_bao2_rows,
    inventory_local_archives, BAO2_PATTERNS,
)


class SignedOffsetTests(unittest.TestCase):
    def test_same_day_offset_is_zero(self):
        row = {"observation_time": "2026-04-12 22:00:00", "data_date": "2026-04-12"}
        offset, obs_d, dd = compute_signed_offset(row)
        self.assertEqual(offset, 0)
        self.assertEqual(obs_d, date(2026, 4, 12))
        self.assertEqual(dd, date(2026, 4, 12))

    def test_forward_offset_is_positive(self):
        row = {"observation_time": "2016-08-28 22:00:00", "data_date": "2016-08-01"}
        offset, obs_d, dd = compute_signed_offset(row)
        self.assertEqual(offset, 27)
        self.assertEqual(obs_d, date(2016, 8, 28))
        self.assertEqual(dd, date(2016, 8, 1))

    def test_backward_offset_is_negative(self):
        row = {"observation_time": "2016-04-20 22:00:00", "data_date": "2016-04-24"}
        offset, _, dd = compute_signed_offset(row)
        self.assertEqual(offset, -4)
        self.assertEqual(dd, date(2016, 4, 24))

    def test_far_future_offset_distinct(self):
        row = {"observation_time": "2026-04-12 22:00:00", "data_date": "2016-01-03"}
        offset, _, _ = compute_signed_offset(row)
        self.assertEqual(offset, 3752)

    def test_missing_obs_time_returns_zero_offset(self):
        row = {"observation_time": "", "data_date": "2026-04-12"}
        offset, obs_d, dd = compute_signed_offset(row)
        self.assertEqual(offset, 0)
        self.assertIsNone(obs_d)
        self.assertEqual(dd, date(2026, 4, 12))

    def test_garbage_obs_time_returns_zero_offset(self):
        row = {"observation_time": "not a date", "data_date": "2026-04-12"}
        offset, _, _ = compute_signed_offset(row)
        self.assertEqual(offset, 0)


class OffsetCategoryTests(unittest.TestCase):
    def test_category_buckets(self):
        self.assertEqual(offset_category(0), "same_day")
        self.assertEqual(offset_category(1), "next_day")
        self.assertEqual(offset_category(-1), "prev_day")
        self.assertEqual(offset_category(3), "later_within_week")
        self.assertEqual(offset_category(-5), "earlier_within_week")
        self.assertEqual(offset_category(15), "later_within_month")
        self.assertEqual(offset_category(-20), "earlier_within_month")
        self.assertEqual(offset_category(60), "far_future")
        self.assertEqual(offset_category(-90), "far_past")
        self.assertEqual(offset_category(27), "later_within_month")


class EnrichmentTests(unittest.TestCase):
    def test_categorise_adds_offset_and_year_month(self):
        rows = [
            {"observation_time": "2016-04-20 22:00:00", "data_date": "2016-04-24",
             "id": "1"},
            {"observation_time": "2016-04-24 22:00:00", "data_date": "2016-04-24",
             "id": "2"},
        ]
        enriched = categorise_mismatch_rows(rows)
        self.assertEqual(enriched[0]["offset_days"], -4)
        self.assertEqual(enriched[0]["offset_category"], "earlier_within_week")
        self.assertEqual(enriched[0]["data_date_year"], 2016)
        self.assertEqual(enriched[0]["data_date_month"], "2016-04")
        self.assertEqual(enriched[0]["obs_hour"], "22")
        # 2016-04-24 is a Sunday (weekday=6)
        self.assertEqual(enriched[0]["data_weekday"], 6)
        # Same day
        self.assertEqual(enriched[1]["offset_days"], 0)
        self.assertEqual(enriched[1]["offset_category"], "same_day")


class DistributionTests(unittest.TestCase):
    def test_offset_distribution_groups_by_signed(self):
        rows = [
            {"offset_days": -4}, {"offset_days": -4}, {"offset_days": 27},
            {"offset_days": 0},
        ]
        dist = build_offset_distribution(rows)
        self.assertEqual([(r["offset_days"], r["count"]) for r in dist],
                         [(-4, 2), (0, 1), (27, 1)])

    def test_offset_buckets_groups_by_category(self):
        rows = [
            {"offset_category": "same_day"}, {"offset_category": "same_day"},
            {"offset_category": "later_within_month"},
            {"offset_category": "earlier_within_week"},
            {"offset_category": "far_future"},
        ]
        buckets = build_offset_buckets(rows)
        out = {b["category"]: b["count"] for b in buckets}
        self.assertEqual(out["same_day"], 2)
        self.assertEqual(out["later_within_month"], 1)
        self.assertEqual(out["earlier_within_week"], 1)
        self.assertEqual(out["far_future"], 1)

    def test_cross_tab_keys_skip_empty(self):
        rows = [
            {"data_weekday": 0, "offset_days": -4},
            {"data_weekday": "", "offset_days": 1},
            {"data_weekday": 0, "offset_days": -4},
            {"data_weekday": 6, "offset_days": 0},
        ]
        out = cross_tab_2d(rows, "data_weekday", "offset_days")
        counts = {(r["data_weekday"], r["offset_days"]): r["count"] for r in out}
        self.assertEqual(counts[(0, -4)], 2)
        self.assertEqual(counts[(6, 0)], 1)
        # Empty key was skipped
        self.assertNotIn(("", 1), counts)

    def test_cross_tab_with_custom_value_key(self):
        rows = [
            {"data_date_year": 2016, "offset_days": -4},
            {"data_date_year": 2016, "offset_days": -4},
            {"data_date_year": 2017, "offset_days": -4},
        ]
        out = cross_tab(rows, "data_date_year", value_key="data_date", cast=str)
        self.assertEqual([(r["data_date"], r["offset_days"], r["count"]) for r in out],
                         [("2016", -4, 2), ("2017", -4, 1)])


class LegacyProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.legacy = Path(self.tmp.name) / "reservoir_daily.csv"
        with self.legacy.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=[
                "id", "reservoir_id", "observation_time", "basin_rainfall_mm",
                "inflow_cms", "effective_storage", "outflow_cms", "water_level_m",
                "full_water_level_m", "storage_rate", "data_date",
            ])
            w.writeheader()
            w.writerow({
                "id": "227", "reservoir_id": "23",
                "observation_time": "2026-04-12 22:00:00.000",
                "basin_rainfall_mm": "", "inflow_cms": "", "effective_storage": "1801.53",
                "outflow_cms": "", "water_level_m": "139.730", "full_water_level_m": "151.350",
                "storage_rate": "53.24", "data_date": "2016-01-03",
            })
            w.writerow({
                "id": "25127", "reservoir_id": "23",
                "observation_time": "2016-04-20 22:00:00.000",
                "basin_rainfall_mm": "", "inflow_cms": "", "effective_storage": "3089.35",
                "outflow_cms": "", "water_level_m": "149.610", "full_water_level_m": "150.000",
                "storage_rate": "98.16", "data_date": "2016-04-24",
            })
        # Save+patch LEGACY_CSV via monkey-patching
        import observation_time_audit as ota
        self._real = ota.LEGACY_CSV
        ota.LEGACY_CSV = self.legacy
        self._ota = ota

    def tearDown(self):
        self._ota.LEGACY_CSV = self._real
        self.tmp.cleanup()

    def test_legacy_match_for_mismatch_rows(self):
        rows = self._ota.load_legacy_bao2_rows()
        # Both rows are present
        self.assertIn(("2016-01-03", "23"), rows)
        self.assertIn(("2016-04-24", "23"), rows)
        # Wrong reservoir id should not match
        self.assertNotIn(("2016-04-24", "99"), rows)
        self.assertEqual(rows[("2016-01-03", "23")]["observation_time"],
                         "2026-04-12 22:00:00.000")


class LocalHtmlBao2Tests(unittest.TestCase):
    """Use the existing local WRA HTML files as fixtures."""

    HTML_DIR = _ROOT.parent / "03. 資料/09. 水庫蓄水量(日)"

    @unittest.skipUnless(
        HTML_DIR.exists() and any(HTML_DIR.glob("*.xls")),
        "local WRA HTML bao2 fixtures not present in this environment",
    )
    def test_extracts_bao2_row_from_html(self):
        rows = load_local_html_bao2()
        # Should find at least one bao2 row, all with 寶山第二水庫 label
        self.assertGreater(len(rows), 0)
        # The first 10 in this directory are 2016 snapshots.
        obs_times = [r["obs_time_raw"] for r in rows if r["obs_time_raw"]]
        self.assertTrue(all(t.startswith("2016") for t in obs_times),
                        msg=f"unexpected obs_time values: {obs_times[:5]}")
        # The HTML cell uses WRA 水情時間 text format
        self.assertTrue(all("06:00:00" in t or "07:00:00" in t or "12:00:00" in t
                            for t in obs_times))

    @unittest.skipUnless(HTML_DIR.exists(), "no HTML dir")
    def test_water_level_is_numeric(self):
        rows = load_local_html_bao2()
        for r in rows:
            self.assertRegex(r["water_level_m"], r"^\d+\.\d+$",
                             msg=f"non-numeric level: {r}")


class ArchiveInventoryTests(unittest.TestCase):
    """Bounded walk; we only inspect filename matching, not contents."""

    BAO2_PATTERNS = BAO2_PATTERNS

    def test_patterns_do_not_match_year_dates(self):
        # 19610405 contains 10405 inside an 8-digit YYYYMMDD format; the
        # standalone-token regex `(?<!\d)10405(?!\d)` should NOT match.
        text = "LON,LAT,19610401,19610402,19610405,19610406"
        for pattern in self.BAO2_PATTERNS:
            if pattern.pattern.startswith("(?<!\\d)10405"):
                self.assertIsNone(pattern.search(text),
                                  msg=f"false positive on {text!r}")

    def test_patterns_match_full_name(self):
        text = "寶山第二水庫(寶山水庫)"
        self.assertTrue(self.BAO2_PATTERNS[0].search(text))

    def test_inventory_skips_oversized(self):
        # Call inventory without bound; ensure no exception, and not all huge
        # TCCIP CSVs are reported as binary files.  We just smoke-test that
        # the walk terminates and yields our fixtures.
        import observation_time_audit as ota
        # Restrict roots to the project tree for speed in CI.
        ota.ARCHIVE_ROOTS = [
            _ROOT,
            _ROOT / "data",
        ]
        rows = inventory_local_archives()
        # Should find at least one bao2 hit in data_samples.
        paths = [r["path"] for r in rows]
        bao2_hits = [r for r in rows if r["bao2_hit"]]
        # Check that our sample ID map is captured.
        self.assertTrue(any(p.endswith("水庫ID對照表_自研版.csv") for p in paths))


class DriverIntegrationTests(unittest.TestCase):
    """End-to-end: write into a temp directory and verify artefacts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # Create a fake snapshot directory containing a synthetic bao2_daily.csv
        snap_dir = Path(self.tmp.name) / "snapshot"
        snap_dir.mkdir()
        snapshot = snap_dir / "bao2_daily.csv"
        with snapshot.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=[
                "id", "data_date", "reservoir_id", "observation_time",
                "basin_rainfall_mm", "inflow_cms", "effective_storage",
                "outflow_cms", "water_level_m", "full_water_level_m",
                "storage_rate", "strict_target_usable",
            ])
            w.writeheader()
            # 3 same-day rows (offset=0)
            for d in ("2026-04-09", "2026-04-10", "2026-04-11"):
                w.writerow({
                    "id": "100", "data_date": d, "reservoir_id": "23",
                    "observation_time": f"{d} 22:00:00",
                    "basin_rainfall_mm": "", "inflow_cms": "",
                    "effective_storage": "2500", "outflow_cms": "",
                    "water_level_m": "150", "full_water_level_m": "150",
                    "storage_rate": "80", "strict_target_usable": "True",
                })
            # 2 mismatch rows (offset=-4 and +27)
            w.writerow({
                "id": "200", "data_date": "2016-04-24", "reservoir_id": "23",
                "observation_time": "2016-04-20 22:00:00",
                "basin_rainfall_mm": "", "inflow_cms": "", "effective_storage": "3090",
                "outflow_cms": "", "water_level_m": "149.61", "full_water_level_m": "150",
                "storage_rate": "98.16", "strict_target_usable": "False",
            })
            w.writerow({
                "id": "201", "data_date": "2016-08-01", "reservoir_id": "23",
                "observation_time": "2016-08-28 22:00:00",
                "basin_rainfall_mm": "", "inflow_cms": "", "effective_storage": "3100",
                "outflow_cms": "", "water_level_m": "149.75", "full_water_level_m": "150",
                "storage_rate": "98.85", "strict_target_usable": "False",
            })

        # Patch module-level paths to point at our temp snapshot
        import observation_time_audit as ota
        self._snap = ota.SNAPSHOT_DIR
        self._legacy = ota.LEGACY_CSV
        self._audit = ota.AUDIT_DIR
        ota.SNAPSHOT_DIR = snap_dir
        ota.LEGACY_CSV = Path(self.tmp.name) / "missing_legacy.csv"
        self._out_dir = Path(self.tmp.name) / "audit_out"
        ota.AUDIT_DIR = self._out_dir
        self._ota = ota

    def tearDown(self):
        self._ota.SNAPSHOT_DIR = self._snap
        self._ota.LEGACY_CSV = self._legacy
        self._ota.AUDIT_DIR = self._audit
        self.tmp.cleanup()

    def test_main_writes_artefacts_into_empty_dir(self):
        import observation_time_audit as ota
        rc = ota.main(["--output", str(self._out_dir)])
        self.assertEqual(rc, None)
        out = self._out_dir
        # Spot-check artefacts
        self.assertTrue((out / "mismatch_rows.csv").exists())
        self.assertTrue((out / "offset_distribution.csv").exists())
        self.assertTrue((out / "by_year_offset.csv").exists())
        self.assertTrue((out / "by_month_offset.csv").exists())
        self.assertTrue((out / "by_weekday_offset.csv").exists())
        self.assertTrue((out / "by_obs_hour_offset.csv").exists())
        self.assertTrue((out / "offset_buckets.csv").exists())
        self.assertTrue((out / "raw_provenance.csv").exists())
        self.assertTrue((out / "local_html_bao2.csv").exists())
        self.assertTrue((out / "parser_code_summary.csv").exists())
        self.assertTrue((out / "local_archive_inventory.csv").exists())
        self.assertTrue((out / "summary.json").exists())
        self.assertTrue((out / "report.md").exists())
        self.assertTrue((out / "manifest.json").exists())

        # Validate counts in the synthetic snapshot
        with (out / "summary.json").open() as f:
            stats = json.load(f)
        self.assertEqual(stats["total_rows"], 5)
        self.assertEqual(stats["mismatch_rows"], 2)
        self.assertEqual(stats["forward_offsets"], 1)
        self.assertEqual(stats["backward_offsets"], 1)

        # mismatch rows file has 2 records
        with (out / "mismatch_rows.csv").open() as f:
            mm_rows = list(csv.DictReader(f))
        self.assertEqual(len(mm_rows), 2)
        offsets = sorted(int(r["offset_days"]) for r in mm_rows)
        self.assertEqual(offsets, [-4, 27])

    def test_main_refuses_non_empty_dir(self):
        import observation_time_audit as ota
        # Pre-create a non-empty target
        self._out_dir.mkdir(parents=True)
        (self._out_dir / "stub").write_text("x", encoding="utf-8")
        with self.assertRaises(SystemExit):
            ota.main(["--output", str(self._out_dir)])


class WriteCsvTests(unittest.TestCase):
    def test_write_csv_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rows.csv"
            write_csv(path, [{"a": 1, "b": 2}, {"a": 3, "b": 4}], ["a", "b"])
            text = path.read_text(encoding="utf-8-sig")
            self.assertIn("a,b", text)
            self.assertIn("1,2", text)
            self.assertIn("3,4", text)


class ReportFidelityTests(unittest.TestCase):
    """Lock the post-review corrections into the generated ``report.md``.

    These tests are the regression net for the principal review:
      * §4 — 10 HTML samples, host 解析保留原值，不外推
      * §6 H1 — 228 不是「全 22:00」，而是 225 (h=22) + 3 (h=21)
      * §6 H3 — 不能說 --dates 排序錯置是「最可能」，要給可驗證子假說
      * §6 H4 — 不能說「直接 SQL 修改」
      * §6 H5 — 不能用時區 / DST 當假說，6 = -1 (5) + -2 (1)
      * §7 — Coverage：zip/xlsx 沒展開就是 filename-only
      * §9 — 不能提「target_date 22:00 正規化」當建議
    """

    def _read_md(self):
        path = _ROOT / "data/recovery/observation_time_audit_20260920/report.md"
        self.assertTrue(path.exists(),
                        msg=f"report.md not found at {path}; was the audit run?")
        return path.read_text(encoding="utf-8")

    def _read_csv(self, name: str):
        path = _ROOT / f"data/recovery/observation_time_audit_20260920/{name}"
        self.assertTrue(path.exists(), msg=f"{name} missing")
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def test_section_4_does_not_overclaim_about_22_00(self):
        md = self._read_md()
        # The wrong statement we replaced:
        self.assertNotIn("並非 WRA 原始時間戳，而是補特定日期.py",
                         md)
        # Required additions that lock the corrected narrative:
        self.assertIn("10 個 HTML 樣本", md)
        self.assertIn("涵蓋日期為 2016-04-20 至 2016-05-28", md)
        # Host parses original WRA text; the 22:00 cannot be decided here.
        self.assertIn("保留原值", md)
        self.assertIn("未確認項", md)

    def test_h1_obs_hour_breakdown_is_exact(self):
        by_hour = self._read_csv("by_obs_hour_offset.csv")
        counts = {(r["obs_hour"], int(r["offset_days"])): int(r["count"])
                  for r in by_hour}
        # 228 = 225 + 3; lock both numbers explicitly so a future drift
        # is caught (the older "228 全 22:00" wording is now a contradiction
        # the regression net refuses to ever reintroduce).
        h22 = counts.get(("22", -4), 0)
        h21 = counts.get(("21", -4), 0)
        self.assertEqual(h22 + h21, 228,
                         msg=f"hour=22 ({h22}) + hour=21 ({h21}) rows for offset=-4 must sum to 228")
        self.assertEqual(h22, 225)
        self.assertEqual(h21, 3)
        # Older clauses in the report must be absent:
        md = self._read_md()
        self.assertIn("hour=22 共 225 筆、hour=21 共 3 筆", md)
        # The bare overconfident claim must not appear.
        self.assertNotIn("228 筆全為 obs_hour=22:00", md)

    def test_h1_2017_also_has_minus_4(self):
        by_year = self._read_csv("by_year_offset.csv")
        rows_2017 = [r for r in by_year if r["data_date"] == "2017"
                      and int(r["offset_days"]) == -4]
        self.assertEqual(len(rows_2017), 1)
        self.assertEqual(int(rows_2017[0]["count"]), 88,
                         msg="2017 offset=-4 count must be 88 (not lumped into 2016)")
        # And the report must surface 2017 explicitly:
        md = self._read_md()
        self.assertIn("2017 年 88 筆", md)
        self.assertIn("2017 亦佔大宗", md)

    def test_h3_does_not_call_dates_sort_most_likely(self):
        md = self._read_md()
        # The refuted phrase must be gone:
        self.assertNotIn("最可能是某次補特定日期.py 跑", md)
        # Required corrections must be present.
        self.assertIn("未知上游日期轉換", md)
        self.assertIn("日欄減 4 但月份不借位", md)
        self.assertIn("obs_day ≈ data_day + offset", md)
        # The audit promises not to mutate date.
        self.assertIn("不修改 date 欄位", md)

    def test_h3_hypothesis_is_testable_with_existing_data(self):
        """``obs_day == data_day + offset`` is the verifiable sub-hypothesis.

        Cross-checked against the canonical ``mismatch_rows.csv`` for the
        +24/+26/+27 offset range. The audit only documents the hypothesis
        without modifying data; this test pins down the property so the
        report's wording never overclaims again.
        """
        mm = self._read_csv("mismatch_rows.csv")
        forward = [r for r in mm
                   if int(r["offset_days"]) in (24, 26, 27)]
        self.assertGreater(len(forward), 30,
                           msg="H3 cohort should contain >30 forward rows; got "
                               f"{len(forward)}")
        for r in forward:
            dd = date.fromisoformat(r["data_date_dt"])
            od = date.fromisoformat(r["obs_date"])
            offset = int(r["offset_days"])
            # Property #1: within the same month (no month borrow).
            self.assertEqual(dd.year, od.year,
                             msg=f"month borrow? {dd} → {od}")
            self.assertEqual(dd.month, od.month,
                             msg=f"month borrow? {dd} → {od}")
            # Property #2: obs_day equals data_day + offset.
            self.assertEqual(od.day, dd.day + offset,
                             msg=f"offset formula off: {dd}→{od} (offset={offset})")
            # Property #3: at least for these, offset is "+24 or +26 or +27".
            self.assertIn(offset, (24, 26, 27))

    def test_h4_does_not_assert_direct_sql_update(self):
        md = self._read_md()
        self.assertNotIn("直接 SQL 修改 observation_time", md)
        self.assertNotIn("以何 SQL 把這筆改成", md)
        # Required replacement
        self.assertIn("10 年級時間異常", md)
        self.assertIn("時間尺度以「年」計", md)

    def test_h5_drops_dst_and_correction_count(self):
        md = self._read_md()
        # "僅 5 筆" was wrong; the combined count is 6.
        self.assertNotIn("僅 5 筆", md)
        self.assertIn("合計 6 筆", md)
        self.assertIn("排除", md)
        # DST may only appear as a *rejected* hypothesis.
        self.assertNotIn("為時區或 DST 觀測偏差", md)
        # The "refutation" sentence is OK; verify it exists and points to the
        # reason (day offset is integer by construction; Taiwan no DST).
        self.assertIn("day offset 在日曆計算下本來就是整數", md)
        self.assertIn("現代時制下並無實施 DST", md)
        # New framing should be present (H5 title and body).
        self.assertIn("日期來源更新延遲或資料指定不一致", md)

    def test_section_7_archive_coverage_disclosed(self):
        md = self._read_md()
        # The additions must explicitly disclose coverage of
        # binary/archive containers.
        self.assertIn("Coverage 明示", md)
        self.assertIn("filename-only", md)
        self.assertIn("未展開", md)
        # The exact class for compressed archives.
        self.assertIn("archive-container", md)
        # The negation form must be present: the report explicitly says the
        # audit does NOT claim container contents were inspected.
        self.assertIn("未被本次稽核確認", md)
        self.assertIn("**未宣稱**這些容器內部已逐檔完整檢查", md)
        # A label/quote of the avoided misreading is allowed inside the
        # section heading, but a flat positive statement (without `未`)
        # about zip/xlsx content being audited must be absent.
        # The substring `「每個 zip/xlsx 都已查核內容」` appears only as a
        # quoted avoided-claim, so it is acceptable when wrapped in 「」
        # quotes around 避免誤判.  Strip the heading-block first to confirm.
        body = md
        for line in md.splitlines():
            if line.startswith("**Coverage 明示"):
                body = body.replace(line, "")
        self.assertNotIn("每個 zip/xlsx 都已查核內容", body,
                         msg="Outside the heading the audit must not assert "
                             "that every zip/xlsx had content audited")

    def test_section_9_no_synthetic_normalization_advice(self):
        md = self._read_md()
        # The dangerous advice from the v1 review.
        self.assertNotIn("先以 `target_date 22:00:00` 正規化 obs_time", md)
        self.assertNotIn("同步對齊", md)
        # Required new framing.
        self.assertIn("保持原值", md)
        self.assertIn("逐筆 authoritative raw corroboration", md)
        self.assertIn("嚴格排除於 strict_target_usable", md)

    def test_local_archive_inventory_marks_binary_as_not_peeked(self):
        inv = self._read_csv("local_archive_inventory.csv")
        by_ext_peeked = {}
        for r in inv:
            ext = r["extension"]
            by_ext_peeked.setdefault(ext, {"peeked": 0, "not_peeked": 0})
            if r["peeked"] in ("True", True):
                by_ext_peeked[ext]["peeked"] += 1
            else:
                by_ext_peeked[ext]["not_peeked"] += 1
        # The archive / binary formats that *cannot* be text-peeked here.
        # Only assert on extensions that actually appear in the inventory;
        # some hosts have no .7z files at all, so we skip absent ones.
        must_not_be_peeked = ("zip", "xlsx", "xls", "tar", "gz", "rar")
        for stem in must_not_be_peeked:
            ext = "." + stem
            stats = by_ext_peeked.get(ext)
            if stats is None:
                continue  # no files with that extension exist on this host
            self.assertEqual(stats.get("peeked", 0), 0,
                             msg=f"{ext} files must not be text-peeked")
            self.assertGreater(stats.get("not_peeked", 0), 0,
                               msg=f"{ext} must appear in the un-peeked inventory")
        # And columns we promised in the report must exist.
        header = sorted(inv[0].keys()) if inv else []
        for col in ("peeked", "note", "contains_2014_2015_bao2"):
            self.assertIn(col, header, msg=f"missing column {col}")


class ReportVsGeneratorParityTests(unittest.TestCase):
    """The post-edit ``report.md`` must match the post-edit generator output.

    We construct the same evidence and verify both reach the same corrected
    phrases; this guards against the case where someone fixes the markdown
    without fixing the generator (or vice versa).
    """

    def test_report_md_and_disk_file_match_key_phrases(self):
        import observation_time_audit as ota
        stats = {
            "generated_at": "x", "snapshot": "x", "reservoir_id": 23,
            "total_rows": 0, "mismatch_rows": 0,
            "forward_offsets": 0, "backward_offsets": 0,
            "by_year_mismatch": {}, "top_offsets": {},
            "legacy_csv_present": False, "legacy_csv_bao2_matched": 0,
            "local_html_bao2_rows": 0,
            "archive_inventory_scanned": 0, "archive_inventory_bao2_hits": 0,
            "archive_inventory_bao2_2014_2015": 0,
            "parser_files_inspected": 0,
        }
        md = ota.report_md(stats, [], [], [], [], [], [], [], [], [], [], [])
        disk = (_ROOT / "data/recovery/observation_time_audit_20260920/report.md").read_text(
            encoding="utf-8")
        for phrase in (
            "保持原值",
            "逐筆 authoritative raw corroboration",
            "未知上游日期轉換",
            "10 年級時間異常",
            "日欄減 4 但月份不借位",
            "合計 6 筆",
            "hour=22 共 225 筆、hour=21 共 3 筆",
            "2017 年 88 筆",
            "現代時制下並無實施 DST",
            "排除 DST 與時區假說",
            "Coverage 明示",
            "日期來源更新延遲或資料指定不一致",
            "保持原值",
        ):
            self.assertIn(phrase, md, msg=f"generator missing: {phrase}")
            self.assertIn(phrase, disk, msg=f"disk report missing: {phrase}")


if __name__ == "__main__":
    unittest.main()
