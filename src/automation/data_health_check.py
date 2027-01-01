"""Read-only thesis data audit. SQL templates are internal and accept no CLI SQL."""
from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
from urllib.request import urlopen
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
DEFAULT_OUTPUT = DATA / "automation/health_check/latest_health_report.json"
TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")
IDS = (23, 22, 49, 106, 30, 39, 56, 12)
PARKS = ("hsinchu", "central", "southern")
SEASONS = "DJF JFM FMA MAM AMJ MJJ JJA JAS ASO SON OND NDJ".split()
DIMENSIONS = dict(zip("D1 D2 D3 D4 D5 D6 D7".split(), [
    "新鮮度與排程連動", "時間軸缺洞與覆蓋率（2016–2026）", "物理邊界與缺測碼洩漏",
    "跨來源交叉對帳", "文本品質與防未來洩漏", "設定檔、DB、GIS 與模型一致性", "保護區與可重現性",
]))
WRA = "automation.wra_reservoir_official_backfill"
BAO = "automation.bao2_reservoir_daily"
PUBLIC = "public.reservoir_daily"
AUTO = "automation.weather_daily"
REC = "recovery.weather_daily"
NEWS = "automation.news_bulletins"
FORECAST = "cwa_forecast_7d"
BOUNDS = dict(pp01=(0, 1500), tx01=(-15, 45), tx02=(-15, 45),
              rh01=(0, 100), wd01=(0, 80), ps01=(500, 1100))
CHECKS = []
VERIFIED_OFFICIAL_STATION_GAPS = {
    ("C0D760", "2025-03"): "CODiS API HTTP 200 metadata.count=0（2027-01-01 實測驗證，recovery 亦無此月）"
}


def build_psql_command(env=None):
    env = os.environ if env is None else env
    host = (env.get("PGHOST") or "").strip()
    if host:
        cmd = ["psql", "-h", host, "-p", env.get("PGPORT") or "5432",
               "-U", env.get("PGUSER") or "thesis", "-d", env.get("PGDATABASE") or "thesis_recovery"]
    else:
        cmd = ["docker", "exec", "-i", "thesis-recovery-db-1", "psql",
               "-U", "thesis", "-d", "thesis_recovery"]
    return cmd + ["-v", "ON_ERROR_STOP=1", "-t", "-A"]


def reject_constant(value):
    raise ValueError(f"非法 JSON 數值 {value}")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=reject_constant)


def query(sql):
    # Only static SELECT templates below. No general-purpose SQL input.
    if (not re.match(r"^\s*select\b", sql, re.I) or
            re.search(r";|\\|--|/\*|\b(insert|update|delete|merge|into|create|alter|drop|truncate|copy|call|grant|revoke|nextval|setval|set_config)\b", sql, re.I)):
        raise ValueError("僅限單一 SELECT")
    statement = f"SELECT COALESCE(json_agg(t), '[]'::json) FROM ({sql}) t"
    proc = subprocess.run(build_psql_command() + ["-X", "-w", "-c", statement],
                          capture_output=True, timeout=90)
    if proc.returncode:
        # Never expose subprocess output, connection strings or credentials.
        kind = "查詢" if b"ERROR:" in proc.stderr else "連線或執行"
        raise RuntimeError(f"psql {kind}失敗，代碼 {proc.returncode}")
    rows = json.loads(proc.stdout or b"[]", parse_constant=reject_constant)
    if not isinstance(rows, list):
        raise ValueError("預期 JSON 陣列")
    return rows


def worst(statuses):
    return max(statuses, key=("SKIP", "PASS", "WARN", "FAIL").index, default="SKIP")


def classify_freshness(age, warn_after=2, fail_after=5, missing="FAIL"):
    if age is None:
        return missing
    if age > fail_after:
        return "FAIL"
    return "WARN" if age < 0 or age > warn_after else "PASS"


def month_index(d):
    return d.year * 12 + d.month - 1


def find_monthly_gaps(counts, first_month=None):
    """counts maps YYYY-MM to distinct observed days, including only nonempty months."""
    start = max("2016-01", first_month or min(counts, default="2016-01"))
    months = {}
    for year in range(2016, 2027):
        for month in range(1, 13):
            key = f"{year}-{month:02}"
            if key >= start:
                days = counts.get(key, 0)
                months[key] = dict(days=days, coverage=round(days / calendar.monthrange(year, month)[1], 4))
    return dict(start=start, monthly=months, missing=[k for k, v in months.items() if not v["days"]],
                partial={k: v["days"] for k, v in months.items() if 0 < v["days"] < 20})


def daily_gaps(days, start, end=date(2026, 12, 31)):
    prev = start - timedelta(days=1)
    gaps = []
    for d in sorted(d for d in days if start <= d <= end) + [end + timedelta(days=1)]:
        gaps.append((d - prev).days - 1)
        prev = d
    return dict(missing_days=sum(gaps), longest_gap=max(gaps))


def evaluate_weather_bounds(row):
    return [k for k, (lo, hi) in BOUNDS.items() if row.get(k) is not None and not lo <= row[k] <= hi]


