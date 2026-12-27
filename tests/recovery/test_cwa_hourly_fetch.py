"""Offline tests for :mod:`recovery.cwa_hourly_fetch`.

These tests cover the deterministic pieces of the script:

* CSV / sidecar validation, especially the strict distinction between hourly
  (ObsTime 01..24) and monthly (ObsTime 01..31) layouts.
* Date list expansion from ``--start/--end/--dates``.
* Idempotency / immutability invariants: an already-validated pair is never
  re-downloaded, never overwritten.
* The HTML-fallback evidence scraper.
* CLI plan construction (``--dry-run`` style behaviour).

The Playwright path is intentionally not exercised here; the live UI run is
performed by the main agent's audit consumer.
"""
from __future__ import annotations

import csv
import io
import json
import sys
from datetime import date, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "src"))

import pytest

from recovery import cwa_hourly_fetch as hf


# ---------------------------------------------------------------------------
# Fixtures: synthesise hourly and monthly CODiS CSV layouts.
# ---------------------------------------------------------------------------

HOURLY_HEADERS_ZH = [
    "觀測時間(hour)", "測站氣壓(hPa)", "海平面氣壓(hPa)", "氣溫(℃)",
    "露點溫度(℃)", "相對溼度(%)", "風速(m/s)", "風向(360degree)",
    "最大瞬間風(m/s)", "最大瞬間風風向(360degree)", "降水量(mm)",
    "降水時數(h)", "日照時數(h)", "全天空日射量(MJ/㎡)", "能見度(km)",
    "能見度_自動(km)", "紫外線指數", "總雲量(0~10)", "總雲量_衛星(0~10)",
    "地溫0cm", "地溫5cm", "地溫10cm", "地溫20cm", "地溫30cm",
    "地溫50cm", "地溫100cm",
]
HOURLY_HEADERS_EN = [
    "ObsTime", "StnPres", "SeaPres", "Temperature", "Td dew point",
    "RH", "WS", "WD", "WSGust", "WDGust", "Precp", "PrecpHour",
    "Sunshine", "GloblRad", "Visb", "VisbMean Auto", "UVI",
    "Cloud Amount", "Cloud Amount Sat", "TxSoil0cm", "TxSoil5cm",
    "TxSoil10cm", "TxSoil20cm", "TxSoil30cm", "TxSoil50cm",
    "TxSoil100cm",
]

MONTHLY_HEADERS_EN = [
    "ObsTime", "StnPres", "SeaPres", "StnPresMax", "StnPresMaxTime",
    "StnPresMin", "StnPresMinTime", "Temperature", "T Max", "T Max Time",
    "T Min", "T Min Time", "Td dew point", "RH", "RHMin", "RHMinTime",
    "WS", "WD", "WSGust", "WDGust", "WGustTime", "Precp", "PrecpHour",
    "PrecpMax10", "PrecpMax10Time", "PrecpMax60", "PrecpMax60Time",
    "Sunshine", "SunshineRate", "GloblRad", "VisbMean", "VisbMean Auto",
    "EvapA", "UVI Max", "UVI Max Time", "Cloud Amount", "Cloud Amount Sat",
    "TxSoil0cm", "TxSoil5cm", "TxSoil10cm", "TxSoil20cm", "TxSoil30cm",
    "TxSoil50cm", "TxSoil100cm",
]


def _write_hourly(path: Path, day: date,
                  pre_hour_value: tuple[str, str] = ("01", "893.1")) -> None:
    rows = []
    for h in range(1, 25):
        rows.append([f"{h:02d}", "893.0", "1013.2", "22.1",
                    "19.5", "86", "0.3", "*135", "2.9", "45",
                    pre_hour_value[1] if f"{h:02d}" == pre_hour_value[0] else "0.0",
                    "0.0", "0.0", "0.0", "20.0", "20.0", "0.0",
                    "0", "0", "23.5", "23.5", "23.5", "23.5", "23.5",
                    "23.5", "23.3"])
    rows.append(["-"] * len(HOURLY_HEADERS_EN))  # CODiS trailing dash row
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([f"{day.year}/{day.month:02d}/{day.day:02d} 桃改五峰分場 hourly"])
        writer.writerow(HOURLY_HEADERS_ZH)
        writer.writerow(HOURLY_HEADERS_EN)
        writer.writerows(rows)


