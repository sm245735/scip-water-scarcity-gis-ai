"""Run sequential v4 experiments. Each horizon uses two independent fit budgets."""

import argparse
import json
import math
from pathlib import Path
import random
from statistics import NormalDist
from uuid import uuid4

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[2] / "data" / "research"
SOURCE = ROOT / "v3_20261227"
OUT = ROOT / "v4_ensemble_20261231"
MODELS = Path(r"D:\master_thesis\04. 暫存\ag_models_v4")
PARKS = {
    "hsinchu": "daily_hsinchu_bao2_strict.csv",
    "central": "daily_central_liyutan.csv",
    "southern": "daily_southern_zengwen.csv",
}
BASE = ["persistence", "ridge", "random_forest", "lstm"]
LABEL = "target_storage"
VAL = pd.Timestamp("2023-01-01")
TEST = pd.Timestamp("2024-01-01")


def snapshot(park):
    df = pd.read_csv(SOURCE / "snapshot" / PARKS[park], parse_dates=["date"])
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
    for col in df.filter(regex="_avg$"):
        x[f"{col}_lag1"] = df[col].shift(1)
    if "pp01_avg" in df:
        for days in (7, 14):
            x[f"rain_sum_{days}"] = x.pp01_avg_lag1.rolling(days, min_periods=1).sum()
    return x.replace([np.inf, -np.inf], np.nan)


def common_predictions(park, horizon):
    df = pd.read_csv(SOURCE / "models" / park / "predictions.csv",
                     parse_dates=["target_date", "origin_date"])
    df = df.loc[(df.park == park) & (df.horizon == horizon) & df.model.isin(BASE)]
    df = df.loc[df.target_date >= VAL]
    expected = np.where(df.target_date < TEST, "val", "test")
    if (df.split != expected).any() or not (
        df.target_date - df.origin_date == pd.Timedelta(days=horizon)
    ).all():
        raise ValueError(f"Inconsistent v3 dates for {park} d{horizon}")
    wide = df.pivot(index=["split", "target_date", "origin_date", "actual"],
                    columns="model", values="pred")[BASE].reset_index()
    wide = wide.loc[np.isfinite(wide[BASE + ["actual"]]).all(axis=1)]
    wide = wide.set_index("target_date", verify_integrity=True).sort_index()
    val, test = wide.loc[wide.index < TEST], wide.loc[wide.index >= TEST]
    if len(val) < 2 or test.empty:
        raise ValueError(f"Insufficient aligned predictions for {park} d{horizon}")
    return val, test


def rmse(errors):
    return float(np.sqrt(np.mean(np.square(np.asarray(errors)))))


def weights(scores):
    inv = 1 / pd.Series(scores, dtype=float).clip(lower=1e-6)
    return inv / inv.sum()


def metrics(actual, pred):
    y = np.asarray(actual, dtype=float)
    err = np.asarray(pred, dtype=float) - y
    nz = y != 0
    return dict(n=len(y), mae_pp=np.abs(err).mean(), rmse_pp=rmse(err),
                mape_pct=100 * np.abs(err[nz] / y[nz]).mean() if nz.any() else None)


def fit(frame, path, limit):
    from autogluon.tabular import TabularPredictor

    random.seed(42)
    np.random.seed(42)
    predictor = TabularPredictor(label=LABEL, eval_metric="root_mean_squared_error",
                                 problem_type="regression", path=str(path))
    return predictor.fit(
        frame.reset_index(drop=True), presets="medium_quality", time_limit=limit,
        num_bag_folds=5, num_stack_levels=1, verbosity=1, num_cpus=1,
        ag_args_ensemble={"fold_fitting_strategy": "sequential_local"},
    )


def predict(model, features):
    values = np.asarray(model.predict(features), dtype=float)
    if not np.isfinite(values).all():
        raise ValueError("Non-finite AutoGluon prediction")
    return pd.Series(values.clip(0, 100), index=features.index)


def live_vote(park, h, latest, history, scores):
    path = SOURCE / "models" / "latest_forecast" / f"{park}.csv"
    target = latest.index[0] + pd.Timedelta(days=h)
    pair = ["ridge", "lstm"]
    if path.exists():
        df = pd.read_csv(path, parse_dates=["date"])
        rows = df.loc[(df.date == target) & (df.horizon == h) & df.model.isin(pair)]
        if len(rows) == 2 and rows.model.nunique() == 2 and np.isfinite(rows.pred).all():
            preds = rows.set_index("model").pred.clip(0, 100)
            return float(preds @ weights(scores.loc[pair])), "v3_ridge_lstm"

    # Fit only on observations known at the live origin. Never used in backtests.
    from sklearn.ensemble import RandomForestRegressor
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import Ridge
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    models = {
        "ridge": make_pipeline(StandardScaler(), Ridge()),
        "random_forest": RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=1),
    }
    preds = {}
    for name, estimator in models.items():
        pipe = make_pipeline(SimpleImputer(strategy="median"), estimator)
        pipe.fit(history.drop(columns=LABEL), history[LABEL])
        preds[name] = np.clip(pipe.predict(latest)[0], 0, 100)
    return float(pd.Series(preds) @ weights(scores.loc[list(models)])), "snapshot_ridge_rf_fallback"


