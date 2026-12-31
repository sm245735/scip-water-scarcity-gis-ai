"""Regression tests for the offline 3D dashboard."""
import json
import re
import threading
import unittest
from datetime import date
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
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

    def get(self, path, role=None):
        session = {"user": {"role": role}} if role else None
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
    def test_drawer_payload(self):
        with TemporaryDirectory() as tmp, patch.object(builder.db_bridge, "query_json", side_effect=OSError), \
                patch.object(builder, "prototype") as source:
            source.query_model_registry.return_value = {"hsinchu": [{"score": float("nan")}]}
            source.query_matrix_5x5.return_value = {
                "latest_by_park": {"hsinchu": {"date": date(2026, 12, 31)}},
                "history_by_park": {"hsinchu": [{"risk_score": 4}]},
            }
            source.query_recent_bulletins.return_value = {"hsinchu": [], "national_outlook": list(range(7))}
            source.load_m2_audit_meta.return_value = {"qc_reservoirs": []}
            source.query_park_water_usage.return_value = {"total_cmd": 10}
            source.load_v3_bundle.return_value = {
                "backtest_2021": {"hsinchu": {"days": 304, "rows": ["x" * 600000]}}
            }
            out = Path(tmp) / "snapshot.html"
            snapshot = builder.build(out)
            self.assertLess(out.stat().st_size, 600000)
            html = out.read_text(encoding="utf8")
        self.assertNotRegex(html, r"""(?i)<(?:script|link)\b[^>]*(?:src|href)\s*=\s*["']?(?:https?:)?//""")
        data = json.loads(html.split('type="application/json">')[1].split("</script>")[0])
        self.assertEqual(data, snapshot)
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

    @patch.object(builder, "prototype", None)
    def test_offline(self):
        with TemporaryDirectory() as tmp, patch.object(builder.db_bridge, "query_json", side_effect=OSError):
            out = Path(tmp) / "snapshot.html"
            builder.build(out)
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
        self.assertEqual(len(data["taiwan_counties"]["features"]), 22)
        self.assertEqual([p["park_id"] for p in data["parks"]], ["hsinchu", "central", "southern"])
        self.assertEqual(len(data["supply_edges"]), 8)
        self.assertEqual({r["reservoir_id"]: r["min_2021_rate"] for r in data["reservoirs"]},
                         {12: 7.89, 22: 6.66, 23: 2.61, 30: 1.1, 39: 3.59, 49: 2.08, 56: 34.33, 106: .98})
        for row in data["reservoirs"]:
            self.assertEqual(row["min_2021_date"], builder.DROUGHT[row["reservoir_id"]][1])


if __name__ == "__main__":
    unittest.main()
