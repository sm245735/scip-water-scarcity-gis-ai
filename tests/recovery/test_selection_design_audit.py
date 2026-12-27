import sys
from pathlib import Path
import pandas as pd
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'src'))
from recovery.selection_design_audit import DESIGNS, design_samples, ROOT, low_counts
from recovery.starred_quality_scenarios import eligible_value
from recovery.observation_time_hypothesis import unborrowed_four_day_shift
from datetime import date
from recovery.storage_dynamics_audit import calendar_pairs


def test_dynamics_calendar_lags_not_row_offsets():
    s=pd.Series([10.,30.,40.],index=pd.to_datetime(['2020-01-01','2020-01-03','2020-01-04']))
    pairs=calendar_pairs(s,1,'2020-01-04')
    assert len(pairs)==1
    assert pairs.iloc[0].origin_date==pd.Timestamp('2020-01-03')
    assert calendar_pairs(s,1,'2020-01-03').empty


def test_date_component_hypothesis_handles_boundaries():
    assert unborrowed_four_day_shift(date(2016,4,24)) == date(2016,4,20)
    assert unborrowed_four_day_shift(date(2016,8,1)) == date(2016,8,28)
    assert unborrowed_four_day_shift(date(2017,3,1)) == date(2017,3,25)
    assert unborrowed_four_day_shift(date(2017,2,3)) is None


def test_label_cutoff_precedes_origin():
    s = pd.DataFrame({'target_date':pd.to_datetime(['2021-01-07','2021-01-08']),
                      'origin_date':pd.to_datetime(['2020-12-31','2021-01-01'])})
    result = design_samples(s,'2021-01-01','2021-12-31','2020-12-31')
    assert len(result) == 1
    assert result.iloc[0].origin_date > pd.Timestamp('2020-12-31')


def test_designs_temporally_ordered():
    for ranges in DESIGNS.values():
        assert [x[0] for x in ranges] == ['train','val','test']
        assert ranges[0][2] < ranges[1][1] <= ranges[1][2] < ranges[2][1]


@pytest.mark.parametrize('token', ['code:X','code:T','code:*nan','sentinel:-9.8','code:*-999','code:*-1.0'])
def test_sensitivity_never_promotes_precip_codes(token):
    assert eligible_value(token,'pp01') is None


def test_sensitivity_numeric_is_hypothetical_only():
    assert eligible_value('code:*0.5','pp01') == .5
    assert eligible_value('code:*-1.0','tx01') == -1
    assert eligible_value('code:*101','rh01') is None


def test_low_thresholds_are_strict():
    assert low_counts(pd.Series([29,30,39,40,49,50,float('nan')])) == {'lt_30':1,'lt_40':3,'lt_50':5}


def test_real_selection_denominators():
    p = ROOT/'data/recovery/selection_design_audit_20260921/selection_daily.csv'
    if not p.exists():
        pytest.skip('optional generated audit')
    d = pd.read_csv(p)
    assert len(d) == 1462
    for h,g in d.groupby('horizon'):
        assert len(g) == 731
        assert (g.group == 'usable').sum() == 79
        assert (g.group == 'excluded').sum() == 652
        assert g.target_storage.notna().sum() == 731
    # Target weather missingness does not retroactively exclude a valid sample.
    assert d[d.group == 'usable'].target_rainfall.isna().sum() > 0


def test_scenario_count_partition_and_strict_parity():
    p = ROOT/'data/recovery/starred_quality_scenarios_20260922/starred_quality_scenarios.csv'
    if not p.exists():
        pytest.skip('optional generated scenarios')
    d = pd.read_csv(p)
    for r in d.itertuples():
        assert r.candidates_total == r.excluded_storage_window_incomplete+r.excluded_weather_window_incomplete+r.excluded_storage_target_missing+r.kept_total
        assert r.kept_total == r.train_h7+r.val_h7+r.test_h7+r.train_h14+r.val_h14+r.test_h14
    assert d.iloc[0].kept_total == 1107
    assert d.iloc[-1].kept_total >= d.iloc[1:-1].kept_total.max()


def test_hourly_lineage_covers_selected_star_cells():
    p = ROOT/'data/recovery/starred_hourly_audit_20260922/starred_hourly_audit.csv'
    if not p.exists():
        pytest.skip('optional generated audit')
    d = pd.read_csv(p)
    assert len(d) == 3424
    selected=d[d.selected_snapshot]
    assert len(selected) == 3407
    assert not selected.duplicated(['station','date','variable']).any()
    observed=selected[selected.hourly_status=='observed']
    assert len(observed)==44
    assert observed.station.nunique()==7
    assert observed[['station','date']].drop_duplicates().shape[0]==13


def test_final_sensitivity_does_not_restore_cumulative_later_days():
    p=ROOT/'data/recovery/starred_quality_scenarios_20260922/starred_quality_scenarios.csv'
    if not p.exists():
        pytest.skip('optional generated scenarios')
    d=pd.read_csv(p).set_index('scenario')
    for name in ['S1_pilot_5pct','S2_pilot_10pct','S3_pilot_20pct']:
        assert d.loc[name,'kept_total']==1107
    assert d.loc['S4_unverified_numeric_upper_bound','kept_total']==4033


def test_official_specialval_static_evidence_hash():
    import json,hashlib
    base=ROOT/'data/recovery/cwa_frontend_evidence_20260922'
    if not base.exists():
        pytest.skip('optional archived official JS')
    meta=json.loads((base/'manifest.json').read_text())
    assert hashlib.sha256((base/'global.js').read_bytes()).hexdigest()==meta['sha256']
    assert all(meta['expected_patterns_present'].values())


def test_mismatch_raw_lineage_and_pattern_not_universal():
    import json
    path=ROOT/'data/recovery/observation_time_audit_20260922/date_component_hypothesis.json'
    if not path.exists():
        pytest.skip('optional date hypothesis audit')
    result=json.loads(path.read_text())
    assert result['legacy_timestamp_and_storage_equal']==268
    assert result['pattern_matched']==258
    assert result['pattern_not_matched']==10


def test_v2_hashes_unchanged_since_first_verification():
    import json
    before=ROOT/'data/recovery/starred_hourly_audit_20260921/safety_verification_corrected_paths.json'
    after=ROOT/'data/recovery/starred_hourly_audit_20260922/safety_verification.json'
    if not before.exists() or not after.exists():
        pytest.skip('optional safety evidence')
    a,b=json.loads(before.read_text()),json.loads(after.read_text())
    key='v2_current_hashes_not_pre_session_comparison'
    assert a[key]==b[key]
    assert a['passed']==b['passed']==944
