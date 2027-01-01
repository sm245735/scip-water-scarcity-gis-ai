"""Watershed-only backtest on v4's common target dates. Run with --dry-run first."""

import argparse
from datetime import datetime
import io
import json
import os
from pathlib import Path
from statistics import NormalDist
import subprocess
import sys
from uuid import uuid4

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import r2_score

sys.dont_write_bytecode = True
if __package__:
    from . import run_v4_ensemble_autogluon as v4
else:
    import run_v4_ensemble_autogluon as v4

ROOT = Path(__file__).resolve().parents[2]
OUT = v4.ROOT / "v5_watershed_only_20270101"
MODELS = Path(r"D:\master_thesis\04. 暫存\ag_models_v5")
IDS = {"hsinchu": 23, "central": 106, "southern": 39}
STATION_SETS_V5 = {
    "hsinchu": ["72D080", "C0D550", "C1D410", "C1D420"],
    "central": ["C1E511", "C1E451", "C1E461"],
    "southern": ["C1M400", "C0M800", "C1M390", "C0M820"],
}
STATION_SETS_V4 = {
    "hsinchu": ["C0D580", "C0D550", "72D080", "C1D410", "C1D420"],
    "central": ["C0F9L0", "C0F9Q0", "C0F9M0", "C1E511", "C1E691"],
    "southern": ["C0X240", "C0O840", "C0M800", "C1M400", "C1O870"],
}
VARS = ["pp01", "tx01", "tx02", "rh01", "wd01", "ps01"]
VAL, TEST, LABEL = v4.VAL, v4.TEST, v4.LABEL


def database():
    env = {}
    for line in (ROOT / ".env.recovery").read_text(encoding="utf-8-sig").splitlines():
        key, _, value = line.partition("=")
        if key.strip().startswith("RECOVERY_DB_"):
            env[key.strip()] = value.strip().strip("'\"")
    if not env.get("RECOVERY_DB_PASSWORD"):
        raise SystemExit("Missing RECOVERY_DB_PASSWORD in .env.recovery")
    config = dict(host=env.get("RECOVERY_DB_HOST", "127.0.0.1"),
                  port=env.get("RECOVERY_DB_PORT", "55432"),
                  user=env.get("RECOVERY_DB_USER", "thesis"),
                  dbname=env.get("RECOVERY_DB_NAME", "thesis_recovery"),
                  password=env["RECOVERY_DB_PASSWORD"])
    try:
        import psycopg as driver
    except ImportError:
        try:
            import psycopg2 as driver
        except ImportError:
            driver = None

    def query(sql):
        try:
            if driver:
                conn = driver.connect(**config, connect_timeout=10,
                                      options="-c default_transaction_read_only=on")
                try:
                    with conn.cursor() as cur:
                        cur.execute(sql)
                        return pd.DataFrame(cur.fetchall(), columns=[c[0] for c in cur.description])
                finally:
                    conn.close()
            # Same local Compose service as build_v3_snapshot. Internal port is 5432.
            cmd = ["docker", "exec", "-i", "-e", "PGPASSWORD", "-e", "PGOPTIONS",
                   "thesis-recovery-db-1", "psql", "-X", "-w", "-h", "127.0.0.1",
                   "-U", config["user"], "-d", config["dbname"], "-v", "ON_ERROR_STOP=1",
                   "--csv"]
            proc = subprocess.run(cmd, input=sql + ";", capture_output=True, check=True,
                                  encoding="utf-8", timeout=300,
                                  env=dict(os.environ, PGPASSWORD=config["password"],
                                           PGOPTIONS="-c default_transaction_read_only=on"))
            return pd.read_csv(io.StringIO(proc.stdout))
        except Exception as exc:
            backend = driver.__name__ if driver else "Docker psql (or install psycopg[binary])"
            raise SystemExit(f"{backend}: {type(exc).__name__}. Check recovery DB, "
                             ".env.recovery, weather tables and SELECT privileges.") from None
    return query


