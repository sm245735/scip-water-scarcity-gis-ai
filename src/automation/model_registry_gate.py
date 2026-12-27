# -*- coding: utf-8 -*-
"""
模型守門骨架（選項 A）：每晚過 6 道閘門重訓，且驗證集不退步才接班（Champion vs Challenger）。

設計原則（不可放寬）：
  * 本模組是「守門 + 登錄」骨架，只寫 risk.model_registry（既有表），不建立/修改任何
    public / recovery / automation schema，也不碰 data/research/recovery_lstm_v2 實驗產物。
  * 未安裝 psycopg2 / sklearn：全部以 Python 標準函式庫 + docker exec psql 操作資料庫。
  * 不做任何未跳脫的 SQL 字串拼接：字面值一律走嚴格 sql_lit()；整批 upsert 以
    BEGIN; ... COMMIT; 交易執行，payload 透過 JSON json_populate_recordset 傳遞。

守門規則（evaluate_challenger_promotion，純函式）：
  a. qc_passed 必須為 True，否則拒絕（reason='qc_failed'）。
  b. diverged 必須不為 True，否則拒絕（reason='forecast_diverged'）。
  c. challenger.val_rmse 必須為有限正數（> 0、非 NaN/Inf）；
     唯一例外：無既有 champion（或既有 champion 無可用 val_rmse）、challenger 被明確標示
     為 Phase A 基準，且呼叫端顯式傳入 allow_no_metrics_initial=True（初始化情境）。
  d. 若 champion 存在且其 val_rmse 為有限正數，challenger.val_rmse 必須 <= champion.val_rmse
     （嚴格不退步；相等亦核准；大於則拒絕，reason 以 'rmse_regressed: ' 開頭）。

CLI：
  --init-frozen-champions   登錄 6 筆初始 champion（冪等 upsert）
  --list                    列出 risk.model_registry 所有紀錄（JSON）
  --simulate-gate           以內建範例跑守門邏輯並印出 JSON（完全不碰資料庫）
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = HERE.parents[1]

CONTAINER = "thesis-recovery-db-1"
PG_USER = "thesis"
PG_DB = "thesis_recovery"
PSQL_TIMEOUT_SEC = 60

# 登錄用常數
HSINCHU_FROZEN_VERSION = "recovery_lstm_v2_frozen"
PHASE_A_VERSION = "phase_a_storage_prob_baseline_v1"
PHASE_A_TRAIN_DATA_LATEST = "2026-04-14"
# Phase A 基準未留存精確訓練時戳；以 train_data_latest 當日 00:00Z 作保守代表值。
PHASE_A_LAST_TRAINED_AT = PHASE_A_TRAIN_DATA_LATEST + "T00:00:00+00:00"

HSINCHU_FROZEN_REASON = "初始登錄：v2 凍結基準（待 M3 v3 清洗版 Challenger 挑戰）"
PHASE_A_REASON = "初始登錄：Phase A 蓄水率機率基準（待 Phase B 掛載 LSTM）"

ARTIFACT_DIR_V2 = "data/research/recovery_lstm_v2"

PARKS = ("hsinchu", "central", "southern")
HORIZONS = (7, 14)


# ---------------------------------------------------------------------------
# SQL 安全工具（嚴格跳脫；禁止手動拼接未跳脫字串）
# ---------------------------------------------------------------------------
def sql_lit(val: Any) -> str:
    """把 Python 值轉成安全的 SQL 字面值。

    * None -> NULL
    * bool -> TRUE / FALSE
    * int  -> 十進位整數
    * float-> 有限數用 repr；非有限數一律拒絕（避免 NaN/Inf 進入 SQL）
    * date/datetime -> 帶引號的 ISO 字串
    * str  -> 單引號加倍跳脫；含 NUL 直接丟錯（PostgreSQL 文字不可含 NUL）
    """
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"refuse to emit non-finite float into SQL: {val!r}")
        return repr(val)
    if isinstance(val, (dt.datetime, dt.date)):
        return sql_lit(val.isoformat())
    if isinstance(val, str):
        if "\x00" in val:
            raise ValueError("refuse to emit string containing NUL into SQL")
        return "'" + val.replace("'", "''") + "'"
    raise TypeError(f"unsupported SQL literal type: {type(val)!r}")


def run_psql(sql: str, timeout: int = PSQL_TIMEOUT_SEC) -> str:
    """執行 SQL：容器內偵測到 PGHOST 時直連 psql -h，否則於本機透過 docker exec psql。"""
    pg_host = os.environ.get("PGHOST", "").strip()
    cmd = (
        [
            "psql", "-h", pg_host, "-p", os.environ.get("PGPORT", "5432"),
            "-U", os.environ.get("PGUSER", PG_USER),
            "-d", os.environ.get("PGDATABASE", PG_DB),
            "-v", "ON_ERROR_STOP=1", "-t", "-A",
        ]
        if pg_host
        else [
            "docker", "exec", "-i", CONTAINER,
            "psql", "-U", PG_USER, "-d", PG_DB,
            "-v", "ON_ERROR_STOP=1", "-t", "-A",
        ]
    )
    proc = subprocess.run(
        cmd,
        input=sql,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "psql failed (rc=%s): %s" % (proc.returncode, (proc.stderr or proc.stdout).strip())
        )
    return proc.stdout


def _parse_json_line(stdout: str) -> Any:
    """從 psql -t -A 輸出中取出 JSON（忽略 BEGIN/INSERT 0 n 等命令標籤）。

    json_agg 會在元素之間換行，故不能只取單行；改為取第一個 '{'/'[' 到最後一個 '}'/']' 的片段。
    """
    starts = [i for i in (stdout.find("{"), stdout.find("[")) if i != -1]
    if not starts:
        raise RuntimeError("psql output contained no JSON: %r" % stdout[:500])
    start = min(starts)
    end = max(stdout.rfind("}"), stdout.rfind("]"))
    if end < start:
        raise RuntimeError("psql output contained no parsable JSON: %r" % stdout[:500])
    try:
        return json.loads(stdout[start : end + 1])
    except json.JSONDecodeError as exc:
        raise RuntimeError("psql output JSON is not parsable: %s" % exc) from exc


def _query_json(sql: str) -> Any:
    return _parse_json_line(run_psql(sql))


# ---------------------------------------------------------------------------
# 守門純函式
# ---------------------------------------------------------------------------
def _finite_positive(value: Any) -> float | None:
    """回傳有限且 > 0 的 float；否則 None（擋掉 None / NaN / Inf / <= 0 / 非數值）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f) or f <= 0.0:
        return None
    return f


