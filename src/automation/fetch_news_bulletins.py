# -*- coding: utf-8 -*-
"""水利署歷史預警回補 + 公開新聞／氣象展望抓取 → ``automation.news_bulletins``。

設計重點
--------
1. 不依賴 psycopg2：縣市預報使用 requests，並以 ``docker exec -i ... psql`` 寫入。
2. **絕不繞過** opendata.wra.gov.tw 的 ``/TSPD/`` anti-bot challenge：偵測到就記錄
   ``source_errors`` 並跳過該來源。
3. **強制真實 published_at**：任何無法解析出真實發布時間的條目一律捨棄，並累計
   ``dropped_missing_published_at``；絕不以抓取時間 ``now()`` 冒充。
4. 冪等：``content_sha256 = sha256("source_type|park_id|published_date|title|url")``，
   寫入時 ``ON CONFLICT (content_sha256) DO NOTHING``，重複執行新增 0 筆。

CLI
---
    python src/automation/fetch_news_bulletins.py --backfill-warnings
    python src/automation/fetch_news_bulletins.py --live
    python src/automation/fetch_news_bulletins.py --backfill-warnings --live --dry-run
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# 常數
# --------------------------------------------------------------------------- #
REPO_ROOT = Path(__file__).resolve().parents[2]
ARCHIVE_DIR = REPO_ROOT / "data" / "automation" / "news_m2"

DB_CONTAINER = "thesis-recovery-db-1"
DB_USER = "thesis"
DB_NAME = "thesis_recovery"

JOB_NAME = "fetch_news_bulletins"

VALID_PARKS = ("hsinchu", "central", "southern", "national")
VALID_SOURCE_TYPES = ("wra_drought_warning", "wra_bulletin", "cwa_outlook", "cwa_forecast_7d", "park_news")

TW_TZ = dt.timezone(dt.timedelta(hours=8))
MIN_YEAR = 2000
FUTURE_TOLERANCE = dt.timedelta(days=1)

USER_AGENT = "Mozilla/5.0 (compatible; NCCU-Thesis-WaterRiskBot/1.0)"
HTTP_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/rss+xml, application/xml, text/xml, text/html, application/xhtml+xml, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Connection": "close",
}

# 偵測到即視為反機器人挑戰 → 直接放棄該來源，絕不嘗試繞過。
CHALLENGE_MARKERS = (
    "/TSPD/",
    "TSPD",
    "tspd_session",
    "captcha",
    "Captcha",
    "CAPTCHA",
    "請開啟 JavaScript",
    "JavaScript is required",
    "Checking your browser",
    "cf-browser-verification",
)

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# live 新聞（park_news）園區防誤判：南部水庫新聞不得被歸成 hsinchu。
SOUTHERN_RESERVOIR_RE = re.compile(r"南部水庫|曾文|烏山頭|南化")
HSINCHU_REGION_RE = re.compile(r"新竹|寶山|竹科")

# 園區關鍵字（回補歷史預警時的 park_id 判定）
PARK_RULES: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "hsinchu",
        {
            "reservoir": ("寶山", "永和山"),
            "region": ("新竹",),
            "is_hsinchu_bao2": True,
        },
    ),
    (
        "central",
        {
            "reservoir": ("鯉魚潭", "德基"),
            "region": ("臺中", "台中", "苗栗"),
            "is_hsinchu_bao2": False,
        },
    ),
    (
        "southern",
        {
            "reservoir": ("曾文", "烏山頭", "南化"),
            "region": ("臺南", "台南", "嘉義"),
            "is_hsinchu_bao2": False,
        },
    ),
)

# Google News RSS 關鍵字（每園區 1–2 組）
GOOGLE_NEWS_QUERIES: dict[str, list[str]] = {
    "hsinchu": [
        '"新竹科學園區" 水情 OR 寶山第二水庫 OR 寶二水庫',
        '寶二水庫 供水 警戒 OR 新竹 枯水期 抗旱',
    ],
    "central": [
        '"中部科學園區" 水情 OR 鯉魚潭水庫 OR 德基水庫',
        '鯉魚潭水庫 枯水 OR 中科 園區 供水 警戒',
    ],
    "southern": [
        '"南部科學園區" 水情 OR 曾文水庫 OR 南化水庫',
        '曾文水庫 供水 OR 南化水庫 警戒 枯水期',
    ],
}
CWA_GOOGLE_NEWS_QUERY = "中央氣象署 長期天氣展望 降雨 枯水期"

GOOGLE_NEWS_RSS = "https://news.google.com/rss/search?q={query}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
GOOGLE_NEWS_MAX_ITEMS = 12

WRA_PAGES = (
    "https://www.wra.gov.tw/News.aspx?n=2968&sms=9081",
    "https://www.wra.gov.tw/Rss.aspx",
    "https://www.wra.gov.tw/Rss.aspx?n=2968&sms=9081",
)
# 全國頁面入口已失效（V8/C/C/Outlook/ 固定 HTTP 404），改以各縣市預報 RSS 取資料。
CWA_PAGES = ()

# 園區 → 中央氣象署縣市天氣預報 RSS（依園區所在縣市）
CWA_COUNTY_RSS_BY_PARK: dict[str, tuple[tuple[str, str], ...]] = {
    "hsinchu": (
        ("新竹市", "https://www.cwa.gov.tw/rss/forecast/36_14.xml"),
        ("新竹縣", "https://www.cwa.gov.tw/rss/forecast/36_06.xml"),
    ),
    "central": (
        ("臺中市", "https://www.cwa.gov.tw/rss/forecast/36_08.xml"),
    ),
    "southern": (
        ("臺南市", "https://www.cwa.gov.tw/rss/forecast/36_13.xml"),
        ("高雄市", "https://www.cwa.gov.tw/rss/forecast/36_02.xml"),
    ),
}

# 園區 → 氣象降雨新聞查詢字串（Google News RSS）
CWA_PARK_WEATHER_QUERIES: dict[str, str] = {
    "hsinchu": "新竹 氣象署 降雨 OR 寶山 集水區 降雨 鋒面",
    "central": "台中 氣象署 降雨 OR 鯉魚潭 德基 集水區 降雨 鋒面",
    "southern": "台南 氣象署 降雨 OR 曾文水庫 集水區 降雨 梅雨 颱風",
}
CWA_PARK_WEATHER_MAX_ITEMS = 8

PARK_LABEL = {
    "hsinchu": "新竹科學園區",
    "central": "中部科學園區",
    "southern": "南部科學園區",
    "national": "全國",
}


# --------------------------------------------------------------------------- #
# 純函式（供單元測試 import）
# --------------------------------------------------------------------------- #
INFRA_PR_RE = re.compile(r"珍珠串|完工|動土|韌性網|防減災系統|揭牌|典禮|參訪|評鑑|招商|擴廠|開工|基礎建設|管線工程|計畫打造")
SHORT_TERM_RE = re.compile(r"限水|減壓|枯旱|旱災|休耕|警戒|水情燈號|暴雨|豪雨|颱風|偏乾|梅雨|降雨機率|缺水危機")


def is_long_term_infra_pr(title: str, content: str = "") -> bool:
    text = f"{title} {content}"
    return bool(INFRA_PR_RE.search(text) and not SHORT_TERM_RE.search(text))


def _strip_noise(value: str) -> str:
    value = value.replace("\u3000", " ").replace("\xa0", " ")
    value = re.sub(r"[\u200b-\u200f\ufeff]", "", value)
    return value.strip()


def _parse_time_part(time_part: str | None) -> dt.datetime | None:
    """把 ``10:00`` / ``10:00:00+08:00`` 併入日期；無法解析回傳 None。"""
    if not time_part:
        return None
    m = re.match(
        r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(Z|[+-]\d{2}:?\d{2})?$",
        time_part.strip(),
    )
    if not m:
        return None
    hh, mi = int(m.group(1)), int(m.group(2))
    ss = int(m.group(3) or 0)
    if hh > 23 or mi > 59 or ss > 59:
        return None
    tz: dt.tzinfo | None = None
    raw_tz = m.group(4)
    if raw_tz == "Z":
        tz = dt.timezone.utc
    elif raw_tz:
        sign = 1 if raw_tz[0] == "+" else -1
        digits = raw_tz[1:].replace(":", "")
        tz = dt.timezone(sign * dt.timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))
    return dt.datetime(1970, 1, 1, hh, mi, ss, tzinfo=tz)


_AD_DATE_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_AD_CN_DATE_RE = re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日?$")
_ROC_DATE_RE = re.compile(r"^(\d{2,3})[-/.](\d{1,2})[-/.](\d{1,2})$")
_ROC_CN_DATE_RE = re.compile(r"^(\d{2,3})年(\d{1,2})月(\d{1,2})日?$")
_SPLIT_RE = re.compile(r"^(?P<date>[^\s]+)(?:[T\s]+(?P<time>.+))?$")


def _year_from_roc(roc_year: int) -> int | None:
    """民國年 → 西元年；非合理範圍回傳 None。"""
    if roc_year < 1 or roc_year > 199:
        return None
    return roc_year + 1911


def _build_datetime(
    year: int, month: int, day: int, time_part: str | None
) -> dt.datetime | None:
    try:
        base = dt.datetime(year, month, day)
    except ValueError:
        return None
    t = _parse_time_part(time_part)
    if t is None:
        if time_part:
            return None
        return base
    return base.replace(hour=t.hour, minute=t.minute, second=t.second, tzinfo=t.tzinfo)


def _is_sane_datetime(value: dt.datetime) -> bool:
    if value.year < MIN_YEAR:
        return False
    now_utc = dt.datetime.now(dt.timezone.utc)
    aware = value if value.tzinfo is not None else value.replace(tzinfo=TW_TZ)
    return aware <= now_utc + FUTURE_TOLERANCE


def parse_published_at(raw_value: str | None) -> dt.datetime | None:
    """把多樣日期字串解析成真實發布時間；無法解析回傳 ``None``（絕不回傳 now()）。

    支援：RFC 2822（RSS ``pubDate``）、ISO 8601、西元 ``2026-12-26`` / ``2026/12/26`` /
    ``2026年12月26日``、民國 ``115-12-26`` / ``115/12/26`` / ``115年12月26日``。
    """
    if raw_value is None:
        return None
    if isinstance(raw_value, dt.datetime):
        return raw_value if _is_sane_datetime(raw_value) else None
    text = _strip_noise(str(raw_value))
    if not text:
        return None
    # 去掉尾端時區括號，例如 "2026-12-26 (更新於 10:00)"
    text = re.sub(r"\s*[（(].*?[)）]\s*$", "", text).strip()
    text = text.replace("T", " ") if re.match(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}T", text) else text

    # (1) 明確西元／民國日期
    split = _SPLIT_RE.match(text)
    if split:
        date_part = split.group("date")
        time_part = split.group("time")
        for regex, is_roc in (
            (_AD_DATE_RE, False),
            (_AD_CN_DATE_RE, False),
            (_ROC_DATE_RE, True),
            (_ROC_CN_DATE_RE, True),
        ):
            m = regex.match(date_part)
            if not m:
                continue
            y_raw, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            year = _year_from_roc(y_raw) if is_roc else y_raw
            if year is None:
                continue
            parsed = _build_datetime(year, mo, d, time_part)
            if parsed is not None and _is_sane_datetime(parsed):
                return parsed
            break  # 日期格式吻合但數值不合理 → 不再嘗試其他格式

    # (2) ISO 8601
    iso_text = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        iso_value = dt.datetime.fromisoformat(iso_text)
    except ValueError:
        iso_value = None
    if iso_value is not None and _is_sane_datetime(iso_value):
        return iso_value

    # (3) RFC 2822（RSS pubDate）
    try:
        from email.utils import parsedate_to_datetime

        rfc_value = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        rfc_value = None
    if rfc_value is not None and _is_sane_datetime(rfc_value):
        return rfc_value

    return None


def validate_bulletin_record(rec: dict) -> tuple[bool, str]:
    """檢查一筆 bulletin 記錄是否合法；回傳 ``(ok, reason)``。"""
    if not isinstance(rec, dict):
        return False, "record_not_dict"

    park_id = rec.get("park_id")
    if park_id not in VALID_PARKS:
        return False, f"invalid_park_id:{park_id!r}"

    source_type = rec.get("source_type")
    if source_type not in VALID_SOURCE_TYPES:
        return False, f"invalid_source_type:{source_type!r}"

    published_at = rec.get("published_at")
    if published_at is None:
        return False, "missing_published_at"
    if isinstance(published_at, str):
        if not published_at.strip():
            return False, "missing_published_at"
        if parse_published_at(published_at) is None:
            return False, "unparsable_published_at"
    elif not isinstance(published_at, dt.datetime):
        return False, "invalid_published_at_type"

    title = rec.get("title")
    if not isinstance(title, str) or not title.strip():
        return False, "empty_title"

    url = rec.get("url")
    if not isinstance(url, str) or not url.strip():
        return False, "empty_url"

    sha = rec.get("content_sha256")
    if not isinstance(sha, str) or not HEX64_RE.match(sha.strip().lower()):
        return False, "invalid_content_sha256"

    return True, "ok"


def compute_content_sha256(
    source_type: str, park_id: str, published_date: str, title: str, url: str
) -> str:
    """冪等鍵：``sha256(f"{source_type}|{park_id}|{published_date}|{title}|{url}")``。"""
    payload = f"{source_type}|{park_id}|{published_date}|{title}|{url}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 資料庫（psql via docker）
# --------------------------------------------------------------------------- #
def sql_lit(value: Any) -> str:
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def run_psql(sql: str, timeout: int = 120) -> str:
    """以 psql 執行 SQL（雙模式）。

    - ``PGHOST`` 有值 → 容器內（``db_net``）直接呼叫原生 ``psql``；
      密碼僅由 ``PGPASSWORD`` 環境變數帶入（絕不出現在命令列參數）。
    - ``PGHOST`` 為空 → Windows 主機，沿用 ``docker exec -i ... psql``。
    """
    pg_host = os.environ.get("PGHOST", "").strip()
    if pg_host:
        cmd = [
            "psql",
            "-h",
            pg_host,
            "-p",
            os.environ.get("PGPORT", "5432"),
            "-U",
            os.environ.get("PGUSER", "thesis"),
            "-d",
            os.environ.get("PGDATABASE", "thesis_recovery"),
            "-v",
            "ON_ERROR_STOP=1",
            "-t",
            "-A",
        ]
    else:
        cmd = [
            "docker",
            "exec",
            "-i",
            DB_CONTAINER,
            "psql",
            "-U",
            DB_USER,
            "-d",
            DB_NAME,
            "-v",
            "ON_ERROR_STOP=1",
            "-t",
            "-A",
        ]
    proc = subprocess.run(
        cmd,
        input=sql,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def table_row_count(table: str) -> int:
    try:
        out = run_psql(f"SELECT COUNT(*) FROM {table};")
        return int(out or "0")
    except Exception:
        return 0


def insert_bulletins(records: list[dict], dry_run: bool = False) -> int:
    """批次寫入 ``automation.news_bulletins``（ON CONFLICT DO NOTHING）。"""
    if dry_run:
        return 0

    records = [
        r for r in records
        if r["source_type"] != "park_news"
        or not is_long_term_infra_pr(r["title"], r.get("content", ""))
    ]
    if not records:
        return 0

    # 既有 schema 的 CHECK 僅允許四種來源。首次寫入預報時原子更新。
    if any(r["source_type"] == "cwa_forecast_7d" for r in records):
        allowed = ", ".join(sql_lit(t) for t in VALID_SOURCE_TYPES)
        run_psql(f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conrelid = 'automation.news_bulletins'::regclass
                      AND conname = 'news_bulletins_source_type_check'
                      AND position('cwa_forecast_7d' in pg_get_constraintdef(oid)) = 0
                ) THEN
                    ALTER TABLE automation.news_bulletins
                        DROP CONSTRAINT news_bulletins_source_type_check,
                        ADD CONSTRAINT news_bulletins_source_type_check
                        CHECK (source_type IN ({allowed}));
                END IF;
            END $$;
        """)
    before = table_row_count("automation.news_bulletins")
    chunk_size = 400
    for start in range(0, len(records), chunk_size):
        chunk = records[start : start + chunk_size]
        values = []
        for rec in chunk:
            values.append(
                "(" + ", ".join(
                    [
                        sql_lit(rec["park_id"]),
                        sql_lit(rec["source_type"]),
                        sql_lit(rec["source_name"]),
                        f"{sql_lit(rec['published_at'])}::timestamptz",
                        f"{sql_lit(rec['published_date'])}::date",
                        sql_lit(rec["title"]),
                        sql_lit(rec["content"]),
                        sql_lit(rec["url"]),
                        sql_lit(rec["content_sha256"]),
                        "TRUE" if rec.get("is_provisional") else "FALSE",
                    ]
                ) + ")"
            )
        sql = (
            "INSERT INTO automation.news_bulletins "
            "(park_id, source_type, source_name, published_at, published_date, title, "
            "content, url, content_sha256, is_provisional) VALUES\n"
            + ",\n".join(values)
            + "\nON CONFLICT (content_sha256) DO NOTHING;\n"
        )
        run_psql(sql)
    after = table_row_count("automation.news_bulletins")
    return max(0, after - before)


