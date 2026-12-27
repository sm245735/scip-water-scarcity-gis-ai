#!/usr/bin/env python3
"""V3 枯水（低蓄水率）預測實驗：三大園區重訓 + 寶二消融 + 機率校準 / 2021 大旱回測 / 最新預測。

防洩漏鐵律（切勿放寬）
---------------------
1. 特徵窗 ``WINDOW_LEN = 14``、預測跨度 ``HORIZONS = (7, 14)``；切分完全依 ``target_date``：
   train = 2016..2022、val = 2023、test = 2024..2025。
2. ``test`` 僅用於最終評估，絕不參與挑模、early-stopping 或任何調參；EarlyStopping 只看 ``val_loss``。
3. 每個 ``(park, horizon)`` 前重設 ``SEED = 42``（含 ``tf.keras.utils.set_random_seed(42)``）。
4. 所有 Scaler（``StandardScaler`` / ``MinMaxScaler``）僅在該 ``(park, horizon)`` 的 **train** 片段 fit。
5. 指標單位一律為蓄水率百分點（pp）；不使用「100% - MAPE」之類的「準確率」說法。
6. ``recovery_baselines_v2`` / ``recovery_lstm_v2`` 唯讀，只當對照，絕不修改。

執行：``python src/research/run_v3_experiments.py``
"""
from __future__ import annotations

import json
import math
import os
import random
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------------------
# 路徑
# --------------------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parents[2]
V3_DIR = PROJECT_ROOT / "data" / "research" / "v3_20261227"
SNAPSHOT_DIR = V3_DIR / "snapshot"
MODELS_DIR = V3_DIR / "models"
SUMMARY_PATH = V3_DIR / "v3_summary.json"
V2_BASELINE_METRICS = PROJECT_ROOT / "data" / "research" / "recovery_baselines_v2" / "metrics.csv"
V2_LSTM_METRICS = PROJECT_ROOT / "data" / "research" / "recovery_lstm_v2" / "metrics.csv"

# --------------------------------------------------------------------------------------
# 常數 / 規則
# --------------------------------------------------------------------------------------
WINDOW_LEN = 14
HORIZONS: Tuple[int, ...] = (7, 14)
TRAIN_YEARS: Tuple[int, ...] = tuple(range(2016, 2023))
TRAIN_YEARS_EXT: Tuple[int, ...] = tuple(range(2014, 2023))
VAL_YEAR = 2023
TEST_YEARS: Tuple[int, ...] = (2024, 2025)
SEED = 42
MIN_TRAIN_WEATHER_SAMPLES = 150
STORAGE_THRESHOLD = 30.0        # 枯水警戒門檻（蓄水率 %）
PROB_WARN_THRESHOLD = 50.0      # 預警成立門檻：P(E < 30%) >= 50%
WEATHER_BASE_ORDER = ("pp01", "tx01", "tx02", "rh01", "wd01", "ps01")
STORAGE_CANDIDATES = (
    "storage", "storage_pct", "storage_rate", "storage_ratio", "reservoir_storage",
    "water_storage", "storage_level", "reservoir_level", "蓄水率", "存水率",
)
PARKS: Dict[str, Path] = {
    "hsinchu": SNAPSHOT_DIR / "daily_hsinchu_bao2_strict.csv",
    "central": SNAPSHOT_DIR / "daily_central_liyutan.csv",
    "southern": SNAPSHOT_DIR / "daily_southern_zengwen.csv",
}
BAO2_ISO = SNAPSHOT_DIR / "daily_hsinchu_bao2_iso011.csv"
WARNINGS_REF = SNAPSHOT_DIR / "wra_warnings_ref.json"
CONTAM_START = pd.Timestamp("2021-01-01")
CONTAM_END = pd.Timestamp("2022-12-31")

STATE: Dict[Tuple[str, int, str], Dict] = {}   # (park, horizon, model) -> 擬合後狀態


# --------------------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------------------
def set_all_seeds(seed: int = SEED) -> None:
    """每個 (park, horizon) 前重設所有亂數源，確保可重現。"""
    random.seed(seed)
    np.random.seed(seed)
    os.environ.setdefault("PYTHONHASHSEED", str(seed))
    try:
        import tensorflow as tf

        tf.keras.utils.set_random_seed(seed)
    except Exception:  # pragma: no cover - TF 缺席時 sklearn/numpy 仍可用
        pass


def to_jsonable(obj):
    """把 numpy / pandas / NaN / Inf 轉成 JSON 可序列化結構（NaN、Inf 一律 -> None）。"""
    if obj is None or isinstance(obj, (str, bool)):
        return obj
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        v = float(obj)
        return v if math.isfinite(v) else None
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return [to_jsonable(x) for x in obj.tolist()]
    if isinstance(obj, pd.Timestamp):
        return obj.strftime("%Y-%m-%d")
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_jsonable(x) for x in obj]
    if isinstance(obj, pd.Series):
        return [to_jsonable(x) for x in obj.tolist()]
    return str(obj)


def score(y_true: Sequence[float], y_pred: Sequence[float]) -> Dict:
    """MAE / RMSE（單位 pp）與 MAPE（僅供參考，非準確率）。"""
    yt = np.asarray(y_true, dtype=float)
    yp = np.asarray(y_pred, dtype=float)
    if yt.size == 0:
        return {"mae_pp": None, "rmse_pp": None, "mape_pct": None, "n": 0}
    err = yt - yp
    return {
        "mae_pp": round(float(np.mean(np.abs(err))), 4),
        "rmse_pp": round(float(np.sqrt(np.mean(err ** 2))), 4),
        "mape_pct": round(float(np.mean(np.abs(err) / np.maximum(np.abs(yt), 1e-6)) * 100), 4),
        "n": int(err.size),
    }