def weather(query, table, stations, calendar):
    # All SQL literals originate from fixed station lists and parsed snapshot dates.
    ids = ",".join(f"'{s}'" for s in stations)
    fields = "stno, obs_date, " + ", ".join(VARS)
    sources = ["automation.weather_daily", table]
    sql = " UNION ALL ".join(
        f"SELECT {fields}, {rank} AS priority FROM {source} WHERE stno IN ({ids}) "
        f"AND obs_date BETWEEN DATE '{calendar[0].date()}' AND DATE '{calendar[-1].date()}'"
        for rank, source in enumerate(sources)
    )
    raw = query(sql)
    raw["obs_date"] = pd.to_datetime(raw.obs_date)
    for col in VARS:
        raw[col] = pd.to_numeric(raw[col].astype(str).str.lstrip("*"), errors="coerce")
    raw = raw.replace([np.inf, -np.inf], np.nan)
    keys = ["stno", "obs_date"]
    if raw.duplicated(keys + ["priority"]).any():
        raise ValueError("Duplicate station-day within a single weather source")
    # First non-null per variable, restricted to the same station and observation date.
    merged = raw.sort_values("priority").groupby(keys)[VARS].first().reset_index()
    coverage = {}
    for st in stations:
        rows = merged.loc[merged.stno == st]
        dates = rows.obs_date
        counts = raw.loc[raw.stno == st, "priority"].value_counts()
        coverage[st] = dict(
            n_rows=len(rows), source_rows={s: int(counts.get(i, 0)) for i, s in enumerate(sources)},
            first_date=str(dates.min().date()) if len(rows) else None,
            last_date=str(dates.max().date()) if len(rows) else None,
            rain_non_null=int(rows.pp01.count()), valid_by_variable=rows[VARS].count().to_dict(),
            covers_train=(dates < VAL).any(), covers_val=((dates >= VAL) & (dates < TEST)).any(),
            covers_test=(dates >= TEST).any(),
        )
    groups = merged.groupby("obs_date")[VARS]
    daily = groups.mean().round(3).reindex(calendar).add_suffix("_avg")
    counts = groups.count().reindex(calendar, fill_value=0)
    for col in VARS:
        name = "rain" if col == "pp01" else col
        daily[f"{name}_station_count"] = counts[col]
    return daily, coverage


def snapshot(park):
    df = pd.read_csv(v4.SOURCE / "snapshot" / v4.PARKS[park], parse_dates=["date"],
                     usecols=["date", "storage", "strict_target_usable", "oni_asof"])
    df = df.set_index("date", verify_integrity=True).sort_index().asfreq("D")
    storage = df.storage.where(df.strict_target_usable.eq(True)).replace(
        [np.inf, -np.inf], np.nan
    )
    df = df.loc[:storage.last_valid_index()]
    s = storage.loc[df.index]
    x = pd.DataFrame({"storage_t": s})
    for lag in (1, 2, 3, 5, 7, 14, 21, 30):
        x[f"storage_lag_{lag}"] = s.shift(lag)
    for days in (7, 14, 30):
        roll = s.rolling(days)
        for stat in ("mean", "std", "min", "max"):
            x[f"storage_{stat}_{days}"] = roll.agg(stat)
    for days in (1, 7, 14, 30):
        x[f"delta_{days}d"] = s.diff(days)
    angle = 2 * np.pi * (df.index.dayofyear - 1) / 365.25
    x["doy_sin"], x["doy_cos"], x["month"] = np.sin(angle), np.cos(angle), df.index.month
    if "oni_asof" in df:
        x["oni_asof"] = df.oni_asof
    return x.replace([np.inf, -np.inf], np.nan)


def features(x, daily):
    x = x.join(daily.shift(1).add_suffix("_lag1"))
    for days in (7, 14):
        x[f"rain_sum_{days}"] = x.pp01_avg_lag1.rolling(days, min_periods=1).sum()
    return x