def record_crawl_run(
    status: str,
    rows_upserted: int,
    details: dict,
    dry_run: bool = False,
) -> None:
    if dry_run:
        return
    payload = json.dumps(details, ensure_ascii=False, default=str)
    run_psql(
        "INSERT INTO automation.crawl_runs "
        "(job_name, started_at, finished_at, status, rows_upserted, details) VALUES ("
        f"{sql_lit(JOB_NAME)}, now(), now(), {sql_lit(status)}, {int(rows_upserted)}, "
        f"{sql_lit(payload)}::jsonb);"
    )


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def looks_like_challenge(body: str | None, status: int | None = None) -> bool:
    if body is None:
        return False
    if status in (403, 429, 503):
        return True
    head = body[:6000]
    return any(marker in head for marker in CHALLENGE_MARKERS)


# 官方 .gov.tw 站台常見憑證鏈不完整（Missing Subject Key Identifier），
# 僅對這些官方網域放寬 TLS 驗證一次，並留下警告紀錄；與 anti-bot 繞過無關。
TLS_RELAXED_HOSTS = ("www.wra.gov.tw", "www.cwa.gov.tw", "opendata.wra.gov.tw")
FETCH_WARNINGS: list[str] = []


def _unverified_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def http_fetch(url: str, timeout: int = 15) -> tuple[str | None, str | None]:
    """取得 URL 內容；遇反機器人挑戰或連線錯誤回傳 ``(None, error)``。"""
    for attempt in range(2):
        request = urllib.request.Request(url, headers=dict(HTTP_HEADERS))
        context = None
        if attempt == 1:
            context = _unverified_ssl_context()
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=context) as resp:
                raw = resp.read()
                charset = None
                try:
                    charset = resp.headers.get_content_charset()
                except Exception:
                    charset = None
                status = getattr(resp, "status", 200)
        except urllib.error.HTTPError as exc:
            return None, f"HTTP {exc.code} for {url}"
        except urllib.error.URLError as exc:
            reason = exc.reason
            if (
                attempt == 0
                and isinstance(reason, ssl.SSLCertVerificationError)
                and urllib.parse.urlparse(url).hostname in TLS_RELAXED_HOSTS
            ):
                FETCH_WARNINGS.append(
                    f"TLS certificate chain incomplete for {url}; retried once with "
                    "verification relaxed (official .gov.tw host only)"
                )
                continue
            return None, f"{type(exc).__name__}: {exc} for {url}"
        except Exception as exc:  # socket.timeout / ssl 等
            return None, f"{type(exc).__name__}: {exc} for {url}"

        for candidate in (charset, "utf-8", "big5", "cp950"):
            if not candidate:
                continue
            try:
                text = raw.decode(candidate)
                break
            except (UnicodeDecodeError, LookupError):
                continue
        else:
            text = raw.decode("utf-8", errors="replace")

        if looks_like_challenge(text, status):
            return None, (
                f"anti-bot challenge detected (status={status}) for {url}; "
                "skipped without attempting to bypass"
            )
        return text, None
    return None, f"failed to fetch {url} after retries"


