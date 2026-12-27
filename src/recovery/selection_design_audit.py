"""Descriptive selection audit and pre-performance drought holdout proposals."""
import argparse
import json
import sys
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'src'))
from recovery.starred_hourly_audit import digest, write_csv

DESIGNS = {
    'A_drought_2021': [('train','2016-01-01','2019-12-31'),('val','2020-01-01','2020-12-31'),('test','2021-01-01','2021-12-31')],
    'B_transition_and_drought': [('train','2016-01-01','2018-12-31'),('val','2019-01-01','2019-12-31'),('test','2020-01-01','2021-12-31')],
    'C_drought_and_recovery': [('train','2016-01-01','2019-12-31'),('val','2020-01-01','2020-12-31'),('test','2021-01-01','2022-12-31')],
}


def design_samples(samples, start, end, previous_end=None):
    selected = samples[samples.target_date.between(pd.Timestamp(start),pd.Timestamp(end))]
    if previous_end:
        # Labels for fitting/tuning must be available BEFORE forecast issuance.
        selected = selected[selected.origin_date > pd.Timestamp(previous_end)]
    return selected


def low_counts(values):
    return {f'lt_{t}': int((values < t).sum()) for t in (30,40,50)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    if a.output.exists():
        raise FileExistsError(a.output)
    base = ROOT/'data/research/recovery_baselines_v2'
    paths = [base/'samples.csv',base/'daily_data_table.csv',ROOT/'data/recovery/20260920/bao2_daily.csv']
    samples = pd.read_csv(paths[0],parse_dates=['origin_date','target_date'])
    panel = pd.read_csv(paths[1],parse_dates=['date']).set_index('date')
    reservoir = pd.read_csv(paths[2],parse_dates=['data_date'])
    valid = reservoir[(reservoir.strict_target_usable == True) & reservoir.storage_rate.between(0,100)].copy()
    if samples.duplicated(['target_date','horizon']).any() or panel.index.duplicated().any():
        raise ValueError('Unexpected duplicate sample/day')
    valid['year'] = valid.data_date.dt.year
    years = [dict(year=int(y),strict_valid_days=len(g),**low_counts(g.storage_rate)) for y,g in valid.groupby('year')]
    # Complete calendar denominator, not only retained or observed days.
    calendar = pd.date_range('2024-01-01','2025-12-31')
    detailed = []
    for h in (7,14):
        retained = set(samples[(samples.horizon == h) & (samples.split == 'test')].target_date)
        for day in calendar:
            origin = day-pd.Timedelta(days=h)
            r = panel.loc[day]
            o = panel.loc[origin]
            storage = r.storage if r.strict_target_usable == True and 0 <= r.storage <= 100 else float('nan')
            season = {12:'DJF',1:'DJF',2:'DJF',3:'MAM',4:'MAM',5:'MAM',6:'JJA',7:'JJA',8:'JJA',9:'SON',10:'SON',11:'SON'}[day.month]
            detailed.append(dict(horizon=h,target_date=day,origin_date=origin,group='usable' if day in retained else 'excluded',
                                 year=day.year,month=day.month,season=season,target_storage=storage,
                                 target_rainfall=r.pp01_avg,target_temperature=r.tx01_avg,
                                 origin_storage=o.storage if o.strict_target_usable == True else float('nan'),
                                 origin_rainfall=o.pp01_avg,origin_temperature=o.tx01_avg))
    daily = pd.DataFrame(detailed)
    summary=[]
    for (h,group),g in daily.groupby(['horizon','group']):
        for field in ['target_storage','target_rainfall','target_temperature','origin_storage','origin_rainfall','origin_temperature']:
            x = g[field].dropna()
            summary.append(dict(horizon=int(h),group=group,variable=field,calendar_n=len(g),observed_n=len(x),
                                missing_n=len(g)-len(x),mean=x.mean(),median=x.median(),q10=x.quantile(.1),q90=x.quantile(.9),
                                **(low_counts(x) if 'storage' in field else {f'lt_{t}':'' for t in (30,40,50)})))
    strata=[]
    for dimension in ['year','month','season']:
        for (h,level),g in daily.groupby(['horizon',dimension]):
            n = int((g.group == 'usable').sum())
            strata.append(dict(horizon=int(h),dimension=dimension,level=level,calendar_n=len(g),usable=n,excluded=len(g)-n,retention=n/len(g)))
    # Reuse exact strict v2 eligible sample keys; only reassign boundaries and
    # purge label-latency overlap. No model/metric/performance file is read.
    enriched = samples.merge(valid[['data_date','storage_rate']],left_on='target_date',right_on='data_date',how='left',validate='many_to_one')
    designs=[]
    for name,ranges in DESIGNS.items():
        previous_end=None
        for split,start,end in ranges:
            for h in (7,14):
                available=design_samples(enriched[enriched.horizon == h],start,end)
                legal=design_samples(enriched[enriched.horizon == h],start,end,previous_end)
                designs.append(dict(design=name,split=split,horizon=h,target_start=start,target_end=end,
                                    prior_label_cutoff=previous_end or '',eligible_before_latency_purge=len(available),
                                    kept_after_latency_purge=len(legal),purged=len(available)-len(legal),**low_counts(legal.storage_rate)))
            previous_end=end
    a.output.mkdir(parents=True,exist_ok=False)
    write_csv(a.output/'storage_regimes_by_year.csv',years)
    write_csv(a.output/'selection_daily.csv',detailed)
    write_csv(a.output/'selection_summary.csv',summary)
    write_csv(a.output/'selection_strata.csv',strata)
    write_csv(a.output/'drought_holdout_sample_counts.csv',designs)
    with (a.output/'manifest.json').open('x') as f:
        json.dump(dict(sources={str(path.relative_to(ROOT)):digest(path) for path in paths},
                       script_sha256=digest(Path(__file__)),designs=DESIGNS),f,indent=2)
    with (a.output/'sample_selection_bias_audit.md').open('x',encoding='utf-8') as f:
        f.write('''# 樣本 selection-bias 描述性稽核

母體：2024–2025 共731 target calendar days，每個 horizon 各79 usable、652 excluded。
直接使用不可變 v2 samples 清單，不以某模型 predictions 的重複列計數。
按 target year/month/season 分層；origin_date = target_date - horizon。
storage 僅取 strict 且 0..100；rainfall/temperature 保持 v2 原五站/三站聚合規則。
每個摘要同時顯示 calendar_n、observed_n、missing_n，不能把 excluded 缺值填0。
target-day 天氣與低蓄水標記只做回顧性分布分析，不作預測 feature。
與 usable/excluded 的天氣比較只對已觀測部分成立，不能識別缺值天的真分布。
不使用獨立樣本 p-value：日期有強烈自相關、保留窗口重疊；不把缺值選擇直接等同資料洩漏。
代表性有限不必然表示模型指標偏樂觀或偏悲觀，方向需另行驗證。
未改 split、未重訓、未依 test 表現調參。
''')
    with (a.output/'drought_holdout_design.md').open('x',encoding='utf-8') as f:
        f.write('''# 乾旱 hold-out 設計候選（不訓練）

| 方案 | train target years | val target years | test target years | 目的 |
|---|---|---|---|---|
| A | 2016–2019 | 2020 | 2021 | 未見2021的主要乾旱事件壓力測試 |
| B | 2016–2018 | 2019 | 2020–2021 | 驗證期含2019低水位母體；測試過渡與乾旱 |
| C | 2016–2019 | 2020 | 2021–2022 | 在乾旱外同時評估恢復期；分年/分regime報告 |

方案依日曆、乾旱覆蓋及可用樣本，而非模型test表現。不是三次嘗試後選最好的一次。
詳細 counts 以正式 v2 eligible sample keys 重分類，保留原資料規則；無新增補值。
val/test 另要求 origin_date > prior split 最後 target_date，避免 fitting/tuning
使用了該 forecast origin 尚未可得的標籤。CSV 明列 purge 前後樣本數。
未納入 2026 的部分年份：可另作尚未設計的 prospective/temporal 外部驗證，不能稱全年。
2021 在既有 v2 中已屬訓練資料：新方案只能稱預先固定設計後的 retrospective
temporal stress test，不能追溯宣稱全研究從未看過的 untouched test。
所有方案早期 strict 訓練樣本偏少；不能為適配 LSTM 放寬品質規則。
若 val <30% 仍零樣本，不可用它調低蓄水預警閾值。一般regression與乾旱預警需分開表述。
尚須確認觀測可取得延遲：官方 CODiS 前日資料於翌日中午前匯入，真正營運
forecast issuance time 必須晚於使用資料的發布時刻。此設計未宣稱已具即時營運可用性。
''')
    print(json.dumps(dict(years=years,designs=designs,selection=summary),ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