def normal_cdf(z: float) -> float:
    """標準常態 CDF（math.erf 實作）。"""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def roc_auc(y_score: Sequence[float], y_true: Sequence[int]) -> Optional[float]:
    """手寫 rank 法 ROC-AUC；正負類皆存在時才回傳。"""
    s = np.asarray(y_score, dtype=float)
    t = np.asarray(y_true, dtype=int)
    npos = int((t == 1).sum())
    nneg = int((t == 0).sum())
    if npos == 0 or nneg == 0:
        return None
    order = np.argsort(s, kind="mergesort")
    ranks = np.empty(len(s), dtype=float)
    sorted_s = s[order]
    i = 0
    while i < len(sorted_s):
        j = i
        while j + 1 < len(sorted_s) and sorted_s[j + 1] == sorted_s[i]:
            j += 1
        ranks[order[i:j + 1]] = (i + j + 2) / 2.0
        i = j + 1
    auc = (ranks[t == 1].sum() - npos * (npos + 1) / 2.0) / (npos * nneg)
    return float(auc)


def calibration_bins(prob_pct: Sequence[float], event: Sequence[int], n_bins: int = 10) -> List[Dict]:
    """10-bin reliability table。"""
    p = np.asarray(prob_pct, dtype=float)
    e = np.asarray(event, dtype=int)
    edges = np.linspace(0.0, 100.0, n_bins + 1)
    out: List[Dict] = []
    for k in range(n_bins):
        lo, hi = edges[k], edges[k + 1]
        mask = (p >= lo) & (p <= hi) if k == 0 else (p > lo) & (p <= hi)
        cnt = int(mask.sum())
        out.append({
            "bin": f"({lo:.0f},{hi:.0f}]",
            "n": cnt,
            "mean_pred_prob_pct": round(float(p[mask].mean()), 3) if cnt else None,
            "observed_freq": round(float(e[mask].mean()), 4) if cnt else None,
        })
    return out


# --------------------------------------------------------------------------------------
# 資料載入 / 欄位解析
# --------------------------------------------------------------------------------------
def load_daily(path: Path) -> pd.DataFrame:
    """載入每日序列：以 target_date 為索引、補齊日曆缺日（缺值為 NaN）。"""
    df = pd.read_csv(path)
    df.columns = [str(c).strip() for c in df.columns]
    for c in df.columns:
        if c.lower() in ("date", "target_date", "datetime", "day"):
            df[c] = pd.to_datetime(df[c], errors="coerce")
    idx_col = "target_date" if "target_date" in df.columns else ("date" if "date" in df.columns else None)
    if idx_col is None:
        raise ValueError(f"{path.name}: 缺少 date / target_date 欄位")
    df = df.dropna(subset=[idx_col]).sort_values(idx_col).drop_duplicates(subset=[idx_col], keep="last")
    df = df.set_index(idx_col)
    full = pd.date_range(df.index.min(), df.index.max(), freq="D")
    return df.reindex(full).rename_axis("target_date")


def pick_storage_col(df: pd.DataFrame) -> str:
    """找出蓄水率欄位。"""
    lower = {c.lower(): c for c in df.columns}
    for cand in STORAGE_CANDIDATES:
        if cand in df.columns:
            return cand
        if cand.lower() in lower:
            return lower[cand.lower()]
    for c in df.columns:
        cl = c.lower()
        if any(k in cl for k in ("storage", "level", "pct", "percent")) and not cl.startswith(("pp", "ps")):
            return c
    raise ValueError("找不到蓄水率欄位")


def weather_feature_sets(df: pd.DataFrame) -> Tuple[List[str], List[str]]:
    """回傳 (strict, min2) 六項氣象欄位（base name 對齊、順序固定）。"""
    strict_cols = [f"{b}_avg" for b in WEATHER_BASE_ORDER if f"{b}_avg" in df.columns and df[f"{b}_avg"].notna().sum() >= 50]
    min2_cols = [f"{b}_avg_min2" for b in WEATHER_BASE_ORDER if f"{b}_avg_min2" in df.columns and df[f"{b}_avg_min2"].notna().sum() >= 50]
    return strict_cols, min2_cols


def build_windows(df: pd.DataFrame, feature_cols: Sequence[str], storage_col: str,
                  horizon: int) -> Tuple[np.ndarray, np.ndarray, pd.DatetimeIndex, pd.DatetimeIndex, np.ndarray]:
    """建立 (X, y, target_date, origin_date, feature_ok)。

    目標日 T 的原點為 O = T - horizon；視窗 = [O-13, O] 共 14 天。
    """
    vals = df[list(feature_cols)].to_numpy(dtype=float)
    storage = df[storage_col].to_numpy(dtype=float)
    n = len(df)
    xs, ys, ts, os_ = [], [], [], []
    for i in range(WINDOW_LEN - 1 + horizon, n):
        a, b = i - horizon - (WINDOW_LEN - 1), i - horizon
        if a < 0:
            continue
        y = storage[i]
        if not np.isfinite(y):
            continue
        xs.append(vals[a:b + 1])
        ys.append(y)
        ts.append(df.index[i])
        os_.append(df.index[b])
    if xs:
        X = np.asarray(xs, dtype=float)
    else:
        X = np.empty((0, WINDOW_LEN, len(feature_cols)), dtype=float)
    y = np.asarray(ys, dtype=float)
    feature_ok = np.isfinite(X).all(axis=2) if X.size else np.zeros((0, WINDOW_LEN), dtype=bool)
    full_ok = feature_ok.all(axis=1) if X.size else np.zeros((0,), dtype=bool)
    return X, y, pd.DatetimeIndex(ts), pd.DatetimeIndex(os_), full_ok


