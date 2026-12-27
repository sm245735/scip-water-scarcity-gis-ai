# -*- coding: utf-8 -*-
"""
安全補抓核心 5 站 CWA CODiS 逐月日資料（輸出至 data/automation/20261224/cwa_monthly/，絕不碰 cwa_downloads/）。
保留原始 token 與品質旗標，冪等寫入 automation.weather_daily。
"""
from __future__ import annotations

import argparse
import calendar
import csv
import hashlib
import importlib.util
import json
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = REPO_ROOT.parent
OUT_DIR = REPO_ROOT / "data" / "automation" / "20261224" / "cwa_monthly"
LEGACY_PARSER = WORKSPACE_ROOT / "02. 程式" / "03. 政府資料" / "05. 中央氣象署" / "cwa_parser.py"
CONTAINER = "thesis-recovery-db-1"

CORE_STATIONS = ["C0D580", "C0D550", "72D080", "C1D410", "C1D420"]
COL_MAP = {
    "Precp": "pp01",
    "Temperature": "tx01",
    "T Max": "tx02",
    "RH": "rh01",
    "WS": "wd01",
    "StnPres": "ps01",
}


def sql_lit(val: str | None) -> str:
    if val is None:
        return "NULL"
    return "'" + str(val).replace("'", "''") + "'"


