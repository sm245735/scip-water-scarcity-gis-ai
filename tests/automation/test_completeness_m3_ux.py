import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path[:0] = [str(SRC / name) for name in ("automation", "dashboard")]

import admin_server as admin
import fetch_news_bulletins as news
import import_cqd_weekly_ref
import import_wra_warnings
import init_schema
import qc_gates
import score_matrix_5x5 as matrix


class TestCompleteness(unittest.TestCase):
    def test_official(self):
        for level, label in enumerate(["水情正常", "水情稍緊", "一階限水", "二階限水", "三階限水"], 1):
            self.assertEqual(matrix.parse_wra_official_impact("", label)[0], level)
        self.assertEqual(matrix.parse_wra_official_impact("", "")[0], 1)

    def test_rules(self):
        self.assertEqual(matrix.classify_rule_impact("二階限水", "供五停二")[0], 5)
        self.assertEqual(matrix.classify_rule_impact("公告", "")[0], 1)

    def test_rule_headlines(self):
        for title, expected in [
            ("告別百年大旱惡夢 珍珠串挺進關鍵一哩拚2028年完工", 1),
            ("新竹水情亮黃燈 行政院指示全力跨區支援", 3),
            ("新竹水情轉黃燈 翡翠水庫支援石門水庫", 3),
            ("審慎因應枯水期用水，臺中調整為水情提醒綠燈，新竹維持減壓供水黃燈", 3),
            ("臺中水情綠燈，新竹水情黃燈", 3),
            ("枯水期水情提醒綠燈", 2),
            ("告別大旱，水情正常", 1),
        ]:
            with self.subTest(title=title):
                self.assertEqual(matrix.classify_rule_impact(title, "")[0], expected)

    def test_resilience_guard(self):
        self.assertEqual(matrix.classify_rule_impact("工程完工", "回顧大旱"),
                         (1, "規則初判：供水韌性／正向建設"))
        self.assertEqual(matrix.classify_rule_impact("工程完工", "蓄水不足一成")[0], 5)
        self.assertEqual(matrix.classify_rule_impact("大旱", "工程完工")[0], 4)

    @unittest.skipUnless(hasattr(news, "CWA_COUNTY_RSS_BY_PARK"), "CWA county RSS mapping unavailable")
    def test_cwa_county_rss_by_park(self):
        for park in ("hsinchu", "central", "southern"):
            with self.subTest(park=park):
                self.assertIn(park, news.CWA_COUNTY_RSS_BY_PARK)
                self.assertTrue(news.CWA_COUNTY_RSS_BY_PARK[park])

    def test_evidence(self):
        noise = dict(title="防減災系統", published_date="2026-12-28")
        water = dict(title="乾旱", published_date="2026-12-27")
        older = dict(water, published_date="2026-12-26")
        official = dict(older, source_type="wra_bulletin")
        self.assertTrue(matrix.is_non_water_noise(noise))
        self.assertFalse(matrix.is_non_water_noise(water))
        self.assertIs(matrix.select_latest_evidence([noise, older, water]), water)
        self.assertIs(matrix.select_latest_evidence([water, official]), official)
        self.assertIs(matrix.select_latest_evidence([noise], [water]), water)

    def test_southern(self):
        for title, body in [("南化水庫", ""), ("水情", "曾文與烏山頭")]:
            self.assertEqual(news.classify_live_news_park(title, body, "hsinchu"), "southern")
        self.assertEqual(news.classify_live_news_park("竹科與曾文", "", "hsinchu"), "hsinchu")

    def test_psql(self):
        for execute in (news.run_psql, qc_gates._run_psql, init_schema.run_psql,
                        import_cqd_weekly_ref.run_psql, import_wra_warnings.run_psql):
            for env, expected in [
                ({"PGHOST": " "}, "docker exec -i thesis-recovery-db-1 psql -U thesis -d thesis_recovery"),
                ({"PGHOST": " db "}, "psql -h db -p 5432 -U thesis -d thesis_recovery"),
                (dict(PGHOST="db", PGPORT="5433", PGUSER="reader", PGDATABASE="test"),
                 "psql -h db -p 5433 -U reader -d test"),
            ]:
                with self.subTest(fn=execute.__module__, mode=expected), patch.dict(
                    os.environ, dict(env, PGPASSWORD="ARGV_SENTINEL"), clear=True
                ), patch("subprocess.run") as run:
                    run.return_value.returncode = 0
                    run.return_value.stdout = run.return_value.stderr = b""
                    execute("SELECT 1")
                    argv = run.call_args.args[0]
                    self.assertNotIn("ARGV_SENTINEL", " ".join(argv))
                    self.assertEqual(argv, expected.split() + ["-v", "ON_ERROR_STOP=1"]
                                     + ([] if execute is init_schema.run_psql else ["-t", "-A"]))

    def test_summary(self):
        summary = admin.format_job_summary("crawl_news", "succeeded", {"parks": ["hsinchu"]}, {})
        for word in ("竹科", "新聞抓取", "完成"):
            self.assertIn(word, summary)

    def test_status(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(admin, "REPO_ROOT", Path(folder)):
            path = Path(folder) / "data/automation/scheduler_state.json"
            path.parent.mkdir(parents=True)
            for age, alive in [(10, True), (181, False)]:
                stamp = datetime.now(timezone.utc) - timedelta(seconds=age)
                path.write_text(json.dumps({"heartbeat_at": stamp.isoformat()}), encoding="utf8")
                status = admin._read_scheduler_status()
                self.assertTrue(status["present"])
                self.assertEqual(status["alive"], alive)
            path.write_text("{", encoding="utf8")
            self.assertEqual(admin._read_scheduler_status(), {"present": False, "alive": False})

    def test_test_bulletins(self):
        for title in ["公告(測試)", "（測試）公告"]:
            self.assertRegex(title, admin.NEWS_TEST_BULLETIN_REGEX)
        self.assertNotRegex("正式公告", admin.NEWS_TEST_BULLETIN_REGEX)