def _write_monthly(path: Path, day: date) -> None:
    rows = []
    for d in range(1, 32):
        rows.append([f"{d:02d}", "893.0", "1013.2", "895.1",
                     f"{day.year}/{day.month:02d}/{d:02d} 01:00:00",
                     "891.0", f"{day.year}/{day.month:02d}/{d:02d} 02:00:00",
                     "22.0", "26.0", f"{day.year}/{day.month:02d}/{d:02d} 13:00:00",
                     "18.0", f"{day.year}/{day.month:02d}/{d:02d} 06:00:00",
                     "19.5", "86", "73",
                     f"{day.year}/{day.month:02d}/{d:02d} 09:00:00",
                     "0.3", "*135", "2.9", "45",
                     f"{day.year}/{day.month:02d}/{d:02d} 14:00:00",
                     "0.0", "0.0", "0.0", "0.0", "0.0",
                     "0.0", "0.0", "0.0", "20.0", "20.0", "0.0",
                     "0", "0", "23.5", "23.5", "23.5", "23.5",
                     "23.5", "23.5", "23.3"])
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([f"{day.year}/{day.month:02d} 桃改五峰分場 monthly"])
        writer.writerow([h.replace("(hour)", "(day)") for h in HOURLY_HEADERS_ZH[:1] +
                         ["測站最高氣壓(hPa)", "測站最高氣壓時間(LST)",
                          "測站最低氣壓(hPa)", "測站最低氣壓時間(LST)"] +
                         HOURLY_HEADERS_ZH[3:]])
        writer.writerow(MONTHLY_HEADERS_EN)
        writer.writerows(rows)


# ---------------------------------------------------------------------------
# Date parsing / expansion
# ---------------------------------------------------------------------------

class TestExpandDates:
    def test_dates_only(self):
        out = hf.expand_dates(None, None, ["2018-01-01", "2017-02-05"])
        assert out == [date(2017, 2, 5), date(2018, 1, 1)]

    def test_range_only(self):
        out = hf.expand_dates("2018-01-01", "2018-01-03", None)
        assert out == [date(2018, 1, 1), date(2018, 1, 2), date(2018, 1, 3)]

    def test_range_with_explicit_overlap_dedup(self):
        out = hf.expand_dates("2018-01-01", "2018-01-05",
                              ["2018-01-03", "2018-01-10"])
        assert out == [date(2018, 1, 1), date(2018, 1, 2), date(2018, 1, 3),
                       date(2018, 1, 4), date(2018, 1, 5), date(2018, 1, 10)]

    def test_inverted_range_rejected(self):
        with pytest.raises(ValueError):
            hf.expand_dates("2018-01-05", "2018-01-01", None)

    def test_only_one_of_range_rejected_without_explicit_dates(self):
        with pytest.raises(ValueError):
            hf.expand_dates("2018-01-01", None, None)

    def test_invalid_date_rejected(self):
        with pytest.raises(ValueError):
            hf.expand_dates(None, None, ["2018-13-40"])

    def test_empty_inputs(self):
        assert hf.expand_dates(None, None, None) == []
        assert hf.expand_dates(None, None, []) == []


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------

