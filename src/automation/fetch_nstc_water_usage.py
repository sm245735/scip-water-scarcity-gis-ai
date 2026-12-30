"""國科會 G-1 逐月用水量。期間參數使用民國年月。"""
import argparse
from datetime import date
from html.parser import HTMLParser
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPCookieProcessor

URL = "https://wsts.nstc.gov.tw/STSWeb/sciencepark/ScienceParkReport.aspx?language=C&quyid=tqwater01"
GROUPS = {
    "新竹科學園區": ("hsinchu", "新竹園區"),
    "中部科學園區": ("central", "台中園區"),
    "南部科學園區": ("southern", "台南園區"),
}


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.periods = {}
        self.form = False
        self.select = None
        self.stack = []
        self.tables = []
        self.parts = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = a.get("name")
        if tag == "form":
            self.form = True
        elif self.form and tag == "input" and name:
            kind = a.get("type", "").lower()
            if kind == "hidden" or (kind == "checkbox" and "checked" in a):
                self.fields[name] = a.get("value", "on" if kind == "checkbox" else "")
        elif self.form and tag == "select":
            self.select = name
        elif tag == "option" and self.select and re.fullmatch(r"\d{3,5}", a.get("value", "")):
            value = int(a["value"])
            if 1 <= value % 100 <= 12:
                self.periods.setdefault(self.select, {})[value] = a["value"]
        if tag == "table":
            if self.stack:
                self.stack[-1]["nested"] = True
            self.stack.append(dict(rows=[], nested=False, cell=False))
        elif self.stack and tag == "tr":
            self.stack[-1]["rows"].append([])
        elif self.stack and tag in ("th", "td") and self.stack[-1]["rows"]:
            self.stack[-1]["rows"][-1].append("")
            self.stack[-1]["cell"] = True

    def handle_data(self, data):
        self.parts.append(data)
        if self.stack and self.stack[-1]["cell"]:
            self.stack[-1]["rows"][-1][-1] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = False
        elif tag == "select":
            self.select = None
        elif tag == "table" and self.stack:
            table = self.stack.pop()
            if not table["nested"]:
                self.tables.append(table["rows"])
        elif self.stack and tag in ("td", "th", "tr"):
            self.stack[-1]["cell"] = False
        if tag in ("br", "tr", "p", "div", "table"):
            self.parts.append("\n")

    def query(self, start=None, end=None):
        names = {n.split("$")[-1]: n for n in self.periods}
        b, e = names["ddlData_PeriodBQ"], names["ddlData_PeriodEQ"]
        end = end if end is not None else max(self.periods[e])
        if start is None:
            target = (end // 100 - 2) * 12 + 1
            start = min((p for p in self.periods[b] if p <= end),
                        key=lambda p: abs(p // 100 * 12 + p % 100 - target))
        if start > end or start not in self.periods[b] or end not in self.periods[e]:
            raise ValueError("無效的國科會查詢期間")
        fields = dict(self.fields)
        fields.update({b: self.periods[b][start], e: self.periods[e][end],
                       "ctl00$holderMain$btnQuery": "製作統計表"})
        return fields, start, end


def normalize(s):
    return re.sub(r"\s+", "", s).replace("臺", "台")


def apply_notes(rows, text):
    sites = {normalize(r["sub_park_name"]): r["park_id"] for r in rows}
    notes = {}
    amounts = {}
    for match in re.finditer(r"[^。\n]*園區\s*\d+\s*年\s*\d+\s*月\s*用水量[^。\n]*再生水[^。\n]*。?", text):
        raw = match.group().strip()
        line = normalize(raw)
        period = re.search(r"(\d{2,3})年(\d{1,2})月", line)
        if not period:
            continue
        when = int(period[1]) * 100 + int(period[2])
        prefix = line[:period.start()]
        names = [n for n in sites if n.removesuffix("園區") in prefix]
        for name in names:
            notes.setdefault(sites[name], []).append(raw)
            # 聯合備註僅採括號內各基地明細，避免重複計入合計。
            body = line[period.end():]
            if len(names) > 1:
                body = next((part for part in re.split(r"[（(、，]", body)
                             if name.removesuffix("園區") in part), "")
            amount = re.search(r"([\d,]+(?:\.\d+)?)CMD", body, re.I)
            if amount:
                amounts[name, when] = float(amount[1].replace(",", ""))
    for row in rows:
        row["reclaimed_note"] = "\n".join(dict.fromkeys(notes.get(row["park_id"], []))) or None
        key = normalize(row["sub_park_name"]), row["roc_year"] * 100 + row["month"]
        row["reclaimed_cmd"] = amounts.get(key)


def parse_report(html, start=0, end=99999):
    page = Page(html)
    text = "".join(page.parts)
    release = re.search(r"資料發行日期[:：](\d{4})/(\d{1,2})/(\d{1,2})", normalize(text))
    released = date(*map(int, release.groups())) if release else None
    rows = []
    for table in page.tables:
        content = normalize("".join("".join(cells) for cells in table))
        if not all(word in content for word in ("全體平均", "新竹園區", "台南園區")):
            continue
        group = site = None
        for cells in table:
            cells = [re.sub(r"\s+", "", c) for c in cells]
            if len(cells) not in (14, 15, 16):
                continue
            if len(cells) == 16:
                group = cells[0]
            if len(cells) >= 15:
                site = cells[-15]
            year = re.fullmatch(r"(?:民國)?(\d{2,3})年?", cells[-14])
            if not year or group not in GROUPS or not site or site in ("全體平均", "平均", "合計", "小計"):
                continue
            park, main = GROUPS[group]
            roc = int(year[1])
            for month, cell in enumerate(cells[-13:-1], 1):
                if not start <= roc * 100 + month <= end:
                    continue
                value = cell.replace(",", "")
                rows.append(dict(park_id=park, park_group=group, sub_park_name=site,
                                 is_main_site=normalize(site) == main, roc_year=roc, ad_year=roc+1911,
                                 month=month, period_month=date(roc+1911, month, 1),
                                 usage_cmd=float(value) if re.fullmatch(r"\d+(?:\.\d+)?", value) else None,
                                 release_date=released, source_url=URL))
        break
    if {r["park_id"] for r in rows if r["usage_cmd"] is not None} != {p for p, _ in GROUPS.values()}:
        raise ValueError("G-1 報表缺少三區用水資料")
    apply_notes(rows, text)
    return rows


def fetch(start, end):
    import requests

    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 thesis-automation/1.0"})
    resp1 = session.get(URL, timeout=30)
    resp1.raise_for_status()
    fields, start, end = Page(resp1.text).query(start, end)
    resp2 = session.post(URL, data=fields, timeout=30)
    resp2.raise_for_status()
    return parse_report(resp2.text, start, end)


def summary(rows):
    latest = max(r["period_month"] for r in rows if r["usage_cmd"] is not None)
    current = [r for r in rows if r["period_month"] == latest]

    def totals(field):
        return {p: sum(r[field] or 0.0 for r in current if r["park_id"] == p)
                for p, _ in GROUPS.values()}

    return dict(release_date=rows[0]["release_date"], latest_period=latest,
                rows_upserted=len(rows), by_park_latest=totals("usage_cmd"),
                reclaimed_latest=totals("reclaimed_cmd"))


def save(rows, details):
    host = os.getenv("PGHOST", "").strip()
    cmd = (["psql", "-h", host, "-p", os.getenv("PGPORT", "5432"), "-U", os.getenv("PGUSER", "thesis"),
            "-d", os.getenv("PGDATABASE", "thesis_recovery")] if host else
           ["docker", "exec", "-i", "thesis-recovery-db-1", "psql", "-U", "thesis", "-d", "thesis_recovery"])
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")

    def ddl(table):
        pos = schema.index("CREATE TABLE IF NOT EXISTS automation." + table + " (")
        return schema[pos:schema.index(";", pos)+1]

    index = schema.index("CREATE INDEX IF NOT EXISTS idx_nstc_water_park_period ")
    columns = ", ".join(rows[0])
    updates = ", ".join(f"{k}=EXCLUDED.{k}" for k in rows[0]
                        if k not in ("park_id", "sub_park_name", "period_month"))

    def literal(obj):
        return json.dumps(obj, ensure_ascii=False, default=str).replace("'", "''")

    sql = f"""
    BEGIN;
    SET LOCAL standard_conforming_strings = on;
    CREATE SCHEMA IF NOT EXISTS automation;
    {ddl('crawl_runs')}
    {ddl('nstc_park_water_usage')}
    {schema[index:schema.index(';', index)+1]}
    INSERT INTO automation.nstc_park_water_usage ({columns})
    SELECT {columns} FROM json_populate_recordset(NULL::automation.nstc_park_water_usage, '{literal(rows)}')
    ON CONFLICT (park_id, sub_park_name, period_month) DO UPDATE SET {updates}, fetched_at=now();
    INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details)
    VALUES ('fetch_nstc_water_usage', clock_timestamp(), 'success', {len(rows)}, '{literal(details)}');
    COMMIT;
    """
    subprocess.run(cmd + ["-X", "-v", "ON_ERROR_STOP=1", "-q"], input=sql, text=True,
                   encoding="utf-8", timeout=120, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=int)
    parser.add_argument("--end", type=int)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    rows = fetch(args.start, args.end)
    details = summary(rows)
    if args.dry_run:
        details.update(rows_parsed=len(rows), rows_upserted=0)
    else:
        save(rows, details)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps(details, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