# --------------------------------------------------------------------------- #
# 內容抽取
# --------------------------------------------------------------------------- #
def strip_html(raw: str | None) -> str:
    if not raw:
        return ""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\xa0\u3000]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


_DATE_CANDIDATE_RE = re.compile(
    r"(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日|\d{2,3}[-/.]\d{1,2}[-/.]\d{1,2})"
)
_ANCHOR_RE = re.compile(
    r"<a\b[^>]*href=[\"'](?P<href>[^\"']+)[\"'][^>]*>(?P<text>.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
def _iter_anchors(html_text: str):
    for m in _ANCHOR_RE.finditer(html_text):
        yield m.group("href"), m.group("text"), m.end()


def extract_html_articles(
    html_text: str, base_url: str, limit: int = 40
) -> list[dict]:
    """從公開 HTML 清單頁抓 (title, url, published_at)；找不到真實日期即丟棄。"""
    results: list[dict] = []
    seen: set[str] = set()
    for href, raw_text, end_pos in _iter_anchors(html_text):
        title = strip_html(raw_text)
        if len(title) < 6:
            continue
        if href.startswith(("javascript:", "#", "mailto:")):
            continue
        url = urllib.parse.urljoin(base_url, href)
        window = html_text[end_pos : end_pos + 400]
        published = None
        date_match = _DATE_CANDIDATE_RE.search(window)
        if date_match:
            published = parse_published_at(date_match.group(0))
        if published is None:
            continue
        if url in seen:
            continue
        seen.add(url)
        results.append(
            {
                "title": title[:300],
                "url": url,
                "published_at": published,
                "raw_date": date_match.group(0) if date_match else None,
            }
        )
        if len(results) >= limit:
            break
    return results


def parse_rss_items(xml_text: str) -> list[dict]:
    """解析 RSS/Atom，回傳原始 item 欄位（不過濾日期，交由上層判斷）。"""
    payload = re.sub(r"^\s*<\?xml[^>]*\?>", "", xml_text or "").strip()
    root = None
    for candidate in (payload, (xml_text or "").strip()):
        if not candidate:
            continue
        try:
            root = ET.fromstring(candidate)
            break
        except ET.ParseError:
            root = None
    if root is None:
        return []

    items: list[dict] = []
    for node in root.iter():
        tag = node.tag.split("}")[-1] if isinstance(node.tag, str) else ""
        if tag != "item":
            continue
        fields: dict[str, str] = {}
        for child in node:
            child_tag = child.tag.split("}")[-1] if isinstance(child.tag, str) else ""
            fields.setdefault(child_tag, (child.text or "").strip())
        link = fields.get("link", "")
        if not link:
            for child in node:
                if child.tag.split("}")[-1] == "link":
                    link = (child.text or child.attrib.get("href", "")).strip()
                    break
        items.append(
            {
                "title": fields.get("title", ""),
                "url": link,
                "pub_date_raw": fields.get("pubDate", "")
                or fields.get("published", "")
                or fields.get("updated", ""),
                "description": fields.get("description", "")
                or fields.get("summary", "")
                or fields.get("content", ""),
            }
        )
    return items


# --------------------------------------------------------------------------- #
# 記錄組裝
# --------------------------------------------------------------------------- #
def make_record(
    *,
    park_id: str,
    source_type: str,
    source_name: str,
    published_at: dt.datetime,
    title: str,
    content: str,
    url: str,
    is_provisional: bool,
) -> dict:
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=TW_TZ)
    published_at = published_at.astimezone(TW_TZ)
    published_date = published_at.date().isoformat()
    title = re.sub(r"\s+", " ", title).strip()
    rec = {
        "park_id": park_id,
        "source_type": source_type,
        "source_name": source_name,
        "published_at": published_at.isoformat(),
        "published_date": published_date,
        "title": title,
        "content": content,
        "url": url,
        "content_sha256": compute_content_sha256(
            source_type, park_id, published_date, title, url
        ),
        "is_provisional": is_provisional,
    }
    return rec


