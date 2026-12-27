# -*- coding: utf-8 -*-
"""
每日自動化水情更新與基準風險算分管線（Milestone 1 原型）。
流程：
  1. fetch_bao2_wra.py   → 抓取最新寶二水庫日報（automation.bao2_reservoir_daily）
  2. fetch_noaa_oni.py   → 更新 NOAA ONI 季指數（automation.noaa_oni_monthly）
  3. 計算基準風險分數     → 寫入 risk.daily_scores（llm_text_risk 暫為 NULL，待 M2 接入 MiniMax 批次評分）
  4. build_dashboard.py  → 刷新互動式視覺化儀表板
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
DASHBOARD_SCRIPT = REPO_ROOT / "src" / "dashboard" / "build_dashboard.py"
CONTAINER = "thesis-recovery-db-1"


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


def sql_lit(val: str | None) -> str:
    if val is None:
        return "NULL"
    return "'" + str(val).replace("'", "''") + "'"


def _oni_end_date(year: int, season: str) -> dt.date:
    """回傳該 ONI 季（3 個月滑動平均）的最後一個月月底；預測時嚴守季結束日 <= 評估日。"""
    end_map = {
        "DJF": (year, 2), "JFM": (year, 3), "FMA": (year, 4), "MAM": (year, 5),
        "AMJ": (year, 6), "MJJ": (year, 7), "JJA": (year, 8), "JAS": (year, 9),
        "ASO": (year, 10), "SON": (year, 11), "OND": (year, 12), "NDJ": (year + 1, 1),
    }
    y, m = end_map[season]
    is_leap = y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    last_d = {1: 31, 2: 29 if is_leap else 28, 3: 31, 4: 30, 5: 31, 6: 30, 7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}[m]
    return dt.date(y, m, last_d)


def compute_baseline_risk_scores(dry_run: bool = False) -> dict:
    """依各日期『當下已結束之最近 ONI 季』（防未來資訊洩漏）計算基準風險分。"""
    oni_raw = run_psql(
        "SELECT COALESCE(json_agg(t), '[]'::json) FROM ("
        "  SELECT year, season, oni_value, enso_phase FROM automation.noaa_oni_monthly"
        ") t;"
    )
    oni_rows = json.loads(oni_raw) if oni_raw else []
    oni_timeline = sorted(
        [
            {"end_date": _oni_end_date(int(r["year"]), str(r["season"])), **r}
            for r in oni_rows
            if r.get("season") in {"DJF", "JFM", "FMA", "MAM", "AMJ", "MJJ", "JJA", "JAS", "ASO", "SON", "OND", "NDJ"}
        ],
        key=lambda x: x["end_date"],
    )

    def pick_oni_asof(obs_date_str: str) -> dict:
        target_d = dt.date.fromisoformat(obs_date_str)
        # 保守滯後 30 天（模擬 NOAA 發布延遲，避免把尚未發布的當季 ONI 回填過去）
        eligible = [x for x in oni_timeline if (x["end_date"] + dt.timedelta(days=30)) <= target_d]
        return eligible[-1] if eligible else {"year": None, "season": None, "oni_value": None, "enso_phase": "Neutral"}

    rows_raw = run_psql(
        "SELECT COALESCE(json_agg(t ORDER BY t.obs_date), '[]'::json) FROM ("
        "  SELECT obs_date::text AS obs_date, storage_rate FROM automation.bao2_reservoir_daily WHERE storage_rate IS NOT NULL AND storage_rate BETWEEN 0 AND 100 "
        "  UNION ALL "
        "  SELECT rd.data_date::text AS obs_date, rd.storage_rate FROM public.reservoir_daily rd "
        "  JOIN public.reservoirs r ON rd.reservoir_id = r.reservoir_id "
        "  WHERE r.reservoir_name LIKE '%寶山第二%' AND rd.storage_rate IS NOT NULL AND rd.storage_rate BETWEEN 0 AND 100 "
        "    AND rd.data_date NOT IN (SELECT obs_date FROM automation.bao2_reservoir_daily) "
        "    AND rd.data_date <> DATE '2021-01-22' "
        "  ORDER BY obs_date DESC LIMIT 30"
        ") t;"
    )
    rows = json.loads(rows_raw) if rows_raw else []
    upserted = 0
    latest_used_oni = None
    if rows and not dry_run:
        vals_sql = []
        for rec in rows:
            sr = float(rec["storage_rate"])
            oni_asof = pick_oni_asof(rec["obs_date"])
            latest_used_oni = {k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in oni_asof.items()}
            phase = oni_asof.get("enso_phase") or "Neutral"
            # M1 原型示範乘數：嚴禁當成已驗證因果權重，待 M3/W4 消融驗證
            mult = 1.12 if phase == "La Nina" else (1.02 if phase == "El Nino" else 1.00)
            storage_risk = max(0.0, min(10.0, (100.0 - sr) / 10.0))
            comp = max(0.0, min(10.0, storage_risk * mult))
            if comp >= 7.5:
                lvl = "紅燈-高度警戒"
            elif comp >= 5.5:
                lvl = "橘燈-加強應變"
            elif comp >= 3.5:
                lvl = "黃燈-水情稍緊"
            else:
                lvl = "藍燈-水情正常"
            vals_sql.append(
                f"({sql_lit(rec['obs_date'])}::date, {sr:.4f}, {storage_risk:.4f}, NULL, "
                f"{sql_lit(phase)}, {mult:.2f}, {comp:.4f}, {sql_lit(lvl)}, 'm1_baseline_storage_oni_asof_v2')"
            )
        sql = (
            "BEGIN;\n"
            "INSERT INTO risk.daily_scores "
            "(score_date, storage_rate, storage_risk, llm_text_risk, enso_phase, enso_multiplier, "
            "composite_risk, alert_level, model_version) VALUES\n"
            + ",\n".join(vals_sql)
            + "\nON CONFLICT (score_date) DO UPDATE SET "
            "storage_rate=EXCLUDED.storage_rate, storage_risk=EXCLUDED.storage_risk, "
            "enso_phase=EXCLUDED.enso_phase, enso_multiplier=EXCLUDED.enso_multiplier, "
            "composite_risk=EXCLUDED.composite_risk, alert_level=EXCLUDED.alert_level, "
            "model_version=EXCLUDED.model_version, computed_at=now();\n"
            "COMMIT;\n"
        )
        run_psql(sql)
        upserted = len(rows)

    return {
        "latest_oni_asof": latest_used_oni,
        "rows_considered": len(rows),
        "rows_upserted": upserted,
        "latest_score_date": rows[-1]["obs_date"] if rows else None,
        "dry_run": dry_run,
    }


def run_step(label: str, cmd: list[str]) -> dict:
    proc = subprocess.run(cmd, text=True, encoding="utf-8", capture_output=True, timeout=120, check=False)
    print(f"[{label}] exit={proc.returncode}")
    if proc.stdout.strip():
        print(proc.stdout.strip()[:1000])
    if proc.returncode != 0 and proc.stderr.strip():
        print(proc.stderr.strip()[:600], file=sys.stderr)
    return {"step": label, "exit": proc.returncode}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="僅測試解析與流程，不寫入 DB")
    ap.add_argument("--skip-dashboard", action="store_true", help="跳過刷新儀表板")
    args = ap.parse_args()

    started = dt.datetime.now(dt.timezone.utc).isoformat()
    steps = []
    bao2_cmd = [sys.executable, str(HERE / "fetch_bao2_wra.py")]
    oni_cmd = [sys.executable, str(HERE / "fetch_noaa_oni.py")]
    if args.dry_run:
        bao2_cmd.append("--dry-run")
        oni_cmd.append("--dry-run")

    steps.append(run_step("fetch_bao2_wra", bao2_cmd))
    steps.append(run_step("fetch_noaa_oni", oni_cmd))
    risk_summary = compute_baseline_risk_scores(dry_run=args.dry_run)
    print("[compute_baseline_risk_scores]", json.dumps(risk_summary, ensure_ascii=False))

    if not args.dry_run:
        status = "success" if all(s["exit"] == 0 for s in steps) else "partial"
        details = json.dumps({"started": started, "steps": steps, "risk": risk_summary}, ensure_ascii=False)
        run_psql(
            "INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details) "
            f"VALUES ('run_daily_pipeline', now(), {sql_lit(status)}, {risk_summary['rows_upserted']}, {sql_lit(details)}::jsonb);"
        )

    if not args.skip_dashboard and not args.dry_run:
        steps.append(run_step("build_dashboard", [sys.executable, str(DASHBOARD_SCRIPT)]))

    all_ok = all(s["exit"] == 0 for s in steps)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