def count_weather_train(df: pd.DataFrame, storage_col: str, weather_cols: Sequence[str],
                        horizon: int, train_years: Sequence[int]) -> int:
    """train 片段中「氣象視窗完整可用的樣本數」（strict < 150 -> 換 min2 的判準）。"""
    if not weather_cols:
        return 10 ** 6
    X, y, dates, _, ok = build_windows(df, [storage_col] + list(weather_cols), storage_col, horizon)
    if len(dates) == 0:
        return 0
    return int((np.isin(dates.year, list(train_years)) & ok).sum())


def select_weather(df: pd.DataFrame, storage_col: str, horizon: int,
                   train_years: Sequence[int]) -> Tuple[List[str], str, int]:
    """strict 氣象 train 樣本 < 150 -> 自動改用 *_avg_min2，並回報 weather_rule_used。"""
    strict_cols, min2_cols = weather_feature_sets(df)
    if not strict_cols:
        return [], "no_weather_columns", 0
    n_strict = count_weather_train(df, storage_col, strict_cols, horizon, train_years)
    n_val_strict = count_weather_train(df, storage_col, strict_cols, horizon, (VAL_YEAR,))
    # 嚴格版須同時具備足夠 train 與非空 val 樣本（絕不看 test 挑規則！）
    if n_strict >= MIN_TRAIN_WEATHER_SAMPLES and n_val_strict >= 30:
        return strict_cols, "strict", n_strict
    n_min2 = count_weather_train(df, storage_col, min2_cols, horizon, train_years)
    if n_min2 >= MIN_TRAIN_WEATHER_SAMPLES:
        return min2_cols, "min2_fallback", n_min2
    return min2_cols, "min2_fallback_forced", n_min2


def find_oni_series(df: pd.DataFrame) -> Tuple[Optional[pd.Series], Optional[str]]:
    """取得 oni_asof（as-of 對齊之 ONI 值）：先看既有欄位，再看 snapshot 內的 oni 檔。"""
    for c in df.columns:
        if c.lower().startswith("oni"):
            return pd.to_numeric(df[c], errors="coerce"), c
    for p in sorted(SNAPSHOT_DIR.glob("*.csv")):
        if "oni" not in p.name.lower():
            continue
        d = pd.read_csv(p)
        cols = {c.lower(): c for c in d.columns}
        dcol = next((cols[k] for k in ("date", "target_date", "month") if k in cols), None)
        ocol = next((cols[k] for k in ("oni_asof", "oni_as_of", "oni", "value") if k in cols), None)
        if dcol is None or ocol is None:
            continue
        d[dcol] = pd.to_datetime(d[dcol], errors="coerce")
        s = pd.Series(pd.to_numeric(d[ocol], errors="coerce").to_numpy(),
                      index=pd.DatetimeIndex(d[dcol]))
        s = s[~pd.isna(s.index)].sort_index()
        s = s.reindex(df.index.union(s.index)).ffill().reindex(df.index)
        return s, f"{p.name}:{ocol}"
    return None, None


def load_warnings(path: Path) -> List[Tuple[pd.Timestamp, pd.Timestamp, str]]:
    """解析 wra_warnings_ref.json -> [(start, end, label)]。"""
    out: List[Tuple[pd.Timestamp, pd.Timestamp, str]] = []
    if not path.exists():
        return out
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("warnings", raw) if isinstance(raw, dict) else raw
    if isinstance(items, dict):
        items = list(items.values())
    for it in items or []:
        if not isinstance(it, dict):
            continue
        s = it.get("start_date") or it.get("start") or it.get("date") or it.get("開始日期")
        e = it.get("end_date") or it.get("end") or it.get("to") or it.get("結束日期")
        label = it.get("type") or it.get("kind") or it.get("name") or it.get("title") or it.get("warning") or "WRA"
        if s is None:
            continue
        s = pd.to_datetime(s, errors="coerce")
        e = pd.to_datetime(e, errors="coerce") if e is not None else s
        if pd.isna(s):
            continue
        if pd.isna(e):
            e = s
        out.append((s, e, str(label)))
    return out


def warning_label(warnings: Sequence[Tuple[pd.Timestamp, pd.Timestamp, str]], day: pd.Timestamp) -> str:
    for s, e, label in warnings:
        if s <= day <= e:
            return label
    return ""


