"""離線測試，所有外部抓取、快照與資料庫呼叫皆由 mock 取代。"""
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src/dashboard"), str(ROOT / "src/automation")]

import admin_server as admin
import docker_scheduler as scheduler
import fetch_bao2_wra as wra


class AutomationTests(unittest.TestCase):
    def test_summary(self):
        obj = dict(job="run_daily_pipeline", status="success", started_at="a", finished_at="b",
                   risk=dict(latest_score_date="2026-12-28"),
                   steps=[dict(step="fetch", exit=0, duration_sec=3)])
        for indent in (None, 2):
            payload = dict(obj, steps=[dict(obj["steps"][0], stdout_tail="{}" * 500)])
            raw = '{"job":"old"}\ninfo\n' + json.dumps(payload, indent=indent) + "\nend {broken}"
            self.assertEqual(scheduler._extract_summary(raw), obj)
        self.assertIsNone(scheduler._extract_summary("bad {"))

    def setUp(self):
        self.rows = [dict(StationNo=int(k), Time="2026-12-28T12:00:00", PercentageOfStorage=v,
                          AccumulatedRainfall=0, WaterLevelElevation=23)
                     for k, v in zip(wra.STATIONS, [None, -1, 101, 0, 100, 80, "NaN", "12.5"])]

    def test_key_reservoirs(self):
        rows = self.rows + [dict(self.rows[0], Time="2026-12-26"), dict(self.rows[0], StationNo=999)]
        records = wra.parse_key_reservoirs(rows, "daily")
        self.assertEqual([r["reservoir_id"] for r in records], [23, 22, 49, 106, 30, 39, 56, 12])
        self.assertEqual([r["qc_flag"] for r in records],
                         ["missing", "negative", "over_100", "zero_check", "ok", "ok", "missing", "ok"])
        self.assertEqual(records[0]["obs_date"], "2026-12-28")
        self.assertEqual(records[0]["basin_rainfall_mm"], 0)
        self.assertEqual(records[0]["water_level_m"], 23)
        self.assertIsNone(wra.parse_bao2(rows[1]))

    def test_daily_and_fallback(self):
        for fallback in (False, True):
            responses = ([({}, 200)] if fallback else []) + [({"Data": self.rows}, 200)]
            with patch.object(wra, "http_get_json", side_effect=responses) as get, \
                    patch.object(wra, "save_raw_copy", return_value=None), \
                    patch.object(wra, "run_psql") as sql, patch("sys.stdout", io.StringIO()):
                self.assertEqual(wra.main([]), 0)
            self.assertEqual(get.call_count, 1 + fallback)
            daily, keys, audit = [call.args[0] for call in sql.call_args_list]
            self.assertIn("automation.bao2_reservoir_daily", daily)
            self.assertIn("automation.wra_reservoir_official_backfill", keys)
            self.assertIn("ON CONFLICT (obs_date, station_no)", keys)
            self.assertIn("daily_auto_sync", keys)
            self.assertIn("RealTime" if fallback else "Daily", keys)
            self.assertIn('"key_reservoirs_upserted": 8', audit)
            self.assertIn('"30503": "2026-12-28"', audit)
            self.assertNotIn("public.", daily + keys + audit)


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.run = dict(run_id=7, job_name="run_daily_pipeline", status="success", rows_upserted=30,
                        started_at="2026-12-28T13:00:00Z", finished_at="2026-12-28T13:00:00Z",
                        details=dict(started_at="2026-12-28T12:00:00Z", finished_at="2026-12-28T12:00:04Z",
                                     risk=dict(latest_score_date="2026-12-28"), password="private123",
                                     steps=[dict(step="fetch", exit=0, duration_sec=3,
                                                 stdout_tail="hello\nPGPASSWORD=private456",
                                                 stderr_tail="warning")]))
        manager = patch.object(admin.JOB_MANAGER, "list_jobs", return_value=[
            dict(job_id="local", started_at="2026-12-28T19:00:00+08:00")])
        manager.start()
        self.addCleanup(manager.stop)
        db = patch.object(admin, "_psql", return_value=(True, "BEGIN\nSET\n" + json.dumps([self.run]) + "\nCOMMIT"))
        self.sql = db.start()
        self.addCleanup(db.stop)

    def route(self, url, role="admin"):
        h = admin.AdminHandler.__new__(admin.AdminHandler)
        h.path = url
        h._session = {"user": {"role": role}}
        h._send_json = Mock()
        h._route_get(url.split("?")[0])
        return h._send_json.call_args.args

    def test_sources_and_sort(self):
        for source, expected in [("manual", ["manual"]), ("scheduler", ["scheduler"]),
                                 ("all", ["scheduler", "manual"])]:
            status, body = self.route("/api/jobs?source=" + source)
            self.assertEqual(status, 200)
            self.assertEqual([j["source"] for j in body["jobs"]], expected)
        job = body["jobs"][0]
        self.assertEqual(job["duration_sec"], 4)
        self.assertEqual(job["status"], "succeeded")
        self.assertIn("1/1 步驟正常｜最新基準日 2026-12-28｜更新 30 筆風險分", job["summary"])

    def test_db_down(self):
        self.sql.return_value = False, "unavailable"
        self.assertEqual(self.route("/api/jobs")[1]["jobs"][0]["source"], "manual")
        self.assertEqual(self.route("/api/jobs?source=scheduler")[1]["jobs"], [])

    def test_detail(self):
        status, body = self.route("/api/jobs/crawl_run_7")
        self.assertEqual(status, 200)
        self.assertIn("WHERE run_id = 7", self.sql.call_args.args[0])
        log = "\n".join(body["job"]["log_tail"])
        for value in ("hello", "warning", "fetch", "3 秒", '"risk"', "stdout_tail", "stderr_tail"):
            self.assertIn(value, log)
        self.assertNotIn("private", log)
        self.sql.return_value = True, "[]"
        self.assertEqual(self.route("/api/jobs/crawl_run_99")[0], 404)

    def test_permissions(self):
        for url in ("/api/admin/db/tables", "/api/admin/db/table?name=public.reservoirs"):
            self.assertEqual(self.route(url, "viewer")[0], 403)
        self.sql.assert_not_called()

    def test_whitelist(self):
        self.assertEqual(len(admin.DB_BROWSER_TABLES), 16)
        for name in ("auth.users", "auth.sessions", "pg_catalog.pg_authid",
                     "public.reservoirs; DROP TABLE x", "public.reservoirs' OR true --"):
            self.assertEqual(self.route("/api/admin/db/table?name=" + quote(name))[0], 400)
        self.sql.assert_not_called()

    def test_table_query(self):
        self.sql.side_effect = [(True, '["reservoir_id","name"]'), (True, '{"total":101,"rows":[]}')]
        status, body = self.route("/api/admin/db/table?name=public.reservoirs&page=2&page_size=200"
                                  "&order_col=DROP&order_dir=DROP&q=" + quote("';DROP TABLE --"))
        self.assertEqual(status, 200)
        self.assertEqual(body["total_pages"], 2)
        self.assertEqual(body["order_col"], "reservoir_id")
        sql = self.sql.call_args.args[0]
        for value in ("BEGIN READ ONLY", "statement_timeout", "LIMIT 100 OFFSET 100", "4000", "strpos"):
            self.assertIn(value, sql)
        self.assertNotIn("DROP", sql)

    def test_catalog(self):
        stats = [dict(name=n, row_count=3, latest_date=None) for n in admin.DB_BROWSER_TABLES]
        self.sql.return_value = True, json.dumps(stats)
        status, body = self.route("/api/admin/db/tables")
        self.assertEqual(status, 200)
        tables = {t["name"]: t for t in body["tables"]}
        self.assertEqual(tables["automation.news_bulletins"]["date_col"], "published_at")
        self.assertEqual(tables["automation.bao2_reservoir_weekly_ref"]["date_col"], "obs_date")
        self.assertEqual(tables["recovery.stations"]["default_order_col"], "stno")
        self.assertEqual(tables["public.reservoirs"]["row_count"], 3)
        self.assertIn("max(published_at)", self.sql.call_args.args[0])

    def test_fetch_summaries_and_fallback_times(self):
        details = dict(key_reservoirs_upserted=8, storage_rate=0, obs_date="2026-12-28")
        for action, expected in [("fetch_bao2_wra", "8 座水庫／寶二 2026-12-28 蓄水率 0.00%"),
                                 ("fetch_news_bulletins", "水情與氣象新聞更新 30 筆"),
                                 ("fetch_noaa_oni", "NOAA ONI 更新 30 筆")]:
            job = admin._crawl_job(dict(self.run, job_name=action, status="partial", details=details))
            self.assertEqual(job["summary"], expected)
            self.assertEqual(job["status"], "partial")
            self.assertEqual(job["duration_sec"], 0)

    def test_head(self):
        for path in ("/api/health", "/favicon.ico"):
            h = admin.AdminHandler.__new__(admin.AdminHandler)
            h.path, h.command, h.request_version = path, "HEAD", "HTTP/1.1"
            h.headers, h.wfile = {"Host": "localhost"}, io.BytesIO()
            h.log_request = Mock()
            h._load_session = Mock(return_value=None)
            h.do_HEAD()
            headers, body = h.wfile.getvalue().split(b"\r\n\r\n")
            self.assertIn(b"200 OK", headers)
            self.assertEqual(body, b"")
            for name in (b"X-Content-Type-Options", b"X-Frame-Options", b"Referrer-Policy", b"X-Robots-Tag"):
                self.assertEqual(headers.count(name), 1)

    def test_read_json_multiline_json_agg(self):
        self.sql.return_value = (
            True,
            'BEGIN\nSET\n[{"name": "automation.crawl_runs", "row_count": 48}, \n'
            ' {"name": "risk.daily_scores", "row_count": 32}]\nCOMMIT',
        )
        rows = admin._read_json("SELECT json_agg(t) FROM fake t")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["row_count"], 32)

    def test_frontend_db_browser_and_job_filter_contract(self):
        src = (Path(__file__).resolve().parents[2] / "src/dashboard/build_map_prototype.py").read_text(encoding="utf-8")
        for marker in ('data-view="admin-db"', "/api/admin/db/tables", "/api/admin/db/table",
                       "job-source-filters", "data-job-source=\"scheduler\"", "db-cell-modal"):
            self.assertIn(marker, src)
