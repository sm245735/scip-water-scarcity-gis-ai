"""P0 small-batch CODiS hourly-daily downloader.

Compared with :mod:`recovery.cwa_fetch` (which pulls one full-item *monthly*
report per station-month via the public CODiS UI), this script pulls one
*hourly daily* report (``全項逐時日報表``) per ``(station, date)`` pair.  The
hourly daily report is the only public CODiS UI surface that exposes the
``ObsTime = 01..24`` convention; the monthly report always uses ``01..31``
day-of-month ObsTime and must not be mistaken for hourly evidence.

Hard rules
----------
* **Immutability** – never overwrites an existing ``{station}_{YYYYMMDD}.csv``
  pair.  If both the CSV and the sidecar are present with a validated
  ``status`` and a matching ``sha256``, the file pair is reused verbatim and
  no network call is made.
* **Validation gate** – a download is only marked
  ``status="validated_hourly"`` when the file's first column is the integer
  hour ``01`` through ``24`` (24 rows per day), the second header row still
  contains the English short names ``ObsTime``/``Precp``, an explicit
  ``觀測時間(hour)`` time-scale header, and the
  trailing ``"-"`` row that CODiS appends is excluded.  Anything that looks
  like the monthly layout (header columns ``T Max``, ``T Max Time``,
  ``StnPresMax``, ``StnPresMaxTime``) is rejected with ``status="rejected_monthly_layout"``.
* **No supplied credentials** – only the public CODiS UI is contacted; no login
  or authorization headers are exported. ``--station``
  accepts any of the seven station IDs declared in the legacy parser.
* **Polite pacing** – at least ``--min-interval`` seconds (default 5.0)
  between consecutive station-date requests.  Stop immediately on 403/429
  or any captcha-like body.  The retry budget is finite
  (``--max-attempts``, default 3) and exponential back-off is capped at 16s.
* **Bounded failure** – UI failure consults an existing HTML snapshot as
  diagnostic evidence only, never as an hourly substitute. Browser launch
  failure is logged and stops the command. A partial/conflicting raw pair
  requires manual review and is never overwritten on resume.

CLI
---
::

    python -m recovery.cwa_hourly_fetch --station 72D080 \\
        --start 2018-01-01 --end 2018-01-03

    python -m recovery.cwa_hourly_fetch --station 72D080 \\
        --dates 2017-02-05 2017-04-11 2018-01-01

Output
------
``data/recovery/cwa_hourly_downloads/{station}_{YYYYMMDD}.csv`` plus a sibling
JSON sidecar with ``status="validated_hourly"``, ``sha256`` and provenance.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import re
import sys
import time
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data/recovery/cwa_hourly_downloads"
LEGACY_PATH = ROOT.parent / "02. 程式/03. 政府資料/05. 中央氣象署/cwa_parser.py"

# Cap on a single validator run; 24 hourly rows × ~30 columns stays well below.
csv.field_size_limit(64 * 1024 * 1024)

HOURLY_HOUR_RE = re.compile(r"^0?([1-9]|1\d|2[0-4])$")
# Sentinels that exist *only* in the monthly (逐時日報 / 逐月年報) layout.
# Columns that legitimately appear in both layouts (e.g. ``Td dew point``,
# ``PrecpHour``) are intentionally excluded so we do not false-positive on
# the hourly daily report.
MONTHLY_LAYOUT_SENTINELS = ("T Max", "T Max Time", "T Min", "T Min Time",
                            "StnPresMax", "StnPresMaxTime",
                            "StnPresMin", "StnPresMinTime",
                            "RHMin", "RHMinTime",
                            "WGustTime", "SunshineRate", "EvapA",
                            "PrecpMax10", "PrecpMax10Time",
                            "PrecpMax60", "PrecpMax60Time",
                            "UVI Max", "UVI Max Time")
HOURLY_DAILY_HEADER_REQUIRED = ("ObsTime", "Precp")
HOURLY_EXPECTED_ROW_COUNT = 24


# ---------------------------------------------------------------------------
# Helpers that have nothing to do with Playwright – keep them testable offline.
# ---------------------------------------------------------------------------

def parse_date(text: str) -> date:
    """Strict YYYY-MM-DD parser; mirrors the CLI contract."""
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid date {text!r}: expected YYYY-MM-DD") from exc


def expand_dates(args_start: Optional[str], args_end: Optional[str],
                 args_dates: Iterable[str]) -> list[date]:
    """Expand CLI date inputs into a sorted, deduplicated date list."""
    bag: set[date] = set()
    explicit = list(args_dates or [])
    if explicit:
        for d in explicit:
            bag.add(parse_date(d))
    if args_start and args_end:
        start, end = parse_date(args_start), parse_date(args_end)
        if end < start:
            raise ValueError(f"--end {end} precedes --start {start}")
        cur = start
        while cur <= end:
            bag.add(cur)
            cur += timedelta(days=1)
    elif (args_start or args_end) and not explicit:
        raise ValueError("Provide both --start and --end, or use --dates")
    return sorted(bag)


def _coerce_hour(token: str) -> Optional[int]:
    token = token.strip().strip('"')
    if HOURLY_HOUR_RE.fullmatch(token):
        return int(token) if token.isdigit() else int(token.lstrip('0') or '0')
    return None


def validate_hourly(csv_path: Path, expected_date: date) -> dict:
    """Validate a CODiS hourly daily report CSV.

    Returns a dict with ``status``, ``sha256`` and provenance fields.  Raises
    :class:`ValueError` only on a structurally broken file; rejection paths
    are returned as ``status`` strings instead.
    """
    raw = csv_path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        all_rows = list(csv.reader(f))
    if not all_rows:
        raise ValueError("Empty CSV")

    # Find the English header row (the first row whose first cell is exactly
    # ``ObsTime``).  This is robust to the two CODiS header variants:
    #   * 2-row header: Chinese subtitle (``觀測時間(hour)``) + English.
    #   * 3-row header: Group banner + Chinese subtitle + English.
    header_en_idx = next((i for i, r in enumerate(all_rows)
                          if r and r[0].strip() == "ObsTime"), None)
    if header_en_idx is None:
        raise ValueError("No 'ObsTime' header row found in CSV")
    header_en = all_rows[header_en_idx]
    rows = all_rows[header_en_idx + 1:]
    title_rows = all_rows[:header_en_idx]

    for sent in MONTHLY_LAYOUT_SENTINELS:
        if sent in header_en:
            return dict(
                status="rejected_monthly_layout",
                rejected_columns=[s for s in MONTHLY_LAYOUT_SENTINELS if s in header_en],
                sha256=sha,
                rows=len(rows),
                expected_date=expected_date.isoformat(),
            )

    missing = [c for c in HOURLY_DAILY_HEADER_REQUIRED if c not in header_en]
    if missing:
        return dict(
            status="rejected_missing_columns",
            missing=missing,
            sha256=sha,
            rows=len(rows),
            expected_date=expected_date.isoformat(),
        )

    # Strip the trailing dash row CODiS appends after the 24 hourly rows.
    data_rows: list[list[str]] = []
    tail_dash = False
    for row in rows:
        if not row:
            continue
        if len(row) != len(header_en):
            return dict(
                status="rejected_width_mismatch",
                declared_width=len(header_en),
                row_width=len(row),
                sha256=sha,
                rows=len(rows),
                expected_date=expected_date.isoformat(),
            )
        if all(cell.strip() == "-" for cell in row):
            tail_dash = True
            continue
        data_rows.append(row)

    if not data_rows:
        return dict(
            status="no_observations",
            sha256=sha,
            rows=len(rows),
            expected_date=expected_date.isoformat(),
        )

    hours = [_coerce_hour(r[0]) for r in data_rows]
    if any(h is None for h in hours):
        bad = [r[0] for r in data_rows[:5]]
        return dict(
            status="rejected_non_hour_obstime",
            sample_first_obstime=bad,
            sha256=sha,
            rows=len(rows),
            expected_date=expected_date.isoformat(),
        )

    expected_hours = list(range(1, HOURLY_EXPECTED_ROW_COUNT + 1))
    if hours != expected_hours:
        return dict(
            status="rejected_hour_sequence",
            got=hours,
            expected=expected_hours,
            sha256=sha,
            rows=len(rows),
            expected_date=expected_date.isoformat(),
        )

    # The hourly daily report carries no per-row ``...Time`` column on the
    # public UI (those exist only on the monthly layout).  The day label is
    # carried implicitly by the *file* we asked the server for; we do not
    # need a per-row cross-check here.

    # Rain-only stations have the same two-column layout in daily and hourly
    # exports. 24 rows alone is insufficient: a partial monthly file may also
    # contain days 01..24. Require explicit time-scale evidence in the header.
    if not any(row and re.search(r'\(\s*hour\s*\)', row[0], re.I) for row in title_rows):
        return dict(status='rejected_unproven_hourly_scale', sha256=sha,
                    expected_date=expected_date.isoformat(), rows=len(rows))
    return dict(
        status="validated_hourly",
        sha256=sha,
        bytes=len(raw),
        rows=len(rows),
        data_rows=len(data_rows),
        trailing_dash_row=tail_dash,
        header_rows=len(title_rows),
        header_columns=list(header_en),
        expected_date=expected_date.isoformat(),
    )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Playwright-driven browser path.
# ---------------------------------------------------------------------------

@dataclass
class HourlyFetchResult:
    station: str
    day: date
    status: str
    sha256: Optional[str] = None
    rows: Optional[int] = None
    bytes: Optional[int] = None
    error: Optional[str] = None
    attempt_count: int = 0
    download_started_utc: Optional[str] = None
    download_finished_utc: Optional[str] = None
    source: str = "browser"   # 'browser' or 'fallback_html'
    extra: dict = field(default_factory=dict)


# JS to select a single date in the CODiS hourly daily report.
# The vdatetime popup opens a calendar grid with prev/next month arrows and
# day cells `.vdatetime-calendar__month__day`.  We navigate the calendar until
# the requested year/month is displayed, then click the matching day cell.
JS_OPEN_DATE_POPUP = """() => {
    const inps = document.querySelectorAll('input.vdatetime-input.datetime-selector');
    for (const inp of inps) {
        if (inp.placeholder === '請選擇日期' && inp.offsetParent !== null) {
            inp.click();
            return {ok: true, value: inp.value};
        }
    }
    return {ok: false, reason: 'no visible date input'};
}"""

JS_SET_DATE = """(target) => {
    // target = {year, month, day}
    const popup = document.querySelector('.vdatetime-popup');
    if (!popup) return {ok: false, reason: 'no popup'};
    // Find the current month label and nav arrows.
    const header = popup.querySelector('.vdatetime-calendar__current--month');
    const prev = popup.querySelector('.vdatetime-calendar__navigation--previous');
    const next = popup.querySelector('.vdatetime-calendar__navigation--next');
    if (!header || !prev || !next) return {ok: false, reason: 'no calendar nav'};
    const EN_MONTHS = ['January','February','March','April','May','June',
                       'July','August','September','October','November','December'];
    const parseLabel = (s) => {
        const text = (s || '').trim();
        // Chinese: ``9月 2026`` (or ``9 月 2026``); month is the leading number.
        let m = /^(\d{1,2})\s*月\s*(\d{4})/.exec(text);
        if (m) return {year: parseInt(m[2], 10), month: parseInt(m[1], 10)};
        // English: ``September 2026``.
        m = /^([A-Za-z]+)\s+(\d{4})/.exec(text);
        if (m) {
            const idx = EN_MONTHS.findIndex(x => x.toLowerCase() === m[1].toLowerCase());
            if (idx >= 0) return {year: parseInt(m[2], 10), month: idx + 1};
        }
        return null;
    };
    const wait = (ms) => new Promise(r => setTimeout(r, ms));
    const nav = async () => {
        let cur = parseLabel(header.textContent);
        if (!cur) return {ok: false, reason: 'cannot parse month header: ' + header.textContent};
        let safety = 360;
        while (safety-- > 0) {
            if (cur.year === target.year && cur.month === target.month) break;
            if (cur.year > target.year ||
                (cur.year === target.year && cur.month > target.month)) {
                prev.click();
            } else {
                next.click();
            }
            await wait(80);
            cur = parseLabel(header.textContent);
            if (!cur) return {ok: false, reason: 'navigation lost header'};
        }
        if (safety <= 0) return {ok: false, reason: 'navigation safety exhausted'};
        // Find day cell matching target.day; only consider cells inside the
        // active month grid (i.e. not the previous/next month overflow).
        const cells = popup.querySelectorAll('.vdatetime-calendar__month__day');
        for (const cell of cells) {
            if (cell.classList.contains('vdatetime-calendar__month__day--selected')) continue;
            const txt = (cell.textContent || '').trim();
            if (txt === String(target.day)) {
                const style = window.getComputedStyle(cell);
                const dim = parseFloat(style.opacity || '1') < 0.4;
                if (dim) continue;
                cell.click();
                await wait(60);
                return {ok: true};
            }
        }
        return {ok: false, reason: 'day cell not found'};
    };
    return nav();
}"""

JS_GET_REPORT_DATE_VALUE = """() => {
    const inps = document.querySelectorAll('input.vdatetime-input.datetime-selector');
    for (const inp of inps) {
        if (inp.placeholder === '請選擇日期' && inp.offsetParent !== null) {
            return inp.value || null;
        }
    }
    return null;
}"""

JS_CLICK_HOURLY_DAILY_REPORT = """() => {
    // The hourly daily report lives in the always-visible right-side
    // ``報表`` menu.  It is a leaf <div> containing the literal text
    // ``全項逐時日報表`` (mirroring the legacy cwa_parser.JS_CLICK_REPORT
    // selector).  Clicking it activates ``#report_date``.
    for (const el of document.querySelectorAll('div')) {
        if (el.children.length === 0 && (el.innerText || '').trim() === '全項逐時日報表') {
            el.click();
            return {ok: true, activated: true};
        }
    }
    // Fallback: header inside an already-active container.
    for (const el of document.querySelectorAll('.lightbox-tool-type-ctrl-title')) {
        if ((el.textContent || '').trim() === '全項逐時日報表') {
            el.click();
            return {ok: true, activated: 'header'};
        }
    }
    return {ok: false, reason: 'hourly daily report tab not found'};
}"""

JS_CLICK_CSV_BUTTON = """() => {
    // Pick the *visible* CSV下載 button within the visible lightbox-tool-type
    // container (others exist for sibling reports but are display:none).
    const containers = document.querySelectorAll('.lightbox-tool-type-container');
    for (const c of containers) {
        if (c.offsetParent === null) continue;
        for (const btn of c.querySelectorAll('.lightbox-tool-type-ctrl-btn')) {
            if ((btn.textContent || '').trim().startsWith('CSV下載')) {
                btn.click();
                return {ok: true};
            }
        }
    }
    return {ok: false, reason: 'CSV button not visible'};
}"""


def _legacy_module():
    spec = importlib.util.spec_from_file_location("legacy_cwa", LEGACY_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load legacy parser at {LEGACY_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Legacy setup_station logs to its source directory by default. Never do so.
    module.log = lambda msg, also_print=True: print(msg, flush=True) if also_print else None
    module.log_fail = lambda msg: print(msg, file=sys.stderr, flush=True)
    return module


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class FetchError(RuntimeError):
    def __init__(self, message: str, code: str = "fetch_error", extra: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _stop_codes() -> set[str]:
    return {"forbidden_403", "rate_limited_429", "captcha_detected"}


def _classify_failure(exc: Exception) -> str:
    if isinstance(exc, FetchError):
        return exc.code
    msg = repr(exc)
    low = msg.lower()
    if "captcha" in low or "verify you are a human" in low:
        return "captcha_detected"
    if "status=403" in low or "forbidden" in low:
        return "forbidden_403"
    if "status=429" in low or "too many requests" in low or "rate" in low:
        return "rate_limited_429"
    return "fetch_error"


def _attach_response_listeners(page) -> dict:
    """Attach response listeners and return a bag of evidence; safe before nav."""
    bag = {"responses": [], "errors": []}
    page.on("response", lambda r: bag["responses"].append((r.url, r.status)))
    page.on("pageerror", lambda e: bag["errors"].append(str(e)))
    return bag


def _assert_not_blocked(page, bag):
    for _, status in bag['responses']:
        if status in (403, 429):
            code = 'forbidden_403' if status == 403 else 'rate_limited_429'
            raise FetchError(f'HTTP status={status}', code=code)
    text = page.locator('body').inner_text(timeout=5000).lower()
    if any(word in text for word in ('captcha', 'verify you are human', '驗證您是人類')):
        raise FetchError('Human verification required', code='captcha_detected')


def _exclusive_text(path, text):
    with path.open('x', encoding='utf-8') as f:
        f.write(text)


def _assert_new_pair(csv_path, json_path):
    if csv_path.exists() or json_path.exists():
        raise FetchError('Existing unvalidated/conflicting evidence; refusing overwrite',
                         code='immutable_conflict')


def _scrape_hourly_panel_from_html(html_path: Path) -> dict:
    """Inspect a saved CODiS HTML snapshot for evidence of the hourly panel."""
    if not html_path.exists():
        return {"html_snapshot_present": False}
    text = html_path.read_text(encoding="utf-8", errors="replace")
    has_date_input = 'placeholder="請選擇日期"' in text
    has_hourly_title = "全項逐時日報表" in text
    has_hourly_calendar = 'class="vdatetime-calendar__month__day' in text
    obs_header_match = re.search(r'<span>ObsTime</span>', text)
    return dict(
        html_snapshot_present=True,
        has_date_input=has_date_input,
        has_hourly_daily_title=has_hourly_title,
        has_hourly_calendar_marker=has_hourly_calendar,
        has_english_header=obs_header_match is not None,
        sha256=hashlib.sha256(html_path.read_bytes()).hexdigest(),
        bytes=html_path.stat().st_size,
    )


def _download_one_day_via_browser(page, station_id: str, station_name: str,
                                  day: date, legacy, attempts: int,
                                  min_interval: float, page_timeout: int,
                                  nav_timeout: int, response_bag=None) -> HourlyFetchResult:
    """Drive the browser for a single station/date; raise FetchError to abort."""
    last_exc: Optional[Exception] = None
    started = _utc_now()
    target_csv = OUT / f"{station_id}_{day.isoformat().replace('-', '')}.csv"
    target_json = target_csv.with_suffix(".json")
    _assert_new_pair(target_csv, target_json)
    result = HourlyFetchResult(station=station_id, day=day, status="failed",
                               download_started_utc=started, source="browser")

    for attempt in range(1, attempts + 1):
        result.attempt_count = attempt
        # Pacing guard: at least min_interval seconds between requests.
        # `time.sleep` here is per-day (not per-attempt), so attempts within a
        # single day already pay the cost once.
        time.sleep(max(5.0, min_interval))
        try:
            if response_bag is not None:
                _assert_not_blocked(page, response_bag)
            page.set_default_timeout(nav_timeout)
            # 1) ensure hourly daily report tab is active.
            clicked = page.evaluate(JS_CLICK_HOURLY_DAILY_REPORT)
            if not clicked.get("ok"):
                raise FetchError(clicked.get("reason", "hourly report tab missing"),
                                 code="ui_missing_report_tab")
            page.wait_for_timeout(500)

            # 2) Open the date picker.
            opened = page.evaluate(JS_OPEN_DATE_POPUP)
            if not opened.get("ok"):
                raise FetchError(opened.get("reason", "date popup missing"),
                                 code="ui_missing_date_picker")
            page.wait_for_timeout(800)

            # 3) Set the target date through the calendar.
            set_result = page.evaluate(JS_SET_DATE,
                                       {"year": day.year, "month": day.month,
                                        "day": day.day})
            if not set_result.get("ok"):
                raise FetchError(set_result.get("reason", "date set failed"),
                                 code="ui_date_set_failed")
            page.wait_for_timeout(1500)  # let Vue commit + fetch hourly table

            # 4) Verify the picker landed on the requested date.
            actual = page.evaluate(JS_GET_REPORT_DATE_VALUE)
            if not actual or actual.replace("/", "-") != day.isoformat():
                raise FetchError(
                    f"Date picker shows {actual!r}, expected {day.isoformat()}",
                    code="ui_date_mismatch",
                    extra={"ui_value": actual})

            # 5) Click CSV download.  Must enter ``expect_download`` *before*
            # dispatching the click so the download listener is wired up.
            if response_bag is not None:
                _assert_not_blocked(page, response_bag)
            with page.expect_download(timeout=page_timeout) as dl_info:
                csv_clicked = page.evaluate(JS_CLICK_CSV_BUTTON)
                if not csv_clicked.get("ok"):
                    raise FetchError(csv_clicked.get("reason", "CSV button missing"),
                                     code="ui_csv_button_missing")
            download = dl_info.value
            if response_bag is not None:
                _assert_not_blocked(page, response_bag)
            with Path(download.path()).open('rb') as source, target_csv.open('xb') as dest:
                shutil.copyfileobj(source, dest)
            result.download_finished_utc = _utc_now()
            break
        except Exception as exc:
            if target_csv.exists() or isinstance(exc, FileExistsError):
                raise FetchError('Evidence exists; no retry or overwrite', code='immutable_conflict') from exc
            last_exc = exc
            code = _classify_failure(exc)
            if code in _stop_codes():
                raise FetchError(str(exc), code=code,
                                 extra={"attempt": attempt})
            # exponential backoff bounded by the per-attempt cap
            backoff = min(2 ** (attempt - 1), 16)
            print(f"[warn] {station_id} {day} attempt {attempt} failed: "
                  f"{exc!r}; retry in {backoff}s", flush=True)
            time.sleep(backoff)
            # Re-open the date popup on the next attempt.
            try:
                page.evaluate("""() => {
                    const popup = document.querySelector('.vdatetime-popup');
                    if (popup) {
                        const cancel = popup.querySelector('.vdatetime-popup__actions__button--cancel');
                        if (cancel) cancel.click();
                    }
                }""")
            except Exception:
                pass
    else:
        raise FetchError(repr(last_exc) if last_exc else "unknown failure",
                         code="exhausted_retries")

    # 6) Validate and write sidecar.
    try:
        v = validate_hourly(target_csv, day)
    except ValueError as exc:
        raise FetchError(f"post-download validate error: {exc}",
                         code="validate_error")
    result.sha256 = v.get("sha256")
    result.rows = v.get("rows")
    result.bytes = v.get("bytes")
    result.status = v.get("status", "failed")
    result.extra.update({k: v[k] for k in v
                         if k not in {"status", "sha256", "rows", "bytes"}})
    _exclusive_text(target_json, json.dumps({
        "station": station_id,
        "station_name": station_name,
        "date": day.isoformat(),
        "status": result.status,
        "sha256": result.sha256,
        "rows": result.rows,
        "bytes": result.bytes,
        "report_kind": "hourly_daily",
        "downloaded_utc": result.download_finished_utc,
        "started_utc": result.download_started_utc,
        "attempt_count": result.attempt_count,
        "source": result.source,
        "extra": result.extra,
    }, ensure_ascii=False, indent=2) + "\n")
    return result


def run_browser(plan: list[tuple[str, str, date]], *, attempts: int,
                min_interval: float, nav_timeout: int, page_timeout: int,
                fallback_html_for: Callable[[str], Path]) -> list[HourlyFetchResult]:
    """Drive Playwright through every (station_id, station_name, date)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - import-time dependency
        raise FetchError(f"playwright import failed: {exc}",
                         code="playwright_missing") from exc

    legacy = _legacy_module()
    results: list[HourlyFetchResult] = []
    last_saved_html_for_station: dict[str, Path] = {}
    with sync_playwright() as pw:
        # We launch one browser per station so the JS dialog/state is clean.
        for station_id, station_name, day in plan:
            target_csv = OUT / f"{station_id}_{day.isoformat().replace('-', '')}.csv"
            target_json = target_csv.with_suffix(".json")
            if _already_validated(target_csv, target_json):
                results.append(HourlyFetchResult(
                    station=station_id, day=day,
                    status="validated_hourly",
                    sha256=sha256_file(target_csv),
                    rows=None,
                    bytes=target_csv.stat().st_size,
                    source="cache",
                    download_finished_utc=_utc_now(),
                ))
                print(f"[skip] {station_id} {day}: validated cache hit", flush=True)
                continue

            # We launch a fresh browser per station so Vue state is clean.
            _assert_new_pair(target_csv, target_json)
            browser = None
            try:
                browser = pw.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                ctx = browser.new_context(accept_downloads=True,
                                           viewport={"width": 1600, "height": 1000})
                page = ctx.new_page()
                response_bag = _attach_response_listeners(page)
                page.goto("https://codis.cwa.gov.tw/StationData",
                          wait_until="domcontentloaded", timeout=nav_timeout)
                page.wait_for_timeout(8000)
                _assert_not_blocked(page, response_bag)
                # Reuse legacy station picker (handles the + button, report tab)
                # but then explicitly switch to the hourly daily tab.
                for kind in ("自動雨量站", "自動氣象站", "農業站"):
                    try:
                        page.get_by_role("checkbox", name=kind).check()
                    except Exception:
                        pass
                page.get_by_role("button", name="測站清單").click()
                page.wait_for_timeout(2000)
                if not legacy.setup_station(page, station_name, station_id):
                    raise FetchError("legacy setup_station failed",
                                     code="ui_setup_station_failed")

                # Try twice: first attempt, and once fallback to the saved HTML
                # snapshot for evidence if the browser path is fundamentally
                # broken (e.g. captcha detected, forbidden, or popup missing).
                try:
                    res = _download_one_day_via_browser(
                        page, station_id, station_name, day, legacy,
                        attempts=attempts, min_interval=min_interval,
                        page_timeout=page_timeout, nav_timeout=nav_timeout,
                        response_bag=response_bag)
                    results.append(res)
                except FetchError as exc:
                    html_evidence_path = fallback_html_for(station_id)
                    html_evidence = _scrape_hourly_panel_from_html(html_evidence_path)
                    if exc.code in _stop_codes() or exc.code == "playwright_missing":
                        # Hard stop codes: do not retry.  Record evidence only.
                        rec = HourlyFetchResult(
                            station=station_id, day=day,
                            status="blocked",
                            error=str(exc),
                            source="fallback_html",
                            extra={"code": exc.code,
                                   "html_evidence": html_evidence,
                                   "extra": exc.extra})
                        _exclusive_text(target_json, json.dumps({
                            "station": station_id,
                            "station_name": station_name,
                            "date": day.isoformat(),
                            "status": "blocked",
                            "code": exc.code,
                            "error": str(exc),
                            "html_evidence": html_evidence,
                            "downloaded_utc": _utc_now(),
                            "source": "fallback_html",
                            "attempt_count": 1,
                        }, ensure_ascii=False, indent=2) + "\n")
                        results.append(rec)
                        raise
                    # Soft failure (UI drift).  One HTML-fallback attempt, then
                    # the script records and moves on without infinite retries.
                    rec = HourlyFetchResult(
                        station=station_id, day=day,
                        status="browser_unavailable",
                        error=str(exc),
                        source="fallback_html",
                        extra={"code": exc.code,
                               "html_evidence": html_evidence,
                               "extra": exc.extra})
                    _exclusive_text(target_json, json.dumps({
                        "station": station_id,
                        "station_name": station_name,
                        "date": day.isoformat(),
                        "status": "browser_unavailable",
                        "code": exc.code,
                        "error": str(exc),
                        "html_evidence": html_evidence,
                        "downloaded_utc": _utc_now(),
                        "source": "fallback_html",
                        "attempt_count": 1,
                    }, ensure_ascii=False, indent=2) + "\n")
                    results.append(rec)
                    print(f"[warn] {station_id} {day}: browser path unavailable "
                          f"({exc.code}); recorded HTML fallback evidence and "
                          f"moved on", flush=True)
                finally:
                    # Capture saved HTML for the *next* call to use as fallback.
                    # We write to our own output directory so the legacy
                    # ``data/recovery/cwa_downloads/{station}_last_page.html``
                    # snapshots (produced by ``cwa_fetch``) stay untouched.
                    try:
                        snapshot_dir = OUT / "_html_snapshots"
                        snapshot_dir.mkdir(parents=True, exist_ok=True)
                        snap = snapshot_dir / f"{station_id}_{day}_{uuid.uuid4().hex}.html"
                        _exclusive_text(snap, page.content())
                        last_saved_html_for_station[station_id] = snap
                    except Exception:
                        pass
                    try:
                        browser.close()
                    except Exception:
                        pass
            except FetchError as exc:
                # Hard stop (captcha / 403 / 429).  Record and bail out for the
                # rest of the run so we don't hammer the server.
                if exc.code in _stop_codes() or exc.code == "playwright_missing":
                    raise
    return results