def _is_phase_a_baseline(challenger: dict) -> bool:
    """判斷 challenger 是否『明確標示』為 Phase A 基準（允許無指標初始化的唯一身分）。"""
    if challenger.get("is_phase_a_baseline") is True:
        return True
    if challenger.get("phase_a_baseline") is True:
        return True
    mv = challenger.get("model_version")
    return isinstance(mv, str) and mv.startswith("phase_a_")


def evaluate_challenger_promotion(
    challenger: dict,
    champion: dict | None,
    *,
    allow_no_metrics_initial: bool = False,
) -> tuple[bool, str]:
    """守門判定（純函式，不碰 DB / 檔案）。

    回傳 (approved: bool, reason: str)。
    reason 以 'qc_failed' / 'forecast_diverged' / 'missing_or_invalid_val_rmse' /
    'rmse_regressed: ...' 表示拒絕原因；以 'approved: ...' 表示核准。
    """
    if not isinstance(challenger, dict):
        raise TypeError("challenger must be a dict")

    # (a) QC 必須通過
    if challenger.get("qc_passed") is not True:
        return (False, "qc_failed")

    # (b) 預測不可發散（diverged 必須不為 True；未提供此欄位視為未發散）
    if challenger.get("diverged") is True:
        return (False, "forecast_diverged")

    ch_rmse = _finite_positive(challenger.get("val_rmse"))
    champ_rmse = _finite_positive((champion or {}).get("val_rmse"))

    # (c) challenger 必須有有限正數 val_rmse；唯一例外是明確標示的 Phase A 基準初始化
    if ch_rmse is None:
        if (
            allow_no_metrics_initial
            and champ_rmse is None
            and _is_phase_a_baseline(challenger)
        ):
            return (
                True,
                "approved: phase_a_baseline_initialized (no champion metrics yet, "
                "allow_no_metrics_initial=True)",
            )
        return (
            False,
            "missing_or_invalid_val_rmse: %r (需為有限正數；Phase A 基準初始化需 "
            "allow_no_metrics_initial=True 且明確標示為 Phase A 基準)" % (challenger.get("val_rmse"),),
        )

    # (d) 不退步：challenger.val_rmse 必須 <= champion.val_rmse
    if champ_rmse is not None and ch_rmse > champ_rmse:
        return (
            False,
            "rmse_regressed: challenger_val_rmse=%.6f > champion_val_rmse=%.6f"
            % (ch_rmse, champ_rmse),
        )

    if champ_rmse is None:
        return (
            True,
            "approved: challenger_val_rmse=%.6f (無可比對的 champion 指標，視為基準建立)"
            % ch_rmse,
        )
    return (
        True,
        "approved: challenger_val_rmse=%.6f <= champion_val_rmse=%.6f (no regression)"
        % (ch_rmse, champ_rmse),
    )


