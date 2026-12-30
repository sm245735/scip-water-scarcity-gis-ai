"""G-1 offline regression tests."""
import io
import json
from urllib.parse import parse_qs
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src/dashboard"), str(ROOT / "src/automation")]

import admin_server as admin
import fetch_nstc_water_usage as water
import run_daily_pipeline as pipeline

FORM = """
<input type=hidden name=outside>
<form><input type=hidden name=__VIEWSTATE value="x&amp;y">
<input type=checkbox checked name=chkAll>
<input type=checkbox name=chkArea1>
<select name="ctl00$holderMain$ddlData_PeriodBQ">
<option value="11212">12<option value="11303">3</select>
<select name="ddlData_PeriodEQ"><option value="11511">11<option value="11509">9</select>
</form>"""


def tr(prefix, amount):
    cells = prefix + ["-"] * 10 + [amount, "", "999"]
    return "<tr>" + "".join(f"<td>{v}</td>" for v in cells) + "</tr>"


REPORT = ("資料發行日期：2026/12/25<table><tr><td><table><tr><th>全體平均</th></tr>"
          + tr(["新竹科學園區", "新竹園區", "114"], "400")
          + tr(["115年"], "1,000")
          + tr(["銅鑼園區", "115"], "5000")
          + tr(["中部科學園區", "台中園區", "115"], "20000")
          + tr(["二林園區", "115"], "500")
          + tr(["南部科學園區", "臺南園區", "115"], "90000")
          + """</table></td></tr></table>
上述銅鑼園區115年11月用水量，含1073CMD之再生水量。<br>
上述臺中及二林園區115年11月用水量，含9,409CMD再生水量(臺中水湳再生水9,123CMD、二林園區水再生利用286CMD)。<br>
1.台南園區115年11月用水量含70,321CMD之再生水。""")


class WaterTests(unittest.TestCase):
    def test_dry_run(self):
        def response(html):
            resp = Mock()
            resp.text = html
            resp.raise_for_status = Mock()
            return resp

        fake_session = Mock()
        fake_session.headers = {}
        fake_session.get.return_value = response(FORM)
        fake_session.post.return_value = response(REPORT)
        with patch("requests.Session", return_value=fake_session), patch.object(water, "save") as save, \
                patch.object(sys, "argv", ["fetch", "--dry-run"]), patch("builtins.print") as output:
            water.main()
            self.assertEqual(fake_session.get.call_args.kwargs["timeout"], 30)
            self.assertEqual(fake_session.post.call_args.kwargs["timeout"], 30)
            self.assertEqual(fake_session.post.call_args.kwargs["data"]["ctl00$holderMain$btnQuery"], "製作統計表")
            self.assertEqual(json.loads(output.call_args.args[0])["rows_upserted"], 0)
            save.assert_not_called()

    def test_form(self):
        fields, start, end = water.Page(FORM).query()
        self.assertEqual((start, end), (11212, 11511))
        self.assertEqual(fields["__VIEWSTATE"], "x&y")
        self.assertEqual(fields["chkAll"], "on")
        self.assertNotIn("outside", fields)
        self.assertNotIn("chkArea1", fields)
        self.assertEqual(fields["ctl00$holderMain$btnQuery"], "製作統計表")
        self.assertEqual(water.Page(FORM).query(11303, 11509)[1:], (11303, 11509))

    def test_report(self):
        rows = water.parse_report(REPORT, 11411, 11511)
        self.assertEqual(rows[0]["release_date"], date(2026, 12, 25))
        self.assertEqual(rows[0]["usage_cmd"], 400)
        self.assertTrue(all(r["reclaimed_cmd"] is None for r in rows if r["period_month"] < date(2026, 11, 1)))
        current = {r["sub_park_name"]: r for r in rows if r["period_month"] == date(2026, 11, 1)}
        self.assertEqual({k: r["reclaimed_cmd"] for k, r in current.items()},
                         {"新竹園區": None, "銅鑼園區": 1073, "台中園區": 9123, "二林園區": 286, "臺南園區": 70321})
        self.assertEqual({k for k, r in current.items() if r["is_main_site"]}, {"新竹園區", "台中園區", "臺南園區"})
        self.assertIn("臺中水湳", current["台中園區"]["reclaimed_note"])
        self.assertIn("1073CMD", rows[0]["reclaimed_note"])
        self.assertEqual(water.summary(rows)["by_park_latest"]["hsinchu"], 6000)

    def test_dashboard(self):
        with patch.dict(sys.modules, {"shapely.geometry": Mock()}):
            import build_map_prototype as dashboard
        rows = water.parse_report(REPORT, 11511, 11511)
        sites = [dict(r, months=[11], site_avg=r["usage_cmd"]) for r in rows]
        sites[0].update(months=[10, 11], site_avg=800)
        payload = json.loads(json.dumps(dict(current=rows, sites=sites), default=str))
        with patch.object(dashboard, "_psql_json_obj", side_effect=[payload, {}, OSError()]):
            data = dashboard.query_park_water_usage()
            self.assertEqual(data["total_cmd"], 116500)
            self.assertEqual(data["total_main_cmd"], 111000)
            self.assertEqual(data["total_reclaimed_cmd"], 80803)
            year = data["by_park"]["hsinchu"]["yearly_avg"][0]
            self.assertEqual((year["months"], year["total_avg_cmd"]), (2, 5800))
            self.assertEqual(dashboard.query_park_water_usage(), {})
            self.assertEqual(dashboard.query_park_water_usage(), {})

    def test_storage(self):
        rows = water.parse_report(REPORT, 11511, 11511)
        for host, command in [("", "docker"), ("db", "psql")]:
            with patch.dict(water.os.environ, PGHOST=host), patch.object(water.subprocess, "run") as run:
                water.save(rows, water.summary(rows))
                self.assertEqual(run.call_args.args[0][0], command)
                sql = run.call_args.kwargs["input"]
                self.assertIn("ON CONFLICT (park_id, sub_park_name, period_month)", sql)
                self.assertIn("INSERT INTO automation.crawl_runs", sql)

    def test_pipeline_and_admin(self):
        self.assertIn("fetch_nstc_water_usage", pipeline.FETCH_STEPS)
        self.assertIn("automation.nstc_park_water_usage", admin.DB_BROWSER_TABLES)
        self.assertEqual(len(admin.DB_BROWSER_TABLES), 17)
        job = admin._crawl_job(dict(job_name="fetch_nstc_water_usage", run_id=2, status="success",
                                    rows_upserted=5, details=dict(latest_period="2026-11-01", release_date="2026-12-25")))
        self.assertEqual(job["summary"], "國科會園區用水同步 5 列｜最新 2026-11-01（發行 2026-12-25）")


if __name__ == "__main__":
    unittest.main()
