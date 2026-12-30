# -*- coding: utf-8 -*-
"""
容器內每日管線排程守護程序（純 Python 標準函式庫，零額外 pip 相依）。

功能：
  - 以 Asia/Taipei 時區，每天於 SCHEDULER_TIME（預設 22:30）觸發 run_daily_pipeline.py 一次
  - 心跳（heartbeat）寫入 data/automation/scheduler_state.json，方便外部監控
  - 檔案鎖避免重疊執行（POSIX: fcntl.flock；Windows: best-effort 獨佔開啟）
  - 支援 --run-now（立即執行一次）與 --once-dry-run（只計算下次執行時間並寫狀態）

環境變數：
  SCHEDULER_ENABLED        （預設 true；false/0/no → 閒置心跳模式，永不觸發管線）
  SCHEDULER_TIME           （預設 22:30，嚴格 HH:MM 24 小時格式）
  SCHEDULER_RUN_ON_START   （預設 false；true → 啟動時立即執行一次）
  SCHEDULER_HEARTBEAT_SEC  （預設 30，限制在 10–60 秒）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
DATA_DIR = REPO_ROOT / "data" / "automation"
STATE_FILE = DATA_DIR / "scheduler_state.json"
LOG_FILE = DATA_DIR / "scheduler.log"
LOCK_FILE = DATA_DIR / "scheduler.lock"
PIPELINE_SCRIPT = HERE / "run_daily_pipeline.py"

TZ_NAME = "Asia/Taipei"
DEFAULT_SCHEDULE_TIME = "22:30"
DEFAULT_HEARTBEAT_SEC = 30
MIN_HEARTBEAT_SEC = 10
MAX_HEARTBEAT_SEC = 60
LOG_MAX_BYTES = 2 * 1024 * 1024
PIPELINE_TIMEOUT_SEC = 3600

TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
FALSE_VALUES = {"false", "0", "no"}


# ---------------------------------------------------------------------------
# 時區
# ---------------------------------------------------------------------------
def local_tz():
    """回傳 Asia/Taipei 時區；若系統缺少 tzdata 則退回固定 +08:00。"""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(TZ_NAME)
    except Exception:  # noqa: BLE001 - tzdata 缺失時退回固定偏移
        return dt.timezone(dt.timedelta(hours=8))


def now_local() -> dt.datetime:
    return dt.datetime.now(local_tz())


# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------
def parse_schedule_time(raw: str) -> tuple[int, int]:
    """嚴格解析 'HH:MM'（24 小時制）；無效輸入丟出 ValueError。"""
    if raw is None:
        raise ValueError("schedule time is None")
    text = str(raw).strip()
    m = TIME_RE.match(text)
    if not m:
        raise ValueError(f"invalid schedule time {text!r} (expected HH:MM 24-hour, e.g. 22:30)")
    return int(m.group(1)), int(m.group(2))


def env_flag(env: dict, key: str, default: str) -> bool:
    raw = (env.get(key, default) or default).strip().lower()
    return raw not in FALSE_VALUES


def heartbeat_seconds(env: dict) -> int:
    raw = (env.get("SCHEDULER_HEARTBEAT_SEC") or str(DEFAULT_HEARTBEAT_SEC)).strip()
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        value = DEFAULT_HEARTBEAT_SEC
    return max(MIN_HEARTBEAT_SEC, min(MAX_HEARTBEAT_SEC, value))


def schedule_time_str(env: dict) -> str:
    raw = (env.get("SCHEDULER_TIME") or DEFAULT_SCHEDULE_TIME).strip()
    hour, minute = parse_schedule_time(raw)
    return f"{hour:02d}:{minute:02d}"


def compute_next_run(now: dt.datetime, hour: int, minute: int) -> dt.datetime:
    """回傳下一次執行時間（>= now 的最近一次排定時間）。"""
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now <= target:
        return target
    return target + dt.timedelta(days=1)


# ---------------------------------------------------------------------------
# 狀態檔
# ---------------------------------------------------------------------------
def build_initial_state(env: dict | None = None, now: dt.datetime | None = None) -> dict:
    env = os.environ if env is None else env
    now = now_local() if now is None else now
    enabled = env_flag(env, "SCHEDULER_ENABLED", "true")
    time_str = schedule_time_str(env)
    hour, minute = parse_schedule_time(time_str)
    next_run = compute_next_run(now, hour, minute) if enabled else None
    return {
        "enabled": enabled,
        "schedule_time": time_str,
        "timezone": TZ_NAME,
        "heartbeat_at": now.isoformat(),
        "next_run_at": next_run.isoformat() if next_run is not None else None,
        "running": False,
        "last_run_at": None,
        "last_status": None,
        "last_duration_sec": None,
        "last_summary": None,
    }


def load_state(path: Path | None = None) -> dict:
    target = Path(path) if path is not None else STATE_FILE
    try:
        if not target.exists():
            return {}
        with target.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _last_run_utc(state: dict) -> dt.datetime:
    try:
        value = dt.datetime.fromisoformat(str(state.get("last_run_at")).replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def write_state(state: dict, path: Path | None = None) -> Path:
    """原子寫入狀態檔：先寫 .tmp，再 os.replace 覆蓋。"""
    target = Path(path) if path is not None else STATE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    # A separate --run-now process may have finished since the last heartbeat.
    disk = load_state(target)
    if _last_run_utc(disk) > _last_run_utc(state):
        for key in ("last_run_at", "last_status", "last_duration_sec", "last_summary"):
            state[key] = disk.get(key)
    tmp = target.parent / (target.name + f".{os.getpid()}.tmp")
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True, default=str)
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    os.replace(tmp, target)
    return target


# ---------------------------------------------------------------------------
# 日誌
# ---------------------------------------------------------------------------
def log(message: str, path: Path | None = None) -> None:
    """同時輸出到 stdout（docker logs 友善）與檔案（2MB 上限輪替）。"""
    target = Path(path) if path is not None else LOG_FILE
    stamp = now_local().isoformat(timespec="seconds")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.stat().st_size > LOG_MAX_BYTES:
            rotated = target.parent / (target.name + ".1")
            try:
                os.replace(target, rotated)
            except OSError:
                pass
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 檔案鎖
# ---------------------------------------------------------------------------
class SchedulerLock:
    """非重疊執行鎖：POSIX 用 fcntl.flock，Windows 用 best-effort 獨佔開啟。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else LOCK_FILE
        self._fh = None

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a+b")
        except OSError:
            self._fh = None
            return False

        if os.name == "nt":
            try:
                import msvcrt

                self._fh.seek(0)
                if self._fh.read(1) == b"":
                    self._fh.write(b"0")
                    self._fh.flush()
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except Exception:  # noqa: BLE001 - 視為鎖取得失敗
                self._close()
                return False

        try:
            import fcntl

            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except Exception:  # noqa: BLE001
            self._close()
            return False

    def release(self) -> None:
        if self._fh is None:
            return
        if os.name != "nt":
            try:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001
                pass
        self._close()

    def _close(self) -> None:
        try:
            if self._fh is not None:
                self._fh.close()
        except OSError:
            pass
        self._fh = None

    def __enter__(self) -> "SchedulerLock":
        self.acquired = self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


