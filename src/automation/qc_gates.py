"""M2 QC gates for the 8-reservoir water-scarcity thesis pipeline.

Six *pure* gate functions plus a thin CLI that wires them to the PostgreSQL
recovery database (via ``native or Docker psql``) and to the CQD historical
reservoir archive.

Pure gates (no I/O, no globals mutated):
    1. gate1_physical_bounds        - physical plausibility of one observation
    2. gate2_temporal_consistency  - data_date / observation_time / available_at
    3. gate3_single_day_jump       - causal single-day storage-rate jumps
    4. gate4_cqd_crosscheck        - DB vs. CQD same-day cross validation
    5. gate5_sliding_window_quarantine - look-back window contamination
    6. gate6_time_replay_test      - causality (time replay) proof

Environment notes:
    * Windows / CPython 3.14, no psycopg2, no scikit-learn.
    * All DB access goes through ``subprocess`` -> ``native or Docker psql``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import os
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# --------------------------------------------------------------------------
# Project layout / constants
# --------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "parks_config.json"
DEFAULT_CQD_DIR = PROJECT_ROOT / "data" / "automation" / "20261224" / "cqd_reservoir_history"
DEFAULT_SAMPLES_CSV = PROJECT_ROOT / "data" / "research" / "recovery_baselines_v2" / "samples.csv"
DEFAULT_OUT_DIR = PROJECT_ROOT / "data" / "automation" / "qc_m2"

PSQL_CONTAINER = "thesis-recovery-db-1"
PSQL_USER = "thesis"
PSQL_DB = "thesis_recovery"
PSQL_BASE = [
    "docker",
    "exec",
    "-i",
    PSQL_CONTAINER,
    "psql",
    "-U",
    PSQL_USER,
    "-d",
    PSQL_DB,
    "-v",
    "ON_ERROR_STOP=1",
    "-t",
    "-A",
]

# Canonical reservoir order used by every artifact of this module.
TARGET_RESERVOIR_IDS: tuple[int, ...] = (23, 22, 49, 106, 30, 39, 56, 12)

# Single-day jump thresholds (percentage points).
JUMP_THRESHOLD_PP: dict[int, float] = {23: 10.0}
DEFAULT_JUMP_THRESHOLD_PP = 15.0

HEAVY_RAINFALL_MM = 50.0
CQD_CONFLICT_PP = 2.0
DEFAULT_CQD_THRESHOLD_PP = 2.0
DEFAULT_WINDOW_DAYS = 13

# Audit windows for the 2016-2017 month/day swap investigation.
FOCUS_WINDOWS: tuple[tuple[str, str], ...] = (
    ("2016-01-02", "2016-01-04"),
    ("2017-01-02", "2017-01-04"),
    ("2017-03-31", "2017-04-06"),
    ("2017-06-01", "2017-06-06"),
)

MM_AUDIT_START = date(2016, 1, 1)
MM_AUDIT_END = date(2017, 12, 31)

_NULL_TOKENS = {"", "NULL", "NONE", "NAN", "NA", "N/A", "-", "\\N"}
_ROW_COUNT_RE = re.compile(r"^\(\d+\s+rows?\)$", re.IGNORECASE)


# --------------------------------------------------------------------------
# Small helpers (shared by gates + CLI)
# --------------------------------------------------------------------------


def _to_float(value: Any) -> float | None:
    """Best-effort float conversion; returns None for blanks / non-numbers."""
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if hasattr(value, "to_pydatetime"):  # pandas Timestamp
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    text = str(value).strip()
    if text.upper() in _NULL_TOKENS:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _parse_date(value: Any) -> date | None:
    """Parse a date/datetime-ish value into a ``date`` (never raises)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if hasattr(value, "to_pydatetime"):
        try:
            return value.to_pydatetime().date()
        except Exception:  # pragma: no cover - defensive
            return None
    text = str(value).strip()
    if not text:
        return None
    normalized = text.replace("/", "-")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(normalized).date()
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y-%m-%dT%H:%M:%S",
        "%Y%m%d",
    ):
        try:
            return datetime.strptime(normalized, fmt).date()
        except ValueError:
            continue
    return None


def _date_key(value: Any) -> str | None:
    """ISO ``YYYY-MM-DD`` key, or None when unparsable."""
    parsed = _parse_date(value)
    return parsed.isoformat() if parsed else None


def _normalize_reservoir_name(name: Any) -> str:
    """Normalize a reservoir name by dropping the trailing ``水庫`` suffix."""
    text = str(name or "").strip().replace("\u3000", "")
    if text.endswith("水庫"):
        text = text[: -len("水庫")]
    return text.strip()


def _canonical_json(payload: Any) -> str:
    """Deterministic JSON text used for bit-exact comparisons."""
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sorted_rows(rows: Iterable[dict]) -> list[dict]:
    """Stable chronological sort by (data_date, observation_time)."""
    materialized = [dict(r) for r in rows]

    def _key(row: dict) -> tuple[str, str]:
        data_date = _date_key(row.get("data_date")) or ""
        obs_time = str(row.get("observation_time") or "")
        return data_date, obs_time

    materialized.sort(key=_key)
    return materialized


# --------------------------------------------------------------------------
# Gate 1 - physical bounds
# --------------------------------------------------------------------------


def gate1_physical_bounds(record: dict) -> list[str]:
    """Physical plausibility of a single observation record.

    Checks:
        * ``storage_rate`` present, finite and within [0, 100] (percent)
        * ``capacity_10k_m3`` present, finite and strictly positive
        * ``effective_storage`` (when present) finite and >= 0

    Returns a list of flag codes (empty when the record is physically sane).
    """
    flags: list[str] = []

    rate = _to_float(record.get("storage_rate"))
    if rate is None:
        flags.append("storage_rate_missing")
    elif not math.isfinite(rate):
        flags.append("storage_rate_not_finite")
    elif not (0.0 <= rate <= 100.0):
        flags.append("storage_rate_out_of_range")

    capacity = _to_float(record.get("capacity_10k_m3"))
    if capacity is None:
        flags.append("capacity_missing")
    elif not math.isfinite(capacity):
        flags.append("capacity_not_finite")
    elif capacity <= 0.0:
        flags.append("capacity_non_positive")

    storage = _to_float(record.get("effective_storage"))
    if storage is not None:
        if not math.isfinite(storage):
            flags.append("effective_storage_not_finite")
        elif storage < 0.0:
            flags.append("effective_storage_negative")

    return flags


