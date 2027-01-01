#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""論文儀表板管理後端（純 Python 3.14 標準庫，無第三方套件依賴）。

提供本機／容器化儀表板的狀態 API、受白名單限制的操作 API、登入驗證、
HttpOnly Cookie Session、RBAC 權限控管、使用者維護管理 API，
以及受控的背景工作（僅允許同時 1 個任務執行）。

安全邊界（不可放寬）：
1. 預設僅允許本機 loopback 主機（127.0.0.1 / localhost / ::1）；
   僅在明確傳入 ``--allow-remote`` 或 ``WEB_BIND_HOST=0.0.0.0`` 時才允許
   綁定 0.0.0.0（供 Docker 容器對外由 Nginx 轉發）。
2. 所有子程序皆以 list argv 呼叫，嚴禁 shell=True。
3. CORS 僅回應允許來源（null 或 http://127.0.0.1|localhost[:port] 或 PUBLIC_HOSTS）。
4. 唯讀 protected schema / 保護目錄；DB 寫入僅限 risk.model_registry（走既有 gate）。
5. 同一時間僅允許 1 個背景任務（否則 HTTP 409）。
6. 任務參數以純函式 validate_job_request() 做嚴格白名單驗證。
7. 受保護的 POST 一律要求 X-Admin-Token（session csrf_token）比對通過。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import importlib.util
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

# ---------------------------------------------------------------------------
# 基本常數
# ---------------------------------------------------------------------------

# REPO_ROOT = <repo>/src/dashboard/admin_server.py -> parents[2] 即為 repo 根目錄
REPO_ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}

# CORS 白名單：null 或 http://127.0.0.1[:port] / http://localhost[:port]
CORS_ORIGIN_RE = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d{1,5})?$")

ALLOWED_ACTIONS = (
    "retrain_models",
    "crawl_news",
    "run_qc_gates",
    "score_matrix_5x5",
    "rebuild_dashboards",
    "run_tests",
)
ALLOWED_PARKS = ("hsinchu", "central", "southern")
ALLOWED_HORIZONS = (7, 14)

MAX_BODY_BYTES = 64 * 1024  # 64KB
ADMIN_CSRF_TOKEN = secrets.token_urlsafe(32)  # 每次啟動產生隨機 CSRF 權杖，僅注入同源 HTML
HOST_HEADER_RE = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:\d{1,5})?$", re.IGNORECASE)
MAX_LOG_LINES = 1000         # 記憶體中最多保留的日誌行數
MAX_HISTORY = 50             # 持久化最多保留 50 筆
LOG_TAIL_LINES = 300         # /api/jobs/<id> 回傳的最新日誌行數
HISTORY_PREVIEW_LINES = 3    # 歷史摘要預覽行數

TZ_TAIWAN = timezone(timedelta(hours=8))

# ---------------------------------------------------------------------------
# 認證 / Session / RBAC 常數
# ---------------------------------------------------------------------------

#: 是否強制登入（預設 True）。可用環境變數 AUTH_REQUIRED 關閉（僅限本機除錯）。
AUTH_REQUIRED = os.environ.get("AUTH_REQUIRED", "true").strip().lower() not in (
    "0",
    "false",
    "no",
)

#: Session Cookie 名稱與存活時間（秒）；12 小時 = 43200
SESSION_COOKIE_NAME = "thesis_session"
SESSION_COOKIE_MAX_AGE = 43200

#: 需要登入才能瀏覽的頁面（未登入 → 302 /login）
PROTECTED_PAGES = (
    "/3d",
    "/",
    "/map",
    "/index.html",
    "/thesis",
    "/論文資料視覺化儀表板.html",
    "/thesis_dashboard.html",
)

#: 免登入即可存取的端點
PUBLIC_GET_PATHS = ("/api/health", "/login")
PUBLIC_POST_PATHS = ("/api/auth/login", "/api/auth/logout")

#: 已存在舊 meta tag 時需替換而非重複插入
CSRF_META_RE = re.compile(
    r"<meta[^>]*name=[\"']admin-csrf-token[\"'][^>]*?/?>", re.IGNORECASE
)

# ---------------------------------------------------------------------------
# 路徑設定（候選檔案以「第一個存在者」為準，避免依賴特定目錄假設）
# ---------------------------------------------------------------------------


def _first_existing(*candidates: Path) -> Path:
    """回傳第一個實際存在的候選路徑；皆不存在則回傳第一個候選（供錯誤訊息使用）。"""
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


MANUAL_RETRAIN_PY = _first_existing(
    REPO_ROOT / "src" / "automation" / "manual_retrain_models.py",
    REPO_ROOT / "src" / "automation" / "manual_retrain.py",
    REPO_ROOT / "scripts" / "manual_retrain_models.py",
    REPO_ROOT / "src" / "models" / "manual_retrain_models.py",
)
BUILD_MAP_PY = _first_existing(
    REPO_ROOT / "src" / "dashboard" / "build_map_prototype.py",
    REPO_ROOT / "scripts" / "build_map_prototype.py",
    REPO_ROOT / "src" / "automation" / "build_map_prototype.py",
)
BUILD_DASHBOARD_PY = _first_existing(
    REPO_ROOT / "src" / "dashboard" / "build_dashboard.py",
    REPO_ROOT / "scripts" / "build_dashboard.py",
    REPO_ROOT / "src" / "automation" / "build_dashboard.py",
)
FETCH_NEWS_PY = REPO_ROOT / "src" / "automation" / "fetch_news_bulletins.py"
QC_GATES_PY = REPO_ROOT / "src" / "automation" / "qc_gates.py"
SCORE_MATRIX_PY = REPO_ROOT / "src" / "automation" / "score_matrix_5x5.py"
MODEL_REGISTRY_GATE_PY = REPO_ROOT / "src" / "automation" / "model_registry_gate.py"

# ---------------------------------------------------------------------------
# GET /api/news：新聞公報唯讀查詢（automation.news_bulletins）
# ---------------------------------------------------------------------------

#: park 參數白名單（all 代表不限制園區）
NEWS_PARK_VALUES: tuple[str, ...] = ("hsinchu", "central", "southern", "national")
#: source_type 參數白名單
NEWS_SOURCE_TYPES: tuple[str, ...] = (
    "wra_drought_warning",
    "cwa_outlook",
    "park_news",
    "wra_bulletin",
)
#: water_only=1 時比對的水資源核心正規式（POSIX regex）
NEWS_WATER_CORE_REGEX = (
    "水庫|蓄水|缺水|乾旱|枯旱|降雨|梅雨|颱風|水情|供水|限水|旱象|雨量|抗旱|河川|氣象|聖嬰|反聖嬰|展望"
)
#: 測試／假資料通報標題（僅半形或全形括號形式）→ 公開新聞瀏覽器一律排除
NEWS_TEST_BULLETIN_REGEX = r"(\(測試\)|（測試）)"
#: water_only=1 時排除的非水情雜訊（災防系統／不動產／氣候入口網站／測試通報等）
NEWS_NON_WATER_NOISE_REGEX = (
    r"(防減災系統|盤點用地|NCDR 天氣與氣候監測|天氣與氣候監測 - NCDR)|\(測試\)|（測試）"
)
NEWS_MAX_KEYWORD_LEN = 80
NEWS_DEFAULT_LIMIT = 40
NEWS_MAX_LIMIT = 100

#: impact 參數白名單（all 代表不限制影響程度，其餘為 1~5 級）
NEWS_IMPACT_VALUES: tuple[str, ...] = ("1", "2", "3", "4", "5")
#: sort 參數白名單 → 對應 ORDER BY 子句（避免 SQL 片段注入）
NEWS_SORT_CLAUSES: dict[str, str] = {
    "date_desc": "published_at DESC NULLS LAST, id DESC",
    "impact_desc": "COALESCE(impact_level, 0) DESC, published_at DESC NULLS LAST, id DESC",
    "impact_asc": "COALESCE(impact_level, 99) ASC, published_at DESC NULLS LAST, id DESC",
}
#: impact 欄位名稱 → 缺欄時 NULL 替代值的型別
NEWS_IMPACT_COLUMN_TYPES: dict[str, str] = {
    "impact_level": "smallint",
    "impact_light": "text",
    "impact_source": "text",
    "impact_rationale": "text",
}
#: impact 欄位存在性檢查 TTL（秒）；四欄齊全時永久快取
NEWS_IMPACT_COLUMNS_TTL = 5.0

MAP_HTML = REPO_ROOT / "data" / "dashboard" / "taiwan_science_parks_map.html"
COMMAND_CENTER_3D_HTML = REPO_ROOT / "data" / "dashboard" / "command_center_3d.html"
VENDOR_3D_LIBS_DIR = REPO_ROOT / "data" / "dashboard" / "vendor" / "3d-libs"
VENDOR_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".wasm": "application/wasm",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
THESIS_HTML = REPO_ROOT / "data" / "dashboard" / "thesis_dashboard.html"
THESIS_HTML_ROUTE = "/論文資料視覺化儀表板.html"

MANUAL_RUNS_DIR = REPO_ROOT / "data" / "research" / "manual_runs"
JOBS_HISTORY_FILE = REPO_ROOT / "data" / "automation" / "admin_jobs" / "jobs_history.json"
RECOVERY_MANIFEST = REPO_ROOT / "data" / "recovery" / "20260920" / "manifest.json"
COMPLETED_FLAG_NAMES = ("recovery_baselines_v2/COMPLETED.flag", "recovery_lstm_v2/COMPLETED.flag")

# 資料健康總覽（Batch 3B-1）：健康報告檔案與健檢腳本路徑
DATA_HEALTH_REPORT_PATH = REPO_ROOT / "data" / "automation" / "health_check" / "latest_health_report.json"
DATA_HEALTH_SCRIPT = REPO_ROOT / "src" / "automation" / "data_health_check.py"
#: 避免同時併發觸發健檢（只允許單一 in-flight 執行）
_DATA_HEALTH_LOCK = threading.Lock()

DB_CONTAINER = "thesis-recovery-db-1"
DB_USER = "thesis"
DB_NAME = "thesis_recovery"

# 唯讀（禁止寫入）的 schema 與保護目錄，僅作防呆常數（不做自動巡檢掃描）。
PROTECTED_SCHEMAS = ("public", "recovery")
PROTECTED_DIR_MARKERS = (
    "20260920",
    "cwa_downloads",
    "recovery_baselines_v2",
    "recovery_lstm_v2",
    "v3_20261227",
    "03. 資料",
)

# ---------------------------------------------------------------------------
# 載入認證服務與 DB 橋接層
#   情境一：以專案根目錄為套件來源（``from src.dashboard import auth_service``）
#   情境二：直接於 src/dashboard 目錄內執行（``import auth_service``）
# ---------------------------------------------------------------------------

for _extra_path in (str(REPO_ROOT), str(HERE)):
    if _extra_path not in sys.path:
        sys.path.insert(0, _extra_path)

try:  # 情境一：專案根目錄
    from src.dashboard import auth_service, db_bridge  # type: ignore
except ImportError:  # 情境二：同目錄
    import auth_service  # type: ignore
    import db_bridge  # type: ignore


# ---------------------------------------------------------------------------
# 純函式工具
# ---------------------------------------------------------------------------


def now_iso() -> str:
    """回傳台灣時區（UTC+08:00）的 ISO-8601 時間字串。"""
    return datetime.now(TZ_TAIWAN).isoformat(timespec="seconds")


def validate_loopback_host(host: str) -> str:
    """僅允許本機 loopback 主機；非法主機直接拋 ValueError。"""
    if not isinstance(host, str):
        raise ValueError("host 必須是字串")
    normalized = host.strip().lower()
    if normalized not in ALLOWED_HOSTS:
        raise ValueError(
            f"不允許的主機 {host!r}：僅限本機 loopback（{', '.join(sorted(ALLOWED_HOSTS))}）"
        )
    return normalized


def windows_to_wsl_path(p: Path) -> str:
    """將 Windows 路徑轉換為 WSL 路徑，例如 D:\\master_thesis\\x -> /mnt/d/master_thesis/x。"""
    raw = str(p)
    if not raw:
        raise ValueError("路徑不可為空")
    # 已是 WSL 路徑則原樣正規化（去除重複斜線）
    if raw.startswith("/"):
        return re.sub(r"/{2,}", "/", raw)
    resolved = Path(raw)
    drive = resolved.drive  # 例：C:
    if not drive:
        return re.sub(r"/{2,}", "/", raw.replace("\\", "/"))
    letter = drive.rstrip(":").lower()
    tail = str(resolved)[len(drive):].replace("\\", "/").lstrip("/")
    return f"/mnt/{letter}/{tail}" if tail else f"/mnt/{letter}"


def _as_bool(value: Any, field: str) -> bool:
    """嚴格 bool 驗證（不接受 0/1/"true" 等模糊值）。"""
    if not isinstance(value, bool):
        raise ValueError(f"參數 {field!r} 必須為 bool")
    return value


def _normalize_parks(value: Any) -> list[str]:
    """parks：list 或逗號字串，非空子集 of ALLOWED_PARKS。"""
    if isinstance(value, str):
        items = [part.strip().lower() for part in value.split(",")]
    elif isinstance(value, list):
        items = []
        for part in value:
            if not isinstance(part, str):
                raise ValueError("參數 'parks' 僅接受字串陣列或逗號分隔字串")
            items.append(part.strip().lower())
    else:
        raise ValueError("參數 'parks' 僅接受字串陣列或逗號分隔字串")
    items = [item for item in items if item != ""]
    if not items:
        raise ValueError("參數 'parks' 不可為空")
    invalid = [item for item in items if item not in ALLOWED_PARKS]
    if invalid:
        raise ValueError(f"參數 'parks' 含非法值 {invalid}；允許 {list(ALLOWED_PARKS)}")
    # 去重但維持順序
    deduped: list[str] = []
    for item in items:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _normalize_horizons(value: Any) -> list[int]:
    """horizons：list 或逗號字串，非空子集 of (7, 14)。"""
    if isinstance(value, str):
        raw_items: list[Any] = [part.strip() for part in value.split(",")]
    elif isinstance(value, list):
        raw_items = list(value)
    else:
        raise ValueError("參數 'horizons' 僅接受整數陣列或逗號分隔字串")
    items: list[int] = []
    for raw in raw_items:
        if isinstance(raw, bool):
            raise ValueError("參數 'horizons' 僅接受 7 或 14")
        if isinstance(raw, int):
            number = raw
        elif isinstance(raw, str) and re.fullmatch(r"\d{1,3}", raw):
            number = int(raw)
        else:
            raise ValueError("參數 'horizons' 僅接受 7 或 14")
        if number not in ALLOWED_HORIZONS:
            raise ValueError(f"參數 'horizons' 含非法值 {number}；允許 {list(ALLOWED_HORIZONS)}")
        if number not in items:
            items.append(number)
    if not items:
        raise ValueError("參數 'horizons' 不可為空")
    return items


def validate_job_request(payload: dict) -> tuple[str, dict]:
    """嚴格白名單驗證任務請求。

    回傳 (action, params)。任何非法欄位值直接拋 ValueError。
    """
    if not isinstance(payload, dict):
        raise ValueError("請求內容必須為 JSON 物件")

    action = payload.get("action")
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
        raise ValueError(
            f"action 必須為 {list(ALLOWED_ACTIONS)} 之一；收到 {action!r}"
        )

    if action != "retrain_models":
        # 其餘 action 不接受任何自訂 CLI 參數
        extra = sorted(set(payload.keys()) - {"action"})
        if extra:
            raise ValueError(f"action {action!r} 不接受額外參數：{extra}")
        return action, {}

    allowed_keys = {
        "action",
        "parks",
        "horizons",
        "mode",
        "train_start_year",
        "auto_gate",
        "dry_run",
        "rebuild_after",
    }
    extra = sorted(set(payload.keys()) - allowed_keys)
    if extra:
        raise ValueError(f"retrain_models 不接受未知參數：{extra}")

    params: dict[str, Any] = {
        "parks": _normalize_parks(payload.get("parks", list(ALLOWED_PARKS))),
        "horizons": _normalize_horizons(payload.get("horizons", list(ALLOWED_HORIZONS))),
        "mode": "quick",
        "train_start_year": 2016,
        "auto_gate": True,
        "dry_run": False,
        "rebuild_after": False,
    }

    if "mode" in payload:
        mode = payload["mode"]
        if not isinstance(mode, str) or mode not in ("quick", "full"):
            raise ValueError("參數 'mode' 僅接受 'quick' 或 'full'")
        params["mode"] = mode

    if "train_start_year" in payload:
        year = payload["train_start_year"]
        if isinstance(year, bool):
            raise ValueError("參數 'train_start_year' 僅接受 2014 或 2016")
        if isinstance(year, int):
            value = year
        elif isinstance(year, str) and re.fullmatch(r"\d{4}", year.strip()):
            value = int(year.strip())
        else:
            raise ValueError("參數 'train_start_year' 僅接受 2014 或 2016")
        if value not in (2014, 2016):
            raise ValueError(f"參數 'train_start_year' 僅接受 2014 或 2016；收到 {value}")
        params["train_start_year"] = value

    if "auto_gate" in payload:
        params["auto_gate"] = _as_bool(payload["auto_gate"], "auto_gate")
    if "dry_run" in payload:
        params["dry_run"] = _as_bool(payload["dry_run"], "dry_run")
    if "rebuild_after" in payload:
        params["rebuild_after"] = _as_bool(payload["rebuild_after"], "rebuild_after")

    return action, params


