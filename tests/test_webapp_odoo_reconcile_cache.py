import sys
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from odoo import reconcile_cache as odoo_reconcile_cache


class FakeHttpQueries:
    """In-memory stand-in for the five QueryDeluxe HTTP queries."""

    def __init__(self):
        self.carriers = [
            {"id": 24, "name": "EMTC", "delivery_type": "spare", "active": True},
            {"id": 25, "name": "CMC", "delivery_type": "cmc", "active": True},
            {"id": 26, "name": "Westerman", "delivery_type": "westman", "active": True},
            {"id": 99, "name": "Other", "delivery_type": "other", "active": True},
        ]
        self.picking_types = [
            {"id": 1, "code": "outgoing"},
            {"id": 2, "code": "incoming"},
        ]
        self.pickings = [
            self._picking(101, "EMTC/OUT/001", 24, 1, "EMTC-001"),
            self._picking(102, "CMC/OUT/001", 25, 1, "CMC-001"),
            self._picking(103, "WDB2B/OUT/01391", 26, 1, "WEST-001"),
            self._picking(104, "OTHER/OUT/001", 99, 1, "OTHER-001"),
            self._picking(105, "CMC/IN/001", 25, 2, "CMC-IN-001"),
        ]
        self.tracking = [
            {
                "id": 201,
                "tracking_number": "EMTC-001",
                "picking_id": 101,
                "pod_link": "https://pod.test/emtc.pdf",
                "pod_time": "2026-07-17 08:00:00",
                "pod_state": "pod",
                "api_state": "completed",
                "write_date": "2026-07-17 09:00:00",
            },
            {
                "id": 202,
                "tracking_number": "WEST-001",
                "picking_id": 103,
                "pod_link": "https://pod.test/westerman.pdf",
                "pod_time": "2026-07-17 08:00:00",
                "pod_state": "pod",
                "api_state": "completed",
                "write_date": "2026-07-17 09:00:00",
            },
            {
                "id": 203,
                "tracking_number": "CMC-001",
                "picking_id": 102,
                "pod_link": "",
                "pod_time": "",
                "pod_state": "new",
                "api_state": "new",
                "write_date": "2026-07-17 09:00:00",
            },
        ]
        self.fail_query = None
        self.calls = []

    @staticmethod
    def _picking(record_id, name, carrier_id, picking_type_id, tracking):
        return {
            "id": record_id,
            "name": name,
            "carrier_id": carrier_id,
            "picking_type_id": picking_type_id,
            "state": "done",
            "carrier_tracking_ref": tracking,
            "x_studio_pod_link": False,
            "date_done": "2026-07-16 12:00:00",
            "scheduled_date": "2026-07-16 10:00:00",
            "create_date": "2026-07-15 10:00:00",
            "write_date": "2026-07-17 09:00:00",
        }

    def _carrier_by_id(self):
        return {row["id"]: row for row in self.carriers}

    def _target_types(self, full_cfg):
        return set(odoo_reconcile_cache.resolve_source_delivery_types(full_cfg).values())

    def _outgoing_type_ids(self):
        return {row["id"] for row in self.picking_types if row.get("code") == "outgoing"}

    def _in_window(self, row, write_from, write_to):
        write_date = str(row.get("write_date") or "")
        if write_from and write_date < write_from:
            return False
        if write_to and write_date > write_to:
            return False
        return True

    def _scoped_picking_rows(self, full_cfg):
        carriers = self._carrier_by_id()
        target_types = self._target_types(full_cfg)
        outgoing_ids = self._outgoing_type_ids()
        rows = []
        for raw in self.pickings:
            carrier = carriers.get(raw["carrier_id"])
            if not carrier or carrier["delivery_type"] not in target_types:
                continue
            if raw["picking_type_id"] not in outgoing_ids:
                continue
            row = dict(raw)
            row["carrier_name"] = carrier["name"]
            row["delivery_type"] = carrier["delivery_type"]
            rows.append(row)
        return rows

    def fetch_carriers(self, full_cfg, *, delivery_type=""):
        self.calls.append(("pod_carriers", delivery_type))
        rows = list(self.carriers)
        if delivery_type:
            rows = [row for row in rows if row["delivery_type"] == delivery_type]
        return rows

    def fetch_outgoing_types(self, full_cfg):
        self.calls.append(("pod_outgoing_types",))
        return list(self.picking_types)

    def fetch_scope_pickings(
        self,
        full_cfg,
        *,
        delivery_type="",
        name="",
        tracking="",
        write_from="",
        write_to="",
    ):
        self.calls.append(("pod_scope_pickings", write_from, write_to))
        if self.fail_query == "pickings":
            raise RuntimeError("forced stock.picking failure")
        rows = []
        for row in self._scoped_picking_rows(full_cfg):
            if delivery_type and row["delivery_type"] != delivery_type:
                continue
            if name and row["name"] != name:
                continue
            if tracking and row["carrier_tracking_ref"] != tracking:
                continue
            if not self._in_window(row, write_from, write_to):
                continue
            rows.append(row)
        return rows

    def fetch_scope_trackings(
        self,
        full_cfg,
        *,
        delivery_type="",
        tracking="",
        picking_id=0,
        has_pod="",
        write_from="",
        write_to="",
    ):
        self.calls.append(("pod_scope_trackings", write_from, write_to))
        if self.fail_query == "trackings":
            raise RuntimeError("forced stock.tracking failure")
        carriers = self._carrier_by_id()
        target_types = self._target_types(full_cfg)
        pickings_by_id = {row["id"]: row for row in self._scoped_picking_rows(full_cfg)}
        rows = []
        for raw in self.tracking:
            picking = pickings_by_id.get(raw["picking_id"])
            if not picking:
                continue
            row_delivery_type = picking["delivery_type"]
            if row_delivery_type not in target_types:
                continue
            if delivery_type and row_delivery_type != delivery_type:
                continue
            if tracking and raw["tracking_number"] != tracking:
                continue
            if picking_id and raw["picking_id"] != picking_id:
                continue
            if has_pod == "1" and not raw["pod_link"]:
                continue
            if has_pod == "0" and raw["pod_link"]:
                continue
            if not self._in_window(raw, write_from, write_to):
                continue
            row = dict(raw)
            row["delivery_type"] = row_delivery_type
            row["picking_name"] = picking["name"]
            row["carrier_id"] = picking["carrier_id"]
            rows.append(row)
        # carrier lookup is intentionally resolved from the carrier table so the
        # test fails loudly if the scope changes unexpectedly.
        for row in rows:
            carrier = carriers.get(row["carrier_id"])
            if carrier is None:
                raise AssertionError("tracking row references unknown carrier")
        return rows

    def move_emtc_out_of_scope_and_clear_pod(self):
        emtc = next(row for row in self.pickings if row["id"] == 101)
        emtc["carrier_id"] = 99
        emtc["write_date"] = "2026-07-17 10:05:00"
        tracking = next(row for row in self.tracking if row["id"] == 201)
        tracking["pod_link"] = ""
        tracking["write_date"] = "2026-07-17 10:05:00"

    def update_cmc_pod(self):
        picking = next(row for row in self.pickings if row["id"] == 102)
        picking["write_date"] = "2026-07-17 10:05:00"
        tracking = next(row for row in self.tracking if row["id"] == 203)
        tracking["pod_link"] = "https://pod.test/cmc.pdf"
        tracking["pod_time"] = "2026-07-17 10:05:00"
        tracking["pod_state"] = "pod"
        tracking["api_state"] = "completed"
        tracking["write_date"] = "2026-07-17 10:05:00"


