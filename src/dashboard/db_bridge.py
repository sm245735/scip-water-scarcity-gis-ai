# -*- coding: utf-8 -*-
"""
資料庫橋接層（db_bridge）
================================

本模組為 Dashboard 提供「SQL 執行」的統一入口，目標是同時支援兩種使用情境：

1. **Docker 容器內執行**（正式部署情境）
   - 環境變數 ``PGHOST`` 通常由 compose / k8s 注入，指向 PostgreSQL 服務位址。
   - 若環境中安裝了 ``psycopg2``，則可走 psycopg2 原生連線。
   - 否則若環境中有 ``psql`` 指令，則走 psql 的 TCP 連線。
   - 密碼一律由 ``PGPASSWORD`` 環境變數提供，**絕不** 出現在命令列參數中。

2. **Windows 本機開發**（無 ``PGHOST`` 的情境）
   - 改用 ``docker exec -i <container> psql ...`` 走容器的 unix socket / local socket。
   - 容器名稱預設為 ``thesis-recovery-db-1``，可用 ``DB_CONTAINER`` 覆寫。

設計原則
--------
* 僅依賴 Python 標準庫（``subprocess`` / ``os`` / ``json`` / ``shutil`` / ``datetime`` /
  ``importlib.util``），``psycopg2`` 為**選用**相依，缺少時僅影響參數化查詢功能。
* 所有 ``subprocess`` 呼叫一律使用 ``shell=False``（避免命令注入）與 ``encoding="utf-8"``。
* 密碼僅透過環境變數傳遞（``PGPASSWORD``），不會出現在 ``argv`` 或錯誤訊息中。

作者註：本檔案為自動產生的基礎設施模組，註解使用繁體中文。
"""

from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import os
import shutil
import subprocess
from typing import Any, List, Optional, Sequence, Tuple

__all__ = [
    "DEFAULT_CONTAINER",
    "DEFAULT_USER",
    "DEFAULT_DB",
    "sql_lit",
    "get_db_mode",
    "run_psql",
    "query_json",
    "exec_sql",
    "query_params_psycopg2",
]

# ---------------------------------------------------------------------------
# 常數：資料庫連線預設值
# ---------------------------------------------------------------------------

#: Docker 容器名稱（Windows 本機開發情境，透過 docker exec 進入）
DEFAULT_CONTAINER = "thesis-recovery-db-1"

#: PostgreSQL 帳號名稱
DEFAULT_USER = "thesis"

#: PostgreSQL 資料庫名稱
DEFAULT_DB = "thesis_recovery"


# ---------------------------------------------------------------------------
# 1. 安全字面值處理
# ---------------------------------------------------------------------------

def sql_lit(val: Any) -> str:
    """將 Python 值轉換為安全的 SQL 字面值（literal）。

    規則：
      * ``None``      -> ``NULL``
      * ``bool``      -> ``TRUE`` / ``FALSE``（注意：布林檢查需早於整數檢查）
      * ``int``       -> 十進位整數字串
      * ``float``     -> 有限值以 ``repr`` 輸出；``NaN`` / ``inf`` / ``-inf`` 拋出
                         ``ValueError``（避免產生 SQL 語法不合法或語意錯誤的字面值）
      * ``date`` / ``datetime`` -> ISO-8601 字串（含引號）
      * ``str``       -> 單引號包覆，並將內部單引號加倍跳脫；字串內含 NUL (``\\x00``)
                         時拋出 ``ValueError``

    參數:
        val: 任何 Python 值。

    回傳:
        可直接嵌入 SQL 語句的字面值字串。

    範例:
        >>> sql_lit("O'Brien")
        "'O''Brien'"
        >>> sql_lit(None)
        'NULL'
    """
    # 布林必須在整數之前判斷，因為 ``bool`` 是 ``int`` 的子類別
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"

    if val is None:
        return "NULL"

    if isinstance(val, int):
        return str(val)

    if isinstance(val, float):
        # NaN / +inf / -inf 在 SQL 中沒有對應字面值，直接拒絕
        if val != val or val in (float("inf"), float("-inf")):
            raise ValueError(f"不支援非有限浮點數作為 SQL 字面值: {val!r}")
        return repr(val)

    if isinstance(val, _dt.datetime):
        # datetime 需先於 date 判斷（datetime 是 date 的子類別）
        return "'" + val.isoformat() + "'"

    if isinstance(val, _dt.date):
        return "'" + val.isoformat() + "'"

    if isinstance(val, (bytes, bytearray)):
        raise ValueError("不支援 bytes/bytearray 作為 SQL 字面值，請改用參數化查詢")

    if isinstance(val, str):
        # NUL 字元會截斷 PostgreSQL 的文字內容，屬於危險輸入
        if "\x00" in val:
            raise ValueError("字串包含 NUL (\\x00) 字元，禁止用作 SQL 字面值")
        # 單引號加倍跳脫
        return "'" + val.replace("'", "''") + "'"

    raise ValueError(f"不支援的 SQL 字面值型別: {type(val).__name__}")


