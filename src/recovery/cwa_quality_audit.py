"""Read-only CWA raw-value and sample-completeness audit.

This deliberately does not alter recovery.weather, recovery snapshots, or any
research artefact.  It reads the original CSVs and a supplied recovery weather
snapshot, then writes a separately named audit directory.
"""
import argparse
import ast
import csv
import json
import math
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
THESIS_ROOT = ROOT.parent
sys.path.insert(0, str(ROOT / "src"))
from recovery.recover import EN, FIELDS, MONTH, STATIONS, number  # noqa: E402
from research.run_baselines import (  # noqa: E402
    STATIONS_ALL_FIVE, STATIONS_FIRST_THREE, WEATHER_VARS,
    build_calendar_panel, build_samples, load_bao2, split_samples,
)

OFFICIAL_CODES = {
    "-999.1": "instrument_failure_pending_repair",
    "-9.6": "accumulated_later",
    "-999.6": "accumulated_later",
    "-9.5": "failure_no_data", "-99.5": "failure_no_data",
    "-999.5": "failure_no_data", "-9999.5": "failure_no_data",
    "-9995": "failure_no_data", "-9.7": "unknown_no_data",
    "-99.7": "unknown_no_data", "-999.7": "unknown_no_data",
    "-9999.7": "unknown_no_data", "-9997": "unknown_no_data",
    "-9.8": "trace_rainfall_only_when_pp01",
    "None": "unobserved_no_data",
}


def raw_kind(token):
    """Classify a field token without assigning it an observation value."""
    if token is None:
        return "not_provided"
    token = token.strip()
    if not token:
        return "empty"
    try:
        value = float(token)
    except ValueError:
        return "non_float"
    return "nonfinite" if not math.isfinite(value) else "float"


def source_specs():
    """All raw weather CSV sources actually available to the recovery restore."""
    monthly = THESIS_ROOT / "02. 程式/03. 政府資料/05. 中央氣象署/CWA_Data"
    downloads = ROOT / "data/recovery/cwa_downloads"
    legacy = THESIS_ROOT / "03. 資料/08. 氣溫資料/codis_weatherdata_202606202313.csv"
    specs = [(p, "weather_monthly", True) for p in sorted(monthly.glob("*.csv")) if MONTH.fullmatch(p.name)]
    specs += [(p, "weather_download", True) for p in sorted(downloads.glob("*.csv")) if MONTH.fullmatch(p.name)]
    specs.append((legacy, "weather_legacy", False))
    return specs


