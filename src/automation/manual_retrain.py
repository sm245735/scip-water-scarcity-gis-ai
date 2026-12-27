#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""manual_retrain.py — 人工重訓 + 模型登錄工具（繁體中文註解）

用法摘要
--------
訓練模式（WSL / Linux，Python 3.10.12；需要 numpy / pandas / scikit-learn，full 模式另需 TF）::

    python src/automation/manual_retrain.py --mode quick
    python src/automation/manual_retrain.py --mode full --train-start-year 2014

登錄模式（Windows，Python 3.14；純標準庫 + 既有 model_registry_gate.py）::

    python src/automation/manual_retrain.py --register-summary data/research/manual_runs/run_YYYYMMDD_HHMMSS/run_summary.json

嚴守原則
--------
1. 唯讀來源固定於 ``data/research/v3_20261227/snapshot/``，本檔案永不寫入該目錄。
2. 所有輸出強制限制於 ``data/research/manual_runs/`` 之下（時間戳子目錄 ``run_YYYYMMDD_HHMMSS``）。
3. 防洩漏：scaler 僅可在該 ``(park, horizon)`` 的 train split fit；EarlyStopping 只監控 ``val_loss``；
   test 僅供最終一次評估，絕不參與挑模或調參。
4. 指標一律為「蓄水率百分點（pp）」；嚴禁使用 ``100%-MAPE``，也不以 R² 當作準確率。
5. 登錄挑模一律以 val ``rmse_pp`` 最小者為準，絕不看 test 指標。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --------------------------------------------------------------------------------------
# 路徑與常數
# --------------------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]

# 唯讀來源（受保護，僅可讀取）
SNAPSHOT_DIR = REPO_ROOT / "data" / "research" / "v3_20261227" / "snapshot"

# 唯一允許的輸出根目錄
MANUAL_RUNS_DIR = REPO_ROOT / "data" / "research" / "manual_runs"

# 受保護路徑片段（任何出現在輸出路徑中即中止）
PROTECTED_TOKENS = (
    "recovery_baselines_v2",
    "recovery_lstm_v2",
    "v3_20261227",
    "20260920",
)

# 每個水庫的唯讀來源檔名
PARK_FILES = {
    "hsinchu": "daily_hsinchu_bao2_strict.csv",
    "central": "daily_central_liyutan.csv",
    "southern": "daily_southern_zengwen.csv",
}
PARK_WHITELIST = ("hsinchu", "central", "southern")
HORIZON_WHITELIST = (7, 14)

# 氣象特徵欄位
STRICT_WEATHER_COLUMNS = (
    "pp01_avg",
    "tx01_avg",
    "tx02_avg",
    "rh01_avg",
    "wd01_avg",
    "ps01_avg",
)
MIN2_WEATHER_COLUMNS = tuple(c + "_min2" for c in STRICT_WEATHER_COLUMNS)

WEATHER_COLUMNS = {
    "strict": STRICT_WEATHER_COLUMNS,
    "min2_fallback": MIN2_WEATHER_COLUMNS,
    "storage_only": (),
}

# 防洩漏 / 實驗設定
WINDOW_LEN = 14
SEED = 42
VAL_YEAR = 2023
TEST_YEARS = (2024, 2025)
MIN_COMPLETE_TRAIN_WINDOWS = 150

# 模式對應的模型清單
MODE_MODELS = {
    "quick": ("persistence", "ridge", "random_forest"),
    "full": ("persistence", "ridge", "random_forest", "lstm"),
}

METRIC_UNITS = "蓄水率百分點（pp）"


# --------------------------------------------------------------------------------------
# 純函式（可被單元測試直接 import）
# --------------------------------------------------------------------------------------


def parse_parks(raw: str) -> list[str]:
    """解析 ``--parks`` 字串，回傳白名單子集（去重、保持順序）。

    任何不在白名單內的項目都直接 ValueError，避免打錯字就默默少跑一個水庫。
    """
    if raw is None:
        raise ValueError("--parks 不可為 None")
    items = [p.strip().lower() for p in str(raw).split(",")]
    items = [p for p in items if p]
    if not items:
        raise ValueError("--parks 不可為空字串")
    seen = []
    for p in items:
        if p not in PARK_WHITELIST:
            raise ValueError(
                f"未知的 park: {p!r}（允許值：{', '.join(PARK_WHITELIST)}）"
            )
        if p not in seen:
            seen.append(p)
    return seen


def parse_horizons(raw: str) -> list[int]:
    """解析 ``--horizons`` 字串（例如 ``"7,14"``），回傳白名單子集。"""
    if raw is None:
        raise ValueError("--horizons 不可為 None")
    parts = [x.strip() for x in str(raw).split(",")]
    parts = [x for x in parts if x]
    if not parts:
        raise ValueError("--horizons 不可為空字串")
    out = []
    for part in parts:
        try:
            h = int(part)
        except ValueError as exc:
            raise ValueError(f"horizon 必須為整數，收到 {part!r}") from exc
        if h not in HORIZON_WHITELIST:
            raise ValueError(
                f"未知的 horizon: {h}（允許值：{', '.join(str(x) for x in HORIZON_WHITELIST)}）"
            )
        if h not in out:
            out.append(h)
    return out