def metrics(y, pred):
    return dict(**v4.metrics(y, pred), r2=r2_score(y, pred))


def prepare(park, h, x, old):
    # v3 predictions supply only the historical cohort, never v5 inputs or forecasts.
    val, test = v4.common_predictions(park, h)
    data = x.assign(target_storage=x.storage_t.shift(-h))
    data.index = (x.index + pd.Timedelta(days=h)).rename("target_date")
    data = data.dropna(subset=["storage_t", LABEL])
    # Target-date partitions overlap in origin time. Purge unknown labels at both edges.
    offset = pd.Timedelta(days=h)
    train_end = min(VAL - pd.Timedelta(days=1), val.index.min() - offset)
    final_end = min(TEST - pd.Timedelta(days=1), data.index[data.index >= TEST].min() - offset)
    train = data.loc[:train_end]
    for aligned in (val, test):
        np.testing.assert_allclose(data.loc[aligned.index, LABEL], aligned.actual, atol=1e-6, rtol=0)
        np.testing.assert_allclose(data.loc[aligned.index, "storage_t"], aligned.persistence,
                                   atol=1e-6, rtol=0)
    if len(val) != old["n_common_val"] or len(test) != old["ag_common_test"]["n"]:
        raise ValueError("v4 cohort mismatch")
    np.testing.assert_allclose(v4.rmse(test.persistence - test.actual),
                               old["base_models"]["persistence"]["rmse_pp"])
    imputer = SimpleImputer(strategy="median", keep_empty_features=True).fit(train[x.columns])

    def transform(frame):
        return pd.DataFrame(imputer.transform(frame[x.columns]), index=frame.index, columns=x.columns)

    filled = transform(data)
    filled[LABEL] = data[LABEL]
    return filled, val.index, test.index, transform(x.tail(1)), train_end, final_end