# --------------------------------------------------------------------------
# Gate 2 - temporal consistency
# --------------------------------------------------------------------------


def gate2_temporal_consistency(
    record: dict, cutoff_date: str | None = None
) -> tuple[list[str], int | None]:
    """Validate the temporal relationship between the fields of one record.

    ``data_date`` is the retrieval date, ``observation_time`` the observed
    moment and ``available_at`` (optional) the publication moment.

    Returns ``(flags, offset_days)`` where ``offset_days`` is
    ``(obs_date - data_date).days`` (None when it cannot be computed).
    The original dates are never rewritten.
    """
    flags: list[str] = []
    offset_days: int | None = None

    data_date = _parse_date(record.get("data_date"))
    obs_date = _parse_date(record.get("observation_time"))
    available_at = _parse_date(record.get("available_at"))

    if data_date is None:
        flags.append("data_date_invalid")
        flags.append("obs_date_mismatch")
    else:
        if obs_date is None:
            flags.append("obs_date_mismatch")
        else:
            offset_days = (obs_date - data_date).days
            if obs_date != data_date:
                flags.append("obs_date_mismatch")

    if cutoff_date is not None:
        cutoff = _parse_date(cutoff_date)
        if cutoff is None:
            flags.append("cutoff_date_invalid")
        else:
            if obs_date is not None and obs_date > cutoff:
                flags.append("future_leak")
            if available_at is not None and available_at > cutoff:
                flags.append("future_leak")

    return flags, offset_days


# --------------------------------------------------------------------------
# Gate 3 - causal single-day jump
# --------------------------------------------------------------------------


def gate3_single_day_jump(rows_sorted: list[dict], reservoir_id: int) -> dict[str, dict]:
    """Flag single-day storage-rate jumps using only strictly causal history.

    Only the *previous valid* observation day is compared (no smoothing, no
    forward looking).  Threshold is 10.0pp for reservoir 23 (寶山第二) and
    15.0pp for every other reservoir.  Rows whose ``basin_rainfall_mm`` is
    >= 50.0 additionally carry the ``heavy_rainfall_context`` flag.

    Returns ``{data_date: {...}}`` containing only flagged observations.
    """
    threshold = JUMP_THRESHOLD_PP.get(int(reservoir_id), DEFAULT_JUMP_THRESHOLD_PP)
    flagged: dict[str, dict] = {}

    previous_rate: float | None = None
    previous_date: str | None = None

    for row in _sorted_rows(rows_sorted):
        rate = _to_float(row.get("storage_rate"))
        valid = (
            rate is not None
            and math.isfinite(rate)
            and 0.0 <= rate <= 100.0
        )
        if not valid:
            # Invalid rows are neither scored nor used as a predecessor.
            continue

        current_date = _date_key(row.get("data_date"))
        if current_date is None:
            continue

        delta_pp: float | None = None
        row_flags: list[str] = []
        if previous_rate is not None:
            delta_pp = rate - previous_rate
            if abs(delta_pp) > threshold:
                row_flags.append("suspect_jump")

        rainfall = _to_float(row.get("basin_rainfall_mm"))
        if rainfall is not None and math.isfinite(rainfall) and rainfall >= HEAVY_RAINFALL_MM:
            row_flags.append("heavy_rainfall_context")

        if row_flags:
            flagged[current_date] = {
                "data_date": current_date,
                "reservoir_id": int(reservoir_id),
                "flags": row_flags,
                "suspect_jump": "suspect_jump" in row_flags,
                "heavy_rainfall_context": "heavy_rainfall_context" in row_flags,
                "storage_rate_pct": rate,
                "previous_storage_rate_pct": previous_rate,
                "previous_data_date": previous_date,
                "delta_pp": round(delta_pp, 6) if delta_pp is not None else None,
                "abs_delta_pp": round(abs(delta_pp), 6) if delta_pp is not None else None,
                "threshold_pp": threshold,
                "basin_rainfall_mm": rainfall,
            }

        previous_rate = rate
        previous_date = current_date

    return flagged


# --------------------------------------------------------------------------
# Gate 4 - CQD cross validation
# --------------------------------------------------------------------------


def gate4_cqd_crosscheck(
    rows: list[dict],
    cqd_by_date: dict[str, float],
    threshold_pp: float = DEFAULT_CQD_THRESHOLD_PP,
) -> list[dict]:
    """Compare DB ``storage_rate`` against the CQD archive for the same day.

    A discrepancy is raised when ``abs(db_pct - cqd_pct) > threshold_pp``.
    """
    discrepancies: list[dict] = []

    for row in rows:
        day = _date_key(row.get("data_date"))
        if day is None or day not in cqd_by_date:
            continue

        db_pct = _to_float(row.get("storage_rate"))
        if db_pct is None or not math.isfinite(db_pct):
            continue

        cqd_pct = _to_float(cqd_by_date.get(day))
        if cqd_pct is None or not math.isfinite(cqd_pct):
            continue

        diff = db_pct - cqd_pct
        if abs(diff) > threshold_pp:
            discrepancies.append(
                {
                    "reservoir_id": row.get("reservoir_id"),
                    "reservoir_name": row.get("reservoir_name"),
                    "data_date": day,
                    "observation_time": row.get("observation_time"),
                    "db_storage_rate_pct": db_pct,
                    "cqd_storage_rate_pct": cqd_pct,
                    "diff_pp": round(diff, 6),
                    "abs_diff_pp": round(abs(diff), 6),
                    "threshold_pp": threshold_pp,
                }
            )

    discrepancies.sort(key=lambda d: (str(d["reservoir_id"]), d["data_date"]))
    return discrepancies


# --------------------------------------------------------------------------
# Gate 5 - sliding window quarantine
# --------------------------------------------------------------------------


