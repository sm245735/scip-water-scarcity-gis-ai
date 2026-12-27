"""Archive official SpecialVal implementation; do NOT execute remote JavaScript."""
import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

URL='https://codis.cwa.gov.tw/Common/global.js?06231715'


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args()
    a.output.mkdir(parents=True,exist_ok=False)
    meta=dict(url=URL,accessed_utc=datetime.now(timezone.utc).isoformat(),publication_date=None)
    with urlopen(URL,timeout=60) as response:
        raw=response.read(2_000_001)
        meta.update(http_status=response.status,final_url=response.url)
    if len(raw)>2_000_000:
        raise ValueError('Oversized asset')
    with (a.output/'global.js').open('xb') as f:
        f.write(raw)
    text=raw.decode('utf-8-sig')
    required=['function SpecialVal(', "value[v + 'f'] > 0", "mark_text = '<em>*</em>'", 'return mark_text + round(value, prec)']
    meta.update(sha256=hashlib.sha256(raw).hexdigest(),bytes=len(raw),
                expected_patterns_present={term:term in text for term in required})
    with (a.output/'manifest.json').open('x',encoding='utf-8') as f:
        json.dump(meta,f,ensure_ascii=False,indent=2)
    if not all(meta['expected_patterns_present'].values()):
        raise ValueError('Frontend changed; review original before interpreting')
    with (a.output/'cwa_star_official_evidence.md').open('x',encoding='utf-8') as f:
        f.write('''# 新增官方機器實作證據：SpecialVal

URL: https://codis.cwa.gov.tw/Common/global.js?06231715
來源標題：CODiS 公開前端 Common/global.js（不是正式觀測規範文件）。
發布日：未提供／未知；access time 與 SHA256 詳見 manifest.json。
本檔由既有官方 StationData HTML 的 script src 定位，不是第三方說法。

## 可直接核對的行為（paraphrase）

SpecialVal 遍歷要顯示的欄位；當 show_mark_empty 開啟且該欄位名稱附加 f
的屬性大於0，就把標記設為 `<em>*</em>`。一般數值最後輸出標記加四捨五入的值。
配合官方既有UI字典 `mark_empty = 缺漏值註記*`，已直接驗證官方顯示程式
如何把這個 flag 轉為星號前綴。正旗標時顯示星號，不是本專案 parser 生成。

## 不能由此推出

- f 屬性大於0不等於『恰缺 f 小時』；其單位、粒度與後端定義未從此檔得到。
- 星號 numeric 不等於完整觀測，也不能直接指定22/24為可用門檻。
- 當開關關閉時，缺漏數值可能顯示為無星號，故「無星號」本身也不保證完整。
  本次沒有修改下載開關；既有來源應保留顯示設定未知的 provenance 限制。
- 這不是所有歷史版本或所有站別日統計方法的規範證明。
- 尚未找到公開PDF完整明文星號規則；不得忽略已找到的官方UI/程式證據而稱完全無官方線索。

程式亦含特殊值到 X、/、&、T 等的轉換，與 Readme 的符號表形成交叉證據。
下載原始 JS 僅保存/靜態檢視，未執行第三方程式，未修改研究 parser 或資料。
''')
    print(json.dumps(meta,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