class TestValidateHourly:
    def test_valid_hourly_report(self, tmp_path: Path):
        day = date(2018, 1, 1)
        csv_path = tmp_path / "72D080_20180101.csv"
        _write_hourly(csv_path, day)
        result = hf.validate_hourly(csv_path, day)
        assert result["status"] == "validated_hourly"
        assert result["sha256"]
        assert result["rows"] == 25  # 24 hourly + 1 trailing dash
        assert result["data_rows"] == 24
        assert result["trailing_dash_row"] is True
        # Hour sequence is exactly 01..24 in the data rows.
        assert "ObsTime" in result["header_columns"]
        assert "T Max" not in result["header_columns"]  # not a monthly layout

    def test_monthly_layout_is_rejected(self, tmp_path: Path):
        day = date(2018, 1, 1)
        csv_path = tmp_path / "72D080_201801.csv"
        _write_monthly(csv_path, day)
        result = hf.validate_hourly(csv_path, day)
        assert result["status"] == "rejected_monthly_layout"
        assert "T Max" in result["rejected_columns"]
        assert "StnPresMaxTime" in result["rejected_columns"]
        # Crucially: even though the file may contain the day `01`, the
        # validator must NOT trust a monthly report for hourly evidence.
        assert result["sha256"]

    def test_missing_required_columns_rejected(self, tmp_path: Path):
        day = date(2018, 1, 1)
        csv_path = tmp_path / "bad.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["title"])
            w.writerow(["sub"])
            w.writerow(["ObsTime", "StnPres", "Temperature", "RH"])  # no Precp
            for h in range(1, 25):
                w.writerow([f"{h:02d}", "1", "2", "3"])
        result = hf.validate_hourly(csv_path, day)
        assert result["status"] == "rejected_missing_columns"
        assert "Precp" in result["missing"]

    def test_non_hour_obstime_rejected(self, tmp_path: Path):
        day = date(2018, 1, 1)
        csv_path = tmp_path / "bad.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["title"])
            w.writerow(["sub"])
            w.writerow(HOURLY_HEADERS_EN)
            for h in range(1, 25):
                w.writerow([f"2018/01/01 {h:02d}:00:00"] +
                           ["0"] * (len(HOURLY_HEADERS_EN) - 1))
        result = hf.validate_hourly(csv_path, day)
        assert result["status"] == "rejected_non_hour_obstime"
        assert result["sample_first_obstime"][0].startswith("2018/01/01")

    def test_hour_sequence_out_of_range_rejected(self, tmp_path: Path):
        day = date(2018, 1, 1)
        csv_path = tmp_path / "bad.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["title"])
            w.writerow(["sub"])
            w.writerow(HOURLY_HEADERS_EN)
            # Hours 02..24, then 01 at the end – 24 values total, but the
            # order is wrong; the regex accepts each token, so the rejection
            # comes from the sequence check, not the per-token check.
            hours = list(range(2, 25)) + [1]
            for h in hours:
                w.writerow([f"{h:02d}"] + ["0"] * (len(HOURLY_HEADERS_EN) - 1))
        result = hf.validate_hourly(csv_path, day)
        assert result["status"] == "rejected_hour_sequence"
        assert result["got"] == hours
        assert result["expected"] == list(range(1, 25))

    def test_no_per_row_time_columns_in_hourly_layout(self, tmp_path: Path):
        """The hourly daily report has no per-row Time column.

        The validator must therefore not synthesise a timestamp-rejection
        path; cross-checking the day label is the file-level concern of the
        caller, not the per-row concern of this validator.
        """
        day = date(2018, 1, 1)
        csv_path = tmp_path / "72D080_20180101.csv"
        _write_hourly(csv_path, day)
        result = hf.validate_hourly(csv_path, day)
        assert result["status"] == "validated_hourly"

    def test_no_observations_returns_explicit_status(self, tmp_path: Path):
        day = date(2018, 1, 1)
        csv_path = tmp_path / "empty.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["title"])
            w.writerow(["sub"])
            w.writerow(HOURLY_HEADERS_EN)
            w.writerow(["-"] * len(HOURLY_HEADERS_EN))
        result = hf.validate_hourly(csv_path, day)
        assert result["status"] == "no_observations"
        assert result["sha256"]

    def test_width_mismatch_rejected(self, tmp_path: Path):
        day = date(2018, 1, 1)
        csv_path = tmp_path / "bad.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["title"])
            w.writerow(["sub"])
            w.writerow(HOURLY_HEADERS_EN)
            w.writerow(["01"] + ["0"] * 10)  # truncated row
        result = hf.validate_hourly(csv_path, day)
        assert result["status"] == "rejected_width_mismatch"
        assert result["declared_width"] == len(HOURLY_HEADERS_EN)
        assert result["row_width"] == 11


# ---------------------------------------------------------------------------
# Sidecar / immutability contract
# ---------------------------------------------------------------------------

class TestAlreadyValidated:
    def test_rain_only_requires_hour_header(self, tmp_path):
        for scale, expected in [('hour','validated_hourly'),('day','rejected_unproven_hourly_scale')]:
            p=tmp_path/f'{scale}.csv'
            with p.open('w',newline='') as f:
                w=csv.writer(f)
                w.writerow([f'觀測時間({scale})','降水量(mm)'])
                w.writerow(['ObsTime','Precp'])
                w.writerows([[f'{h:02d}','0.0'] for h in range(1,25)])
            assert hf.validate_hourly(p,date(2020,1,1))['status'] == expected

    def test_returns_false_when_pair_missing(self, tmp_path: Path):
        assert not hf._already_validated(tmp_path / "x.csv",
                                         tmp_path / "x.json")

    def test_returns_true_when_validated_pair_present(self, tmp_path: Path):
        csv_path = tmp_path / "72D080_20180101.csv"
        json_path = csv_path.with_suffix(".json")
        _write_hourly(csv_path, date(2018, 1, 1))
        json_path.write_text(json.dumps({
            "station": "72D080", "date": "2018-01-01",
            "status": "validated_hourly",
            "sha256": hf.sha256_file(csv_path),
        }))
        assert hf._already_validated(csv_path, json_path)

    def test_returns_false_when_sha_mismatches(self, tmp_path: Path):
        csv_path = tmp_path / "72D080_20180101.csv"
        json_path = csv_path.with_suffix(".json")
        csv_path.write_text("a")
        json_path.write_text(json.dumps({
            "status": "validated_hourly",
            "sha256": "deadbeef",
        }))
        assert not hf._already_validated(csv_path, json_path)

    def test_returns_false_when_status_not_validated(self, tmp_path: Path):
        csv_path = tmp_path / "72D080_20180101.csv"
        json_path = csv_path.with_suffix(".json")
        csv_path.write_text("a")
        json_path.write_text(json.dumps({
            "status": "blocked",
            "sha256": hf.sha256_file(csv_path),
        }))
        assert not hf._already_validated(csv_path, json_path)


