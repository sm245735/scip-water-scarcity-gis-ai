# -*- coding: utf-8 -*-
"""
5×5 風險矩陣評分管線（M2）：新聞文本抽樣 → MiniMax(M4) 批次評分 → risk.matrix_5x5_daily → 盲測／人工標註匯出。

【設計原則】
1. 只讀 public.reservoir_daily / automation.news_bulletins，只寫 risk.matrix_5x5_daily 與 data/automation/*。
   絕不修改 public / recovery schema、既有表，也不動 data/recovery/20260920/。
2. 僅使用 Python 標準函式庫 + subprocess 呼叫 docker exec psql（不依賴 psycopg2 / sklearn）。
3. 防未來資訊洩漏：歷史日期 d 只允許配對 data_date <= d 的最近一筆有效蓄水率；
   最新日則優先採 config/parks_config.json 的 latest_date / latest_storage_pct。

CLI：
    python src/automation/score_matrix_5x5.py --prepare-batch
    python src/automation/score_matrix_5x5.py --score-with-mcode
    python src/automation/score_matrix_5x5.py --upsert-matrix
    python src/automation/score_matrix_5x5.py --export-audit-and-human
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"
PARKS_CONFIG = CONFIG_DIR / "parks_config.json"

DATA_DIR = REPO_ROOT / "data" / "automation"
SCORING_DIR = DATA_DIR / "scoring_m2"
BATCH_INPUT_JSON = SCORING_DIR / "batch_input.json"
SCORES_JSON = SCORING_DIR / "minimax_scores.json"
CACHE_JSON = SCORING_DIR / "minimax_scores_cache.json"
AUDIT_30_JSON = SCORING_DIR / "astra_audit_input_30.json"
HUMAN_GOLD_25_CSV = DATA_DIR / "human_gold_25.csv"

CONTAINER = "thesis-recovery-db-1"
PARK_IDS = ("hsinchu", "central", "southern")
LATEST_SOURCE_TYPES = ("park_news", "wra_bulletin", "cwa_outlook")
LIGHTS = ("藍燈", "綠燈", "黃燈", "橘燈", "紅燈")
SCORER_MODEL = "minimax_m4_mcode"
PROB_MODEL_VERSION = {
    "hsinchu": "recovery_lstm_v2_frozen+phase_a_prob",
    "central": "phase_a_storage_prob_baseline_v1",
    "southern": "phase_a_storage_prob_baseline_v1",
}
# 預設基準機率模型版本（查不到 champion 時的退場值）
DEFAULT_PROB_MODEL_VERSION = "phase_a_storage_prob_baseline_v1"
# 水情／氣候相關性關鍵字（挑選「最新代表公報」證據時使用）
WATER_RELEVANCE_KEYWORDS: tuple[str, ...] = (
    "水庫",
    "蓄水",
    "限水",
    "旱",
    "枯旱",
    "水情",
    "供水",
    "缺水",
    "再生水",
    "珍珠串",
    "降雨",
    "梅雨",
    "颱風",
    "雨量",
    "降雨機率",
)
# 非水情雜訊（災防系統／不動產／氣候入口網站等），不得作為風險矩陣代表證據
NON_WATER_NOISE_KEYWORDS: tuple[str, ...] = (
    "防減災系統",
    "盤點用地",
    "不去桃園",
    "設廠",
    "NCDR 天氣與氣候監測",
    "天氣與氣候監測",
)
# 官方水利署通報：一律視為水情相關（永遠合格）
OFFICIAL_WATER_SOURCE_TYPES: tuple[str, ...] = ("wra_drought_warning", "wra_bulletin")
# 已知隔離異常日（DB 污染值，見 doc/論文日誌 2021-01-22 0.11% 事件）
ISOLATED_DATES = ("2021-01-22",)
# 單日跳變隔離門檻（pp），用於排除「單日異常日」
JUMP_GUARD_PP = 30.0
AUDIT_SEED = 20261226

# ---------------------------------------------------------------------------
# 純函式（供單元測試直接 import）
# ---------------------------------------------------------------------------


def storage_to_scarcity_prob(storage_pct: float, horizon: int = 14) -> float:
    """蓄水率 → 基準缺水警戒機率 P(E)（%），Phase A / M2 基準版。

    以警戒門檻 30% 為中心的 sigmoid；horizon=14 不確定度較大，斜率較緩。
    """
    scale = 11.0 if horizon == 14 else 8.5
    z = (30.0 - float(storage_pct)) / scale
    prob = 100.0 / (1.0 + math.exp(-z))
    return round(max(0.1, min(99.9, prob)), 2)


def prob_to_likelihood(prob_pct: float) -> int:
    """P(E) → L1–L5（THESIS_SPEC.md 機率分級）。"""
    p = float(prob_pct)
    if p < 20.0:
        return 1
    if p < 40.0:
        return 2
    if p < 60.0:
        return 3
    if p < 80.0:
        return 4
    return 5


def score_to_light(score: int) -> str:
    """risk_score → 水利署五級燈號。"""
    s = int(score)
    if s <= 4:
        return "藍燈"
    if s <= 9:
        return "綠燈"
    if s <= 14:
        return "黃燈"
    if s <= 19:
        return "橘燈"
    return "紅燈"


#: I1–I5 影響等級 → 水利署五級燈號
IMPACT_LIGHT_MAP: dict[int, str] = {1: "藍燈", 2: "綠燈", 3: "黃燈", 4: "橘燈", 5: "紅燈"}

#: 官方水利署通報的限水等級 → I1–I5（由高嚴重度往低序，避免日後新增關鍵字互相覆蓋）
WRA_OFFICIAL_IMPACT_RULES: tuple[tuple[int, str], ...] = (
    (5, "三階限水"),
    (4, "二階限水"),
    (3, "一階限水"),
    (2, "水情稍緊"),
    (1, "水情正常"),
)

RULE_ALERT_TERMS = (
    (5, ("水情紅燈", "亮紅燈", "轉紅燈", "三階限水", "供五停二")),
    (4, ("水情橘燈", "亮橘燈", "轉橘燈", "二階限水", "減量供水")),
    (3, ("水情黃燈", "亮黃燈", "轉黃燈", "減壓供水", "一階限水")),
    (2, ("水情綠燈", "亮綠燈", "轉綠燈", "水情提醒綠燈", "水情稍緊")),
    (1, ("水情藍燈", "轉藍燈", "水情正常")),
)

RESILIENCE_TITLE = re.compile(r"告別.*大旱|珍珠串|完工|動土|擴建|韌性網|超前部署|不缺水|蓄水率100%")
ACTIVE_ALERT = re.compile(r"限水|亮黃燈|亮橘燈|亮紅燈|減壓|減量|告急|不足[12一兩]成|個位數")

RULE_IMPACT_KEYWORDS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        5,
        ("個位數", "不足1成", "不足一成", "跌破10%"),
    ),
    (
        4,
        (
            "不足2成",
            "不足兩成",
            "逼近10%",
            r"剩\s*9\.",
            "吃緊",
            "大旱",
        ),
    ),
    (
        3,
        (
            "偏乾",
            "枯水期",
            "人工增雨",
            "告急",
            "喊渴",
            "解不了渴",
            "旱象",
            "水權分配",
        ),
    ),
    (
        2,
        (
            "低於五成",
            "低於5成",
            "防持續性豪雨",
            "豪雨威脅",
            "一級開設",
            "颱風",
            "預警",
            "防減災",
        ),
    ),
)


def parse_wra_official_impact(title: str, content: str) -> tuple[int, str]:
    """由水利署官方通報判定 I1–I5 影響等級（回傳等級與命中註記）。

    對應經濟部旱災計畫：正常→I1、稍緊→I2、一階限水→I3、二階限水→I4、三階限水→I5。
    通報未載明等級時一律視為 I1（藍燈）。
    """
    text = f"{title or ''}\n{content or ''}"
    for level, keyword in WRA_OFFICIAL_IMPACT_RULES:
        if keyword in text:
            return level, keyword
    return 1, "水利署通報無異常等級註記"


def classify_rule_impact(
    title: str, content: str, source_type: str | None = None
) -> tuple[int, str]:
    """以關鍵字規則初判公報的缺水影響等級（I1–I5）。

    優先採用最嚴重的明確燈號，再判斷正向建設標題，最後依一般關鍵字由重到輕判定。
    ``source_type`` 目前各來源共用同一組規則，保留供後續按來源微調。
    """
    _ = source_type  # 保留參數：目前各來源共用同一組關鍵字規則
    text = f"{title or ''}\n{content or ''}"
    for level, terms in RULE_ALERT_TERMS:
        for term in terms:
            if term in text:
                return level, f"規則初判：命中「{term}」"

    if RESILIENCE_TITLE.search(title or "") and not ACTIVE_ALERT.search(text):
        return 1, "規則初判：供水韌性／正向建設"

    for level, keywords in RULE_IMPACT_KEYWORDS:
        for keyword in keywords:
            if re.search(keyword, text):
                return level, f"規則初判：命中「{keyword}」"
    return 1, "規則初判：無顯著缺水警訊"


def bulletin_text(row: dict[str, Any]) -> str:
    """取出公報可見文字（標題 + 內容），供關鍵字比對。"""
    parts: list[str] = []
    for key in ("title", "content", "content_text", "summary"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    return " ".join(parts)


def is_official_water_bulletin(row: dict[str, Any]) -> bool:
    """官方水利署通報（旱災警告／水情公報）一律視為水情相關。"""
    return str(row.get("source_type") or "") in OFFICIAL_WATER_SOURCE_TYPES


def is_non_water_noise(row: dict[str, Any]) -> bool:
    """判斷是否為非水情雜訊（災防系統／不動產／氣候入口網站等）。"""
    text = bulletin_text(row)
    return any(key in text for key in NON_WATER_NOISE_KEYWORDS)


def is_water_relevant(row: dict[str, Any]) -> bool:
    """公報是否與水情／氣候（降雨、乾旱、供水）相關。"""
    if is_official_water_bulletin(row):
        return True
    if is_non_water_noise(row):
        return False
    text = bulletin_text(row)
    return any(key in text for key in WATER_RELEVANCE_KEYWORDS)


def evidence_tier(row: dict[str, Any]) -> int:
    """代表證據優先級：0 官方 > 1 水情相關 > 2 其他非雜訊 > 3 雜訊（最後手段）。"""
    if is_official_water_bulletin(row):
        return 0
    if is_water_relevant(row):
        return 1
    if not is_non_water_noise(row):
        return 2
    return 3


def _evidence_sort_key(row: dict[str, Any]) -> tuple[str, str, int]:
    return (
        str(row.get("published_date") or ""),
        str(row.get("published_at") or ""),
        int(row.get("impact_level") or 0),
    )


def select_latest_evidence(
    pool: list[dict[str, Any]], fallback: list[dict[str, Any]] | None = None
) -> dict[str, Any] | None:
    """挑出「最新代表公報」：先依水情相關性分級，再於同級取最新者。

    - tier 0：官方水利署通報（永遠合格）
    - tier 1：含水情／氣候關鍵字
    - tier 2：非水情但非雜訊（僅在無水情資料時使用）
    - tier 3：非水情雜訊（最後手段；若有 fallback 且層級更佳則改用 fallback）
    """
    if not pool and not fallback:
        return None

    def _best(candidates: list[dict[str, Any]]) -> tuple[int | None, dict[str, Any] | None]:
        for tier in (0, 1, 2, 3):
            sub = [s for s in candidates if evidence_tier(s) == tier]
            if sub:
                return tier, sorted(sub, key=_evidence_sort_key, reverse=True)[0]
        return None, None

    tier, chosen = _best(pool)
    if fallback:
        ftier, fchosen = _best(fallback)
        if fchosen is not None and (tier is None or (ftier is not None and ftier < tier)):
            return fchosen
    return chosen


def extract_json_array(raw_text: str) -> list[dict]:
    """從 LLM 回覆中強健擷取 JSON 陣列；失敗拋 ValueError。"""
    if raw_text is None:
        raise ValueError("empty LLM response")
    text = str(raw_text).strip()
    if not text:
        raise ValueError("empty LLM response")

    candidates: list[str] = []

    # 1) fenced block（```json ... ``` 或 ``` ... ```）
    for m in re.finditer(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE):
        block = m.group(1).strip()
        if block:
            candidates.append(block)

    # 2) 全文（若本身就是 JSON）
    candidates.append(text)

    # 3) 第一個 '[' 到最後一個 ']'
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        candidates.append(text[start : end + 1])

    # 4) 逐位置 raw_decode（容忍尾隨文字）
    for pos in range(len(text)):
        if text[pos] != "[":
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[pos:])
        except ValueError:
            continue
        if isinstance(obj, list):
            candidates.append(json.dumps(obj, ensure_ascii=False))

    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
        if isinstance(parsed, dict):
            for key in ("scores", "results", "items", "data"):
                if isinstance(parsed.get(key), list):
                    return [x for x in parsed[key] if isinstance(x, dict)]
    raise ValueError("could not extract JSON array from LLM response")


# ---------------------------------------------------------------------------
# DB / 設定存取
# ---------------------------------------------------------------------------


def sql_lit(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, (int, float)):
        return str(val)
    return "'" + str(val).replace("'", "''") + "'"


def run_psql(sql: str, timeout: int = 120) -> str:
    """以 psql 執行 SQL（僅標準函式庫；雙模式）。

    - ``PGHOST`` 有值 → 容器內（``db_net``）直接呼叫原生 ``psql``；
      密碼僅由 ``PGPASSWORD`` 環境變數帶入（絕不出現在命令列參數）。
    - ``PGHOST`` 為空 → Windows 主機，沿用 ``docker exec -i ... psql``。
    """
    pg_host = os.environ.get("PGHOST", "").strip()
    if pg_host:
        cmd = [
            "psql", "-h", pg_host,
            "-p", os.environ.get("PGPORT", "5432"),
            "-U", os.environ.get("PGUSER", "thesis"),
            "-d", os.environ.get("PGDATABASE", "thesis_recovery"),
            "-v", "ON_ERROR_STOP=1", "-t", "-A",
        ]
    else:
        cmd = [
            "docker", "exec", "-i", CONTAINER,
            "psql", "-U", "thesis", "-d", "thesis_recovery",
            "-v", "ON_ERROR_STOP=1", "-t", "-A",
        ]
    proc = subprocess.run(
        cmd,
        input=sql,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def psql_json(sql: str) -> Any:
    out = run_psql(sql)
    if not out:
        return None
    return json.loads(out)


def load_parks_config() -> dict[str, dict[str, Any]]:
    with PARKS_CONFIG.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    result: dict[str, dict[str, Any]] = {}
    for park in cfg.get("parks", []):
        pid = park.get("park_id")
        if pid not in PARK_IDS:
            continue
        primary_id = park.get("primary_reservoir_id")
        latest_date = None
        latest_pct = None
        for r in park.get("reservoirs", []):
            if r.get("reservoir_id") == primary_id:
                latest_date = r.get("latest_date")
                latest_pct = r.get("latest_storage_pct")
                break
        result[pid] = {
            "park_id": pid,
            "park_name": park.get("park_name"),
            "primary_reservoir_id": primary_id,
            "latest_date": latest_date,
            "latest_storage_pct": latest_pct,
        }
    return result


# ---------------------------------------------------------------------------
# 分層抽樣（--prepare-batch）
# ---------------------------------------------------------------------------

# 嚴重度關鍵字分層：三階 → 正常/解除
SEVERITY_STRATA: list[tuple[str, tuple[str, ...]]] = [
    ("tier3_分區停止", ("三階", "第三階段", "分區", "停水", "停止供水", "供五停二", "定點供水")),
    ("tier2_減量", ("二階", "第二階段", "減量")),
    ("tier1_減壓", ("一階", "第一階段", "減壓")),
    ("tight_稍緊提醒", ("稍緊", "提醒", "注意", "偏高", "偏乾")),
    ("normal_解除", ("解除", "正常", "無虞", "解除警戒")),
]


def _match_stratum(row: dict[str, Any]) -> str:
    text = f"{row.get('title', '')} {row.get('content', '')}"
    for name, kws in SEVERITY_STRATA:
        if any(k in text for k in kws):
            return name
    return "other"


def _select_by_year(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """每個年份取一筆（該年最新者），並依日期排序輸出。"""
    by_year: dict[int, dict[str, Any]] = {}
    for r in rows:
        try:
            y = int(str(r.get("published_date", ""))[:4])
        except ValueError:
            y = 0
        cur = by_year.get(y)
        if cur is None or str(r.get("published_at", "")) > str(cur.get("published_at", "")):
            by_year[y] = r
    return [by_year[y] for y in sorted(by_year)]


def stratified_history(rows: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
    """歷史 wra_drought_warning 分層抽樣：跨嚴重度層 × 跨年份，避免集中在同一天。"""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        buckets.setdefault(_match_stratum(r), []).append(r)
    order = [name for name, _ in SEVERITY_STRATA] + ["other"]
    lanes = [[r for r in _select_by_year(buckets.get(name, []))] for name in order]
    picked: list[dict[str, Any]] = []
    seen: set[int] = set()
    idx = 0
    while len(picked) < limit:
        progressed = False
        for lane in lanes:
            if idx < len(lane):
                progressed = True
                r = lane[idx]
                if r["id"] not in seen:
                    seen.add(r["id"])
                    picked.append(r)
                    if len(picked) >= limit:
                        break
        if not progressed:
            break
        idx += 1
    # 若分層不足，用剩餘（不同日期）補滿
    if len(picked) < limit:
        rest = sorted(
            [r for r in rows if r["id"] not in seen],
            key=lambda r: str(r.get("published_at", "")),
            reverse=True,
        )
        for r in rest:
            if len(picked) >= limit:
                break
            picked.append(r)
            seen.add(r["id"])
    return picked


def fetch_bulletins() -> list[dict[str, Any]]:
    sql = (
        "SELECT COALESCE(json_agg(t ORDER BY t.published_at DESC), '[]'::json) FROM ("
        "  SELECT id, park_id, source_type, source_name,"
        "         published_date::text AS published_date,"
        "         published_at::text AS published_at,"
        "         title, content, url"
        "  FROM automation.news_bulletins"
        "  WHERE park_id IN ('hsinchu','central','southern','national')"
        "    AND content IS NOT NULL"
        ") t;"
    )
    rows = psql_json(sql) or []
    return [r for r in rows if isinstance(r, dict)]


def build_batch() -> list[dict[str, Any]]:
    rows = fetch_bulletins()
    by_park: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_park.setdefault(r["park_id"], []).append(r)

    batch: list[dict[str, Any]] = []
    taken: set[int] = set()

    for park_id in PARK_IDS:
        park_rows = by_park.get(park_id, [])
        # (1) 最新公開抓取項目（park_news / wra_bulletin / cwa_outlook）
        latest = [
            r
            for r in park_rows
            if r["source_type"] in LATEST_SOURCE_TYPES
            and r["id"] not in taken
        ]
        latest.sort(key=lambda r: str(r.get("published_at", "")), reverse=True)
        latest = latest[:6]
        for r in latest:
            taken.add(r["id"])
            batch.append(r)

        # (2) 歷史各級水利署通報（嚴重度 × 年份分層）
        hist = [r for r in park_rows if r["source_type"] == "wra_drought_warning" and r["id"] not in taken]
        hist.sort(key=lambda r: str(r.get("published_at", "")), reverse=True)
        picked = stratified_history(hist, limit=12)
        for r in picked:
            taken.add(r["id"])
            batch.append(r)

    # (3) national cwa_outlook：最新情境參考（不計入三園區平衡）
    national = [
        r
        for r in by_park.get("national", [])
        if r["source_type"] == "cwa_outlook" and r["id"] not in taken
    ]
    national.sort(key=lambda r: str(r.get("published_at", "")), reverse=True)
    for r in national[:3]:
        taken.add(r["id"])
        batch.append(r)

    # 全域排序：園區分組 + 發布日期（新→舊）
    park_order = {p: i for i, p in enumerate(PARK_IDS)}
    batch.sort(key=lambda r: str(r.get("published_at", "")), reverse=True)
    batch.sort(key=lambda r: park_order.get(r["park_id"], 99))
    return batch


def prepare_batch_cmd() -> int:
    batch = build_batch()
    if not batch:
        print("[prepare-batch] ERROR: automation.news_bulletins 查無可用資料", file=sys.stderr)
        return 1
    if len(batch) > 60:
        batch = batch[:60]
    SCORING_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(),
        "purpose": "M2 5×5 風險矩陣評分批次輸入（三園區分層代表性文本）",
        "count": len(batch),
        "items": [
            {
                "bulletin_id": int(r["id"]),
                "park_id": r["park_id"],
                "source_type": r["source_type"],
                "source_name": r.get("source_name", ""),
                "published_date": r.get("published_date"),
                "published_at": r.get("published_at"),
                "title": r.get("title", ""),
                "content": r.get("content", ""),
                "url": r.get("url", ""),
            }
            for r in batch
        ],
    }
    with BATCH_INPUT_JSON.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    by_park: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for it in payload["items"]:
        by_park[it["park_id"]] = by_park.get(it["park_id"], 0) + 1
        by_type[it["source_type"]] = by_type.get(it["source_type"], 0) + 1
    print(f"[prepare-batch] wrote {BATCH_INPUT_JSON} | total={len(batch)} | by_park={by_park} | by_type={by_type}")
    return 0


# ---------------------------------------------------------------------------
# MiniMax 批次評分（--score-with-mcode）
# ---------------------------------------------------------------------------

PROMPT_HEADER = """你是「供水衝擊與治理嚴重度」評分員（經濟部旱災計畫 5×5 風險矩陣之橫軸 I）。
請依據下列《經濟部旱災災害防救業務計畫》五級水情燈號定義，逐則判定影響等級 I1–I5。

