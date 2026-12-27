import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'src'))
from recovery.starred_hourly_audit import compare, summarize, read_hourly, ROOT
from recovery.cwa_hourly_fetch import _assert_new_pair, _exclusive_text, _assert_not_blocked, FetchError


def hours(values, column='Precp'):
    return [{'ObsTime': str(i+1), column: v} for i, v in enumerate(values)]


def test_unknown_is_not_missing_day():
    r = compare('*0.0', 'pp01')
    assert r['hourly_expected_count'] == 24
    assert r['hourly_missing_count'] == r['hourly_sum'] == ''


def test_partial_zero_not_imputed():
    r = compare('*0.0', 'pp01', hours(['0.0']*23+['--']))
    assert r['hourly_missing_count'] == 1
    assert r['all_observed_precip_zero'] is True
    assert r['daily_matches_hourly'] is True
    assert r['observed_partial_sum'] == 0


def test_half_day_missing_and_match():
    r = compare('*0.5', 'pp01', hours(['0']*10+['0.5']+['X']*13))
    assert r['hourly_missing_fraction'] == 13/24
    assert r['hourly_available_count'] == 11
    assert r['observed_partial_sum'] == .5
    assert r['daily_matches_hourly'] is True


@pytest.mark.parametrize('token', ['X','/','T','--','*0.0','-9.8','nan'])
def test_invalid_hourly_not_zero(token):
    r = compare('*0.0', 'pp01', hours([token]*24))
    assert r['hourly_numeric_count'] == 0
    assert r['hourly_sum'] == r['daily_matches_hourly'] == r['all_observed_precip_zero'] == ''


def test_negative_temperature_and_rounding():
    r = compare('*-1.2', 'tx01', hours(['-1.24']*24, 'Temperature'))
    assert r['daily_matches_hourly'] is True
    assert r['hourly_numeric_count'] == 24


@pytest.mark.parametrize('var,col', [('wd01','WS'), ('tx02','Temperature')])
def test_unsupported_aggregation_not_fabricated(var, col):
    r = compare('*1.0', var, hours(['1']*24,col))
    assert r['hourly_mean'] == 1
    assert r['calculated_daily_value'] == r['daily_matches_hourly'] == ''


def test_duplicate_slots_rejected():
    with pytest.raises(ValueError):
        compare('*0.0','pp01',[{'ObsTime':'01','Precp':'0'}]*24)


def test_accumulated_later_not_temporal_coverage():
    r = compare('*5.0','pp01',hours(['0']*22+['&','5.0']))
    assert r['hourly_missing_count'] == 1
    assert r['observed_partial_sum'] == 5
    assert 'not temporal rainfall coverage' in r['quality_notes']


def test_summary_dedup_and_unknown_denominator():
    a = dict(compare('*0.0','pp01',hours(['0']*23+['X'])),station='A',date='2020-01-01')
    b = dict(compare('*0.0','pp01'),station='B',date='2020-01-01')
    r = summarize([a,a,b],['variable'])[0]
    assert (r['unique_day_variable_tokens'],r['hourly_audited'],r['unknown']) == (2,1,1)
    assert r['mean_missing_count'] == 1


def test_real_pilot_provenance():
    path = ROOT/'data/recovery/cwa_hourly_downloads/72D080_20170411.csv'
    if not path.exists():
        pytest.skip('optional real pilot')
    rows = read_hourly(path,'2017-04-11','72D080')
    assert compare('*0.5','pp01',rows)['hourly_missing_count'] == 13
    with pytest.raises(ValueError, match='provenance'):
        read_hourly(path,'2017-04-12','72D080')


def test_existing_evidence_never_overwritten(tmp_path):
    p = tmp_path/'test.csv'
    _exclusive_text(p,'original')
    with pytest.raises(FileExistsError):
        _exclusive_text(p,'new')
    with pytest.raises(FetchError):
        _assert_new_pair(p,p.with_suffix('.json'))
    assert p.read_text() == 'original'


@pytest.mark.parametrize('status',[403,429])
def test_http_blocks_stop_before_body_read(status):
    with pytest.raises(FetchError):
        _assert_not_blocked(None,{'responses':[('https://codis.cwa.gov.tw',status)]})