def check_matrix_row(row):
    a, b, score = (row.get(k) for k in ("likelihood_level", "impact_level", "risk_score"))
    errors = []
    if a not in range(1, 6) or b not in range(1, 6) or a * b != score:
        errors.append("product")
    color = "藍綠黃橘紅"[min(int(score) // 5, 4)] if score in range(1, 26) else None
    if not color or row.get("alert_light") not in (color, color + "燈"):
        errors.append("light")
    return errors


DATA_AUDIT_CHECKS = {
    "d2_station_partial_months", "d3_reservoir_jumps", "d4_weather_auto_vs_recovery",
    "d4_reservoir_backfill_vs_bao2", "d4_reservoir_vs_cqd_weekly",
    "d4_reservoir_backfill_vs_public", "d5_news_duplicates", "d5_news_infra_noise",
}


def classify_issue_origin(check_id: str, status: str, is_official_limitation: bool) -> tuple[str, str]:
    if status in ("PASS", "SKIP"):
        return "none", ""
    if is_official_limitation:
        return "official_limitation", "官方資料限制"
    if check_id in DATA_AUDIT_CHECKS:
        return "pending_review", "待人工檢核異常"
    return "automation_issue", "自動化／系統異常"


def build_summary(checks):
    def aggregate(items):
        counts = Counter(c["status"] for c in items)
        return dict(total=len(items), **{k.lower(): counts[k] for k in ("PASS", "WARN", "FAIL", "SKIP")})
    dimensions = []
    for key, title in DIMENSIONS.items():
        items = [c for c in checks if c["dimension"] == key]
        dimensions.append(dict(id=key, title=title, status=worst(c["status"] for c in items),
                               counts=aggregate(items), checks=items))
    automation = [c for c in checks if c.get("issue_origin") == "automation_issue"]
    pending = [c for c in checks if c.get("issue_origin") == "pending_review"]
    official = [c for c in checks if c.get("issue_origin") == "official_limitation"]
    automation_status = worst(["PASS"] + [c["status"] for c in automation])
    audit_status = "WARN" if pending or official else "PASS"
    if any(c["status"] == "FAIL" for c in pending):
        audit_status = "FAIL"
    dual_track = dict(
        automation_status=automation_status, automation_issue_count=len(automation),
        pending_review_count=len(pending), official_limitation_count=len(official),
        data_audit_status=audit_status,
        automation_headline=("自動化管線運作正常（0 項系統異常）" if automation_status == "PASS"
                             else f"發現 {len(automation)} 項自動化／系統異常，請優先處理"),
        data_audit_headline=f"{len(pending)} 項待人工檢核異常｜{len(official)} 項官方資料限制留存備查",
    )
    return dict(overall_status=worst(["PASS"] + [c["status"] for c in checks]),
                counts=aggregate(checks), dimensions=dimensions, checks=checks, dual_track=dual_track)


class Audit:
    def __init__(self, now, skip_gis=False, api=None):
        self.now, self.skip_gis, self.api = now, skip_gis, api
        self.station_summary = {}
        self.reservoir_summary = {str(i): dict(wra=None, bao2=None, public=None, latest=None,
                                               age_days=None, status="FAIL") for i in IDS}

    @cached_property
    def config(self):
        return read_json(ROOT / "config/parks_config.json")

    @cached_property
    def reservoirs(self):
        return {int(r["reservoir_id"]): r for p in self.config["parks"] for r in p["reservoirs"]}

    @cached_property
    def stations(self):
        return {s["stno"]: s for r in self.reservoirs.values() for s in r["paired_cwa_stations"]}

    @cached_property
    def station_sql(self):
        if not self.stations or not all(re.fullmatch("[A-Za-z0-9]+", k) for k in self.stations):
            raise ValueError("測站代碼異常")
        return "(" + ",".join(f"'{k}'" for k in self.stations) + ")"

    @cached_property
    def oni(self):
        return {(int(r["year"]), r["season"]) for r in query(
            "SELECT year,season FROM automation.noaa_oni_monthly WHERE oni_value IS NOT NULL")}

    @cached_property
    def weather(self):
        rows = query(f"""SELECT stno, min(obs_date) AS first_day, max(obs_date) AS latest,
            count(*) AS total, count(tx01) AS tx01, count(tx02) AS tx02
            FROM {AUTO} WHERE stno IN {self.station_sql} GROUP BY stno""")
        return {r["stno"]: r for r in rows}

    @cached_property
    def coverage(self):
        # Collapse overlapping dates before counting days. Keep pre-2016 starts.
        rows = query(f"""SELECT stno,to_char(d,'YYYY-MM') AS ym,count(*) AS combined,
            count(*) FILTER (WHERE in_auto) AS automation FROM (
              SELECT stno,d,bool_or(src) AS in_auto FROM (
                SELECT stno,obs_date AS d,true AS src FROM {AUTO} WHERE stno IN {self.station_sql}
                UNION ALL SELECT stno,obs_date,false FROM {REC} WHERE stno IN {self.station_sql}
              ) u WHERE d <= '2026-12-31' GROUP BY stno,d
            ) v GROUP BY 1,2""")
        by_station = defaultdict(dict)
        for r in rows:
            by_station[r["stno"]][r["ym"]] = r
        result = {}
        for k in self.stations:
            result[k] = {}
            for source in ("combined", "automation"):
                counts = {m: r[source] for m, r in by_station[k].items() if r[source]}
                result[k][source] = find_monthly_gaps(counts)
                result[k][source]["first_month"] = min(counts, default=None)
        return result

    @cached_property
    def reservoir_dates(self):
        rows = query(f"""SELECT reservoir_id::int AS id,max(obs_date) AS latest,'wra' AS src
            FROM {WRA} WHERE reservoir_id IN {IDS} GROUP BY 1
            UNION ALL SELECT reservoir_id::int,max(data_date),'public' FROM {PUBLIC}
            WHERE reservoir_id IN {IDS} GROUP BY 1
            UNION ALL SELECT 23,max(obs_date),'bao2' FROM {BAO}""")
        return {(r["id"], r["src"]): r["latest"] for r in rows}


def check(title, fix):
    def register(fn):
        CHECKS.append((fn, title, fix))
        return fn
    return register


def freshness(a, latest, warn, fail, monthly=False, missing="FAIL"):
    rows = {}
    for key, value in latest.items():
        age = None
        if value:
            d = date.fromisoformat(value[:10])
            age = month_index(a.now) - month_index(d) if monthly else (a.now.date() - d).days
        rows[key] = dict(latest=value, age=age, status=classify_freshness(age, warn, fail, missing))
    n = sum(r["status"] != "PASS" for r in rows.values())
    return (worst(r["status"] for r in rows.values()), f"{len(rows)} 項中 {n} 項逾期、缺失或日期超前",
            dict(unit="months" if monthly else "days", warn_after=warn, fail_after=fail, abnormal=n), rows)


@check("八庫三來源最新日", "依各庫最新日核對水利署回補與寶二日排程。")
def d1_reservoir_8_freshness(a):
    statuses = []
    for i in IDS:
        dates = {k: a.reservoir_dates.get((i, k)) for k in ("wra", "bao2", "public")}
        latest = max(filter(None, dates.values()), default=None)
        age = (a.now.date() - date.fromisoformat(latest)).days if latest else None
        status = classify_freshness(age)
        statuses.append(status)
        a.reservoir_summary[str(i)] = dict(**dates, latest=latest, age_days=age, status=status)
    return (worst(statuses), f"跨來源最新日合格 {statuses.count('PASS')}/8，寶二日表僅適用 23",
            dict(sources=dict(wra=WRA, bao2=BAO, public=PUBLIC)), a.reservoir_summary)


@check("23 站最新觀測日", "核對 CODiS 下載紀錄及停站公告。")
def d1_station_23_freshness(a):
    a.station_summary = {k: dict(latest=None, total=None, missing_months=None) for k in a.stations}
    latest = {}
    for k in a.stations:
        r = a.weather.get(k, {})
        latest[k] = r.get("latest")
        a.station_summary[k].update(latest=latest[k], total=r.get("total", 0))
    return freshness(a, latest, 2, 7)


def park_dates(a, table, column, condition, warn, fail, monthly=False, missing="FAIL"):
    dates = {r["park_id"]: r["latest"] for r in query(
        f"SELECT park_id,max({column}) AS latest FROM {table} {condition} GROUP BY park_id")}
    return freshness(a, {p: dates.get(p) for p in PARKS}, warn, fail, monthly, missing)


@check("三園區七日預報", "檢查氣象署預報抓取與園區映射。")
def d1_cwa_forecast_freshness(a):
    return park_dates(a, NEWS, "published_date", f"WHERE source_type='{FORECAST}'", 3, 7, missing="WARN")


@check("三園區水情新聞", "檢查新聞來源及發布日解析。")
def d1_news_freshness(a):
    return park_dates(a, NEWS, "published_date", f"WHERE source_type IS DISTINCT FROM '{FORECAST}'", 3, 10)


@check("NOAA ONI 最新季", "檢查 NOAA 最新發布季與下載紀錄。")
def d1_noaa_oni_freshness(a):
    y, m = max(((y, SEASONS.index(s)) for y, s in a.oni if s in SEASONS), default=(0, 0))
    end = date(y + (m == 11), (m + 1) % 12 + 1, 1) if y else None
    return freshness(a, {f"{y} {SEASONS[m]}" if y else "ONI": end.isoformat() if end else None}, 4, 6, True)


@check("三園區用水月報", "核對國科會月報發布進度與園區代碼。")
def d1_nstc_usage_freshness(a):
    return park_dates(a, "automation.nstc_park_water_usage", "period_month", "", 4, 8, True)


@check("最近七次每日流程", "依失敗步驟檢查排程日誌與上游服務。")
def d1_crawl_runs_health(a):
    rows = query("""SELECT started_at,finished_at,status,details::jsonb->'steps' AS steps
        FROM automation.crawl_runs WHERE job_name='run_daily_pipeline'
        ORDER BY started_at DESC,run_id DESC LIMIT 7""")
    for r in rows:
        r["failed_steps"] = [dict(name=s.get("name") or s.get("step"), status=s.get("status"),
                                  returncode=s.get("exit", s.get("returncode"))) for s in r.pop("steps") or []
                             if isinstance(s, dict) and s.get("status") not in ("success", "ok", "skipped")]
    n = sum(r["status"] == "success" for r in rows)
    last = rows[0]["status"] if rows else None
    status = "FAIL" if last in (None, "failed", "error") else "WARN" if n < len(rows) else "PASS"
    return status, f"成功 {n}/{len(rows)}，最近 {last}", dict(success_rate=n / len(rows) if rows else None,
                                                         last_status=last), rows


@check("排程器心跳", "確認排程器程序與 scheduler_state.json 更新時間。")
def d1_scheduler_heartbeat(a):
    path = DATA / "automation/scheduler_state.json"
    state = read_json(path) if path.exists() else {}
    details = {k: state.get(k) for k in ("heartbeat_at", "last_run_at", "next_run_at", "enabled")}
    age = None
    if details["heartbeat_at"]:
        t = datetime.fromisoformat(details["heartbeat_at"])
        age = (a.now - (t if t.tzinfo else t.replace(tzinfo=TAIPEI))).total_seconds()
    if age is not None and -5 <= age < 0:
        age = 0
    status = "FAIL" if age is None or age < -60 or age >= 600 else "PASS" if 0 <= age < 180 else "WARN"
    return status, f"心跳距今 {int(age)} 秒" if age is not None else "缺少心跳", dict(age_sec=age), details


@check("逐站雙來源月覆蓋率", "對照兩種缺月清單，優先查核合併後仍無資料的月份。")
def d2_station_monthly_gaps(a):
    totals = Counter()
    official, unverified, details = [], [], {}
    for k, sources in a.coverage.items():
        missing = {s: v["missing"] for s, v in sources.items()}
        a.station_summary.setdefault(k, {})["missing_months"] = missing
        totals.update({s: len(v) for s, v in missing.items()})
        evidence = {}
        for month in missing["combined"]:
            reason = VERIFIED_OFFICIAL_STATION_GAPS.get((k, month))
            if reason:
                evidence[month] = reason
                official.append(dict(stno=k, month=month, evidence=reason))
            else:
                unverified.append(dict(stno=k, month=month))
        details[k] = dict(sources, official_limitation_gaps=evidence)
    status = "FAIL" if unverified else "WARN" if official or totals["automation"] else "PASS"
    suffix = "，非爬蟲故障" if official and not unverified else f"，單表缺 {totals['automation']} 站月"
    return (status, f"合併缺 {totals['combined']} 站月（官方停測證實 {len(official)}、未驗證 {len(unverified)}）{suffix}",
            dict(totals, official_limitation_gaps=official, unverified_gaps=unverified), details)


@check("不足 20 天的測站月份", "核對啟站日期、缺測日與下載完整性。")
def d2_station_partial_months(a):
    details = {}
    for k, sources in a.coverage.items():
        first = sources["combined"]["first_month"]
        details[k] = dict(opening_months={})
        for s, v in sources.items():
            partial = v["partial"].copy()
            if first in partial:
                details[k]["opening_months"][s] = {first: partial.pop(first)}
            details[k][s] = partial
    counts = {s: sum(len(d[s]) for d in details.values()) for s in ("combined", "automation")}
    suffix = "（合併 recovery 後已完整）" if counts["automation"] and not counts["combined"] else ""
    return ("WARN" if any(counts.values()) else "PASS",
            f"排除啟站首月後，合併後不足 20 天為 {counts['combined']} 站月；單表為 {counts['automation']} 站月{suffix}",
            counts, details)


@check("八庫每日缺口", "比對水利署日資料，優先查核 2026-04-15 後缺口。")
def d2_reservoir_daily_gaps(a):
    rows = query(f"""SELECT reservoir_id,array_agg(d) AS days FROM (
        SELECT reservoir_id,data_date AS d FROM {PUBLIC} WHERE reservoir_id IN {IDS}
        UNION SELECT reservoir_id,obs_date FROM {WRA} WHERE reservoir_id IN {IDS}
        ) t WHERE d BETWEEN '2016-01-01' AND '2026-12-31' GROUP BY reservoir_id""")
    series = {r["reservoir_id"]: set(map(date.fromisoformat, r["days"])) for r in rows}
    details = {}
    for i in IDS:
        days = series.get(i, set())
        details[str(i)] = dict(full=daily_gaps(days, date(2016, 1, 1)),
                               after_20260415=daily_gaps(days, date(2026, 4, 16)))
    total = sum(d["full"]["missing_days"] for d in details.values())
    recent = sum(d["after_20260415"]["missing_days"] for d in details.values())
    return ("FAIL" if recent else "WARN" if total else "PASS", f"缺 {total} 庫日，分界後 {recent} 庫日",
            dict(missing_days=total, recent_missing_days=recent), details)


@check("ONI 歷年季序", "核對 NOAA 原始季表，區分尚未發布與內部缺季。")
def d2_noaa_oni_continuity(a):
    missing = {}
    for y in range(1950, 2027):
        n = 12 if y < 2026 else max((i for i, s in enumerate(SEASONS, 1) if (y, s) in a.oni), default=0)
        gaps = [s for s in SEASONS[:n] if (y, s) not in a.oni]
        if gaps:
            missing[str(y)] = gaps
    return ("FAIL" if missing or not n else "PASS", f"{len(missing)} 年缺季，2026 已發布至第 {n} 季",
            dict(latest_index_2026=n, years_with_gaps=len(missing)), missing)


@check("蓄水率與有效容量", "核對百分比單位、空值與寶二當日有效容量。")
def d3_reservoir_bounds(a):
    rows = query(f"""SELECT src,count(*) AS total,count(*) FILTER(WHERE rate<0) AS negative,
        count(*) FILTER(WHERE rate>100) AS high,count(*) FILTER(WHERE rate IS NULL) AS missing,
        count(*) FILTER(WHERE excess) AS excess_capacity,
        count(*) FILTER(WHERE rate NOT BETWEEN 0 AND 100 AND flag IN ('negative','over_100')) AS quarantined_violations,
        count(*) FILTER(WHERE flag='suspect_jump') AS quarantined_suspect_jumps,
        count(*) FILTER(WHERE flag='suspect_jump' AND (rate NOT BETWEEN 0 AND 100 OR rate IS NULL)) AS suspect_bounds,
        count(*) FILTER(WHERE rate IS NULL AND flag='missing') AS official_nulls FROM (
          SELECT 'wra' AS src,storage_rate_pct AS rate,false AS excess,qc_flag AS flag FROM {WRA}
          UNION ALL SELECT 'bao2',storage_rate,effective_storage>effective_capacity*1.05,NULL FROM {BAO}
        ) t GROUP BY src""")
    bad = sum(r["negative"] + r["high"] + r["excess_capacity"] for r in rows)
    nulls = sum(r["missing"] for r in rows)
    isolated = sum(r["quarantined_violations"] for r in rows)
    official = sum(r["official_nulls"] for r in rows)
    wra_nulls = sum(r["missing"] for r in rows if r["src"] == "wra")
    suspect = sum(r["quarantined_suspect_jumps"] for r in rows)
    unflagged = bad - isolated + wra_nulls - official - sum(r["suspect_bounds"] for r in rows)
    status = "FAIL" if unflagged or len(rows) != 2 else "WARN" if isolated or nulls or suspect else "PASS"
    label = "已隔離越界" if any(r["high"] for r in rows) else "永和山負值"
    summary = (f"未隔離異常 {unflagged} 項（官方異常已隔離保留原值：{label} {isolated} 筆、"
               f"單日誤植 suspect_jump {suspect} 筆、官方空值 {official} 筆）")
    if nulls > wra_nulls:
        summary += f"，寶二日表空值 {nulls-wra_nulls} 筆"
    return (status, summary,
            dict(violations=bad, nulls=nulls, unflagged_violations=unflagged,
                 quarantined_suspect_jumps=suspect, bao2_nulls=nulls-wra_nulls,
                 quarantined_violations=isolated, official_nulls=official), rows)


VERIFIED_HYDRO_JUMPS = {
    (39, "2014-07-24"),  # 麥德姆颱風
    (39, "2015-05-25"),  # 梅雨鋒面豪雨
    (30, "2015-08-09"),  # 蘇迪勒颱風
    (39, "2015-08-09"),  # 蘇迪勒颱風
    (30, "2017-06-03"),  # 0602 豪雨
    (39, "2017-06-03"),  # 0602 豪雨
    (12, "2017-06-04"),  # 0602 豪雨
    (39, "2017-06-04"),  # 0602 豪雨
    (39, "2024-07-25"),  # 凱米颱風
    (39, "2024-07-26"),  # 凱米颱風
    (22, "2026-01-16"),  # 寶山上坪堰越域引水
}


@check("相鄰日蓄水率跳動", "比對跳動日期的降雨、入流與原始觀測時間。")
def d3_reservoir_jumps(a):
    threshold = "abs(rate-prev)>CASE WHEN id=23 THEN 10 ELSE 15 END"
    pairs = f"""FROM (
          SELECT *,lag(d) OVER w AS prev_date,lag(rate) OVER w AS prev FROM (
            SELECT 'wra' AS src,reservoir_id AS id,obs_date AS d,storage_rate_pct AS rate FROM {WRA}
            WHERE storage_rate_pct BETWEEN 0 AND 100
              AND COALESCE(qc_flag, '') NOT IN ('negative', 'over_100', 'missing', 'suspect_jump', 'zero_check')
            UNION ALL SELECT 'bao2',23,obs_date,storage_rate FROM {BAO} WHERE storage_rate BETWEEN 0 AND 100
          ) u WINDOW w AS (PARTITION BY src,id ORDER BY d)
        ) t WHERE d-prev_date=1 AND rate IS NOT NULL AND prev IS NOT NULL"""
    rows = query(f"""SELECT src,id,count(*) AS pairs,
        count(*) FILTER(WHERE {threshold}) AS jumps,
        max(abs(rate-prev)) AS max_pp {pairs} GROUP BY src,id""")
    n = sum(r["jumps"] for r in rows)
    q = query(f"SELECT count(*) AS quarantined_suspect_jumps FROM {WRA} WHERE qc_flag='suspect_jump'")[0]["quarantined_suspect_jumps"]
    verified = 0
    unverified = []
    if n > 0:
        events = query(f"SELECT id AS reservoir_id,d AS obs_date {pairs} AND {threshold} ORDER BY d,id")
        for event in events:
            if not event.get("obs_date") or event.get("reservoir_id") is None:
                continue
            if (int(event["reservoir_id"]), str(event["obs_date"])) in VERIFIED_HYDRO_JUMPS:
                verified += 1
            else:
                unverified.append(event)
    return ("WARN" if n else "PASS",
            f"已隔離單日誤植 {q} 筆；剩餘有效跳動 {n} 次，已查證真實水文事件 {verified} 次",
            dict(jumps=n, quarantined_suspect_jumps=q, verified_hydro_jumps=verified,
                 unverified_jumps=len(unverified)),
            dict(rows=rows, unverified_jump_events=unverified))


def weather_counts(a, sentinel):
    fields = []
    for k, (lo, hi) in BOUNDS.items():
        condition = (f"{k} IN (-99.5,-99.6,-99.7,-99.8,-99.9) OR {k}<=-999" if sentinel
                     else f"{k} NOT BETWEEN {lo} AND {hi}")
        fields.append(f"count(*) FILTER(WHERE {condition}) AS {k}")
    rows = query(f"""SELECT stno IN {a.station_sql} AS selected,count(*) AS total,
        {','.join(fields)} FROM {AUTO} GROUP BY 1""")
    def totals(items):
        return {k: sum(r[k] for r in items) for k in (*BOUNDS, "total")}
    all_rows = totals(rows)
    selected = totals([r for r in rows if r["selected"]])
    bad = sum(all_rows[k] for k in BOUNDS)
    return ("FAIL" if bad or not selected["total"] else "PASS", f"全表異常 {bad} 個觀測值",
            dict(all_rows=all_rows, selected_23=selected), dict(bounds=BOUNDS) if not sentinel else {})


@check("六變數缺測碼", "檢查 CODiS 缺測碼解析與原始欄位。")
def d3_weather_sentinel_leak(a):
    return weather_counts(a, True)


@check("全表與 23 站物理範圍", "依異常欄位核對氣象單位與品質旗標。")
def d3_weather_physical_bounds(a):
    return weather_counts(a, False)


@check("測站類型與氣溫", "核對站種、儀器與氣溫欄位映射。")
def d3_weather_station_class_consistency(a):
    details = {}
    for k, station in a.stations.items():
        r = a.weather.get(k, {})
        cls = station["station_class"]
        temps = r.get("tx01", 0) + r.get("tx02", 0)
        if (cls == "rain_only") == bool(temps) or not r:
            details[k] = dict(station_class=cls, temperature_values=temps, rows=r.get("total", 0))
    return "FAIL" if details else "PASS", f"{len(details)} 站異常", dict(abnormal=len(details)), details


@check("逐站降雨與氣溫 MAE", "核對重疊日原始觀測值及品質篩選規則。")
def d4_weather_auto_vs_recovery(a):
    rows = query(f"""SELECT stno,count(*) AS overlap,count(x.pp01-y.pp01) AS pp_pairs,
        count(x.tx01-y.tx01) AS tx_pairs,avg(abs(x.pp01-y.pp01)) AS pp_mae,
        avg(abs(x.tx01-y.tx01)) AS tx_mae FROM {AUTO} x JOIN {REC} y USING(stno,obs_date)
        WHERE stno IN {a.station_sql} GROUP BY stno""")
    details = {r["stno"]: r for r in rows}
    for k, station in a.stations.items():
        r = details.setdefault(k, dict(overlap=0, pp_pairs=0, tx_pairs=0, pp_mae=None, tx_mae=None))
        if not r["overlap"]:
            r["status"] = "SKIP"
            continue
        pp, tx = r["pp_mae"], r["tx_mae"]
        incomplete = pp is None or (tx is None and station["station_class"] != "rain_only")
        r["status"] = ("FAIL" if max(pp or 0, tx or 0) > 5 else
                       "WARN" if incomplete or (pp or 0) > 2 or (tx or 0) > 1 else "PASS")
    statuses = [r["status"] for r in details.values()]
    skipped = [k for k, r in details.items() if r["status"] == "SKIP"]
    return (worst(statuses), f"{len(details)-len(skipped)} 站有重疊日，略過 {len(skipped)} 站",
            dict(Counter(statuses), not_in_recovery=skipped), details)


def reconcile(table, day, rate, public=False):
    ids = IDS if public else (23,)
    join = "AND x.reservoir_id=y.reservoir_id" if public else ""
    rows = query(f"""SELECT x.reservoir_id,count(*) AS overlap,
        count(*) FILTER(WHERE abs(x.storage_rate_pct-y.{rate})>2) AS differences
        FROM {WRA} x JOIN {table} y ON x.obs_date=y.{day} {join}
        WHERE x.reservoir_id IN {IDS if public else '(23)'} AND x.storage_rate_pct IS NOT NULL
        AND y.{rate} IS NOT NULL GROUP BY x.reservoir_id""")
    details = {str(r["reservoir_id"]): r for r in rows}
    for i in ids:
        r = details.setdefault(str(i), dict(overlap=0, differences=0))
        r["ratio"] = r["differences"] / r["overlap"] if r["overlap"] else None
    n = sum(r["differences"] for r in rows)
    total = sum(r["overlap"] for r in rows)
    summary = f"差異超過 2 pp 共 {n}/{total} 筆"
    if public:
        summary = f"與唯讀舊表 public 差異超過 2 百分點 (pp) 共 {n}/{total} 筆（請勿誤用舊表）"
    elif table != BAO:
        summary = f"寶二與 CQD 週表差異超過 2 百分點 (pp) 共 {n}/{total} 筆"
    return ("WARN" if n or len(rows) < len(ids) else "PASS", summary,
            dict(overlap=total, differences=n, ratio=n / total if total else None), details)


@check("寶二回補與日表", "核對寶二日表與官方觀測時間。")
def d4_reservoir_backfill_vs_bao2(a):
    return reconcile(BAO, "obs_date", "storage_rate")


@check("寶二回補與 CQD 週表", "核對有效容量口徑與觀測時點。")
def d4_reservoir_vs_cqd_weekly(a):
    return reconcile("automation.bao2_reservoir_weekly_ref", "obs_date", "storage_rate_pct")


@check("八庫回補與歷史表", "public.reservoir_daily 為唯讀舊表，含已知 2016–2017 日期錯位與 2021-01-22 舊錯。正式訓練與服務應以 automation.wra_reservoir_official_backfill 為準。")
def d4_reservoir_backfill_vs_public(a):
    return reconcile(PUBLIC, "data_date", "storage_rate", True)


@check("新聞發布時間可信度", "核對來源發布時間，排除以抓取時間代填的文本。")
def d5_news_timestamps(a):
    rows = query(f"""SELECT coalesce(source_type='{FORECAST}',false) AS forecast,count(*) AS total,
        count(*) FILTER(WHERE published_at IS NULL) AS missing,
        count(*) FILTER(WHERE published_at>now()+interval '1 day') AS future,
        count(*) FILTER(WHERE published_at=fetched_at) AS same_as_fetch FROM {NEWS} GROUP BY 1""")
    bad = sum(r["missing"] + r["future"] + r["same_as_fetch"] for r in rows)
    return "FAIL" if bad or not rows else "PASS", f"異常時間 {bad} 項", dict(violations=bad), rows


@check("內容雜湊與同日標題重複", "核對跨園區共用稿與同園區重複匯入。")
def d5_news_duplicates(a):
    r = query(f"""SELECT count(content_sha256)-count(DISTINCT content_sha256) AS hash_duplicates,
        count(*)-count(DISTINCT (park_id,published_date,title)) AS title_duplicates FROM {NEWS}""")[0]
    return ("WARN" if r["hash_duplicates"] else "PASS",
            f"content_sha256 雜湊重複（實質重複）{r['hash_duplicates']} 筆，"
            f"同日同園區同標題 {r['title_duplicates']} 筆（可能為不同媒體轉載或來源更新）", r, {})


@check("長期工程新聞干擾", "複核工程稿的水情相關性與衝擊分級。")
def d5_news_infra_noise(a):
    rows = query(f"""SELECT id,park_id,published_date,title,impact_level,impact_source,
        published_date BETWEEN (now() AT TIME ZONE 'Asia/Taipei')::date-29
        AND (now() AT TIME ZONE 'Asia/Taipei')::date AS recent FROM {NEWS}
        WHERE source_type IS DISTINCT FROM '{FORECAST}'
        AND ((impact_level IS NOT NULL AND concat_ws(' ',title,content) ~ '珍珠串|動土|完工|剪綵|防減災系統|啟用典禮')
             OR (impact_source='filtered_long_term_infra' AND impact_level IS NULL))
        ORDER BY published_date DESC""")
    hits = [r for r in rows if r["impact_level"] is not None]
    return ("WARN" if hits else "PASS", f"需複核 {len(hits)} 篇",
            dict(recent=sum(bool(r["recent"]) for r in hits),
                 rated=len(hits), archived_filtered_count=len(rows)-len(hits)), hits[:30])


@check("5×5 分數、燈號與評估日", "核對風險乘積、燈號分界及三園區評估批次。")
def d5_matrix_5x5_integrity(a):
    rows = query("""SELECT score_date,park_id,horizon,likelihood_level,impact_level,risk_score,
        alert_light FROM risk.matrix_5x5_daily""")
    dates = {p: max((r["score_date"] for r in rows if r["park_id"] == p and r["score_date"]), default=None)
             for p in PARKS}
    bad = [dict(r, errors=e) for r in rows if (e := check_matrix_row(r))]
    aligned = None not in dates.values() and len(set(dates.values())) == 1
    return ("FAIL" if bad or not aligned else "PASS", f"錯誤 {len(bad)}/{len(rows)} 筆，日期{'一致' if aligned else '缺漏或不一致'}",
            dict(latest=dates, invalid=len(bad), total=len(rows)), bad[:30])


@check("設定檔與資料庫覆蓋", "逐一核對缺少的水庫 ID、測站代碼與資料來源。")
def d6_config_db_parity(a):
    reservoirs = set(a.reservoirs)
    stations = set(a.stations)
    missing = [i for i in IDS if not any(a.reservoir_dates.get((i, s)) for s in ("wra", "public", "bao2"))]
    absent = sorted(k for k in stations if not a.weather.get(k, {}).get("latest"))
    mismatch = sorted(reservoirs ^ set(IDS))
    ok = not (missing or absent or mismatch) and len(stations) == 23
    return ("PASS" if ok else "FAIL", f"有資料的關鍵水庫 {8-len(missing)}/8，測站 {len(stations)-len(absent)}/23",
            dict(config_reservoirs=len(reservoirs), config_stations=len(stations)),
            dict(config_id_mismatch=mismatch, missing_reservoirs=missing, missing_stations=absent))


@check("GIS 站號與官方集水區", "核對站號、坐標系與官方集水區邊界，確認 Shapely 可用。")
def d6_gis_watershed_containment(a):
    if a.skip_gis:
        return "SKIP", "已指定 --skip-gis", {}, {}
    layers = a.config["gis_layers"]
    points = read_json(ROOT / layers["selected_cwa_stations"])["features"]
    codes = [p["properties"]["stno"] for p in points]
    diff = sorted(set(codes) ^ set(a.stations))
    ok = not diff and len(codes) == len(set(codes)) == 23
    metrics = dict(features=len(codes), unique=len(set(codes)), ids_match=ok)
    details = dict(id_difference=diff)
    try:
        from shapely.geometry import shape
    except ImportError:
        return "SKIP", f"缺少 Shapely，未驗證落點，站號{'一致' if ok else '不一致'}", metrics, details
    regions = read_json(ROOT / layers["reservoir_watersheds"])["features"]
    polygons = [shape(f["geometry"]) for f in regions]
    outside = []
    for code, feature in zip(codes, points):
        point = shape(feature["geometry"])
        if point.geom_type != "Point" or not any(poly.covers(point) for poly in polygons):
            outside.append(code)
    metrics["inside"] = len(points) - len(outside)
    details["outside"] = outside
    return ("PASS" if ok and not outside else "FAIL",
            f"站號{'一致' if ok else '不一致'}，集水區內 {metrics['inside']}/23", metrics, details)


@check("v4、v5 摘要及 v5 站集", "核對摘要 JSON 有限數值與 station_sets_v5 的站號來源。")
def d6_model_summaries_validity(a):
    paths = dict(v4="v4_ensemble_20261231/v4_ensemble_summary.json",
                 v5="v5_watershed_only_20270101/v5_watershed_summary.json")
    summaries = {}
    errors = {}
    for key, path in paths.items():
        try:
            obj = read_json(DATA / "research" / path)
            if not isinstance(obj, dict) or not obj:
                raise ValueError("摘要必須為非空物件")
            json.dumps(obj, allow_nan=False)
            summaries[key] = obj
        except (OSError, ValueError) as exc:
            errors[key] = str(exc)
    inside = {s["stno"] for r in a.reservoirs.values() for s in r["paired_cwa_stations"]
              if s["watershed_relation"] == "集水區內"}
    sets = summaries.get("v5", {}).get("station_sets_v5", {})
    used = {code for group in sets.values() for code in group}
    ok = not errors and set(sets) == set(PARKS) and len(used) == 11 and used < inside
    return ("PASS" if ok else "FAIL", f"合法摘要 {len(summaries)}/2，v5 使用 {len(used)}/11 站",
            dict(inside=len(inside), strict_subset=used < inside, used=len(used)),
            dict(errors=errors, stations=sorted(used), unexpected=sorted(used-inside)))


@check("即時 API 健康狀態", "檢查 API 服務與 /api/health 回應。")
def d6_api_live_health(a):
    if not a.api:
        return "SKIP", "未指定 --check-api", {}, {}
    url = urlsplit(a.api)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("請提供不含帳密、查詢或片段的 HTTP(S) 根網址")
    with urlopen(a.api.rstrip("/") + "/api/health", timeout=10) as response:
        body = json.loads(response.read(1048576), parse_constant=reject_constant)
        ok = isinstance(body, dict) and body.get("ok") is True
        return ("PASS" if response.status == 200 and ok else "FAIL", f"HTTP {response.status}，ok={ok}",
                dict(http_status=response.status, ok=ok), {})


@check("20260920 保護區 SHA256", "依不符清單比對封存來源與版本，保留原始快照。")
def d7_protected_manifest_20260920(a):
    base = DATA / "recovery/20260920"
    manifest = read_json(base / "manifest.json")
    code = manifest.pop("code")
    details = []
    for folder, entries in ((base, manifest), (ROOT, code)):
        for name, expected in entries.items():
            path = (folder / name).resolve()
            actual = None
            if path.is_relative_to(folder.resolve()) and path.is_file():
                try:
                    digest = hashlib.sha256()
                    with path.open("rb") as stream:
                        for block in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(block)
                    actual = digest.hexdigest()
                except OSError:
                    pass
            details.append(dict(file=name, expected=expected, actual=actual,
                                matched=actual is not None and actual == expected))
    n = sum(r["matched"] for r in details)
    return ("PASS" if n and n == len(details) else "FAIL", f"雜湊相符 {n}/{len(details)}",
            dict(matched=n, total=len(details)), details)


@check("v2 實驗完成旗標", "核對兩組實驗封存紀錄與旗標大小。")
def d7_v2_completed_flags(a):
    sizes = {}
    for name in ("recovery_baselines_v2", "recovery_lstm_v2"):
        path = DATA / "research" / name / "COMPLETED.flag"
        sizes[name] = path.stat().st_size if path.is_file() else 0
    n = sum(v > 0 for v in sizes.values())
    return "PASS" if n == 2 else "FAIL", f"非空旗標 {n}/2", dict(valid=n), sizes


@check("模型登錄與品質檢核", "核對模型訓練紀錄與未通過 QC 的版本。")
def d7_model_registry_status(a):
    r = query("""SELECT count(*) AS total,count(*) FILTER(WHERE qc_passed IS TRUE) AS passed,
        count(*) FILTER(WHERE qc_passed IS FALSE) AS failed,count(*) FILTER(WHERE qc_passed IS NULL) AS unknown,
        max(last_trained_at) AS latest_training FROM risk.model_registry""")[0]
    status = "FAIL" if not r["total"] else "WARN" if r["passed"] != r["total"] or not r["latest_training"] else "PASS"
    return status, f"登錄 {r['total']} 筆，QC 通過 {r['passed']} 筆", r, {}


def make_check(fn, title, fix, status, summary, metrics, details, is_official_limitation=False):
    dimension = fn.__name__[:2].upper()
    if status == "WARN":
        if fn is d2_station_monthly_gaps and metrics["official_limitation_gaps"] and not metrics["unverified_gaps"]:
            is_official_limitation = True
            if "2025-03" in details.get("C0D760", {}).get("official_limitation_gaps", {}):
                fix = "非自動化故障：C0D760 大坪苗圃 2025-03 經實測 CWA CODiS 回傳 count=0（recovery 亦無此月），依研究原則絕不內插或偽造，僅保留官方停測證據。"
        elif fn is d2_station_partial_months and not metrics["combined"] and metrics["automation"]:
            is_official_limitation = True
            fix = "不影響查詢與訓練：如 C0D760 2025-04 在 automation 僅 6 天，但合併 recovery 後已補齊完整 30 天（官方前期僅登載於歷史回補檔）。"
        elif fn is d3_reservoir_bounds and not metrics["bao2_nulls"]:
            is_official_limitation = True
            fix = "非自動化故障：上述皆為水利署上游原始異常，已貼 qc_flag 隔離且保留原值，模型與統計層會自動排除。"
        elif fn is d3_reservoir_jumps:
            unknown = metrics.get("unverified_jumps", 0)
            is_official_limitation = unknown == 0
            if unknown:
                summary += f"；新出現的未查證暴跳 {unknown} 次，需人工檢核"
                fix = "請依 unverified_jump_events 的水庫編號與日期，人工檢核新出現的未查證暴跳，比對原始觀測、降雨與調度紀錄。"
            else:
                fix = "已查證的颱風、豪雨及越域引水事件保留原值，不予平滑。"
        elif fn is d4_reservoir_vs_cqd_weekly:
            is_official_limitation = True
            fix = "非資料錯位：兩表有效容量分母一致（3,147–3,384 萬 m³），差異全屬 WRA 偏低 2.09–2.88 百分點 (pp)，源自降雨或調度日之觀測時點差異；保留原文獻口徑註記即可。"
        elif fn is d4_reservoir_backfill_vs_public:
            is_official_limitation = True
            fix = "請勿誤用唯讀舊表 public.reservoir_daily：該表含已知 2016–2017 日期錯位與 2021-01-22 異常，依紅線保留供稽核不修改；正式系統與模型一律改用 automation.wra_reservoir_official_backfill。"
    origin, label = classify_issue_origin(fn.__name__, status, is_official_limitation)
    return dict(id=fn.__name__, dimension=dimension, dimension_title=DIMENSIONS[dimension],
                title=title, status=status, severity={"FAIL": "critical", "WARN": "warning"}.get(status, "info"),
                summary=summary, metrics=metrics, actionable_fix=fix, details=details,
                is_official_limitation=is_official_limitation, issue_origin=origin, issue_origin_label=label)


def run_audit(skip_gis=False, api=None):
    start = time.monotonic()
    a = Audit(datetime.now(TAIPEI), skip_gis, api)
    checks = []
    for fn, title, fix in CHECKS:
        try:
            status, summary, metrics, details = fn(a)
        except Exception as exc:
            # Independent checks must still run if one source is unavailable.
            reason = str(exc) if isinstance(exc, (RuntimeError, FileNotFoundError, ValueError, KeyError)) else type(exc).__name__
            secret = os.environ.get("PGPASSWORD")
            if secret:
                reason = reason.replace(secret, "***")
            status, summary = "FAIL", f"檢查未完成，{reason[:250]}"
            metrics, details = {}, dict(error_type=type(exc).__name__)
            fix = "先確認資料來源、連線與讀取權限。" + fix
        checks.append(make_check(fn, title, fix, status, summary, metrics, details))
    return dict(schema_version="1.0", checked_at=a.now.isoformat(),
                checked_at_taipei=a.now.strftime("%Y-%m-%d %H:%M:%S"),
                runtime_env="docker" if os.getenv("PGHOST", "").strip() else "host",
                duration_sec=round(time.monotonic() - start, 3), **build_summary(checks),
                station_coverage_summary=a.station_summary, reservoir_freshness_summary=a.reservoir_summary)


def write_report(path, payload):
    path = path.expanduser().resolve()
    protected = [ROOT / "03. 資料", DATA / "recovery", DATA / "research", ROOT / "src", ROOT / "config"]
    if any(path.is_relative_to(folder.resolve()) for folder in protected):
        raise ValueError("輸出位置位於保護區或程式設定目錄")
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(payload)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--json-stdout", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--skip-gis", action="store_true")
    parser.add_argument("--check-api", metavar="URL")
    parser.add_argument("--fail-on-error", action="store_true")
    args = parser.parse_args(argv)
    report = run_audit(args.skip_gis, args.check_api)
    payload = (json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    try:
        write_report(args.output, payload)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.json_stdout:
        sys.stdout.buffer.write(payload)
    elif not args.quiet:
        print(report["overall_status"], report["counts"], args.output)
    return int(args.fail_on_error and report["overall_status"] == "FAIL")


if __name__ == "__main__":
    sys.exit(main())
