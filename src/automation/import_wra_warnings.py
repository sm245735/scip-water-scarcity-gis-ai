# -*- coding: utf-8 -*-
"""冪等匯入經濟部水利署歷史枯旱預警通報 CSV 至 automation.wra_drought_warnings。"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = REPO_ROOT.parent
DEFAULT_CSV = WORKSPACE_ROOT / "03. 資料" / "10. 雲端同步_20261224" / "水情預警資料_經濟部水利署.csv"
CONTAINER = "thesis-recovery-db-1"


def sql_lit(val: str | None) -> str:
    if val is None:
        return "NULL"
    return "'" + str(val).replace("'", "''") + "'"


def parse_tw_date(raw: str) -> str:
    s = raw.strip().replace("-", "/")
    y, m, d = [int(p) for p in s.split("/")[:3]]
    return dt.date(y, m, d).isoformat()


def run_psql(sql: str) -> str:
    host = os.environ.get("PGHOST", "").strip()
    if host:
        cmd = [
            "psql", "-h", host, "-p", os.environ.get("PGPORT") or "5432",
            "-U", os.environ.get("PGUSER") or "thesis",
            "-d", os.environ.get("PGDATABASE") or "thesis_recovery",
        ]
    else:
        cmd = ["docker", "exec", "-i", CONTAINER, "psql", "-U", "thesis", "-d", "thesis_recovery"]
    cmd.extend(["-v", "ON_ERROR_STOP=1", "-t", "-A"])
    proc = subprocess.run(
        cmd,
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


def main() -> int:
    csv_path = DEFAULT_CSV if DEFAULT_CSV.exists() else (WORKSPACE_ROOT / "03. 資料" / "水情預警資料_經濟部水利署.csv")
    if not csv_path.exists():
        print(f"CSV not found: {csv_path}", file=sys.stderr)
        return 1

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    before = int(run_psql("SELECT COUNT(*) FROM automation.wra_drought_warnings;") or "0")
    values_sql = []
    hsinchu_cnt = 0
    for r in rows:
        wdate = parse_tw_date(r["通報日期"])
        level = (r.get("預警水情") or "").strip()
        reservoir = (r.get("水庫名稱") or "").strip()
        region = (r.get("供水區") or "").strip()
        title = (r.get("標題") or "").strip()
        is_hc = ("寶山" in reservoir) or ("新竹" in region)
        if is_hc:
            hsinchu_cnt += 1
        values_sql.append(
            f"({sql_lit(wdate)}::date, {sql_lit(level)}, {sql_lit(reservoir)}, "
            f"{sql_lit(region)}, {sql_lit(title)}, {'TRUE' if is_hc else 'FALSE'}, "
            f"{sql_lit(csv_path.name)})"
        )

    sql = (
        "BEGIN;\n"
        "INSERT INTO automation.wra_drought_warnings "
        "(warning_date, level, reservoir_name, region, title, is_hsinchu_bao2, source) VALUES\n"
        + ",\n".join(values_sql)
        + "\nON CONFLICT (warning_date, reservoir_name, region, level, title) DO NOTHING;\n"
        "COMMIT;\n"
    )
    run_psql(sql)
    after = int(run_psql("SELECT COUNT(*) FROM automation.wra_drought_warnings;") or "0")
    inserted = after - before
    details = json.dumps({
        "source_csv": str(csv_path),
        "csv_rows": len(rows),
        "hsinchu_bao2_rows": hsinchu_cnt,
        "before_count": before,
        "after_count": after,
        "inserted_new": inserted,
    }, ensure_ascii=False)
    run_psql(
        "INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details) "
        f"VALUES ('import_wra_warnings', now(), 'success', {inserted}, {sql_lit(details)}::jsonb);"
    )
    print(f"OK wra_drought_warnings | csv={len(rows)}, hsinchu_bao2={hsinchu_cnt}, inserted_new={inserted}, total={after}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