class OdooReconcileCacheTests(unittest.TestCase):
    @staticmethod
    def _config():
        return {
            "odoo": {
                "active": "test",
                "environments": {
                    "test": {
                        "base_url": "https://odoo.test",
                        "api_token": "token",
                        "app_key": "key",
                        "app_secret": "secret",
                    }
                },
            },
            "odoo_reconcile": {
                "incremental_overlap_seconds": 0,
                "full_refresh_interval_hours": 168,
            },
        }

    @staticmethod
    def _patch_http(fake):
        return mock.patch.multiple(
            "odoo.platform",
            fetch_carriers=fake.fetch_carriers,
            fetch_outgoing_types=fake.fetch_outgoing_types,
            fetch_scope_pickings=fake.fetch_scope_pickings,
            fetch_scope_trackings=fake.fetch_scope_trackings,
        )

    def test_source_delivery_types_default_and_validation(self):
        self.assertEqual(
            odoo_reconcile_cache.resolve_source_delivery_types({}),
            {"emtc": "spare", "cmc": "cmc", "westerman": "westman"},
        )
        with self.assertRaisesRegex(ValueError, "must be an object"):
            odoo_reconcile_cache.resolve_source_delivery_types(
                {"odoo_reconcile": {"source_delivery_types": []}}
            )
        with self.assertRaisesRegex(ValueError, "cmc must not be empty"):
            odoo_reconcile_cache.resolve_source_delivery_types(
                {"odoo_reconcile": {"source_delivery_types": {"cmc": " "}}}
            )
        with self.assertRaisesRegex(ValueError, "must be unique"):
            odoo_reconcile_cache.resolve_source_delivery_types(
                {"odoo_reconcile": {"source_delivery_types": {"cmc": "spare"}}}
            )

    def test_full_then_incremental_refresh_and_load_helpers(self):
        fake = FakeHttpQueries()
        with tempfile.TemporaryDirectory() as tmpdir, self._patch_http(fake):
            db_path = Path(tmpdir) / "reconcile.sqlite3"
            missing = odoo_reconcile_cache.cache_status(db_path=db_path)
            self.assertFalse(missing["available"])
            self.assertEqual(missing["generation"], 0)
            self.assertEqual(
                odoo_reconcile_cache.load_cached_picking_rows(db_path=db_path), []
            )
            self.assertEqual(
                odoo_reconcile_cache.load_cached_tracking_rows(db_path=db_path), []
            )

            full = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                force_full=True,
                now=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
                db_path=db_path,
            )

            self.assertEqual(full["refresh_kind"], "full")
            self.assertEqual(full["generation"], 1)
            self.assertTrue(full["cache_epoch"])
            self.assertEqual(full["backend"], "http")
            self.assertEqual(
                full["row_counts"],
                {"pickings": 3, "tracking": 3, "tracking_pickings": 3},
            )
            pickings = odoo_reconcile_cache.load_cached_picking_rows(db_path=db_path)
            self.assertEqual(
                [(row["source_slug"], row["picking_name"]) for row in pickings],
                [
                    ("emtc", "EMTC/OUT/001"),
                    ("cmc", "CMC/OUT/001"),
                    ("westerman", "WDB2B/OUT/01391"),
                ],
            )
            self.assertEqual(
                [
                    row["picking_name"]
                    for row in odoo_reconcile_cache.load_cached_picking_rows(
                        source_slug="westerman", db_path=db_path
                    )
                ],
                ["WDB2B/OUT/01391"],
            )
            tracking = odoo_reconcile_cache.load_cached_tracking_rows(db_path=db_path)
            self.assertEqual(
                [(row["id"], row["picking_name"]) for row in tracking],
                [(201, "EMTC/OUT/001"), (202, "WDB2B/OUT/01391")],
            )
            self.assertEqual(
                odoo_reconcile_cache.cached_stock_tracking_picking_ids(db_path=db_path),
                [101, 103],
            )
            push_state = odoo_reconcile_cache.load_cached_push_resolution_state(
                db_path=db_path
            )
            self.assertTrue(push_state["available"])
            self.assertEqual(
                [row["id"] for row in push_state["tracking"]],
                [201, 202, 203],
            )
            incomplete = next(
                row for row in push_state["tracking"] if row["id"] == 203
            )
            self.assertEqual(incomplete["source_slug"], "cmc")
            self.assertEqual(incomplete["pod_link"], "")
            self.assertEqual(incomplete["pod_state"], "new")
            status = odoo_reconcile_cache.cache_status(db_path=db_path)
            self.assertTrue(status["available"])
            self.assertEqual(status["generation"], 1)
            self.assertEqual(status["last_full_at"], "2026-07-17T10:00:00Z")

            fake.update_cmc_pod()
            incremental = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                now=datetime(2026, 7, 17, 10, 10, tzinfo=timezone.utc),
                db_path=db_path,
            )

            self.assertEqual(incremental["refresh_kind"], "incremental")
            self.assertEqual(incremental["generation"], 2)
            self.assertEqual(incremental["cache_epoch"], full["cache_epoch"])
            self.assertTrue(
                any(call[0] == "pod_scope_pickings" and call[1] for call in fake.calls)
            )
            self.assertEqual(
                incremental["row_counts"],
                {"pickings": 3, "tracking": 3, "tracking_pickings": 3},
            )
            updated_tracking = next(
                row
                for row in odoo_reconcile_cache.load_cached_tracking_rows(
                    db_path=db_path
                )
                if row["id"] == 203
            )
            self.assertEqual(updated_tracking["pod_link"], "https://pod.test/cmc.pdf")
            self.assertEqual(
                odoo_reconcile_cache.cached_stock_tracking_picking_ids(db_path=db_path),
                [101, 102, 103],
            )
            pod_state = odoo_reconcile_cache.load_cached_pod_state(db_path=db_path)
            self.assertEqual(pod_state["generation"], 2)
            self.assertEqual(pod_state["picking_ids"], [101, 102, 103])
            self.assertEqual([row["id"] for row in pod_state["rows"]], [201, 202, 203])

            # An older queued refresher must not move the incremental cursor
            # backwards after it eventually obtains the file lock.
            older_refresh = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                now=datetime(2026, 7, 17, 10, 5, tzinfo=timezone.utc),
                db_path=db_path,
            )
            self.assertEqual(older_refresh["window_end"], "2026-07-17T10:10:00Z")
            self.assertEqual(
                odoo_reconcile_cache.cache_status(db_path=db_path)["last_success_at"],
                "2026-07-17T10:10:00Z",
            )

    def test_full_refresh_removes_rows_that_left_scope(self):
        fake = FakeHttpQueries()
        with tempfile.TemporaryDirectory() as tmpdir, self._patch_http(fake):
            db_path = Path(tmpdir) / "reconcile.sqlite3"
            odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                force_full=True,
                now=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
                db_path=db_path,
            )
            fake.move_emtc_out_of_scope_and_clear_pod()

            incremental = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                now=datetime(2026, 7, 17, 10, 10, tzinfo=timezone.utc),
                db_path=db_path,
            )
            self.assertEqual(incremental["refresh_kind"], "incremental")
            self.assertEqual(
                [row["picking_name"] for row in odoo_reconcile_cache.load_cached_picking_rows(db_path=db_path)],
                ["EMTC/OUT/001", "CMC/OUT/001", "WDB2B/OUT/01391"],
            )

            full = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                force_full=True,
                now=datetime(2026, 7, 17, 10, 20, tzinfo=timezone.utc),
                db_path=db_path,
            )
            self.assertEqual(full["refresh_kind"], "full")
            self.assertEqual(
                [row["picking_name"] for row in odoo_reconcile_cache.load_cached_picking_rows(db_path=db_path)],
                ["CMC/OUT/001", "WDB2B/OUT/01391"],
            )
            remaining_tracking = odoo_reconcile_cache.load_cached_push_resolution_state(
                db_path=db_path
            )["tracking"]
            self.assertEqual([row["id"] for row in remaining_tracking], [202, 203])
            self.assertEqual(
                [row["id"] for row in odoo_reconcile_cache.load_cached_tracking_rows(db_path=db_path)],
                [202],
            )
            self.assertEqual(
                odoo_reconcile_cache.cached_stock_tracking_picking_ids(db_path=db_path),
                [103],
            )

    def test_refresh_failure_preserves_last_successful_generation_and_rows(self):
        fake = FakeHttpQueries()
        with tempfile.TemporaryDirectory() as tmpdir, self._patch_http(fake):
            db_path = Path(tmpdir) / "reconcile.sqlite3"
            odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                force_full=True,
                now=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
                db_path=db_path,
            )
            before_status = odoo_reconcile_cache.cache_status(db_path=db_path)
            before_pickings = odoo_reconcile_cache.load_cached_picking_rows(
                db_path=db_path
            )
            before_tracking = odoo_reconcile_cache.load_cached_tracking_rows(
                db_path=db_path
            )

            fake.update_cmc_pod()
            fake.fail_query = "trackings"
            with self.assertRaisesRegex(RuntimeError, "forced stock.tracking failure"):
                odoo_reconcile_cache.refresh_reconcile_cache(
                    full_cfg=self._config(),
                    now=datetime(2026, 7, 17, 10, 10, tzinfo=timezone.utc),
                    db_path=db_path,
                )

            after_status = odoo_reconcile_cache.cache_status(db_path=db_path)
            self.assertEqual(after_status["generation"], before_status["generation"])
            self.assertEqual(after_status["row_counts"], before_status["row_counts"])
            self.assertEqual(
                odoo_reconcile_cache.load_cached_picking_rows(db_path=db_path),
                before_pickings,
            )
            self.assertEqual(
                odoo_reconcile_cache.load_cached_tracking_rows(db_path=db_path),
                before_tracking,
            )

    def test_v1_cache_is_rebuilt_before_it_is_used_for_push_decisions(self):
        fake = FakeHttpQueries()
        with tempfile.TemporaryDirectory() as tmpdir, self._patch_http(fake):
            db_path = Path(tmpdir) / "reconcile.sqlite3"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta(key, value) VALUES('schema_version', '1');
                INSERT INTO meta(key, value) VALUES('generation', '99');
                CREATE TABLE pickings(id INTEGER PRIMARY KEY);
                CREATE TABLE tracking(id INTEGER PRIMARY KEY, pod_link TEXT NOT NULL);
                CREATE TABLE tracking_pickings(id INTEGER PRIMARY KEY);
                """
            )
            connection.commit()
            connection.close()

            result = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                now=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
                db_path=db_path,
            )
            push_state = odoo_reconcile_cache.load_cached_push_resolution_state(
                db_path=db_path
            )

        self.assertEqual(result["refresh_kind"], "full")
        self.assertEqual(result["generation"], 1)
        self.assertTrue(result["cache_epoch"])
        self.assertEqual(len(push_state["tracking"]), 3)

    def test_changed_carrier_scope_forces_full_rebuild(self):
        fake = FakeHttpQueries()
        with tempfile.TemporaryDirectory() as tmpdir, self._patch_http(fake):
            db_path = Path(tmpdir) / "reconcile.sqlite3"
            odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                force_full=True,
                now=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
                db_path=db_path,
            )
            fake.carriers.append(
                {
                    "id": 27,
                    "name": "Westerman Secondary",
                    "delivery_type": "westman",
                    "active": True,
                }
            )

            result = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                now=datetime(2026, 7, 17, 10, 10, tzinfo=timezone.utc),
                db_path=db_path,
            )

            self.assertEqual(result["refresh_kind"], "full")
            self.assertEqual(result["target_carrier_ids"], [24, 25, 26, 27])

    def test_changed_delivery_type_mapping_forces_full_rebuild(self):
        fake = FakeHttpQueries()
        with tempfile.TemporaryDirectory() as tmpdir, self._patch_http(fake):
            db_path = Path(tmpdir) / "reconcile.sqlite3"
            odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                force_full=True,
                now=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
                db_path=db_path,
            )
            fake.carriers[0]["delivery_type"] = "cmc"
            fake.carriers[1]["delivery_type"] = "spare"

            result = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                now=datetime(2026, 7, 17, 10, 10, tzinfo=timezone.utc),
                db_path=db_path,
            )
            rows = odoo_reconcile_cache.load_cached_picking_rows(db_path=db_path)
            by_id = {row["odoo_picking_id"]: row for row in rows}

        self.assertEqual(result["refresh_kind"], "full")
        self.assertEqual(by_id[101]["source_slug"], "cmc")
        self.assertEqual(by_id[102]["source_slug"], "emtc")

    def test_environment_switch_forces_full_rebuild_and_rejects_other_env_cache(self):
        fake = FakeHttpQueries()
        production_config = self._config()
        production_config["odoo"] = {
            "active": "production",
            "environments": {
                **self._config()["odoo"]["environments"],
                "production": {
                    "base_url": "https://odoo.prod",
                    "api_token": "prod-token",
                    "app_key": "prod-key",
                    "app_secret": "prod-secret",
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir, self._patch_http(fake):
            db_path = Path(tmpdir) / "reconcile.sqlite3"
            first = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=self._config(),
                force_full=True,
                now=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
                db_path=db_path,
            )
            self.assertEqual(first["environment_signature"], "test|https://odoo.test")

            mismatch = odoo_reconcile_cache.load_cached_push_resolution_state(
                full_cfg=production_config, db_path=db_path
            )
            self.assertFalse(mismatch["available"])
            self.assertTrue(mismatch.get("environment_mismatch"))
            self.assertEqual(mismatch["tracking"], [])

            switched = odoo_reconcile_cache.refresh_reconcile_cache(
                full_cfg=production_config,
                now=datetime(2026, 7, 17, 10, 10, tzinfo=timezone.utc),
                db_path=db_path,
            )
            self.assertEqual(switched["refresh_kind"], "full")
            self.assertEqual(switched["generation"], 2)
            self.assertEqual(switched["environment_signature"], "production|https://odoo.prod")

            snapshot = odoo_reconcile_cache.load_cached_push_resolution_state(
                full_cfg=production_config, db_path=db_path
            )
            self.assertTrue(snapshot["available"])
            self.assertEqual([row["id"] for row in snapshot["tracking"]], [201, 202, 203])

            status = odoo_reconcile_cache.cache_status(full_cfg=production_config, db_path=db_path)
            self.assertEqual(status["environment_signature"], "production|https://odoo.prod")


if __name__ == "__main__":
    unittest.main()