def _normalize_gate_result(raw: Any) -> tuple[bool, str]:
    """將守門回傳值正規化為 (是否通過, 理由字串)。"""
    if isinstance(raw, tuple) and len(raw) >= 2:
        return bool(raw[0]), str(raw[1])
    if isinstance(raw, dict):
        passed = raw.get("passed", raw.get("ok", raw.get("gate_passed", False)))
        reason = raw.get("reason", raw.get("message", raw.get("promoted_reason", "")))
        return bool(passed), str(reason)
    if isinstance(raw, bool):
        return raw, ("守門通過" if raw else "守門未通過")
    return bool(raw), str(raw)


def _evaluate_gate(target: dict, current_champion: dict | None) -> tuple[bool, str]:
    """呼叫既有 model_registry_gate 的挑戰者晉升守門。"""
    try:
        mrg = load_model_registry_gate()
    except Exception as exc:  # pragma: no cover - 匯入失敗屬環境問題
        return False, f"無法載入 model_registry_gate：{exc}"
    if mrg is None:
        return False, "model_registry_gate 不可用"
    try:
        raw = mrg.evaluate_challenger_promotion(target, current_champion)
    except Exception as exc:
        return False, f"守門評估失敗：{exc}"
    return _normalize_gate_result(raw)


def decide_model_promotion(
    target: dict,
    current_champion: dict | None,
    *,
    manual_override: bool = False,
    reason: str = "",
) -> tuple[int, dict]:
    """模型晉升決策純函式（可單元測試 import）。

    回傳 (http_status, body)。QC 未通過一律拒絕晉升（manual_override 亦不可略過）。
    """
    if not isinstance(target, dict):
        raise ValueError("target 必須為 dict")
    clean_reason = (reason or "").strip()

    # 1) 目標已是現任 Champion -> no-op
    if str(target.get("role", "")).lower() == "champion":
        return 200, {"ok": True, "noop": True, "message": "已經是現任 Champion"}

    # 2) QC 未通過 -> 永遠禁止晉升
    if target.get("qc_passed") is not True:
        return 409, {"ok": False, "reason": "qc_failed", "message": "QC 未通過，禁止晉升"}

    # 3) 執行守門評估
    gate_passed, gate_reason = _evaluate_gate(target, current_champion)
    gate_reason = gate_reason or ("守門通過" if gate_passed else "守門未通過")

    if not gate_passed:
        # P2-03：僅允許 rmse_regressed 類型進行人工覆寫，不可覆寫非預期異常或 QC 失敗
        can_override = str(gate_reason).startswith("rmse_regressed")
        if not can_override:
            return 409, {
                "ok": False,
                "gate_passed": False,
                "reason": gate_reason,
                "requires_override": False,
                "message": "僅限 RMSE 退步類型可申請人工覆寫",
            }
        if not manual_override or len(clean_reason) < 4:
            return 409, {
                "ok": False,
                "gate_passed": False,
                "reason": gate_reason,
                "requires_override": True,
            }
        final_reason = f"[人工覆寫] {clean_reason}（守門原判：{gate_reason}）"
        return 200, {
            "ok": True,
            "noop": False,
            "gate_passed": False,
            "promoted_reason": final_reason,
            "manual_override_used": True,
        }

    final_reason = f"{clean_reason}（{gate_reason}）" if clean_reason else gate_reason
    return 200, {
        "ok": True,
        "noop": False,
        "gate_passed": True,
        "promoted_reason": final_reason,
        "manual_override_used": False,
    }


# ---------------------------------------------------------------------------
# Host / CORS 白名單（loopback + PUBLIC_HOSTS）
# ---------------------------------------------------------------------------


def public_hosts() -> set[str]:
    """讀取環境變數 PUBLIC_HOSTS（逗號分隔網域／IP；忽略萬用 '*'）。"""
    raw = os.environ.get("PUBLIC_HOSTS", "") or ""
    hosts: set[str] = set()
    for part in raw.split(","):
        value = part.strip().lower()
        if not value or value == "*":
            continue
        hosts.add(value)
    return hosts


def allowed_host_names() -> set[str]:
    """可接受的 Host 名稱集合：loopback 加上 PUBLIC_HOSTS 白名單。"""
    return set(ALLOWED_HOSTS) | public_hosts()


def split_host_port(value: str) -> tuple[str, str]:
    """將 Host 標頭拆成 (主機名, 連接埠)；支援 [::1]:port 形式。"""
    text = (value or "").strip()
    if not text:
        return "", ""
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return text.lower(), ""
        host = text[1:end].lower()
        rest = text[end + 1:]
        port = rest[1:].strip() if rest.startswith(":") else ""
        return host, port
    if text.count(":") == 1:
        host, port = text.split(":", 1)
        return host.strip().lower(), port.strip()
    return text.lower(), ""


TRYCLOUDFLARE_HOST_RE = re.compile(r"^[a-z0-9-]{3,63}\.trycloudflare\.com$")


def allow_trycloudflare() -> bool:
    """是否允許 Cloudflare Quick Tunnel 臨時網域（預設 false，僅開啟臨時隧道時設為 true）。"""
    return (os.environ.get("ALLOW_TRYCLOUDFLARE", "false") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def is_allowed_host_header(value: str) -> bool:
    """Host 標頭是否位於允許清單（loopback、PUBLIC_HOSTS 或已啟用之 *.trycloudflare.com）。"""
    host, _port = split_host_port(value)
    if not host:
        return False
    if host in allowed_host_names():
        return True
    if allow_trycloudflare() and TRYCLOUDFLARE_HOST_RE.match(host):
        return True
    return False


def is_allowed_origin(origin: str) -> bool:
    """Origin 是否為同源允許來源（loopback、PUBLIC_HOSTS，或已啟用時之 https://*.trycloudflare.com）。"""
    candidate = (origin or "").strip()
    if not candidate:
        return False
    if CORS_ORIGIN_RE.match(candidate):
        return True
    parts = urlsplit(candidate)
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower()
    if not host:
        return False
    if host in allowed_host_names():
        return True
    if allow_trycloudflare() and parts.scheme == "https" and TRYCLOUDFLARE_HOST_RE.match(host):
        return True
    return False


# ---------------------------------------------------------------------------
# model_registry_gate 載入與 DB 查詢
# ---------------------------------------------------------------------------


def load_model_registry_gate():
    """載入既有 src/automation/model_registry_gate.py（唯讀 DB 寫入唯一入口）。"""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    try:
        from src.automation import model_registry_gate as mrg  # type: ignore

        return mrg
    except Exception:
        pass
    if MODEL_REGISTRY_GATE_PY.exists():
        spec = importlib.util.spec_from_file_location(
            "model_registry_gate", MODEL_REGISTRY_GATE_PY
        )
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    return None


def _psql(sql: str, timeout: float = 10.0) -> tuple[bool, str]:
    """執行唯讀 psql 查詢；回傳 (是否成功, 輸出或錯誤)。

    優先委託 ``db_bridge.run_psql()``：於 Docker 容器內自動使用 ``PGHOST``
    原生連線，於 Windows 本機則自動改用 ``docker exec``。
    """
    try:
        proc = db_bridge.run_psql(sql, timeout=max(1, int(timeout)))
    except FileNotFoundError:
        return False, "找不到 psql 或 docker 指令"
    except subprocess.TimeoutExpired:
        return False, f"psql 逾時（>{timeout:.0f}s）"
    except Exception as exc:
        return False, f"psql 執行失敗：{exc}"
    if proc is None:
        return False, "psql 執行失敗：db_bridge 未回傳結果"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "").strip()
    return True, (proc.stdout or "").strip()


def _read_json(sql: str) -> Any:
    # psql -t -A 仍可能輸出 BEGIN、SET、COMMIT，且 json_agg() 元素間會換行。
    ok, output = _psql("BEGIN READ ONLY; SET LOCAL statement_timeout = '6s';\n"
                       + sql + ";\nCOMMIT;", timeout=9)
    if ok and output:
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(output):
            if ch in "{[":
                try:
                    value, _ = decoder.raw_decode(output, idx)
                    return value
                except json.JSONDecodeError:
                    continue
    raise RuntimeError("資料庫查詢失敗或逾時")


def _job_time(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=TZ_TAIWAN)


_SECRET = re.compile(r"(?i)pass(?:word|wd|phrase)|pwd|secret|token|api[_-]?key|authorization|密碼")


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "[已遮蔽]" if _SECRET.search(k) else _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r"(?i)(\w+://)[^/\s@]+@", r"\1[已遮蔽]@", value)
        return "\n".join("[已遮蔽]" if _SECRET.search(line) else line
                         for line in value.split("\n"))
    return value


def _step_status(step: dict) -> str:
    if step.get("status"):
        return str(step["status"])
    return "success" if step.get("exit") == 0 else "failed"


def _crawl_job(row: dict, detail: bool = False) -> dict:
    data = row.get("details")
    data = data if isinstance(data, dict) else {}
    if detail:
        data = _redact(data)
    action = row["job_name"]
    start, finish = (_job_time(data.get(k)) or _job_time(row.get(k))
                     for k in ("started_at", "finished_at"))
    count = row.get("rows_upserted", 0)
    raw_steps = data.get("steps")
    steps = [s for s in raw_steps if isinstance(s, dict)] if isinstance(raw_steps, list) else []
    if action == "run_daily_pipeline":
        risk = data["risk"] if isinstance(data.get("risk"), dict) else {}
        passed = sum(_step_status(s) in ("success", "succeeded", "ok") for s in steps)
        summary = (f"每日管線：{passed}/{len(steps)} 步驟正常"
                   f"｜最新基準日 {risk.get('latest_score_date') or '未知'}"
                   f"｜更新 {risk.get('rows_upserted', count)} 筆風險分")
    elif action == "fetch_nstc_water_usage":
        lp = data.get("latest_period") or "未知"
        rel = data.get("release_date") or "未知"
        summary = f"國科會園區用水同步 {count} 列｜最新 {lp}（發行 {rel}）"
    elif action == "fetch_bao2_wra":
        summary = (f"{data.get('key_reservoirs_upserted', count)} 座水庫／"
                   f"寶二 {data.get('obs_date') or '未知'} 蓄水率 ")
        summary += f"{float(data['storage_rate']):.2f}%" if data.get("storage_rate") is not None else "缺值"
    elif action == "fetch_news_bulletins":
        summary = f"水情與氣象新聞更新 {count} 筆"
    elif action == "fetch_noaa_oni":
        summary = f"NOAA ONI 更新 {count} 筆"
    else:
        summary = f"{action} 更新 {count} 筆"
    job = {
        "job_id": f"crawl_run_{row['run_id']}", "source": "scheduler", "source_label": "自動排程",
        "action": action, "status": "succeeded" if row["status"] == "success" else row["status"],
        "started_at": start.isoformat() if start else None,
        "finished_at": finish.isoformat() if finish else None,
        "duration_sec": round((finish - start).total_seconds(), 3) if start and finish else None,
        "summary": _redact(" ".join(summary.split())),
    }
    if detail:
        lines = [job["summary"]]
        for step in steps:
            name = step.get("step") or step.get("name", "未命名")
            lines.append(f"{name}｜{_step_status(step)}｜{step.get('duration_sec', '未知')} 秒")
            for key in ("stdout_tail", "stderr_tail"):
                if step.get(key):
                    lines.append(key)
                    lines.extend(str(step[key]).splitlines())
        lines.extend(json.dumps(data, ensure_ascii=False, indent=2).splitlines())
        job.update(log_tail=lines, log_line_count=len(lines))
    return job


def _crawl_jobs(run_id: int | None = None) -> list[dict]:
    clause = "ORDER BY started_at DESC, run_id DESC LIMIT 50"
    if run_id is not None:
        clause = f"WHERE run_id = {int(run_id)}"
    rows = _read_json("SELECT COALESCE(json_agg(r), '[]') FROM "
                      f"(SELECT * FROM automation.crawl_runs {clause}) r")
    return [_crawl_job(row, run_id is not None) for row in rows]


def unified_jobs(source: str = "all") -> list[dict]:
    jobs = []
    if source != "scheduler":
        jobs.extend(dict(j, source="manual", source_label="手動觸發") for j in JOB_MANAGER.list_jobs())
    if source != "manual":
        jobs.extend(_safe_call(_crawl_jobs, []) or [])
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(jobs, key=lambda j: _job_time(j.get("started_at")) or oldest, reverse=True)[:50]


def _table(label: str, group: str, description: str, date_col: str | None, *pk: str) -> dict:
    return dict(label=label, group=group, description=description, date_col=date_col,
                primary_key=pk, default_order_col=date_col or pk[0])


DB_BROWSER_TABLES = {
    "automation.bao2_reservoir_daily": _table(
        "寶二水庫", "自動化即時", "寶二水庫每日自動抓取", "obs_date", "obs_date"),
    "automation.wra_reservoir_official_backfill": _table(
        "關鍵水庫", "自動化即時", "8 座關鍵水庫官方日報", "obs_date", "obs_date", "station_no"),
    "automation.weather_daily": _table(
        "每日氣象", "自動化即時", "氣象署 CODiS 38 站每日氣象", "obs_date", "stno", "obs_date"),
    "automation.noaa_oni_monthly": _table(
        "聖嬰指數", "自動化即時", "NOAA ONI 聖嬰季指數", "fetched_at", "year", "season"),
    "automation.news_bulletins": _table(
        "水情新聞", "自動化即時", "水情預警、氣象展望與園區新聞", "published_at", "id"),
    "automation.wra_drought_warnings": _table(
        "枯旱預警", "自動化即時", "水利署歷史枯旱預警通報", "warning_date", "id"),
    "automation.bao2_reservoir_weekly_ref": _table(
        "寶二週基準", "自動化即時", "CQD 寶二週蓄水基準", "obs_date", "obs_date"),
    "automation.nstc_park_water_usage": _table("園區用水", "自動化即時", "國科會 G-1 三大科學園區逐月用水量", "period_month", "park_id", "sub_park_name", "period_month"),
    "automation.crawl_runs": _table(
        "執行紀錄", "自動化即時", "自動化爬蟲執行紀錄", "started_at", "run_id"),
    "risk.matrix_5x5_daily": _table(
        "風險矩陣", "風險與模型", "5×5 風險矩陣每日評分", "score_date", "score_date", "park_id", "horizon"),
    "risk.model_registry": _table(
        "模型登錄", "風險與模型", "模型登錄與冠軍候補守門表", "last_trained_at", "model_id"),
    "risk.daily_scores": _table(
        "每日風險", "風險與模型", "M1 每日基準風險分數", "score_date", "score_date"),
    "public.reservoirs": _table(
        "水庫主檔", "唯讀保護區", "水庫基本資料表", None, "reservoir_id"),
    "public.reservoir_daily": _table(
        "每日蓄水", "唯讀保護區", "水庫歷史每日蓄水大表", "data_date", "id"),
    "recovery.weather": _table(
        "品管氣象", "唯讀保護區", "復工品管氣象表", "obs_date", "source_sha256", "row_number"),
    "recovery.stations": _table(
        "氣象測站", "唯讀保護區", "氣象測站主檔", None, "stno"),
    "recovery.parse_rejections": _table(
        "解析退件", "唯讀保護區", "解析退件稽核表", None, "source_sha256", "row_number"),
}