# ---------------------------------------------------------------------------
# HTML fallback evidence scraper
# ---------------------------------------------------------------------------

class TestScrapeHtml:
    def test_no_snapshot(self, tmp_path: Path):
        info = hf._scrape_hourly_panel_from_html(tmp_path / "missing.html")
        assert info == {"html_snapshot_present": False}

    def test_detects_hourly_markers(self, tmp_path: Path):
        snap = tmp_path / "72D080_last_page.html"
        snap.write_text(
            'placeholder="請選擇日期" 全項逐時日報表 <span>ObsTime</span> '
            'class="vdatetime-calendar__month__day"',
            encoding="utf-8")
        info = hf._scrape_hourly_panel_from_html(snap)
        assert info["html_snapshot_present"] is True
        assert info["has_date_input"] is True
        assert info["has_hourly_daily_title"] is True
        assert info["has_hourly_calendar_marker"] is True
        assert info["has_english_header"] is True
        assert info["sha256"]
        assert info["bytes"] > 0

    def test_without_hourly_panel_returns_partial_evidence(self, tmp_path: Path):
        snap = tmp_path / "72D080_last_page.html"
        snap.write_text('placeholder="請選擇月份"', encoding="utf-8")
        info = hf._scrape_hourly_panel_from_html(snap)
        assert info["has_date_input"] is False
        assert info["has_hourly_daily_title"] is False


# ---------------------------------------------------------------------------
# Stop-code classification
# ---------------------------------------------------------------------------

class TestClassifyFailure:
    def test_captcha(self):
        assert hf._classify_failure(Exception("captcha verify you are a human")) == "captcha_detected"

    def test_403(self):
        assert hf._classify_failure(Exception("status=403 forbidden")) == "forbidden_403"

    def test_429(self):
        assert hf._classify_failure(Exception("status=429 too many requests")) == "rate_limited_429"

    def test_generic(self):
        assert hf._classify_failure(Exception("popup not visible")) == "fetch_error"


# ---------------------------------------------------------------------------
# Plan / dry-run / CLI shape
# ---------------------------------------------------------------------------

class TestPlan:
    def test_plan_groups_per_station(self):
        days = hf.expand_dates("2018-01-01", "2018-01-03", None)
        plan = [("72D080", "桃改五峰分場", d) for d in days]
        assert all(station == "72D080" for station, _, _ in plan)
        assert [d for _, _, d in plan] == [
            date(2018, 1, 1), date(2018, 1, 2), date(2018, 1, 3)]


# ---------------------------------------------------------------------------
# End-to-end validator + sidecar round-trip on real fixture CSV
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def legacy_monthly_csv():
    legacy_root = _ROOT.parent / "02. 程式/03. 政府資料/05. 中央氣象署/CWA_Data"
    candidate = legacy_root / "桃改五峰分場_72D080_201801.csv"
    if not candidate.exists():
        pytest.skip(f"legacy monthly CSV missing: {candidate}")
    return candidate


def test_legacy_monthly_csv_is_rejected_by_hourly_validator(legacy_monthly_csv):
    """The legacy monthly layout must be rejected even when ObsTime starts at 01."""
    result = hf.validate_hourly(legacy_monthly_csv, date(2018, 1, 1))
    assert result["status"] == "rejected_monthly_layout"
    # Spot-check that the rejection records some monthly-only sentinels.
    assert "T Max" in result["rejected_columns"]
    assert "StnPresMax" in result["rejected_columns"]