def classify_warning_park(
    reservoir_name: str, region: str, is_hsinchu_bao2: bool
) -> list[str]:
    """回傳此筆預警符合的園區（依 hsinchu → central → southern 優先序）。"""
    reservoir = reservoir_name or ""
    reg = region or ""
    hits: list[str] = []
    for park_id, rule in PARK_RULES:
        matched = False
        if rule.get("is_hsinchu_bao2") and is_hsinchu_bao2:
            matched = True
        if any(key in reservoir for key in rule["reservoir"]):
            matched = True
        if any(key in reg for key in rule["region"]):
            matched = True
        if matched:
            hits.append(park_id)
    if not hits:
        hits = ["national"]
    return hits


# --------------------------------------------------------------------------- #
# (1) 歷史預警回補
# --------------------------------------------------------------------------- #
def run_backfill(dry_run: bool = False) -> dict:
    stats = {
        "mode": "backfill",
        "source_rows": 0,
        "records_built": 0,
        "dropped_missing_published_at": 0,
        "dropped_invalid_record": 0,
        "inserted_new": 0,
        "by_park": {},
        "source_errors": [],
    }

    has_url = 0
    try:
        has_url = int(
            run_psql(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema='automation' AND table_name='wra_drought_warnings' "
                "AND column_name='url';"
            )
            or "0"
        )
    except Exception as exc:
        stats["source_errors"].append(f"schema probe failed: {exc}")

    url_expr = "url" if has_url else "NULL::text AS url"
    sql = (
        "SELECT coalesce(json_agg(t), '[]'::json)::text FROM ("
        "SELECT id, warning_date::text AS warning_date, level, reservoir_name, "
        f"coalesce(region,'') AS region, title, is_hsinchu_bao2, {url_expr}"
        " FROM automation.wra_drought_warnings ORDER BY id) t;"
    )
    try:
        raw = run_psql(sql)
        rows = json.loads(raw or "[]")
    except Exception as exc:
        stats["source_errors"].append(f"read wra_drought_warnings failed: {exc}")
        return stats

    stats["source_rows"] = len(rows)
    records: list[dict] = []
    for row in rows:
        warning_date = str(row.get("warning_date") or "")[:10]
        published = parse_published_at(warning_date)
        if published is None:
            stats["dropped_missing_published_at"] += 1
            continue
        published_date = published.date().isoformat()
        level = (row.get("level") or "").strip()
        reservoir = (row.get("reservoir_name") or "").strip()
        region = (row.get("region") or "").strip()
        title = (row.get("title") or "").strip()
        if not title:
            title = f"{warning_date} {reservoir} {level}".strip()

        url = (row.get("url") or "").strip()
        if not url:
            url = f"https://www.wra.gov.tw/drought-warning/{warning_date}/{row.get('id')}"

        content = (
            f"預警日期：{published_date}｜等級：{level}｜水庫：{reservoir}"
            f"｜地區：{region}｜標題：{title}"
        )
        for park_id in classify_warning_park(
            reservoir, region, bool(row.get("is_hsinchu_bao2"))
        ):
            rec = make_record(
                park_id=park_id,
                source_type="wra_drought_warning",
                source_name="經濟部水利署歷史枯旱預警通報",
                published_at=published,
                title=title,
                content=content,
                url=url,
                is_provisional=False,
            )
            ok, reason = validate_bulletin_record(rec)
            if not ok:
                stats["dropped_invalid_record"] += 1
                stats["source_errors"].append(f"invalid record id={row.get('id')}: {reason}")
                continue
            records.append(rec)
            stats["by_park"][park_id] = stats["by_park"].get(park_id, 0) + 1

    stats["records_built"] = len(records)
    stats["inserted_new"] = insert_bulletins(records, dry_run=dry_run)
    return stats


