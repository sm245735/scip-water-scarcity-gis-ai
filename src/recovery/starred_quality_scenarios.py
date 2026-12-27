"""Count-only hypothetical availability; never export altered weather or train."""
import argparse
import json
import sys
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'src'))
from recovery.cwa_quality_audit import read_quality, scenario_counts, load_bao2, WEATHER_VARS
from recovery.starred_hourly_audit import STAR, digest, write_csv
from recovery.recover import number


def eligible_value(token, var):
    if not token.startswith('code:') or not STAR.fullmatch(token[5:]):
        return None
    value, quality = number(token[6:], var)
    return value if quality == 'numeric' else None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--audit', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    if a.output.exists():
        raise FileExistsError(a.output)
    wp = ROOT/'data/recovery/20260920/research_weather_snapshot.csv'
    bp = ROOT/'data/recovery/20260920/bao2_daily.csv'
    weather = pd.read_csv(wp)
    weather['obs_date'] = pd.to_datetime(weather.obs_date).dt.date
    if weather.within_station_history.dtype != bool:
        raise ValueError('Unexpected station history bool encoding')
    for var in WEATHER_VARS:
        weather[var] = pd.to_numeric(weather[var], errors='coerce')
    bao2 = load_bao2(bp)
    audit = pd.read_csv(a.audit, keep_default_na=False)
    evidence = {}
    for row in audit.to_dict('records'):
        if str(row['selected_snapshot']).lower() == 'true':
            evidence[(row['station'], row['date'], row['variable'], row['daily_raw_value'])] = row
    rows = []
    for name, threshold in [('Strict', None), ('S1_pilot_5pct', .05),
                            ('S2_pilot_10pct', .10), ('S3_pilot_20pct', .20),
                            ('S4_unverified_numeric_upper_bound', 1.0)]:
        altered = weather.copy(deep=True)
        accepted, unmatched = 0, 0
        for i, row in weather.iterrows():
            flags = read_quality(row.quality)
            for var in WEATHER_VARS:
                token = flags.get(var, '')
                value = eligible_value(token, var)
                if value is None or not pd.isna(row[var]):
                    continue
                ev = evidence.get((row.stno, row.obs_date.isoformat(), var, token[5:]))
                validated = (ev is not None and ev['hourly_status'] == 'observed'
                             and str(ev['daily_matches_hourly']).lower() == 'true'
                             and ev['hourly_missing_fraction'] != ''
                             and '&' not in ev['hourly_quality_codes'].split(';'))
                if not validated:
                    unmatched += 1
                accept = name.startswith('S4') or (threshold is not None and validated
                         and float(ev['hourly_missing_fraction']) <= threshold)
                if accept:
                    altered.at[i, var] = value
                    accepted += 1
        counts = scenario_counts(altered, bao2, name)
        counts.update(hypothetically_retained_star_cells=accepted, no_comparable_hourly_evidence=unmatched,
                      interpretation='unverified_upper_bound_not_approved' if name.startswith('S4') else
                      'pilot_evidence_only_not_population_threshold' if threshold is not None else 'formal_strict_contract')
        rows.append(counts)
    config = json.loads((ROOT/'data/research/recovery_baselines_v2/config.json').read_text())
    expected = config['exclusion_counts']
    for key, value in expected.items():
        if key in rows[0] and rows[0][key] != value:
            raise AssertionError(f'Strict parity mismatch {key}: {rows[0][key]} != {value}')
    a.output.mkdir(parents=True, exist_ok=False)
    write_csv(a.output/'starred_quality_scenarios.csv', rows)
    with (a.output/'manifest.json').open('x') as f:
        json.dump(dict(script_sha256=digest(Path(__file__)), weather_sha256=digest(wp),
                       bao2_sha256=digest(bp), audit_sha256=digest(a.audit)), f, indent=2)
    with (a.output/'starred_quality_scenarios.md').open('x', encoding='utf-8') as f:
        f.write('''# Starred count-only sensitivity — NOT an approved data policy

Strict reproduces the v2 contract. All scenarios retain station history, source
selection, storage validity, window length and target-date split unchanged.
S1/S2/S3 use ONLY selected-snapshot cells with hourly numeric completeness and
rounded daily agreement. Unknown evidence stays missing. WD01/TX02 aggregation
is not established and therefore never promoted by these evidence-gated scenarios.
Pilot coverage is tiny/nonrandom: these are pilot-limited counts, NOT population
estimates of what full hourly coverage would yield at 5/10/20% thresholds.
S4 is a deliberately unverified upper bound: all finite, in-range starred values
are temporarily numeric in memory, including unverified variables. It is NOT
an admissible dataset, a recommended policy, or a claim of complete observation.
No transformed dataset is exported. No model is fit or evaluated. Quality flags
are retained in memory. No sentinel, trace or cumulative-later cell is converted.
Hourly accumulated-later (&) cases are also excluded from evidence-gated S1/S2/S3:
numeric-slot fraction does not establish temporal precipitation coverage. No
later accumulated precipitation is redistributed into earlier hours or days.
Thresholds are hypotheses only. Prefer obtaining representative hourly evidence
before any model/dataset decision. Equality of counts is not equivalence of data.
''')
    print(json.dumps(rows, indent=2))


if __name__ == '__main__':
    main()