def validate_output_dir(out_dir: Path, repo_root: Path = REPO_ROOT) -> Path:
    """驗證輸出目錄必須位於 ``<repo_root>/data/research/manual_runs/`` 底下。

    - 不在 ``manual_runs/`` 內 → ValueError
    - 路徑任一段觸及受保護名稱（recovery_baselines_v2 / recovery_lstm_v2 /
      v3_20261227 / 20260920）→ ValueError
    - 回傳 resolve 後的 Path，並確保目錄已建立。
    """
    root = Path(repo_root).resolve()
    manual_runs = (root / "data" / "research" / "manual_runs").resolve()
    candidate = Path(out_dir).resolve()

    # 必須在 repo_root 之內
    try:
        rel_repo = candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"輸出目錄必須位於 repo_root 內：{candidate}") from exc

    # 必須在 manual_runs 之內
    try:
        rel_manual = candidate.relative_to(manual_runs)
    except ValueError as exc:
        raise ValueError(
            "輸出目錄必須位於 "
            f"{manual_runs} 之下（目前：{candidate}）；"
            "嚴禁寫入 snapshot / recovery_* 等受保護路徑"
        ) from exc

    # 受保護片段檢查（相對 repo_root 的各段）
    for part in rel_repo.parts:
        low = part.lower()
        for token in PROTECTED_TOKENS:
            if token in low:
                raise ValueError(
                    f"輸出路徑觸及受保護名稱 {token!r}：{candidate}"
                )

    # 再保險：manual_runs 之下的子路徑名稱也不得含受保護片段
    for part in rel_manual.parts:
        low = part.lower()
        for token in PROTECTED_TOKENS:
            if token in low:
                raise ValueError(
                    f"輸出路徑觸及受保護名稱 {token!r}：{candidate}"
                )

    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def select_best_by_val_rmse(models_dict: dict) -> tuple[str | None, dict | None]:
    """僅以 val 的 ``rmse_pp`` 最小挑出最佳候選模型。

    ``models_dict`` 形如::

        {"ridge": {"val": {"rmse_pp": 4.37, "mae_pp": 3.1, "n": 100}, "test": {...},
                   "artifact_path": "data/.../ridge_h7.joblib"}, ...}

    回傳 ``(best_name, best_entry)``；無任何合法候選時回傳 ``(None, None)``。
    嚴禁在此檢視 test 指標。
    """
    if not models_dict or not isinstance(models_dict, dict):
        return (None, None)
    best_name = None
    best_entry = None
    best_rmse = None
    for name, entry in models_dict.items():
        if not isinstance(entry, dict):
            continue
        val = entry.get("val") or {}
        rmse = val.get("rmse_pp")
        if rmse is None:
            continue
        try:
            rmse_f = float(rmse)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(rmse_f) or rmse_f <= 0:
            continue
        if best_rmse is None or rmse_f < best_rmse:
            best_rmse = rmse_f
            best_name = name
            best_entry = entry
    return (best_name, best_entry)


# --------------------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------------------


def _now_utc8() -> datetime:
    """回傳 UTC+8 的現在時間（台灣時區）。"""
    return datetime.now(timezone(timedelta(hours=8)))


def _log(msg: str) -> None:
    """即時進度日誌（flush=True，方便後台終端機串流）。"""
    print(msg, flush=True)


def _posix_rel(path: Path) -> str:
    """把絕對路徑轉成相對於 REPO_ROOT 的 POSIX 字串。"""
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _finite_positive(value) -> bool:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(f) and f > 0


# --------------------------------------------------------------------------------------
# 訓練模式
# --------------------------------------------------------------------------------------


def _read_snapshot(park: str):
    """讀取唯讀快照 CSV，回傳以日期為索引的 DataFrame。"""
    import pandas as pd  # 延後 import：登錄模式不可用到 numpy/pandas

    csv_path = SNAPSHOT_DIR / PARK_FILES[park]
    if not csv_path.exists():
        raise FileNotFoundError(f"找不到唯讀來源檔：{csv_path}")

    df = pd.read_csv(csv_path)
    if "date" not in df.columns:
        raise ValueError(f"{csv_path} 缺少 date 欄位")
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df = df.sort_values("date").drop_duplicates("date", keep="last")
    df = df.set_index("date")
    return df


def _pp_scale(storage_values) -> float:
    """判斷蓄水率是否以 0~1 小數表示；若是則轉成百分點（pp）。"""
    import numpy as np

    finite = storage_values[np.isfinite(storage_values)]
    if finite.size == 0:
        return 1.0
    if float(np.max(np.abs(finite))) <= 1.5:
        return 100.0
    return 1.0