def gate5_sliding_window_quarantine(
    samples: list[dict],
    quarantined_dates: set[str],
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> tuple[list[dict], list[dict]]:
    """Drop samples whose look-back window (or target day) is contaminated.

    A sample is excluded when a quarantined date ``d`` satisfies
    ``origin_date - window_days <= d <= origin_date`` (the observation window
    feeding the origin is contaminated) or ``d == target_date``.

    Returns ``(kept, excluded)``; excluded entries carry the reason.
    """
    quarantined: set[date] = set()
    for raw in quarantined_dates or set():
        parsed = _parse_date(raw)
        if parsed is not None:
            quarantined.add(parsed)

    kept: list[dict] = []
    excluded: list[dict] = []

    for sample in samples:
        origin = _parse_date(sample.get("origin_date"))
        target = _parse_date(sample.get("target_date"))

        reasons: list[str] = []
        hits: list[str] = []

        if origin is not None:
            window_start = origin - timedelta(days=int(window_days))
            for q in sorted(quarantined):
                if window_start <= q <= origin:
                    hits.append(q.isoformat())
            if hits:
                reasons.append("quarantined_date_in_lookback_window")

        if target is not None and target in quarantined:
            hits.append(target.isoformat())
            reasons.append("target_date_quarantined")

        if reasons:
            record = dict(sample)
            record["quarantine_reasons"] = sorted(set(reasons))
            record["quarantined_dates_in_window"] = sorted(set(hits))
            excluded.append(record)
        else:
            kept.append(dict(sample))

    return kept, excluded


def verify_v2_bao2_isolation(
    samples_csv_path: Path, isolate_date: str = "2021-01-22"
) -> dict:
    """Verify the v2 寶山第二 isolation on the frozen baseline sample file.

    Expectation: 1107 samples -> 1077 kept, with 15 horizon-7 and 15
    horizon-14 samples removed by the 2021-01-22 isolation.
    """
    path = Path(samples_csv_path)
    result: dict[str, Any] = {
        "samples_csv": str(path),
        "isolate_date": isolate_date,
        "window_days": DEFAULT_WINDOW_DAYS,
        "expected_total": 1107,
        "expected_kept": 1077,
        "expected_removed": 30,
        "expected_removed_by_horizon": {"7": 15, "14": 15},
        "file_exists": path.exists(),
    }

    if not path.exists():
        result.update(
            {
                "status": "missing_file",
                "total_samples": 0,
                "kept_samples": 0,
                "excluded_samples": 0,
                "removed_by_horizon": {},
                "removed_total": 0,
                "passed": False,
                "failures": ["samples_csv_not_found"],
            }
        )
        return result

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = [dict(r) for r in csv.DictReader(handle)]

    kept, excluded = gate5_sliding_window_quarantine(
        rows, {isolate_date}, window_days=DEFAULT_WINDOW_DAYS
    )

    removed_by_horizon: Counter[str] = Counter()
    for row in excluded:
        horizon = str(row.get("horizon") or "").strip()
        removed_by_horizon[horizon] += 1

    total = len(rows)
    kept_count = len(kept)
    excluded_count = len(excluded)
    removed_by_horizon_dict = dict(sorted(removed_by_horizon.items()))

    failures: list[str] = []
    if total != result["expected_total"]:
        failures.append(f"total_expected_1107_got_{total}")
    if kept_count != result["expected_kept"]:
        failures.append(f"kept_expected_1077_got_{kept_count}")
    if excluded_count != result["expected_removed"]:
        failures.append(f"removed_expected_30_got_{excluded_count}")
    for horizon, expected in result["expected_removed_by_horizon"].items():
        actual = removed_by_horizon_dict.get(horizon, 0)
        if actual != expected:
            failures.append(f"horizon_{horizon}_expected_{expected}_got_{actual}")

    result.update(
        {
            "status": "ok" if not failures else "mismatch",
            "total_samples": total,
            "kept_samples": kept_count,
            "excluded_samples": excluded_count,
            "removed_total": excluded_count,
            "removed_by_horizon": removed_by_horizon_dict,
            "excluded_records": [
                {
                    "origin_date": r.get("origin_date"),
                    "target_date": r.get("target_date"),
                    "horizon": r.get("horizon"),
                    "split": r.get("split"),
                    "quarantine_reasons": r.get("quarantine_reasons"),
                }
                for r in excluded[:60]
            ],
            "failures": failures,
            "passed": not failures,
        }
    )
    return result


# --------------------------------------------------------------------------
# Gate 6 - time replay (causality) test
# --------------------------------------------------------------------------


def _causal_payload(rows: list[dict], reservoir_id: int) -> list[dict]:
    """Canonical, strictly causal per-row feature vector."""
    threshold = JUMP_THRESHOLD_PP.get(int(reservoir_id), DEFAULT_JUMP_THRESHOLD_PP)

    payload: list[dict] = []
    previous_rate: float | None = None

    for row in rows:
        rate = _to_float(row.get("storage_rate"))
        valid = (
            rate is not None
            and math.isfinite(rate)
            and 0.0 <= rate <= 100.0
        )
        flags = gate1_physical_bounds(row)
        temporal_flags, offset_days = gate2_temporal_consistency(row)

        delta_pp: float | None = None
        jump_flag = False
        if valid:
            if previous_rate is not None:
                delta_pp = rate - previous_rate
                jump_flag = abs(delta_pp) > threshold
            previous_rate = rate

        rainfall = _to_float(row.get("basin_rainfall_mm"))
        if rainfall is not None and math.isfinite(rainfall) and rainfall >= HEAVY_RAINFALL_MM:
            temporal_flags = list(temporal_flags) + ["heavy_rainfall_context"]
        if jump_flag:
            temporal_flags = list(temporal_flags) + ["suspect_jump"]

        payload.append(
            {
                "data_date": _date_key(row.get("data_date")),
                "obs_date": _date_key(row.get("observation_time")),
                "offset_days": offset_days,
                "storage_rate": None if rate is None or not math.isfinite(rate) else rate,
                "basin_rainfall_mm": (
                    None if rainfall is None or not math.isfinite(rainfall) else rainfall
                ),
                "flags": sorted(set(flags) | set(temporal_flags)),
                "delta_pp": None if delta_pp is None else round(delta_pp, 6),
                "jump_flag": jump_flag,
            }
        )

    return payload


def gate6_time_replay_test(
    rows: list[dict], reservoir_id: int, cutoff_dates: list[str]
) -> dict:
    """Prove causality by replaying the pipeline on truncated history.

    For every cutoff the future rows (``data_date > cutoff``) are removed and
    the whole causal computation is re-run.  The replayed payload must be
    bit-for-bit identical to the corresponding slice of the full run.
    """
    ordered = _sorted_rows(rows)
    full_payload = _causal_payload(ordered, reservoir_id)
    full_json = _canonical_json(full_payload)

    cutoff_results: list[dict] = []
    all_bit_exact = True

    for raw_cutoff in cutoff_dates or []:
        cutoff = _parse_date(raw_cutoff)
        cutoff_key = cutoff.isoformat() if cutoff else str(raw_cutoff)

        if cutoff is None:
            cutoff_results.append(
                {
                    "cutoff_date": cutoff_key,
                    "status": "invalid_cutoff",
                    "all_bit_exact": False,
                }
            )
            all_bit_exact = False
            continue

        kept_rows = [
            row
            for row in ordered
            if (_parse_date(row.get("data_date")) or date.min) <= cutoff
        ]
        expected_payload = [
            item
            for item in full_payload
            if item["data_date"] is not None
            and _parse_date(item["data_date"]) is not None
            and _parse_date(item["data_date"]) <= cutoff
        ]

        replayed_payload = _causal_payload(kept_rows, reservoir_id)
        replayed_json = _canonical_json(replayed_payload)
        expected_json = _canonical_json(expected_payload)

        bit_exact = replayed_json == expected_json
        all_bit_exact = all_bit_exact and bit_exact

        first_divergence = None
        if not bit_exact:
            for index, (lhs, rhs) in enumerate(zip(replayed_payload, expected_payload)):
                if lhs != rhs:
                    first_divergence = {
                        "index": index,
                        "replayed": lhs,
                        "expected": rhs,
                    }
                    break
            else:
                first_divergence = {
                    "index": min(len(replayed_payload), len(expected_payload)),
                    "replayed_length": len(replayed_payload),
                    "expected_length": len(expected_payload),
                }

        cutoff_results.append(
            {
                "cutoff_date": cutoff_key,
                "status": "ok",
                "n_rows_full": len(ordered),
                "n_rows_before_cutoff": len(expected_payload),
                "n_rows_replayed": len(replayed_payload),
                "replayed_sha256": _sha256_text(replayed_json),
                "expected_sha256": _sha256_text(expected_json),
                "full_sha256": _sha256_text(full_json),
                "all_bit_exact": bit_exact,
                "first_divergence": first_divergence,
            }
        )

    return {
        "reservoir_id": int(reservoir_id),
        "n_rows": len(ordered),
        "full_sha256": _sha256_text(full_json),
        "cutoff_results": cutoff_results,
        "all_bit_exact": all_bit_exact,
    }


# --------------------------------------------------------------------------
# Reservoir registry + database access (subprocess -> psql)
# --------------------------------------------------------------------------


def load_reservoir_registry(config_path: Path | None = None) -> list[dict]:
    """Read the 8 target reservoirs from ``config/parks_config.json``."""
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    config = json.loads(path.read_text(encoding="utf-8"))

    found: dict[int, dict] = {}
    for park in config.get("parks", []):
        for reservoir in park.get("reservoirs", []):
            try:
                reservoir_id = int(reservoir.get("reservoir_id"))
            except (TypeError, ValueError):
                continue
            if reservoir_id not in TARGET_RESERVOIR_IDS:
                continue
            name = reservoir.get("name")
            found[reservoir_id] = {
                "reservoir_id": reservoir_id,
                "reservoir_name": name,
                "normalized_name": _normalize_reservoir_name(name),
                "station_no": reservoir.get("station_no"),
                "latest_effective_capacity": reservoir.get("latest_effective_capacity"),
                "park_id": reservoir.get("park_id"),
                "park_name": reservoir.get("park_name"),
            }

    registry = [found[rid] for rid in TARGET_RESERVOIR_IDS if rid in found]
    missing = [rid for rid in TARGET_RESERVOIR_IDS if rid not in found]
    if missing:
        raise ValueError(f"reservoirs missing from config: {missing}")
    return registry


def _derive_effective_capacity(rows: Sequence[dict]) -> float | None:
    """Derive the effective capacity (萬 m³) from the daily rows themselves.

    ``public.reservoirs.capacity_10k_m3`` is NULL in the recovery database, so
    the capacity is inferred as ``effective_storage / (storage_rate / 100)``
    (the median over the valid rows of one reservoir).
    """
    estimates: list[float] = []
    for row in rows:
        rate = _to_float(row.get("storage_rate"))
        storage = _to_float(row.get("effective_storage"))
        if (
            rate is None
            or not math.isfinite(rate)
            or rate <= 0.0
            or storage is None
            or not math.isfinite(storage)
            or storage <= 0.0
        ):
            continue
        estimates.append(storage / (rate / 100.0))
    if not estimates:
        return None
    estimates.sort()
    middle = len(estimates) // 2
    if len(estimates) % 2:
        return estimates[middle]
    return (estimates[middle - 1] + estimates[middle]) / 2.0


def _run_psql(sql: str, timeout: int = 300) -> str:
    """Execute SQL through ``native or Docker psql`` and return raw stdout."""
    host = os.environ.get("PGHOST", "").strip()
    if host:
        cmd = [
            "psql", "-h", host, "-p", os.environ.get("PGPORT") or "5432",
            "-U", os.environ.get("PGUSER") or "thesis",
            "-d", os.environ.get("PGDATABASE") or "thesis_recovery",
        ]
        cmd.extend(["-v", "ON_ERROR_STOP=1", "-t", "-A"])
    else:
        cmd = PSQL_BASE
    proc = subprocess.run(
        cmd,
        input=sql.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    stderr = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed (rc={proc.returncode}): {stderr[:2000]}")
    return proc.stdout.decode("utf-8", "replace")


def _psql_rows(sql: str, timeout: int = 300) -> list[list[str]]:
    """Run SQL and parse the unaligned tuples output into a list of rows."""
    out = _run_psql(sql, timeout=timeout)
    rows: list[list[str]] = []
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower() == "tuples only":
            continue
        if _ROW_COUNT_RE.match(stripped):
            continue
        rows.append(line.split("|"))
    return rows


def fetch_reservoir_capacities(reservoir_ids: Sequence[int] | None = None) -> dict[int, dict]:
    """Fetch ``public.reservoirs`` metadata (id, name, effective capacity)."""
    sql = (
        "SELECT reservoir_id::text, reservoir_name, "
        "COALESCE(capacity_10k_m3::text, '') FROM public.reservoirs ORDER BY reservoir_id;"
    )
    capacities: dict[int, dict] = {}
    for parts in _psql_rows(sql):
        if len(parts) < 3:
            continue
        try:
            reservoir_id = int(parts[0])
        except ValueError:
            continue
        capacities[reservoir_id] = {
            "reservoir_id": reservoir_id,
            "reservoir_name": parts[1].strip(),
            "capacity_10k_m3": _to_float(parts[2]),
        }
    return capacities


def fetch_daily_rows(reservoir_ids: Sequence[int]) -> list[dict]:
    """Fetch ``public.reservoir_daily`` for the requested reservoirs."""
    ids = ",".join(str(int(i)) for i in reservoir_ids)
    sql = f"""
SELECT data_date::text,
       reservoir_id::text,
       COALESCE(observation_time::text, ''),
       COALESCE(basin_rainfall_mm::text, ''),
       COALESCE(inflow_cms::text, ''),
       COALESCE(effective_storage::text, ''),
       COALESCE(outflow_cms::text, ''),
       COALESCE(water_level_m::text, ''),
       COALESCE(full_water_level_m::text, ''),
       COALESCE(storage_rate::text, '')
FROM public.reservoir_daily
WHERE reservoir_id IN ({ids})
ORDER BY reservoir_id, data_date, observation_time;
"""
    rows: list[dict] = []
    for parts in _psql_rows(sql):
        if len(parts) < 10:
            continue
        try:
            reservoir_id = int(parts[1])
        except ValueError:
            continue
        rows.append(
            {
                "data_date": parts[0].strip() or None,
                "reservoir_id": reservoir_id,
                "observation_time": parts[2].strip() or None,
                "basin_rainfall_mm": _to_float(parts[3]),
                "inflow_cms": _to_float(parts[4]),
                "effective_storage": _to_float(parts[5]),
                "outflow_cms": _to_float(parts[6]),
                "water_level_m": _to_float(parts[7]),
                "full_water_level_m": _to_float(parts[8]),
                "storage_rate": _to_float(parts[9]),
            }
        )
    return rows


# --------------------------------------------------------------------------
# CQD archive loading
# --------------------------------------------------------------------------


def load_cqd_history(
    cqd_dir: Path | None = None, conflict_pp: float = CQD_CONFLICT_PP
) -> dict:
    """Load the CQD reservoir history archive.

    Each TSV file holds ``reservoir_name, effective_capacity,
    effective_storage, obs_date`` (UTF-8, no header).  Rows are quarantined
    when the capacity is <= 0, values are non-finite, the storage is negative,
    the derived ratio is outside [0, 100], or two rows for the same
    reservoir/day conflict by more than ``conflict_pp``.
    """
    directory = Path(cqd_dir) if cqd_dir else DEFAULT_CQD_DIR
    candidates: dict[tuple[str, str], list[dict]] = defaultdict(list)
    quarantine: list[dict] = []
    files: list[str] = []

    if not directory.exists():
        return {
            "series": {},
            "quarantine": [],
            "files": [],
            "status": "missing_directory",
            "directory": str(directory),
        }

    for tsv_path in sorted(directory.glob("*.tsv")):
        files.append(tsv_path.name)
        with tsv_path.open("r", encoding="utf-8") as handle:
            for line_no, raw in enumerate(handle, start=1):
                line = raw.rstrip("\n").rstrip("\r")
                if not line.strip():
                    continue
                parts = line.split("\t")
                if len(parts) < 4:
                    quarantine.append(
                        {
                            "file": tsv_path.name,
                            "line": line_no,
                            "reservoir_name": parts[0].strip() if parts else "",
                            "obs_date": None,
                            "reason": "malformed_row",
                        }
                    )
                    continue

                raw_name = parts[0].strip()
                normalized = _normalize_reservoir_name(raw_name)
                capacity = _to_float(parts[1])
                storage = _to_float(parts[2])
                obs_date = _date_key(parts[3])

                reasons: list[str] = []
                if obs_date is None:
                    reasons.append("invalid_obs_date")
                if capacity is None or not math.isfinite(capacity):
                    reasons.append("non_finite_capacity")
                elif capacity <= 0.0:
                    reasons.append("non_positive_capacity")
                if storage is None or not math.isfinite(storage):
                    reasons.append("non_finite_storage")
                elif storage < 0.0:
                    reasons.append("negative_storage")

                ratio: float | None = None
                if (
                    capacity is not None
                    and math.isfinite(capacity)
                    and capacity > 0.0
                    and storage is not None
                    and math.isfinite(storage)
                ):
                    ratio = storage / capacity * 100.0
                    if ratio < 0.0:
                        reasons.append("ratio_below_zero")
                    elif ratio > 100.0:
                        reasons.append("ratio_above_100")

                if reasons:
                    quarantine.append(
                        {
                            "file": tsv_path.name,
                            "line": line_no,
                            "reservoir_name": raw_name,
                            "normalized_name": normalized,
                            "obs_date": obs_date,
                            "effective_capacity": capacity,
                            "effective_storage": storage,
                            "ratio_pct": ratio,
                            "reason": "|".join(reasons),
                        }
                    )
                    continue

                candidates[(normalized, obs_date)].append(
                    {
                        "file": tsv_path.name,
                        "line": line_no,
                        "reservoir_name": raw_name,
                        "normalized_name": normalized,
                        "obs_date": obs_date,
                        "effective_capacity": capacity,
                        "effective_storage": storage,
                        "ratio_pct": ratio,
                    }
                )

    series: dict[str, dict[str, float]] = defaultdict(dict)
    for (normalized, obs_date), entries in sorted(candidates.items()):
        ratios = [e["ratio_pct"] for e in entries]
        if len(ratios) > 1:
            spread = max(ratios) - min(ratios)
            if spread > conflict_pp:
                quarantine.append(
                    {
                        "file": entries[0]["file"],
                        "line": entries[0]["line"],
                        "reservoir_name": entries[0]["reservoir_name"],
                        "normalized_name": normalized,
                        "obs_date": obs_date,
                        "reason": "same_day_conflict",
                        "conflict_spread_pp": round(spread, 6),
                        "n_entries": len(entries),
                    }
                )
                continue
        series[normalized][obs_date] = sum(ratios) / len(ratios)

    return {
        "series": {name: dict(values) for name, values in series.items()},
        "quarantine": quarantine,
        "files": files,
        "status": "ok",
        "directory": str(directory),
        "conflict_pp": conflict_pp,
    }


# --------------------------------------------------------------------------
# Month/day swap audit helpers
# --------------------------------------------------------------------------


def _swapped_date(value: Any) -> str | None:
    """Return the month/day swapped counterpart of a date, if it exists."""
    parsed = _parse_date(value)
    if parsed is None:
        return None
    try:
        swapped = date(parsed.year, parsed.day, parsed.month)
    except ValueError:
        return None
    return swapped.isoformat()


# --------------------------------------------------------------------------
# CLI - run all gates
# --------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def run_all(
    out_dir: Path | None = None,
    config_path: Path | None = None,
    cqd_dir: Path | None = None,
    samples_csv: Path | None = None,
    replay_cutoffs: Sequence[str] | None = None,
) -> dict:
    """Execute every gate over the 8 reservoirs and write the M2 artifacts."""
    out_path = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
    out_path.mkdir(parents=True, exist_ok=True)

    registry = load_reservoir_registry(config_path)
    by_id = {entry["reservoir_id"]: entry for entry in registry}

    errors: list[str] = []
    capacities: dict[int, dict] = {}
    rows: list[dict] = []
    try:
        capacities = fetch_reservoir_capacities()
        rows = fetch_daily_rows([entry["reservoir_id"] for entry in registry])
    except Exception as exc:  # pragma: no cover - environment dependent
        errors.append(f"db_unavailable: {exc}")

    cqd = load_cqd_history(cqd_dir)
    cqd_series: dict[str, dict[str, float]] = cqd.get("series", {})

    # Attach capacity + normalized names to every DB row.
    capacity_source: dict[int, str] = {}
    rows_by_reservoir: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        rows_by_reservoir[int(row["reservoir_id"])].append(row)
    for reservoir_id, entry in by_id.items():
        reservoir_rows = rows_by_reservoir.get(reservoir_id, [])
        db_capacity = capacities.get(reservoir_id, {}).get("capacity_10k_m3")
        if db_capacity is not None and math.isfinite(db_capacity) and db_capacity > 0.0:
            capacity_source[reservoir_id] = "db:public.reservoirs.capacity_10k_m3"
            continue
        derived = _derive_effective_capacity(reservoir_rows)
        if derived is not None and math.isfinite(derived) and derived > 0.0:
            capacity_source[reservoir_id] = "derived:effective_storage/(storage_rate/100) median"
            capacities.setdefault(reservoir_id, {})["capacity_10k_m3"] = derived
            continue
        config_capacity = _to_float(entry.get("latest_effective_capacity"))
        if config_capacity is not None and math.isfinite(config_capacity) and config_capacity > 0.0:
            capacity_source[reservoir_id] = "config:parks_config.latest_effective_capacity"
            capacities.setdefault(reservoir_id, {})["capacity_10k_m3"] = config_capacity
            continue
        capacity_source[reservoir_id] = "unavailable"

    for row in rows:
        reservoir_id = int(row["reservoir_id"])
        meta = capacities.get(reservoir_id, {})
        row["capacity_10k_m3"] = meta.get("capacity_10k_m3")
        row["reservoir_name"] = (
            meta.get("reservoir_name") or by_id.get(reservoir_id, {}).get("reservoir_name")
        )
        row["normalized_name"] = _normalize_reservoir_name(row.get("reservoir_name"))

    rows_by_reservoir: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        rows_by_reservoir[int(row["reservoir_id"])].append(row)

    quarantine_rows: list[dict] = []
    cqd_discrepancies: list[dict] = []
    per_reservoir: list[dict] = []
    jump_flags_by_reservoir: dict[int, dict[str, dict]] = {}

    cutoffs = list(
        replay_cutoffs
        if replay_cutoffs is not None
        else ["2016-12-31", "2017-06-30", "2017-12-31"]
    )

    for entry in registry:
        reservoir_id = entry["reservoir_id"]
        reservoir_rows = _sorted_rows(rows_by_reservoir.get(reservoir_id, []))
        normalized = entry["normalized_name"]
        cqd_by_date = cqd_series.get(normalized, {})

        gate1_fail = 0
        gate1_flag_counter: Counter[str] = Counter()
        mismatch_count = 0
        offset_counter: Counter[str] = Counter()
        jump_flags = gate3_single_day_jump(reservoir_rows, reservoir_id)
        jump_flags_by_reservoir[reservoir_id] = jump_flags
        jump_count = len(jump_flags)
        discrepancies = gate4_cqd_crosscheck(reservoir_rows, cqd_by_date)

        for row in reservoir_rows:
            temporal_flags, offset = gate2_temporal_consistency(row)
            if offset is not None:
                offset_counter[str(offset)] += 1
            if "obs_date_mismatch" in temporal_flags:
                mismatch_count += 1
            physical_flags = gate1_physical_bounds(row)
            if physical_flags:
                gate1_fail += 1
            for flag in physical_flags:
                gate1_flag_counter[flag] += 1

            flags = sorted(set(physical_flags) | set(temporal_flags))
            jump_info = jump_flags.get(_date_key(row.get("data_date")) or "")
            if jump_info:
                flags = sorted(set(flags) | set(jump_info["flags"]))

            if flags:
                quarantine_rows.append(
                    {
                        "reservoir_id": reservoir_id,
                        "reservoir_name": entry["reservoir_name"],
                        "data_date": _date_key(row.get("data_date")),
                        "observation_time": row.get("observation_time"),
                        "obs_date": _date_key(row.get("observation_time")),
                        "offset_days": offset,
                        "storage_rate": row.get("storage_rate"),
                        "basin_rainfall_mm": row.get("basin_rainfall_mm"),
                        "capacity_10k_m3": row.get("capacity_10k_m3"),
                        "flags": "|".join(flags),
                    }
                )

        cqd_discrepancies.extend(discrepancies)

        rates = [
            r["storage_rate"]
            for r in reservoir_rows
            if isinstance(r.get("storage_rate"), float)
            and math.isfinite(r["storage_rate"])
        ]
        dates = [d for d in (_date_key(r.get("data_date")) for r in reservoir_rows) if d]

        replay = gate6_time_replay_test(reservoir_rows, reservoir_id, cutoffs)

        per_reservoir.append(
            {
                "reservoir_id": reservoir_id,
                "reservoir_name": entry["reservoir_name"],
                "normalized_name": normalized,
                "park_id": entry.get("park_id"),
                "capacity_10k_m3": capacities.get(reservoir_id, {}).get("capacity_10k_m3"),
                "capacity_source": capacity_source.get(reservoir_id, "unavailable"),
                "db_rows": len(reservoir_rows),
                "date_range": {"start": min(dates) if dates else None, "end": max(dates) if dates else None},
                "gate1_physical_failures": gate1_fail,
                "gate1_flag_counts": dict(sorted(gate1_flag_counter.items())),
                "gate2_obs_date_mismatch": mismatch_count,
                "gate2_offset_days_distribution": dict(sorted(offset_counter.items(), key=lambda kv: int(kv[0]))),
                "gate3_single_day_jumps": jump_count,
                "gate3_suspect_jump": sum(1 for v in jump_flags.values() if v["suspect_jump"]),
                "gate3_heavy_rainfall_context": sum(
                    1 for v in jump_flags.values() if v["heavy_rainfall_context"]
                ),
                "gate4_cqd_discrepancies": len(discrepancies),
                "cqd_series_days": len(cqd_by_date),
                "quarantine_records": sum(
                    1 for q in quarantine_rows if q["reservoir_id"] == reservoir_id
                ),
                "storage_rate_min": min(rates) if rates else None,
                "storage_rate_max": max(rates) if rates else None,
                "gate6_time_replay": replay,
            }
        )

    # ---- month/day swap audit (2016-2017) -------------------------------
    audit = build_mmdd_swap_audit(
        registry,
        rows,
        jump_flags_by_reservoir=jump_flags_by_reservoir,
        rows_by_reservoir=rows_by_reservoir,
    )

    # ---- write artifacts ------------------------------------------------
    summary = {
        "generated_at": _now_iso(),
        "project_root": str(PROJECT_ROOT),
        "environment": {
            "python": sys.version.split()[0],
            "db_container": PSQL_CONTAINER,
            "db_available": not errors,
            "errors": errors,
            "cqd_status": cqd.get("status"),
            "cqd_files": len(cqd.get("files", [])),
            "cqd_quarantined_rows": len(cqd.get("quarantine", [])),
        },
        "reservoirs": per_reservoir,
        "totals": {
            "reservoirs": len(per_reservoir),
            "db_rows": len(rows),
            "gate1_physical_failures": sum(r["gate1_physical_failures"] for r in per_reservoir),
            "gate2_obs_date_mismatch": sum(r["gate2_obs_date_mismatch"] for r in per_reservoir),
            "gate3_single_day_jumps": sum(r["gate3_single_day_jumps"] for r in per_reservoir),
            "gate4_cqd_discrepancies": len(cqd_discrepancies),
            "quarantine_records": len(quarantine_rows),
            "gate6_all_bit_exact": all(
                r["gate6_time_replay"]["all_bit_exact"] for r in per_reservoir
            ),
        },
        "artifacts": {
            "quarantine_list": "quarantine_list.csv",
            "cqd_discrepancies": "cqd_discrepancies.csv",
            "mmdd_swap_audit": "mmdd_swap_audit_2016_2017.json",
        },
    }

    isolation = verify_v2_bao2_isolation(
        Path(samples_csv) if samples_csv else DEFAULT_SAMPLES_CSV
    )
    summary["v2_bao2_isolation"] = {
        k: v for k, v in isolation.items() if k != "excluded_records"
    }

    (out_path / "qc_summary_8reservoirs.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )

    quarantine_fields = [
        "reservoir_id",
        "reservoir_name",
        "data_date",
        "observation_time",
        "obs_date",
        "offset_days",
        "storage_rate",
        "basin_rainfall_mm",
        "capacity_10k_m3",
        "flags",
    ]
    with (out_path / "quarantine_list.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=quarantine_fields)
        writer.writeheader()
        for row in quarantine_rows:
            writer.writerow({k: row.get(k) for k in quarantine_fields})

    cqd_fields = [
        "reservoir_id",
        "reservoir_name",
        "data_date",
        "observation_time",
        "db_storage_rate_pct",
        "cqd_storage_rate_pct",
        "diff_pp",
        "abs_diff_pp",
        "threshold_pp",
    ]
    with (out_path / "cqd_discrepancies.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=cqd_fields)
        writer.writeheader()
        for row in cqd_discrepancies:
            writer.writerow({k: row.get(k) for k in cqd_fields})

    (out_path / "mmdd_swap_audit_2016_2017.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )

    return summary


def build_mmdd_swap_audit(
    registry: list[dict],
    rows: list[dict],
    jump_flags_by_reservoir: dict[int, dict[str, dict]] | None = None,
    rows_by_reservoir: dict[int, list[dict]] | None = None,
) -> dict:
    """Build the 2016-2017 month/day swap audit payload."""
    jump_flags_by_reservoir = jump_flags_by_reservoir or {}
    if rows_by_reservoir is None:
        rows_by_reservoir = defaultdict(list)
        for row in rows:
            rows_by_reservoir[int(row["reservoir_id"])].append(row)

    names = {entry["reservoir_id"]: entry["reservoir_name"] for entry in registry}
    normalized_names = {
        entry["reservoir_id"]: entry["normalized_name"] for entry in registry
    }

    focus = [(_parse_date(a), _parse_date(b)) for a, b in FOCUS_WINDOWS]

    offset_by_reservoir: dict[int, Counter[str]] = defaultdict(Counter)
    overall_offsets: Counter[str] = Counter()
    per_date_offsets: dict[str, dict[str, int]] = defaultdict(dict)
    sample_records_by_reservoir: dict[str, list[dict]] = defaultdict(list)
    swapped_candidates: list[dict] = []

    for reservoir_id in TARGET_RESERVOIR_IDS:
        reservoir_rows = _sorted_rows(rows_by_reservoir.get(reservoir_id, []))
        jump_flags = jump_flags_by_reservoir.get(reservoir_id, {})
        reservoir_label = names.get(reservoir_id) or normalized_names.get(reservoir_id) or str(reservoir_id)

        for row in reservoir_rows:
            data_date = _parse_date(row.get("data_date"))
            if data_date is None:
                continue
            if not (MM_AUDIT_START <= data_date <= MM_AUDIT_END):
                continue

            temporal_flags, offset = gate2_temporal_consistency(row)
            obs_date = _parse_date(row.get("observation_time"))
            swapped = _swapped_date(data_date)
            is_swapped_candidate = bool(swapped and obs_date is not None and obs_date == _parse_date(swapped))

            if offset is not None:
                offset_by_reservoir[reservoir_id][str(offset)] += 1
                overall_offsets[str(offset)] += 1
                per_date_offsets[data_date.isoformat()][str(reservoir_id)] = offset

            jump_info = jump_flags.get(data_date.isoformat())
            flags = sorted(
                set(temporal_flags) | (set(jump_info["flags"]) if jump_info else set())
            )

            in_focus = False
            for start, end in focus:
                if start is None or end is None:
                    continue
                if start <= data_date <= end:
                    in_focus = True
                elif obs_date is not None and start <= obs_date <= end:
                    in_focus = True

            has_issue = bool(flags) or in_focus
            if not has_issue:
                continue

            record = {
                "reservoir_id": reservoir_id,
                "reservoir_name": reservoir_label,
                "data_date": data_date.isoformat(),
                "observation_time": row.get("observation_time"),
                "obs_date": obs_date.isoformat() if obs_date else None,
                "offset_days": offset,
                "storage_rate": row.get("storage_rate"),
                "basin_rainfall_mm": row.get("basin_rainfall_mm"),
                "flags": flags,
                "in_focus_window": in_focus,
                "month_day_swapped_candidate": is_swapped_candidate,
                "month_day_swapped_date": swapped,
            }
            sample_records_by_reservoir[reservoir_label].append(record)
            if is_swapped_candidate:
                swapped_candidates.append(record)

    cross_sync: list[dict] = []
    for day in sorted(per_date_offsets):
        offsets = per_date_offsets[day]
        unique = sorted(set(offsets.values()))
        cross_sync.append(
            {
                "data_date": day,
                "n_reservoirs": len(offsets),
                "offsets_by_reservoir": offsets,
                "unique_offsets": unique,
                "synchronized": len(offsets) == len(TARGET_RESERVOIR_IDS) and len(unique) == 1,
                "offset_days": unique[0] if len(unique) == 1 else None,
            }
        )

    return {
        "generated_at": _now_iso(),
        "scope": {
            "start": MM_AUDIT_START.isoformat(),
            "end": MM_AUDIT_END.isoformat(),
            "reservoir_ids": list(TARGET_RESERVOIR_IDS),
        },
        "focus_windows": [
            {"start": a, "end": b} for a, b in FOCUS_WINDOWS
        ],
        "offset_days_distribution": {
            "by_reservoir": {
                (names.get(rid) or str(rid)): dict(
                    sorted(offset_by_reservoir.get(rid, Counter()).items(), key=lambda kv: int(kv[0]))
                )
                for rid in TARGET_RESERVOIR_IDS
            },
            "overall": dict(
                sorted(overall_offsets.items(), key=lambda kv: int(kv[0]))
            ),
        },
        "cross_reservoir_sync_dates": cross_sync,
        "sample_records_by_reservoir": {
            key: sample_records_by_reservoir[key] for key in sorted(sample_records_by_reservoir)
        },
        "month_day_swapped_candidates": swapped_candidates,
        "month_day_swapped_candidate_count": len(swapped_candidates),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="M2 QC gates for the 8-reservoir thesis pipeline"
    )
    parser.add_argument("--run-all", action="store_true", help="run every gate and write artifacts")
    parser.add_argument("--out-dir", default=None, help="output directory (default data/automation/qc_m2)")
    parser.add_argument("--config", default=None, help="path to parks_config.json")
    parser.add_argument("--cqd-dir", default=None, help="path to the CQD reservoir history folder")
    parser.add_argument("--samples-csv", default=None, help="path to recovery_baselines_v2/samples.csv")
    parser.add_argument(
        "--replay-cutoffs",
        default=None,
        help="comma separated ISO cutoffs for the gate6 time replay test",
    )
    parser.add_argument(
        "--verify-isolation-only",
        action="store_true",
        help="only run verify_v2_bao2_isolation and print the result",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.verify_isolation_only:
        result = verify_v2_bao2_isolation(
            Path(args.samples_csv) if args.samples_csv else DEFAULT_SAMPLES_CSV
        )
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result.get("passed") else 1

    if not args.run_all:
        parser.print_help()
        return 0

    cutoffs = None
    if args.replay_cutoffs:
        cutoffs = [c.strip() for c in args.replay_cutoffs.split(",") if c.strip()]

    summary = run_all(
        out_dir=Path(args.out_dir) if args.out_dir else None,
        config_path=Path(args.config) if args.config else None,
        cqd_dir=Path(args.cqd_dir) if args.cqd_dir else None,
        samples_csv=Path(args.samples_csv) if args.samples_csv else None,
        replay_cutoffs=cutoffs,
    )

    print(json.dumps(summary["totals"], ensure_ascii=False, indent=2))
    if summary["environment"]["errors"]:
        print("WARN: " + "; ".join(summary["environment"]["errors"]), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
