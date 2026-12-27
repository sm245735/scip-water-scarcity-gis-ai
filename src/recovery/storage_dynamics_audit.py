"""Train-period-only persistence diagnostics on exact calendar lag pairs."""
import argparse
import json
import sys
from pathlib import Path
import pandas as pd

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'src'))
from recovery.starred_hourly_audit import digest, write_csv


def calendar_pairs(storage, lag, cutoff):
    records=[]
    for origin,value in storage.items():
        target=origin+pd.Timedelta(days=lag)
        if target>pd.Timestamp(cutoff) or target not in storage.index:
            continue
        records.append(dict(origin_date=origin,target_date=target,origin_storage=value,
                            target_storage=storage.loc[target]))
    return pd.DataFrame(records,columns=['origin_date','target_date','origin_storage','target_storage'])


def summarize(pairs,lag,population):
    delta=pairs.target_storage-pairs.origin_storage
    return dict(population=population,lag_days=lag,n=len(pairs),
                lag_correlation=pairs.origin_storage.corr(pairs.target_storage),
                persistence_mae_pp=delta.abs().mean(),persistence_rmse_pp=(delta.pow(2).mean())**.5,
                mean_change_pp=delta.mean(),median_abs_change_pp=delta.abs().median(),
                abs_change_p90_pp=delta.abs().quantile(.9),
                origin_exact_100_fraction=(pairs.origin_storage==100).mean(),
                target_lt30_fraction=(pairs.target_storage<30).mean())


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args()
    if a.output.exists():
        raise FileExistsError(a.output)
    source=ROOT/'data/recovery/20260920/bao2_daily.csv'
    sample_path=ROOT/'data/research/recovery_baselines_v2/samples.csv'
    raw=pd.read_csv(source,parse_dates=['data_date'])
    raw=raw[(raw.strict_target_usable==True)&raw.storage_rate.between(0,100)
            &raw.data_date.between('2016-01-01','2022-12-31')]
    storage=raw.set_index('data_date').storage_rate.sort_index()
    if storage.index.duplicated().any():
        raise ValueError('Duplicate storage dates')
    samples=pd.read_csv(sample_path,parse_dates=['origin_date','target_date'])
    summaries=[]
    for lag in (1,7,14):
        pairs=calendar_pairs(storage,lag,'2022-12-31')
        summaries.append(summarize(pairs,lag,'all_strict_train_calendar_pairs'))
        if lag in (7,14):
            keys=samples[(samples.horizon==lag)&(samples.split=='train')][['origin_date','target_date']]
            kept=pairs.merge(keys,on=['origin_date','target_date'],validate='one_to_one')
            if len(kept)!=len(keys):
                raise ValueError('Training sample lineage mismatch')
            summaries.append(summarize(kept,lag,'v2_retained_train_samples'))
    a.output.mkdir(parents=True,exist_ok=False)
    write_csv(a.output/'train_storage_dynamics.csv',summaries)
    with (a.output/'manifest.json').open('x') as f:
        json.dump(dict(storage_sha256=digest(source),samples_sha256=digest(sample_path),
                       script_sha256=digest(Path(__file__)),cutoff='2022-12-31'),f,indent=2)
    with (a.output/'baseline_incremental_value_analysis.md').open('x',encoding='utf-8') as f:
        f.write('''# Persistence 與增量資訊：train-only 診斷

只計算 2016–2022 strict storage 的 exact-calendar lag endpoints，不把缺失日期壓縮。
lag correlation 不是 weather 的因果效應；高相關只表示 level 有持續性。
比較全strict訓練日配對與v2最終訓練樣本，避免把資料選擇造成的 regime 差異誤認模型優劣。
無重新 fitting，沒有讀取 test/val predictions 或以 test MAE 選任何參數。
這些統計不能直接證明 h14 test persistence 強的原因，也不能證明 LSTM 只學 persistence。

## 未來預先固定的增量價值實驗（目前不執行）

1. 相同合法 split、相同eligible samples，storage-only Ridge 對 storage+weather Ridge。
2. level target 與 delta target（target storage - origin storage）使用相同train/val契約。
3. Persistence 與僅使用過去資料的固定7/14日 drift 作基準；規則在看test前鎖定。
4. 若比較 seasonal naive，須有真實過去對應日資料；不得用未來climatology填缺。
5. fit scaler/trend/feature selection只用每fold train；val選擇後鎖定，再評估test一次。
6. 以相同target days的成對誤差與時間block不確定性描述增量，不把重疊窗當獨立樣本。

先處理資料語意與selection bias，再進行上述實驗。未增加h30或複雜模型。
''')
    print(json.dumps(summaries,indent=2))


if __name__=='__main__':
    main()
