"""Test a date-component pattern, not a correction or attribution to a writer."""
import argparse
import csv
import json
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path


def unborrowed_four_day_shift(day):
    """Candidate bug: subtract four days but retain original year/month."""
    shifted = day-timedelta(days=4)
    try:
        return date(day.year,day.month,shifted.day)
    except ValueError:
        return None


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--audit',type=Path,required=True)
    a=p.parse_args()
    with (a.audit/'mismatch_rows.csv').open(encoding='utf-8-sig',newline='') as f:
        rows=list(csv.DictReader(f))
    counts=Counter()
    for row in rows:
        predicted=unborrowed_four_day_shift(date.fromisoformat(row['data_date']))
        actual=datetime.fromisoformat(row['observation_time']).date()
        row['candidate_bug_date']=predicted.isoformat() if predicted else ''
        row['candidate_bug_matches']=predicted==actual
        counts['pattern_matched' if predicted==actual else 'pattern_not_matched']+=1
    with (a.audit/'raw_provenance.csv').open(encoding='utf-8-sig',newline='') as f:
        provenance=list(csv.DictReader(f))
    identical=sum(datetime.fromisoformat(r['snapshot_obs_time'])==datetime.fromisoformat(r['legacy_obs_time'])
                  and r['snapshot_storage_rate']==r['legacy_storage_rate'] for r in provenance)
    out=a.audit/'date_component_hypothesis.csv'
    with out.open('x',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader(); w.writerows(rows)
    result=dict(counts,legacy_timestamp_and_storage_equal=identical,legacy_checked=len(provenance))
    with (a.audit/'date_component_hypothesis.json').open('x') as f:
        json.dump(result,f,indent=2)
    with (a.audit/'date_component_hypothesis.md').open('x',encoding='utf-8') as f:
        f.write(f'''# 日期分量模式檢驗（非更正規則）

候選運算：先將 data_date 減4天，再錯誤保留原 data_date 的 year/month，只取減4後的 day。
在 {len(rows)} 個 mismatch 中，{counts['pattern_matched']} 筆符合，{counts['pattern_not_matched']} 筆不符合。
這把 -4 與同月 +24/+26/+27 模式用一個可驗證規則連結；不代表已找到真正的程式bug。
查現有水庫 parser 未找到對應減4日／不借月份實作，缺 DB mutation log 不能歸因。
若運算產生不存在日期，函式回 None，不替它修正成某一天。
legacy CSV 與 snapshot 的 observation_time（解析後）、storage_rate 均相同：{identical}/{len(provenance)}。
故這些欄位的異常在 CSV 匯出時即存在，不是本 session/recovery parser 新生成。
仍保留原值與 strict exclusion，不將候選bug逆運算當成真日期，亦不改蓄水資料。
''')
    print(json.dumps(result,indent=2))


if __name__=='__main__':
    main()
