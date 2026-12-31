import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from console import reconcile


class ReconcileQueryFilterTests(unittest.TestCase):
    def test_gap_rows_match_separator_variants_and_require_all_tokens(self):
        rows = [
            {
                "connector_name": "CMC OneDrive",
                "file_name": "EU22114.pdf",
                "identified_keys": "WCB2B/OUT/22114",
                "identify_status": "ready",
            },
            {
                "connector_name": "EMTC Google Drive",
                "file_name": "2026-12-18_3SYZXG5597439.png",
                "identified_keys": "3SYZXG5597439",
                "identify_status": "ready",
            },
        ]
        self.assertEqual(len(reconcile._filter_gap_rows(rows, "wcb2b-out-22114")), 1)
        self.assertEqual(len(reconcile._filter_gap_rows(rows, "CMC 22114")), 1)
        self.assertEqual(len(reconcile._filter_gap_rows(rows, "CMC 3SYZXG")), 0)

    def test_order_rows_match_picking_and_tracking(self):
        rows = [
            {
                "connector_name": "CMC OneDrive",
                "name": "WCB2B/OUT/23710",
                "tracking_number": "3SYZXG5597439",
            },
            {
                "connector_name": "EMTC Google Drive",
                "name": "WCB2B/OUT/23711",
                "tracking_number": "3SYZXG5597440",
            },
        ]
        self.assertEqual(reconcile._filter_order_rows(rows, "wcb2b-out-23710")[0]["name"], "WCB2B/OUT/23710")
        self.assertEqual(reconcile._filter_order_rows(rows, "3SYZXG5597440")[0]["name"], "WCB2B/OUT/23711")
        self.assertEqual(reconcile._filter_order_rows(rows, "23711"), rows[1:])
        self.assertEqual(len(reconcile._filter_order_rows(rows, "23710 3SYZXG")), 1)
        self.assertEqual(len(reconcile._filter_order_rows(rows, "23710 5597440")), 0)

    def test_gap_rows_date_filter_uses_hong_kong_download_day(self):
        rows = [
            {
                "connector_id": "eu:cmc",
                "connector_name": "CMC",
                "file_name": "EU39652.pdf",
                "identified_keys": "WCB2BOUT39652",
                "identify_status": "ready",
                "downloaded_at": "2026-12-01T19:05:32+00:00",
            },
            {
                "connector_id": "eu:cmc",
                "connector_name": "CMC",
                "file_name": "old.pdf",
                "identified_keys": "WCB2BOUT10000",
                "identify_status": "ready",
                "downloaded_at": "2026-11-30T15:59:59+00:00",
            },
            {
                "connector_id": "eu:emtc",
                "connector_name": "EMTC",
                "file_name": "emtc.png",
                "identified_keys": "3SYZXG2780077",
                "identify_status": "ready",
                "downloaded_at": "2026-12-02T00:00:00+00:00",
            },
        ]
        day = reconcile._filter_gap_rows(rows, "", date_from="2026-12-02", date_to="2026-12-02")
        self.assertEqual([row["file_name"] for row in day], ["EU39652.pdf", "emtc.png"])
        cmc = reconcile._filter_gap_rows(
            rows,
            "",
            connector_id="eu:cmc",
            date_from="2026-12-02",
            date_to="2026-12-02",
        )
        self.assertEqual([row["file_name"] for row in cmc], ["EU39652.pdf"])

    def test_order_rows_date_and_connector_filters(self):
        rows = [
            {
                "connector_id": "eu:cmc",
                "connector_name": "CMC",
                "name": "WCB2B/OUT/39652",
                "tracking_number": "JVGL06317671001842282453",
                "business_date": "2026-11-18",
            },
            {
                "connector_id": "eu:emtc",
                "connector_name": "EMTC",
                "name": "WRB2B/OUT/76308",
                "tracking_number": "3SYZXG2939387",
                "business_date": "2026-12-02",
            },
        ]
        november = reconcile._filter_order_rows(
            rows,
            "",
            connector_id="eu:cmc",
            date_from="2026-11-01",
            date_to="2026-11-30",
        )
        self.assertEqual([row["name"] for row in november], ["WCB2B/OUT/39652"])
        december = reconcile._filter_order_rows(rows, "", date_from="2026-12-02", date_to="2026-12-02")
        self.assertEqual([row["name"] for row in december], ["WRB2B/OUT/76308"])


