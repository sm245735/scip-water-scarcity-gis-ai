"""Read-only starred-cell inventory and empirical hourly comparison; no imputation.

Absent hourly files mean UNKNOWN completeness, not 24 missing observations.
All raw cells are retained, including superseded sources. Summaries deduplicate
station/date/variable/token; selected_snapshot separately identifies v2 lineage.
"""
import argparse
import csv
import hashlib
import json
import math
import re
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from recovery.cwa_quality_audit import source_specs, iter_raw_fields
from recovery.cwa_hourly_fetch import validate_hourly
from recovery.recover import number

STAR = re.compile(r'^\*([+-]?(?:\d+(?:\.\d*)?|\.\d+))$')
COLUMNS = {'pp01': 'Precp', 'tx01': 'Temperature', 'rh01': 'RH',
           'ps01': 'StnPres', 'wd01': 'WS', 'tx02': 'Temperature'}
# Hourly WS is a preceding-ten-minute observation, NOT a whole-hour mean.
# Absolute daily temperature maxima are not reconstructible from hourly points.
OPERATIONS = {'pp01': 'sum', 'tx01': 'mean', 'rh01': 'mean', 'ps01': 'mean'}
FIELDS = ['station', 'date', 'variable', 'daily_raw_value', 'daily_numeric_value',
          'hourly_expected_count', 'hourly_available_count', 'hourly_missing_count',
          'hourly_missing_fraction', 'hourly_numeric_count', 'hourly_sum', 'hourly_mean',
          'hourly_min', 'hourly_max', 'calculated_daily_value', 'difference_from_daily',
          'daily_matches_hourly', 'source_daily_file', 'source_hourly_file', 'quality_notes',
          'source_daily_sha256', 'source_hourly_sha256', 'source_row_number',
          'selected_snapshot', 'hourly_slot_count', 'hourly_status', 'comparison_operation',
          'rounding_tolerance', 'observed_partial_sum', 'all_observed_precip_zero', 'hourly_quality_codes']


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_csv(path, rows, fields=None):
    with path.open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields or list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def read_hourly(path, day, station):
    side = json.loads(path.with_suffix('.json').read_text(encoding='utf-8'))
    if (side.get('station') != station or side.get('date') != day
            or side.get('status') != 'validated_hourly' or side.get('sha256') != digest(path)):
        raise ValueError(f'Hourly provenance mismatch: {path}')
    validation = validate_hourly(path, datetime.fromisoformat(day).date())
    if validation['status'] != 'validated_hourly':
        raise ValueError(f'Invalid hourly layout: {validation["status"]}')
    with path.open(encoding='utf-8-sig', newline='') as f:
        reader = csv.reader(f)
        for header in reader:
            if 'ObsTime' in header:
                break
        return [dict(zip(header, row)) for row in reader
                if row and row[0].strip().isdigit()]


def compare(token, variable, hours=None):
    match = STAR.fullmatch(token)
    if not match:
        raise ValueError('Not a finite starred numeric token')
    daily = float(match[1])
    if not math.isfinite(daily):
        raise ValueError('Nonfinite daily value')
    result = dict.fromkeys(FIELDS, '')
    result.update(variable=variable, daily_raw_value=token, daily_numeric_value=daily,
                  hourly_expected_count=24, hourly_status='not_downloaded',
                  comparison_operation=OPERATIONS.get(variable, 'not_established'),
                  quality_notes='Hourly completeness unknown; strict daily parser unchanged.')
    if hours is None:
        return result
    column = COLUMNS[variable]
    if any(column not in row for row in hours):
        result.update(hourly_status='variable_absent', quality_notes='No matching hourly column.')
        return result
    slots = [int(row['ObsTime']) for row in hours]
    if len(slots) != len(set(slots)) or any(h < 1 or h > 24 for h in slots):
        raise ValueError('Duplicate/out-of-range hourly slots')
    parsed = [number(row[column], variable) for row in hours]
    values = [v for v, quality in parsed if quality == 'numeric']
    invalid = sorted({row[column] for row, (_, quality) in zip(hours, parsed) if quality != 'numeric'})
    count = len(values)
    result.update(hourly_status='observed', hourly_slot_count=len(hours),
                  hourly_available_count=count, hourly_numeric_count=count,
                  hourly_missing_count=24-count, hourly_missing_fraction=(24-count)/24,
                  hourly_quality_codes=';'.join(invalid),
                  quality_notes='Hourly numeric coverage only; not subhourly completeness. Partial observations are not true daily totals.')
    if '&' in invalid:
        result['quality_notes'] += ' Accumulated-later marker &: numeric-slot fraction is not temporal rainfall coverage; no redistribution or evidence-gated promotion.'
    if not values:
        return result
    total, mean = sum(values), statistics.mean(values)
    result.update(hourly_sum=total, hourly_mean=mean, hourly_min=min(values), hourly_max=max(values))
    if variable == 'pp01':
        result.update(observed_partial_sum=total, all_observed_precip_zero=all(v == 0 for v in values))
    operation = OPERATIONS.get(variable)
    if operation:
        calculated = total if operation == 'sum' else mean
        decimals = len(match[1].split('.')[1]) if '.' in match[1] else 0
        tolerance = 0.5 * 10**(-decimals) + 1e-9
        result.update(calculated_daily_value=calculated, difference_from_daily=calculated-daily,
                      daily_matches_hourly=abs(calculated-daily) <= tolerance,
                      rounding_tolerance=tolerance)
    else:
        result['quality_notes'] += ' Daily aggregation not established; no equality claim for WD01/TX02.'
    return result