def _build_rows(df, rule: str, horizon: int, scale: float):
    """依指定氣象規則建立（視窗特徵, 目標值, 目標日期）清單。

    視窗定義：對每筆 ``target_date = t``，取 ``[t - horizon - WINDOW_LEN + 1, ..., t - horizon]``
    共 14 個連續日曆日；缺日、目標 storage 缺失、``strict_target_usable == False``、
    或視窗內 storage / 氣象值有缺值者一律排除。
    """
    import numpy as np
    import pandas as pd

    W = WINDOW_LEN
    weather_cols = list(WEATHER_COLUMNS[rule])

    dates = list(df.index)
    present = {d: i for i, d in enumerate(dates)}

    storage = df["storage"].to_numpy(dtype=float) * scale
    usable = df["strict_target_usable"].to_numpy()
    wx = {c: df[c].to_numpy(dtype=float) for c in weather_cols}

    rows = []
    for i, t in enumerate(dates):
        # 目標端：storage 必填且 usable 必為真
        tgt = storage[i]
        if not np.isfinite(tgt):
            continue
        u = usable[i]
        if u is None or (isinstance(u, float) and math.isnan(u)):
            continue
        try:
            if not bool(u):
                continue
        except (TypeError, ValueError):
            continue

        # 視窗端：14 個連續日曆日
        end = t - pd.Timedelta(days=horizon)
        start = end - pd.Timedelta(days=W - 1)
        idxs = []
        ok = True
        for k in range(W):
            d = start + pd.Timedelta(days=k)
            j = present.get(d)
            if j is None:
                ok = False
                break
            idxs.append(j)
        if not ok:
            continue

        stor = storage[np.asarray(idxs, dtype=int)]
        if not np.isfinite(stor).all():
            continue

        if weather_cols:
            wvals = np.column_stack([wx[c][np.asarray(idxs, dtype=int)] for c in weather_cols])
            if not np.isfinite(wvals).all():
                continue
        else:
            wvals = np.zeros((W, 0), dtype=float)

        feats = np.column_stack([stor, wvals])  # 每列 = [storage, 氣象...]
        rows.append((t, feats, float(tgt)))
    return rows


def _split_rows(rows, train_start_year: int):
    """依目標日期年份切分 train / val / test。"""
    train, val, test = [], [], []
    for item in rows:
        year = item[0].year
        if train_start_year <= year < VAL_YEAR:
            train.append(item)
        elif year == VAL_YEAR:
            val.append(item)
        elif year in TEST_YEARS:
            test.append(item)
    return train, val, test


def _choose_weather_rule(df, horizon: int, train_start_year: int):
    """依「train split 完整視窗數 >= 150」決定氣象特徵規則。

    回傳 ``(rule, counts)``；若 strict 與 min2 都不足 150，降級為 ``storage_only``。
    """
    counts = {}
    for rule in ("strict", "min2_fallback"):
        rows = _build_rows(df, rule, horizon, 1.0)  # 僅為計數，scale 不影響完整性
        train, _val, _test = _split_rows(rows, train_start_year)
        counts[rule] = len(train)

    if counts.get("strict", 0) >= MIN_COMPLETE_TRAIN_WINDOWS:
        return "strict", counts
    if counts.get("min2_fallback", 0) >= MIN_COMPLETE_TRAIN_WINDOWS:
        return "min2_fallback", counts
    return "storage_only", counts


def _metrics(y_true, y_pred):
    """RMSE / MAE，單位為蓄水率百分點（pp）。"""
    import numpy as np

    if y_true is None or y_pred is None:
        return {"rmse_pp": None, "mae_pp": None, "n": 0}
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    if y_true.size == 0:
        return {"rmse_pp": None, "mae_pp": None, "n": 0}
    err = y_pred - y_true
    return {
        "rmse_pp": float(np.sqrt(np.mean(err ** 2))),
        "mae_pp": float(np.mean(np.abs(err))),
        "n": int(y_true.size),
    }