# --------------------------------------------------------------------------- #
# (2) Live 抓取
# --------------------------------------------------------------------------- #
def classify_live_news_park(
    title: str, content: str, default_park_id: str
) -> str:
    """live 新聞（``park_news``）園區守門：南部水庫新聞一律歸 ``southern``。

    規則（回歸守門，防止未來 live 抓取把南部水庫新聞誤判為 hsinchu）：
    1. 標題命中 ``南部水庫|曾文|烏山頭|南化`` → ``southern``
       （除非標題同時命中 ``新竹|寶山|竹科``，該則為跨園區報導，維持原園區）。
    2. 僅內文命中南部水庫關鍵字，且標題與內文都未命中 ``新竹|寶山|竹科``
       → ``southern``。
    3. 其餘維持 ``default_park_id``。
    """
    head = title or ""
    body = content or ""
    if SOUTHERN_RESERVOIR_RE.search(head):
        if HSINCHU_REGION_RE.search(head):
            return default_park_id
        return "southern"
    if SOUTHERN_RESERVOIR_RE.search(body):
        if HSINCHU_REGION_RE.search(head) or HSINCHU_REGION_RE.search(body):
            return default_park_id
        return "southern"
    return default_park_id


def fetch_google_news(
    query: str, park_id: str, source_type: str, source_name: str, limit: int
) -> tuple[list[dict], int, list[str], dict]:
    """抓一組 Google News RSS；回傳 (records, dropped_missing, errors, raw_meta)。"""
    records: list[dict] = []
    dropped = 0
    errors: list[str] = []
    url = GOOGLE_NEWS_RSS.format(query=urllib.parse.quote(query))
    body, err = http_fetch(url, timeout=15)
    raw_meta: dict[str, Any] = {"query": query, "url": url, "items": []}
    if err or body is None:
        errors.append(f"google_news[{park_id}] {err}")
        raw_meta["error"] = err
        return records, dropped, errors, raw_meta

    for item in parse_rss_items(body)[:limit]:
        raw_meta["items"].append(
            {
                "title": item["title"][:300],
                "url": item["url"],
                "pubDate_raw": item["pub_date_raw"],
            }
        )
        published = parse_published_at(item["pub_date_raw"])
        if published is None:
            dropped += 1
            continue
        title = strip_html(item["title"])
        url_item = (item["url"] or "").strip()
        if not title or not url_item:
            dropped += 1
            continue
        content = strip_html(item["description"]) or title
        if source_type == "park_news" and is_long_term_infra_pr(title, content):
            raw_meta["filtered_infra_pr"] = raw_meta.get("filtered_infra_pr", 0) + 1
            continue
        # live 園區新聞守門：南部水庫新聞不得被歸到 hsinchu（回歸保護）。
        eff_park_id = park_id
        if source_type == "park_news":
            eff_park_id = classify_live_news_park(title, content, park_id)
        rec = make_record(
            park_id=eff_park_id,
            source_type=source_type,
            source_name=source_name,
            published_at=published,
            title=title,
            content=content,
            url=url_item,
            is_provisional=True,
        )
        ok, reason = validate_bulletin_record(rec)
        if not ok:
            dropped += 1
            errors.append(f"google_news[{park_id}] dropped invalid: {reason}")
            continue
        records.append(rec)
    return records, dropped, errors, raw_meta


