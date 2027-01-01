import json
import os
import sys
import unittest
from datetime import date
from unittest.mock import MagicMock, Mock, mock_open, patch

from src.automation import fetch_codis_all_parks as sync
from src.automation import run_daily_pipeline as pipeline


FULL = {"code": 200, "metadata": {"count": 31}, "data": [{"dts": [
    {"DataDate": f"2026-12-{day:02d}", "AirTemperature": {"Mean": 20}}
    for day in range(1, 32)
]}]}
EMPTY = {"code": 200, "metadata": {"count": 0}, "data": []}
ERROR = {"code": 404, "message": "Invalid stationtype or datatype."}


class WeatherSyncTests(unittest.TestCase):
    def test_station_types(self):
        for stno, attr, kind in [
            ("72D080", "agr", "agr"), ("C2D790", "agr", "agr"),
            ("C0D550", "auto", "auto_C0"), ("C1D410", "auto", "auto_C1"),
            ("467571", "cwb", "cwb"),
        ]:
            with self.subTest(stno=stno):
                self.assertEqual(sync.station_attribute(stno, ""), attr)
                self.assertEqual(sync.station_type(stno, None), kind)
                self.assertEqual(sync.station_type(stno, attr), kind)
                expected = [kind] + [x for x in ("auto_C0", "auto_C1", "agr", "cwb") if x != kind]
                self.assertEqual(sync.candidate_station_types(stno, None), expected)
        self.assertEqual(sync.station_type("72D080", "auto"), "auto_C0")

    def test_recent_months(self):
        today = date(2027, 1, 1)
        self.assertEqual(sync.recent_months(2, today), ["2026-12", "2027-01"])
        self.assertEqual(sync.recent_months(1, today), ["2027-01"])
        self.assertEqual(sync.recent_months(14, today)[0], "2025-12")
        for count in (0, -1):
            with self.assertRaises(ValueError):
                sync.recent_months(count, today)

    def test_payload(self):
        self.assertTrue(sync.payload_has_records(json.dumps(FULL)))
        for payload in (EMPTY, ERROR, dict(FULL, code=404), dict(FULL, metadata={"count": 0}),
                        dict(FULL, data=[]), dict(FULL, data=[{"dts": []}]), "invalid"):
            self.assertFalse(sync.payload_has_records(payload))

    @patch("time.sleep")
    def test_http_retry_and_fallback(self, sleep):
        requests = Mock(RequestException=OSError)
        post = requests.Session.return_value.post
        post.side_effect = [OSError("offline")] + [
            Mock(status_code=200, text=json.dumps(x)) for x in (ERROR, EMPTY, FULL)
        ]
        with patch.dict(sys.modules, requests=requests), sync.CodisHttpClient() as client:
            raw, _, used = sync.fetch_with_retry(client, "72D080", "2026-12",
                                                ["auto_C0", "auto_C1", "agr"])
            self.assertEqual(json.loads(raw), FULL)
            self.assertEqual(used, "agr")
            self.assertEqual(post.call_args.kwargs["timeout"], 25)
            sleep.assert_called_once_with(1)
            post.side_effect = None
            post.return_value = Mock(status_code=200, text=json.dumps(ERROR))
            self.assertIsNone(sync.fetch_with_retry(client, "72D080", "2026-12", ["agr", "cwb"])[0])
        requests.Session.return_value.close.assert_called_once()

    @patch.object(sync, "save_progress")
    @patch.object(sync, "log")
    @patch.object(sync, "current_taipei_date", return_value=date(2027, 1, 1))
    def test_cache_refresh(self, *_):
        station = dict(stno="72D080", stname="test", parks=[])
        for month, cached, options in [
            ("2026-12", EMPTY, dict(refresh_empty_cache=True)),
            ("2026-12", ERROR, dict(skip_db=False)),
            ("2026-12", FULL, dict(force_refresh=True)),
            ("2027-01", FULL, {}),
        ]:
            progress = dict(stations={}, months={}, summary=dict.fromkeys(
                ("months_fetched", "months_from_cache", "months_skipped_db", "months_failed"), 0))
            db = Mock(available=True)
            db.monthly_counts.return_value = {"72D080": {month: 31}} if cached is FULL else {}
            db.upsert_daily.return_value = True, "ok"
            client = Mock()
            client.fetch_raw.return_value = 200, json.dumps(FULL), "agr"
            path = MagicMock()
            path.stat.return_value.st_size = 100
            path.open = mock_open(read_data=json.dumps(cached))
            with patch.object(sync, "RAW_DIR") as root:
                root.__truediv__.return_value.__truediv__.return_value = path
                result = sync.process_station(station, [month], client, db, progress, False, 0, **options)
            self.assertEqual(result["months_fetched"], 1)
            client.fetch_raw.assert_called_once()

    def test_psql_commands(self):
        env = dict(PGHOST="db", PGPORT="5433", PGUSER="u", PGDATABASE="d", PGPASSWORD="secret")
        cmd = sync.build_psql_command(env)
        self.assertEqual(cmd[:9], ["psql", "-h", "db", "-p", "5433", "-U", "u", "-d", "d"])
        self.assertNotIn("docker", cmd)
        self.assertNotIn("secret", cmd)
        self.assertEqual(sync.build_psql_command({})[:5],
                         ["docker", "exec", "-i", "thesis-recovery-db-1", "psql"])

    @patch.dict(os.environ, PGHOST="db")
    @patch("subprocess.run")
    def test_local_upsert(self, run):
        run.return_value = Mock(returncode=0, stdout="", stderr="")
        db = sync.WeatherDb()
        db.available = True
        db.tables["automation.weather_daily"] = {"schema": "automation"}
        for field in ("pp01", "vars", "var"):
            names = ["stno", "date", field, "value", "fetched_at"]
            db.daily_cols = db.resolve_daily_cols({"cols": [dict(name=n, type="text") for n in names]})
            ok, _ = db.upsert_daily([dict(stno="72D080", date="2026-12-01", vars={"pp01": (1, "ok", "1")})])
            self.assertTrue(ok)
            self.assertIn('"fetched_at" = now()', run.call_args.kwargs["input"])
        self.assertTrue(all(call.args[0][0] == "psql" for call in run.call_args_list))

    @patch("builtins.print")
    @patch.object(pipeline, "_run_risk_scores", return_value=({}, {"step": "risk", "exit": 0}))
    @patch.object(pipeline, "run_step")
    def test_pipeline(self, step, *_):
        self.assertIn("fetch_codis_weather", pipeline.FETCH_STEPS)
        step.side_effect = lambda label, cmd: {"step": label, "exit": int(label == "fetch_codis_weather")}
        with patch.object(sys, "argv", ["pipeline", "--dry-run"]):
            pipeline.main()
        calls = step.call_args_list
        labels = [c.args[0] for c in calls]
        i = labels.index("fetch_codis_weather")
        self.assertEqual(labels[i-1:i+2], ["fetch_nstc_water_usage", "fetch_codis_weather", "score_matrix_5x5"])
        self.assertEqual(calls[i].args[1], [
            sys.executable, str(pipeline.HERE / "fetch_codis_all_parks.py"),
            "--recent-months", "2", "--transport", "http", "--delay", "0.2", "--dry-run",
        ])