# --------------------------------------------------------------------------------------
# 模型
# --------------------------------------------------------------------------------------
def _fit_one(kind: str, X: np.ndarray, y: np.ndarray, ok: np.ndarray, tr: np.ndarray,
             va: np.ndarray, te: np.ndarray, feature_cols: Sequence[str], horizon: int,
             park: str, out_dir: Path) -> Optional[Dict]:
    """擬合單一模型，回傳 {'pred': {split: array}, 'idx': {split: index}, 'artifact': path}。"""
    idx = {"train": np.where(tr & ok)[0], "val": np.where(va & ok)[0], "test": np.where(te & ok)[0]}
    if idx["train"].size == 0:
        return None
    if kind == "persistence":
        preds = {k: X[v, -1, 0] for k, v in idx.items()}
        return {"pred": preds, "idx": idx, "artifact": None, "fitted": None}

    if kind in ("ridge", "random_forest"):
        import joblib
        from sklearn.ensemble import RandomForestRegressor
        from sklearn.linear_model import Ridge
        from sklearn.pipeline import Pipeline
        from sklearn.preprocessing import StandardScaler

        Xf = X.reshape(len(X), -1)
        if kind == "ridge":
            model = Pipeline([("scaler", StandardScaler()), ("ridge", Ridge(alpha=1.0))])
        else:
            model = RandomForestRegressor(n_estimators=200, max_depth=10, min_samples_leaf=5,
                                          random_state=SEED, n_jobs=2)
        model.fit(Xf[idx["train"]], y[idx["train"]])
        preds = {k: (model.predict(Xf[v]) if len(v) > 0 else np.array([])) for k, v in idx.items()}
        art = out_dir / f"{kind}_h{horizon}.joblib"
        joblib.dump({"model": model, "features": list(feature_cols), "window_len": WINDOW_LEN,
                     "horizon": horizon, "park": park}, art)
        return {"pred": preds, "idx": idx, "artifact": str(art), "fitted": model}

    if kind == "lstm":
        import joblib
        import tensorflow as tf
        from sklearn.preprocessing import MinMaxScaler
        from tensorflow.keras.callbacks import EarlyStopping
        from tensorflow.keras.layers import Dense, Dropout
        from tensorflow.keras.layers import LSTM as KLSTM
        from tensorflow.keras.models import Sequential

        set_all_seeds(SEED)
        F = X.shape[2]
        flat = X[idx["train"]].reshape(-1, F)
        scaler = MinMaxScaler().fit(flat)   # 只在 train fit

        def prep(sub: np.ndarray) -> np.ndarray:
            if len(sub) == 0:
                return np.empty((0, WINDOW_LEN, F), dtype=float)
            z = scaler.transform(sub.reshape(-1, F))
            return z.reshape(len(sub), WINDOW_LEN, F)

        Xtr, Xva, Xte = prep(X[idx["train"]]), prep(X[idx["val"]]), prep(X[idx["test"]])
        ytr = y[idx["train"]] / 100.0
        model = Sequential([
            KLSTM(64, return_sequences=True),
            Dropout(0.2),
            KLSTM(32),
            Dropout(0.2),
            Dense(1),
        ])
        model.compile(optimizer="adam", loss="mse")
        cbs = [EarlyStopping(monitor="val_loss", patience=10, restore_best_weights=True)] \
            if idx["val"].size > 0 else []
        model.fit(Xtr, ytr, epochs=80, batch_size=32, shuffle=False,
                  validation_data=(Xva, y[idx["val"]] / 100.0) if idx["val"].size else None,
                  callbacks=cbs, verbose=0)
        preds = {"train": model.predict(Xtr, verbose=0).ravel() * 100.0}
        for split in ("val", "test"):
            preds[split] = (model.predict(Xva if split == "val" else Xte, verbose=0).ravel() * 100.0
                            if idx[split].size else np.array([]))
        art = out_dir / f"lstm_h{horizon}.h5"
        model.save(str(art))
        joblib.dump({"scaler": scaler, "features": list(feature_cols), "window_len": WINDOW_LEN,
                     "horizon": horizon, "park": park}, out_dir / f"lstm_h{horizon}_scaler.joblib")
        return {"pred": preds, "idx": idx, "artifact": str(art), "fitted": (model, scaler)}
    raise ValueError(f"未知模型: {kind}")


def selection_bias_rows(park: str, df: pd.DataFrame, storage_col: str, horizon: int,
                        dates: pd.DatetimeIndex, ok: np.ndarray) -> Dict:
    """test 期間可用 / 排除樣本的蓄水率分布（selection bias 檢查）。"""
    usable = dict(zip(dates, ok))
    test_days = df.index[df.index.year.isin(TEST_YEARS)]
    actual = df.loc[test_days, storage_col].astype(float)
    avail_mask = pd.Series([bool(usable.get(d, False)) for d in test_days], index=test_days)
    avail = actual[avail_mask.values]
    excl = actual[~avail_mask.values]
    return {
        "park": park,
        "horizon": horizon,
        "n_test_days": int(len(test_days)),
        "n_available": int(avail_mask.sum()),
        "n_excluded": int((~avail_mask).sum()),
        "median_storage_available_pp": round(float(avail.median()), 3) if len(avail) else None,
        "median_storage_excluded_pp": round(float(excl.median()), 3) if len(excl) else None,
        "pct_excluded_below_30pct": (round(float((excl < STORAGE_THRESHOLD).mean() * 100), 3)
                                     if len(excl) else None),
        "pct_available_below_30pct": (round(float((avail < STORAGE_THRESHOLD).mean() * 100), 3)
                                      if len(avail) else None),
    }


# --------------------------------------------------------------------------------------
# 實驗一：北科 / 中科 / 南科 三園區重訓
# --------------------------------------------------------------------------------------
MODELS = ("persistence", "ridge", "random_forest", "lstm")