def _train_and_eval_models(df, model_names, park: str, horizon: int, rule: str, train_start_year: int, out_dir: Path, dry_run: bool):
    """訓練並評估指定模型；回傳 (models_dict, meta)。

    防洩漏契約：snapshot CSV 的 ``storage`` 固定為 0–100 pp 尺度，不在切分前掃描全資料做尺度推斷。
    """
    import numpy as np

    scale = 1.0
    rows = _build_rows(df, rule, horizon, scale)
    train, val, test = _split_rows(rows, train_start_year)

    def _stack(items):
        if not items:
            return None, None
        X = np.stack([it[1] for it in items])  # (n, 14, F)
        y = np.array([it[2] for it in items], dtype=float)
        return X, y

    Xtr, ytr = _stack(train)
    Xva, yva = _stack(val)
    Xte, yte = _stack(test)

    n_feat = Xtr.shape[2] if Xtr is not None else 0
    models_out = {}

    for mname in model_names:
        if mname == "persistence":
            def _predict(X):
                if X is None:
                    return None
                return X[:, -1, 0]  # 視窗最後一天的 storage

            yhat_val = _predict(Xva)
            yhat_test = _predict(Xte)
            models_out["persistence"] = {
                "val": _metrics(yva, yhat_val),
                "test": _metrics(yte, yhat_test),
                "artifact_path": None,
            }
            _log(
                f"  persistence val_rmse={_fmt(models_out['persistence']['val']['rmse_pp'])} pp"
                f" test_rmse={_fmt(models_out['persistence']['test']['rmse_pp'])} pp"
            )
            if not dry_run:
                import joblib

                art_dir = validate_output_dir(out_dir / "models" / park)
                art_dir.mkdir(parents=True, exist_ok=True)
                art = art_dir / f"persistence_h{horizon}.joblib"
                joblib.dump(
                    {
                        "kind": "persistence",
                        "park": park,
                        "horizon": horizon,
                        "rule": rule,
                        "seed": SEED,
                        "window_len": WINDOW_LEN,
                    },
                    art,
                )
                models_out["persistence"]["artifact_path"] = _posix_rel(art)
            continue

        if mname in ("ridge", "random_forest"):
            if Xtr is None:
                models_out[mname] = {
                    "val": {"rmse_pp": None, "mae_pp": None, "n": 0},
                    "test": {"rmse_pp": None, "mae_pp": None, "n": 0},
                    "artifact_path": None,
                }
                continue

            Xtr_f = Xtr.reshape(len(Xtr), -1)
            Xva_f = None if Xva is None else Xva.reshape(len(Xva), -1)
            Xte_f = None if Xte is None else Xte.reshape(len(Xte), -1)

            if mname == "ridge":
                from sklearn.linear_model import Ridge
                from sklearn.pipeline import Pipeline
                from sklearn.preprocessing import StandardScaler

                # Scaler 僅在 train split fit
                pipe = Pipeline(
                    [
                        ("scaler", StandardScaler()),
                        ("model", Ridge(alpha=10.0)),
                    ]
                )
            else:
                from sklearn.ensemble import RandomForestRegressor

                pipe = RandomForestRegressor(
                    n_estimators=120,
                    max_depth=8,
                    random_state=SEED,
                    n_jobs=-1,
                )

            pipe.fit(Xtr_f, ytr)
            yhat_val = pipe.predict(Xva_f) if Xva_f is not None else None
            yhat_test = pipe.predict(Xte_f) if Xte_f is not None else None
            models_out[mname] = {
                "val": _metrics(yva, yhat_val),
                "test": _metrics(yte, yhat_test),
                "artifact_path": None,
            }
            _log(
                f"  {mname} val_rmse={_fmt(models_out[mname]['val']['rmse_pp'])} pp"
                f" test_rmse={_fmt(models_out[mname]['test']['rmse_pp'])} pp"
            )
            if not dry_run:
                import joblib

                art_dir = validate_output_dir(out_dir / "models" / park)
                art_dir.mkdir(parents=True, exist_ok=True)
                art = art_dir / f"{mname}_h{horizon}.joblib"
                joblib.dump(pipe, art)
                models_out[mname]["artifact_path"] = _posix_rel(art)
            continue

        if mname == "lstm":
            if Xtr is None:
                models_out["lstm"] = {
                    "val": {"rmse_pp": None, "mae_pp": None, "n": 0},
                    "test": {"rmse_pp": None, "mae_pp": None, "n": 0},
                    "artifact_path": None,
                }
                continue

            import tensorflow as tf
            from tensorflow.keras import layers
            from tensorflow.keras.callbacks import EarlyStopping
            from sklearn.preprocessing import MinMaxScaler

            tf.random.set_seed(SEED)

            scaler = MinMaxScaler()
            Xtr_f = Xtr.reshape(len(Xtr), -1)
            scaler.fit(Xtr_f)  # 僅 fit train split

            def _scale(X):
                if X is None:
                    return None
                flat = X.reshape(len(X), -1)
                return scaler.transform(flat).reshape(X.shape)

            Xtr_s = _scale(Xtr)
            Xva_s = _scale(Xva)
            Xte_s = _scale(Xte)

            model = tf.keras.Sequential(
                [
                    layers.LSTM(32, input_shape=(WINDOW_LEN, n_feat)),
                    layers.Dropout(0.2),
                    layers.Dense(1),
                ]
            )
            model.compile(optimizer=tf.keras.optimizers.Adam(learning_rate=1e-3), loss="mse")

            callbacks = []
            if Xva_s is not None and len(Xva_s) > 0:
                callbacks.append(
                    EarlyStopping(
                        monitor="val_loss", patience=5, restore_best_weights=True
                    )
                )

            model.fit(
                Xtr_s,
                ytr,
                epochs=25,
                batch_size=32,
                validation_data=(Xva_s, yva) if (Xva_s is not None and len(Xva_s) > 0) else None,
                callbacks=callbacks,
                verbose=0,
                shuffle=True,
            )

            yhat_val = model.predict(Xva_s, verbose=0).reshape(-1) if Xva_s is not None else None
            yhat_test = model.predict(Xte_s, verbose=0).reshape(-1) if Xte_s is not None else None
            models_out["lstm"] = {
                "val": _metrics(yva, yhat_val),
                "test": _metrics(yte, yhat_test),
                "artifact_path": None,
            }
            _log(
                f"  lstm val_rmse={_fmt(models_out['lstm']['val']['rmse_pp'])} pp"
                f" test_rmse={_fmt(models_out['lstm']['test']['rmse_pp'])} pp"
            )
            if not dry_run:
                import joblib

                art_dir = validate_output_dir(out_dir / "models" / park)
                art_dir.mkdir(parents=True, exist_ok=True)
                art = art_dir / f"lstm_h{horizon}.h5"
                model.save(art)
                models_out["lstm"]["artifact_path"] = _posix_rel(art)
                scaler_art = art_dir / f"lstm_h{horizon}_scaler.joblib"
                joblib.dump(scaler, scaler_art)
                models_out["lstm"]["scaler_artifact_path"] = _posix_rel(scaler_art)
            continue

    meta = {
        "n_train": int(len(train)),
        "n_val": int(len(val)),
        "n_test": int(len(test)),
        "train_data_latest": (max(it[0] for it in train).date().isoformat() if train else None),
        "val_data_latest": (max(it[0] for it in val).date().isoformat() if val else None),
        "test_data_latest": (max(it[0] for it in test).date().isoformat() if test else None),
        "storage_scale": float(scale),
    }
    return models_out, meta