def run_psql(sql: str) -> str:
    proc = subprocess.run(
        [
            "docker", "exec", "-i", CONTAINER,
            "psql", "-U", "thesis", "-d", "thesis_recovery",
            "-v", "ON_ERROR_STOP=1", "-t", "-A",
        ],
        input=sql,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def parse_numeric_token(raw: str | None) -> tuple[float | None, str]:
    if raw is None:
        return None, "not_provided"
    tok = raw.strip()
    if tok == "" or tok == "--":
        return None, "missing"
    if tok in {"X", "x", "/", "V", "&"}:
        return None, f"flag:{tok}"
    if tok == "T":
        return None, "trace"
    if tok.startswith("*"):
        return None, f"starred:{tok}"
    try:
        val = float(tok)
    except ValueError:
        return None, f"code:{tok}"
    if val <= -999:
        return None, f"sentinel:{tok}"
    return val, "ok"


def validate_month_csv(path: Path, month: str) -> tuple[dict, list[dict]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        _zh = next(reader, None)
        columns = next(reader, None)
        if not columns or "ObsTime" not in columns or "Precp" not in columns:
            raise ValueError(f"Unrecognized headers in {path.name}")
        rows = [dict(zip(columns, r)) for r in reader if r and len(r) == len(columns)]
    y, m = map(int, month.split("-"))
    days = []
    parsed_rows = []
    for r in rows:
        day_num = int(r["ObsTime"])
        obs_d = date(y, m, day_num)
        days.append(day_num)
        vals = {}
        raw_tokens = {}
        qflags = {}
        for en_col, db_col in COL_MAP.items():
            if en_col not in r:
                vals[db_col] = None
                qflags[db_col] = "not_provided_column"
                continue
            raw_tok = r[en_col]
            raw_tokens[db_col] = raw_tok
            num, flag = parse_numeric_token(raw_tok)
            vals[db_col] = num
            qflags[db_col] = flag
        parsed_rows.append({
            "obs_date": obs_d.isoformat(),
            "vals": vals,
            "raw_tokens": raw_tokens,
            "quality_flags": qflags,
        })
    if len(days) != len(set(days)):
        raise ValueError(f"Duplicate dates in {path.name}")
    meta = {
        "status": "no_observations" if not days else ("dates_complete" if len(days) == calendar.monthrange(y, m)[1] else "partial_dates"),
        "rows": len(parsed_rows),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    return meta, parsed_rows


def upsert_weather(stno: str, source_name: str, parsed_rows: list[dict]) -> int:
    if not parsed_rows:
        return 0
    vals_sql = []
    for rec in parsed_rows:
        v = rec["vals"]
        def num_or_null(x: float | None) -> str:
            return "NULL" if x is None else f"{x}"
        vals_sql.append(
            f"({sql_lit(stno)}, {sql_lit(rec['obs_date'])}::date, "
            f"{num_or_null(v['pp01'])}, {num_or_null(v['tx01'])}, {num_or_null(v['tx02'])}, "
            f"{num_or_null(v['rh01'])}, {num_or_null(v['wd01'])}, {num_or_null(v['ps01'])}, "
            f"{sql_lit(json.dumps(rec['raw_tokens'], ensure_ascii=False))}::jsonb, "
            f"{sql_lit(json.dumps(rec['quality_flags'], ensure_ascii=False))}::jsonb, "
            f"{sql_lit(source_name)})"
        )
    sql = (
        "BEGIN;\n"
        "INSERT INTO automation.weather_daily "
        "(stno, obs_date, pp01, tx01, tx02, rh01, wd01, ps01, raw_tokens, quality_flags, source) VALUES\n"
        + ",\n".join(vals_sql)
        + "\nON CONFLICT (stno, obs_date) DO UPDATE SET "
        "pp01=EXCLUDED.pp01, tx01=EXCLUDED.tx01, tx02=EXCLUDED.tx02, "
        "rh01=EXCLUDED.rh01, wd01=EXCLUDED.wd01, ps01=EXCLUDED.ps01, "
        "raw_tokens=EXCLUDED.raw_tokens, quality_flags=EXCLUDED.quality_flags, "
        "source=EXCLUDED.source, fetched_at=now();\n"
        "COMMIT;\n"
    )
    run_psql(sql)
    return len(parsed_rows)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stations", nargs="+", default=CORE_STATIONS)
    ap.add_argument("--months", nargs="+", default=["2026-09", "2026-10", "2026-11"])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    spec = importlib.util.spec_from_file_location("legacy_cwa", LEGACY_PARSER)
    cwa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cwa)
    cwa.SAVE_DIR = str(OUT_DIR)
    cwa.LOG_FILE = str(OUT_DIR / "download.log")
    cwa.FAIL_LOG = str(OUT_DIR / "failure.log")
    names = {v: k for k, v in cwa.STATIONS.items()}

    total_upserted = 0
    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(accept_downloads=True, viewport={"width": 1600, "height": 1000})
        try:
            page.goto("https://codis.cwa.gov.tw/StationData", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(8000)
            for kind in ["自動雨量站", "自動氣象站", "農業站"]:
                page.get_by_role("checkbox", name=kind, exact=True).check()
            page.get_by_role("button", name="測站清單").click()
            page.wait_for_timeout(2000)
            for stno in args.stations:
                stname = names[stno]
                if not cwa.setup_station(page, stname, stno):
                    raise RuntimeError(f"Station selection failed for {stno} ({stname})")
                for month in args.months:
                    target = OUT_DIR / f"{stname}_{stno}_{month.replace('-', '')}.csv"
                    sidecar = target.with_suffix(".json")
                    if target.exists() and sidecar.exists():
                        old = json.loads(sidecar.read_text(encoding="utf-8"))
                        if old.get("status") == "dates_complete" and old.get("sha256") == hashlib.sha256(target.read_bytes()).hexdigest():
                            meta, parsed_rows = validate_month_csv(target, month)
                            cnt = 0 if args.dry_run else upsert_weather(stno, target.name, parsed_rows)
                            total_upserted += cnt
                            results.append({"station": stno, "month": month, "cached": True, **meta})
                            continue
                    rec = {"station": stno, "month": month, "attempted_at": datetime.now(timezone.utc).isoformat()}
                    try:
                        if not cwa.select_month(page, *map(int, month.split("-"))):
                            raise RuntimeError("Month selection failed")
                        selected = page.evaluate(cwa.JS_GET_INPUT_VALUE)
                        if not selected or selected.replace("/", "-") != month:
                            raise RuntimeError(f"Wrong month in UI: {selected!r}")
                        page.wait_for_timeout(4000)
                        if not cwa.download_month_csv(page, stname, stno, month):
                            raise RuntimeError("Download failed")
                        meta, parsed_rows = validate_month_csv(target, month)
                        rec.update(meta)
                        if not args.dry_run:
                            total_upserted += upsert_weather(stno, target.name, parsed_rows)
                    except Exception as exc:
                        rec.update({"status": "failed", "error": str(exc)})
                    sidecar.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    results.append(rec)
                    print(rec, flush=True)
                    time.sleep(2.0)
        finally:
            browser.close()

    if not args.dry_run:
        details = json.dumps({"stations": args.stations, "months": args.months, "results": results}, ensure_ascii=False)
        status = "success" if all(r.get("status") in {"dates_complete", "partial_dates", "no_observations"} for r in results) else "partial"
        run_psql(
            "INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details) "
            f"VALUES ('fetch_cwa_recent', now(), {sql_lit(status)}, {total_upserted}, {sql_lit(details)}::jsonb);"
        )
    print(f"DONE fetch_cwa_recent | upserted={total_upserted} | items={len(results)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