def experiment(park, h, x, limit):
    val, test = common_predictions(park, h)
    scores = pd.Series({m: rmse(val[m] - val.actual) for m in BASE})
    vote = weights(scores)
    val_vote = val[BASE] @ vote
    ens_score = rmse(val_vote - val.actual)
    result = {
        "n_common_val": len(val),
        "base_models": {
            m: dict(**metrics(test.actual, test[m]), val_rmse_pp=scores[m], weight=vote[m])
            for m in BASE
        },
        "mean_vote": metrics(test.actual, test[BASE].mean(axis=1)),
        "weighted_ensemble": dict(**metrics(test.actual, test[BASE] @ vote),
                                  val_rmse_pp=ens_score),
    }

    # Shift on the complete daily calendar before dropping missing observations.
    data = x.assign(target_storage=x.storage_t.shift(-h))
    data.index = (x.index + pd.Timedelta(days=h)).rename("target_date")
    data = data.dropna(subset=["storage_t", LABEL])
    train = data.loc[data.index < VAL]
    development = data.loc[data.index < TEST]
    evaluation = data.loc[data.index >= TEST]
    for aligned in (val, test):
        np.testing.assert_allclose(data.loc[aligned.index, LABEL], aligned.actual,
                                   rtol=0, atol=1e-6)

    tag = f"{park}_d{h}"
    run = MODELS / tag / uuid4().hex
    # Random bagging OOF scores are not chronological validation estimates.
    calibration = fit(train, run / "calibration", limit)
    ag_val = predict(calibration, data.loc[val.index, x.columns])
    ag_score = rmse(ag_val - val.actual)
    blend = weights({"ensemble": ens_score, "autogluon": ag_score})
    residual = val.actual - blend.ensemble * val_vote - blend.autogluon * ag_val
    sigma = float(residual.std(ddof=1))
    del calibration

    model = fit(development, run / "final", limit)
    predictions = predict(model, evaluation[x.columns])
    result["ag_all_test"] = metrics(evaluation[LABEL], predictions)
    result["ag_common_test"] = metrics(test.actual, predictions.loc[test.index])
    result["ag_val_rmse_pp"] = ag_score
    result["model_directory"] = str(run)
    result["selected_model"] = model.model_best
    board = model.leaderboard(evaluation.reset_index(drop=True), silent=True)
    board = board.reindex(columns=["model", "score_val", "score_test", "fit_time"]).copy()
    for col in ("score_val", "score_test"):
        board[col] = board[col].abs()
    board.to_csv(OUT / f"{tag}_autogluon_leaderboard.csv", index=False)
    result["leaderboard_top5"] = board.head(5).to_dict("records")

    latest = x.tail(1)
    origin = latest.index[0]
    ens, source = live_vote(park, h, latest, data, scores)
    ag = float(predict(model, latest).iloc[0])
    final = blend.ensemble * ens + blend.autogluon * ag
    result["latest_decision"] = dict(
        origin_date=origin.date().isoformat(),
        target_date=(origin + pd.Timedelta(days=h)).date().isoformat(),
        latest_actual_storage_pct=latest.storage_t.iloc[0],
        ensemble_source=source, ensemble_pred_pct=ens, autogluon_pred_pct=ag,
        blend_weights=blend.to_dict(), final_pred_pct=final, consensus_diff_pp=abs(ens-ag),
        sigma_val_pp=sigma, est_prob_lt30_pct=100 * NormalDist().cdf((30-final)/max(sigma, 3.0)),
        probability_method="Heuristic Gaussian estimate using 2023 four-model blend residuals",
    )
    return result


def clean(value):
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, np.generic):
        value = value.item()
    if value is pd.NA or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--time-limit", type=int, default=35, help="Seconds per AutoGluon fit")
    parser.add_argument("--parks", default=",".join(PARKS))
    args = parser.parse_args()
    parks = list(dict.fromkeys(p.strip() for p in args.parks.split(",")))
    if args.time_limit <= 0 or set(parks) - PARKS.keys():
        parser.error("Use a positive time limit and comma-separated parks from " + ",".join(PARKS))
    OUT.mkdir(parents=True, exist_ok=True)
    summary = {
        "time_limit_per_fit": args.time_limit,
        "protocol": "Target dates through 2022 train, 2023 validation, 2024 onward test. "
                    "Final AutoGluon refit through 2023. MAPE excludes zero actuals.",
        "leaderboard_scores": "Absolute native RMSE pp before clipping. score_val is internal OOF.",
        "parks": {},
    }
    for park in parks:
        x = snapshot(park)
        summary["parks"][park] = {}
        for h in (7, 14):
            print(f"Running {park} d{h}", flush=True)
            summary["parks"][park][f"d{h}"] = experiment(park, h, x, args.time_limit)
    payload = json.dumps(clean(summary), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    (OUT / "v4_ensemble_summary.json").write_text(payload, encoding="utf-8")


if __name__ == "__main__":
    main()