【I1（微弱｜藍燈正常）】
供水無虞、水庫蓄水充足，或明確鋒面／颱風補水展望、解除限水。

【I2（輕微｜綠燈提醒）】
氣象展望偏乾、水情提醒／水情稍緊、宣導節水與提高監測。

【I3（中度｜黃燈減壓）】
減壓供水（一階限水）、啟動備援水井／跨區調度或停灌討論。

【I4（重大｜橙燈減量）】
工業／科學園區大戶強制節水（二階限水，減量 7%～15%+）或啟動水車載水。

【I5（災難｜紅燈分區）】
分區／定點供水（三階限水／供五停二），或高科技產線面臨降載停工威脅。

【對應燈號】I1→藍燈、I2→綠燈、I3→黃燈、I4→橘燈、I5→紅燈。
【判定原則】
1. 僅依據該則文本的標題與內文，禁止臆測未提及之情況。
2. evidence_quote 必須是標題或內文「原文逐字」摘錄之關鍵證據句（不可改寫、不可自行撰寫）。
3. rationale 為簡短中文理由（1–2 句）。
4. 若文本僅為一般氣象／產業新聞且無供水衝擊線索，impact_level 給 1 或 2。

【輸出格式】只輸出合法 JSON 陣列，禁止任何多餘散文、說明或 Markdown 圍欄：
[{"bulletin_id": <int>, "impact_level": <1-5>, "light_alignment": "藍燈|綠燈|黃燈|橘燈|紅燈", "evidence_quote": "<從標題或內文原文逐字摘錄之關鍵證據句>", "rationale": "<簡短中文判定理由>"}]