def experiment1(summary: Dict) -> Dict:
    print("[exp1] 三園區重訓（h7 / h14 × 4 模型）")
    result: Dict = {"parks": {}}
    for park, path in PARKS.items():
        df = load_daily(path)
        storage_col = pick_storage_col(df)
        out_dir = MODELS_DIR / park
        out_dir.mkdir(parents=True, exist_ok=True)
        metric_rows: List[Dict] = []
        pred_rows: List[Dict] = []
        bias_rows: List[Dict] = []
        park_info: Dict = {"source": path.name, "storage_column": storage_col,
                           "n_rows": int(len(df)), "horizons": {}}
        for h in HORIZONS:
            set_all_seeds(SEED)
            wcols, rule, n_train_w = select_weather(df, storage_col, h, TRAIN_YEARS)
            feature_cols = [storage_col] + wcols
            X, y, dates, origins, ok = build_windows(df, feature_cols, storage_col, h)
            tr = np.isin(dates.year, TRAIN_YEARS)
            va = dates.year == VAL_YEAR
            te = np.isin(dates.year, TEST_YEARS)
            hinfo = {"weather_rule_used": rule, "weather_columns": wcols,
                     "train_weather_samples": int(n_train_w),
                     "n_train": int((tr & ok).sum()), "n_val": int((va & ok).sum()),
                     "n_test": int((te & ok).sum()), "models": {}}
            for kind in MODELS:
                res = _fit_one(kind, X, y, ok, tr, va, te, feature_cols, h, park, out_dir)
                if res is None:
                    continue
                STATE[(park, h, kind)] = {"dates": dates, "y": y, "origins": origins,
                                          "feature_cols": feature_cols, "res": res,
                                          "ok": ok, "tr": tr, "va": va, "te": te}
                for split in ("val", "test"):
                    s = score(y[res["idx"][split]], res["pred"][split])
                    metric_rows.append({"park": park, "model": kind, "horizon": h, "split": split, **s})
                hinfo["models"][kind] = {
                    "test": score(y[res["idx"]["test"]], res["pred"]["test"]),
                    "val": score(y[res["idx"]["val"]], res["pred"]["val"]),
                    "artifact": res["artifact"],
                }
                for split in ("val", "test"):
                    for j, i in enumerate(res["idx"][split]):
                        pred_rows.append({
                            "park": park, "model": kind, "horizon": h, "split": split,
                            "target_date": dates[i].strftime("%Y-%m-%d"),
                            "origin_date": origins[i].strftime("%Y-%m-%d"),
                            "actual": round(float(y[i]), 4),
                            "pred": round(float(res["pred"][split][j]), 4),
                            "abs_err": round(float(abs(y[i] - res["pred"][split][j])), 4),
                        })
            bias_rows.append(selection_bias_rows(park, df, storage_col, h, dates, ok))
            park_info["horizons"][str(h)] = hinfo
        pd.DataFrame(metric_rows).to_csv(out_dir / "metrics.csv", index=False)
        pd.DataFrame(pred_rows).to_csv(out_dir / "predictions.csv", index=False)
        park_info["selection_bias"] = bias_rows
        result["parks"][park] = park_info
    pd.DataFrame([b for p in result["parks"].values() for b in p["selection_bias"]]).to_csv(
        MODELS_DIR / "selection_bias.csv", index=False)
    summary["experiment1_retrain"] = result
    return result


# --------------------------------------------------------------------------------------
# 實驗二：寶二三大消融
# --------------------------------------------------------------------------------------
def repair_contamination(df: pd.DataFrame, storage_col: str) -> Tuple[pd.DataFrame, int]:
    """v3_repaired = v3_iso011 + 2021-01..2022 污染窗內的離群值修復（中位數/插值）。"""
    out = df.copy()
    s = out[storage_col].astype(float)
    med = s.rolling(15, center=True, min_periods=5).median()
    dev = (s - med).abs()
    mad = dev.rolling(31, center=True, min_periods=5).median()
    z = (s - med) / (1.4826 * mad.replace(0.0, np.nan))
    win = pd.Series(out.index, index=out.index).between(CONTAM_START, CONTAM_END)
    flag = (z.abs() > 6.0).fillna(False) & win
    s2 = s.copy()
    s2[flag] = med[flag]
    out[storage_col] = s2.interpolate(limit_direction="both")
    return out, int(flag.sum())


def _run_pair(df: pd.DataFrame, storage_col: str, feature_cols: Sequence[str], horizon: int,
              train_years: Sequence[int], kinds: Sequence[str], tag: str,
              out_dir: Path) -> Dict:
    """跑一組模型並回傳 test/val 指標（消融用）。"""
    X, y, dates, origins, ok = build_windows(df, feature_cols, storage_col, horizon)
    tr = np.isin(dates.year, list(train_years))
    va = dates.year == VAL_YEAR
    te = np.isin(dates.year, TEST_YEARS)
    out: Dict = {"n_features": len(feature_cols), "feature_columns": list(feature_cols),
                 "n_train": int((tr & ok).sum()), "n_val": int((va & ok).sum()),
                 "n_test": int((te & ok).sum()), "models": {}}
    for kind in kinds:
        set_all_seeds(SEED)
        res = _fit_one(kind, X, y, ok, tr, va, te, feature_cols, horizon, tag, out_dir)
        if res is None:
            continue
        out["models"][kind] = {"test": score(y[res["idx"]["test"]], res["pred"]["test"]),
                               "val": score(y[res["idx"]["val"]], res["pred"]["val"])}
    return out