# ---------------------------------------------------------------------------
# 2. 連線模式偵測
# ---------------------------------------------------------------------------

def _has_pg_host() -> bool:
    """判斷環境中是否存在非空的 ``PGHOST`` 環境變數。"""
    return bool(os.environ.get("PGHOST", "").strip())


def _psycopg2_available() -> bool:
    """判斷 ``psycopg2`` 是否已安裝（不實際匯入，僅檢查可否找到模組規格）。"""
    try:
        return importlib.util.find_spec("psycopg2") is not None
    except (ImportError, ValueError):  # pragma: no cover - 極端環境防禦
        return False


def get_db_mode() -> str:
    """偵測目前應採用的資料庫連線模式。

    回傳值:
        ``"psycopg2"``   : ``PGHOST`` 存在且已安裝 psycopg2（容器內原生連線）
        ``"psql_tcp"``   : ``PGHOST`` 存在且系統上有 ``psql`` 指令
        ``"docker_exec"``: 其餘情況（Windows 本機開發，改用 docker exec）
    """
    if _has_pg_host():
        if _psycopg2_available():
            return "psycopg2"
        if shutil.which("psql"):
            return "psql_tcp"
    return "docker_exec"


# ---------------------------------------------------------------------------
# 3. 共用執行函式
# ---------------------------------------------------------------------------

def _build_psql_args(sql: str, *, tuples_only: bool, unaligned: bool,
                     on_error_stop: bool) -> List[str]:
    """依目前環境組出 psql 的完整命令列參數。

    * 有 ``PGHOST`` -> 直接連線該主機的 TCP（容器內情境）。
    * 無 ``PGHOST`` -> 透過 ``docker exec`` 進入容器內的 psql。
    """
    args: List[str] = []

    if _has_pg_host():
        args += [
            "psql",
            "-h", os.environ["PGHOST"],
            "-p", os.environ.get("PGPORT", "5432"),
            "-U", os.environ.get("PGUSER", DEFAULT_USER),
            "-d", os.environ.get("PGDATABASE", DEFAULT_DB),
        ]
    else:
        args += [
            "docker", "exec", "-i",
            os.environ.get("DB_CONTAINER", DEFAULT_CONTAINER),
            "psql",
            "-U", DEFAULT_USER,
            "-d", DEFAULT_DB,
        ]

    # 忽略使用者層級的 .psqlrc，確保輸出格式可預測
    args.append("--no-psqlrc")

    if tuples_only:
        # 只輸出資料列內容（不含欄位名稱與列數資訊）
        args.append("-t")
    if unaligned:
        # 非對齊輸出，便於直接擷取 JSON
        args.append("-A")
    if on_error_stop:
        # 任一 SQL 失敗即以非零狀態碼結束
        args += ["-v", "ON_ERROR_STOP=1"]

    return args


def run_psql(sql: str, *, timeout: int = 30, tuples_only: bool = True,
             unaligned: bool = True,
             on_error_stop: bool = True) -> "subprocess.CompletedProcess[str]":
    """執行 SQL 並回傳 ``subprocess.CompletedProcess``。

    密碼處理：若環境中存在 ``PGPASSWORD``，psql 會自動由環境變數讀取；
    本函式**不會**把密碼放入命令列參數。

    參數:
        sql: 要執行的 SQL 字串（透過 stdin 傳入，支援多行與多_statement）。
        timeout: 子行程逾時秒數。
        tuples_only: 對應 psql ``-t``。
        unaligned: 對應 psql ``-A``。
        on_error_stop: 對應 psql ``ON_ERROR_STOP=1``。

    回傳:
        ``subprocess.CompletedProcess[str]``（stdout/stderr 均為 str）。

    錯誤:
        subprocess.TimeoutExpired: 逾時。
        FileNotFoundError: 找不到 psql 或 docker 指令。
    """
    args = _build_psql_args(sql, tuples_only=tuples_only,
                            unaligned=unaligned, on_error_stop=on_error_stop)

    # 讓子行程繼承目前環境；PGPASSWORD 即由此傳遞（不進入 argv）
    env = os.environ.copy()

    return subprocess.run(
        args,
        input=sql,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=timeout,
        shell=False,
        env=env,
    )


def _extract_json_slice(stdout: str) -> Optional[str]:
    """從 psql 輸出中擷取第一個 ``{`` 或 ``[`` 起、至最後一個 ``}`` 或 ``]`` 止的片段。"""
    text = stdout or ""
    start = -1
    for ch in ("{", "["):
        idx = text.find(ch)
        if idx != -1 and (start == -1 or idx < start):
            start = idx
    if start == -1:
        return None

    end = -1
    for ch in ("}", "]"):
        idx = text.rfind(ch)
        if idx != -1 and (end == -1 or idx > end):
            end = idx
    if end == -1 or end < start:
        return None

    return text[start:end + 1]