【待評分項目】共 {n} 筆，bulletin_id 必須與下方完全一致且數量相同：
"""

PROMPT_ITEM = """
--- 項目 {i} ---
bulletin_id: {bid}
park_id: {park}
source_type: {stype}
published_date: {pdate}
標題: {title}
內文:
{content}
"""


def build_prompt(items: list[dict[str, Any]], max_content_chars: int = 1200) -> str:
    parts = [PROMPT_HEADER.replace("{n}", str(len(items)))]
    for i, it in enumerate(items, start=1):
        content = (it.get("content") or "").strip()
        if len(content) > max_content_chars:
            content = content[:max_content_chars] + " …（內文過長已截斷）"
        parts.append(
            PROMPT_ITEM.format(
                i=i,
                bid=it["bulletin_id"],
                park=it.get("park_id", ""),
                stype=it.get("source_type", ""),
                pdate=it.get("published_date", ""),
                title=(it.get("title") or "").strip(),
                content=content,
            )
        )
    parts.append("\n請只回傳 JSON 陣列。")
    return "\n".join(parts)


def resolve_mcode_command() -> list[str]:
    """取得 mcode 執行路徑；Windows .ps1 以 powershell 管道方式呼叫。"""
    exe = shutil.which("mcode")
    if not exe:
        raise RuntimeError("找不到 mcode 執行檔（shutil.which('mcode') 為 None）")
    if exe.lower().endswith(".ps1"):
        return [
            "powershell",
            "-NoProfile",
            "-Command",
            f"$input | & '{exe}' exec --input - --permission smart --timeout 4m",
        ]
    return [exe, "exec", "--input", "-", "--permission", "smart", "--timeout", "4m"]


def call_mcode(prompt: str, timeout: int = 300) -> str:
    cmd = resolve_mcode_command()
    env = dict(__import__("os").environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        cmd,
        input=prompt,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"mcode failed rc={proc.returncode}: {proc.stderr.strip()[:800]}")
    return proc.stdout or ""


def validate_results(items: list[dict[str, Any]], results: list[dict[str, Any]]) -> tuple[bool, str]:
    if not isinstance(results, list):
        return False, "result not a list"
    if len(results) != len(items):
        return False, f"count mismatch {len(results)} != {len(items)}"
    want = {int(it["bulletin_id"]) for it in items}
    got: list[int] = []
    for r in results:
        try:
            got.append(int(r["bulletin_id"]))
        except (KeyError, TypeError, ValueError):
            return False, "missing/invalid bulletin_id"
        lvl = r.get("impact_level")
        if isinstance(lvl, bool) or not isinstance(lvl, (int, float)):
            return False, "impact_level not numeric"
        if int(lvl) != lvl or not (1 <= int(lvl) <= 5):
            return False, f"impact_level out of range: {lvl}"
        if r.get("light_alignment") not in LIGHTS:
            return False, f"bad light_alignment: {r.get('light_alignment')}"
    if set(got) != want:
        return False, f"id mismatch: missing={sorted(want - set(got))} extra={sorted(set(got) - want)}"
    return True, "ok"


def load_cache() -> dict[str, Any]:
    if CACHE_JSON.exists():
        try:
            with CACHE_JSON.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data.setdefault("batches", {})
        except (ValueError, OSError):
            pass
    return {"batches": {}}


def save_cache(cache: dict[str, Any]) -> None:
    SCORING_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_JSON.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    tmp.replace(CACHE_JSON)


def score_batch(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """呼叫 mcode 評分一批；失敗最多重試 1 次。"""
    prompt = build_prompt(items)
    last_err = ""
    for attempt in (1, 2):
        try:
            raw = call_mcode(prompt)
        except Exception as exc:  # noqa: BLE001
            last_err = f"mcode error: {exc}"
            continue
        try:
            results = extract_json_array(raw)
        except ValueError as exc:
            last_err = f"json extract: {exc}"
            continue
        ok, why = validate_results(items, results)
        if ok:
            return results
        last_err = why
    raise RuntimeError(f"batch scoring failed after retry: {last_err}")


def score_with_mcode_cmd(batch_size: int = 12) -> int:
    if not BATCH_INPUT_JSON.exists():
        print(f"[score] ERROR: 找不到 {BATCH_INPUT_JSON}，請先執行 --prepare-batch", file=sys.stderr)
        return 1
    with BATCH_INPUT_JSON.open("r", encoding="utf-8") as f:
        payload = json.load(f)
    items = payload["items"] if isinstance(payload, dict) else payload
    if not items:
        print("[score] ERROR: batch_input.json 無項目", file=sys.stderr)
        return 1

    cache = load_cache()
    batches = [items[i : i + batch_size] for i in range(0, len(items), batch_size)]
    print(f"[score] {len(items)} 筆 / {len(batches)} 批（每批 {batch_size} 筆）")

    failed: list[int] = []
    for bi, batch in enumerate(batches):
        key = hashlib.sha1(
            ",".join(str(it["bulletin_id"]) for it in batch).encode("utf-8")
        ).hexdigest()[:16]
        cached = cache.get(key)
        if cached and validate_results(batch, cached.get("results", []))[0]:
            print(f"[score] batch {bi + 1}/{len(batches)} cache hit ({key})")
            continue
        try:
            results = score_batch(batch)
        except Exception as exc:  # noqa: BLE001
            print(f"[score] batch {bi + 1}/{len(batches)} FAILED: {exc}", file=sys.stderr)
            failed.append(bi)
            continue
        cache[key] = {
            "batch_index": bi,
            "bulletin_ids": [int(it["bulletin_id"]) for it in batch],
            "results": results,
            "scored_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(),
        }
        save_cache(cache)
        print(f"[score] batch {bi + 1}/{len(batches)} ok ({key})")

    # 彙整（cache 優先）
    merged: dict[int, dict[str, Any]] = {}
    for batch in batches:
        key = hashlib.sha1(
            ",".join(str(it["bulletin_id"]) for it in batch).encode("utf-8")
        ).hexdigest()[:16]
        entry = cache.get(key)
        if not entry:
            continue
        for r in entry.get("results", []):
            merged[int(r["bulletin_id"])] = r

    meta = {int(it["bulletin_id"]): it for it in items}
    rows: list[dict[str, Any]] = []
    for bid in sorted(merged):
        r = merged[bid]
        m = meta.get(bid, {})
        rows.append(
            {
                "bulletin_id": bid,
                "park_id": m.get("park_id"),
                "source_type": m.get("source_type"),
                "source_name": m.get("source_name"),
                "published_date": m.get("published_date"),
                "published_at": m.get("published_at"),
                "title": m.get("title"),
                "url": m.get("url"),
                "impact_level": int(r.get("impact_level")),
                "light_alignment": r.get("light_alignment"),
                "evidence_quote": r.get("evidence_quote", ""),
                "rationale": r.get("rationale", ""),
            }
        )

    out = {
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(),
        "scorer_model": SCORER_MODEL,
        "batch_size": batch_size,
        "requested": len(items),
        "scored": len(rows),
        "failed_batches": failed,
        "scores": rows,
    }
    SCORING_DIR.mkdir(parents=True, exist_ok=True)
    with SCORES_JSON.open("w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"[score] wrote {SCORES_JSON} | scored={len(rows)}/{len(items)} | failed_batches={failed}")
    return 0 if rows else 1


# ---------------------------------------------------------------------------
# 矩陣寫入（--upsert-matrix）
# ---------------------------------------------------------------------------


def fetch_asof_storage_rate(reservoir_id: int, target_date: str) -> tuple[str, float] | None:
    """取 data_date <= target_date 的最近一筆有效蓄水率（排除隔離異常日與單日跳變）。"""
    excl = ", ".join(f"DATE '{d}'" for d in ISOLATED_DATES)
    sql = (
        "WITH s AS ("
        "  SELECT rd.data_date, rd.storage_rate,"
        "         LAG(rd.storage_rate) OVER (ORDER BY rd.data_date) AS prev_rate"
        "  FROM public.reservoir_daily rd"
        f"  WHERE rd.reservoir_id = {int(reservoir_id)}"
        "    AND rd.storage_rate IS NOT NULL"
        "    AND rd.storage_rate BETWEEN 0 AND 100"
        f"    AND rd.data_date <> ALL (ARRAY[{excl}])"
        ") "
        "SELECT data_date::text, storage_rate::float8 FROM s "
        f"WHERE data_date <= DATE '{target_date}' "
        f"  AND (prev_rate IS NULL OR ABS(storage_rate - prev_rate) <= {JUMP_GUARD_PP}) "
        "ORDER BY data_date DESC LIMIT 1;"
    )
    out = run_psql(sql)
    if not out:
        return None
    parts = out.splitlines()[-1].split("|")
    if len(parts) != 2:
        return None
    try:
        return parts[0].strip(), float(parts[1])
    except ValueError:
        return None


def fetch_champion_model_version(park_id: str, horizon: int) -> str | None:
    """唯讀查 ``risk.model_registry`` 該 (park_id, horizon) 目前 champion 的 model_version。

    查無 champion 列或 DB 連線失敗時回傳 ``None``（呼叫端退回既有基準字串）。
    """
    sql = (
        "SELECT model_version FROM risk.model_registry "
        f"WHERE park_id = {sql_lit(park_id)} AND horizon = {int(horizon)} "
        "AND role = 'champion' "
        "ORDER BY last_trained_at DESC, model_version DESC LIMIT 1;"
    )
    try:
        out = run_psql(sql, timeout=30)
    except Exception:  # noqa: BLE001 - DB 不可用時不得中斷矩陣寫入
        return None
    if not out:
        return None
    value = out.splitlines()[-1].strip()
    return value or None


def load_scores() -> list[dict[str, Any]]:
    if not SCORES_JSON.exists():
        raise FileNotFoundError(f"找不到 {SCORES_JSON}，請先執行 --score-with-mcode")
    with SCORES_JSON.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        rows = data.get("scores") or data.get("results") or []
    else:
        rows = data
    return [r for r in rows if isinstance(r, dict)]


def fetch_latest_official_wra_bulletin(park_id: str) -> dict[str, Any] | None:
    """唯讀查該園區最新一筆官方水利署通報（wra_drought_warning / wra_bulletin）。

    查無列或 DB 連線失敗時回傳 ``None``（呼叫端維持原代表證據）。
    """
    sql = (
        "SELECT json_agg(json_build_object("
        "'id', id, 'park_id', park_id, 'source_type', source_type, "
        "'published_date', published_date::text, 'published_at', published_at::text, "
        "'title', title, 'content', left(content, 4000), 'url', url)) "
        "FROM (SELECT id, park_id, source_type, published_date, published_at, title, content, url "
        "FROM automation.news_bulletins "
        f"WHERE park_id = {sql_lit(park_id)} "
        "AND source_type IN ('wra_drought_warning', 'wra_bulletin') "
        "ORDER BY published_date DESC, published_at DESC, id DESC LIMIT 1) t;"
    )
    try:
        out = psql_json(sql)
    except Exception as exc:  # noqa: BLE001 - DB 不可用時不得中斷矩陣寫入
        print(f"[upsert] WARN: {park_id} 官方水利署通報查詢失敗：{exc}", file=sys.stderr)
        return None
    if not out or not isinstance(out, list) or not out:
        return None
    row = out[0]
    return row if isinstance(row, dict) else None


def sync_bulletin_impacts() -> int:
    """把 I1–I5 影響等級回寫 ``automation.news_bulletins``（三層優先序）。

    優先序：``wra_official``（官方水利署通報）> ``minimax_m4``（LLM 評分快取）
    > ``rule_scored``（關鍵字規則初判）。函式冪等，可重複執行。
    """
    # (1) 冪等 DDL（僅動到 automation.news_bulletins）
    ddl = (
        "ALTER TABLE automation.news_bulletins "
        "ADD COLUMN IF NOT EXISTS impact_level SMALLINT, "
        "ADD COLUMN IF NOT EXISTS impact_light TEXT, "
        "ADD COLUMN IF NOT EXISTS impact_source TEXT, "
        "ADD COLUMN IF NOT EXISTS impact_rationale TEXT;"
    )
    run_psql(ddl)

    # (2) 讀取全部公報
    sql = (
        "SELECT json_agg(t) FROM ("
        "SELECT id, park_id, source_type, title, content "
        "FROM automation.news_bulletins ORDER BY id) t;"
    )
    rows = psql_json(sql)
    if not isinstance(rows, list):
        rows = []

    # (3) 載入 LLM 評分快取（keyed by bulletin_id）
    cached: dict[int, dict[str, Any]] = {}
    try:
        for s in load_scores():
            bid = s.get("bulletin_id")
            if bid is None:
                continue
            cached[int(bid)] = s
    except (FileNotFoundError, ValueError) as exc:
        print(f"[sync] WARN: 無法載入 {SCORES_JSON}（{exc}），本輪全部以規則初判回寫", file=sys.stderr)

    # (4) 三層優先序判定
    updates: list[tuple[int, int, str, str, str]] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        bid = int(row["id"])
        source_type = str(row.get("source_type") or "")
        title = str(row.get("title") or "")
        content = str(row.get("content") or "")

        if source_type in OFFICIAL_WATER_SOURCE_TYPES:
            level, matched = parse_wra_official_impact(title, content)
            source = "wra_official"
            rationale = f"官方水利署通報：{matched}"
        elif bid in cached:
            c = cached[bid]
            try:
                level = max(1, min(5, int(c.get("impact_level") or 1)))
            except (TypeError, ValueError):
                level = 1
            source = "minimax_m4"
            rationale = str(c.get("rationale") or c.get("evidence_quote") or "LLM 評分結果")
        else:
            level, rationale = classify_rule_impact(title, content, source_type)
            source = "rule_scored"

        light = IMPACT_LIGHT_MAP.get(level, "藍燈")
        updates.append((bid, level, light, source, rationale))

    if not updates:
        print("[sync] WARN: automation.news_bulletins 無可同步的公報列", file=sys.stderr)
        return 1

    # (5) 批次 UPDATE（單一交易）
    stmts = ["BEGIN;"]
    for bid, level, light, source, rationale in updates:
        stmts.append(
            "UPDATE automation.news_bulletins SET "
            f"impact_level = {int(level)}, "
            f"impact_light = {sql_lit(light)}, "
            f"impact_source = {sql_lit(source)}, "
            f"impact_rationale = {sql_lit(rationale)} "
            f"WHERE id = {int(bid)};"
        )
    stmts.append("COMMIT;")
    run_psql("\n".join(stmts), timeout=600)

    # (6) 統計輸出
    by_level: dict[int, int] = {}
    by_source: dict[str, int] = {}
    for _, level, _, source, _ in updates:
        by_level[level] = by_level.get(level, 0) + 1
        by_source[source] = by_source.get(source, 0) + 1
    print(f"[sync] wrote automation.news_bulletins impact fields | rows={len(updates)}")
    for level in sorted(by_level):
        print(f"[sync]   impact_level={level} ({IMPACT_LIGHT_MAP.get(level, '')}) | count={by_level[level]}")
    for source in sorted(by_source):
        print(f"[sync]   impact_source={source} | count={by_source[source]}")
    return 0


def build_matrix_rows() -> list[dict[str, Any]]:
    cfg = load_parks_config()
    scores = load_scores()
    by_park: dict[str, list[dict[str, Any]]] = {}
    for s in scores:
        pid = s.get("park_id")
        if pid in PARK_IDS:
            by_park.setdefault(pid, []).append(s)

    rows: list[dict[str, Any]] = []
    champion_cache: dict[tuple[str, int], str] = {}

    def _prob_model_version(park_id: str, horizon: int) -> str:
        """取得 (park_id, horizon) 目前 champion 模型版本；查無則退回既有基準字串。"""
        key = (str(park_id), int(horizon))
        if key not in champion_cache:
            baseline = PROB_MODEL_VERSION.get(park_id, DEFAULT_PROB_MODEL_VERSION)
            champion = fetch_champion_model_version(park_id, horizon)
            champion_cache[key] = champion or baseline
        return champion_cache[key]

    # (1) 最新代表日期狀態列（h14 + h7）
    for park_id in PARK_IDS:
        meta = cfg.get(park_id)
        if not meta or not meta.get("latest_date"):
            print(f"[upsert] WARN: {park_id} 缺少 latest_date，略過最新列", file=sys.stderr)
            continue
        latest_date = meta["latest_date"]
        latest_pct = meta.get("latest_storage_pct")
        if latest_pct is None:
            print(f"[upsert] WARN: {park_id} 缺少 latest_storage_pct，略過最新列", file=sys.stderr)
            continue
        cands = [s for s in by_park.get(park_id, []) if s.get("source_type") in LATEST_SOURCE_TYPES]
        cands = [s for s in cands if str(s.get("published_date") or "") <= latest_date]
        if not cands:
            # 備援：以該園區「最新通報」為代表（最新一筆 published_date）
            any_c = [
                s for s in by_park.get(park_id, [])
                if str(s.get("published_date") or "") <= latest_date
            ]
            if any_c:
                newest = max(str(s.get("published_date") or "") for s in any_c)
                cands = [s for s in any_c if str(s.get("published_date") or "") == newest]
        if not cands:
            print(f"[upsert] WARN: {park_id} 無可用的最新評分項目，略過最新列", file=sys.stderr)
            continue
        week = (dt.date.fromisoformat(latest_date) - dt.timedelta(days=7)).isoformat()
        recent = [s for s in cands if str(s.get("published_date") or "") >= week]
        pool = recent or cands
        # 代表證據：排除防減災系統／盤點用地／氣候入口網站等非水情雜訊
        chosen = select_latest_evidence(pool, fallback=cands)
        if chosen is None:
            print(f"[upsert] WARN: {park_id} 無可用的最新評分項目，略過最新列", file=sys.stderr)
            continue
        # 官方水利署最新通報（唯讀）：若比快取評分項目更新，改採官方通報為代表證據
        official = fetch_latest_official_wra_bulletin(park_id)
        if official is not None:
            official_date = str(official.get("published_date") or "")
            cached_date = str(chosen.get("published_date") or "")
            if official_date and official_date > cached_date:
                off_level, matched = parse_wra_official_impact(
                    str(official.get("title") or ""), str(official.get("content") or "")
                )
                off_title = str(official.get("title") or "")
                chosen = {
                    "impact_level": off_level,
                    "evidence_quote": f"{off_title}｜官方通報等級：{matched}",
                    "url": official.get("url"),
                    "published_at": official.get("published_at"),
                    "published_date": official_date,
                    "bulletin_id": official.get("id"),
                    "scorer_model": "wra_official_drought_warning",
                }
        impact = int(chosen.get("impact_level"))
        for horizon in (14, 7):
            prob = storage_to_scarcity_prob(float(latest_pct), horizon)
            lik = prob_to_likelihood(prob)
            rows.append(
                {
                    "score_date": latest_date,
                    "park_id": park_id,
                    "horizon": horizon,
                    "prob_scarcity_pct": prob,
                    "likelihood_level": lik,
                    "impact_level": impact,
                    "risk_score": lik * impact,
                    "alert_light": score_to_light(lik * impact),
                    "evidence_quote": chosen.get("evidence_quote"),
                    "source_url": chosen.get("url"),
                    "source_published_at": chosen.get("published_at"),
                    "bulletin_id": chosen.get("bulletin_id"),
                    "scorer_model": chosen.get("scorer_model") or SCORER_MODEL,
                    "prob_model_version": _prob_model_version(park_id, horizon),
                }
            )

    # (2) 歷史 wra_drought_warning 評分列（score_date = published_date, horizon=14）
    for s in scores:
        if s.get("source_type") != "wra_drought_warning":
            continue
        park_id = s.get("park_id")
        if park_id not in PARK_IDS:
            continue
        pub_date = s.get("published_date")
        if not pub_date:
            continue
        meta = cfg.get(park_id) or {}
        reservoir_id = meta.get("primary_reservoir_id")
        if reservoir_id is None:
            continue
        paired = fetch_asof_storage_rate(int(reservoir_id), str(pub_date))
        if paired is None:
            print(f"[upsert] WARN: {park_id} {pub_date} 無可配對蓄水率，略過", file=sys.stderr)
            continue
        _, rate = paired
        prob = storage_to_scarcity_prob(rate, 14)
        lik = prob_to_likelihood(prob)
        impact = int(s.get("impact_level"))
        rows.append(
            {
                "score_date": str(pub_date),
                "park_id": park_id,
                "horizon": 14,
                "prob_scarcity_pct": prob,
                "likelihood_level": lik,
                "impact_level": impact,
                "risk_score": lik * impact,
                "alert_light": score_to_light(lik * impact),
                "evidence_quote": s.get("evidence_quote"),
                "source_url": s.get("url"),
                "source_published_at": s.get("published_at"),
                "bulletin_id": s.get("bulletin_id"),
                "scorer_model": SCORER_MODEL,
                "prob_model_version": _prob_model_version(park_id, 14),
            }
        )

    # (3) 同園區同日同 horizon 去重：保留 impact_level 較高（同分取較新 published_at）
    best: dict[tuple[str, str, int], dict[str, Any]] = {}
    for r in rows:
        key = (r["score_date"], r["park_id"], int(r["horizon"]))
        cur = best.get(key)
        if cur is None:
            best[key] = r
            continue
        if (r["impact_level"], str(r.get("source_published_at") or "")) > (
            cur["impact_level"],
            str(cur.get("source_published_at") or ""),
        ):
            best[key] = r
    return sorted(best.values(), key=lambda r: (r["score_date"], r["park_id"], r["horizon"]))


def upsert_matrix_cmd() -> int:
    rows = build_matrix_rows()
    if not rows:
        print("[upsert] ERROR: 無可寫入的矩陣列", file=sys.stderr)
        return 1
    vals = []
    for r in rows:
        vals.append(
            "("
            f"{sql_lit(r['score_date'])}::date, {sql_lit(r['park_id'])}, {int(r['horizon'])}, "
            f"{float(r['prob_scarcity_pct'])}, {int(r['likelihood_level'])}, {int(r['impact_level'])}, "
            f"{int(r['risk_score'])}, {sql_lit(r['alert_light'])}, {sql_lit(r.get('evidence_quote'))}, "
            f"{sql_lit(r.get('source_url'))}, "
            f"{(sql_lit(r['source_published_at']) + '::timestamptz') if r.get('source_published_at') else 'NULL'}, "
            f"{(str(int(r['bulletin_id'])) if r.get('bulletin_id') else 'NULL')}, "
            f"{sql_lit(r['scorer_model'])}, {sql_lit(r['prob_model_version'])}"
            ")"
        )
    sql = (
        "BEGIN;\n"
        "INSERT INTO risk.matrix_5x5_daily "
        "(score_date, park_id, horizon, prob_scarcity_pct, likelihood_level, impact_level, risk_score, "
        "alert_light, evidence_quote, source_url, source_published_at, bulletin_id, scorer_model, prob_model_version) VALUES\n"
        + ",\n".join(vals)
        + "\nON CONFLICT (score_date, park_id, horizon) DO UPDATE SET "
        "prob_scarcity_pct=EXCLUDED.prob_scarcity_pct, "
        "likelihood_level=EXCLUDED.likelihood_level, "
        "impact_level=EXCLUDED.impact_level, "
        "risk_score=EXCLUDED.risk_score, "
        "alert_light=EXCLUDED.alert_light, "
        "evidence_quote=EXCLUDED.evidence_quote, "
        "source_url=EXCLUDED.source_url, "
        "source_published_at=EXCLUDED.source_published_at, "
        "bulletin_id=EXCLUDED.bulletin_id, "
        "scorer_model=EXCLUDED.scorer_model, "
        "prob_model_version=EXCLUDED.prob_model_version, "
        "computed_at=now();\n"
        "COMMIT;\n"
    )
    run_psql(sql)
    print(f"[upsert] risk.matrix_5x5_daily upsert rows={len(rows)}")
    for r in rows[:8]:
        print(
            f"  - {r['score_date']} {r['park_id']} h{r['horizon']} "
            f"P={r['prob_scarcity_pct']}% L{r['likelihood_level']}×I{r['impact_level']}="
            f"{r['risk_score']} {r['alert_light']}"
        )
    if len(rows) > 8:
        print(f"  … 共 {len(rows)} 列")
    return 0


# ---------------------------------------------------------------------------
# 盲測與人工標註匯出（--export-audit-and-human）
# ---------------------------------------------------------------------------

AUDIT_FIELDS = (
    "bulletin_id",
    "park_id",
    "source_type",
    "source_name",
    "published_date",
    "published_at",
    "title",
    "content",
    "url",
)
MODEL_ONLY_FIELDS = ("impact_level", "light_alignment", "evidence_quote", "rationale")


def _balanced_sample(
    items: list[dict[str, Any]],
    total: int,
    per_park: int,
    rng: random.Random,
) -> list[dict[str, Any]]:
    """分層抽樣：園區平均 + I1–I5 等級輪替。"""
    by_park: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        by_park.setdefault(it["park_id"], []).append(it)

    level_pools: dict[str, dict[int, list[dict[str, Any]]]] = {}
    for pid, rows in by_park.items():
        pools: dict[int, list[dict[str, Any]]] = {lv: [] for lv in range(1, 6)}
        for r in rows:
            pools[int(r.get("impact_level") or 1)].append(r)
        for lv in pools:
            rng.shuffle(pools[lv])
        level_pools[pid] = pools

    def take(pid: str, want: int, used: set[int]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        pools = level_pools.get(pid, {})
        levels = [1, 2, 3, 4, 5]
        rng.shuffle(levels)
        cursor: dict[int, int] = {lv: 0 for lv in levels}
        while len(out) < want:
            progressed = False
            for lv in levels:
                bucket = pools.get(lv, [])
                while cursor[lv] < len(bucket) and bucket[cursor[lv]]["bulletin_id"] in used:
                    cursor[lv] += 1
                if cursor[lv] < len(bucket):
                    progressed = True
                    cand = bucket[cursor[lv]]
                    cursor[lv] += 1
                    if cand["bulletin_id"] in used:
                        continue
                    used.add(cand["bulletin_id"])
                    out.append(cand)
                    if len(out) >= want:
                        break
            if not progressed:
                break
        return out

    used: set[int] = set()
    chosen: list[dict[str, Any]] = []
    for pid in PARK_IDS:
        chosen.extend(take(pid, per_park, used))
    # 不足則由其他園區補足
    if len(chosen) < total:
        for pid in PARK_IDS:
            if len(chosen) >= total:
                break
            need = total - len(chosen)
            extra = take(pid, need, used)
            chosen.extend(extra)
    if len(chosen) < total:
        # 最後手段：任一剩餘項目
        rest = [r for r in items if r["bulletin_id"] not in used]
        rng.shuffle(rest)
        for r in rest:
            if len(chosen) >= total:
                break
            used.add(r["bulletin_id"])
            chosen.append(r)
    rng.shuffle(chosen)
    return chosen[:total]


def export_audit_and_human_cmd() -> int:
    scores = load_scores()
    if not scores:
        print("[export] ERROR: minimax_scores.json 無評分結果", file=sys.stderr)
        return 1
    rng = random.Random(AUDIT_SEED)

    # ---- 盲測檔（嚴格不含模型分數）----
    audit_pool = [
        {
            "bulletin_id": int(s["bulletin_id"]),
            "park_id": s.get("park_id"),
            "source_type": s.get("source_type"),
            "source_name": s.get("source_name"),
            "published_date": s.get("published_date"),
            "published_at": s.get("published_at"),
            "title": s.get("title"),
            "content": s.get("title"),  # 內容以 batch_input 補齊
            "url": s.get("url"),
            "_impact_level": int(s.get("impact_level") or 1),
        }
        for s in scores
        if s.get("park_id") in PARK_IDS
    ]
    # 補上內文
    content_map: dict[int, str] = {}
    if BATCH_INPUT_JSON.exists():
        with BATCH_INPUT_JSON.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        for it in (payload["items"] if isinstance(payload, dict) else payload):
            content_map[int(it["bulletin_id"])] = it.get("content", "")
    for r in audit_pool:
        r["content"] = content_map.get(r["bulletin_id"], r.get("content") or "")

    sampled = _balanced_sample(audit_pool, total=30, per_park=10, rng=rng)
    audit_rows = [{k: r.get(k) for k in AUDIT_FIELDS} for r in sampled]
    for row in audit_rows:
        for bad in MODEL_ONLY_FIELDS:
            row.pop(bad, None)
    SCORING_DIR.mkdir(parents=True, exist_ok=True)
    with AUDIT_30_JSON.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(),
                "purpose": "GPT-6.3 Astra 盲測輸入（不含任何模型評分欄位）",
                "seed": AUDIT_SEED,
                "count": len(audit_rows),
                "items": audit_rows,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print(f"[export] wrote {AUDIT_30_JSON} | count={len(audit_rows)}")

    # ---- 人工黃金標註表（空白，無模型分數）----
    human_pool = [
        {
            "bulletin_id": int(s["bulletin_id"]),
            "park_id": s.get("park_id"),
            "published_date": s.get("published_date"),
            "source_type": s.get("source_type"),
            "title": s.get("title"),
            "content": content_map.get(int(s["bulletin_id"]), ""),
            "url": s.get("url"),
        }
        for s in scores
        if s.get("park_id") in PARK_IDS
    ]
    # 平衡園區 × 來源類型
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in human_pool:
        by_key.setdefault((r["park_id"], r["source_type"]), []).append(r)
    for k in by_key:
        rng.shuffle(by_key[k])
    human_rows: list[dict[str, Any]] = []
    used_h: set[int] = set()
    keys = sorted(by_key.keys())
    idx = 0
    while len(human_rows) < 25 and idx < 500:
        progressed = False
        for k in keys:
            bucket = by_key[k]
            while bucket and bucket[0]["bulletin_id"] in used_h:
                bucket.pop(0)
            if bucket:
                progressed = True
                cand = bucket.pop(0)
                used_h.add(cand["bulletin_id"])
                human_rows.append(cand)
                if len(human_rows) >= 25:
                    break
        if not progressed:
            break
        idx += 1

    header = [
        "sample_id",
        "bulletin_id",
        "park_id",
        "published_date",
        "source_type",
        "title",
        "content_excerpt",
        "url",
        "human_impact_level_1_to_5",
        "human_evidence_quote",
        "human_notes",
    ]
    HUMAN_GOLD_25_CSV.parent.mkdir(parents=True, exist_ok=True)
    with HUMAN_GOLD_25_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for i, r in enumerate(human_rows, start=1):
            excerpt = " ".join((r.get("content") or "").split())[:300]
            w.writerow(
                [
                    f"H{i:03d}",
                    r["bulletin_id"],
                    r.get("park_id", ""),
                    r.get("published_date", ""),
                    r.get("source_type", ""),
                    r.get("title", ""),
                    excerpt,
                    r.get("url", ""),
                    "",
                    "",
                    "",
                ]
            )
    print(f"[export] wrote {HUMAN_GOLD_25_CSV} | count={len(human_rows)}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="5×5 風險矩陣評分管線（M2）")
    parser.add_argument("--prepare-batch", action="store_true", help="分層抽出批次輸入 JSON")
    parser.add_argument("--score-with-mcode", action="store_true", help="以 mcode 批次評分")
    parser.add_argument("--upsert-matrix", action="store_true", help="冪等寫入 risk.matrix_5x5_daily")
    parser.add_argument(
        "--sync-bulletin-impacts",
        action="store_true",
        help="同步 I1–I5 影響等級回寫 automation.news_bulletins",
    )
    parser.add_argument("--export-audit-and-human", action="store_true", help="輸出盲測檔與人工標註表")
    parser.add_argument("--batch-size", type=int, default=12, help="每批筆數（預設 12）")
    args = parser.parse_args(argv)

    if not any(
        [
            args.prepare_batch,
            args.score_with_mcode,
            args.sync_bulletin_impacts,
            args.upsert_matrix,
            args.export_audit_and_human,
        ]
    ):
        parser.print_help()
        return 0

    rc = 0
    if args.prepare_batch:
        rc |= prepare_batch_cmd()
    if args.score_with_mcode:
        rc |= score_with_mcode_cmd(batch_size=max(1, args.batch_size))
    if args.sync_bulletin_impacts:
        rc |= sync_bulletin_impacts()
    if args.upsert_matrix:
        rc |= upsert_matrix_cmd()
    if args.export_audit_and_human:
        rc |= export_audit_and_human_cmd()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