# ---------------------------------------------------------------------------
# 唯讀資料來源
# ---------------------------------------------------------------------------
def _read_json(path: Path) -> Any:
    if not path.exists():
        raise FileNotFoundError(f"required file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def read_v2_val_metrics(repo_root: Path) -> dict[int, dict[str, float]]:
    """唯讀 data/research/recovery_lstm_v2/metrics.csv，取 val split 的 RMSE / MAE。"""
    metrics_path = Path(repo_root) / ARTIFACT_DIR_V2 / "metrics.csv"
    if not metrics_path.exists():
        raise FileNotFoundError(f"required file not found: {metrics_path}")
    out: dict[int, dict[str, float]] = {}
    with metrics_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            if (row.get("split") or "").strip().lower() != "val":
                continue
            try:
                horizon = int(row["horizon"])
                rmse = float(row["rmse_pp"])
                mae = float(row["mae_pp"])
            except (KeyError, TypeError, ValueError):
                continue
            out[horizon] = {"val_rmse": rmse, "val_mae": mae}
    missing = [h for h in HORIZONS if h not in out]
    if missing:
        raise ValueError(f"metrics.csv 缺少 val split 紀錄：horizon {missing}")
    return out


def read_v2_config(repo_root: Path) -> dict[str, str]:
    """唯讀 v2 config.json：last_trained_at（generated_at_utc）與 train_data_latest（train 切分末日）。"""
    cfg = _read_json(Path(repo_root) / ARTIFACT_DIR_V2 / "config.json")
    generated_at = cfg.get("generated_at_utc")
    splits = (cfg.get("fixed_config") or {}).get("splits") or {}
    train = splits.get("train") or []
    if not generated_at:
        raise ValueError("config.json 缺少 generated_at_utc")
    if not train:
        raise ValueError("config.json 缺少 fixed_config.splits.train")
    return {"last_trained_at": str(generated_at), "train_data_latest": str(train[-1])}


def read_parks_inference_latest(repo_root: Path) -> dict[str, str]:
    """唯讀 config/parks_config.json：各園區主供應水庫的最新推論日期（latest_date）。"""
    parks_cfg = _read_json(Path(repo_root) / "config" / "parks_config.json")
    out: dict[str, str] = {}
    for park in parks_cfg.get("parks") or []:
        park_id = park.get("park_id")
        if not park_id:
            continue
        reservoirs = park.get("reservoirs") or []
        primary_id = park.get("primary_reservoir_id")
        chosen = None
        for res in reservoirs:
            if primary_id is not None and res.get("reservoir_id") == primary_id:
                chosen = res
                break
        if chosen is None:
            for res in reservoirs:
                if "主供應" in str(res.get("role") or ""):
                    chosen = res
                    break
        if chosen is None and reservoirs:
            dated = [r for r in reservoirs if r.get("latest_date")]
            if dated:
                chosen = max(dated, key=lambda r: str(r.get("latest_date")))
        if chosen is None or not chosen.get("latest_date"):
            continue
        out[str(park_id)] = str(chosen["latest_date"])
    return out


def query_weather_daily_latest() -> str | None:
    """查 automation.weather_daily 最新觀測日（僅作參考，不寫入 registry）。"""
    out = run_psql(
        "SELECT COALESCE(MAX(obs_date)::text, '') FROM automation.weather_daily;"
    ).strip()
    return out or None


# ---------------------------------------------------------------------------
# 初始 champion 登錄
# ---------------------------------------------------------------------------
def build_frozen_champion_rows(repo_root: Path) -> tuple[list[dict], dict[str, Any]]:
    """組出 6 筆初始 champion 記錄（尚未寫入 DB）。"""
    metrics = read_v2_val_metrics(repo_root)
    v2cfg = read_v2_config(repo_root)
    inf_latest = read_parks_inference_latest(repo_root)

    rows: list[dict] = []
    for horizon in HORIZONS:
        rows.append(
            {
                "park_id": "hsinchu",
                "horizon": horizon,
                "model_version": HSINCHU_FROZEN_VERSION,
                "role": "champion",
                "last_trained_at": v2cfg["last_trained_at"],
                "train_data_latest": v2cfg["train_data_latest"],
                "inference_data_latest": inf_latest.get("hsinchu"),
                "val_rmse": metrics[horizon]["val_rmse"],
                "val_mae": metrics[horizon]["val_mae"],
                "qc_passed": True,
                "promoted_reason": HSINCHU_FROZEN_REASON,
                "artifact_path": f"{ARTIFACT_DIR_V2}/model_lstm_h{horizon}.h5",
            }
        )

    for park_id in ("central", "southern"):
        for horizon in HORIZONS:
            rows.append(
                {
                    "park_id": park_id,
                    "horizon": horizon,
                    "model_version": PHASE_A_VERSION,
                    "role": "champion",
                    "last_trained_at": PHASE_A_LAST_TRAINED_AT,
                    "train_data_latest": PHASE_A_TRAIN_DATA_LATEST,
                    "inference_data_latest": inf_latest.get(park_id),
                    "val_rmse": None,
                    "val_mae": None,
                    "qc_passed": True,
                    "promoted_reason": PHASE_A_REASON,
                    "artifact_path": None,
                }
            )

    meta = {
        "v2_metrics_source": f"{ARTIFACT_DIR_V2}/metrics.csv (split=val)",
        "v2_config_source": f"{ARTIFACT_DIR_V2}/config.json",
        "parks_config_source": "config/parks_config.json",
        "v2_last_trained_at": v2cfg["last_trained_at"],
        "v2_train_data_latest": v2cfg["train_data_latest"],
        "inference_data_latest": inf_latest,
        "notes": (
            "Phase A 基準未留存精確訓練時戳，last_trained_at 以 train_data_latest"
            f"={PHASE_A_TRAIN_DATA_LATEST} 當日 00:00Z 作保守代表值；Phase A 無模型檔，"
            "artifact_path 為 NULL。"
        ),
    }
    return rows, meta


def upsert_model_registry(rows: list[dict]) -> list[dict]:
    """以 BEGIN; ... COMMIT; 交易把 rows 冪等 upsert 進 risk.model_registry。

    payload 以 JSON（json_populate_recordset）傳遞，值全部來自程式端，不做字串拼接。
    回傳交易內 upsert 後的實際紀錄。
    """
    if not rows:
        return []
    payload = json.dumps(rows, ensure_ascii=False, allow_nan=False)
    sql = """
BEGIN;
CREATE TEMPORARY TABLE _mrg_payload (
    park_id TEXT NOT NULL,
    horizon INT NOT NULL,
    model_version TEXT NOT NULL,
    role TEXT NOT NULL,
    last_trained_at TIMESTAMPTZ NOT NULL,
    train_data_latest DATE NOT NULL,
    inference_data_latest DATE,
    val_rmse DOUBLE PRECISION,
    val_mae DOUBLE PRECISION,
    qc_passed BOOLEAN NOT NULL,
    promoted_reason TEXT,
    artifact_path TEXT
) ON COMMIT DROP;

INSERT INTO _mrg_payload
SELECT * FROM json_populate_recordset(
    NULL::pg_temp._mrg_payload,
    {payload}
);

INSERT INTO risk.model_registry AS t (
    park_id, horizon, model_version, role, last_trained_at, train_data_latest,
    inference_data_latest, val_rmse, val_mae, qc_passed, promoted_reason, artifact_path
)
SELECT park_id, horizon, model_version, role, last_trained_at, train_data_latest,
       inference_data_latest, val_rmse, val_mae, qc_passed, promoted_reason, artifact_path
FROM _mrg_payload
ON CONFLICT (park_id, horizon, model_version) DO UPDATE SET
    role = EXCLUDED.role,
    last_trained_at = EXCLUDED.last_trained_at,
    train_data_latest = EXCLUDED.train_data_latest,
    inference_data_latest = EXCLUDED.inference_data_latest,
    val_rmse = EXCLUDED.val_rmse,
    val_mae = EXCLUDED.val_mae,
    qc_passed = EXCLUDED.qc_passed,
    promoted_reason = EXCLUDED.promoted_reason,
    artifact_path = EXCLUDED.artifact_path;

SELECT json_build_object(
    'rows', COALESCE(json_agg(t ORDER BY t.park_id, t.horizon, t.model_version), '[]'::json)
)
FROM (
    SELECT r.park_id, r.horizon, r.model_version, r.role,
           r.last_trained_at::text AS last_trained_at,
           r.train_data_latest::text AS train_data_latest,
           r.inference_data_latest::text AS inference_data_latest,
           r.val_rmse, r.val_mae, r.qc_passed, r.promoted_reason, r.artifact_path
    FROM risk.model_registry r
    JOIN _mrg_payload p
      ON r.park_id = p.park_id
     AND r.horizon = p.horizon
     AND r.model_version = p.model_version
) t;
COMMIT;
""".format(payload=sql_lit(payload))
    out = _query_json(sql)
    return out.get("rows", []) if isinstance(out, dict) else []


def register_frozen_champions(repo_root: Path) -> dict:
    """登錄 6 筆初始 champion（冪等 upsert），回傳摘要與實際寫入的紀錄。"""
    repo_root = Path(repo_root)
    rows, meta = build_frozen_champion_rows(repo_root)
    weather_latest = query_weather_daily_latest()
    written = upsert_model_registry(rows)
    return {
        "ok": True,
        "table": "risk.model_registry",
        "registered_count": len(written),
        "rows": written,
        "weather_daily_latest": weather_latest,
        "sources": meta,
    }


# ---------------------------------------------------------------------------
# 讀取 registry
# ---------------------------------------------------------------------------
def list_model_registry() -> list[dict]:
    """列出 risk.model_registry 所有紀錄。"""
    sql = """
SELECT COALESCE(json_agg(t ORDER BY t.park_id, t.horizon, t.model_version), '[]'::json)
FROM (
    SELECT r.model_id, r.park_id, r.horizon, r.model_version, r.role,
           r.last_trained_at::text AS last_trained_at,
           r.train_data_latest::text AS train_data_latest,
           r.inference_data_latest::text AS inference_data_latest,
           r.val_rmse, r.val_mae, r.qc_passed, r.promoted_reason, r.artifact_path,
           r.created_at::text AS created_at
    FROM risk.model_registry r
) t;
"""
    result = _query_json(sql)
    return result if isinstance(result, list) else []


# ---------------------------------------------------------------------------
# 守門模擬（純邏輯，完全不碰資料庫）
# ---------------------------------------------------------------------------
def simulate_gate() -> dict:
    """以內建範例跑守門邏輯，輸出各情境的 (approved, reason)。"""
    champion = {
        "park_id": "hsinchu",
        "horizon": 7,
        "model_version": HSINCHU_FROZEN_VERSION,
        "role": "champion",
        "val_rmse": 4.187866278769,
        "val_mae": 3.0694288501224003,
        "qc_passed": True,
    }
    cases = [
        (
            "qc_failed_challenger",
            {
                "park_id": "hsinchu",
                "horizon": 7,
                "model_version": "recovery_lstm_v3_cleaned",
                "role": "challenger",
                "qc_passed": False,
                "diverged": False,
                "val_rmse": 3.9,
            },
            champion,
            False,
        ),
        (
            "rmse_regressed_challenger",
            {
                "park_id": "hsinchu",
                "horizon": 7,
                "model_version": "recovery_lstm_v3_cleaned",
                "role": "challenger",
                "qc_passed": True,
                "diverged": False,
                "val_rmse": 5.5,
            },
            champion,
            False,
        ),
        (
            "improved_and_qc_passed_challenger",
            {
                "park_id": "hsinchu",
                "horizon": 7,
                "model_version": "recovery_lstm_v3_cleaned",
                "role": "challenger",
                "qc_passed": True,
                "diverged": False,
                "val_rmse": 3.8,
            },
            champion,
            False,
        ),
        (
            "forecast_diverged_challenger",
            {
                "park_id": "hsinchu",
                "horizon": 7,
                "model_version": "recovery_lstm_v3_cleaned",
                "role": "challenger",
                "qc_passed": True,
                "diverged": True,
                "val_rmse": 3.8,
            },
            champion,
            False,
        ),
        (
            "phase_a_baseline_initialization",
            {
                "park_id": "central",
                "horizon": 7,
                "model_version": PHASE_A_VERSION,
                "role": "champion",
                "qc_passed": True,
                "diverged": False,
                "val_rmse": None,
                "is_phase_a_baseline": True,
            },
            None,
            True,
        ),
    ]

    results = []
    for name, challenger, champ, allow_initial in cases:
        approved, reason = evaluate_challenger_promotion(
            challenger, champ, allow_no_metrics_initial=allow_initial
        )
        results.append(
            {
                "case": name,
                "challenger": challenger,
                "champion": champ,
                "allow_no_metrics_initial": allow_initial,
                "approved": approved,
                "reason": reason,
            }
        )
    return {
        "ok": True,
        "db_touched": False,
        "note": "守門模擬僅呼叫純函式 evaluate_challenger_promotion，未連線資料庫。",
        "results": results,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_json(payload: Any) -> None:
    # 直接寫入 stdout.buffer，避免 Windows 文字層加上 BOM，讓輸出可被 json.loads 直接解析
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    buf = getattr(sys.stdout, "buffer", None)
    if buf is None:
        print(data)
        return
    buf.write(data.encode("utf-8"))
    buf.write(b"\n")
    buf.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="model_registry_gate.py",
        description=(
            "模型守門 CLI（選項 A）：Champion vs Challenger 接班 + 初始 champion 登錄。"
        ),
    )
    parser.add_argument(
        "--init-frozen-champions",
        action="store_true",
        help="登錄 6 筆初始 champion（冪等 upsert 至 risk.model_registry）",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="列出 risk.model_registry 所有紀錄（JSON）",
    )
    parser.add_argument(
        "--simulate-gate",
        action="store_true",
        help="以內建範例模擬守門判定並印出 JSON（不碰資料庫）",
    )
    parser.add_argument(
        "--repo-root",
        default=str(REPO_ROOT_DEFAULT),
        help=f"專案根目錄（預設 {REPO_ROOT_DEFAULT}）",
    )
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:  # pragma: no cover - 環境不支援時忽略
                pass

    did_something = False
    try:
        if args.simulate_gate:
            did_something = True
            _print_json(simulate_gate())

        if args.init_frozen_champions:
            did_something = True
            _print_json(register_frozen_champions(Path(args.repo_root)))

        if args.list:
            did_something = True
            _print_json(list_model_registry())
    except (RuntimeError, FileNotFoundError, ValueError, TypeError) as exc:
        print(f"[model_registry_gate] ERROR: {exc}", file=sys.stderr)
        return 1

    if not did_something:
        parser.print_help()
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