def query_json(sql: str, *, timeout: int = 30) -> Any:
    """執行查詢並將 stdout 中的 JSON 片段解析後回傳。

    參數:
        sql: 查詢語句（建議讓資料庫直接輸出 JSON，例如 ``SELECT json_agg(...)``）。
        timeout: 子行程逾時秒數。

    回傳:
        解析後的 Python 物件（dict / list / 純量）；若輸出不含 JSON 或為空字串，
        回傳 ``None``。

    錯誤:
        RuntimeError: 指令以非零狀態碼結束，或輸出不是合法 JSON。
    """
    proc = run_psql(sql, timeout=timeout, tuples_only=True, unaligned=True,
                    on_error_stop=True)

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(
            f"psql 執行失敗（returncode={proc.returncode}）：\n{stderr[:2000]}"
        )

    slice_text = _extract_json_slice(proc.stdout or "")
    if slice_text is None or not slice_text.strip():
        return None

    try:
        return json.loads(slice_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"無法解析 psql 輸出中的 JSON：{exc}\n片段：{slice_text[:2000]}"
        ) from exc


def exec_sql(sql: str, *, timeout: int = 30) -> str:
    """執行 DDL / DML / 交易類 SQL。

    使用 ``ON_ERROR_STOP=1``，任一語句失敗即整批中止並拋出 ``RuntimeError``。

    參數:
        sql: 要執行的 SQL（可含多個 statement 或 BEGIN/COMMIT 交易區塊）。
        timeout: 子行程逾時秒數。

    回傳:
        psql 的 stdout（字串）。

    錯誤:
        RuntimeError: 指令以非零狀態碼結束（附 stderr 摘要）。
    """
    proc = run_psql(sql, timeout=timeout, tuples_only=True, unaligned=True,
                    on_error_stop=True)

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(
            f"SQL 執行失敗（returncode={proc.returncode}）：\n{stderr[:2000]}"
        )

    return proc.stdout or ""


# ---------------------------------------------------------------------------
# 4. 選用：psycopg2 參數化查詢
# ---------------------------------------------------------------------------

def query_params_psycopg2(sql: str, params: Tuple = (), *,
                          fetch: str = "all") -> Any:
    """以 psycopg2 執行參數化查詢（僅在容器內且已安裝 psycopg2 時可用）。

    參數:
        sql: 含 ``%s`` 佔位符的 SQL 字串。
        params: 對應的參數值序列。
        fetch: ``"all"`` 取回全部資料列（list[tuple]）；``"one"`` 取回第一列
               （tuple 或 None）；``"none"`` 不取回資料。

    回傳:
        依 ``fetch`` 決定型別的結果。

    錯誤:
        RuntimeError: psycopg2 未安裝、``PGHOST`` 未設定、``fetch`` 值不合法，
                      或資料庫回應錯誤。
    """
    if not _has_pg_host():
        raise RuntimeError(
            "query_params_psycopg2 需要環境變數 PGHOST（容器內情境）；"
            "目前未設定，請改用 exec_sql / query_json。"
        )

    if not _psycopg2_available():
        raise RuntimeError(
            "未安裝 psycopg2，無法使用參數化查詢；請改用 exec_sql / query_json。"
        )

    import psycopg2  # type: ignore  # 延遲匯入，缺席時不影響其他功能

    fetch_mode = (fetch or "all").lower()
    if fetch_mode not in ("all", "one", "none"):
        raise RuntimeError(f"不支援的 fetch 模式: {fetch!r}（可用：all / one / none）")

    conn = None
    try:
        conn = psycopg2.connect(
            host=os.environ["PGHOST"],
            port=int(os.environ.get("PGPORT", "5432")),
            user=os.environ.get("PGUSER", DEFAULT_USER),
            dbname=os.environ.get("PGDATABASE", DEFAULT_DB),
            password=os.environ.get("PGPASSWORD") or None,
        )
        cur = conn.cursor()
        try:
            cur.execute(sql, params)
            if fetch_mode == "all":
                return cur.fetchall()
            if fetch_mode == "one":
                return cur.fetchone()
            return None
        finally:
            cur.close()
    except RuntimeError:
        raise
    except Exception as exc:  # psycopg2 的各類例外統一轉為 RuntimeError
        raise RuntimeError(f"psycopg2 查詢失敗：{exc}") from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # pragma: no cover - 關閉失敗不影響主流程
                pass


if __name__ == "__main__":  # pragma: no cover - 手動測試用
    print(f"目前連線模式: {get_db_mode()}")
