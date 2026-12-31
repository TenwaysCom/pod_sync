import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from console import instant_push
from odoo.push_pool import build_candidate_key


class InstantPushTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env_patcher = mock.patch.dict(
            os.environ, {"POD_SYNC_FILE_URL_SECRET": ""}
        )
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def _config_path(self, *, active="test", token="tok"):
        storage = self.root / "storage"
        storage.mkdir(parents=True, exist_ok=True)
        cfg = {
            "download": {"base_dir": str(storage)},
            "pod_sync": {"base_url": "https://pod.example/"},
            "odoo": {
                "enabled": True,
                "timeout_seconds": 30,
                "active": active,
                "environments": {
                    "test": {
                        "label": "测试",
                        "base_url": "http://odoo.test",
                        "api_token": token,
                        "app_key": "key",
                        "app_secret": "secret",
                    },
                    "production": {
                        "label": "正式",
                        "base_url": "https://odoo.prod",
                        "api_token": "",
                        "app_key": "",
                        "app_secret": "",
                    },
                },
            },
            "odoo_reconcile": {},
            "odoo_push": {
                "incremental_pool_enabled": True,
                "pool_path": str(self.root / "pool.sqlite3"),
                "completed_audit_hours": 168,
            },
        }
        path = self.root / "config.local.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path, storage

    def _prepare_cmc(self, storage, root_config):
        fname = "EU23710.png"
        local = storage / "CMC" / fname
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"%PDF-1.4 test")
        record = {
            "manifest_version": 1,
            "source": "onedrive",
            "warehouse": "CMC",
            "source_file_id": "cmc-file-1",
            "source_path": f"Tenways-CMC POD/{fname}",
            "file_name": fname,
            "source_modified_time": "2026-12-16T08:00:00Z",
            "downloaded_at": "2026-12-17T10:00:00Z",
            "source_url": "https://drive.example/source",
            "local_path": str(local),
        }
        manifest = storage / "_integrity" / "CMC" / "onedrive.jsonl"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
        row = {
            "id": 101,
            "site_code": "eu",
            "connector_id": "eu:cmc",
            "connector_code": "cmc",
            "warehouse": "CMC",
            "source_file_id": "cmc-file-1",
            "file_name": fname,
            "relative_path": f"CMC/{fname}",
            "source_url": "https://drive.example/source",
            "downloaded_at": datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc),
            "identified_key": "WCB2BOUT23710",
            "identified_key_type": "picking_name",
            "identified_keys": "WCB2BOUT23710",
            "identify_status": "ready",
            "manual_bind": False,
        }
        return record, row, local

    def _prepare_emtc(self, storage, root_config):
        fname = "2026-12-16_3SYZXG5597439.png"
        local = storage / "EMTC" / fname
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"%PDF-1.4 test")
        record = {
            "manifest_version": 1,
            "source": "gdrive",
            "warehouse": "EMTC",
            "source_file_id": "emtc-file-1",
            "source_path": f"EMTC/{fname}",
            "file_name": fname,
            "source_modified_time": "2026-12-16T09:00:00Z",
            "downloaded_at": "2026-12-17T11:00:00Z",
            "source_url": "https://drive.example/emtc-source",
            "local_path": str(local),
        }
        manifest = storage / "_integrity" / "EMTC" / "gdrive.jsonl"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
        row = {
            "id": 202,
            "site_code": "eu",
            "connector_id": "eu:emtc",
            "connector_code": "emtc",
            "warehouse": "EMTC",
            "source_file_id": "emtc-file-1",
            "file_name": fname,
            "relative_path": f"EMTC/{fname}",
            "source_url": "https://drive.example/emtc-source",
            "downloaded_at": datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc),
            "identified_key": "3SYZXG5597439",
            "identified_key_type": "tracking_number",
            "identified_keys": "3SYZXG5597439",
            "identify_status": "ready",
            "manual_bind": False,
        }
        return record, row, local

    def test_cmc_picking_unique_online_pushes_immediately(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_cmc(storage, cfg_path)
        with mock.patch.object(
            instant_push, "_has_local_sibling", return_value=False
        ), mock.patch.object(instant_push, "mark_file_pushed") as mark, mock.patch.object(
            instant_push, "insert_push_log"
        ) as log, mock.patch.object(
            instant_push, "_mark_pool_completed"
        ) as pool_mark, mock.patch.object(
            instant_push, "fetch_scope_pickings"
        ) as fetch_pickings, mock.patch.object(
            instant_push, "fetch_scope_trackings"
        ) as fetch_trackings, mock.patch.object(
            instant_push, "push_tracking"
        ) as push:
            fetch_pickings.return_value = [
                {
                    "id": 9001,
                    "name": "WCB2B/OUT/23710",
                    "delivery_type": "cmc",
                }
            ]
            push.return_value = {
                "_http_status": 200,
                "result": "updated",
                "tracking": {
                    "id": 501,
                    "picking": "WCB2B/OUT/23710",
                    "picking_id": 9001,
                },
                "picking_updated": True,
            }
            stats = instant_push.instant_push_rows(
                [row], config_path=str(cfg_path)
            )

        self.assertEqual(stats["success"], 1)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(stats["deferred"], 0)
        fetch_trackings.assert_not_called()
        fetch_pickings.assert_called_once()
        args, kwargs = fetch_pickings.call_args
        self.assertEqual(kwargs["delivery_type"], "cmc")
        self.assertEqual(kwargs["name"], "WCB2B/OUT/23710")
        push.assert_called_once()
        body = push.call_args.args[1]
        self.assertEqual(body["picking_name"], "WCB2BOUT23710")
        self.assertEqual(body["delivery_type"], "cmc")
        self.assertEqual(body["pod_time"], "2026-12-16 08:00:00")
        self.assertEqual(
            body["pod_link"], "https://pod.example/storage/files/CMC/EU23710.png"
        )
        self.assertNotIn("allow_create", body)
        mark.assert_called_once_with(101, "WCB2BOUT23710")
        log.assert_called_once()
        self.assertEqual(log.call_args.kwargs["trigger"], "instant")
        self.assertEqual(log.call_args.kwargs["status"], "pushed")
        self.assertEqual(log.call_args.kwargs["pod_file_id"], 101)
        pool_mark.assert_called_once()
        self.assertEqual(pool_mark.call_args.args[2], "pushed_tracking")

    def test_emtc_tracking_unique_online_pushes_immediately(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_emtc(storage, cfg_path)
        with mock.patch.object(
            instant_push, "_has_local_sibling", return_value=False
        ), mock.patch.object(instant_push, "mark_file_pushed") as mark, mock.patch.object(
            instant_push, "insert_push_log"
        ) as log, mock.patch.object(
            instant_push, "_mark_pool_completed"
        ) as pool_mark, mock.patch.object(
            instant_push, "fetch_scope_pickings"
        ) as fetch_pickings, mock.patch.object(
            instant_push, "fetch_scope_trackings"
        ) as fetch_trackings, mock.patch.object(
            instant_push, "push_tracking"
        ) as push:
            fetch_trackings.return_value = [
                {
                    "id": 77,
                    "tracking_number": "3SYZXG5597439",
                    "picking_id": 9001,
                    "picking_name": "WCB2B/OUT/23211",
                    "delivery_type": "spare",
                }
            ]
            push.return_value = {
                "_http_status": 200,
                "result": "created",
                "tracking": {
                    "id": 77,
                    "picking_id": 9001,
                    "picking": "WCB2B/OUT/23211",
                    "tracking_number": "3SYZXG5597439",
                },
            }
            stats = instant_push.instant_push_rows(
                [row], config_path=str(cfg_path)
            )

        self.assertEqual(stats["success"], 1)
        self.assertEqual(stats["created"], 1)
        fetch_pickings.assert_not_called()
        fetch_trackings.assert_called_once()
        args, kwargs = fetch_trackings.call_args
        self.assertEqual(kwargs["delivery_type"], "spare")
        self.assertEqual(kwargs["tracking"], "3SYZXG5597439")
        body = push.call_args.args[1]
        self.assertEqual(body["tracking_number"], "3SYZXG5597439")
        self.assertEqual(body["delivery_type"], "spare")
        self.assertEqual(body["pod_time"], "2026-12-16 09:00:00")
        self.assertNotIn("allow_create", body)
        self.assertNotIn("picking_name", body)
        mark.assert_called_once_with(202, "")
        self.assertEqual(log.call_args.kwargs["picking_name"], "WCB2B/OUT/23211")
        pool_mark.assert_called_once()

    def test_unchanged_response_counts_as_success(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_cmc(storage, cfg_path)
        with mock.patch.object(
            instant_push, "_has_local_sibling", return_value=False
        ), mock.patch.object(instant_push, "mark_file_pushed") as mark, mock.patch.object(
            instant_push, "insert_push_log"
        ), mock.patch.object(
            instant_push, "_mark_pool_completed"
        ) as pool_mark, mock.patch.object(
            instant_push, "fetch_scope_pickings"
        ) as fetch_pickings, mock.patch.object(
            instant_push, "push_tracking"
        ) as push:
            fetch_pickings.return_value = [
                {"id": 9001, "name": "WCB2B/OUT/23710", "delivery_type": "cmc"}
            ]
            push.return_value = {
                "_http_status": 200,
                "result": "unchanged",
                "tracking": {"id": 501, "picking": "WCB2B/OUT/23710"},
            }
            stats = instant_push.instant_push_rows(
                [row], config_path=str(cfg_path)
            )

        self.assertEqual(stats["success"], 1)
        self.assertEqual(stats["unchanged"], 1)
        mark.assert_called_once()
        pool_mark.assert_called_once()
        self.assertEqual(pool_mark.call_args.args[2], "skipped_same")

    def test_ambiguous_online_lookup_falls_back_to_scheduled(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_emtc(storage, cfg_path)
        with mock.patch.object(
            instant_push, "_has_local_sibling", return_value=False
        ), mock.patch.object(instant_push, "mark_file_pushed") as mark, mock.patch.object(
            instant_push, "insert_push_log"
        ) as log, mock.patch.object(
            instant_push, "_mark_pool_completed"
        ) as pool_mark, mock.patch.object(
            instant_push, "fetch_scope_trackings"
        ) as fetch_trackings, mock.patch.object(
            instant_push, "push_tracking"
        ) as push:
            fetch_trackings.return_value = [
                {"id": 1, "tracking_number": "3SYZXG5597439", "delivery_type": "spare"},
                {"id": 2, "tracking_number": "3SYZXG5597439", "delivery_type": "spare"},
            ]
            stats = instant_push.instant_push_rows(
                [row], config_path=str(cfg_path)
            )

        self.assertEqual(stats["success"], 0)
        self.assertEqual(stats["deferred"], 1)
        push.assert_not_called()
        mark.assert_not_called()
        log.assert_not_called()
        pool_mark.assert_not_called()

    def test_not_found_or_wrong_delivery_type_falls_back(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_emtc(storage, cfg_path)
        with mock.patch.object(
            instant_push, "_has_local_sibling", return_value=False
        ), mock.patch.object(instant_push, "mark_file_pushed") as mark, mock.patch.object(
            instant_push, "insert_push_log"
        ), mock.patch.object(
            instant_push, "fetch_scope_trackings"
        ) as fetch_trackings, mock.patch.object(
            instant_push, "push_tracking"
        ) as push:
            fetch_trackings.return_value = [
                {"id": 1, "tracking_number": "3SYZXG5597439", "delivery_type": "cmc"}
            ]
            stats = instant_push.instant_push_rows(
                [row], config_path=str(cfg_path)
            )

        self.assertEqual(stats["deferred"], 1)
        push.assert_not_called()
        mark.assert_not_called()

    def test_odoo_rejection_falls_back_without_state_changes(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_cmc(storage, cfg_path)
        for response in (
            {"_http_status": 404, "result": "not_found"},
            {"_http_status": 409, "result": "ambiguous"},
            {"_http_status": 409, "result": "create_not_allowed"},
            {"_http_status": 500, "result": "write_failed"},
            {"_http_status": 401, "error": "unauthorized"},
        ):
            with self.subTest(response=response):
                with mock.patch.object(
                    instant_push, "_has_local_sibling", return_value=False
                ), mock.patch.object(instant_push, "mark_file_pushed") as mark, mock.patch.object(
                    instant_push, "insert_push_log"
                ) as log, mock.patch.object(
                    instant_push, "_mark_pool_completed"
                ) as pool_mark, mock.patch.object(
                    instant_push, "fetch_scope_pickings"
                ) as fetch_pickings, mock.patch.object(
                    instant_push, "push_tracking"
                ) as push:
                    fetch_pickings.return_value = [
                        {
                            "id": 9001,
                            "name": "WCB2B/OUT/23710",
                            "delivery_type": "cmc",
                        }
                    ]
                    push.return_value = response
                    stats = instant_push.instant_push_rows(
                        [row], config_path=str(cfg_path)
                    )
                self.assertEqual(stats["success"], 0)
                self.assertEqual(stats["deferred"], 1)
                mark.assert_not_called()
                log.assert_not_called()
                pool_mark.assert_not_called()

    def test_push_exception_falls_back(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_cmc(storage, cfg_path)
        with mock.patch.object(
            instant_push, "_has_local_sibling", return_value=False
        ), mock.patch.object(instant_push, "mark_file_pushed") as mark, mock.patch.object(
            instant_push, "fetch_scope_pickings"
        ) as fetch_pickings, mock.patch.object(
            instant_push, "push_tracking", side_effect=RuntimeError("boom")
        ):
            fetch_pickings.return_value = [
                {"id": 9001, "name": "WCB2B/OUT/23710", "delivery_type": "cmc"}
            ]
            stats = instant_push.instant_push_rows(
                [row], config_path=str(cfg_path)
            )
        self.assertEqual(stats["deferred"], 1)
        mark.assert_not_called()

    def test_sibling_or_unsupported_rows_are_left_to_pool(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_cmc(storage, cfg_path)
        westerman = dict(row, id=303, connector_id="eu:westerman", connector_code="westerman")
        manual = dict(row, id=304, manual_bind=True)
        multi = dict(row, id=305, identified_keys="WCB2BOUT23710|WCB2BOUT23711")
        with mock.patch.object(
            instant_push, "_has_local_sibling", return_value=True
        ), mock.patch.object(instant_push, "fetch_scope_pickings") as fetch_pickings, mock.patch.object(
            instant_push, "push_tracking"
        ) as push:
            stats = instant_push.instant_push_rows(
                [row, westerman, manual, multi], config_path=str(cfg_path)
            )
        self.assertEqual(stats["success"], 0)
        self.assertEqual(stats["skipped"], 4)
        self.assertEqual(stats["eligible"], 0)
        fetch_pickings.assert_not_called()
        push.assert_not_called()

    def test_environment_not_ready_defers_everything(self):
        cfg_path, storage = self._config_path(active="production")
        _record, row, _local = self._prepare_cmc(storage, cfg_path)
        with mock.patch.object(instant_push, "fetch_scope_pickings") as fetch_pickings, mock.patch.object(
            instant_push, "push_tracking"
        ) as push:
            stats = instant_push.instant_push_rows(
                [row], config_path=str(cfg_path)
            )
        self.assertEqual(stats["deferred"], 1)
        self.assertEqual(stats["success"], 0)
        fetch_pickings.assert_not_called()
        push.assert_not_called()

    def test_missing_manifest_uses_row_fallback_without_pool_mark(self):
        cfg_path, storage = self._config_path()
        _record, row, _local = self._prepare_cmc(storage, cfg_path)
        row = dict(row, source_file_id="missing-manifest-id")
        with mock.patch.object(
            instant_push, "_has_local_sibling", return_value=False
        ), mock.patch.object(instant_push, "mark_file_pushed") as mark, mock.patch.object(
            instant_push, "insert_push_log"
        ), mock.patch.object(
            instant_push, "_mark_pool_completed"
        ) as pool_mark, mock.patch.object(
            instant_push, "fetch_scope_pickings"
        ) as fetch_pickings, mock.patch.object(
            instant_push, "push_tracking"
        ) as push:
            fetch_pickings.return_value = [
                {"id": 9001, "name": "WCB2B/23710", "delivery_type": "cmc"}
            ]
            push.return_value = {
                "_http_status": 200,
                "result": "updated",
                "tracking": {"id": 501, "picking": "WCB2B/OUT/23710"},
            }
            stats = instant_push.instant_push_rows(
                [row], config_path=str(cfg_path)
            )
        self.assertEqual(stats["success"], 1)
        body = push.call_args.args[1]
        self.assertEqual(body["pod_time"], "2026-12-17 10:00:00")
        mark.assert_called_once_with(101, "WCB2BOUT23710")
        pool_mark.assert_not_called()

    def test_build_item_from_manifest_matches_identified_key(self):
        cfg_path, storage = self._config_path()
        record, row, local = self._prepare_cmc(storage, cfg_path)
        item, manifest_backed = instant_push._build_item(
            row,
            instant_push.INSTANT_CONNECTORS["cmc"],
            record,
            storage,
        )
        self.assertTrue(manifest_backed)
        self.assertEqual(item["preferred_key_type"], "picking_name")
        self.assertEqual(item["preferred_key"], "WCB2BOUT23710")
        self.assertEqual(item["local_path"], str(local))
        self.assertEqual(item["source_modified_at"], "2026-12-16T08:00:00Z")

    def test_mark_pool_completed_updates_pool_state(self):
        cfg_path, storage = self._config_path()
        record, row, _local = self._prepare_cmc(storage, cfg_path)
        item, manifest_backed = instant_push._build_item(
            row,
            instant_push.INSTANT_CONNECTORS["cmc"],
            record,
            storage,
        )
        self.assertTrue(manifest_backed)
        full_cfg = instant_push.load_config(str(cfg_path))
        instant_push._mark_pool_completed(
            full_cfg, item, "pushed_tracking", config_path=str(cfg_path)
        )
        conn = sqlite3.connect(self.root / "pool.sqlite3")
        pool_row = conn.execute(
            "SELECT candidate_key, state, last_status, next_attempt_at, completed_at "
            "FROM odoo_push_pool"
        ).fetchone()
        meta = dict(conn.execute("SELECT key, value FROM odoo_push_pool_meta"))
        conn.close()
        self.assertEqual(
            pool_row[0],
            build_candidate_key("cmc", "picking_name", "WCB2B/OUT/23710"),
        )
        self.assertEqual(pool_row[1], "completed")
        self.assertEqual(pool_row[2], "pushed_tracking")
        self.assertIsNotNone(pool_row[4])
        next_attempt = datetime.fromisoformat(pool_row[3].replace("Z", "+00:00"))
        self.assertGreater(next_attempt, datetime.now(timezone.utc) + timedelta(days=6))
        self.assertEqual(meta.get("current_generation"), "instant")

    def test_summary_text(self):
        stats = instant_push._fresh_stats()
        stats.update(success=2, created=1, updated=1, deferred=3, skipped=1)
        text = instant_push.summarize_instant_push(stats)
        self.assertEqual(
            text,
            "；即时回写 Odoo：成功 2 条（新写 1，覆盖 1，未变 0），回退定时 4 条",
        )
        self.assertEqual(instant_push.summarize_instant_push({}), "")


if __name__ == "__main__":
    unittest.main()