def db_tables() -> list[dict]:
    queries = []
    for name, meta in DB_BROWSER_TABLES.items():
        latest = f"max({meta['date_col']})::text" if meta["date_col"] else "NULL::text"
        queries.append(f"SELECT '{name}' AS name, count(*) AS row_count, "
                       f"{latest} AS latest_date FROM {name}")
    rows = _read_json("SELECT json_agg(t) FROM (" + " UNION ALL ".join(queries) + ") t")
    return [{**DB_BROWSER_TABLES[row["name"]], **row} for row in rows]


def _bounded_int(value: str, default: int, maximum: int) -> int:
    try:
        return min(maximum, max(1, int(value)))
    except (ValueError, TypeError):
        return default


def db_table(params: dict) -> dict:
    name = params.get("name", "")
    if name not in DB_BROWSER_TABLES:
        raise ValueError("未開放的資料表")
    meta = DB_BROWSER_TABLES[name]
    schema, table = name.split(".")
    columns = _read_json(
        "SELECT coalesce(json_agg(column_name ORDER BY ordinal_position), '[]') "
        f"FROM information_schema.columns WHERE table_schema='{schema}' AND table_name='{table}' "
        "AND udt_name NOT IN ('bytea','geometry','geography','_bytea','_geometry','_geography')"
    )
    identifiers = {c: f'"{c}"' for c in columns if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", c)
                   and not _SECRET.search(c)}
    if meta["default_order_col"] not in identifiers:
        raise RuntimeError("找不到預設排序欄")
    order = params.get("order_col")
    if order not in identifiers:
        order = meta["default_order_col"]
    direction = "asc" if params.get("order_dir") == "asc" else "desc"
    sort = [f"src.{identifiers[order]} {direction} NULLS LAST"]
    sort.extend("src." + identifiers[k] for k in meta["primary_key"] if k != order and k in identifiers)
    page = _bounded_int(params.get("page"), 1, 2147483647)
    size = _bounded_int(params.get("page_size"), 25, 100)
    q = params.get("q", "").strip()
    where = ""
    if q:
        # 只把十六進位字元送進 psql，避免引號、反斜線與萬用字元改變查詢。
        needle = f"lower(convert_from(decode('{q.encode().hex()}', 'hex'), 'UTF8'))"
        where = " WHERE " + " OR ".join(
            f"strpos(lower({col}::text), {needle}) > 0" for col in identifiers.values())
    fields = ", ".join(
        f"CASE WHEN length({col}::text) > 4000 THEN to_jsonb(left({col}::text, 4000) || '…[已截斷]') "
        f"ELSE to_jsonb({col}) END AS {col}" for col in identifiers.values()
    )
    result = _read_json(
        f"SELECT json_build_object('total', (SELECT count(*) FROM {name}{where}), "
        f"'rows', COALESCE((SELECT json_agg(t) FROM (SELECT {fields} FROM {name} AS src{where} "
        f"ORDER BY {', '.join(sort)} LIMIT {size} OFFSET {(page - 1) * size}) t), '[]'))"
    )
    total = result["total"]
    rows = result["rows"]
    if name == "automation.crawl_runs":
        rows = _redact(rows)
    return dict(ok=True, table=name, label=meta["label"], group=meta["group"],
                description=meta["description"], total=total, page=page, page_size=size,
                total_pages=(total + size - 1) // size, order_col=order, order_dir=direction,
                columns=list(identifiers), rows=rows)