def quantile(values, q):
    if not values:
        return ''
    values = sorted(values)
    position = (len(values)-1)*q
    lo = math.floor(position)
    return values[lo] + (values[math.ceil(position)]-values[lo])*(position-lo)


def summarize(rows, keys):
    groups = defaultdict(list)
    # Repeated raw sources must not give a day more empirical weight.
    unique = {(r['station'], r['date'], r['variable'], r['daily_raw_value']): r for r in rows}
    for row in unique.values():
        groups[tuple(row[k] for k in keys)].append(row)
    output = []
    for key, records in sorted(groups.items()):
        observed = [r for r in records if r['hourly_status'] == 'observed']
        missing = [r['hourly_missing_fraction'] for r in observed]
        zeros = [r for r in observed if r['variable'] == 'pp01' and r['daily_numeric_value'] == 0
                 and r['hourly_numeric_count'] > 0]
        output.append(dict(zip(keys, key), unique_day_variable_tokens=len(records),
                           hourly_audited=len(observed), unknown=len(records)-len(observed),
                           mean_missing_count=statistics.mean([r['hourly_missing_count'] for r in observed]) if observed else '',
                           median_missing_fraction=quantile(missing, .5),
                           p90_missing_fraction=quantile(missing, .9), p95_missing_fraction=quantile(missing, .95),
                           missing_1_or_2_hours=sum(r['hourly_missing_count'] in (1, 2) for r in observed),
                           missing_over_25pct=sum(v > .25 for v in missing),
                           missing_over_50pct=sum(v > .5 for v in missing),
                           zero_days_with_observations=len(zeros),
                           observed_all_zero_fraction=statistics.mean(r['all_observed_precip_zero'] for r in zeros) if zeros else ''))
    return output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--hourly-dir', type=Path, default=ROOT/'data/recovery/cwa_hourly_downloads')
    a = p.parse_args()
    if a.output.exists():
        raise FileExistsError('Audit outputs are immutable; choose a new directory')
    snapshot = ROOT/'data/recovery/20260920/research_weather_snapshot.csv'
    with snapshot.open(encoding='utf-8-sig', newline='') as f:
        selected = {(r['source_sha256'], int(r['row_number'])) for r in csv.DictReader(f)}
    rows, manifest, cache = [], [], {}
    for path, kind, monthly in source_specs():
        relative = str(path.relative_to(ROOT.parent))
        sha = digest(path)
        recovery_relative = str(path.relative_to(ROOT)) if kind == 'weather_download' else relative
        source_id = hashlib.sha256((recovery_relative+'\n'+sha).encode()).hexdigest()
        manifest.append(dict(path=relative, sha256=sha))
        for station, day, variable, token, row_number in iter_raw_fields(path, kind, monthly):
            if not token or not STAR.fullmatch(token.strip()):
                continue
            day = day.isoformat()
            hourly_path = a.hourly_dir/f'{station}_{day.replace("-", "")}.csv'
            key = station, day
            if key not in cache:
                cache[key] = read_hourly(hourly_path, day, station) if hourly_path.exists() else None
            row = compare(token.strip(), variable, cache[key])
            row.update(station=station, date=day, source_daily_file=relative,
                       source_daily_sha256=sha, source_row_number=row_number,
                       selected_snapshot=(source_id, row_number) in selected,
                       source_hourly_file=str(hourly_path.relative_to(ROOT)) if hourly_path.exists() else '',
                       source_hourly_sha256=digest(hourly_path) if hourly_path.exists() else '')
            rows.append(row)
    a.output.mkdir(parents=True, exist_ok=False)
    write_csv(a.output/'starred_hourly_audit.csv', rows, FIELDS)
    write_csv(a.output/'starred_hourly_examples.csv', [r for r in rows if r['hourly_status'] == 'observed'], FIELDS)
    for name, keys in [('starred_hourly_summary', ['variable', 'daily_raw_value']),
                       ('starred_variable_summary', ['variable']), ('starred_station_summary', ['station'])]:
        write_csv(a.output/f'{name}.csv', summarize(rows, keys))
    pp = [dict(r, value_type=r['daily_raw_value'] if r['daily_raw_value'] in
               ('*0.0','*0.5','*1.0','*1.5','*2.5','*5.0') else 'other_starred_pp01')
          for r in rows if r['variable'] == 'pp01']
    write_csv(a.output/'starred_pp01_summary.csv', summarize(pp, ['value_type']))
    distribution = defaultdict(int)
    unique = {(r['station'], r['date'], r['variable'], r['daily_raw_value']): r for r in rows}
    for r in unique.values():
        distribution[(r['station'], r['variable'], r['date'][:4], r['daily_raw_value'],
                      r['hourly_numeric_count'] if r['hourly_status'] == 'observed' else 'unknown')] += 1
    write_csv(a.output/'hourly_completeness_distribution.csv', [dict(station=k[0], variable=k[1], year=k[2],
              value_type=k[3], numeric_hours=k[4], days=v) for k, v in distribution.items()])
    known = [r for r in rows if r['hourly_status'] == 'observed']
    summary = dict(raw_starred_cells=len(rows), selected_snapshot_starred_cells=sum(r['selected_snapshot'] for r in rows),
                   unique_day_variable_tokens=len(unique), hourly_matched_raw_cells=len(known),
                   hourly_matched_station_days=len({(r['station'], r['date']) for r in known}),
                   parser_version='starred-hourly-audit-1', generated_utc=datetime.now(timezone.utc).isoformat(),
                   sources=manifest, snapshot_sha256=digest(snapshot),
                   script_sha256=digest(Path(__file__)))
    with (a.output/'manifest.json').open('x', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    report = f'''# Starred hourly audit — pilot, not population inference

Raw starred cells: {len(rows)}; matched raw cells: {len(known)};
matched station-days: {summary['hourly_matched_station_days']}.

All raw source cells retained; selected_snapshot indicates immutable recovery lineage.
Summary counts deduplicate station/date/variable/token, not raw-source duplicates.
Unavailable hourly data have blank completeness, never 100% missing by assumption.
hourly_available_count = accepted numeric values; hourly_slot_count includes X/-- rows.
24 expected slots follow the downloaded ObsTime(hour) 01..24 convention, local station day.
Daily/hourly comparison tolerance is half the daily displayed unit, only for rounded agreement.
PP01 uses observed sum, TX01/RH01/PS01 arithmetic mean (comparison hypothesis, not proof of official method).
WD01 maps WS (speed), but hourly wind is a preceding-ten-minute mean; daily formula unverified.
TX02 is an absolute daily maximum, not safely reconstructed from hourly point maxima.
Those two variables have diagnostics but no calculated_daily_value/equality verdict.

Missing codes and starred hourly tokens remain unavailable; trace is NOT silently zeroed.
No observed values => blank sum/mean/all-zero flag, never manufactured zero.
Matched partial sum is NOT true_daily_total. All observed zero is NOT evidence that unknown hours were dry.
Purposively selected pilot dates cannot establish population completeness or thresholds.
No model training, daily parser change, new v3, future backfill, or split change.
'''
    with (a.output/'starred_hourly_audit.md').open('x', encoding='utf-8') as f:
        f.write(report)
    print(json.dumps({k: v for k, v in summary.items() if k != 'sources'}, indent=2))


if __name__ == '__main__':
    main()