def fetch_wra_bulletins() -> tuple[list[dict], int, list[str], dict]:
    records: list[dict] = []
    dropped = 0
    errors: list[str] = []
    raw_meta: dict[str, Any] = {"pages": []}

    for page_url in WRA_PAGES:
        body, err = http_fetch(page_url, timeout=15)
        entry: dict[str, Any] = {"url": page_url}
        if err or body is None:
            errors.append(f"wra_bulletin {err}")
            entry["error"] = err
            raw_meta["pages"].append(entry)
            continue

        entry["bytes"] = len(body)
        items = parse_rss_items(body) if body.lstrip()[:200].lower().startswith(
            ("<?xml", "<rss", "<feed")
        ) else []
        if items:
            entry["mode"] = "rss"
            for item in items[:40]:
                entry.setdefault("items", []).append(
                    {"title": item["title"][:300], "pubDate_raw": item["pub_date_raw"]}
                )
                published = parse_published_at(item["pub_date_raw"])
                if published is None:
                    dropped += 1
                    continue
                title = strip_html(item["title"])
                url_item = (item["url"] or "").strip()
                if not title or not url_item:
                    dropped += 1
                    continue
                rec = make_record(
                    park_id="national",
                    source_type="wra_bulletin",
                    source_name="經濟部水利署公開新聞與供水情勢",
                    published_at=published,
                    title=title,
                    content=strip_html(item["description"])[:1000] or title,
                    url=url_item,
                    is_provisional=True,
                )
                ok, reason = validate_bulletin_record(rec)
                if not ok:
                    dropped += 1
                    errors.append(f"wra_bulletin dropped invalid: {reason}")
                    continue
                records.append(rec)
        else:
            entry["mode"] = "html"
            articles = extract_html_articles(body, page_url, limit=40)
            entry["articles_found"] = len(articles)
            for art in articles:
                entry.setdefault("items", []).append(
                    {"title": art["title"][:300], "raw_date": art["raw_date"]}
                )
                rec = make_record(
                    park_id="national",
                    source_type="wra_bulletin",
                    source_name="經濟部水利署公開新聞與供水情勢",
                    published_at=art["published_at"],
                    title=art["title"],
                    content=f"經濟部水利署公開頁面文章：{art['title']}",
                    url=art["url"],
                    is_provisional=True,
                )
                ok, reason = validate_bulletin_record(rec)
                if not ok:
                    dropped += 1
                    errors.append(f"wra_bulletin dropped invalid: {reason}")
                    continue
                records.append(rec)
        raw_meta["pages"].append(entry)

    return records, dropped, errors, raw_meta


def fetch_county_rss(url: str) -> tuple[str | None, str | None]:
    try:
        try:
            import requests
        except ModuleNotFoundError:
            from pip._vendor import requests  # Windows Python with pip only
        with requests.Session() as session:
            response = session.get(url, headers=HTTP_HEADERS, timeout=15)
            response.raise_for_status()
            body = response.content.decode("utf-8-sig")
            if looks_like_challenge(body, response.status_code):
                return None, "anti-bot challenge"
            return body, None
    except ImportError as exc:
        return None, str(exc)
    except (requests.RequestException, UnicodeError) as exc:
        return None, str(exc)


