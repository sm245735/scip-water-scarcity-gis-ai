# -*- coding: utf-8 -*-
"""
每日自動化水情更新與 M1–M3 完整管線（Docker / cron 皆可呼叫）。

步驟（依序執行，單一來源失敗不會中斷整條管線）：
  1. fetch_bao2_wra.py      → 抓取最新寶二水庫日報（automation.bao2_reservoir_daily）
  2. fetch_wra_official_backfill.py --recent-days 7 --skip-audit
                              → 水利署官方 API 更新 8 座水庫近 7 日日報
                                （automation.wra_reservoir_official_backfill）
  3. fetch_noaa_oni.py      → 更新 NOAA ONI 季指數（automation.noaa_oni_monthly）
  4. fetch_news_bulletins.py --live → 抓取公開新聞／氣象展望（automation.news_bulletins）
  5. score_matrix_5x5.py --sync-bulletin-impacts --upsert-matrix → M2 5×5 矩陣（M1–M3 連動）
  6. compute_baseline_risk_scores()   → 寫入 risk.daily_scores
  7. build_map_prototype.py / build_dashboard.py / build_3d_command_center.py → 刷新互動式視覺化
  8. data_health_check.py --quiet → 資料健康檢查（失敗不中斷管線）

資料庫連線模式（雙軌）：
  - 設定 PGHOST 環境變數 → 使用本機 psql（沿用 PGPASSWORD 環境變數，不落盤、不印出）
  - 未設定 PGHOST        → 使用 docker exec -i thesis-recovery-db-1 psql
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
DASHBOARD_SCRIPT = REPO_ROOT / "src" / "dashboard" / "build_dashboard.py"
COMMAND_CENTER_SCRIPT = DASHBOARD_SCRIPT.with_name("build_3d_command_center.py")
MAP_SCRIPT = REPO_ROOT / "src" / "dashboard" / "build_map_prototype.py"
CONTAINER = "thesis-recovery-db-1"

DEFAULT_PG_PORT = "5432"
DEFAULT_PG_USER = "thesis"
DEFAULT_PG_DB = "thesis_recovery"

STEP_TIMEOUT_SEC = 900
PSQL_TIMEOUT_SEC = 60
OUTPUT_TAIL_CHARS = 400

FETCH_STEPS = (
    "fetch_bao2_wra",
    "fetch_wra_8reservoirs",
    "fetch_noaa_oni",
    "fetch_news_bulletins",
    "fetch_nstc_water_usage",
    "fetch_codis_weather",
)

_SECRET_RE = re.compile(r"(password\s*[=:]\s*)(\S+)", re.IGNORECASE)


def _redact(text: str | None) -> str:
    """遮蔽輸出中可能出現的密碼字樣，避免寫入 log / stdout。"""
    if not text:
        return ""
    return _SECRET_RE.sub(r"\1***", str(text))


# ---------------------------------------------------------------------------
# psql 雙軌
# ---------------------------------------------------------------------------
def pg_config(env: dict | None = None) -> dict:
    env = os.environ if env is None else env
    return {
        "host": (env.get("PGHOST") or "").strip(),
        "port": (env.get("PGPORT") or "").strip() or DEFAULT_PG_PORT,
        "user": (env.get("PGUSER") or "").strip() or DEFAULT_PG_USER,
        "db": (env.get("PGDATABASE") or "").strip() or DEFAULT_PG_DB,
    }


def build_psql_command(cfg: dict | None = None) -> list[str]:
    """依環境變數組出 psql 指令；設定 PGHOST 時走本機 psql，否則走 docker exec。"""
    cfg = pg_config() if cfg is None else cfg
    if cfg["host"]:
        return [
            "psql",
            "-h", cfg["host"],
            "-p", cfg["port"],
            "-U", cfg["user"],
            "-d", cfg["db"],
            "-v", "ON_ERROR_STOP=1",
            "-t", "-A",
        ]
    return [
        "docker", "exec", "-i", CONTAINER,
        "psql", "-U", "thesis", "-d", "thesis_recovery",
        "-v", "ON_ERROR_STOP=1", "-t", "-A",
    ]


def run_psql(sql: str) -> str:
    proc = subprocess.run(
        build_psql_command(),
        input=sql,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=PSQL_TIMEOUT_SEC,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed: {_redact(proc.stderr.strip())}")
    return proc.stdout.strip()


def sql_lit(val: str | None) -> str:
    if val is None:
        return "NULL"
    return "'" + str(val).replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# 基準風險分數（M1）
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# 步驟執行
# ---------------------------------------------------------------------------
def run_step(label: str, cmd: list[str], timeout: int = STEP_TIMEOUT_SEC) -> dict:
    """執行單一步驟；逾時或例外都只回報，不會中斷管線。"""
    started = dt.datetime.now(dt.timezone.utc)
    try:
        proc = subprocess.run(
            cmd,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        dur = round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 2)
        print(f"[{label}] TIMEOUT after {dur}s", file=sys.stderr)
        return {
            "step": label,
            "exit": 124,
            "status": "timeout",
            "duration_sec": dur,
            "error": f"timeout after {dur}s",
        }
    except Exception as exc:  # noqa: BLE001 - 單一步驟失敗不應中斷整條管線
        dur = round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 2)
        print(f"[{label}] ERROR {type(exc).__name__}: {_redact(str(exc))}", file=sys.stderr)
        return {
            "step": label,
            "exit": 1,
            "status": "error",
            "duration_sec": dur,
            "error": f"{type(exc).__name__}: {_redact(str(exc))}",
        }

    dur = round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 2)
    stdout_tail = _redact(proc.stdout).strip()
    stderr_tail = _redact(proc.stderr).strip()
    print(f"[{label}] exit={proc.returncode} duration={dur}s")
    if stdout_tail:
        print(stdout_tail[:OUTPUT_TAIL_CHARS * 3])
    if proc.returncode != 0 and stderr_tail:
        print(stderr_tail[:OUTPUT_TAIL_CHARS], file=sys.stderr)
    return {
        "step": label,
        "exit": proc.returncode,
        "status": "ok" if proc.returncode == 0 else "failed",
        "duration_sec": dur,
        "stdout_tail": stdout_tail[-OUTPUT_TAIL_CHARS:],
        "stderr_tail": stderr_tail[-OUTPUT_TAIL_CHARS:] if proc.returncode != 0 else "",
    }


def _run_risk_scores(dry_run: bool) -> tuple[dict, dict]:
    try:
        summary = compute_baseline_risk_scores(dry_run=dry_run)
        print("[compute_baseline_risk_scores]", json.dumps(summary, ensure_ascii=False))
        return summary, {
            "step": "compute_baseline_risk_scores",
            "exit": 0,
            "status": "ok",
            "detail": summary,
        }
    except Exception as exc:  # noqa: BLE001
        print(
            f"[compute_baseline_risk_scores] ERROR {type(exc).__name__}: {_redact(str(exc))}",
            file=sys.stderr,
        )
        return {"error": f"{type(exc).__name__}: {_redact(str(exc))}"}, {
            "step": "compute_baseline_risk_scores",
            "exit": 1,
            "status": "failed",
            "error": f"{type(exc).__name__}: {_redact(str(exc))}",
        }


def _record_crawl_run(summary: dict, status: str, rows_upserted: int) -> None:
    """把本次管線結果寫入 automation.crawl_runs（失敗不影響管線結果）。"""
    details = json.dumps(summary, ensure_ascii=False)
    try:
        run_psql(
            "INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details) "
            f"VALUES ('run_daily_pipeline', now(), {sql_lit(status)}, {int(rows_upserted)}, {sql_lit(details)}::jsonb);"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[crawl_runs] 寫入失敗（不影響管線結果）: {_redact(str(exc))}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="僅測試解析與流程，不寫入 DB")
    ap.add_argument("--skip-dashboards", action="store_true", help="跳過刷新儀表板")
    args = ap.parse_args()

    started = dt.datetime.now(dt.timezone.utc)
    steps: list[dict] = []

    bao2_cmd = [sys.executable, str(HERE / "fetch_bao2_wra.py")]
    wra8_cmd = [
        sys.executable, str(HERE / "fetch_wra_official_backfill.py"),
        "--recent-days", "7", "--skip-audit",
    ]
    oni_cmd = [sys.executable, str(HERE / "fetch_noaa_oni.py")]
    news_cmd = [sys.executable, str(HERE / "fetch_news_bulletins.py"), "--live"]
    water_cmd = [sys.executable, str(HERE / "fetch_nstc_water_usage.py")]
    codis_cmd = [
        sys.executable, str(HERE / "fetch_codis_all_parks.py"),
        "--recent-months", "2", "--transport", "http", "--delay", "0.2",
    ]
    matrix_cmd = [
        sys.executable,
        str(HERE / "score_matrix_5x5.py"),
        "--sync-bulletin-impacts",
        "--upsert-matrix",
    ]
    if args.dry_run:
        bao2_cmd.append("--dry-run")
        wra8_cmd.append("--dry-run")
        oni_cmd.append("--dry-run")
        news_cmd.append("--dry-run")
        water_cmd.append("--dry-run")
        codis_cmd.append("--dry-run")
        # score_matrix_5x5.py 沒有 --dry-run，其旗標皆會寫入 DB：
        # dry-run 模式下僅做參數／載入檢查（無旗標 → 印出說明並正常結束），不做任何 DB 寫入。
        matrix_cmd = [sys.executable, str(HERE / "score_matrix_5x5.py")]

    steps.append(run_step("fetch_bao2_wra", bao2_cmd))
    steps.append(run_step("fetch_wra_8reservoirs", wra8_cmd))
    steps.append(run_step("fetch_noaa_oni", oni_cmd))
    steps.append(run_step("fetch_news_bulletins", news_cmd))
    steps.append(run_step("fetch_nstc_water_usage", water_cmd))
    steps.append(run_step("fetch_codis_weather", codis_cmd))
    steps.append(run_step("score_matrix_5x5", matrix_cmd))

    risk_summary, risk_step = _run_risk_scores(args.dry_run)
    steps.append(risk_step)

    if not args.skip_dashboards and not args.dry_run:
        steps.append(run_step("build_map_prototype", [sys.executable, str(MAP_SCRIPT)]))
        steps.append(run_step("build_dashboard", [sys.executable, str(DASHBOARD_SCRIPT)]))
        steps.append(run_step("build_3d_command_center", [sys.executable, str(COMMAND_CENTER_SCRIPT)]))

    # 資料健康檢查（單一步驟失敗隔離，不中斷整條管線）
    health_cmd = [sys.executable, str(HERE / "data_health_check.py"), "--quiet"]
    if args.dry_run:
        print(f"[data_health_check] --dry-run：略過健康檢查（指令：{' '.join(health_cmd)}）")
    else:
        steps.append(run_step("data_health_check", health_cmd))

    fetch_steps = [s for s in steps if s["step"] in FETCH_STEPS]
    fetch_failed = [s for s in fetch_steps if s["exit"] != 0]
    any_failed = [s for s in steps if s["exit"] != 0]

    if fetch_steps and len(fetch_failed) == len(fetch_steps):
        status = "failed"
        exit_code = 1
    elif any_failed:
        status = "partial"
        exit_code = 0
    else:
        status = "success"
        exit_code = 0

    summary = {
        "job": "run_daily_pipeline",
        "started_at": started.isoformat(),
        "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "dry_run": bool(args.dry_run),
        "skip_dashboards": bool(args.skip_dashboards),
        "status": status,
        "exit_code": exit_code,
        "steps": steps,
        "risk": risk_summary,
    }

    if not args.dry_run:
        _record_crawl_run(summary, status, int(risk_summary.get("rows_upserted") or 0))

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