def _fmt(value):
    """把指標格式化成固定四位小數字串（None 顯示為 n/a）。"""
    if value is None:
        return "n/a"
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return "n/a"


def run_training_mode(args) -> int:
    """訓練模式：讀快照 → 建模 → 產出 run_summary.json。"""
    import numpy as np  # noqa: F401  （登錄模式不會走到這裡）
    import pandas as pd  # noqa: F401

    np.random.seed(SEED)

    parks = parse_parks(args.parks)
    horizons = parse_horizons(args.horizons)
    mode = args.mode

    if args.out_dir:
        out_dir = validate_output_dir(Path(args.out_dir))
    else:
        stamp = _now_utc8().strftime("%Y%m%d_%H%M%S")
        out_dir = validate_output_dir(MANUAL_RUNS_DIR / f"run_{stamp}")

    run_id = out_dir.name
    created_at = _now_utc8().isoformat(timespec="seconds")

    model_names = MODE_MODELS[mode]
    if mode == "full":
        _log("[模式] full：含 LSTM（TensorFlow）")

    _log(f"[0/4] 準備輸出目錄：{out_dir}")

    results = {}
    for pi, park in enumerate(parks, start=1):
        csv_path = SNAPSHOT_DIR / PARK_FILES[park]
        _log(f"[{pi}/4] 讀取唯讀來源：{csv_path}")
        df = _read_snapshot(park)

        for h in horizons:
            _log(f"[{pi}/4] 開始訓練 {park} h{h} ({mode})...")
            rule, counts = _choose_weather_rule(df, h, args.train_start_year)
            if rule == "storage_only":
                _log(
                    "  ! 降級為 storage_only：strict 完整視窗 "
                    f"{counts.get('strict', 0)} 筆、min2_fallback {counts.get('min2_fallback', 0)} 筆，"
                    f"皆不足 {MIN_COMPLETE_TRAIN_WINDOWS}"
                )
            else:
                _log(f"  weather_rule_used={rule}（train 完整視窗數 {counts.get(rule, 0)}）")

            models_out, meta = _train_and_eval_models(
                df, model_names, park, h, rule, args.train_start_year, out_dir, args.dry_run
            )

            # inference_data_latest：來源 CSV 的最新觀測日
            inference_latest = df.index.max().date().isoformat()

            results.setdefault(park, {})[str(h)] = {
                "weather_rule_used": rule,
                "weather_columns": list(WEATHER_COLUMNS[rule]),
                "complete_train_windows_by_rule": counts,
                "n_train": meta["n_train"],
                "n_val": meta["n_val"],
                "n_test": meta["n_test"],
                "train_data_latest": meta["train_data_latest"],
                "inference_data_latest": inference_latest,
                "storage_scale": meta["storage_scale"],
                "models": models_out,
            }
            _log(
                f"  完成 {park} h{h}：train={meta['n_train']} val={meta['n_val']} test={meta['n_test']}"
            )

    notes = (
        "防洩漏規則：視窗固定 WINDOW_LEN=14，對每個 target_date t 取 [t-h-13, ..., t-h] 的連續日曆日；"
        "缺日、目標 storage 缺失、strict_target_usable=False 或視窗內有缺值者一律排除。"
        "scaler（StandardScaler / MinMaxScaler）僅在該 (park, horizon) 的 train split fit；"
        "EarlyStopping 僅監控 val_loss（patience=5, restore_best_weights=True）；"
        "test（2024-2025）僅供最終一次評估，絕不參與挑模或調參。"
        "所有指標單位為蓄水率百分點（pp），未使用 100%-MAPE，也未以 R² 作為準確率；"
        "登錄挑模一律以 val rmse_pp 最小者為準。"
    )

    summary = {
        "run_id": run_id,
        "created_at": created_at,
        "mode": mode,
        "parks": parks,
        "horizons": horizons,
        "train_start_year": int(args.train_start_year),
        "dry_run": bool(args.dry_run),
        "seed": SEED,
        "window_len": WINDOW_LEN,
        "val_year": VAL_YEAR,
        "test_years": list(TEST_YEARS),
        "metric_units": METRIC_UNITS,
        "source_dir": _posix_rel(SNAPSHOT_DIR),
        "models_trained": list(model_names),
        "notes": notes,
        "results": results,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "run_summary.json"
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _log(f"[4/4] 已寫出摘要：{summary_path}")
    if args.dry_run:
        _log("[dry-run] 未儲存大型模型檔（.h5 / .joblib）")
    return 0


# --------------------------------------------------------------------------------------
# 登錄模式（純標準庫 + model_registry_gate）
# --------------------------------------------------------------------------------------


def _entry_get(entry, *keys, default=None):
    """安全地從 dict / 物件取出欄位。"""
    for k in keys:
        if isinstance(entry, dict):
            if k in entry and entry[k] is not None:
                return entry[k]
        else:
            if hasattr(entry, k):
                val = getattr(entry, k)
                if val is not None:
                    return val
    return default


def _entry_matches(entry, park: str, horizon: int) -> bool:
    """判斷 registry 的一筆紀錄是否對應到 (park, horizon)。"""
    entry_park = _entry_get(entry, "park_id", "park", "park_name", "park_code", "name")
    entry_h = _entry_get(entry, "horizon", "horizon_days", "h")
    if entry_park is None or entry_h is None:
        return False
    try:
        entry_h = int(entry_h)
    except (TypeError, ValueError):
        return False
    if entry_h != int(horizon):
        return False
    park_str = str(entry_park).strip().lower()
    return park_str in (str(park).strip().lower(), str(park).strip())


def _extract_decision(raw):
    """把 evaluate_challenger_promotion 的回傳值解析成 (passed, reason)。"""
    if raw is None:
        return False, "gate 未回傳結果，視為未通過（退步不接班）"
    if isinstance(raw, tuple) and len(raw) >= 2:
        return (bool(raw[0]), str(raw[1]))
    if isinstance(raw, list) and len(raw) >= 2:
        return (bool(raw[0]), str(raw[1]))
    if isinstance(raw, bool):
        return raw, ("通過 gate" if raw else "退步不接班")
    if isinstance(raw, dict):
        passed = None
        for k in ("passed", "promote", "promoted", "accept", "approved", "ok", "should_promote"):
            if k in raw:
                passed = raw[k]
                break
        if passed is None:
            passed = raw.get("decision") in (True, "promote", "pass", "approve")
        reason = _entry_get(raw, "reason", "message", "detail", "explanation", default="")
        return (bool(passed), str(reason))
    return bool(raw), str(raw)


def _resolve_table_name(mrg) -> str:
    """回傳 registry 資料表名稱（固定為 risk.model_registry）。"""
    return "risk.model_registry"


def _write_registry_record(mrg, table, park_id, horizon, record: dict, *, retire_existing_champion: bool):
    """透過 mrg.run_psql + mrg.sql_lit 在單一 SQL 交易中寫入 risk.model_registry。"""
    sql_lit = mrg.sql_lit
    retire_sql = ""
    if retire_existing_champion:
        retire_sql = (
            f"UPDATE {table} SET role = {sql_lit('retired')} "
            f"WHERE park_id = {sql_lit(park_id)} AND horizon = {int(horizon)} "
            f"AND role = {sql_lit('champion')};\n"
        )
    fields = [
        "park_id", "horizon", "model_version", "role",
        "last_trained_at", "train_data_latest", "inference_data_latest",
        "val_rmse", "val_mae", "qc_passed", "promoted_reason", "artifact_path",
    ]
    values = {
        "park_id": park_id,
        "horizon": int(horizon),
        "model_version": record["model_version"],
        "role": record["role"],
        "last_trained_at": record["last_trained_at"],
        "train_data_latest": record["train_data_latest"],
        "inference_data_latest": record["inference_data_latest"],
        "val_rmse": record["val_rmse"],
        "val_mae": record["val_mae"],
        "qc_passed": bool(record["qc_passed"]),
        "promoted_reason": record.get("promoted_reason") or record.get("reason") or "",
        "artifact_path": record["artifact_path"],
    }
    cols = ", ".join(fields)
    vals = ", ".join(sql_lit(values[f]) for f in fields)
    updates = ", ".join(
        f"{f} = EXCLUDED.{f}" for f in fields if f not in ("park_id", "horizon", "model_version")
    )
    sql = (
        "BEGIN;\n"
        f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE;\n"
        + (
            "DO $$\n"
            "DECLARE v_champ double precision;\n"
            "BEGIN\n"
            f"  IF NOT ({sql_lit(bool(record['qc_passed']))}) THEN\n"
            "    RAISE EXCEPTION 'qc_failed';\n"
            "  END IF;\n"
            f"  SELECT val_rmse INTO v_champ FROM {table}\n"
            f"   WHERE park_id = {sql_lit(park_id)} AND horizon = {int(horizon)} AND role = 'champion'\n"
            "   LIMIT 1;\n"
            f"  IF v_champ IS NOT NULL AND {sql_lit(float(record['val_rmse']))} > v_champ THEN\n"
            "    RAISE EXCEPTION 'rmse_regressed_race';\n"
            "  END IF;\n"
            f"  UPDATE {table} SET role = 'retired'\n"
            f"   WHERE park_id = {sql_lit(park_id)} AND horizon = {int(horizon)} AND role = 'champion';\n"
            "END $$;\n"
            if retire_existing_champion
            else ""
        )
        + f"INSERT INTO {table} ({cols}) VALUES ({vals})\n"
        + f"ON CONFLICT (park_id, horizon, model_version) DO UPDATE SET {updates};\n"
        + "COMMIT;\n"
    )
    mrg.run_psql(sql)


def run_register_mode(args) -> int:
    """登錄模式：純標準庫 + 既有 model_registry_gate.py。"""
    summary_path = Path(args.register_summary).resolve()
    validate_output_dir(summary_path.parent)
    if not summary_path.exists():
        raise FileNotFoundError(f"找不到 run_summary.json：{summary_path}")

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    run_id = str(summary.get("run_id") or summary_path.parent.name)
    mode = str(summary.get("mode") or args.mode or "quick")
    if mode not in ("quick", "full"):
        raise ValueError(f"摘要含非法 mode：{mode!r}")
    results = summary.get("results") or {}
    if not isinstance(results, dict):
        raise ValueError("摘要 results 必須為 dict")

    sys.path.insert(0, str(HERE))
    import model_registry_gate as mrg  # 僅登錄模式才需要

    db_connected = True
    registry = []
    try:
        registry = mrg.list_model_registry() or []
    except Exception as exc:
        if args.dry_run:
            db_connected = False
            registry = []
            _log(f"[warn] 無法連線 Docker DB（dry-run 改用空清單）：{exc}")
        else:
            raise

    table = _resolve_table_name(mrg)
    decisions = []
    now_iso = _now_utc8().isoformat(timespec="seconds")

    for park in sorted(results.keys()):
        if park not in PARK_FILES:
            raise ValueError(f"摘要含非白名單園區：{park!r}")
        for h_key in sorted(results[park].keys(), key=lambda x: int(x)):
            h = int(h_key)
            if h not in (7, 14):
                raise ValueError(f"摘要含非白名單預測期：{h}")
            entry = results[park][h_key]
            models_dict = entry.get("models") or {}
            best_name, best = select_best_by_val_rmse(models_dict)

            if best_name is None:
                decisions.append(
                    {
                        "park": park,
                        "horizon": h,
                        "model_name": None,
                        "model_version": None,
                        "role": "skipped",
                        "promoted": False,
                        "qc_passed": False,
                        "reason": "沒有具備有效 val rmse_pp 的候選模型，跳過登錄",
                    }
                )
                _log(f"[登錄] {park} h{h}：無有效候選模型，跳過")
                continue

            val = best.get("val") or {}
            # 僅依 validation 指標與既有明確 qc_passed 欄位判定 QC，不讓 test 影響晉升資格（防洩漏）
            explicit_qc_fail = (entry.get("qc_passed") is False) or (best.get("qc_passed") is False)
            metric_ok = (not explicit_qc_fail) and all(
                _finite_positive(val.get(k)) for k in ("rmse_pp", "mae_pp")
            )
            model_version = f"manual_{mode}_{best_name}_{run_id}"
            artifact_path = best.get("artifact_path")
            if not args.dry_run and artifact_path:
                art_abs = (REPO_ROOT / str(artifact_path)).resolve()
                validate_output_dir(art_abs.parent)
                if not art_abs.exists():
                    metric_ok = False

            challenger = {
                "park_id": park,
                "horizon": h,
                "model_version": model_version,
                "model_name": best_name,
                "qc_passed": bool(metric_ok),
                "val_rmse": val.get("rmse_pp"),
                "val_mae": val.get("mae_pp"),
                "artifact_path": artifact_path,
                "train_data_latest": entry.get("train_data_latest"),
                "inference_data_latest": entry.get("inference_data_latest"),
                "last_trained_at": summary.get("created_at") or now_iso,
            }

            if not metric_ok:
                reason = "QC 未通過：val/test 的 rmse_pp 或 mae_pp 缺失、非有限值或 <= 0"
                decisions.append(
                    {
                        **challenger,
                        "role": "challenger",
                        "promoted": False,
                        "qc_passed": False,
                        "reason": reason,
                    }
                )
                _log(f"[登錄] {park} h{h}：{reason}")
                continue

            current_champion = None
            for reg in registry:
                if not _entry_matches(reg, park, h):
                    continue
                role = str(_entry_get(reg, "role", default="") or "").lower()
                if role == "champion":
                    current_champion = reg
                    break

            try:
                raw = mrg.evaluate_challenger_promotion(challenger, current_champion)
            except Exception as exc:
                raise RuntimeError(
                    f"evaluate_challenger_promotion 執行失敗（{park} h{h}）：{exc}"
                ) from exc
            passed, gate_reason = _extract_decision(raw)

            if passed:
                record = dict(challenger)
                record["role"] = "champion"
                record["promoted_reason"] = gate_reason or "通過 gate，晉升為 champion"
                if args.dry_run:
                    _log(f"[dry-run] {park} h{h} 將晉升為 champion（未寫入 DB）：{model_version}")
                else:
                    _write_registry_record(mrg, table, park, h, record, retire_existing_champion=True)
                    _log(f"[登錄] {park} h{h} 晉升為 champion：{model_version}")
                decisions.append(
                    {
                        **record,
                        "promoted": True,
                        "qc_passed": True,
                        "reason": record["promoted_reason"],
                        "db_written": (not args.dry_run),
                    }
                )
            else:
                old_rmse = _entry_get(current_champion, "val_rmse", "val_rmse_pp", default=None)
                if old_rmse is None:
                    reason = f"留守 challenger：{gate_reason or 'gate 未通過（退步不接班）'}"
                else:
                    reason = (
                        f"留守 challenger：val RMSE {float(challenger['val_rmse']):.4f} pp"
                        f" > 原版 {float(old_rmse):.4f} pp（退步不接班）"
                    )
                record = dict(challenger)
                record["role"] = "challenger"
                record["promoted_reason"] = reason
                if not args.dry_run:
                    _write_registry_record(mrg, table, park, h, record, retire_existing_champion=False)
                decisions.append(
                    {
                        **record,
                        "promoted": False,
                        "qc_passed": True,
                        "reason": reason,
                        "current_champion": current_champion,
                        "db_written": (not args.dry_run),
                    }
                )
                _log(f"[登錄] {park} h{h}：{reason}")

    summary["gate_decisions"] = decisions
    summary["db_connected"] = db_connected
    summary["registered_at"] = now_iso
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _log(f"[登錄] gate_decisions 已寫回：{summary_path}")

    if args.dry_run:
        _log("[dry-run] 以下為完整 JSON 摘要（未寫入 DB）：")
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)

    return 0


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """建立 argparse 解析器（僅標準庫）。"""
    p = argparse.ArgumentParser(
        prog="manual_retrain.py",
        description="人工重訓 + 模型登錄工具（訓練模式：WSL Python 3.10；登錄模式：Windows Python 3.14）",
    )
    p.add_argument(
        "--parks",
        default="hsinchu,central,southern",
        help="以逗號分隔的水庫白名單子集（預設：hsinchu,central,southern）",
    )
    p.add_argument(
        "--horizons",
        default="7,14",
        help="以逗號分隔的預測天數白名單子集 {7,14}（預設：7,14）",
    )
    p.add_argument(
        "--mode",
        choices=["quick", "full"],
        default="quick",
        help="quick = persistence/ridge/random_forest；full = 另加 lstm（預設：quick）",
    )
    p.add_argument(
        "--train-start-year",
        type=int,
        choices=[2014, 2016],
        default=2016,
        help="訓練起始年份（預設：2016；訓練區間為 [start, 2023)）",
    )
    p.add_argument(
        "--out-dir",
        default=None,
        help="輸出目錄（必須位於 data/research/manual_runs/ 底下；預設自動建立 run_YYYYMMDD_HHMMSS）",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="dry-run：照常計算並寫 run_summary.json，但不存大型模型檔（登錄模式則不寫 DB）",
    )
    p.add_argument(
        "--register-summary",
        default=None,
        help="指定 run_summary.json 路徑則進入登錄模式（Windows Python 3.14，不 import numpy/sklearn/tensorflow）",
    )
    return p


def main(argv=None) -> int:
    """主流程。"""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.register_summary:
        # 登錄模式：完全不 import numpy / pandas / sklearn / tensorflow
        return run_register_mode(args)
    return run_training_mode(args)


if __name__ == "__main__":
    sys.exit(main())