def fetch_cwa_outlook() -> tuple[list[dict], int, list[str], dict]:
    records: list[dict] = []
    dropped = 0
    errors: list[str] = []
    raw_meta: dict[str, Any] = {
        "pages": [],
        "county_rss": [],
        "park_weather_news": {},
        "google_news": {},
    }

    for page_url in CWA_PAGES:
        body, err = http_fetch(page_url, timeout=15)
        entry: dict[str, Any] = {"url": page_url}
        if err or body is None:
            errors.append(f"cwa_outlook {err}")
            entry["error"] = err
            raw_meta["pages"].append(entry)
            continue
        entry["bytes"] = len(body)
        items = parse_rss_items(body) if body.lstrip()[:200].lower().startswith(
            ("<?xml", "<rss", "<feed")
        ) else []
        if items:
            entry["mode"] = "rss"
            for item in items[:40]:
                entry.setdefault("items", []).append(
                    {"title": item["title"][:300], "pubDate_raw": item["pub_date_raw"]}
                )
                published = parse_published_at(item["pub_date_raw"])
                if published is None:
                    dropped += 1
                    continue
                title = strip_html(item["title"])
                url_item = (item["url"] or "").strip()
                if not title or not url_item:
                    dropped += 1
                    continue
                rec = make_record(
                    park_id="national",
                    source_type="cwa_outlook",
                    source_name="中央氣象署長期天氣展望",
                    published_at=published,
                    title=title,
                    content=strip_html(item["description"])[:1000] or title,
                    url=url_item,
                    is_provisional=True,
                )
                ok, reason = validate_bulletin_record(rec)
                if not ok:
                    dropped += 1
                    errors.append(f"cwa_outlook dropped invalid: {reason}")
                    continue
                records.append(rec)
        else:
            entry["mode"] = "html"
            articles = extract_html_articles(body, page_url, limit=30)
            entry["articles_found"] = len(articles)
            for art in articles:
                entry.setdefault("items", []).append(
                    {"title": art["title"][:300], "raw_date": art["raw_date"]}
                )
                rec = make_record(
                    park_id="national",
                    source_type="cwa_outlook",
                    source_name="中央氣象署長期天氣展望",
                    published_at=art["published_at"],
                    title=art["title"],
                    content=f"中央氣象署長期天氣展望：{art['title']}",
                    url=art["url"],
                    is_provisional=True,
                )
                ok, reason = validate_bulletin_record(rec)
                if not ok:
                    dropped += 1
                    errors.append(f"cwa_outlook dropped invalid: {reason}")
                    continue
                records.append(rec)
        raw_meta["pages"].append(entry)

    # 各園區對應縣市之中央氣象署天氣預報 RSS（逐 feed 統計；單一 feed 失敗不影響其他 feed）
    for park_id, feeds in CWA_COUNTY_RSS_BY_PARK.items():
        for county_name, feed_url in feeds:
            entry: dict[str, Any] = {
                "park_id": park_id,
                "county": county_name,
                "url": feed_url,
            }
            body, err = fetch_county_rss(feed_url)
            if err or body is None:
                errors.append(f"cwa_county_rss[{park_id}] {county_name}: {err}")
                entry["error"] = err
                raw_meta["county_rss"].append(entry)
                continue
            entry["bytes"] = len(body)
            items = parse_rss_items(body) if body.lstrip()[:200].lower().startswith(
                ("<?xml", "<rss", "<feed")
            ) else []
            entry["items_found"] = len(items)
            added = 0
            for item in items[:40]:
                entry.setdefault("items", []).append(
                    {"title": item["title"][:300], "pubDate_raw": item["pub_date_raw"]}
                )
                published = parse_published_at(item["pub_date_raw"])
                title = strip_html(item["title"])
                if published is None or not title:
                    dropped += 1
                    continue
                forecast = county_name in {"新竹縣", "臺中市", "臺南市"}
                raw = re.sub(r"(?i)<br\s*/?>", "\n", html.unescape(item["description"]))
                content = "\n".join(line.strip() for line in strip_html(raw).splitlines() if line.strip())
                if published.tzinfo is None:
                    published = published.replace(tzinfo=TW_TZ)
                stamp = published.astimezone(TW_TZ).isoformat()
                digest = hashlib.sha256(f"{stamp}|{title}|{content}".encode()).hexdigest()
                url_item = f"{feed_url}#{digest}"
                rec = make_record(
                    park_id=park_id,
                    source_type="cwa_forecast_7d" if forecast else "cwa_outlook",
                    source_name=(f"中央氣象署官方7天預報｜{county_name}" if forecast
                                 else f"中央氣象署縣市預報（{county_name}）"),
                    published_at=published,
                    title=title,
                    content=content or title,
                    url=url_item,
                    is_provisional=True,
                )
                ok, reason = validate_bulletin_record(rec)
                if not ok:
                    dropped += 1
                    errors.append(
                        f"cwa_county_rss[{park_id}] {county_name} dropped invalid: {reason}"
                    )
                    continue
                records.append(rec)
                added += 1
            entry["records_added"] = added
            raw_meta["county_rss"].append(entry)

    # 各園區氣象降雨新聞（Google News RSS；429 等暫時性錯誤僅記錄，不中斷其他園區）
    for park_id, query in CWA_PARK_WEATHER_QUERIES.items():
        source_name = f"中央氣象署／氣象降雨新聞（{PARK_LABEL[park_id]}）"
        g_records, g_dropped, g_errors, g_meta = fetch_google_news(
            query,
            park_id,
            "cwa_outlook",
            source_name,
            CWA_PARK_WEATHER_MAX_ITEMS,
        )
        records.extend(g_records)
        dropped += g_dropped
        errors.extend(g_errors)
        raw_meta["park_weather_news"][park_id] = g_meta

    # 補充：Google News 查詢（確保取得帶真實 published_at 的氣象展望訊息）
    g_records, g_dropped, g_errors, g_meta = fetch_google_news(
        CWA_GOOGLE_NEWS_QUERY,
        "national",
        "cwa_outlook",
        "中央氣象署長期天氣展望（Google News RSS）",
        GOOGLE_NEWS_MAX_ITEMS,
    )
    records.extend(g_records)
    dropped += g_dropped
    errors.extend(g_errors)
    raw_meta["google_news"] = g_meta

    return records, dropped, errors, raw_meta


