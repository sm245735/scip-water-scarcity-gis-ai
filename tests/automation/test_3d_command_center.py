"""Regression tests for the offline 3D dashboard."""
import json
import re
import threading
import unittest
from datetime import date, timedelta
from decimal import Decimal
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.dashboard import admin_server as admin
from src.dashboard import build_3d_command_center as builder

ROOT = Path(__file__).resolve().parents[2]


class DeploymentTests(unittest.TestCase):
    def test_assets(self):
        compose = (ROOT / "compose.web.yaml").read_text(encoding="utf8")
        self.assertIn("./data/dashboard/vendor/3d-libs:/usr/share/nginx/html/3d-libs:ro", compose)
        conf = (ROOT / "docker/nginx.conf").read_text(encoding="utf8")
        self.assertRegex(conf, r"gzip_types [^;]*application/wasm")
        headers = re.findall(r"^    (add_header .* always;)$", conf, re.M)
        self.assertEqual(len(headers), 6)
        for location, cache in [("= /3d-libs/test-offline.html", "no-cache"),
                                ("^~ /3d-libs/", "public, max-age=31536000, immutable")]:
            block = conf.split("location " + location + " {")[1].split("\n    }")[0]
            self.assertIn(f'add_header Cache-Control "{cache}" always;', block)
            for header in headers:
                self.assertIn(header, block)
        self.assertIn("application/javascript js mjs;", block)
        self.assertIn("application/wasm wasm;", block)


class RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), admin.AdminHandler)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def get(self, path, role=None, must_change_password=False):
        session = {"user": {"role": role, "must_change_password": must_change_password}} if role else None
        with patch.object(admin, "AUTH_REQUIRED", True), \
                patch.object(admin.AdminHandler, "_load_session", return_value=session), \
                patch.object(admin.AdminHandler, "log_message"):
            conn = HTTPConnection(*self.server.server_address, timeout=5)
            try:
                conn.request("GET", path)
                res = conn.getresponse()
                return res.status, res.headers, res.read()
            finally:
                conn.close()

    @patch.object(admin.db_bridge, "query_params_psycopg2")
    def test_station_weather_validation(self, query):
        path = "/api/station-weather"
        self.assertEqual(self.get(path)[0], 401)
        with patch.object(admin.auth_service, "can_access", return_value=False):
            status, _, body = self.get(path, "user")
            self.assertEqual(status, 403)
            self.assertEqual(json.loads(body)["required_permission"], "view_dashboard")
        for suffix in ("", "?stno=", "?stno=ABC", "?stno=ABCDEFGHIJK",
                       "?stno=AB-CD", "?stno=ABCD%27+OR+1%3D1--",
                       "?stno=ABCD&date=", "?stno=ABCD&date=20210228",
                       "?stno=ABCD&date=2021-02-30"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.get(path + suffix, "user")[0], 400)
        query.assert_not_called()

    @patch.object(admin.db_bridge, "query_params_psycopg2")
    def test_station_weather_daily(self, query):
        day = date(2021, 5, 29)
        stats = (5, day - timedelta(days=13), day, day)
        query.side_effect = [
            [("stno",), ("obs_date",), ("pp01",)],
            [stats + (day, Decimal("1.25"), Decimal("25.6"), float("nan"),
                      80, float("inf"), 999, 0)] +
            [stats + (day - timedelta(days=n), rain, None, None, None, None, None, 1)
             for n, rain in [(0, 99), (2, None), (6, 0), (7, 3), (13, 4)]],
        ]
        status, _, body = self.get("/api/station-weather?stno=+c0d790+&date=2021-05-29", "user")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), dict(
            ok=True, has_data=True, stno="C0D790", station_name=None, requested_date=str(day),
            obs_date=str(day), pp01=1.25, tx01=25.6, tx02=None, rh01=80, wd01=None,
            ps01=999, source="automation", rain_7d=1.3, rain_14d=8.3,
            rain_7d_days=2, rain_14d_days=4, total_rows=5, min_date="2021-05-16",
            max_date=str(day), is_exact_date=True, message="",
        ))
        sql, params = query.call_args.args
        self.assertIn("UNION ALL", sql)
        self.assertIn("ORDER BY o.priority", sql)
        self.assertEqual(params, ("C0D790", "C0D790", str(day)))
        for value in params:
            self.assertNotIn(value, sql)

    @patch.object(admin.db_bridge, "query_params_psycopg2")
    def test_station_weather_empty(self, query):
        query.side_effect = [[], [(0,) + (None,) * 11]]
        status, _, body = self.get("/api/station-weather?stno=C2D790", "user")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertFalse(data["has_data"])
        self.assertEqual(data["total_rows"], 0)
        self.assertIsNone(data["min_date"])
        self.assertIsNone(data["max_date"])
        self.assertNotIn("recovery.weather_daily", query.call_args.args[0])

    @patch.object(admin.db_bridge, "query_params_psycopg2")
    def test_station_weather_latest_and_missing_day(self, query):
        day = date(2012, 1, 1)
        path = "/api/station-weather?stno=ABCD"
        for suffix, anchor in [("", day), ("&date=2012-01-02", day + timedelta(days=1))]:
            query.side_effect = [[("stno",), ("obs_date",)],
                                 [(1, day, day, anchor, day) + (None,) * 6 + (1,)]]
            status, _, body = self.get(path + suffix, "user")
            data = json.loads(body)
            self.assertEqual(status, 200)
            self.assertEqual(data["has_data"], not suffix)
            self.assertEqual(data["obs_date"], None if suffix else str(day))
            self.assertEqual(data["source"], None if suffix else "recovery")
            self.assertEqual(data["total_rows"], 1)
            self.assertIsNone(data["rain_7d"])
            self.assertIsNone(data["rain_14d"])
            self.assertEqual(data["rain_14d_days"], 0)

    def test_history_auth(self):
        path = "/api/3d-history?date=2021-05-29"
        with patch.object(admin, "query_3d_history") as query:
            self.assertEqual(self.get(path)[0], 401)
            self.assertEqual(self.get(path, "user", must_change_password=True)[0], 403)
            query.assert_not_called()

    def test_history_invalid_dates(self):
        with patch.object(admin.db_bridge, "query_json") as query:
            for suffix in ("", "?date=not-a-date", "?date=2021-02-29", "?date=20210529"):
                with self.subTest(suffix=suffix):
                    status, _, body = self.get("/api/3d-history" + suffix, "user")
                    self.assertEqual(status, 400)
                    self.assertEqual(json.loads(body), {"ok": False, "message": "請提供有效日期（YYYY-MM-DD）"})
            query.assert_not_called()

    def test_history_backtest(self):
        def open_csv(path, **kwargs):
            if path.name != "hsinchu.csv":
                raise FileNotFoundError
            return StringIO("date,actual,pred_lstm_h14,pred_ridge_h14,prob_lt30_h14,warnings\n"
                            "2021-05-29,2.74,11,9.99,89.93,\n")

        admin._history_csv.cache_clear()
        self.addCleanup(admin._history_csv.cache_clear)
        with patch.object(Path, "open", open_csv), patch.object(admin.db_bridge, "query_json", side_effect=OSError):
            for role in ("user", "admin"):
                with self.subTest(role=role):
                    status, _, body = self.get("/api/3d-history?date=2021-05-29", role)
                    self.assertEqual(status, 200)
                    data = json.loads(body)
                    self.assertEqual(data["reservoirs"], {})
                    self.assertTrue(data["has_any_prediction"])
                    park = data["parks"]["hsinchu"]
                    self.assertEqual(park["pred_source"], "backtest_2021")
                    self.assertEqual(park["actual_storage_pct"], 2.74)
                    self.assertAlmostEqual(park["pred_ridge_h14_pct"], 9.99)
                    self.assertAlmostEqual(park["prob_lt30_h14_pct"], 89.93)
                    self.assertEqual(park["abs_err_h14_pp"], 7.25)
                    self.assertEqual(park["origin_date_h14"], "2021-05-15")

    def test_history_fallbacks(self):
        day = "2024-01-15"
        official = [{"reservoir_id": i, "obs_date": "2024-01-14", "is_exact_date": False,
                     "storage_rate_pct": 20} for i in (23, 22)]
        daily = [dict(official[0], obs_date=day, is_exact_date=True), dict(official[1], storage_rate_pct=30)]
        scores = [{"park_id": "central", "score_date": "2024-01-10", "is_exact_date": False}]

        def lookup(path, column):
            if path.parent.name != "hsinchu":
                return {}
            return {day: [{"model": name, "horizon": horizon, "pred": value}
                          for name, horizon, value in (("lstm", "14", "3"), ("ridge", "14", "0"),
                                                       ("persistence", "7", "1"))]}

        with patch.object(admin, "_history_csv", side_effect=lookup), \
                patch.object(admin.db_bridge, "query_json", side_effect=[official, daily, scores]):
            data = admin.query_3d_history(day)
        self.assertTrue(data["reservoirs"]["23"]["is_exact_date"])
        self.assertEqual(data["reservoirs"]["22"]["storage_rate_pct"], 20)
        self.assertIsNone(data["parks"]["central"]["pred_source"])
        self.assertEqual(data["parks"]["central"]["matrix_5x5"], scores[0])
        park = data["parks"]["hsinchu"]
        self.assertEqual(park["pred_h14_model"], "ridge")
        self.assertEqual(park["models_h14"], {"ridge": 0, "lstm": 3})
        self.assertEqual(park["models_h7"], {"persistence": 1})

    def test_page(self):
        status, headers, _ = self.get("/3d")
        self.assertEqual((status, headers["Location"]), (302, "/login"))
        with TemporaryDirectory() as tmp:
            page = Path(tmp) / "page.html"
            with patch.object(admin, "COMMAND_CENTER_3D_HTML", page):
                self.assertEqual(self.get("/3d", "user")[0], 503)
                page.write_bytes(b"<h1>3D</h1>")
                for role in ("admin", "user"):
                    status, _, body = self.get("/3d", role)
                    self.assertEqual((status, body), (200, page.read_bytes()))

    def test_public_assets(self):
        status, headers, _ = self.get("/3d-libs/three/three.module.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/javascript; charset=utf-8")
        self.assertEqual(self.get("/3d-libs/test-offline.html")[0], 200)
        for name in ("../../.env.web", "%2e%2e/%2e%2e/.env.web", "three/", "%00", "..%5Cfile"):
            self.assertIn(self.get("/3d-libs/" + name)[0], (403, 404))