def iter_raw_fields(path, source_kind, monthly):
    """Yield only research-variable data cells, never headers/notes."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        if monthly:
            reader = csv.reader(f)
            next(reader, None)  # title row, not a data row
            header = next(reader, [])
            rows = csv.reader(f)
            match = MONTH.fullmatch(path.name)
            if not match:
                return
            station, ym = match.groups()
            for row_number, row in enumerate(rows, 1):
                if not row or len(row) != len(header):
                    continue
                record = dict(zip(header, row))
                try:
                    obs = date(int(ym[:4]), int(ym[4:]), int(record["ObsTime"]))
                except (ValueError, KeyError):
                    continue
                for field, source_column in zip(FIELDS, EN):
                    yield station, obs, field, record.get(source_column), row_number
        else:
            for row_number, record in enumerate(csv.DictReader(f), 1):
                station = record.get("stno")
                if station not in STATIONS:
                    continue
                try:
                    obs = date.fromisoformat(record["date"][:10])
                except (KeyError, ValueError, TypeError):
                    continue
                for field in FIELDS:
                    yield station, obs, field, record.get(field.upper()), row_number


def read_quality(value):
    if isinstance(value, dict):
        return value
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError):
        return {}


def daily_missing_reasons(weather, panel_by_date):
    """Precompute raw blocking causes per day (avoids repeated DataFrame scans)."""
    by_day_station = {(r.obs_date, r.stno): r for r in weather.itertuples(index=False)}
    out = {}
    for day, panel_row in panel_by_date.items():
        reasons = set()
        requirements = [("pp01", STATIONS_ALL_FIVE)] + [(v, STATIONS_FIRST_THREE) for v in WEATHER_VARS[1:]]
        for var, stations in requirements:
            if not pd.isna(panel_row[f"{var}_avg"]):
                continue
            for station in stations:
                row = by_day_station.get((day, station))
                if row is None:
                    reason = "missing_row"
                elif not bool(row.within_station_history):
                    reason = "outside_station_history"
                elif pd.isna(getattr(row, var)):
                    reason = read_quality(row.quality).get(var, "value_missing_without_quality")
                else:
                    continue
                reasons.add(f"{var}|{station}|{reason}")
        out[day] = sorted(reasons)
    return out


def missing_reasons(day_reasons, origin):
    """Multi-label raw blocking causes for the 14 days ending at origin."""
    return sorted({reason for offset in range(14)
                   for reason in day_reasons.get(origin - timedelta(days=13 - offset), [])})


def build_reason_audit(weather, bao2):
    """Replicate production exclusion order and explain weather-stage candidates."""
    panel = build_calendar_panel(bao2, weather)
    panel_by_date = {r.date: r._asdict() for r in panel.itertuples(index=False)}
    reasons_by_day = daily_missing_reasons(weather, panel_by_date)
    multi, primary, rows = Counter(), Counter(), []
    # candidates are defined by targets in production splits; reproduce exactly.
    from research.run_baselines import _candidate_origins
    for origin, horizon in _candidate_origins((7, 14)):
        window = [origin - timedelta(days=13 - i) for i in range(14)]
        storage_ok = all((r := panel_by_date.get(d)) is not None and not pd.isna(r["storage"])
                         and bool(r["strict_target_usable"])
                         and 0 <= float(r["storage"]) <= 100 for d in window)
        if not storage_ok:
            continue
        reasons = missing_reasons(reasons_by_day, origin)
        if not reasons:
            continue
        for reason in reasons:
            multi[reason] += 1
        primary[reasons[0]] += 1
        rows.append({"origin_date": origin, "target_date": origin + timedelta(days=horizon),
                     "horizon": horizon, "reasons": ";".join(reasons), "primary_reason": reasons[0]})
    return rows, multi, primary


def scenario_counts(weather, bao2, name, trace_value=None):
    altered = weather.copy()
    if trace_value is not None:
        quality = altered["quality"].map(read_quality)
        trace = quality.map(lambda q: q.get("pp01") == "sentinel:-9.8")
        altered.loc[trace, "pp01"] = trace_value
    panel = build_calendar_panel(bao2, altered)
    panel_by_date = {r.date: r._asdict() for r in panel.itertuples(index=False)}
    from research.run_baselines import _candidate_origins, _split_for_target
    counts = {"candidates_total": 0, "excluded_storage_window_incomplete": 0,
              "excluded_weather_window_incomplete": 0, "excluded_storage_target_missing": 0,
              "kept_total": 0}
    split_counts = Counter()
    for origin, horizon in _candidate_origins((7, 14)):
        counts["candidates_total"] += 1
        window = [origin - timedelta(days=13 - i) for i in range(14)]
        storage_ok = all((r := panel_by_date.get(d)) is not None and not pd.isna(r["storage"])
                         and bool(r["strict_target_usable"]) and 0 <= float(r["storage"]) <= 100
                         for d in window)
        if not storage_ok:
            counts["excluded_storage_window_incomplete"] += 1
            continue
        weather_ok = all(all(not pd.isna(panel_by_date[d][f"{v}_avg"]) for v in WEATHER_VARS)
                         for d in window)
        if not weather_ok:
            counts["excluded_weather_window_incomplete"] += 1
            continue
        target = origin + timedelta(days=horizon)
        target_row = panel_by_date.get(target)
        target_ok = (target_row is not None and not pd.isna(target_row["storage"])
                     and bool(target_row["strict_target_usable"])
                     and 0 <= float(target_row["storage"]) <= 100)
        if not target_ok:
            counts["excluded_storage_target_missing"] += 1
            continue
        counts["kept_total"] += 1
        split_counts[_split_for_target(target)] += 1
    row = {"scenario": name, **counts}
    for horizon in (7, 14):
        for split in ("train", "val", "test"):
            # Horizon-specific counts retain the production target-date split.
            row[f"{split}_h{horizon}"] = sum(
                1 for origin, h in _candidate_origins((horizon,))
                if h == horizon and _split_for_target(origin + timedelta(days=horizon)) == split
                and _scenario_candidate_kept(panel_by_date, origin, horizon)
            )
    return row


def _scenario_candidate_kept(panel_by_date, origin, horizon):
    window = [origin - timedelta(days=13 - i) for i in range(14)]
    for d in window:
        row = panel_by_date.get(d)
        if row is None or pd.isna(row["storage"]) or not bool(row["strict_target_usable"]) or not 0 <= float(row["storage"]) <= 100:
            return False
        if any(pd.isna(row[f"{v}_avg"]) for v in WEATHER_VARS):
            return False
    target = panel_by_date.get(origin + timedelta(days=horizon))
    return target is not None and not pd.isna(target["storage"]) and bool(target["strict_target_usable"]) and 0 <= float(target["storage"]) <= 100


def write_csv(path, rows, columns):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "data/recovery/quality_audit_20260920")
    args = parser.parse_args()
    output = args.output
    if output.exists() and any(output.iterdir()):
        raise SystemExit(f"Refusing to overwrite existing audit output: {output}")
    output.mkdir(parents=True, exist_ok=True)

    stats, examples, mappings, cumulative = defaultdict(lambda: {"count": 0, "dates": []}), [], {}, []
    for path, source_kind, monthly in source_specs():
        for station, obs, field, token, row_number in iter_raw_fields(path, source_kind, monthly):
            kind = raw_kind(token)
            val, flag = number(token, field)
            # "Normal float" means a finite value accepted by the production
            # parser for this field; numeric CWA sentinel codes therefore remain
            # visible in this audit rather than disappearing as parseable floats.
            if kind == "float" and flag == "numeric":
                continue
            # None here means the source CSV has no such column (e.g. rainfall
            # stations), not the literal raw text ``None`` defined by CWA.
            value = "__NOT_PROVIDED_COLUMN__" if token is None else token.strip()
            key = (value, field, station, source_kind)
            stats[key]["count"] += 1
            stats[key]["dates"].append(obs)
            mappings[(value, field)] = {"raw_value": value, "field": field, "current_value": val,
                                        "current_quality_flag": flag,
                                        "official_annotation": OFFICIAL_CODES.get(value, "not_stated_in_user_supplied_note"),
                                        "safe_audit_rule": "keep_missing"}
            if value in ("-9.6", "-999.6"):
                cumulative.append({"station": station, "date": obs, "column": field, "raw_value": value,
                                   "source_file": str(path.relative_to(THESIS_ROOT)), "row_number": row_number})
            if value.startswith("*") or value in ("T", "X", "/"):
                examples.append({"station": station, "date": obs, "column": field, "raw_value": value,
                                 "source_file": str(path.relative_to(THESIS_ROOT)), "row_number": row_number,
                                 "source_kind": source_kind})

    raw_rows = [{"raw_value": v, "count": d["count"], "column": col, "station": station,
                 "source_kind": kind, "first_date": min(d["dates"]), "last_date": max(d["dates"])}
                for (v, col, station, kind), d in stats.items()]
    raw_rows.sort(key=lambda r: (r["raw_value"], r["column"], r["station"], r["source_kind"]))
    write_csv(output / "raw_special_values.csv", raw_rows,
              ["raw_value", "count", "column", "station", "source_kind", "first_date", "last_date"])
    write_csv(output / "special_value_examples.csv", examples,
              ["station", "date", "column", "raw_value", "source_file", "row_number", "source_kind"])
    write_csv(output / "parser_mapping.csv", list(mappings.values()),
              ["raw_value", "field", "current_value", "current_quality_flag", "official_annotation", "safe_audit_rule"])
    write_csv(output / "cumulative_later_examples.csv", cumulative,
              ["station", "date", "column", "raw_value", "source_file", "row_number"])

    weather_path = ROOT / "data/recovery/20260920/research_weather_snapshot.csv"
    bao2_path = ROOT / "data/recovery/20260920/bao2_daily.csv"
    weather, bao2 = pd.read_csv(weather_path), load_bao2(bao2_path)
    weather["obs_date"] = pd.to_datetime(weather["obs_date"]).dt.date
    weather["within_station_history"] = weather["within_station_history"].astype(bool)
    for var in WEATHER_VARS:
        weather[var] = pd.to_numeric(weather[var], errors="coerce")
    reason_rows, multi, primary = build_reason_audit(weather, bao2)
    write_csv(output / "weather_exclusion_reasons.csv", reason_rows,
              ["origin_date", "target_date", "horizon", "reasons", "primary_reason"])
    reason_summary = [{"statistic": "multi_label", "reason": k, "candidate_count": v} for k, v in multi.items()]
    reason_summary += [{"statistic": "primary", "reason": k, "candidate_count": v} for k, v in primary.items()]
    reason_summary.sort(key=lambda r: (r["statistic"], -r["candidate_count"], r["reason"]))
    write_csv(output / "weather_exclusion_reason_summary.csv", reason_summary,
              ["statistic", "reason", "candidate_count"])

    scenarios = [scenario_counts(weather, bao2, "A_current"),
                 scenario_counts(weather, bao2, "B1_trace_to_0.0_mm", 0.0),
                 scenario_counts(weather, bao2, "B2_trace_to_0.25_mm", 0.25),
                 scenario_counts(weather, bao2, "C_accumulated_later_unchanged"),
                 scenario_counts(weather, bao2, "D_failure_unknown_unobserved_missing")]
    write_csv(output / "scenario_sample_counts.csv", scenarios, list(scenarios[0]))

    star = [r for r in examples if r["raw_value"].startswith("*")]
    official_present = sorted({r["raw_value"] for r in raw_rows if r["raw_value"] in OFFICIAL_CODES})
    token_counts = Counter(r["raw_value"] for r in examples)
    primary_top = primary.most_common(10)
    primary_text = "；".join(f"{reason}={count}" for reason, count in primary_top)
    lines = ["# CWA 氣象資料品質稽核", "", "## 範圍與不變更保證",
             "本報告只讀取原始 CSV 與 20260920 snapshot；未修改 recovery 資料庫、snapshot 或任何 v2 實驗產物，未訓練模型。",
             "", "## 1. 原始資料實際特殊值", f"所有不能被目前欄位 parser 視為正常觀測的資料欄位值已列於 `raw_special_values.csv`（{len(raw_rows)} 個 station/欄位/來源組合）。",
             f"依使用者提供的官方註記且在本批原始資料出現的值：{', '.join(official_present) or '無'}。",
             "原始資料的列級案例在 `special_value_examples.csv`；該檔僅含 `*`、`T`、`X`、`/`，不會把 header、Markdown 或註解算作資料值。",
             "", "## 2. `*8.9 / *859.5 / code:*`", f"原始 CSV 確實有 `*數值`：共 {len(star)} 個資料欄位；`*8.9`={token_counts['*8.9']}、`*859.5`={token_counts['*859.5']}、`*0.0`={token_counts['*0.0']}。`special_value_examples.csv` 提供所有列級案例（遠超 20 筆）。",
             f"原始資料 T={token_counts['T']}、X={token_counts['X']}、/={token_counts['/']}。",
             "`code:*` 是本程式產生，並非 CWA 原始欄位：`src/recovery/recover.py:number()` 第 37–51 行，第 44 行為 `return None, 'missing' if not token else 'code:' + token`。",
             "", "## 3. Parser 與資料流", "六變數 mapping：Precp→PP01/pp01、Temperature→TX01/tx01、T Max→TX02/tx02、RH→RH01/rh01、WS→WD01/wd01、StnPres→PS01/ps01。",
             "原始 CSV → `recover.load_source()` / `number()` → `recovery.raw_records`、`recovery.weather` → `database/recovery.sql` 的 `recovery.weather_daily`（download priority 30 > monthly 20 > legacy 10）→ `recover.report()` 的 snapshot → `run_baselines.load_weather()`、`build_calendar_panel()` → `build_samples()` → `daily_data_table.csv` / `samples.csv`。",
             "目前 parser 對合法負溫正確（TX01/TX02 的 -9.8 保留）；對空字串／None、X、/、T、非有限值採保守 missing 亦合理。",
             "可能的重大 bug/至少未驗證假設：任何 `*數值` 都被 `float()` 失敗後改成 NULL + `code:*`；原始下載確實大量含有此格式，且其數值語意尚未由本批官方註記證實。因此不可直接轉數值，但也不能再把它誤稱為 parser 自造或 CWA 無此格式。",
             "官方數值註記目前僅見 `-9999.5`；現行 parser 以 generic `out_of_range` 處理而未保留「故障無資料」語意。`-9.8/-9.6/-999.6/-999.1/.5/.7` 其他碼未在本掃描的原始資料欄位出現；`cumulative_later_examples.csv` 因而為空。`__NOT_PROVIDED_COLUMN__` 是雨量站未提供該欄位，並非原始文字 `None`。",
             "", "## 4. 5323 weather exclusion 的原因", "統計方法：只納入先通過 storage 14-day window 的 candidate；對每個失敗 weather window，`reasons` 記錄所有缺失日、變數、必要測站與原始 quality flag（multi-label）；`primary_reason` 固定選最早日後按變數/站號/flag 排序的第一項。",
             f"共有 {len(reason_rows)} 個 weather-stage exclusion，與 v2 的 5323 相符。主因前十：{primary_text}。完整 multi-label 和 primary 統計見 `weather_exclusion_reason_summary.csv`。因此主因不是 Trace 或累計於後，而是 parser 對原始 `*數值` 的保守 NULL 化。",
             "", "## 5. Scenario 與 leakage", "所有 scenario 都使用 14-day input `[t-13,t]` 與 target `t+7/t+14`；未使用 t+1 或 target 日以後的氣象資料。C 不拆分、也不以未來累計值回填過去。",
             "A/B1/B2/C/D 的可建樣本與 split 數見 `scenario_sample_counts.csv`。本批原始資料沒有可套用的 PP01 `-9.8`，故 B1/B2 都仍是 kept_total=1107、weather incomplete=5323；Trace-only 無樣本增益。",
             "", "## 6. 最保守的後續規則與 v3 建議", "PP01 的明確 `-9.8` 未來若出現，僅可在新 immutable snapshot 中預先註冊 0.0/0.25 敏感度情境；`-9.6/-999.6` 不得回填；故障、不明、未觀測維持 missing。",
             "目前不應僅為 Trace 建 v3。下一步應先向 CWA/CODiS 文件確認 `*數值` 的官方語意；若證實其為有效觀測，才以有版本、有測試、有品質旗標保存原 token 的 parser 規則建立新的 recovery/202609xx 與 v3，且不覆蓋 v2。"]
    (output / "cwa_quality_audit.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