def experiment(park, h, x, prepared, limit):
    data, vi, ti, latest, train_end, final_end = prepared
    train = data.loc[:train_end]
    n_common = len(vi)
    vi = vi[vi <= final_end]
    if len(vi) < 2:
        raise ValueError("Insufficient validation dates before first test origin")
    evaluation = data.loc[data.index >= TEST]
    cols = x.columns
    yv, yt = data.loc[vi, LABEL], data.loc[ti, LABEL]
    preds = data.loc[vi.union(ti), ["storage_t"]].rename(columns={"storage_t": "persistence"})
    models = {
        "ridge": make_pipeline(StandardScaler(), Ridge()),
        "random_forest": RandomForestRegressor(n_estimators=200, max_depth=10,
                                               min_samples_leaf=5, random_state=42, n_jobs=1),
        "hist_gbdt": HistGradientBoostingRegressor(random_state=42, early_stopping=False),
    }
    for name, estimator in models.items():
        estimator.fit(train[cols], train[LABEL])
        preds[name] = estimator.predict(data.loc[preds.index, cols]).clip(0, 100)
    scores = preds.loc[vi].apply(lambda p: v4.rmse(p - yv))
    vote = v4.weights(scores)
    ens = preds @ vote
    ens_score = v4.rmse(ens.loc[vi] - yv)
    run = MODELS / f"{park}_d{h}" / uuid4().hex
    calibration = v4.fit(train, run / "calibration", limit / 2)
    ag_val = v4.predict(calibration, data.loc[vi, cols])
    del calibration
    ag_score = v4.rmse(ag_val - yv)
    blend = v4.weights({"ensemble": ens_score, "autogluon": ag_score})
    sigma = float((yv - blend.ensemble * ens.loc[vi] - blend.autogluon * ag_val).std(ddof=1))
    final = v4.fit(data.loc[:final_end], run / "final", limit / 2)
    ag = v4.predict(final, evaluation[cols])
    common = metrics(yt, ag.loc[ti])
    board = final.leaderboard(evaluation.reset_index(drop=True), silent=True)
    board = board.reindex(columns=["model", "score_val", "score_test", "fit_time"]).head().copy()
    for col in ("score_val", "score_test"):
        board[col] = board[col].abs()

    # All six v4 live decisions used the ridge/RF fallback. Recreate it only after scoring.
    live = {
        "ridge": make_pipeline(StandardScaler(), Ridge()),
        "random_forest": RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=1),
    }
    live_weights = v4.weights(scores.loc[list(live)])
    e = sum(live_weights[name] * model.fit(data[cols], data[LABEL]).predict(latest).clip(0, 100)[0]
            for name, model in live.items())
    a = float(v4.predict(final, latest).iloc[0])
    forecast = blend.ensemble * e + blend.autogluon * a
    origin = latest.index[0]
    return dict(
        reservoir_id=IDS[park], n_train=len(train), n_common_val=n_common,
        n_val_used=len(vi), train_label_cutoff=str(train_end.date()),
        validation_and_refit_cutoff=str(final_end.date()),
        base_models={m: dict(**metrics(yt, preds.loc[ti, m]), val_rmse_pp=scores[m],
                             weight=vote[m]) for m in preds},
        mean_vote=metrics(yt, preds.loc[ti].mean(axis=1)),
        weighted_ensemble=dict(**metrics(yt, ens.loc[ti]), val_rmse_pp=ens_score),
        ag_all_test=metrics(evaluation[LABEL], ag), ag_common_test=common,
        autogluon_tabular=dict(**common, val_rmse_pp=ag_score), ag_val_rmse_pp=ag_score,
        model_directory=str(run), selected_model=final.model_best,
        leaderboard_top5=board.to_dict("records"),
        latest_decision=dict(
            origin_date=str(origin.date()), target_date=str((origin + pd.Timedelta(days=h)).date()),
            latest_actual_storage_pct=latest.storage_t.iloc[0],
            ensemble_source="snapshot_ridge_rf_fallback", ensemble_pred_pct=e,
            autogluon_pred_pct=a, blend_weights=blend.to_dict(), final_pred_pct=forecast,
            consensus_diff_pp=abs(e-a), sigma_val_pp=sigma,
            est_prob_lt30_pct=100 * NormalDist().cdf((30-forecast)/max(sigma, 3.0)),
            probability_method="Heuristic Gaussian estimate using 2023 four-model blend residuals",
        ),
    )


def candidates(task):
    return {**task["base_models"], "weighted_ensemble": task["weighted_ensemble"],
            "autogluon_tabular": dict(**task["ag_common_test"], val_rmse_pp=task["ag_val_rmse_pp"])}


