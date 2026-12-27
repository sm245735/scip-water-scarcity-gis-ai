# -*- coding: utf-8 -*-
"""M3 v3 產物驗證測試。

檢查 v3_20261227 的快照完整性、端到端重播位元一致性、CQD 161 筆解析結果、
CODIS 高海拔負溫保留、v3 摘要結構與單位、v2 保護產物、Playwright 稽核結果，
以及根目錄儀表板與稽核文件是否存在。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import unittest
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
V3 = REPO / "data" / "research" / "v3_20261227"
SNAP = V3 / "snapshot"

# 快照 manifest 應包含的檔案數
EXPECTED_MANIFEST_FILES = 9

# CQD 161 筆解析結果的期望分佈
EXPECTED_CQD_RESOLUTION = {
    "unresolved_quarantined": 116,
    "resolved_within_2pp": 38,
    "cqd_source_outlier": 7,
}

# 高海拔測站負溫保留筆數
EXPECTED_NEGATIVE_PRESERVED = {
    "C0H9C0": 230,
    "C0H990": 164,
    "C0T790": 21,
}

# v3_summary 必要頂層鍵
REQUIRED_SUMMARY_KEYS = (
    "meta",
    "experiment1_retrain",
    "experiment2_ablations",
    "experiment3_probability",
    "v2_reference",
)

# 重播切點
EXPECTED_CUTOFFS = ("2018-06-30", "2021-01-25", "2024-05-15")


def _read_json(path: Path):
    """以 UTF-8 讀取 JSON 檔。"""
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _sha256(path: Path) -> str:
    """計算檔案 SHA256 十六進位摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_manifest_path(rel: str) -> Path:
    """把 manifest 中的相對路徑解析為實際存在的檔案（相容不同基準目錄）。"""
    candidate = Path(rel)
    for base in (SNAP, V3, REPO):
        resolved = base / candidate
        if resolved.exists():
            return resolved
    return SNAP / candidate