class BuilderTests(unittest.TestCase):
    def test_load_v5(self):
        summary = {"parks": {"hsinchu": {"d7": {"base_models": {}}}}}
        path = ROOT / "data/research/v5_watershed_only_20270101/v5_watershed_summary.json"
        with patch.object(builder, "read_json", return_value=summary) as read:
            self.assertEqual(builder.load_v5(), summary)
            read.assert_called_once_with(path)
        for error in (FileNotFoundError, ValueError):
            with self.subTest(error=error), patch.object(builder, "read_json", side_effect=error):
                self.assertEqual(builder.load_v5(), {})

    def test_department_name(self):
        for filename in ("build_map_prototype.py", "build_dashboard.py"):
            with self.subTest(filename=filename):
                source = (ROOT / "src/dashboard" / filename).read_text(encoding="utf8")
                self.assertNotIn("NCCU MAPA", source)
                self.assertIn("NCCU MEPA", source)

    def test_default_3d_view(self):
        source = (ROOT / "src/dashboard/build_map_prototype.py").read_text(encoding="utf8")
        self.assertNotIn('data-view="map"', source)
        self.assertIn('<div class="view-pane" id="view-map" hidden>', source)
        self.assertIn('<div class="view-pane" id="view-3d">', source)
        self.assertIn("let currentAdminView = '3d';", source)

    def test_mobile_viewport(self):
        for marker in ("viewport-fit=cover", "100dvh", "max-height:52%"):
            self.assertIn(marker, builder.HTML)

        source = (ROOT / "src/dashboard/build_map_prototype.py").read_text(encoding="utf8")
        self.assertNotIn('id="backend-status-pill"', source)
        for marker in ("--app-h", "100dvh", "syncAppViewportHeight"):
            self.assertIn(marker, source)

    def test_compact_ring(self):
        self.assertEqual(builder.compact_ring([[0, 0], [0.00001, 0], [1, 0], [0, 1]]),
                         [[0, 0], [1, 0], [0, 1], [0, 0]])
        self.assertEqual(builder.compact_ring([[0, 0], [1, 0], [2, 0], [0, 0]]), [])

    def test_forecast_grouping(self):
        rows = [{"park_id": park, "id": i, "content": "降雨機率 0%"}
                for park in ("central", "hsinchu", "southern") for i in (2, 1)]
        with patch.object(builder.db_bridge, "query_json", return_value=rows) as query:
            grouped = builder.forecasts()
        self.assertIn("cwa_forecast_7d", query.call_args.args[0])
        self.assertEqual(grouped, {"central": rows[:2], "hsinchu": rows[2:4], "southern": rows[4:]})

    def test_drawer_payload(self):
        with TemporaryDirectory() as tmp, patch.object(builder.db_bridge, "query_json", side_effect=OSError), \
                patch.object(builder, "prototype") as source:
            source.query_model_registry.return_value = {"hsinchu": [{"score": float("nan")}]}
            source.query_matrix_5x5.return_value = {
                "latest_by_park": {"hsinchu": {"date": date(2026, 12, 31)}},
                "history_by_park": {"hsinchu": [{"risk_score": 4}]},
            }
            source.query_recent_bulletins.return_value = {
                "hsinchu": [{"title": "珍珠串管線工程完工"}], "national_outlook": list(range(7))
            }
            source.load_m2_audit_meta.return_value = {"qc_reservoirs": []}
            source.query_park_water_usage.return_value = {"total_cmd": 10}
            source.load_v3_bundle.return_value = {
                "backtest_2021": {"hsinchu": {"days": 304, "rows": ["x" * 600000]}}
            }
            out = Path(tmp) / "snapshot.html"
            snapshot = builder.build(out)
            self.assertLess(out.stat().st_size, 600000)
            html = out.read_text(encoding="utf8")
        self.assertIn('id="history-date-wrap"', html)
        self.assertIn('id="history-date-face"', html)
        self.assertIn("📅 選擇日期", html)
        self.assertNotRegex(html, r"""(?i)<(?:script|link)\b[^>]*(?:src|href)\s*=\s*["']?(?:https?:)?//""")
        data = json.loads(html.split('type="application/json">')[1].split("</script>")[0])
        self.assertEqual(data, snapshot)
        self.assertIn("v4_ensemble", data)
        self.assertEqual(data["v5_watershed"], builder.clean_json(builder.load_v5()))
        for label in ("/api/station-weather", "data-station-stno", "氣象測站實測明細", "近 7 日累積雨量",
                      "近 14 日累積雨量", "日平均氣溫", "日最高氣溫", "平均相對濕度", "平均風速",
                      "測站氣壓", "雨量站僅測降雨", "歷史訓練資料區間", "v5 純集水區模型",
                      "v5 vs v4 誤差對照表", "平均最佳 RMSE 變化", "模型訓練資料來源與涵蓋區間",
                      "v4 基準模型（含外圍測站・LSTM）", "v5 純集水區模型（僅集水區內測站・HistGBDT）",
                      "AutoGluon 對照模型", "模型權重", "v4 預測蓄水率", "差異 Δ (pp)"):
            self.assertIn(label, html)
        self.assertNotIn("超強對照組", html)
        self.assertIn("stationReadings(s,w,date)", html)
        self.assertRegex(html, r'\(requestedDate\|\|w\.requested_date\)&&!w\.is_exact_date\?muted\("查詢當日缺測')
        self.assertIn('state.mode==="drought_2021"&&w.pp01>0', html)

        def z_index(selector):
            rule = re.search(re.escape(selector) + r"\s*\{[^}]*?z-index:\s*(\d+)", html)
            self.assertIsNotNone(rule, selector)
            return int(rule.group(1))

        for panel in ("#detail-card", "#hud"):
            self.assertGreater(z_index(panel), max(z_index("#labels"), z_index(".station-lbl")))
        self.assertIn("body:has(#detail-card:not(.collapsed)) .station-lbl{display:none}", html)
        self.assertEqual(data["cwa_forecast_7d_by_park"], {})
        self.assertNotIn("珍珠串", json.dumps(data["bulletins_by_park"], ensure_ascii=False))
        for label in ("fx-btn", "d7", "d14", "AutoGluon", "國科會科學園區每日用水統計", "科學園區用水來源水庫狀況"):
            self.assertIn(label, html)
        for label in ("現役模型版本紀錄", "資料進模前品管過濾紀錄", "其他長期水利建設／園區動態"):
            self.assertNotIn(label, html)
        self.assertIsNone(data["model_registry_by_park"]["hsinchu"][0]["score"])
        self.assertEqual(data["matrix_5x5_latest"]["hsinchu"]["date"], "2026-12-31")
        self.assertEqual(data["matrix_5x5_history"]["hsinchu"], [{"risk_score": 4}])
        self.assertEqual(data["bulletins_by_park"], {"hsinchu": []})
        self.assertEqual(data["national_outlook"], list(range(5)))
        self.assertEqual(data["m2_audit_meta"], {"qc_reservoirs": []})
        self.assertEqual(data["park_water_usage"]["grand_total"], 10)
        self.assertEqual(data["v3_bundle"]["backtest_2021"]["hsinchu"], {"days": 304})
        stations = data["paired_stations_by_reservoir"]
        self.assertEqual(set(stations), set(map(str, builder.DROUGHT)))
        self.assertTrue(stations["23"][0]["stno"])
        self.assertEqual(set(stations["23"][0]), set(builder.STATION_FIELDS))
        self.assertIn("watershed_relation", stations["23"][0])

    def test_watershed_lookup(self):
        def square(rid, x):
            return {"properties": {"reservoir_id": rid, "official_names": str(rid)},
                    "geometry": {"type": "Polygon", "coordinates": [
                        [[x, 0], [x+1, 0], [x+1, 1], [x, 1], [x, 0]]]}}

        features = [square(1, 0), square(2, 2)]
        station = {"lon": 1.9, "lat": 0.5}
        with patch.dict("sys.modules", {"shapely.geometry": None}):
            self.assertIsNone(builder.watershed_lookup(features)(station, [1, 2]))
        try:
            import shapely.geometry
        except ImportError:
            return
        lookup = builder.watershed_lookup(features)
        self.assertEqual(lookup(station, [1, 2]), "外圍鄰近（約 11.1 km）")
        self.assertEqual(lookup({"lon": 2.5, "lat": 0.5}, [1, 2]), "集水區內")

    @patch.object(builder, "prototype", None)
    def test_offline(self):
        with TemporaryDirectory() as tmp, patch.object(builder.db_bridge, "query_json", side_effect=OSError):
            out = Path(tmp) / "snapshot.html"
            builder.build(out)
            self.assertLess(out.stat().st_size, 600000)
            html = out.read_text(encoding="utf8")
        self.assertNotRegex(html, r'(?i)(?:<(?:script|link)\b[^>]*(?:src|href)=|@import\s*|url\()\s*["\x27]?https?://')
        imports = json.loads(html.split('type="importmap">')[1].split("</script>")[0])
        self.assertEqual(imports["imports"], {
            "three": "/3d-libs/three/three.module.js", "three/addons/": "/3d-libs/three/jsm/",
            "cannon-es": "/3d-libs/cannon-es/cannon-es.js",
            "lil-gui": "/3d-libs/lil-gui/lil-gui.esm.min.js",
        })
        data = json.loads(html.split('type="application/json">')[1].split("</script>")[0])
        self.assertEqual(data["data_mode"], "fallback")
        self.assertEqual(html.count('id="history-bar"'), 1)
        self.assertEqual(html.count('id="hud-history-slot"'), 1)
        self.assertIn("syncHistoryPlacement", html)
        self.assertNotIn("@media(max-width:960px){#history-bar{display:none}}", html)
        self.assertLess(html.index('<div id="hud-history-slot">'), html.index('id="stamp"'))
        self.assertNotIn('id="history-reset"', html)
        self.assertNotIn("回到即時", html)
        self.assertIn("GIS 圖層疊加", html)
        for marker in (".station-lbl", "visibleStationLabels", "集水區與測站空間配對來源說明", "#14b8a6"):
            self.assertIn(marker, html)
        meta = data["watershed_meta_by_reservoir"]
        self.assertEqual(set(meta), set(map(str, builder.DROUGHT)))
        self.assertIn("寶山第二水庫(上坪堰)", meta["23"]["official_names"])
        for feature in data["watersheds"]["features"]:
            props = feature["properties"]
            self.assertTrue(props["official_names"])
            self.assertEqual(props["source_system"], "經濟部水利署 水利空間資訊服務平台")
            self.assertEqual(meta[str(props["reservoir_id"])],
                             {k: v for k, v in props.items() if k not in ("reservoir_id", "park_id")})
        for key in ("watersheds", "parkPolys", "stations"):
            self.assertIn(f'data-fx="{key}"', html)
        for key, count, field in (("science_parks", 3, "park_id"), ("watersheds", 8, "reservoir_id")):
            features = data[key]["features"]
            self.assertEqual(len(features), count)
            for feature in features:
                self.assertTrue(feature["properties"][field])
                geom = feature["geometry"]
                coords = geom["coordinates"]
                for polygon in ([coords] if geom["type"] == "Polygon" else coords):
                    self.assertTrue(polygon)
                    for ring in polygon:
                        self.assertGreaterEqual(len(ring), 4)
                        self.assertEqual(ring[0], ring[-1])
                        self.assertTrue(all(a != b for a, b in zip(ring, ring[1:])))
        self.assertEqual(len(data["cwa_stations"]), 23)
        names = {s["stname"] for s in data["cwa_stations"]}
        self.assertFalse(names & {"大河", "造橋", "頭份", "寶山"})
        self.assertEqual(data["paired_stations_by_reservoir"]["22"], [])
        self.assertIn('id="fx-stations-lbl"', html)
        self.assertIn("共用頭前溪上坪攔河堰", html)
        try:
            import shapely.geometry
        except ImportError:
            pass
        else:
            for station in data["cwa_stations"]:
                self.assertEqual(station["watershed_relation"], "集水區內", station["stname"])
        self.assertTrue(all("watershed_relation" in s for s in data["cwa_stations"]))
        self.assertTrue(all(s["stno"] for s in data["cwa_stations"]))
        self.assertEqual(len(data["taiwan_counties"]["features"]), 22)
        self.assertEqual([p["park_id"] for p in data["parks"]], ["hsinchu", "central", "southern"])
        self.assertEqual(len(data["supply_edges"]), 8)
        self.assertEqual({r["reservoir_id"]: r["min_2021_rate"] for r in data["reservoirs"]},
                         {12: 7.89, 22: 6.66, 23: 2.61, 30: 1.1, 39: 3.59, 49: 2.08, 56: 34.33, 106: .98})
        self.assertIn("水庫特性", html)
        self.assertIn("離槽式水庫（越域引水）", html)
        self.assertEqual(len(data["reservoirs"]), 8)
        for row in data["reservoirs"]:
            for key in ("type_badge", "water_source", "dam_type", "operation", "hydro_trait"):
                self.assertTrue(row["profile"][key], (row["reservoir_id"], key))
            self.assertEqual(row["min_2021_date"], builder.DROUGHT[row["reservoir_id"]][1])


if __name__ == "__main__":
    unittest.main()