def _already_validated(csv_path: Path, json_path: Path) -> bool:
    if not (csv_path.exists() and json_path.exists()):
        return False
    try:
        sidecar = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if sidecar.get("status") != "validated_hourly":
        return False
    if sidecar.get("sha256") != sha256_file(csv_path):
        return False
    try:
        station, raw_day = csv_path.stem.rsplit('_', 1)
        day = datetime.strptime(raw_day, '%Y%m%d').date()
        return (sidecar.get('station') == station and sidecar.get('date') == day.isoformat()
                and validate_hourly(csv_path, day)['status'] == 'validated_hourly')
    except (ValueError, KeyError):
        return False


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--station", required=True,
                   help="CWA station ID, e.g. 72D080")
    p.add_argument("--start", help="YYYY-MM-DD inclusive")
    p.add_argument("--end", help="YYYY-MM-DD inclusive")
    p.add_argument("--dates", nargs="+", help="Explicit YYYY-MM-DD list")
    p.add_argument("--min-interval", type=float, default=5.0,
                   help="Seconds between station-date requests (default 5)")
    p.add_argument("--max-attempts", type=int, default=3,
                   help="Browser retry attempts per day (default 3)")
    p.add_argument("--nav-timeout", type=int, default=60000,
                   help="Page navigation timeout in ms (default 60000)")
    p.add_argument("--page-timeout", type=int, default=30000,
                   help="Per-page expect_download timeout in ms (default 30000)")
    p.add_argument("--dry-run", action="store_true",
                   help="Print the planned (station, date) sequence and exit")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if (not 5 <= args.min_interval <= 3600 or not 1 <= args.max_attempts <= 3
            or args.nav_timeout <= 0 or args.page_timeout <= 0):
        raise ValueError('Require interval >=5 seconds, 1..3 attempts and positive timeouts')
    OUT.mkdir(parents=True, exist_ok=True)

    try:
        legacy = _legacy_module()
    except Exception as exc:
        print(f"[fatal] cannot load legacy parser: {exc}", file=sys.stderr)
        return 2
    name_map = {v: k for k, v in legacy.STATIONS.items()}
    if args.station not in name_map:
        print(f"[fatal] unknown station {args.station!r}; "
              f"valid: {sorted(legacy.STATIONS.values())}", file=sys.stderr)
        return 2
    station_name = name_map[args.station]

    try:
        days = expand_dates(args.start, args.end, args.dates)
    except ValueError as exc:
        print(f"[fatal] {exc}", file=sys.stderr)
        return 2
    if not days:
        print("[fatal] no dates to process", file=sys.stderr)
        return 2

    plan = [(args.station, station_name, d) for d in days]
    if args.dry_run:
        for station, name, day in plan:
            print(f"{station}\t{name}\t{day.isoformat()}")
        return 0

    fallback_dir = ROOT / "data/recovery/cwa_downloads"
    own_snap_dir = OUT / "_html_snapshots"
    own_snap_dir.mkdir(parents=True, exist_ok=True)

    def fallback_html_for(station_id: str) -> Path:
        """Pick the best evidence: our own snapshot, then the legacy one.

        Reading is allowed; we never *write* to ``data/recovery/cwa_downloads``.
        """
        own = own_snap_dir / f"{station_id}_last_page.html"
        legacy = fallback_dir / f"{station_id}_last_page.html"
        if own.exists():
            return own
        return legacy

    log_path = OUT / "download.log"
    try:
        results = run_browser(
            plan,
            attempts=args.max_attempts,
            min_interval=args.min_interval,
            nav_timeout=args.nav_timeout,
            page_timeout=args.page_timeout,
            fallback_html_for=fallback_html_for,
        )
    except FetchError as exc:
        ts = _utc_now()
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] ABORTED station={args.station} code={exc.code} "
                    f"error={exc}\n")
        print(f"[fatal] {exc.code}: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:
        # Browser-launch/environment failures occur before a station-day CSV.
        # Record them without forging a successful download or overwriting raw.
        with log_path.open('a', encoding='utf-8') as f:
            f.write(f'[{_utc_now()}] ENVIRONMENT_OR_UNEXPECTED_FAILURE {type(exc).__name__}: {exc}\n')
        print(f'[fatal] {type(exc).__name__}: {exc}', file=sys.stderr)
        return 5

    def _jsonable_result(r: HourlyFetchResult) -> dict:
        d = dict(r.__dict__)
        if isinstance(d.get("day"), date):
            d["day"] = d["day"].isoformat()
        return d

    summary = {
        "station": args.station,
        "station_name": station_name,
        "requested_dates": [d.isoformat() for d in days],
        "completed_utc": _utc_now(),
        "results": [_jsonable_result(r) for r in results],
    }
    _exclusive_text(OUT / f"_run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex}.json",
                    json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    ts = _utc_now()
    with log_path.open("a", encoding="utf-8") as f:
        for r in results:
            f.write(f"[{ts}] station={r.station} date={r.day.isoformat()} "
                    f"status={r.status} sha256={r.sha256} "
                    f"attempts={r.attempt_count} source={r.source}\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all(r.status == 'validated_hourly' for r in results) else 4


if __name__ == "__main__":
    raise SystemExit(main())