def experiment2(summary: Dict) -> Dict:
    print("[exp2] 寶二消融")
    out_dir = MODELS_DIR / "bao2_ablation"
    out_dir.mkdir(parents=True, exist_ok=True)
    strict_df = load_daily(PARKS["hsinchu"])
    iso_df = load_daily(BAO2_ISO)
    storage_col = pick_storage_col(strict_df)
    repaired_df, n_repaired = repair_contamination(iso_df, storage_col)
    result: Dict = {"storage_column": storage_col, "contaminated_window": [CONTAM_START.strftime("%Y-%m-%d"),
                                                                          CONTAM_END.strftime("%Y-%m-%d")],
                    "repaired_points": n_repaired}

    # (A) contamination: v2_raw vs v3_iso011 vs v3_repaired
    cont: Dict = {}
    for name, data in (("v2_raw", strict_df), ("v3_iso011", iso_df), ("v3_repaired", repaired_df)):
        cont[name] = {str(h): _run_pair(data, storage_col, [storage_col] +
                                         weather_feature_sets(data)[0], h, TRAIN_YEARS,
                                         ("ridge", "lstm"), f"bao2_{name}", out_dir)
                      for h in HORIZONS}
    result["contamination_2021_01_22"] = cont

    # (B) feature_and_oni
    oni, oni_name = find_oni_series(repaired_df)
    wcols, rule, _ = select_weather(repaired_df, storage_col, HORIZONS[0], TRAIN_YEARS)
    feat_sets = {"storage_only": [storage_col],
                 "storage_weather": [storage_col] + wcols}
    if oni is not None:
        rep2 = repaired_df.copy()
        rep2["oni_asof"] = oni
        feat_sets["storage_weather_oni"] = [storage_col] + wcols + ["oni_asof"]
        oni_info = oni_name
    else:
        rep2, oni_info = repaired_df, None
    result["feature_and_oni"] = {
        "weather_columns": wcols, "weather_rule_used": rule, "oni_source": oni_info,
        "variants": {name: {str(h): _run_pair(rep2, storage_col, cols, h, TRAIN_YEARS,
                                             ("ridge", "lstm"), f"bao2_feat_{name}", out_dir)
                            for h in HORIZONS}
                     for name, cols in feat_sets.items()},
    }

    # (C) extend_2014_2015
    ext: Dict = {}
    for name, years in (("train_2014_2022", TRAIN_YEARS_EXT), ("train_2016_2022", TRAIN_YEARS)):
        ext[name] = {str(h): _run_pair(repaired_df, storage_col, [storage_col] + wcols, h, years,
                                       ("ridge", "lstm"), f"bao2_ext_{name}", out_dir)
                     for h in HORIZONS}
    result["extend_2014_2015"] = ext
    summary["experiment2_ablations"] = result
    return result


# --------------------------------------------------------------------------------------
# 實驗三：機率校準 / 2021 大旱回測 / 最新預測
# --------------------------------------------------------------------------------------
def calibrate(park: str, horizon: int, kind: str) -> Optional[Dict]:
    """以 train+val 殘差估 sigma，產生 P(E<30%)、Brier、ROC-AUC、10-bin 校準。"""
    st = STATE.get((park, horizon, kind))
    if st is None:
        return None
    res, y = st["res"], st["y"]
    err = np.concatenate([y[res["idx"]["train"]] - res["pred"]["train"],
                          y[res["idx"]["val"]] - res["pred"]["val"]])
    if err.size == 0:
        return None
    sigma = float(max(np.std(err), 1.0))
    out: Dict = {"sigma": round(sigma, 4), "n_residual": int(err.size)}
    for split in ("val", "test"):
        idx = res["idx"][split]
        if idx.size == 0:
            out[split] = None
            continue
        yhat = res["pred"][split]
        actual = y[idx]
        prob = np.array([normal_cdf((STORAGE_THRESHOLD - v) / sigma) * 100.0 for v in yhat])
        event = (actual < STORAGE_THRESHOLD).astype(int)
        out[split] = {
            "n": int(idx.size),
            "brier_score": round(float(np.mean((prob / 100.0 - event) ** 2)), 6),
            "roc_auc": roc_auc(prob, event),
            "mean_prob_lt30_pct": round(float(prob.mean()), 3),
            "observed_below30_rate": round(float(event.mean()), 4),
            "calibration_bins": calibration_bins(prob, event, 10),
        }
    return out