def _parse_news_json(output: str) -> dict[str, Any] | None:
    """解析 psql 回傳的新聞查詢 JSON 物件（容忍多行/雜訊輸出）。"""
    text = (output or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _query_row_counts() -> tuple[bool, dict[str, int]]:
    """查詢各保護 schema / 自動化表的列數（唯讀）。"""
    tables = [
        ("public.reservoir_daily", "public.reservoir_daily"),
        ("recovery.weather", "recovery.weather"),
        ("automation.wra_reservoir_official_backfill", "automation.wra_reservoir_official_backfill"),
        ("automation.weather_daily", "automation.weather_daily"),
        ("automation.news_bulletins", "automation.news_bulletins"),
        ("risk.matrix_5x5_daily", "risk.matrix_5x5_daily"),
    ]
    union_parts = " UNION ALL ".join(
        f"SELECT '{name}', count(*) FROM {name}" for name, _ in tables
    )
    ok, output = _psql(union_parts + ";")
    counts: dict[str, int] = {}
    if not ok:
        return False, counts
    for line in output.splitlines():
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 2:
            continue
        try:
            counts[parts[0]] = int(parts[1])
        except ValueError:
            continue
    return True, counts


def _query_news_water_count() -> int:
    """統計 ``automation.news_bulletins`` 通過 water_only=1 過濾的列數（唯讀）。

    測試／假資料通報（標題含「(測試)」或「（測試）」）一律不計入。
    """
    sql = (
        "SELECT count(*) FROM automation.news_bulletins WHERE "
        "(COALESCE(title,'') || ' ' || COALESCE(content,'')) ~ "
        + db_bridge.sql_lit(NEWS_WATER_CORE_REGEX)
        + " AND (COALESCE(title,'') || ' ' || COALESCE(content,'')) !~ "
        + db_bridge.sql_lit(NEWS_NON_WATER_NOISE_REGEX)
        + " AND COALESCE(title,'') !~ "
        + db_bridge.sql_lit(NEWS_TEST_BULLETIN_REGEX)
        + ";"
    )
    ok, output = _psql(sql, timeout=30.0)
    if not ok:
        return 0
    lines = [line.strip() for line in str(output or "").splitlines() if line.strip()]
    if not lines:
        return 0
    try:
        return int(lines[-1].split("|")[-1])
    except (TypeError, ValueError):
        return 0


# -- impact 欄位存在性檢查（模組層級快取） --------------------------------
#: 已偵測到的 impact_* 欄位集合（None 代表尚未檢查）
_news_impact_columns_cache: frozenset[str] | None = None
#: 上次檢查完成的時間（time.monotonic 基準）
_news_impact_columns_checked_at: float = 0.0


def _news_impact_columns() -> frozenset[str]:
    """回傳 ``automation.news_bulletins`` 目前已存在的 impact_* 欄位集合。

    以 ``information_schema.columns`` 檢查（唯讀）。四欄齊全時永久快取；
    缺少欄位時僅短暫快取（TTL ``NEWS_IMPACT_COLUMNS_TTL``），因此 schema
    migration 完成後，下一個請求即可偵測到新欄位並自動啟用 impact 功能。
    檢查失敗時不寫入快取，下次請求會重新嘗試。
    """
    global _news_impact_columns_cache, _news_impact_columns_checked_at
    cached = _news_impact_columns_cache
    if cached is not None:
        if len(cached) >= len(NEWS_IMPACT_COLUMN_TYPES):
            return cached  # 四欄齊全：永久快取
        if (time.monotonic() - _news_impact_columns_checked_at) < NEWS_IMPACT_COLUMNS_TTL:
            return cached
    sql = (
        "SELECT json_build_object('cols', coalesce(json_agg(c.column_name ORDER BY c.column_name), '[]'::json)) "
        "FROM information_schema.columns c "
        "WHERE c.table_schema = 'automation' AND c.table_name = 'news_bulletins' "
        "AND c.column_name IN ('impact_level', 'impact_light', 'impact_source', 'impact_rationale');"
    )
    found: frozenset[str] = frozenset()
    try:
        data = db_bridge.query_json(sql, timeout=10)
        if isinstance(data, dict):
            cols = data.get("cols")
            if isinstance(cols, list):
                found = frozenset(str(item) for item in cols)
    except Exception as exc:
        print(f"[api/news] impact 欄位檢查失敗：{exc}", file=sys.stderr, flush=True)
        return found  # 檢查失敗不更新快取，下次重試
    _news_impact_columns_cache = found
    _news_impact_columns_checked_at = time.monotonic()
    return found


def _run_sql_transaction(sql: str) -> tuple[bool, str]:
    """以單一 SQL 交易執行交易性語句（所有字面值須先經 mrg.sql_lit()）。

    優先委託 ``db_bridge.run_psql()``（Docker 內 PGHOST / 本機 docker exec 皆可），
    再退回既有 model_registry_gate 的連線 helper，最後以 _psql() 收尾。
    """
    db_error = ""
    try:
        proc = db_bridge.run_psql(sql, timeout=60)
    except FileNotFoundError:
        proc = None
    except Exception:
        proc = None
    if proc is not None:
        if proc.returncode == 0:
            return True, ""
        db_error = (proc.stderr or proc.stdout or "").strip()

    mrg = load_model_registry_gate()
    if mrg is not None:
        for helper_name in ("get_connection", "get_conn", "connect", "db_connection"):
            helper = getattr(mrg, helper_name, None)
            if callable(helper):
                try:
                    conn = helper()
                    with conn:
                        with conn.cursor() as cur:
                            cur.execute(sql)
                    conn.close()
                    return True, ""
                except Exception as exc:
                    return False, f"交易執行失敗：{exc}"
    # 備援：以 docker psql 執行同一段交易 SQL
    ok, error = _psql(sql, timeout=30.0)
    if ok:
        return True, ""
    return False, (db_error or error)


# ---------------------------------------------------------------------------
# 檔案完整性檢查
# ---------------------------------------------------------------------------


def _flag_status(relative_name: str) -> dict[str, Any]:
    """檢查 COMPLETED.flag 是否存在且非空（可能位於數個候選目錄）。"""
    candidates = [
        REPO_ROOT / "data" / "research" / relative_name,
        REPO_ROOT / relative_name,
        REPO_ROOT / "data" / "recovery" / relative_name,
        REPO_ROOT / "data" / relative_name,
    ]
    for candidate in candidates:
        try:
            if candidate.exists():
                size = candidate.stat().st_size
                return {
                    "exists": True,
                    "non_empty": size > 0,
                    "size_bytes": size,
                    "path": str(candidate),
                }
        except OSError:
            continue
    return {"exists": False, "non_empty": False, "size_bytes": 0, "path": None}


def _sha256_of(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _manifest_base_dirs() -> list[Path]:
    """manifest 檔案可能位於多個掛載點；逐一嘗試（Docker :ro 掛載亦可）。"""
    candidates = [
        RECOVERY_MANIFEST.parent,
        REPO_ROOT / "data" / "recovery" / "20260920",
        REPO_ROOT,
    ]
    bases: list[Path] = []
    for candidate in candidates:
        if candidate not in bases:
            bases.append(candidate)
    return bases


def _resolve_manifest_file(rel_path: str) -> Path | None:
    """於多個候選根目錄解析 manifest 內的相對路徑；找不到回傳 None。"""
    rel = str(rel_path).replace("\\", "/").lstrip("/")
    variants: list[str] = []
    if rel.startswith("code/"):
        variants.append(rel[len("code/"):])
        variants.append(rel)
    else:
        variants.append(rel)
        variants.append("code/" + rel)
    for base in _manifest_base_dirs():
        for variant in variants:
            try:
                candidate = base / variant
            except Exception:  # pragma: no cover - 路徑異常防護
                continue
            try:
                if candidate.exists() and candidate.is_file():
                    return candidate
            except OSError:
                continue
    return None


def _check_manifest() -> dict[str, Any]:
    """檢查 data/recovery/20260920/manifest.json 存在性、項目數與（可行的）SHA256。"""
    result: dict[str, Any] = {
        "path": str(RECOVERY_MANIFEST),
        "exists": RECOVERY_MANIFEST.exists(),
        "item_count": 0,
        "sha256_checked": 0,
        "sha256_ok": None,
        "sha256_mismatches": [],
        "error": None,
    }
    if not RECOVERY_MANIFEST.exists():
        return result
    try:
        manifest = json.loads(RECOVERY_MANIFEST.read_text(encoding="utf-8"))
    except Exception as exc:
        result["error"] = f"manifest 解析失敗：{exc}"
        return result

    pairs: list[tuple[str, str]] = []
    if isinstance(manifest, dict):
        if "files" in manifest and isinstance(manifest["files"], list):
            for entry in manifest["files"]:
                if isinstance(entry, dict):
                    rel_path = entry.get("path") or entry.get("file") or entry.get("name")
                    expected = entry.get("sha256") or entry.get("hash")
                    if isinstance(rel_path, str) and isinstance(expected, str):
                        pairs.append((rel_path, expected))
        else:
            for key, value in manifest.items():
                if isinstance(value, str) and len(value) == 64:
                    pairs.append((key, value))
                elif isinstance(value, dict):
                    for sk, sv in value.items():
                        if isinstance(sv, str) and len(sv) == 64:
                            pairs.append((f"{key}/{sk}", sv))
    result["item_count"] = len(pairs)

    checked = 0
    mismatches: list[str] = []
    all_ok = True
    for rel_path, expected in pairs:
        target = _resolve_manifest_file(rel_path)
        if target is None:
            mismatches.append(rel_path)
            all_ok = False
            continue
        actual = _sha256_of(target)
        checked += 1
        if actual is None or actual.lower() != expected.strip().lower():
            mismatches.append(rel_path)
            all_ok = False
    result["sha256_checked"] = checked
    result["sha256_ok"] = all_ok if checked else None
    result["sha256_mismatches"] = mismatches[:20]
    return result


def _manual_runs_status() -> dict[str, Any]:
    """回報最新 data/research/manual_runs/ 的數量與最新 run_id。"""
    info: dict[str, Any] = {"path": str(MANUAL_RUNS_DIR), "count": 0, "latest_run_id": None}
    if not MANUAL_RUNS_DIR.exists():
        return info
    try:
        entries = [item for item in MANUAL_RUNS_DIR.iterdir() if item.is_dir()]
    except OSError:
        return info
    info["count"] = len(entries)
    if entries:
        latest = max(entries, key=lambda item: (item.stat().st_mtime if item.exists() else 0))
        info["latest_run_id"] = latest.name
    return info


# ---------------------------------------------------------------------------
# 背景工作管理
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 任務摘要格式化（避免外洩原始 JSON）
# ---------------------------------------------------------------------------

JOB_ACTION_LABELS = {
    "retrain_models": "模型重訓",
    "crawl_news": "新聞抓取",
    "run_qc_gates": "QC 閘門",
    "score_matrix_5x5": "5×5 矩陣評分",
    "rebuild_dashboards": "儀表板重建",
    "run_tests": "測試執行",
}
JOB_STATUS_LABELS = {
    "succeeded": "完成",
    "failed": "失敗",
    "cancelled": "取消",
    "running": "執行中",
    "queued": "排隊中",
}
#: 園區代號 → 繁中簡稱（任務摘要用）
JOB_PARK_LABELS = {
    "hsinchu": "竹科",
    "central": "中科",
    "southern": "南科",
    "national": "全台",
}
#: 預測天數（horizon）→ 繁中說明（任務摘要用）
JOB_HORIZON_LABELS = {
    "h7": "7 天",
    "h14": "14 天",
}


def _job_park_label(park: Any) -> str:
    """把園區代號轉為繁中簡稱（未知代號原樣保留）。"""
    key = str(park or "").strip().lower()
    return JOB_PARK_LABELS.get(key, key)


def _job_horizon_label(horizon: Any) -> str:
    """把預測天數轉為繁中說明（例：``7``/``"h7"`` → ``"7 天"``）。"""
    key = str(horizon or "").strip().lower()
    if not key:
        return ""
    if key in JOB_HORIZON_LABELS:
        return JOB_HORIZON_LABELS[key]
    digits = key[1:] if key.startswith("h") else key
    if digits.isdigit():
        return f"{digits} 天"
    return str(horizon)


def clean_log_line(line: str) -> str:
    """把日誌行整理為可讀純文字；原始 JSON 片段行回傳空字串。"""
    text = str(line or "").strip()
    if not text:
        return ""
    if text.startswith("[summary]"):
        return text[len("[summary]") :].strip()
    if text.startswith("[step"):
        return ""
    if text[0] in "{}[],:":
        return ""
    if text[0] == '"' and ":" in text[:60]:
        return ""
    return text


def format_job_summary(
    action: str,
    status: str,
    params: dict[str, Any] | None,
    run_summary: Any,
    log_lines: list[str] | None = None,
) -> str:
    """產生白話繁中任務摘要（例：竹科 7 天預測模型重訓完成（已產出評估報告））。"""
    label = JOB_ACTION_LABELS.get(str(action or ""), str(action or "任務"))
    status_label = JOB_STATUS_LABELS.get(str(status or ""), str(status or ""))
    safe_params = params if isinstance(params, dict) else {}

    # -- 主詞：園區 + 預測天數（皆轉為繁中） -------------------------------
    scope_parts: list[str] = []
    parks = safe_params.get("parks") or []
    if isinstance(parks, (list, tuple)):
        park_labels = [_job_park_label(p) for p in parks]
        park_labels = [p for p in park_labels if p]
        if park_labels:
            scope_parts.append("、".join(park_labels))
    horizons = safe_params.get("horizons") or []
    if isinstance(horizons, (list, tuple)):
        horizon_labels = [_job_horizon_label(h) for h in horizons]
        horizon_labels = [h for h in horizon_labels if h]
        if horizon_labels:
            horizon_text = "、".join(horizon_labels)
            if str(action or "") == "retrain_models":
                horizon_text += "預測"
            scope_parts.append(horizon_text)
    scope = " ".join(scope_parts)
    head = f"{scope}{label}{status_label}" if scope else f"{label}{status_label}"

    # -- 補充說明（括號附註） ---------------------------------------------
    note = ""
    if isinstance(run_summary, dict):
        if run_summary.get("error"):
            note = f"（run_summary 解析失敗：{run_summary['error']}）"
        elif run_summary.get("path"):
            note = "（已產出評估報告）"
    else:
        for line in reversed(list(log_lines or [])):
            clean = clean_log_line(line)
            if clean:
                note = f"（{clean[:120]}）"
                break
    return f"{head}{note}"


def normalize_job_summary_fields(row: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """把任務列的 summary 欄位正規化為（可讀字串, 結構化 run_summary dict）。"""
    raw = row.get("summary")
    run_summary = row.get("run_summary")
    if not isinstance(run_summary, dict):
        run_summary = raw if isinstance(raw, dict) else None
    text = raw if isinstance(raw, str) and raw.strip() else ""
    if not text:
        text = format_job_summary(
            row.get("action"),
            row.get("status"),
            row.get("params", {}) if isinstance(row.get("params"), dict) else {},
            run_summary,
            list(row.get("log_tail", []) or []),
        )
    return text, run_summary


class JobManager:
    """管理背景任務：同時僅允許 1 個執行中任務，歷史持久化於 JSON。"""

    def __init__(self, repo_root: Path = REPO_ROOT) -> None:
        self.repo_root = repo_root
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._active_id: str | None = None
        self._active_proc: subprocess.Popen | None = None
        self._cancel_requested = False
        self._history: list[dict[str, Any]] = []
        self._load_history()

    # -- 歷史持久化 -------------------------------------------------------
    def _load_history(self) -> None:
        try:
            if JOBS_HISTORY_FILE.exists():
                data = json.loads(JOBS_HISTORY_FILE.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self._history = [row for row in data if isinstance(row, dict)]
        except Exception:
            self._history = []

    def _save_history(self) -> None:
        try:
            JOBS_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self._history[-MAX_HISTORY:], ensure_ascii=False, indent=2)
            JOBS_HISTORY_FILE.write_text(payload, encoding="utf-8")
        except Exception:
            pass

    # -- 查詢 -------------------------------------------------------------
    def active_job_id(self) -> str | None:
        with self._lock:
            return self._active_id

    def list_jobs(self) -> list[dict[str, Any]]:
        """回傳歷史摘要（含最新 50 筆），不含過長日誌。"""
        with self._lock:
            rows = [self._summarize(job) for job in self._jobs.values()]
            known = {row["job_id"] for row in rows}
            for row in self._history:
                if row.get("job_id") not in known:
                    rows.append(self._sanitize_history(row))
            rows.sort(key=lambda row: str(row.get("started_at") or ""), reverse=True)
            return rows[:MAX_HISTORY]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                detail = dict(job)
                logs = list(job.get("logs", []))
                detail["log_tail"] = logs[-LOG_TAIL_LINES:]
                detail["log_line_count"] = int(job.get("log_line_count", 0))
                detail["logs"] = None
                text, run_summary = normalize_job_summary_fields(
                    {**detail, "summary": job.get("summary")}
                )
                detail["summary"] = text
                detail["run_summary"] = run_summary
                return detail
            for row in self._history:
                if row.get("job_id") == job_id:
                    detail = dict(row)
                    detail["log_tail"] = list(row.get("log_tail", []))
                    text, run_summary = normalize_job_summary_fields(detail)
                    detail["summary"] = text
                    detail["run_summary"] = run_summary
                    return detail
        return None

    def _summarize(self, job: dict[str, Any]) -> dict[str, Any]:
        logs = list(job.get("logs", []))
        run_summary = job.get("summary") if isinstance(job.get("summary"), dict) else None
        preview = [
            clean for clean in (clean_log_line(line) for line in logs[-HISTORY_PREVIEW_LINES:]) if clean
        ][-HISTORY_PREVIEW_LINES:]
        summary = {
            "job_id": job.get("job_id"),
            "action": job.get("action"),
            "status": job.get("status"),
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "duration_sec": job.get("duration_sec"),
            "exit_code": job.get("exit_code"),
            "params": job.get("params", {}),
            "output_dir": job.get("output_dir"),
            "log_line_count": int(job.get("log_line_count", 0)),
            "log_preview": preview,
            "summary": format_job_summary(
                job.get("action"),
                job.get("status"),
                job.get("params", {}) if isinstance(job.get("params"), dict) else {},
                run_summary,
                logs,
            ),
            "run_summary": run_summary,
        }
        return summary

    def _sanitize_history(self, row: dict[str, Any]) -> dict[str, Any]:
        preview = row.get("log_preview")
        if not isinstance(preview, list):
            preview = list(row.get("log_tail", []))[-HISTORY_PREVIEW_LINES:]
        cleaned = [
            clean for clean in (clean_log_line(line) for line in preview) if clean
        ][-HISTORY_PREVIEW_LINES:]
        text, run_summary = normalize_job_summary_fields(row)
        return {
            "job_id": row.get("job_id"),
            "action": row.get("action"),
            "status": row.get("status"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
            "duration_sec": row.get("duration_sec"),
            "exit_code": row.get("exit_code"),
            "params": row.get("params", {}),
            "output_dir": row.get("output_dir"),
            "log_line_count": int(row.get("log_line_count", 0)),
            "log_preview": cleaned,
            "summary": text,
            "run_summary": run_summary,
        }

    # -- 啟動 -------------------------------------------------------------
    def start(self, action: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """啟動背景任務；若已有任務執行中則回傳 409。"""
        with self._lock:
            if self._active_id is not None:
                active = self._jobs.get(self._active_id)
                if active and active.get("status") == "running":
                    return 409, {
                        "ok": False,
                        "reason": "job_already_running",
                        "message": "已有背景任務執行中，請先等待或取消",
                        "active_job_id": self._active_id,
                    }
                self._active_id = None
                self._active_proc = None

            ts = datetime.now(TZ_TAIWAN).strftime("%Y%m%d_%H%M%S")
            job_id = f"job_{ts}_{action}"
            # 同秒重複時加上流水號避免覆蓋
            suffix = 1
            while job_id in self._jobs:
                suffix += 1
                job_id = f"job_{ts}_{action}_{suffix}"

            out_dir = MANUAL_RUNS_DIR / f"{job_id}" if action == "retrain_models" else None
            job: dict[str, Any] = {
                "job_id": job_id,
                "action": action,
                "params": params,
                "status": "running",
                "started_at": now_iso(),
                "finished_at": None,
                "duration_sec": None,
                "exit_code": None,
                "output_dir": str(out_dir) if out_dir else None,
                "logs": [],
                "log_line_count": 0,
                "summary": None,
            }
            self._jobs[job_id] = job
            self._active_id = job_id
            self._active_proc = None
            self._cancel_requested = False

        thread = threading.Thread(
            target=self._run_job, args=(job_id, action, params, out_dir), daemon=True
        )
        thread.start()
        return 202, {
            "ok": True,
            "job_id": job_id,
            "status": "running",
            "action": action,
            "params": params,
        }

    # -- 取消 -------------------------------------------------------------
    def cancel(self, job_id: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return 404, {"ok": False, "message": f"找不到任務 {job_id}"}
            if job.get("status") != "running":
                return 409, {
                    "ok": False,
                    "message": f"任務狀態為 {job.get('status')}，無法取消",
                    "status": job.get("status"),
                }
            self._cancel_requested = True
            proc = self._active_proc
        if proc is not None:
            self._terminate_process(proc)
        return 200, {"ok": True, "job_id": job_id, "status": "cancelling"}

    @staticmethod
    def _terminate_process(proc: subprocess.Popen) -> None:
        """terminate() 後 2 秒仍在跑則 kill()。"""
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            return
        try:
            proc.kill()
        except Exception:
            pass

    # -- 執行 -------------------------------------------------------------
    def _append_log(self, job_id: str, line: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            logs: list[str] = job["logs"]
            logs.append(line)
            job["log_line_count"] = int(job.get("log_line_count", 0)) + 1
            if len(logs) > MAX_LOG_LINES:
                del logs[: len(logs) - MAX_LOG_LINES]

    def _set_status(
        self,
        job_id: str,
        status: str,
        *,
        exit_code: int | None = None,
        summary: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job["status"] = status
            job["exit_code"] = exit_code
            job["finished_at"] = now_iso()
            try:
                started = datetime.fromisoformat(str(job.get("started_at")))
                job["duration_sec"] = round((datetime.now(TZ_TAIWAN) - started).total_seconds(), 3)
            except Exception:
                job["duration_sec"] = None
            if summary is not None:
                job["summary"] = summary
            self._history.append(self._summarize(job))
            self._history = self._history[-MAX_HISTORY:]
            self._save_history()
            if self._active_id == job_id:
                self._active_id = None
                self._active_proc = None

    def _build_steps(
        self, action: str, params: dict[str, Any], out_dir: Path | None
    ) -> list[tuple[list[str], Path | None]]:
        """組出各 action 的實際指令序列（list argv，shell=False）。

        Linux（Docker 容器內）直接以容器內的 ``sys.executable`` 執行訓練腳本；
        Windows 本機則維持既有 WSL 呼叫方式。
        """
        steps: list[tuple[list[str], Path | None]] = []
        if action == "retrain_models":
            target_dir = out_dir or (MANUAL_RUNS_DIR / "admin_run")
            retrain_argv = self._build_retrain_argv(params, target_dir)
            if params.get("dry_run"):
                retrain_argv.append("--dry-run")
            steps.append((retrain_argv, None))

            if params.get("auto_gate"):
                gate_argv = [
                    sys.executable,
                    str(MANUAL_RETRAIN_PY),
                    "--register-summary",
                    str(target_dir / "run_summary.json"),
                ]
                if params.get("dry_run"):
                    gate_argv.append("--dry-run")
                steps.append((gate_argv, None))

            if params.get("rebuild_after") and not params.get("dry_run"):
                steps.append(([sys.executable, str(BUILD_MAP_PY)], REPO_ROOT))
        elif action == "crawl_news":
            steps.append(([sys.executable, str(FETCH_NEWS_PY), "--live"], REPO_ROOT))
            steps.append(([sys.executable, str(SCORE_MATRIX_PY), "--sync-bulletin-impacts"], REPO_ROOT))
        elif action == "run_qc_gates":
            steps.append(([sys.executable, str(QC_GATES_PY), "--run-all"], REPO_ROOT))
        elif action == "score_matrix_5x5":
            steps.append((
                [sys.executable, str(SCORE_MATRIX_PY), "--sync-bulletin-impacts", "--upsert-matrix"],
                REPO_ROOT,
            ))
        elif action == "rebuild_dashboards":
            steps.append(([sys.executable, str(BUILD_MAP_PY)], REPO_ROOT))
            steps.append(([sys.executable, str(BUILD_DASHBOARD_PY)], REPO_ROOT))
            builder = REPO_ROOT / "src" / "dashboard" / "build_3d_command_center.py"
            steps.append(([sys.executable, str(builder)], REPO_ROOT))
        elif action == "run_tests":
            steps.append(
                (
                    [
                        sys.executable,
                        "-m",
                        "unittest",
                        "tests/automation/test_m1_gates.py",
                        "tests/automation/test_m2_gates.py",
                        "tests/automation/test_m3_v3.py",
                        "tests/automation/test_admin_backend.py",
                        "-v",
                    ],
                    REPO_ROOT,
                )
            )
        return steps

    @staticmethod
    def _build_retrain_argv(params: dict[str, Any], target_dir: Path) -> list[str]:
        """組出重訓指令；Linux 容器內原生執行，Windows 本機走 WSL。"""
        is_linux = sys.platform.startswith("linux")
        if is_linux:
            # Docker 容器內：直接以容器內的 Python 執行，絕不呼叫 wsl
            return [
                sys.executable,
                str(MANUAL_RETRAIN_PY),
                "--parks",
                ",".join(params["parks"]),
                "--horizons",
                ",".join(str(h) for h in params["horizons"]),
                "--mode",
                params["mode"],
                "--train-start-year",
                str(params["train_start_year"]),
                "--out-dir",
                str(target_dir),
            ]
        wsl_out = windows_to_wsl_path(target_dir)
        return [
            "wsl",
            "-e",
            "python3",
            windows_to_wsl_path(MANUAL_RETRAIN_PY),
            "--parks",
            ",".join(params["parks"]),
            "--horizons",
            ",".join(str(h) for h in params["horizons"]),
            "--mode",
            params["mode"],
            "--train-start-year",
            str(params["train_start_year"]),
            "--out-dir",
            wsl_out,
        ]

    def _run_job(
        self,
        job_id: str,
        action: str,
        params: dict[str, Any],
        out_dir: Path | None,
    ) -> None:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"

        summary: dict[str, Any] | None = None
        exit_code: int | None = None
        status = "succeeded"

        try:
            if out_dir is not None:
                out_dir.mkdir(parents=True, exist_ok=True)
            steps = self._build_steps(action, params, out_dir)
            for index, (argv, cwd) in enumerate(steps, start=1):
                with self._lock:
                    cancelled = self._cancel_requested
                if cancelled:
                    status = "cancelled"
                    exit_code = None
                    break
                self._append_log(job_id, f"[step {index}/{len(steps)}] $ {' '.join(argv)}")
                try:
                    proc = subprocess.Popen(
                        argv,
                        cwd=str(cwd) if cwd else None,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                        shell=False,
                        env=env,
                    )
                except Exception as exc:
                    self._append_log(job_id, f"[step {index}] 啟動失敗：{exc}")
                    status = "failed"
                    exit_code = 127
                    break

                with self._lock:
                    self._active_proc = proc
                if proc.stdout is not None:
                    for line in proc.stdout:
                        self._append_log(job_id, line.rstrip("\n"))
                returncode = proc.wait()
                with self._lock:
                    self._active_proc = None

                with self._lock:
                    cancelled = self._cancel_requested
                if cancelled:
                    status = "cancelled"
                    exit_code = returncode
                    break
                if returncode != 0:
                    self._append_log(job_id, f"[step {index}] 以退出碼 {returncode} 結束")
                    status = "failed"
                    exit_code = returncode
                    break
        except Exception as exc:  # pragma: no cover - 防護性
            self._append_log(job_id, f"未預期錯誤：{exc}")
            status = "failed"
            exit_code = exit_code if exit_code is not None else 1

        if action == "retrain_models" and out_dir is not None:
            summary = self._collect_run_summary(out_dir)
            if summary is not None:
                self._append_log(job_id, "[summary] run_summary.json 已附加至任務摘要")

        self._set_status(job_id, status, exit_code=exit_code, summary=summary)

    @staticmethod
    def _collect_run_summary(out_dir: Path) -> dict[str, Any] | None:
        """若 retrain_models 產出 run_summary.json，取出 gate_decisions 與摘要。"""
        target = out_dir / "run_summary.json"
        if not target.exists():
            return None
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"error": f"run_summary.json 解析失敗：{exc}", "path": str(target)}
        if not isinstance(data, dict):
            return {"path": str(target), "raw": str(data)[:2000]}
        summary: dict[str, Any] = {"path": str(target)}
        if "gate_decisions" in data:
            summary["gate_decisions"] = data["gate_decisions"]
        for key in ("summary", "models", "results", "promoted", "status"):
            if key in data:
                summary[key] = data[key]
        return summary


JOB_MANAGER = JobManager()


# ---------------------------------------------------------------------------
# 登入頁面（內建極簡報紙風；白底炭黑 + 政大酒紅；零外部 CDN）
# ---------------------------------------------------------------------------

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#8C1D40"/>'
    '<path d="M32 10c0 0-18 21-18 33a18 18 0 0 0 36 0C50 31 32 10 32 10z" fill="#38bdf8"/>'
    '<path d="M16 44c5-4 11-4 16 0s11 4 16 0a18 18 0 0 1-32 0z" fill="#0284c7"/>'
    '<circle cx="25" cy="34" r="3" fill="#e0f2fe" opacity="0.85"/>'
    '</svg>'
)

LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>登入｜論文資料視覺化儀表板</title>
<link rel="icon" type="image/svg+xml" href="/favicon.ico" />
<style>
  :root {
    --ink: #1c1c1c;
    --ink-soft: #55524e;
    --wine: #8b1e2d;
    --rule: #d8d3cc;
    --paper: #ffffff;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; height: 100%;
    background: var(--paper); color: var(--ink);
    font-family: "Noto Serif TC", "Source Han Serif TC", "Songti TC", Georgia, serif;
  }
  .sheet {
    max-width: 460px; margin: 0 auto; padding: 72px 24px 96px;
  }
  .masthead { border-bottom: 3px double var(--wine); padding-bottom: 18px; }
  .masthead h1 {
    margin: 0; font-size: 27px; letter-spacing: .12em; font-weight: 700;
  }
  .masthead .kicker {
    margin: 0 0 10px; font-size: 12px; letter-spacing: .3em;
    text-transform: uppercase; color: var(--wine);
  }
  .masthead .sub {
    margin: 12px 0 0; font-size: 13px; color: var(--ink-soft); letter-spacing: .04em;
  }
  form { margin-top: 40px; }
  .field { margin-bottom: 22px; }
  label {
    display: block; font-size: 12px; letter-spacing: .22em;
    text-transform: uppercase; color: var(--ink-soft); margin-bottom: 8px;
  }
  input[type="text"], input[type="password"] {
    width: 100%; padding: 11px 12px; font-size: 15px; font-family: inherit;
    color: var(--ink); background: #fbfaf8;
    border: 1px solid var(--rule); border-radius: 0; outline: none;
  }
  input[type="text"]:focus, input[type="password"]:focus {
    border-color: var(--wine); background: #fff;
  }
  button {
    width: 100%; margin-top: 8px; padding: 13px 16px; cursor: pointer;
    font-family: inherit; font-size: 15px; letter-spacing: .28em;
    color: #fff; background: var(--wine); border: 1px solid var(--wine); border-radius: 0;
  }
  button:disabled { opacity: .6; cursor: progress; }
  .notice {
    display: none; margin-top: 24px; padding: 12px 14px;
    font-size: 13px; line-height: 1.7; border-left: 3px solid var(--wine);
    background: #f7f2f3; color: var(--wine);
  }
  .notice.show { display: block; }
  .colophon {
    margin-top: 56px; padding-top: 16px; border-top: 1px solid var(--rule);
    font-size: 11px; color: var(--ink-soft); letter-spacing: .06em; line-height: 1.9;
  }
  .colophon b { color: var(--wine); font-weight: 600; }
</style>
</head>
<body>
<div class="sheet">
  <header class="masthead">
    <p class="kicker">National Chengchi University</p>
    <h1>論文資料視覺化儀表板</h1>
    <p class="sub">台灣水資源枯竭與科學園區風險分析 · 管理後端</p>
  </header>

  <form id="login-form" autocomplete="on">
    <div class="field">
      <label for="username">帳號 Account</label>
      <input type="text" id="username" name="username" autocomplete="username" required />
    </div>
    <div class="field">
      <label for="password">密碼 Password</label>
      <input type="password" id="password" name="password" autocomplete="current-password" required />
    </div>
    <button type="submit" id="submit-btn">登入系統</button>
  </form>

  <div class="notice" id="notice" role="alert" aria-live="polite"></div>

  <footer class="colophon">
    系統採 HttpOnly Session Cookie 驗證 · 連續登入失敗將暫時鎖定帳號。<br />
    <b>聯絡窗口：</b>論文研究團隊 / 資訊服務中心
  </footer>
</div>
<script>
(function () {
  var form = document.getElementById("login-form");
  var notice = document.getElementById("notice");
  var button = document.getElementById("submit-btn");
  var username = document.getElementById("username");
  var password = document.getElementById("password");

  function showNotice(message) {
    notice.textContent = message;
    notice.classList.add("show");
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    notice.classList.remove("show");
    button.disabled = true;
    button.textContent = "驗證中…";
    fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({
        username: username.value || "",
        password: password.value || ""
      })
    }).then(function (response) {
      return response.json().catch(function () { return {}; })
        .then(function (payload) { return { ok: response.ok, payload: payload }; });
    }).then(function (result) {
      if (result.ok && result.payload && result.payload.ok) {
        window.location.assign("/");
        return;
      }
      var message = (result.payload && (result.payload.message || result.payload.error)) || "登入失敗";
      if (result.payload && result.payload.must_change_password) {
        message = message + "（登入後請立即變更密碼）";
      }
      showNotice(message);
      button.disabled = false;
      button.textContent = "登入系統";
      password.value = "";
      password.focus();
    }).catch(function () {
      showNotice("無法連線至伺服器，請稍後再試。");
      button.disabled = false;
      button.textContent = "登入系統";
    });
  });
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP 處理器
# ---------------------------------------------------------------------------


_HISTORY_PARKS = ("hsinchu", "central", "southern")
_HISTORY_MODELS = ("ridge", "lstm", "random_forest", "persistence")


@lru_cache(maxsize=6)
def _history_csv(path: Path, date_column: str) -> dict[str, list[dict[str, str]]]:
    rows = {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if row.get(date_column):
                    rows.setdefault(row[date_column], []).append(row)
    except (OSError, UnicodeError, csv.Error):
        return {}
    return rows


def _history_number(value: str | float | Decimal | None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _history_prediction(park: str, target: date) -> dict[str, Any]:
    root = REPO_ROOT / "data/research/v3_20261227/models"
    day = target.isoformat()
    backtest = _history_csv(root / "backtest_2021" / f"{park}.csv", "date")
    for row in backtest.get(day, []):
        ridge = _history_number(row.get("pred_ridge_h14"))
        lstm = _history_number(row.get("pred_lstm_h14"))
        pred = ridge if ridge is not None else lstm
        if pred is None:
            continue
        actual = _history_number(row.get("actual"))
        return {
            "pred_source": "backtest_2021", "actual_storage_pct": actual,
            "pred_h14_pct": pred, "pred_ridge_h14_pct": ridge, "pred_lstm_h14_pct": lstm,
            "abs_err_h14_pp": round(abs(actual - pred), 2) if actual is not None else None,
            "origin_date_h14": (target - timedelta(days=14)).isoformat(),
            "prob_lt30_h14_pct": _history_number(row.get("prob_lt30_h14")),
        }

    predictions = _history_csv(root / park / "predictions.csv", "target_date")
    models = {"14": {}, "7": {}}
    h14 = {}
    for row in predictions.get(day, []):
        horizon, model = row.get("horizon"), row.get("model")
        pred = _history_number(row.get("pred"))
        if horizon in models and model in _HISTORY_MODELS and pred is not None:
            models[horizon][model] = pred
            if horizon == "14":
                h14[model] = row
    if not h14 and not models["7"]:
        return {"pred_source": None}
    result = {"pred_source": "v3_test", "models_h14": models["14"], "models_h7": models["7"]}
    if h14:
        model = next(name for name in _HISTORY_MODELS if name in h14)
        row = h14[model]
        result.update(
            pred_h14_model=model, pred_h14_pct=models["14"][model],
            abs_err_h14_pp=_history_number(row.get("abs_err")),
            origin_date_h14=row.get("origin_date"), split=row.get("split"),
            actual_storage_pct=_history_number(row.get("actual")),
        )
    return result


def _history_rows(sql: str) -> list[dict[str, Any]]:
    try:
        return db_bridge.query_json(f"SELECT json_agg(t) FROM ({sql}) t", timeout=10) or []
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return []


_WEATHER_METRICS = ("pp01", "tx01", "tx02", "rh01", "wd01", "ps01")


def fetch_station_weather(stno: str, target_date: str | None = None) -> dict[str, Any]:
    query = db_bridge.query_params_psycopg2
    columns = {name for (name,) in query("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'recovery' AND table_name = 'weather_daily'
    """)}
    # Only fixed identifiers enter the SQL. Keep partial recovery observations.
    observations = """
        SELECT obs_date, pp01, tx01, tx02, rh01, wd01, ps01, 0 AS priority
        FROM automation.weather_daily WHERE stno = %s AND obs_date IS NOT NULL
    """
    params = [stno]
    if {"stno", "obs_date"} <= columns:
        fields = ", ".join(key if key in columns else "NULL" for key in _WEATHER_METRICS)
        observations += f"""
            UNION ALL
            SELECT obs_date, {fields}, 1 AS priority
            FROM recovery.weather_daily WHERE stno = %s AND obs_date IS NOT NULL
        """
        params.append(stno)
    rows = query(f"""
        WITH observations AS ({observations}),
        stats AS (
            SELECT COUNT(DISTINCT obs_date) AS total, MIN(obs_date) AS first_day,
                   MAX(obs_date) AS last_day, COALESCE(%s::date, MAX(obs_date)) AS anchor
            FROM observations
        )
        SELECT s.total, s.first_day, s.last_day, s.anchor,
               o.obs_date, o.pp01, o.tx01, o.tx02, o.rh01, o.wd01, o.ps01, o.priority
        FROM stats s LEFT JOIN observations o ON o.obs_date BETWEEN s.anchor - 13 AND s.anchor
        ORDER BY o.priority
    """, (*params, target_date))
    total, first, last, anchor = rows[0][:4]
    daily = {}
    for row in rows:
        if row[4] is not None:
            daily.setdefault(row[4], row[5:])  # automation comes first
    result = dict(
        ok=True, has_data=False, stno=stno, station_name=None, requested_date=target_date,
        obs_date=None, source=None, total_rows=total, min_date=str(first) if first else None,
        max_date=str(last) if last else None, is_exact_date=False,
        rain_7d=None, rain_14d=None, rain_7d_days=0, rain_14d_days=0,
        message="該測站於指定日期無觀測紀錄" if total else "該測站無觀測紀錄",
        **dict.fromkeys(_WEATHER_METRICS),
    )
    if anchor not in daily:
        return result

    observation = daily[anchor]
    result.update(has_data=True, obs_date=str(anchor), is_exact_date=target_date is not None,
                  source=("automation", "recovery")[observation[-1]], message="")
    result.update({key: _history_number(value) for key, value in zip(_WEATHER_METRICS, observation)})
    for days in (7, 14):
        rain = [_history_number(values[0]) for day, values in daily.items()
                if (anchor - day).days < days]
        valid = [Decimal(str(value)) for value in rain if value is not None]
        result[f"rain_{days}d_days"] = len(valid)
        if valid:
            total_rain = sum(valid).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            result[f"rain_{days}d"] = _history_number(total_rain)
    return result


def query_3d_history(date_str: str) -> dict[str, Any]:
    if not isinstance(date_str, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_str):
        raise ValueError("Invalid history date")
    target = date.fromisoformat(date_str)
    day = f"DATE '{date_str}'"
    reservoirs = {}
    # Prefer the latest observation, with official data winning same-day ties.
    for table, column, rate, tie in (
        ("automation.wra_reservoir_official_backfill", "obs_date", "storage_rate_pct", "fetched_at"),
        ("public.reservoir_daily", "data_date", "storage_rate", "id"),
    ):
        rows = _history_rows(f"""
            SELECT DISTINCT ON (reservoir_id) reservoir_id, {column} AS obs_date,
                   {rate} AS storage_rate_pct, effective_storage, {column} = {day} AS is_exact_date
            FROM {table}
            WHERE reservoir_id IN ('23','22','49','106','30','39','56','12')
              AND {column} BETWEEN {day} - 7 AND {day} AND {rate} IS NOT NULL
            ORDER BY reservoir_id, {column} DESC, {tie} DESC""")
        for row in rows:
            key = str(row["reservoir_id"])
            if key not in reservoirs or row["obs_date"] > reservoirs[key]["obs_date"]:
                reservoirs[key] = row
        if len(reservoirs) == 8 and all(r["is_exact_date"] for r in reservoirs.values()):
            break

    scores = _history_rows(f"""
        SELECT DISTINCT ON (park_id) park_id, score_date, likelihood_level, impact_level,
               risk_score, alert_light, prob_scarcity_pct, evidence_quote,
               score_date = {day} AS is_exact_date
        FROM risk.matrix_5x5_daily
        WHERE horizon = 14 AND park_id IN ('hsinchu','central','southern')
          AND score_date BETWEEN {day} - 30 AND {day}
        ORDER BY park_id, score_date DESC, computed_at DESC""")
    matrix = {row["park_id"]: row for row in scores}
    parks = {
        park: {"matrix_5x5": matrix.get(park), **_history_prediction(park, target)}
        for park in _HISTORY_PARKS
    }
    return {
        "ok": True, "date": date_str, "reservoirs": reservoirs, "parks": parks,
        "has_any_prediction": any(p["pred_source"] for p in parks.values()),
        "available_ranges": {
            "storage": ["2014-01-01", "2026-12-30"],
            "backtest_2021": ["2020-10-01", "2021-07-31"],
            "v3_test": ["2023-01-01", "2025-04-13"],
        },
    }


class AdminHandler(BaseHTTPRequestHandler):
    """路由處理器：靜態 HTML、認證閘門、RBAC 權限控管、受限操作 API。"""

    server_version = "ThesisAdmin/2.0"
    protocol_version = "HTTP/1.1"

    # -- 低階回應 ---------------------------------------------------------
    def _host_is_allowed(self) -> bool:
        """Host 標頭是否位於允許清單（loopback 或 PUBLIC_HOSTS）。"""
        return is_allowed_host_header(self.headers.get("Host") or "")

    def _host_is_loopback(self) -> bool:
        """相容既有語意：僅 loopback Host（未含 PUBLIC_HOSTS）。"""
        host = (self.headers.get("Host") or "").strip()
        return bool(HOST_HEADER_RE.match(host))

    def _cors_origin(self) -> str | None | bool:
        """回傳允許的 Origin；None 代表未帶 Origin；False 代表禁止（POST 一律拒絕 null）。"""
        origin = self.headers.get("Origin")
        if origin is None:
            return None
        candidate = origin.strip()
        if is_allowed_origin(candidate):
            return candidate
        if candidate == "null" and self.command == "GET":
            return None  # 不對 null 回顯 ACAO，僅讓非敏感唯讀請求不受影響
        return False

    def _client_ip(self) -> str:
        """取得真實來源 IP：X-Real-IP > X-Forwarded-For 第一段 > client_address[0]。"""
        real_ip = (self.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            return real_ip
        forwarded = (self.headers.get("X-Forwarded-For") or "").strip()
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
        try:
            return str(self.client_address[0])
        except Exception:  # pragma: no cover - 防護性
            return ""

    def _cookie_secure(self) -> bool:
        """Cookie 是否加 Secure：COOKIE_SECURE=true 必加；false 不加；auto 看 X-Forwarded-Proto。"""
        mode = (os.environ.get("COOKIE_SECURE", "auto") or "auto").strip().lower()
        if mode in ("1", "true", "yes", "on"):
            return True
        if mode in ("0", "false", "no", "off"):
            return False
        forwarded = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
        return forwarded == "https"

    def _session_cookie_header(self, token: str, *, max_age: int) -> str:
        """組出 Set-Cookie 標頭（HttpOnly + SameSite=Lax + Path=/）。"""
        parts = [
            f"{SESSION_COOKIE_NAME}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={max_age}",
        ]
        if self._cookie_secure():
            parts.append("Secure")
        return "; ".join(parts)

    # -- Session ----------------------------------------------------------
    def _session_token(self) -> str:
        """從 Cookie 標頭取出 session token。"""
        raw = self.headers.get("Cookie") or ""
        if not raw:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:  # pragma: no cover - 惡意 Cookie
            return ""
        morsel = jar.get(SESSION_COOKIE_NAME)
        return morsel.value if morsel else ""

    def _load_session(self) -> dict[str, Any] | None:
        """載入目前工作階段（回傳 auth_service.get_session_user 的結果）。"""
        token = self._session_token()
        if not token:
            return None
        try:
            session = auth_service.get_session_user(token)
        except Exception:
            return None
        return session if isinstance(session, dict) else None

    def _current_user(self) -> dict[str, Any]:
        """目前操作者資料；AUTH_REQUIRED=False 時視為本機 admin（相容既有本機除錯模式）。"""
        session = getattr(self, "_session", None)
        if isinstance(session, dict):
            user = session.get("user")
            if isinstance(user, dict):
                return user
        if not AUTH_REQUIRED:
            return {"user_id": None, "username": "local", "role": "admin", "is_active": True}
        return {}

    def _verify_csrf_token(self, session: dict[str, Any] | None) -> bool:
        """驗證 X-Admin-Token；登入後須符合該 session 的 csrf_token。"""
        tok = (self.headers.get("X-Admin-Token") or "").strip()
        if not tok:
            return False
        if isinstance(session, dict):
            expected = str(session.get("csrf_token") or "")
            if expected:
                return hmac.compare_digest(tok, expected)
            return False
        # 未強制登入（既有本機模式）時回退既有 ADMIN_CSRF_TOKEN
        return hmac.compare_digest(tok, ADMIN_CSRF_TOKEN)

    def _csrf_token_for_page(self) -> str:
        """注入 HTML 的 CSRF token（session 優先，其次為啟動權杖）。"""
        session = getattr(self, "_session", None)
        if isinstance(session, dict):
            token = str(session.get("csrf_token") or "")
            if token:
                return token
        return ADMIN_CSRF_TOKEN

    def _require_permission(self, permission: str) -> dict[str, Any] | None:
        """檢查 RBAC 權限；無權限回 403 並回傳 None。"""
        user = self._current_user()
        role = str(user.get("role") or "")
        try:
            allowed = bool(auth_service.can_access(role, permission))
        except Exception:
            allowed = False
        if not allowed:
            self._send_json(
                403,
                {
                    "ok": False,
                    "error": "forbidden",
                    "message": f"權限不足：此操作需要 {permission} 權限",
                    "required_permission": permission,
                },
            )
            return None
        return user

    def _audit(
        self,
        event_type: str,
        *,
        target_type: str = "",
        target_id: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        """寫入稽核紀錄（失敗不影響主流程）。"""
        user = self._current_user()
        try:
            auth_service.write_audit_log(
                user.get("user_id"),
                str(user.get("username") or ""),
                event_type,
                target_type,
                target_id,
                detail or {},
                self._client_ip(),
            )
        except Exception:
            pass

    # -- 回應 -------------------------------------------------------------
    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        origin = self._cors_origin()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if isinstance(origin, str):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        if self.command == "POST" and status >= 400:
            # 防止未讀取完之 POST body 殘留污染下一筆 HTTP/1.1 keep-alive 請求
            self.send_header("Connection", "close")
            self.close_connection = True
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra_headers)

    def _send_redirect(self, location: str, status: int = 302) -> None:
        """發出重新導向（未登入 → /login）。"""
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _inject_csrf_meta(self, text: str, token: str) -> str:
        """注入 / 替換 <meta name="admin-csrf-token">（已有舊 meta 則替換，不重複插入）。"""
        meta_tag = f'<meta name="admin-csrf-token" content="{token}" />'
        if CSRF_META_RE.search(text):
            return CSRF_META_RE.sub(lambda _m: meta_tag, text, count=1)
        if "</head>" in text:
            return text.replace("</head>", f"  {meta_tag}\n</head>", 1)
        return meta_tag + text

    def _send_html_file(self, path: Path, *, inject_csrf: bool = False) -> None:
        if not path.exists():
            self._send_json(404, {"ok": False, "message": f"找不到檔案：{path.name}"})
            return
        try:
            raw = path.read_bytes()
        except OSError as exc:
            self._send_json(500, {"ok": False, "message": f"讀取失敗：{exc}"})
            return
        if inject_csrf:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("utf-8", errors="replace")
            raw = self._inject_csrf_meta(text, self._csrf_token_for_page()).encode("utf-8")
        self._send(200, raw, "text/html; charset=utf-8")

    # -- 請求解析 ---------------------------------------------------------
    def _read_json_body(self) -> tuple[bool, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return False, {"ok": False, "message": "Content-Length 非法"}
        if length <= 0:
            return False, {"ok": False, "message": "請求內容不可為空"}
        if length > MAX_BODY_BYTES:
            return False, {
                "ok": False,
                "message": f"請求內容過大（上限 {MAX_BODY_BYTES} bytes）",
            }
        raw = self.rfile.read(length)
        try:
            return True, json.loads(raw.decode("utf-8"))
        except Exception as exc:
            return False, {"ok": False, "message": f"JSON 解析失敗：{exc}"}

    def _require_json_content_type(self) -> bool:
        """有 body 時強制 Content-Type: application/json。"""
        try:
            content_len = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            content_len = 0
        if content_len <= 0:
            return True
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" not in ctype:
            self._send_json(415, {"ok": False, "message": "Content-Type 必須為 application/json"})
            return False
        return True

    # -- 入口 -------------------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802
        origin = self._cors_origin()
        if origin is False:
            self._send_json(403, {"ok": False, "message": "來源不被允許"})
            return
        headers = {
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, X-Admin-Token",
            "Access-Control-Max-Age": "600",
        }
        self._send(204, b"", "text/plain; charset=utf-8", headers)

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        super().end_headers()

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        if not self._host_is_allowed():
            self._send_json(403, {"ok": False, "message": "Host 標頭不在允許清單"})
            return
        if self._cors_origin() is False:
            self._send_json(403, {"ok": False, "message": "來源不被允許"})
            return
        path = unquote(urlsplit(self.path).path)
        if path in ("/favicon.ico", "/favicon.svg"):
            body = FAVICON_SVG.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        self._session = self._load_session()
        try:
            self._route_get(path)
        except Exception as exc:  # pragma: no cover - 防護性
            self._send_json(500, {"ok": False, "message": f"伺服器錯誤：{exc}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_is_allowed():
            self._send_json(403, {"ok": False, "message": "Host 標頭不在允許清單"})
            return
        if self._cors_origin() is False:
            self._send_json(403, {"ok": False, "message": "來源不被允許（敏感操作拒絕跨來源或 null Origin）"})
            return
        path = unquote(urlsplit(self.path).path)
        self._session = self._load_session()

        # 免登入端點：登入 / 登出（登出在已登入狀態下仍強制驗證 CSRF）
        if path in PUBLIC_POST_PATHS:
            if path == "/api/auth/login":
                if not self._require_json_content_type():
                    return
                self._handle_login()
                return
            if self._session and not self._verify_csrf_token(self._session):
                self._send_json(403, {"ok": False, "message": "缺少或無效的管理權杖（X-Admin-Token）"})
                return
            try:
                _cl = int(self.headers.get("Content-Length") or 0)
                if 0 < _cl <= MAX_BODY_BYTES:
                    self.rfile.read(_cl)
            except Exception:
                self.close_connection = True
            self._handle_logout()
            return

        # 認證閘門
        if AUTH_REQUIRED and not self._session:
            self._send_json(
                401,
                {"ok": False, "error": "auth_required", "message": "請先登入系統"},
            )
            return
        # CSRF 驗證
        if not self._verify_csrf_token(self._session):
            self._send_json(403, {"ok": False, "message": "缺少或無效的管理權杖（X-Admin-Token）"})
            return
        # P1-01：後端強制檢查 must_change_password，僅放行修改密碼端點
        _sess_user = (self._session or {}).get("user") if isinstance(self._session, dict) else None
        if AUTH_REQUIRED and _sess_user and _sess_user.get("must_change_password") is True and path != "/api/auth/change-password":
            self._send_json(
                403,
                {"ok": False, "error": "must_change_password", "message": "請先修改初始密碼後再執行此操作"},
            )
            return
        if not self._require_json_content_type():
            return
        try:
            self._route_post(path)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "message": str(exc)})
        except Exception as exc:  # pragma: no cover - 防護性
            self._send_json(500, {"ok": False, "message": f"伺服器錯誤：{exc}"})

    # -- GET 路由 ---------------------------------------------------------
    def _route_get(self, path: str) -> None:
        if path == "/api/health":
            self._send_json(200, {"ok": True})
            return

        if path == "/login":
            if self._session:
                self._send_redirect("/")
                return
            body = LOGIN_HTML.encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")
            return

        if path.startswith("/3d-libs/"):
            name = path[len("/3d-libs/"):]
            if any(c in name for c in ("\0", "\\", ":")) or ".." in name.split("/"):
                self._send_json(403, {"error": "forbidden"})
                return
            try:
                base = VENDOR_3D_LIBS_DIR.resolve()
                asset = (base / name).resolve()
                asset.relative_to(base)
                if not asset.is_file():
                    raise FileNotFoundError
                body = asset.read_bytes()
            except (ValueError, RuntimeError, OSError):
                self._send_json(404, {"error": "not_found"})
                return
            self._send(200, body, VENDOR_MIME.get(asset.suffix.lower(), "application/octet-stream"))
            return

        # 認證閘門：未登入時頁面導向 /login，API 回 401
        if AUTH_REQUIRED and not self._session:
            if path in PROTECTED_PAGES:
                self._send_redirect("/login")
                return
            if path.startswith("/api/"):
                self._send_json(
                    401,
                    {"ok": False, "error": "auth_required", "message": "請先登入系統"},
                )
                return

        if path == "/api/auth/me":
            session = self._session or {}
            user = session.get("user") if isinstance(session, dict) else None
            self._send_json(
                200,
                {
                    "ok": True,
                    "user": user or {},
                    "csrf_token": (session or {}).get("csrf_token", ADMIN_CSRF_TOKEN),
                    "auth_required": AUTH_REQUIRED,
                },
            )
            return

        if path in ("/", "/map", "/index.html"):
            self._send_html_file(MAP_HTML, inject_csrf=True)
            return
        if path == "/thesis" or path == THESIS_HTML_ROUTE or path == "/thesis_dashboard.html":
            self._send_html_file(THESIS_HTML)
            return
        if path == "/3d":
            if COMMAND_CENTER_3D_HTML.exists():
                self._send_html_file(COMMAND_CENTER_3D_HTML)
            else:
                notice = ('<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
                          '<title>尚未建置</title><h1>3D 水風險指揮中心尚未建置</h1>'
                          '<p>請在專案根目錄執行 <code>python src/dashboard/build_3d_command_center.py</code>'
                          '，完成後重新整理此頁。</p></html>')
                self._send(503, notice.encode("utf-8"), "text/html; charset=utf-8")
            return

        # P1-01：GET 端點亦強制檢查 must_change_password（僅放行主頁與 /api/auth/me）
        _sess_user = (self._session or {}).get("user") if isinstance(self._session, dict) else None
        if AUTH_REQUIRED and _sess_user and _sess_user.get("must_change_password") is True and path.startswith("/api/") and path != "/api/auth/me":
            self._send_json(
                403,
                {"ok": False, "error": "must_change_password", "message": "請先修改初始密碼後再執行此操作"},
            )
            return

        if path == "/api/station-weather":
            if self._require_permission("view_dashboard") is None:
                return
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            stno = params.get("stno", [""])[0].strip().upper()
            if not re.fullmatch(r"[A-Z0-9]{4,10}", stno):
                self._send_json(400, {"ok": False, "message": "請提供有效測站代碼"})
                return
            day = params.get("date", [None])[0]
            if day is not None:
                try:
                    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
                        raise ValueError
                    date.fromisoformat(day)
                except ValueError:
                    self._send_json(400, {"ok": False, "message": "請提供有效日期（YYYY-MM-DD）"})
                    return
            try:
                payload = fetch_station_weather(stno, day)
            except RuntimeError:
                self._send_json(503, {"ok": False, "message": "測站氣象資料暫時無法查詢"})
            else:
                self._send_json(200, payload)
            return
        if path == "/api/3d-history":
            if self._require_permission("view_dashboard") is None:
                return
            day = parse_qs(urlsplit(self.path).query).get("date", [""])[0]
            try:
                payload = query_3d_history(day)
            except ValueError:
                self._send_json(400, {"ok": False, "message": "請提供有效日期（YYYY-MM-DD）"})
            else:
                self._send_json(200, payload)
            return
        if path == "/api/status":
            if self._require_permission("access_admin") is None:
                return
            self._send_json(200, run_status_payload())
            return
        if path == "/api/models":
            if self._require_permission("access_admin") is None:
                return
            self._send_json(200, build_models_payload())
            return
        if path == "/api/data-health":
            if self._require_permission("access_admin") is None:
                return
            self._send_json(200, load_data_health_report())
            return
        if path in ("/api/admin/db/tables", "/api/admin/db/table"):
            if self._require_permission("access_admin") is None:
                return
            params = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                if path.endswith("/tables"):
                    payload = {"ok": True, "tables": db_tables()}
                else:
                    payload = db_table(params)
            except ValueError:
                self._send_json(400, {"ok": False, "message": "無效的資料表或參數"})
            except RuntimeError:
                self._send_json(503, {"ok": False, "message": "資料庫暫時無法查詢"})
            else:
                self._send_json(200, payload)
            return
        if path == "/api/jobs":
            if self._require_permission("access_admin") is None:
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "active_job_id": JOB_MANAGER.active_job_id(),
                    "jobs": unified_jobs(parse_qs(urlsplit(self.path).query).get("source", ["all"])[0]),
                },
            )
            return
        if path.startswith("/api/jobs/"):
            job_id = path[len("/api/jobs/"):]
            if job_id and "/" not in job_id:
                if self._require_permission("access_admin") is None:
                    return
                match = re.fullmatch(r"crawl_run_(\d+)", job_id)
                if match:
                    try:
                        jobs = _crawl_jobs(int(match[1]))
                    except (RuntimeError, ValueError):
                        self._send_json(503, {"ok": False, "message": "排程紀錄暫時無法查詢"})
                        return
                    detail = jobs[0] if jobs else None
                else:
                    detail = JOB_MANAGER.get_job(job_id)
                    if detail:
                        detail = dict(detail, source="manual", source_label="手動觸發")
                if detail is None:
                    self._send_json(404, {"ok": False, "message": f"找不到任務 {job_id}"})
                else:
                    self._send_json(200, {"ok": True, "job": detail})
                return
        if path == "/api/users":
            if self._require_permission("manage_users") is None:
                return
            self._send_json(200, {"ok": True, "users": _safe_call(auth_service.list_users)})
            return
        if path == "/api/audit-logs":
            if self._require_permission("manage_users") is None:
                return
            self._send_json(200, {"ok": True, "logs": _safe_call(lambda: auth_service.list_audit_logs(limit=50))})
            return
        if path == "/api/news":
            self._handle_news()
            return
        self._send_json(404, {"ok": False, "message": f"未知路徑：{path}"})

    # -- 新聞公報查詢（唯讀） ---------------------------------------------
    def _handle_news(self) -> None:
        """GET /api/news：唯讀查詢 ``automation.news_bulletins``（需 view_dashboard）。

        權限：admin 與 user 皆可查詢；未登入由既有認證閘門回 401；
        must_change_password 由既有規則回 403。

        Query 參數（白名單）：park / source_type / q / water_only / limit / offset /
        impact / sort。
        回傳：{ok, total, limit, offset, items, stats, park_counts, impact_counts}。
        ``total`` 為套用 park 與 impact 條件後的總筆數；``stats`` 為未套用 park
        條件（但套用 source_type / q / water_only）的各園區筆數分布；
        ``park_counts`` 同 ``stats``；``impact_counts`` 為套用 park 條件
        （但套用 source_type / q / water_only、不套用 impact 本身）的 1~5 級
        影響程度筆數分布。

        impact 參數：``all``（預設）或 ``1``~``5``；sort 參數：``date_desc``
        （預設）／``impact_desc``／``impact_asc``；非法值回 400。

        impact 相關欄位（impact_level / impact_light / impact_source /
        impact_rationale）可能尚未於資料庫建立；此時欄位值以 NULL 回傳，
        impact 篩選視為 all，impact_counts 為 0。
        """
        if self._require_permission("view_dashboard") is None:
            return

        params = parse_qs(urlsplit(self.path).query)

        def _first(name: str) -> str:
            values = params.get(name) or []
            return str(values[0]) if values else ""

        park = _first("park").strip().lower() or "all"
        if park != "all" and park not in NEWS_PARK_VALUES:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": "invalid_park",
                    "message": "park 參數非法（允許：all|" + "|".join(NEWS_PARK_VALUES) + "）",
                },
            )
            return

        source_type = _first("source_type").strip().lower() or "all"
        if source_type != "all" and source_type not in NEWS_SOURCE_TYPES:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": "invalid_source_type",
                    "message": "source_type 參數非法（允許：all|" + "|".join(NEWS_SOURCE_TYPES) + "）",
                },
            )
            return

        keyword = _first("q").strip()[:NEWS_MAX_KEYWORD_LEN]
        water_only = _first("water_only").strip().lower() in ("1", "true", "yes")

        impact = _first("impact").strip().lower() or "all"
        if impact != "all" and impact not in NEWS_IMPACT_VALUES:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": "invalid_impact",
                    "message": "impact 參數非法（允許：all|" + "|".join(NEWS_IMPACT_VALUES) + "）",
                },
            )
            return

        sort = _first("sort").strip().lower() or "date_desc"
        if sort not in NEWS_SORT_CLAUSES:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": "invalid_sort",
                    "message": "sort 參數非法（允許：" + "|".join(NEWS_SORT_CLAUSES) + "）",
                },
            )
            return

        limit_raw = _first("limit").strip()
        offset_raw = _first("offset").strip()
        try:
            limit = int(limit_raw) if limit_raw else NEWS_DEFAULT_LIMIT
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_limit", "message": "limit 必須為整數"})
            return
        try:
            offset = int(offset_raw) if offset_raw else 0
        except ValueError:
            self._send_json(
                400, {"ok": False, "error": "invalid_offset", "message": "offset 必須為整數"}
            )
            return
        limit = max(1, min(NEWS_MAX_LIMIT, limit))
        offset = max(0, min(10000, offset))

        sql_lit = db_bridge.sql_lit
        conditions: list[str] = []
        if source_type != "all":
            conditions.append(f"source_type = {sql_lit(source_type)}")
        if keyword:
            # ILIKE 關鍵字先跳脫 %、_、\ 再以 ESCAPE '\' 比對（避免通配符注入）
            escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            lit_pattern = sql_lit("%" + escaped + "%")
            conditions.append(
                "(COALESCE(title,'') ILIKE "
                + lit_pattern
                + " ESCAPE '\\' OR COALESCE(content,'') ILIKE "
                + lit_pattern
                + " ESCAPE '\\')"
            )
        # 測試／假資料通報一律排除（不論 water_only 與否皆不公開於新聞瀏覽器）
        conditions.append("COALESCE(title,'') !~ " + sql_lit(NEWS_TEST_BULLETIN_REGEX))
        if water_only:
            # 水情相關性必要條件，且排除非水情雜訊（災防系統／盤點用地／氣候入口網站等）
            conditions.append(
                "((COALESCE(title,'') || ' ' || COALESCE(content,'')) ~ "
                + sql_lit(NEWS_WATER_CORE_REGEX)
                + " AND (COALESCE(title,'') || ' ' || COALESCE(content,'')) !~ "
                + sql_lit(NEWS_NON_WATER_NOISE_REGEX)
                + ")"
            )
        base_where = " AND ".join(conditions) if conditions else "TRUE"
        park_where = "TRUE" if park == "all" else f"park_id = {sql_lit(park)}"

        # impact 欄位可能尚未於資料庫建立（schema migration 前）；缺欄時以 NULL 替代
        impact_cols = _news_impact_columns()
        has_impact_level = "impact_level" in impact_cols
        impact_select = ", ".join(
            name
            if name in impact_cols
            else f"NULL::{NEWS_IMPACT_COLUMN_TYPES[name]} AS {name}"
            for name in NEWS_IMPACT_COLUMN_TYPES
        )
        base_cols = (
            "id, park_id, source_type, source_name, published_at, published_date, "
            "title, content, url, is_provisional, fetched_at"
        )
        # base CTE 以別名定義欄位；後續 CTE 僅能取用欄名
        cols = base_cols + ", " + impact_select
        out_cols = base_cols + ", " + ", ".join(NEWS_IMPACT_COLUMN_TYPES)
        # impact 篩選僅在 impact_level 欄位存在時有意義（缺欄時視為 all）
        impact_where = (
            f"impact_level = {int(impact)}"
            if (has_impact_level and impact != "all")
            else "TRUE"
        )
        sort_clause = NEWS_SORT_CLAUSES[sort]
        sql = (
            "WITH base AS (SELECT "
            + cols
            + " FROM automation.news_bulletins WHERE "
            + base_where
            + "), scoped AS (SELECT * FROM base WHERE "
            + park_where
            + "), scoped_impact AS (SELECT * FROM scoped WHERE "
            + impact_where
            + ") SELECT json_build_object("
            + "'total', (SELECT count(*) FROM scoped_impact),"
            + "'items', COALESCE((SELECT json_agg(t) FROM (SELECT "
            + out_cols
            + " FROM scoped_impact ORDER BY "
            + sort_clause
            + " LIMIT "
            + str(limit)
            + " OFFSET "
            + str(offset)
            + ") t), '[]'::json),"
            + "'stats', json_build_object("
            + "'all', (SELECT count(*) FROM base),"
            + "'hsinchu', (SELECT count(*) FROM base WHERE park_id = 'hsinchu'),"
            + "'central', (SELECT count(*) FROM base WHERE park_id = 'central'),"
            + "'southern', (SELECT count(*) FROM base WHERE park_id = 'southern'),"
            + "'national', (SELECT count(*) FROM base WHERE park_id = 'national')"
            + "),"
            + "'park_counts', json_build_object("
            + "'all', (SELECT count(*) FROM base),"
            + "'hsinchu', (SELECT count(*) FROM base WHERE park_id = 'hsinchu'),"
            + "'central', (SELECT count(*) FROM base WHERE park_id = 'central'),"
            + "'southern', (SELECT count(*) FROM base WHERE park_id = 'southern'),"
            + "'national', (SELECT count(*) FROM base WHERE park_id = 'national')"
            + "),"
            + "'impact_counts', json_build_object("
            + "'1', (SELECT count(*) FROM scoped WHERE impact_level = 1),"
            + "'2', (SELECT count(*) FROM scoped WHERE impact_level = 2),"
            + "'3', (SELECT count(*) FROM scoped WHERE impact_level = 3),"
            + "'4', (SELECT count(*) FROM scoped WHERE impact_level = 4),"
            + "'5', (SELECT count(*) FROM scoped WHERE impact_level = 5)"
            + "));"
        )

        ok, output = _psql(sql, timeout=30.0)
        if not ok:
            print(f"[api/news] DB error: {output}", file=sys.stderr, flush=True)
            self._send_json(
                500,
                {"ok": False, "error": "query_failed", "message": "新聞查詢暫時失敗，請稍後再試"},
            )
            return

        payload = _parse_news_json(output)
        if payload is None:
            self._send_json(
                500,
                {"ok": False, "error": "parse_failed", "message": "新聞查詢結果解析失敗"},
            )
            return

        items = payload.get("items")
        stats = payload.get("stats")
        park_counts = payload.get("park_counts")
        raw_impact_counts = payload.get("impact_counts")
        try:
            total = int(payload.get("total") or 0)
        except (TypeError, ValueError):
            total = 0
        # impact_counts 固定輸出 1~5 五個鍵；缺欄位時全為 0
        impact_counts: dict[str, int] = {}
        for key in NEWS_IMPACT_VALUES:
            try:
                impact_counts[key] = int((raw_impact_counts or {}).get(key, 0) or 0)
            except (TypeError, ValueError, AttributeError):
                impact_counts[key] = 0
        self._send_json(
            200,
            {
                "ok": True,
                "total": total,
                "limit": limit,
                "offset": offset,
                "impact": impact,
                "sort": sort,
                "items": items if isinstance(items, list) else [],
                "stats": stats if isinstance(stats, dict) else {},
                "park_counts": park_counts if isinstance(park_counts, dict) else {},
                "impact_counts": impact_counts,
            },
        )

    # -- POST 路由 --------------------------------------------------------
    def _route_post(self, path: str) -> None:
        if path == "/api/auth/change-password":
            self._handle_change_password()
            return

        if path == "/api/users":
            self._handle_create_user()
            return

        if path.startswith("/api/users/") and path.endswith("/update"):
            target_id = path[len("/api/users/"): -len("/update")]
            self._handle_update_user(target_id)
            return

        if path.startswith("/api/users/") and path.endswith("/reset-password"):
            target_id = path[len("/api/users/"): -len("/reset-password")]
            self._handle_reset_password(target_id)
            return

        if path.startswith("/api/users/") and path.endswith("/unlock"):
            target_id = path[len("/api/users/"): -len("/unlock")]
            self._handle_unlock_user(target_id)
            return

        if path == "/api/jobs/run":
            if self._require_permission("run_jobs") is None:
                return
            ok, payload = self._read_json_body()
            if not ok:
                self._send_json(400, payload)
                return
            try:
                action, params = validate_job_request(payload)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "message": str(exc)})
                return
            status, body = JOB_MANAGER.start(action, params)
            if status == 202:
                self._audit(
                    "job_run",
                    target_type="job",
                    target_id=str(body.get("job_id") or ""),
                    detail={"action": action, "params": params},
                )
            self._send_json(status, body)
            return

        if path == "/api/data-health/run":
            if self._require_permission("run_jobs") is None:
                return
            # 讀掉可能存在的請求主體，避免 keep-alive 殘留污染下一筆請求
            try:
                _dh_len = int(self.headers.get("Content-Length") or 0)
                if 0 < _dh_len <= MAX_BODY_BYTES:
                    self.rfile.read(_dh_len)
            except Exception:
                self.close_connection = True
            status, body = run_data_health_check_sync()
            if status == 200:
                report = body.get("report")
                report = report if isinstance(report, dict) else {}
                counts = report.get("counts")
                self._audit(
                    "data_health_run",
                    target_type="health_check",
                    target_id="latest",
                    detail={
                        "overall_status": str(report.get("overall_status") or ""),
                        "counts": counts if isinstance(counts, dict) else {},
                    },
                )
            self._send_json(status, body)
            return

        if path == "/api/models/promote":
            if self._require_permission("promote_model") is None:
                return
            ok, payload = self._read_json_body()
            if not ok:
                self._send_json(400, payload)
                return
            self._handle_promote(payload)
            return

        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job_id = path[len("/api/jobs/"): -len("/cancel")]
            if self._require_permission("run_jobs") is None:
                return
            status, body = JOB_MANAGER.cancel(job_id)
            if status == 200:
                self._audit("job_cancel", target_type="job", target_id=job_id)
            self._send_json(status, body)
            return

        self._send_json(404, {"ok": False, "message": f"未知路徑：{path}"})

    # -- 認證端點 ---------------------------------------------------------
    def _handle_login(self) -> None:
        """POST /api/auth/login：驗證帳密並發放 HttpOnly Session Cookie。"""
        ok, payload = self._read_json_body()
        if not ok:
            self._send_json(400, payload)
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "message": "請求內容必須為 JSON 物件"})
            return
        username = payload.get("username")
        password = payload.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            self._send_json(400, {"ok": False, "message": "username 與 password 必須為字串"})
            return

        client_ip = self._client_ip()
        try:
            success, result = auth_service.authenticate(
                username,
                password,
                client_ip=client_ip,
                user_agent=(self.headers.get("User-Agent") or "")[:200],
            )
        except Exception as exc:
            self._send_json(503, {"ok": False, "error": "auth_unavailable", "message": f"認證服務不可用：{exc}"})
            return

        if not success:
            result = result if isinstance(result, dict) else {}
            error_code = str(result.get("error") or "invalid_credentials")
            message = str(result.get("message") or "登入失敗")
            status = 429 if ("lock" in error_code.lower() or "too_many" in error_code.lower()) else 401
            self._send_json(
                status,
                {"ok": False, "error": error_code, "message": message},
            )
            return

        result = result if isinstance(result, dict) else {}
        token = str(result.get("token") or "")
        user = result.get("user") if isinstance(result.get("user"), dict) else {}
        cookie = self._session_cookie_header(token, max_age=SESSION_COOKIE_MAX_AGE)
        self._send_json(
            200,
            {
                "ok": True,
                "user": user,
                "csrf_token": str(result.get("csrf_token") or ""),
                "expires_at": result.get("expires_at"),
            },
            {"Set-Cookie": cookie},
        )

    def _handle_logout(self) -> None:
        """POST /api/auth/logout：撤銷 session 並清除 Cookie。"""
        token = self._session_token()
        if token:
            try:
                session = self._session or {}
                auth_service.revoke_session(
                    token,
                    actor=session.get("user") if isinstance(session, dict) else None,
                    client_ip=self._client_ip(),
                )
            except Exception:
                pass
        cookie = self._session_cookie_header("", max_age=0)
        self._send_json(200, {"ok": True}, {"Set-Cookie": cookie})

    def _handle_change_password(self) -> None:
        """POST /api/auth/change-password：變更自己的密碼（保留當前 session）。"""
        ok, payload = self._read_json_body()
        if not ok:
            self._send_json(400, payload)
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "message": "請求內容必須為 JSON 物件"})
            return
        current_password = payload.get("current_password")
        new_password = payload.get("new_password")
        if not isinstance(current_password, str) or not isinstance(new_password, str):
            self._send_json(400, {"ok": False, "message": "current_password 與 new_password 必須為字串"})
            return
        session = self._session or {}
        user = session.get("user") if isinstance(session, dict) else None
        try:
            result = auth_service.change_own_password(
                user=user or {},
                current_password=current_password,
                new_password=new_password,
                keep_token=self._session_token(),
                client_ip=self._client_ip(),
            )
        except ValueError as exc:
            self._send_json(400, {"ok": False, "message": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"ok": False, "message": f"變更密碼失敗：{exc}"})
            return
        self._send_json(200, {"ok": True, "user": result})

    # -- 使用者維護管理 ----------------------------------------------------
    def _handle_create_user(self) -> None:
        """POST /api/users：新增使用者（需 manage_users）。"""
        if self._require_permission("manage_users") is None:
            return
        ok, payload = self._read_json_body()
        if not ok:
            self._send_json(400, payload)
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "message": "請求內容必須為 JSON 物件"})
            return
        username = payload.get("username")
        display_name = payload.get("display_name")
        email = payload.get("email")
        role = payload.get("role")
        password = payload.get("password")
        must_change = payload.get("must_change_password", True)
        if not isinstance(username, str) or not isinstance(password, str):
            self._send_json(400, {"ok": False, "message": "username 與 password 必須為字串"})
            return
        if not isinstance(display_name, str):
            display_name = username
        if not isinstance(email, str):
            email = ""
        if not isinstance(role, str):
            role = "user"
        if not isinstance(must_change, bool):
            must_change = True
        try:
            user = auth_service.create_user(
                actor=self._current_user(),
                username=username,
                display_name=display_name,
                email=email,
                role=role,
                password=password,
                must_change_password=must_change,
                client_ip=self._client_ip(),
            )
        except ValueError as exc:
            self._send_json(400, {"ok": False, "message": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"ok": False, "message": f"建立使用者失敗：{exc}"})
            return
        self._send_json(201, {"ok": True, "user": user})

    def _handle_update_user(self, target_id: str) -> None:
        """POST /api/users/<id>/update：更新使用者資料（需 manage_users）。"""
        if self._require_permission("manage_users") is None:
            return
        user_id = _parse_user_id(target_id)
        if user_id is None:
            self._send_json(400, {"ok": False, "message": "使用者 id 必須為整數"})
            return
        ok, payload = self._read_json_body()
        if not ok:
            self._send_json(400, payload)
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "message": "請求內容必須為 JSON 物件"})
            return
        display_name = payload.get("display_name")
        email = payload.get("email")
        role = payload.get("role")
        is_active = payload.get("is_active")
        if display_name is not None and not isinstance(display_name, str):
            self._send_json(400, {"ok": False, "message": "display_name 必須為字串"})
            return
        if email is not None and not isinstance(email, str):
            self._send_json(400, {"ok": False, "message": "email 必須為字串"})
            return
        if role is not None and not isinstance(role, str):
            self._send_json(400, {"ok": False, "message": "role 必須為字串"})
            return
        if is_active is not None and not isinstance(is_active, bool):
            self._send_json(400, {"ok": False, "message": "is_active 必須為 bool"})
            return
        try:
            user = auth_service.update_user(
                actor=self._current_user(),
                target_id=user_id,
                display_name=display_name,
                email=email,
                role=role,
                is_active=is_active,
                client_ip=self._client_ip(),
            )
        except ValueError as exc:
            status = 409 if "管理員" in str(exc) else 400
            self._send_json(status, {"ok": False, "message": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"ok": False, "message": f"更新使用者失敗：{exc}"})
            return
        self._send_json(200, {"ok": True, "user": user})

    def _handle_reset_password(self, target_id: str) -> None:
        """POST /api/users/<id>/reset-password：重設密碼（需 manage_users）。"""
        if self._require_permission("manage_users") is None:
            return
        user_id = _parse_user_id(target_id)
        if user_id is None:
            self._send_json(400, {"ok": False, "message": "使用者 id 必須為整數"})
            return
        ok, payload = self._read_json_body()
        if not ok:
            self._send_json(400, payload)
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "message": "請求內容必須為 JSON 物件"})
            return
        new_password = payload.get("new_password")
        must_change = payload.get("must_change_password", True)
        if not isinstance(new_password, str):
            self._send_json(400, {"ok": False, "message": "new_password 必須為字串"})
            return
        if not isinstance(must_change, bool):
            must_change = True
        try:
            user = auth_service.reset_user_password(
                actor=self._current_user(),
                target_id=user_id,
                new_password=new_password,
                must_change_password=must_change,
                client_ip=self._client_ip(),
            )
        except ValueError as exc:
            self._send_json(400, {"ok": False, "message": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"ok": False, "message": f"重設密碼失敗：{exc}"})
            return
        self._send_json(200, {"ok": True, "user": user})

    def _handle_unlock_user(self, target_id: str) -> None:
        """POST /api/users/<id>/unlock：解除帳號鎖定（需 manage_users）。"""
        if self._require_permission("manage_users") is None:
            return
        user_id = _parse_user_id(target_id)
        if user_id is None:
            self._send_json(400, {"ok": False, "message": "使用者 id 必須為整數"})
            return
        try:
            user = auth_service.unlock_user(
                actor=self._current_user(),
                target_id=user_id,
                client_ip=self._client_ip(),
            )
        except ValueError as exc:
            self._send_json(404, {"ok": False, "message": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"ok": False, "message": f"解除鎖定失敗：{exc}"})
            return
        self._send_json(200, {"ok": True, "user": user})

    # -- 晉升 -------------------------------------------------------------
    def _handle_promote(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "message": "請求內容必須為 JSON 物件"})
            return
        model_id = payload.get("model_id")
        if isinstance(model_id, bool) or not isinstance(model_id, int):
            self._send_json(400, {"ok": False, "message": "model_id 必須為整數"})
            return
        manual_override = payload.get("manual_override", False)
        if not isinstance(manual_override, bool):
            self._send_json(400, {"ok": False, "message": "manual_override 必須為 bool"})
            return
        reason = payload.get("reason", "")
        if not isinstance(reason, str):
            self._send_json(400, {"ok": False, "message": "reason 必須為字串"})
            return

        # 人工覆寫僅限 admin（override_promote）
        if manual_override:
            if self._require_permission("override_promote") is None:
                return

        mrg = load_model_registry_gate()
        if mrg is None:
            self._send_json(500, {"ok": False, "message": "model_registry_gate 不可用"})
            return

        try:
            rows = mrg.list_model_registry()
        except Exception as exc:
            self._send_json(503, {"ok": False, "message": f"無法讀取模型註冊表：{exc}"})
            return
        if not isinstance(rows, list):
            rows = list(rows or [])

        target = next((row for row in rows if row.get("model_id") == model_id), None)
        if target is None:
            self._send_json(404, {"ok": False, "message": f"找不到 model_id={model_id}"})
            return

        current_champion = None
        for row in rows:
            if (
                str(row.get("role", "")).lower() == "champion"
                and row.get("park_id") == target.get("park_id")
                and row.get("horizon") == target.get("horizon")
                and row.get("model_id") != model_id
            ):
                current_champion = row
                break

        status, body = decide_model_promotion(
            target,
            current_champion,
            manual_override=manual_override,
            reason=reason,
        )
        if status != 200:
            self._send_json(status, body)
            return
        if body.get("noop"):
            self._send_json(200, body)
            return

        # 單一 SQL 交易：原 champion -> retired；目標 -> champion
        try:
            sql_lit = mrg.sql_lit
        except Exception as exc:
            self._send_json(500, {"ok": False, "message": f"sql_lit 不可用：{exc}"})
            return
        park_id = target.get("park_id")
        horizon = target.get("horizon")
        final_reason = str(body.get("promoted_reason") or "")
        sql = (
            "BEGIN;\n"
            "LOCK TABLE risk.model_registry IN SHARE ROW EXCLUSIVE MODE;\n"
            "DO $$\n"
            "DECLARE v_qc boolean; v_target_rmse double precision; v_champ_rmse double precision;\n"
            "BEGIN\n"
            f"  SELECT qc_passed, val_rmse INTO v_qc, v_target_rmse FROM risk.model_registry WHERE model_id={sql_lit(model_id)};\n"
            "  IF v_qc IS NOT TRUE THEN RAISE EXCEPTION 'qc_failed'; END IF;\n"
            f"  SELECT val_rmse INTO v_champ_rmse FROM risk.model_registry WHERE park_id={sql_lit(park_id)} AND horizon={sql_lit(horizon)} AND role='champion' AND model_id <> {sql_lit(model_id)} LIMIT 1;\n"
            + (
                ""
                if bool(body.get("manual_override_used", False))
                else "  IF v_champ_rmse IS NOT NULL AND v_target_rmse IS NOT NULL AND v_target_rmse > v_champ_rmse THEN RAISE EXCEPTION 'rmse_regressed_race'; END IF;\n"
            )
            + f"  UPDATE risk.model_registry SET role='retired' WHERE park_id={sql_lit(park_id)} AND horizon={sql_lit(horizon)} AND role='champion' AND model_id <> {sql_lit(model_id)};\n"
            + f"  UPDATE risk.model_registry SET role='champion', promoted_reason={sql_lit(final_reason)} WHERE model_id={sql_lit(model_id)} AND qc_passed=TRUE;\n"
            "END $$;\n"
            "COMMIT;"
        )
        db_ok, db_error = _run_sql_transaction(sql)
        if not db_ok:
            self._send_json(500, {"ok": False, "message": f"晉升交易失敗：{db_error}"})
            return

        self._audit(
            "model_promoted",
            target_type="model",
            target_id=str(model_id),
            detail={
                "park_id": park_id,
                "horizon": horizon,
                "manual_override_used": bool(body.get("manual_override_used", False)),
                "promoted_reason": final_reason,
            },
        )
        self._send_json(
            200,
            {
                "ok": True,
                "model_id": model_id,
                "promoted_reason": final_reason,
                "manual_override_used": bool(body.get("manual_override_used", False)),
            },
        )


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _db_mode() -> str:
    """目前 DB 連線模式（psycopg2 / psql_tcp / docker_exec / unknown）。"""
    try:
        return str(db_bridge.get_db_mode())
    except Exception:
        return "unknown"


def _safe_call(func, default: Any = None) -> Any:
    """安全呼叫（失敗回傳預設值，避免整個端點 500）。"""
    try:
        return func()
    except Exception:
        return default


def _parse_user_id(raw: str) -> int | None:
    """解析使用者 id；非正整數回傳 None。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# ---------------------------------------------------------------------------
# 狀態組裝
# ---------------------------------------------------------------------------


def _read_scheduler_status() -> dict[str, Any]:
    """唯讀排程狀態，僅公開儀表板所需欄位。"""
    path = REPO_ROOT / "data" / "automation" / "scheduler_state.json"
    unavailable = {"present": False, "alive": False}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return unavailable
    if not isinstance(state, dict):
        return unavailable

    try:
        heartbeat = datetime.fromisoformat(str(state.get("heartbeat_at")).replace("Z", "+00:00"))
        if heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=TZ_TAIWAN)
        age = (datetime.now(TZ_TAIWAN) - heartbeat).total_seconds()
        alive = 0 <= age < 180
    except ValueError:
        alive = False
    return {
        "present": True,
        "alive": alive,
        "enabled": state.get("enabled") is True,
        "schedule_time": state.get("schedule_time"),
        "heartbeat_at": state.get("heartbeat_at"),
        "next_run_at": state.get("next_run_at"),
        "last_run_at": state.get("last_run_at"),
        "last_status": state.get("last_status"),
    }


def run_status_payload() -> dict[str, Any]:
    """組出 /api/status 回應（DB 失敗時優雅降級）。

    ``recovery_manifest`` 會於 Docker ``:ro`` 掛載環境下仍正確檢查 manifest
    內各檔案的 SHA256（22 檔）。
    """
    db_ok, counts = _query_row_counts()
    news_rows = int(counts.get("automation.news_bulletins", 0) or 0)
    news_water_rows = _query_news_water_count() if db_ok else 0
    payload: dict[str, Any] = {
        "ok": True,
        "server_time": now_iso(),
        "db_connected": db_ok,
        "row_counts": counts,
        "news_rows": news_rows,
        "news_water_rows": news_water_rows,
        "scheduler": _read_scheduler_status(),
        "recovery_flags": {name: _flag_status(name) for name in COMPLETED_FLAG_NAMES},
        "recovery_manifest": _check_manifest(),
        "manual_runs": _manual_runs_status(),
        "active_job_id": JOB_MANAGER.active_job_id(),
    }
    if not db_ok:
        payload["db_error"] = "資料庫查詢失敗（已降級）"
    return payload


def build_status_payload() -> dict[str, Any]:
    """相容既有命名的別名（等同 run_status_payload）。"""
    return run_status_payload()


def build_models_payload() -> dict[str, Any]:
    """組出 /api/models 回應（透過既有 model_registry_gate 讀取）。"""
    mrg = load_model_registry_gate()
    if mrg is None:
        return {"ok": False, "db_connected": False, "rows": [], "by_park": {},
                "message": "model_registry_gate 不可用"}
    try:
        raw_rows = mrg.list_model_registry()
    except Exception as exc:
        return {
            "ok": False,
            "db_connected": False,
            "rows": [],
            "by_park": {},
            "message": f"無法讀取模型註冊表：{exc}",
        }
    rows: list[dict[str, Any]] = []
    if isinstance(raw_rows, list):
        rows = [row for row in raw_rows if isinstance(row, dict)]
    elif isinstance(raw_rows, dict):
        for key, value in raw_rows.items():
            if isinstance(value, dict):
                rows.append({"park_id": key, **value})
            else:
                rows.append({"park_id": key, "value": value})
    by_park: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_park.setdefault(str(row.get("park_id", "unknown")), []).append(row)
    return {"ok": True, "db_connected": True, "rows": rows, "by_park": by_park}


# ---------------------------------------------------------------------------
# 資料健康總覽（Batch 3B-1）
# ---------------------------------------------------------------------------


def load_data_health_report() -> dict[str, Any]:
    """讀取最新資料健康報告。

    回傳結構固定為 ``{"ok", "exists", "report"}``；報告不存在或無法解析時，
    ``exists`` 為 ``False`` 且附帶可顯示的 ``message``。
    """
    missing_payload = {
        "ok": True,
        "exists": False,
        "report": None,
        "message": "尚未產生資料健康報告，請點擊「立即重新健檢」。",
    }
    try:
        if not DATA_HEALTH_REPORT_PATH.is_file():
            return missing_payload
        raw = DATA_HEALTH_REPORT_PATH.read_text(encoding="utf-8")
    except OSError:
        return missing_payload
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {
            "ok": True,
            "exists": False,
            "report": None,
            "message": "健康報告檔案無法解析，請重新執行健檢。",
        }
    return {"ok": True, "exists": True, "report": data}


def run_data_health_check_sync(timeout: int = 120) -> tuple[int, dict[str, Any]]:
    """同步執行資料健康檢查腳本，回傳 ``(http_status, payload)``。

    安全邊界：以陣列形式呼叫 ``subprocess.run``（不使用 shell=True），擷取輸出
    不回傳、不記錄任何環境變數或密碼；錯誤訊息一律使用固定文案。
    """
    if not _DATA_HEALTH_LOCK.acquire(blocking=False):
        return (409, {"ok": False, "message": "資料健康檢查正在執行中，請稍候再試。"})
    started = time.time()
    try:
        if not DATA_HEALTH_SCRIPT.is_file():
            return (500, {"ok": False, "message": "健康檢查執行失敗。"})
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    str(DATA_HEALTH_SCRIPT),
                    "--quiet",
                    "--output",
                    str(DATA_HEALTH_REPORT_PATH),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return (504, {"ok": False, "message": "健康檢查逾時，請稍候再試。"})
        except Exception:
            return (500, {"ok": False, "message": "健康檢查執行失敗。"})
        if completed.returncode != 0:
            return (500, {"ok": False, "message": "健康檢查執行失敗。"})
    finally:
        _DATA_HEALTH_LOCK.release()

    duration = round(time.time() - started, 3)
    result = load_data_health_report()
    report = result.get("report")
    if not result.get("exists") or report is None:
        return (500, {"ok": False, "message": "健康檢查執行失敗。"})
    return (200, {"ok": True, "exists": True, "report": report, "duration_sec": duration})


# ---------------------------------------------------------------------------
# 啟動 / 關閉
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="論文儀表板管理後端（預設僅限本機 loopback）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="綁定位址（預設僅允許 loopback）")
    parser.add_argument("--port", type=int, default=8765, help="綁定連接埠（預設 8765）")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="允許綁定 0.0.0.0（Docker 容器對外由 Nginx 轉發；預設為 loopback）",
    )
    return parser


def resolve_bind_host(host: str, *, allow_remote: bool) -> str:
    """決定實際綁定位址。

    * 未允許遠端時 → 一律呼叫 ``validate_loopback_host()``（維持既有安全邊界）。
    * 允許遠端時 → 可綁定 0.0.0.0（Docker 容器情境）。
    """
    if not allow_remote:
        return validate_loopback_host(host)
    env_host = (os.environ.get("WEB_BIND_HOST", "") or "").strip()
    if env_host:
        return env_host
    normalized = (host or "").strip().lower()
    if normalized in ("", "127.0.0.1", "localhost", "::1"):
        return "0.0.0.0"
    return normalized


def print_banner(host: str, port: int) -> None:
    """印出友善的繁體中文啟動橫幅。"""
    display_host = "127.0.0.1" if host in ("localhost", "::1") else host
    line = "─" * 56
    print(line)
    print("  論文儀表板管理後端已啟動")
    print(f"  服務網址： http://{display_host}:{port}/")
    print(f"  論文儀表板：http://{display_host}:{port}/thesis")
    print(f"  登入頁面： http://{display_host}:{port}/login")
    print(f"  API 健康檢查：http://{display_host}:{port}/api/health")
    print(f"  認證模式： {'必須登入' if AUTH_REQUIRED else '停用（僅限本機除錯）'}")
    print(f"  資料庫模式： {_db_mode()}")
    print("  停止服務：Ctrl+C")
    print(line)


def bootstrap_auth() -> dict[str, Any] | None:
    """啟動時冪等建立 auth schema 並在必要時建立初始管理員。"""
    try:
        return auth_service.ensure_schema_and_bootstrap_admin()
    except Exception as exc:  # pragma: no cover - 環境問題（DB 未啟動等）
        print(f"[警告] 無法初始化認證 schema：{exc}", file=sys.stderr)
        return None


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    allow_remote = bool(args.allow_remote) or (
        (os.environ.get("WEB_BIND_HOST", "") or "").strip() == "0.0.0.0"
    )
    try:
        host = resolve_bind_host(args.host, allow_remote=allow_remote)
    except ValueError as exc:
        print(f"[安全限制] {exc}", file=sys.stderr)
        return 2
    if not (1 <= args.port <= 65535):
        print("[安全限制] port 必須介於 1 與 65535", file=sys.stderr)
        return 2

    if AUTH_REQUIRED:
        bootstrap_auth()
    else:
        print("[警告] AUTH_REQUIRED 已停用：所有端點皆可匿名存取（僅限本機除錯）。")

    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer((host, args.port), AdminHandler)
    print_banner(host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服務…")
    finally:
        server.shutdown()
        server.server_close()
        print("服務已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