# ---------------------------------------------------------------------------
# 管線執行
# ---------------------------------------------------------------------------
def _extract_summary(stdout: str) -> dict | None:
    """依結尾位置選出最後一個完整物件，避免把內嵌步驟當成摘要。"""
    decoder = json.JSONDecoder()
    end = -1
    last = None
    for match in reversed(list(re.finditer(r"{", stdout or ""))):
        try:
            obj, stop = decoder.raw_decode(stdout, match.start())
        except (ValueError, RecursionError):
            continue
        if stop > end:
            last, end = obj, stop
            if stop > stdout.rfind("}"):
                break
    if last is None:
        return None
    result = {k: last[k] for k in ("job", "status", "started_at", "finished_at") if k in last}
    risk = last.get("risk")
    if isinstance(risk, dict):
        result["risk"] = {"latest_score_date": risk.get("latest_score_date")}
    if isinstance(last.get("steps"), list):
        keys = ("step", "name", "status", "exit", "duration_sec")
        result["steps"] = [{k: step[k] for k in keys if k in step}
                           for step in last["steps"] if isinstance(step, dict)]
    return result


def run_pipeline(
    timeout: int = PIPELINE_TIMEOUT_SEC,
    log_path: Path | None = None,
) -> dict:
    """執行 run_daily_pipeline.py 一次，回傳結構化結果。"""
    cmd = [sys.executable, str(PIPELINE_SCRIPT)]
    started = dt.datetime.now(dt.timezone.utc)
    log(f"scheduler: 執行管線 {' '.join(cmd)}", log_path)
    stdout = ""
    stderr = ""
    try:
        proc = subprocess.run(
            cmd,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        exit_code = proc.returncode
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or "" if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr or "" if isinstance(exc.stderr, str) else ""
        exit_code = 124
    except Exception as exc:  # noqa: BLE001
        stderr = f"{type(exc).__name__}: {exc}"
        exit_code = 1

    duration = round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 2)
    summary = _extract_summary(stdout)
    status = "success" if exit_code == 0 else "failed"
    log(f"scheduler: 管線結束 exit={exit_code} duration={duration}s status={status}", log_path)
    return {
        "exit": exit_code,
        "status": status,
        "duration_sec": duration,
        "summary": summary,
        "stdout_tail": stdout[-2000:],
        "stderr_tail": stderr[-2000:],
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def _install_signal_handlers(stop_flag: dict) -> None:
    def _handler(signum, _frame):  # noqa: ANN001
        stop_flag["stop"] = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError, AttributeError):
            pass