def backtest_2021(park: str, warnings: Sequence[Tuple[pd.Timestamp, pd.Timestamp, str]]) -> Dict:
    """2020-10-01..2021-07-31 大旱回測：逐日實際 vs 預測 vs P(E<30%) vs 預警，並算 Lead Time。"""
    st_l = STATE.get((park, 14, "lstm"))
    st_r = STATE.get((park, 14, "ridge"))
    if st_l is None or st_r is None:
        return {}
    lo, hi = pd.Timestamp("2020-10-01"), pd.Timestamp("2021-07-31")

    def frame(st: Dict) -> pd.DataFrame:
        res, y, dates = st["res"], st["y"], st["dates"]
        s = st["tr"] | st["va"] | st["te"]
        idx = np.where(s)[0]
        df = pd.DataFrame({"date": dates[idx], "actual": y[idx], "pred": res["pred"]["train"][
            np.isin(idx, res["idx"]["train"])]}) if False else None
        return df

    rows = []
    for st, model_name in ((st_l, "lstm"), (st_r, "ridge")):
        pass
    # 建立兩模型的合併預測表（以 target_date 對齊）
    def pred_map(st: Dict) -> Dict[pd.Timestamp, float]:
        res, dates = st["res"], st["dates"]
        m: Dict[pd.Timestamp, float] = {}
        for split in ("train", "val", "test"):
            for j, i in enumerate(res["idx"][split]):
                m[dates[i]] = float(res["pred"][split][j])
        return m

    def act_map(st: Dict) -> Dict[pd.Timestamp, float]:
        return {d: float(v) for d, v in zip(st["dates"], st["y"])}

    pl, pr = pred_map(st_l), pred_map(st_r)
    al = act_map(st_l)
    sigma_info = calibrate(park, 14, "lstm") or {}
    sigma = sigma_info.get("sigma", 1.0)
    days = pd.date_range(lo, hi, freq="D")
    for d in days:
        a = al.get(d, np.nan)
        plv = pl.get(d, np.nan)
        prv = pr.get(d, np.nan)
        prob = normal_cdf((STORAGE_THRESHOLD - plv) / sigma) * 100.0 if np.isfinite(plv) else np.nan
        rows.append({"date": d.strftime("%Y-%m-%d"), "actual": round(a, 4) if np.isfinite(a) else None,
                     "pred_lstm_h14": round(plv, 4) if np.isfinite(plv) else None,
                     "pred_ridge_h14": round(prv, 4) if np.isfinite(prv) else None,
                     "prob_lt30_h14": round(prob, 4) if np.isfinite(prob) else None,
                     "warnings": warning_label(warnings, d)})
    bt_dir = MODELS_DIR / "backtest_2021"
    bt_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(bt_dir / f"{park}.csv", index=False)

    # Lead Time：實際跌破 30% 前，最近一次 P(E<30%) >= 50% 的天數差
    df = pd.DataFrame(rows)
    df = df[df["actual"].notna() & df["prob_lt30_h14"].notna()]
    leads, episodes = [], []
    cur = None
    for _, r in df.iterrows():
        d = pd.Timestamp(r["date"])
        if r["actual"] < STORAGE_THRESHOLD:
            if cur is None:
                cur = {"event_date": d, "warn_date": None, "lead_days": None}
            prev = df[(pd.to_datetime(df["date"]) <= d) & (df["prob_lt30_h14"] >= PROB_WARN_THRESHOLD)]
            if len(prev) and (d - pd.Timestamp(prev.iloc[-1]["date"])).days <= 120:
                wd = pd.Timestamp(prev.iloc[-1]["date"])
                if cur["warn_date"] is None or wd > cur["warn_date"]:
                    cur["warn_date"] = wd
                cur["lead_days"] = int((d - cur["warn_date"]).days)
        else:
            if cur is not None:
                episodes.append(cur)
                cur = None
    if cur is not None:
        episodes.append(cur)
    for ep in episodes:
        if ep["lead_days"] is not None:
            leads.append(ep["lead_days"])
    return {"file": str(bt_dir / f"{park}.csv"), "n_days": int(len(rows)),
            "n_episodes_below_30": len(episodes),
            "episodes": [{"event_date": e["event_date"].strftime("%Y-%m-%d"),
                          "warn_date": e["warn_date"].strftime("%Y-%m-%d") if e["warn_date"] is not None else None,
                          "lead_days": e["lead_days"]} for e in episodes],
            "lead_time_days": {"mean": round(float(np.mean(leads)), 2) if leads else None,
                               "median": float(np.median(leads)) if leads else None,
                               "min": int(min(leads)) if leads else None,
                               "max": int(max(leads)) if leads else None,
                               "prob_threshold_pct": PROB_WARN_THRESHOLD}}