def compare(key, old, new):
    row = key.copy()
    for version, task in (("v4", old), ("v5", new)):
        models = candidates(task)
        best = min(models, key=lambda m: models[m]["val_rmse_pp"])
        row[f"{version}_best_model"] = best
        for tag, name in [("best", best), ("ag", "autogluon_tabular"),
                          ("ensemble", "weighted_ensemble"), ("persistence", "persistence")]:
            row[f"{version}_{tag}_test_rmse"] = models[name]["rmse_pp"]
    for tag in ("best", "ag", "ensemble"):
        row[f"delta_{tag}_rmse"] = row[f"v5_{tag}_test_rmse"] - row[f"v4_{tag}_test_rmse"]
    delta = row["delta_best_rmse"]
    row["winner"] = "tie" if abs(delta) <= 1e-9 else ("v5" if delta < 0 else "v4")
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Check DB and cohorts without training or writes")
    parser.add_argument("--time-limit", type=int, default=45, help="Total AutoGluon seconds per task")
    args = parser.parse_args()
    if args.time_limit <= 0:
        parser.error("--time-limit must be positive")
    baseline = json.loads((v4.OUT / "v4_ensemble_summary.json").read_text(encoding="utf-8"))
    query = database()
    exists = query("SELECT to_regclass('recovery.weather_daily') IS NOT NULL AS present")
    table = ("recovery.weather_daily" if str(exists.iloc[0, 0]).lower() in ("true", "t", "1")
             else "recovery.weather")
    summary = dict(
        version="v5_watershed_only", created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        station_sets_v5=STATION_SETS_V5, station_sets_v4=STATION_SETS_V4,
        station_changes={}, station_coverage={}, parks={}, ablation_vs_v4=[],
        time_limit_per_task=args.time_limit, time_limit_per_fit=args.time_limit / 2,
        metadata=dict(
            station_basis="Fixed WRA RESERVOIR.zip watershed lists supplied for task 2B",
            weather_sources=["automation.weather_daily", table],
            aggregation="First non-null per station-day-variable in source order. Available means "
                        "and counts lagged one day. Coverage within each snapshot by observation date.",
            protocol="Target dates through 2022 train, 2023 validation, 2024 onward test. "
                     "Train-only medians. Cap train labels at first common validation origin, "
                     "validation and final AG labels at first all-test origin. v4 common test dates.",
            selection="Lowest common validation RMSE among four base models, weighted ensemble and AG. "
                      "Test RMSE in pp, equal task weights, tie tolerance 1e-9 pp.",
            limitations="v4 used LSTM, v3 base windows, stricter weather completeness and recovery "
                        "priority. v5 uses HistGBDT, v4 AG features plus station counts and automation "
                        "priority and origin-safe cutoffs. Historical comparison cannot isolate station effects alone.",
            v4_time_limit_per_fit=baseline["time_limit_per_fit"],
        ),
    )
    leaderboard = []
    for park, stations in STATION_SETS_V5.items():
        prior = set(STATION_SETS_V4[park])
        summary["station_changes"][park] = dict(removed_peripheral=sorted(prior - set(stations)),
                                                added_inside=sorted(set(stations) - prior))
        x = snapshot(park)
        daily, coverage = weather(query, table, stations, x.index)
        summary["station_coverage"][park] = coverage
        print(park, table, {s: c["rain_non_null"] for s, c in coverage.items()}, flush=True)
        if not daily.loc[daily.index < VAL, "rain_station_count"].any():
            raise SystemExit(f"No training rain for {park}. Check backfill.")
        x = features(x, daily)
        summary["parks"][park] = {}
        for h in (7, 14):
            horizon = f"d{h}"
            old = baseline["parks"][park][horizon]
            prepared = prepare(park, h, x, old)
            print(park, horizon, "common val/test", len(prepared[1]), len(prepared[2]), flush=True)
            if args.dry_run:
                continue
            task = experiment(park, h, x, prepared, args.time_limit)
            summary["parks"][park][horizon] = task
            key = dict(park=park, reservoir_id=IDS[park], horizon=horizon)
            for name, stats in candidates(task).items():
                leaderboard.append(dict(**key, model=name, **stats))
            summary["ablation_vs_v4"].append(compare(key, old, task))
    if args.dry_run:
        return
    rows = pd.DataFrame(summary["ablation_vs_v4"])
    summary["ablation_summary"] = dict(
        n_tasks=len(rows), v5_wins=(rows.winner == "v5").sum(), v4_wins=(rows.winner == "v4").sum(),
        ties=(rows.winner == "tie").sum(),
        **{f"mean_{col}": rows[col].mean() for col in rows if col.endswith("_rmse")},
    )
    payload = json.dumps(v4.clean(summary), ensure_ascii=False, allow_nan=False, indent=2)
    OUT.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(leaderboard).to_csv(OUT / "v5_leaderboard.csv", index=False)
    rows.to_csv(OUT / "v5_ablation_vs_v4.csv", index=False)
    (OUT / "v5_watershed_summary.json").write_text(payload, encoding="utf-8")


if __name__ == "__main__":
    main()