def _is_finite_number(value) -> bool:
    """判斷是否為有限且非負的數值（排除 bool 與 NaN/Inf）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value >= 0


class TestM3V3Artifacts(unittest.TestCase):
    """M3 v3 產物整體驗證。"""

    # 1. 快照 manifest 雜湊
    def test_snapshot_manifest_hashes(self):
        """manifest.json 列出的 9 個檔案皆存在且 SHA256 相符。"""
        manifest = _read_json(SNAP / "manifest.json")
        files = manifest["files"]
        self.assertIsInstance(files, list)
        self.assertEqual(len(files), EXPECTED_MANIFEST_FILES)

        for entry in files:
            with self.subTest(file=entry["file"]):
                path = _resolve_manifest_path(entry["file"])
                self.assertTrue(path.exists(), f"缺少檔案：{entry['file']}")
                self.assertEqual(_sha256(path), entry["sha256"], f"雜湊不符：{entry['file']}")

    # 2. 端到端重播位元一致
    def test_end_to_end_replay_bit_exact(self):
        """重播檢查檔之 bit_exact_all 為 True 且切點齊全。"""
        replay = _read_json(SNAP / "end_to_end_replay_check.json")
        self.assertIs(replay["bit_exact_all"], True)

        cutoffs = replay["cutoffs"]
        for cutoff in EXPECTED_CUTOFFS:
            self.assertIn(cutoff, cutoffs)

    # 3. CQD 161 筆解析結果分佈
    def test_cqd_161_resolution_counts(self):
        """CQD 解析表共 161 列，且解析類別分佈符合預期。"""
        with (SNAP / "cqd_161_resolution.csv").open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))

        self.assertEqual(len(rows), 161)
        counts = Counter(row["resolution"] for row in rows)
        self.assertEqual(dict(counts), EXPECTED_CQD_RESOLUTION)

    # 4. CODIS 高海拔負溫保留
    def test_codis_alpine_negative_temps_preserved(self):
        """高海拔測站負溫筆數完整保留，合計 415 筆。"""
        audit = _read_json(SNAP / "codis_39_stratified_audit.json")
        self.assertEqual(audit["station_count"], 38)

        validation = audit["alpine_negative_temperature_validation"]
        total = 0
        for station, expected in EXPECTED_NEGATIVE_PRESERVED.items():
            with self.subTest(station=station):
                self.assertIn(station, validation)
                actual = validation[station]["negative_preserved"]
                self.assertEqual(actual, expected)
                total += actual
        self.assertEqual(total, 415)

    # 5. v3 摘要結構與單位
    def test_v3_summary_structure_and_units(self):
        """v3_summary.json 頂層鍵、園區與模型結構完整，且誤差單位為百分點。"""
        summary = _read_json(V3 / "v3_summary.json")

        for key in REQUIRED_SUMMARY_KEYS:
            self.assertIn(key, summary)

        parks = summary["experiment1_retrain"]["parks"]
        for park in ("hsinchu", "central", "southern"):
            self.assertIn(park, parks)
            park_block = parks[park]

            horizons = park_block["horizons"]
            for horizon_key in ("7", "14"):
                self.assertIn(horizon_key, horizons)
                models = horizons[horizon_key]["models"]

                for model in ("persistence", "ridge", "random_forest", "lstm"):
                    with self.subTest(park=park, horizon=horizon_key, model=model):
                        self.assertIn(model, models)
                        block = models[model]

                        # 模型區塊內應含 val / test 兩組指標
                        if "val" not in block:
                            nested = [
                                v
                                for v in block.values()
                                if isinstance(v, dict) and "val" in v and "test" in v
                            ]
                            self.assertTrue(nested, f"{model} 缺少 val/test 區塊")
                            block = nested[0]

                        for split in ("val", "test"):
                            self.assertIn(split, block)
                            metrics = block[split]
                            self.assertIn("rmse_pp", metrics)
                            self.assertIn("mae_pp", metrics)
                            self.assertTrue(
                                _is_finite_number(metrics["rmse_pp"]),
                                f"rmse_pp 非法值：{metrics['rmse_pp']}",
                            )
                            self.assertTrue(
                                _is_finite_number(metrics["mae_pp"]),
                                f"mae_pp 非法值：{metrics['mae_pp']}",
                            )

    # 6. v2 保護產物與 manifest 完好
    def test_protected_v2_and_manifest_intact(self):
        """v2 完成旗標存在且非空，復原 manifest 仍在。"""
        for flag in (
            REPO / "data/research/recovery_baselines_v2/COMPLETED.flag",
            REPO / "data/research/recovery_lstm_v2/COMPLETED.flag",
        ):
            with self.subTest(flag=flag.name):
                self.assertTrue(flag.exists(), f"缺少完成旗標：{flag}")
                self.assertGreater(flag.stat().st_size, 0, f"完成旗標為空：{flag}")

        self.assertTrue((REPO / "data/recovery/20260920/manifest.json").exists())

    # 7. Playwright 稽核全數通過
    def test_playwright_after_audit_all_green(self):
        """兩個儀表板的稽核項目皆為綠燈，地圖儀表板額外檢查全數通過。"""
        audit = _read_json(REPO / "data/dashboard/playwright_audit_after.json")

        for name in ("map_dashboard", "thesis_dashboard"):
            with self.subTest(dashboard=name):
                board = audit[name]
                self.assertEqual(board["console_errors"], [])
                self.assertEqual(board["page_errors"], [])
                self.assertEqual(board["external_cdn_tags"], 0)
                self.assertIs(board["desktop_overflow"]["overflow"], False)
                self.assertIs(board["mobile_overflow"]["overflow"], False)

        map_board = audit["map_dashboard"]
        self.assertEqual(map_board["unsafe_links"], 0)
        self.assertIs(map_board["has_simulator"], True)
        self.assertIs(map_board["has_export_btn"], True)
        self.assertIs(map_board["has_tablist_role"], True)
        self.assertIs(map_board["esc_closes_popover"], True)
        self.assertIs(map_board["simulator_test"]["reset_matches"], True)
        self.assertEqual(map_board["overlap_all"]["issues"], [])
        self.assertEqual(map_board["mobile_overlap"]["issues"], [])

    # 8. 根目錄儀表板與稽核文件
    def test_root_dashboards_and_audit_docs_exist(self):
        """兩份根目錄儀表板與稽核文件皆存在且大於 10KB。"""
        targets = (
            REPO.parent / "臺灣北・中・南科學園區水資源風險監控儀表板.html",
            REPO.parent / "論文資料視覺化儀表板.html",
            REPO / "doc/astra_audit_m3_v3.md",
        )
        for target in targets:
            with self.subTest(target=target.name):
                self.assertTrue(target.exists(), f"缺少檔案：{target}")
                self.assertGreater(target.stat().st_size, 10 * 1024, f"檔案過小：{target}")


if __name__ == "__main__":
    unittest.main()