def latest_forecast(park: str, df: pd.DataFrame, storage_col: str) -> Dict:
    """近 30 日實測 + 最新可用起算日之 h7/h14 預測、±1σ 區間、P(E<30%)。"""
    fc_dir = MODELS_DIR / "latest_forecast"
    fc_dir.mkdir(parents=True, exist_ok=True)
    storage = df[storage_col].astype(float)
    last30 = df.index[-30:]
    rows: List[Dict] = [{"date": d.strftime("%Y-%m-%d"), "horizon": 0, "model": "actual",
                         "actual": round(float(storage.loc[d]), 4) if np.isfinite(storage.loc[d]) else None,
                         "pred": None, "lower_1sigma": None, "upper_1sigma": None,
                         "prob_lt30_pct": None, "fallback_model": False} for d in last30]
    # 最新可用起算日：最後一個具備完整 14 天視窗且氣象完整的日期
    feature_cols = STATE[(park, HORIZONS[-1], "lstm")]["feature_cols"]
    vals = df[feature_cols].to_numpy(dtype=float)
    origin_idx = None
    for o in range(len(df) - 1, WINDOW_LEN - 1, -1):
        if np.isfinite(vals[o - WINDOW_LEN + 1:o + 1]).all():
            origin_idx = o
            break
    if origin_idx is None:
        return {"error": "找不到具備完整視窗的起算日"}
    origin = df.index[origin_idx]
    Xo = vals[origin_idx - WINDOW_LEN + 1:origin_idx + 1].reshape(1, WINDOW_LEN, len(feature_cols))
    fallback = False
    out: Dict = {"origin_date": origin.strftime("%Y-%m-%d"), "forecast": []}
    for h in HORIZONS:
        for kind in ("lstm", "ridge"):
            st = STATE.get((park, h, kind))
            if st is None:
                continue
            cal = calibrate(park, h, kind) or {}
            sigma = float(cal.get("sigma", 1.0))
            res = st["res"]
            try:
                if kind == "lstm":
                    model, scaler = res["fitted"]
                    z = scaler.transform(Xo.reshape(-1, len(feature_cols)))
                    z = z.reshape(1, WINDOW_LEN, len(feature_cols))
                    pred = float(model.predict(z, verbose=0).ravel()[0]) * 100.0
                else:
                    pred = float(res["fitted"].predict(Xo.reshape(1, -1))[0])
            except Exception as exc:  # pragma: no cover
                pred = float(Xo[0, -1, 0])
                fallback = True
                err_msg = str(exc)
            if not np.isfinite(pred):
                pred = float(Xo[0, -1, 0])
                fallback = True
            prob = normal_cdf((STORAGE_THRESHOLD - pred) / sigma) * 100.0
            rows.append({"date": (origin + pd.Timedelta(days=h)).strftime("%Y-%m-%d"),
                         "horizon": h, "model": kind, "actual": None,
                         "pred": round(pred, 4), "lower_1sigma": round(pred - sigma, 4),
                         "upper_1sigma": round(pred + sigma, 4), "prob_lt30_pct": round(prob, 3),
                         "fallback_model": fallback})
            out["forecast"].append({"horizon": h, "model": kind, "target_date":
                                    (origin + pd.Timedelta(days=h)).strftime("%Y-%m-%d"),
                                    "pred": round(pred, 4), "sigma": round(sigma, 4),
                                    "lower_1sigma": round(pred - sigma, 4),
                                    "upper_1sigma": round(pred + sigma, 4),
                                    "prob_lt30_pct": round(prob, 3), "fallback_model": fallback})
    if fallback:
        out["note"] = "最新起算日缺少可用氣象特徵，已改用 persistence 並標記 fallback_model"
    out["recent_actual_30d"] = [{"date": d.strftime("%Y-%m-%d"),
                                 "actual": round(float(storage.loc[d]), 4) if np.isfinite(storage.loc[d]) else None}
                                for d in last30]
    pd.DataFrame(rows).to_csv(fc_dir / f"{park}.csv", index=False)
    out["file"] = str(fc_dir / f"{park}.csv")
    return out


def experiment3(summary: Dict) -> Dict:
    print("[exp3] 機率校準 / 2021 大旱回測 / 最新預測")
    warnings = load_warnings(WARNINGS_REF)
    result: Dict = {"warnings_reference": WARNINGS_REF.name, "n_warnings": len(warnings),
                    "calibration": {}, "backtest_2021": {}, "latest_forecast": {}}
    for park, path in PARKS.items():
        df = load_daily(path)
        storage_col = pick_storage_col(df)
        result["calibration"][park] = {str(h): {k: calibrate(park, h, k)
                                                for k in ("ridge", "lstm", "random_forest", "persistence")}
                                       for h in HORIZONS}
        result["backtest_2021"][park] = backtest_2021(park, warnings)
        result["latest_forecast"][park] = latest_forecast(park, df, storage_col)
    summary["experiment3_probability"] = result
    return result


# --------------------------------------------------------------------------------------
# v2 對照（唯讀）
# --------------------------------------------------------------------------------------
def read_v2_reference(path: Path) -> Dict:
    if not path.exists():
        return {"path": path.name, "available": False}
    df = pd.read_csv(path)
    return {"path": path.name, "available": True, "n_rows": int(len(df)),
            "columns": [str(c) for c in df.columns], "records": df.to_dict("records")}


# --------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------
def main() -> int:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    summary: Dict = {
        "meta": {
            "generated_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
            "project_root": str(PROJECT_ROOT),
            "window_len": WINDOW_LEN, "horizons": list(HORIZONS),
            "split": {"train": "2016-2022", "val": VAL_YEAR, "test": "2024-2025"},
            "seed": SEED, "min_train_weather_samples": MIN_TRAIN_WEATHER_SAMPLES,
            "storage_threshold_pct": STORAGE_THRESHOLD,
            "metric_units": "蓄水率百分點（pp）",
            "notes": ["test 僅用於最終評估，未參與挑模或調參",
                      "所有 Scaler 僅在對應 (park, horizon) 的 train 片段 fit",
                      "不使用 100%-MAPE 作為準確率",
                      "recovery_baselines_v2 / recovery_lstm_v2 唯讀未修改"],
            "env": {"python": os.sys.version.split()[0], "numpy": np.__version__, "pandas": pd.__version__},
        }
    }
    try:
        import sklearn
        summary["meta"]["env"]["scikit-learn"] = sklearn.__version__
    except Exception:
        pass
    experiment1(summary)
    experiment2(summary)
    experiment3(summary)
    summary["v2_reference"] = {"baselines": read_v2_reference(V2_BASELINE_METRICS),
                               "lstm": read_v2_reference(V2_LSTM_METRICS)}
    clean = to_jsonable(summary)
    SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_PATH.write_text(json.dumps(clean, ensure_ascii=False, indent=2, allow_nan=False),
                             encoding="utf-8")
    print(f"[done] summary -> {SUMMARY_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