def run_live(dry_run: bool = False) -> dict:
    stats: dict[str, Any] = {
        "mode": "live",
        "filtered_infra_pr": 0,
        "records_built": 0,
        "dropped_missing_published_at": 0,
        "dropped_invalid_record": 0,
        "inserted_new": 0,
        "by_park": {},
        "by_source_type": {},
        "source_errors": [],
        "sources": {},
    }
    records: list[dict] = []

    # 來源 1｜Google News RSS（三大園區）
    for park_id, queries in GOOGLE_NEWS_QUERIES.items():
        for idx, query in enumerate(queries[:2], start=1):
            source_name = f"Google News RSS｜{PARK_LABEL[park_id]}"
            recs, dropped, errors, meta = fetch_google_news(
                query,
                park_id,
                "park_news",
                source_name,
                GOOGLE_NEWS_MAX_ITEMS,
            )
            stats["filtered_infra_pr"] += meta.get("filtered_infra_pr", 0)
            records.extend(recs)
            stats["dropped_missing_published_at"] += dropped
            stats["source_errors"].extend(errors)
            stats["sources"][f"google_news_{park_id}_{idx}"] = meta

    # 來源 2｜水利署公開新聞／供水情勢
    wra_recs, wra_dropped, wra_errors, wra_meta = fetch_wra_bulletins()
    records.extend(wra_recs)
    stats["dropped_missing_published_at"] += wra_dropped
    stats["source_errors"].extend(wra_errors)
    stats["sources"]["wra_bulletin"] = wra_meta

    # 來源 3｜中央氣象署長期天氣展望
    cwa_recs, cwa_dropped, cwa_errors, cwa_meta = fetch_cwa_outlook()
    records.extend(cwa_recs)
    stats["dropped_missing_published_at"] += cwa_dropped
    stats["source_errors"].extend(cwa_errors)
    stats["sources"]["cwa_outlook"] = cwa_meta

    for rec in records:
        stats["records_built"] += 1
        stats["by_park"][rec["park_id"]] = stats["by_park"].get(rec["park_id"], 0) + 1
        st = rec["source_type"]
        stats["by_source_type"][st] = stats["by_source_type"].get(st, 0) + 1

    for warning in FETCH_WARNINGS:
        if warning not in stats["source_errors"]:
            stats["source_errors"].append(warning)

    stats["inserted_new"] = insert_bulletins(records, dry_run=dry_run)

    # 原始抓取結果存檔
    try:
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        archive_path = ARCHIVE_DIR / f"fetch_{stamp}.json"
        payload = {
            "job_name": JOB_NAME,
            "fetched_at": dt.datetime.now(TW_TZ).isoformat(),
            "user_agent": USER_AGENT,
            "dry_run": dry_run,
            "stats": stats,
            "sources": stats["sources"],
            "records_preview": records[:50],
        }
        archive_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        stats["archive_path"] = str(archive_path)
    except Exception as exc:
        stats["source_errors"].append(f"archive write failed: {exc}")

    return stats


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="水利署歷史預警回補 + 公開新聞／氣象展望抓取 → automation.news_bulletins"
    )
    parser.add_argument(
        "--backfill-warnings",
        action="store_true",
        help="從 automation.wra_drought_warnings 回補歷史枯旱預警通報",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="抓取 Google News RSS / 水利署公開新聞 / 氣象署長期展望",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只抓取與統計，不寫入資料庫",
    )
    args = parser.parse_args(argv)

    do_backfill = args.backfill_warnings
    do_live = args.live
    if not do_backfill and not do_live:
        do_backfill = True
        do_live = True

    all_stats: dict[str, Any] = {
        "job_name": JOB_NAME,
        "dry_run": args.dry_run,
        "started_at": dt.datetime.now(TW_TZ).isoformat(),
        "modes": [],
    }

    total_inserted = 0
    total_dropped = 0
    total_fetched = 0
    errors: list[str] = []

    if do_backfill:
        print("[backfill] 讀取 automation.wra_drought_warnings …")
        stats = run_backfill(dry_run=args.dry_run)
        all_stats["modes"].append(stats)
        total_inserted += stats["inserted_new"]
        total_dropped += stats["dropped_missing_published_at"]
        total_fetched += stats["records_built"]
        errors.extend(stats["source_errors"])
        print(
            f"[backfill] source_rows={stats['source_rows']} built={stats['records_built']} "
            f"dropped_missing_published_at={stats['dropped_missing_published_at']} "
            f"inserted_new={stats['inserted_new']} by_park={stats['by_park']}"
        )

    if do_live:
        print("[live] 抓取公開新聞來源 …")
        stats = run_live(dry_run=args.dry_run)
        all_stats["modes"].append(stats)
        total_inserted += stats["inserted_new"]
        total_dropped += stats["dropped_missing_published_at"]
        total_fetched += stats["records_built"]
        errors.extend(stats["source_errors"])
        print(
            f"[live] built={stats['records_built']} "
            f"dropped_missing_published_at={stats['dropped_missing_published_at']} "
            f"inserted_new={stats['inserted_new']} by_source_type={stats['by_source_type']}"
        )
        for err in stats["source_errors"]:
            print(f"[live][warn] {err}", file=sys.stderr)
        if stats.get("archive_path"):
            print(f"[live] archive: {stats['archive_path']}")

    all_stats["fetched_count"] = total_fetched
    all_stats["dropped_missing_published_at"] = total_dropped
    all_stats["inserted_new"] = total_inserted
    all_stats["source_errors"] = errors
    all_stats["finished_at"] = dt.datetime.now(TW_TZ).isoformat()

    status = "success" if not errors else "partial"
    try:
        record_crawl_run(
            status=status,
            rows_upserted=total_inserted,
            details=all_stats,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"[crawl_runs] 寫入失敗: {exc}", file=sys.stderr)

    print(
        f"OK {JOB_NAME} | fetched={total_fetched} "
        f"dropped_missing_published_at={total_dropped} inserted_new={total_inserted} "
        f"errors={len(errors)} dry_run={args.dry_run}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