def _run_now(env: dict, state_path: Path, log_path: Path) -> int:
    existing = load_state(state_path)
    now = now_local()
    state = build_initial_state(env=env, now=now)
    # 保留既有 next_run_at，不因單次手動執行而被覆寫
    if existing.get("next_run_at"):
        state["next_run_at"] = existing["next_run_at"]
    state["running"] = True
    write_state(state, state_path)

    result = run_pipeline(log_path=log_path)

    state["running"] = False
    state["last_run_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    state["last_status"] = result["status"]
    state["last_duration_sec"] = result["duration_sec"]
    state["last_summary"] = result.get("summary")
    state["heartbeat_at"] = now_local().isoformat()
    write_state(state, state_path)
    print(json.dumps(state, ensure_ascii=False, indent=2), flush=True)
    return 0 if result["exit"] == 0 else 1


def _once_dry_run(env: dict, state_path: Path, log_path: Path) -> int:
    existing = load_state(state_path)
    state = build_initial_state(env=env, now=now_local())
    if existing.get("next_run_at"):
        state["next_run_at"] = existing["next_run_at"]
    write_state(state, state_path)
    log(
        f"scheduler: --once-dry-run next_run_at={state['next_run_at']} enabled={state['enabled']}",
        log_path,
    )
    print(json.dumps(state, ensure_ascii=False, indent=2), flush=True)
    return 0


def _daemon(env: dict, state_path: Path, log_path: Path, lock_path: Path) -> int:
    lock = SchedulerLock(lock_path)
    if not lock.acquire():
        log("scheduler: 已有排程程序在執行（鎖取得失敗），結束本次啟動。", log_path)
        return 1
    try:
        stop_flag = {"stop": False}
        _install_signal_handlers(stop_flag)

        now = now_local()
        state = build_initial_state(env=env, now=now)
        existing = load_state(state_path)
        if existing.get("next_run_at"):
            state["next_run_at"] = existing["next_run_at"]
        write_state(state, state_path)

        time_str = state["schedule_time"]
        hour, minute = parse_schedule_time(time_str)
        hb_sec = heartbeat_seconds(env)
        run_on_start = env_flag(env, "SCHEDULER_RUN_ON_START", "false")

        next_run = (
            dt.datetime.fromisoformat(state["next_run_at"])
            if state.get("next_run_at")
            else compute_next_run(now, hour, minute)
        )
        state["next_run_at"] = next_run.isoformat()
        write_state(state, state_path)

        log(
            f"scheduler: 啟動 enabled={state['enabled']} schedule={time_str} {TZ_NAME} "
            f"heartbeat={hb_sec}s next_run_at={state['next_run_at']}",
            log_path,
        )

        if state["enabled"] and run_on_start:
            log("scheduler: SCHEDULER_RUN_ON_START=true，立即執行一次管線。", log_path)
            result = run_pipeline(log_path=log_path)
            state["running"] = False
            state["last_run_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            state["last_status"] = result["status"]
            state["last_duration_sec"] = result["duration_sec"]
            state["last_summary"] = result.get("summary")
            next_run = compute_next_run(now_local() + dt.timedelta(seconds=1), hour, minute)
            state["next_run_at"] = next_run.isoformat()
            write_state(state, state_path)

        last_heartbeat = time.monotonic()
        while not stop_flag["stop"]:
            now = now_local()

            if time.monotonic() - last_heartbeat >= hb_sec:
                state["heartbeat_at"] = now.isoformat()
                write_state(state, state_path)
                last_heartbeat = time.monotonic()

            if state["enabled"] and next_run is not None and now >= next_run:
                state["running"] = True
                state["heartbeat_at"] = now.isoformat()
                write_state(state, state_path)
                log(f"scheduler: 到達排定時間 {next_run.isoformat()}，開始執行管線。", log_path)
                result = run_pipeline(log_path=log_path)
                state["running"] = False
                state["last_run_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
                state["last_status"] = result["status"]
                state["last_duration_sec"] = result["duration_sec"]
                state["last_summary"] = result.get("summary")
                next_run = compute_next_run(now_local() + dt.timedelta(seconds=1), hour, minute)
                state["next_run_at"] = next_run.isoformat()
                state["heartbeat_at"] = now_local().isoformat()
                write_state(state, state_path)
                log(f"scheduler: 下次執行時間 {next_run.isoformat()}", log_path)

            time.sleep(1)

        state["running"] = False
        state["heartbeat_at"] = now_local().isoformat()
        write_state(state, state_path)
        log("scheduler: 收到結束訊號，正常關閉。", log_path)
        return 0
    finally:
        lock.release()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run-now", action="store_true", help="立即執行一次 run_daily_pipeline.py 後結束")
    ap.add_argument("--once-dry-run", action="store_true", help="只計算下次執行時間並寫入狀態，不執行管線")
    args = ap.parse_args(argv)

    env = os.environ
    try:
        schedule_time_str(env)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), flush=True)
        return 2

    if args.once_dry_run:
        return _once_dry_run(env, STATE_FILE, LOG_FILE)
    if args.run_now:
        return _run_now(env, STATE_FILE, LOG_FILE)
    return _daemon(env, STATE_FILE, LOG_FILE, LOCK_FILE)


if __name__ == "__main__":
    raise SystemExit(main())