class ReconcileMatchingTests(unittest.TestCase):
    def test_base_matching_uses_full_data_and_all_picking_tracking_numbers(self):
        files = [
            {
                "id": 32847,
                "connector_id": "eu:cmc",
                "connector_name": "CMC",
                "file_name": "EU39652.pdf",
                "relative_path": "CMC/EU39652.pdf",
                "source_url": "https://example.test/eu39652",
                "downloaded_at": datetime(2026, 12, 1, 19, 5, 32, tzinfo=timezone.utc),
                "identified_key": "WCB2BOUT39652",
                "identified_key_type": "picking_name",
                "identified_keys": "WCB2BOUT39652",
                "identify_status": "ready",
                "push_status": "pushed",
            },
            {
                "id": 40001,
                "connector_id": "eu:cmc",
                "connector_name": "CMC",
                "file_name": "GAP.pdf",
                "relative_path": "CMC/GAP.pdf",
                "source_url": "",
                "downloaded_at": datetime(2026, 12, 1, 19, 5, 32, tzinfo=timezone.utc),
                "identified_key": "WCB2BOUT99999",
                "identified_key_type": "picking_name",
                "identified_keys": "WCB2BOUT99999",
                "identify_status": "ready",
                "push_status": "pending",
            },
            {
                "id": 70001,
                "connector_id": "eu:emtc",
                "connector_name": "EMTC",
                "file_name": "2026-11-12_3SYZXG2780077.png",
                "relative_path": "EMTC/2026-11-12_3SYZXG2780077.png",
                "source_url": "",
                "downloaded_at": datetime(2026, 12, 1, 19, 5, 32, tzinfo=timezone.utc),
                "identified_key": "3SYZXG2780077",
                "identified_key_type": "tracking_number",
                "identified_keys": "3SYZXG2780077",
                "identify_status": "ready",
                "push_status": "pushed",
            },
        ]
        cmc_picking = {
            "id": 284126,
            "name": "WCB2B/OUT/39652",
            "name_key": "WCB2BOUT39652",
            "source_slug": "cmc",
            "kind": "out",
            "business_date": "2026-11-18",
            "tracking_number": "JVGL06317671001842282453",
            "tracking_key": "JVGL06317671001842282453",
            "tracking_keys": ["JVGL06317671001842282453"],
            "has_pod": True,
        }
        emtc_picking = {
            "id": 282679,
            "name": "WRB2B/OUT/76308",
            "name_key": "WRB2BOUT76308",
            "source_slug": "emtc",
            "kind": "out",
            "business_date": "2026-11-13",
            "tracking_number": "3SYZXG2939387",
            "tracking_key": "3SYZXG2939387",
            "tracking_keys": ["3SYZXG2939387", "3SYZXG2780077"],
            "has_pod": True,
        }
        odoo_data = {
            "refreshed_at": "2026-12-20T19:15:36Z",
            "pickings": [cmc_picking, emtc_picking],
            "by_slug": {"cmc": [cmc_picking], "emtc": [emtc_picking]},
            "cache_environment_signature": "test|http://odoo.test",
        }
        with mock.patch.object(reconcile, "_files", return_value=files), \
                mock.patch.object(reconcile, "_odoo_pickings", return_value=odoo_data), \
                mock.patch.object(reconcile, "_odoo_base_url", return_value="http://odoo.test"):
            base = reconcile._compute_reconcile_base("eu")
        self.assertEqual([row["file_name"] for row in base["supplier_only"]], ["GAP.pdf"])
        self.assertEqual(base["odoo_only"], [])
        platforms = {row["connector_id"]: row for row in base["platforms"]}
        self.assertEqual(platforms["eu:cmc"]["odoo_count"], 1)
        self.assertEqual(platforms["eu:cmc"]["supplier_only"], 1)
        self.assertEqual(platforms["eu:emtc"]["odoo_count"], 1)
        self.assertEqual(platforms["eu:emtc"]["supplier_only"], 0)

    def test_odoo_cache_indexes_every_tracking_number_under_picking(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "reconcile.sqlite3"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE pickings (
                    id INTEGER PRIMARY KEY,
                    name TEXT,
                    source_slug TEXT,
                    state TEXT,
                    business_datetime TEXT,
                    tracking_number TEXT,
                    legacy_pod_link TEXT
                );
                CREATE TABLE tracking (
                    id INTEGER PRIMARY KEY,
                    picking_id INTEGER,
                    tracking_number TEXT,
                    pod_link TEXT
                );
                INSERT INTO meta (key, value) VALUES ('refreshed_at', '2026-12-20T19:15:36Z');
                INSERT INTO meta (key, value) VALUES ('environment_signature', 'test|http://odoo.test');
                INSERT INTO pickings VALUES (
                    282679, 'WRB2B/OUT/76308', 'emtc', 'done',
                    '2026-11-13 06:23:04', '3SYZXG2939387', ''
                );
                INSERT INTO tracking VALUES (
                    148639, 282679, '3SYZXG2780077',
                    'https://pod.eleways.online/storage/files/EMTC/2026-11-12_3SYZXG2780077.png'
                );
                """
            )
            connection.commit()
            connection.close()
            saved_cache = dict(reconcile._CACHE)
            reconcile._CACHE.update(
                stamp=None,
                data=None,
                names={},
                trackings={},
                labels={},
                name_counts={},
                tracking_counts={},
            )
            try:
                with mock.patch.object(reconcile, "_cache_path", return_value=db_path):
                    data = reconcile._odoo_pickings()
                    picking = data["pickings"][0]
                    self.assertIn("3SYZXG2939387", picking["tracking_keys"])
                    self.assertIn("3SYZXG2780077", picking["tracking_keys"])
                    self.assertTrue(picking["has_pod"])
                    url, label, count = reconcile.odoo_match_summary("eu:emtc", "3SYZXG2780077")
                    self.assertIn("id=282679", url)
                    self.assertEqual(label, "WRB2B/OUT/76308")
                    self.assertEqual(count, 1)
            finally:
                reconcile._CACHE.clear()
                reconcile._CACHE.update(saved_cache)


if __name__ == "__main__":
    unittest.main()
