# -*- coding: utf-8 -*-
"""docker_scheduler.py 單元測試（純標準函式庫 unittest，不需 DB / Docker）。"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src" / "automation"))

import docker_scheduler as sched  # noqa: E402


class TestHeartbeatMerge(unittest.TestCase):
    def test_manual_result_survives_heartbeat(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            result = dict(last_run_at="2026-12-28T14:30:00Z", last_status="ok",
                          last_duration_sec=12, last_summary={"count": 3})
            sched.write_state(result, path)
            for stamp in (None, "2026-12-28T22:29:00+08:00"):
                sched.write_state(dict(last_run_at=stamp, heartbeat_at="new"), path)
                self.assertEqual(sched.load_state(path), dict(result, heartbeat_at="new"))
            newer = dict(last_run_at="2026-12-28T22:31:00+08:00", last_status="failed")
            sched.write_state(newer, path)
            self.assertEqual(sched.load_state(path), newer)


class TestParseScheduleTime(unittest.TestCase):
    def test_valid_inputs(self) -> None:
        self.assertEqual(sched.parse_schedule_time("22:30"), (22, 30))
        self.assertEqual(sched.parse_schedule_time("00:05"), (0, 5))
        self.assertEqual(sched.parse_schedule_time("23:59"), (23, 59))
        self.assertEqual(sched.parse_schedule_time("09:07"), (9, 7))

    def test_valid_inputs_allow_outer_whitespace(self) -> None:
        self.assertEqual(sched.parse_schedule_time("  22:30  "), (22, 30))

    def test_invalid_inputs(self) -> None:
        for raw in ("24:00", "abc", "9:5", "", "22:60", "-1:00", "22", "22:30:00", "99:99"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    sched.parse_schedule_time(raw)


class TestComputeNextRun(unittest.TestCase):
    def setUp(self) -> None:
        self.now = dt.datetime(2026, 12, 28, 21, 0, 0)

    def test_before_target_time_stays_today(self) -> None:
        nxt = sched.compute_next_run(self.now, 22, 30)
        self.assertEqual(nxt, dt.datetime(2026, 12, 28, 22, 30, 0))

    def test_exact_target_time_is_today(self) -> None:
        exact = dt.datetime(2026, 12, 28, 22, 30, 0)
        nxt = sched.compute_next_run(exact, 22, 30)
        self.assertEqual(nxt, exact)

    def test_after_target_time_rolls_to_tomorrow(self) -> None:
        after = dt.datetime(2026, 12, 28, 23, 0, 0)
        nxt = sched.compute_next_run(after, 22, 30)
        self.assertEqual(nxt, dt.datetime(2026, 12, 29, 22, 30, 0))

    def test_midnight_target(self) -> None:
        nxt = sched.compute_next_run(dt.datetime(2026, 12, 28, 23, 59, 0), 0, 5)
        self.assertEqual(nxt, dt.datetime(2026, 12, 29, 0, 5, 0))


class TestWriteState(unittest.TestCase):
    def test_atomic_write_and_json_round_trip(self) -> None:
        state = {
            "enabled": True,
            "schedule_time": "22:30",
            "timezone": "Asia/Taipei",
            "heartbeat_at": "2026-12-28T12:00:00+08:00",
            "next_run_at": "2026-12-28T22:30:00+08:00",
            "running": False,
            "last_run_at": None,
            "last_status": None,
            "last_duration_sec": None,
            "last_summary": None,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scheduler_state.json"
            written = sched.write_state(state, path)
            self.assertEqual(written, path)
            self.assertTrue(path.exists())

            # 原子寫入：完成後不應留下 .tmp 殘檔
            self.assertFalse((Path(tmp) / "scheduler_state.json.tmp").exists())

            with path.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            self.assertEqual(loaded, state)

            # load_state 能讀回同一份內容
            self.assertEqual(sched.load_state(path), state)

    def test_write_state_creates_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "dir" / "scheduler_state.json"
            sched.write_state({"enabled": False, "next_run_at": None}, path)
            self.assertTrue(path.exists())
            self.assertIsNone(sched.load_state(path)["next_run_at"])

    def test_load_state_missing_file_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(sched.load_state(Path(tmp) / "nope.json"), {})


class TestDisabledScheduler(unittest.TestCase):
    def _state(self, enabled_value: str) -> dict:
        env = {
            "SCHEDULER_ENABLED": enabled_value,
            "SCHEDULER_TIME": "22:30",
        }
        return sched.build_initial_state(env=env, now=dt.datetime(2026, 12, 28, 21, 0, 0))

    def test_enabled_false_disables_and_clears_next_run(self) -> None:
        state = self._state("false")
        self.assertIs(state["enabled"], False)
        self.assertIsNone(state["next_run_at"])

    def test_enabled_false_is_case_insensitive_and_accepts_0_no(self) -> None:
        for value in ("FALSE", "False", "0", "no", "NO"):
            with self.subTest(value=value):
                state = self._state(value)
                self.assertIs(state["enabled"], False)
                self.assertIsNone(state["next_run_at"])

    def test_enabled_true_keeps_next_run(self) -> None:
        state = self._state("true")
        self.assertIs(state["enabled"], True)
        self.assertIsNotNone(state["next_run_at"])
        self.assertEqual(
            dt.datetime.fromisoformat(state["next_run_at"]),
            dt.datetime(2026, 12, 28, 22, 30, 0),
        )


class TestConfigHelpers(unittest.TestCase):
    def test_heartbeat_is_clamped(self) -> None:
        self.assertEqual(sched.heartbeat_seconds({"SCHEDULER_HEARTBEAT_SEC": "5"}), 10)
        self.assertEqual(sched.heartbeat_seconds({"SCHEDULER_HEARTBEAT_SEC": "600"}), 60)
        self.assertEqual(sched.heartbeat_seconds({"SCHEDULER_HEARTBEAT_SEC": "30"}), 30)
        self.assertEqual(sched.heartbeat_seconds({}), 30)
        self.assertEqual(sched.heartbeat_seconds({"SCHEDULER_HEARTBEAT_SEC": "abc"}), 30)

    def test_invalid_schedule_time_env_raises(self) -> None:
        with self.assertRaises(ValueError):
            sched.schedule_time_str({"SCHEDULER_TIME": "24:00"})

    def test_schedule_time_defaults(self) -> None:
        self.assertEqual(sched.schedule_time_str({}), "22:30")
        self.assertEqual(sched.schedule_time_str({"SCHEDULER_TIME": "07:05"}), "07:05")


class TestLocalTimezone(unittest.TestCase):
    def test_local_tz_is_usable(self) -> None:
        tz = sched.local_tz()
        now = dt.datetime.now(tz)
        self.assertIsNotNone(now.tzinfo)
        # Asia/Taipei（無 tzdata 時為固定 +08:00）皆為 UTC+8
        self.assertEqual(now.utcoffset(), dt.timedelta(hours=8))


if __name__ == "__main__":
    unittest.main()
