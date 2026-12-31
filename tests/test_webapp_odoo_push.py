import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from odoo import push as odoo_push
from odoo.platform import OdooPlatformError
from odoo.push_pool import build_candidate_key


class OdooPushTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.pod_dir = self.root / "pod"
        (self.pod_dir / "CMC").mkdir(parents=True)
        self.local_file = self.pod_dir / "CMC" / "proof.pdf"
        self.local_file.write_bytes(b"%PDF-1.4\nproof\n")
        self.payload_path = self.root / "payload.json"
        self.lock_path = self.root / "push.lock"
        self.target_url = "https://pod.test/storage/files/CMC/proof.pdf"

    def _config(self, *, odoo_enabled=True):
        return {
            "download": {"base_dir": str(self.pod_dir)},
            "pod_sync": {"base_url": "https://pod.test"},
            "odoo": {
                "enabled": odoo_enabled,
                "active": "test",
                "timeout_seconds": 30,
                "environments": {
                    "test": {
                        "label": "测试",
                        "base_url": "https://odoo.test",
                        "api_token": "pod-token",
                        "app_key": "app-key",
                        "app_secret": "app-secret",
                    },
                    "production": {
                        "label": "正式",
                        "base_url": "https://prod.odoo.test",
                        "api_token": "prod-token",
                        "app_key": "prod-key",
                        "app_secret": "prod-secret",
                    },
                },
            },
            "odoo_push": {
                "incremental_pool_enabled": True,
                "pool_path": str(self.root / "push_pool.sqlite3"),
                "batch_limit": 100,
                "lease_seconds": 60,
                "not_found_retry_hours": 1,
                "review_retry_hours": 1,
                "completed_audit_hours": 1,
                "retry_base_seconds": 60,
                "retry_max_seconds": 600,
            },
            "odoo_reconcile": {
                "incremental_overlap_seconds": 0,
                "full_refresh_interval_hours": 168,
            },
            "westerman_api": {
                "enabled": False,
                "carrier_delivery_type": "westman",
                "pool_path": str(self.root / "missing_westerman_pool.sqlite3"),
            },
        }

    def _write_payload(self, items, *, job_id="job-1"):
        payload = {
            "job_id": job_id,
            "generated_at": "2026-07-17T10:00:00Z",
            "items": items,
        }
        self.payload_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        return str(self.payload_path)

    def _item(
        self,
        *,
        key_type="tracking_number",
        key="TN1",
        source="CMC",
        source_type="onedrive",
        file_name="proof.pdf",
        modified="2026-07-17T09:00:00Z",
        **extra,
    ):
        item = {
            "payload_item_id": f"item-{source}-{key_type}-{key}",
            "document_uid": f"doc-{source}-{key_type}-{key}",
            "source_name": source,
            "source_type": source_type,
            "file_name": file_name,
            "local_path": str(self.local_file),
            "file_url": "https://source.example/proof.pdf",
            "source_modified_at": modified,
            "preferred_key_type": key_type,
            "preferred_key": key,
            "identifier_status": "ready",
        }
        if key_type == "tracking_number":
            item["primary_tracking_number"] = key
        elif key_type == "picking_name":
            item["primary_picking_name"] = key
        item.update(extra)
        return item

    @staticmethod
    def _picking(
        record_id,
        name,
        *,
        source="cmc",
        tracking_number="",
    ):
        return {
            "id": record_id,
            "name": name,
            "tracking_number": tracking_number,
            "source_slug": source,
            "carrier_delivery_type": "",
        }

    @staticmethod
    def _tracking(
        record_id,
        picking_id,
        *,
        source="cmc",
        tracking_number="",
        pod_link="",
        pod_time="",
        pod_state="",
        api_state="",
        picking_name="",
    ):
        return {
            "id": record_id,
            "tracking_number": tracking_number,
            "picking_id": picking_id,
            "pod_link": pod_link,
            "pod_time": pod_time,
            "pod_state": pod_state,
            "api_state": api_state,
            "source_slug": source,
            "picking_name": picking_name,
        }

    def _snapshot(self, *, pickings=(), tracking=()):
        return {
            "available": True,
            "generation": 1,
            "cache_epoch": "epoch-1",
            "last_success_at": "2026-07-17T09:00:00Z",
            "pickings": list(pickings),
            "tracking": list(tracking),
        }

    @staticmethod
    def _response(result, *, status=200, **extra):
        body = {"result": result}
        if status in {200} and result in {"created", "updated", "unchanged"}:
            body.setdefault(
                "tracking",
                {
                    "id": 9001,
                    "tracking_number": "TN1",
                    "picking": "WCB2B/OUT/001",
                    "picking_id": 101,
                },
            )
        body.update(extra)
        body["_http_status"] = status
        return body

    def test_provider_delivery_type_resolution_uses_defaults_override_and_unknown_compatibility(self):
        self.assertEqual(
            odoo_push._payload_expected_delivery_type(
                {}, {"source_name": "EMTC", "source_type": "gdrive"}
            ),
            "spare",
        )
        self.assertEqual(
            odoo_push._payload_expected_delivery_type(
                {
                    "odoo_reconcile": {
                        "source_delivery_types": {"cmc": "cmc_custom"}
                    }
                },
                {"source_name": "CMC", "source_type": "onedrive"},
            ),
            "cmc_custom",
        )
        self.assertIsNone(
            odoo_push._payload_expected_delivery_type(
                {}, {"source_name": "Legacy custom source"}
            )
        )

    def test_http_tracking_body_sends_delivery_type_or_allow_create_rules(self):
        cfg = self._config()
        cases = [
            (
                self._item(key="TN-CMC", source="CMC", source_type="onedrive"),
                {"delivery_type": "cmc"},
            ),
            (
                self._item(key="TN-EMTC", source="EMTC", source_type="gdrive"),
                {"delivery_type": "spare"},
            ),
            (
                self._item(
                    key="WDB2BOUT001",
                    key_type="picking_name",
                    source="Westerman",
                    source_type="westerman_api",
                ),
                {"delivery_type": "westman"},
            ),
            (
                self._item(
                    key="WBB2BOUT001",
                    key_type="picking_name",
                    source="Burger",
                    source_type="burger_api",
                ),
                {"allow_create": True},
            ),
        ]
        for item, expected in cases:
            with self.subTest(source=item["source_name"]):
                body, error = odoo_push._http_tracking_body(cfg, item)
                self.assertIsNone(error)
                self.assertEqual(body["pod_link"], self.target_url)
                self.assertEqual(body["pod_time"], "2026-07-17 09:00:00")
                for key, value in expected.items():
                    self.assertEqual(body.get(key), value)
                if "delivery_type" in expected:
                    self.assertNotIn("allow_create", body)
                else:
                    self.assertNotIn("delivery_type", body)

        body, error = odoo_push._http_tracking_body(
            cfg, self._item(source="Legacy", source_type="custom")
        )
        self.assertEqual(body, {})
        self.assertEqual(error, "missing delivery_type")

    def test_http_detail_from_response_maps_platform_statuses(self):
        cfg = self._config()
        item = self._item(key="TN1")
        body, _ = odoo_push._http_tracking_body(cfg, item)
        cases = [
            (self._response("created"), "created_tracking", False),
            (self._response("updated"), "pushed_tracking", False),
            (self._response("unchanged"), "skipped_same", False),
            (self._response("ambiguous", status=409, tracking_ids=[1, 2]), "multiple_tracking_matches", False),
            (self._response("create_not_allowed", status=409), "needs_review", False),
            (self._response("not_found", status=404), "tracking_not_found", True),
            (self._response("write_failed", status=500), "failed", True),
        ]
        for response, status, retryable in cases:
            with self.subTest(result=response.get("result")):
                detail = odoo_push._http_detail_from_response(item, body, response)
                self.assertEqual(detail["status"], status)
                self.assertEqual(detail["retryable"], retryable)
                self.assertEqual(detail["transport"], "http")

    def test_resolve_push_file_url_uses_local_path_and_never_source_link(self):
        cfg = self._config()
        url, error, source = odoo_push.resolve_push_file_url(
            cfg,
            local_path=str(self.local_file),
            source_file_url="https://source.example/raw.pdf",
        )
        self.assertEqual(url, self.target_url)
        self.assertIsNone(error)
        self.assertEqual(source, "local")

        url, error, source = odoo_push.resolve_push_file_url(
            cfg,
            local_path=str(self.pod_dir / "missing.pdf"),
            source_file_url="https://source.example/raw.pdf",
        )
        self.assertEqual(url, "")
        self.assertEqual(source, "missing_local")
        self.assertIn("does not exist", error)

    def test_signed_local_url_reaches_http_body_but_is_redacted_from_public_result(self):
        cfg = self._config()
        cfg["pod_sync"]["file_url_secret"] = "s" * 40
        item = self._item(key="TN1")
        payload_path = self._write_payload([item])
        captured = {}

        def fake_push(_full_cfg, body):
            captured["body"] = body
            return self._response("created")

        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch("odoo.platform.push_tracking", side_effect=fake_push):
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
            )

        sent_url = captured["body"]["pod_link"]
        self.assertIn("?token=", sent_url)
        self.assertNotIn("[REDACTED]", sent_url)
        self.assertIn("token=[REDACTED]", result["details"][0]["file_url"])

    def test_push_payload_dry_run_builds_http_request_without_calling_odoo(self):
        cfg = self._config()
        payload_path = self._write_payload([self._item(key="TN1")])
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch("odoo.platform.push_tracking") as push_mock:
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
                dry_run=True,
            )

        push_mock.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertEqual(result["details"][0]["status"], "dry_run_tracking")
        self.assertEqual(result["details"][0]["request"]["delivery_type"], "cmc")

    def test_push_payload_reports_created_not_found_ambiguous_and_failed(self):
        cfg = self._config()
        items = [
            self._item(key="TN-CREATED", source="CMC"),
            self._item(key="TN-NOTFOUND", source="EMTC", source_type="gdrive"),
            self._item(key="TN-AMBIG", source="EMTC", source_type="gdrive"),
            self._item(key="TN-REVIEW", source="CMC"),
            self._item(key="TN-FAILED", source="CMC"),
        ]
        payload_path = self._write_payload(items)

        def fake_push(_full_cfg, body):
            key = body["tracking_number"]
            if key == "TN-AMBIG":
                return self._response("ambiguous", status=409, tracking_ids=[1, 2])
            if key == "TN-REVIEW":
                return self._response("create_not_allowed", status=409)
            if key == "TN-FAILED":
                return self._response("write_failed", status=500)
            if key == "TN-NOTFOUND":
                return self._response("not_found", status=404)
            return self._response("created")

        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch("odoo.platform.push_tracking", side_effect=fake_push):
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
            )

        self.assertEqual(result["total"], 5)
        self.assertEqual(result["tracking_pushed"], 1)
        self.assertEqual(result["tracking_not_found"], 1)
        self.assertEqual(result["ambiguous"], 1)
        self.assertEqual(result["needs_review"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["ok"])
        self.assertEqual(result["business_status"], "attention")
        statuses = {detail["key_value"]: detail["status"] for detail in result["details"]}
        self.assertEqual(statuses["TN-CREATED"], "created_tracking")
        self.assertEqual(statuses["TN-NOTFOUND"], "tracking_not_found")
        self.assertEqual(statuses["TN-AMBIG"], "multiple_tracking_matches")
        self.assertEqual(statuses["TN-REVIEW"], "needs_review")
        self.assertEqual(statuses["TN-FAILED"], "failed")

    def test_push_payload_reports_failed_when_every_item_fails(self):
        cfg = self._config()
        payload_path = self._write_payload(
            [self._item(key="TN1"), self._item(key="TN2")]
        )
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch(
                "odoo.platform.push_tracking",
                side_effect=RuntimeError("temporary HTTP failure"),
            ) as push_mock:
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
            )

        self.assertEqual(push_mock.call_count, 2)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["ok"])
        self.assertTrue(all(detail["retryable"] for detail in result["details"]))

    def test_push_payload_returns_structured_failure_for_disabled_or_unconfigured_target(self):
        payload_path = self._write_payload([self._item(key="TN1")])
        disabled = self._config(odoo_enabled=False)
        with mock.patch.object(odoo_push, "load_config", return_value=disabled), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path):
            result = odoo_push.push_payload(
                config_path="config.local.json", payload_path=payload_path
            )
        self.assertFalse(result["ok"])
        self.assertIn("disabled", result["error"])

        unconfigured = self._config()
        unconfigured["odoo"]["environments"]["test"]["base_url"] = ""
        with mock.patch.object(odoo_push, "load_config", return_value=unconfigured), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path):
            result = odoo_push.push_payload(
                config_path="config.local.json", payload_path=payload_path
            )
        self.assertFalse(result["ok"])
        self.assertIn("missing base_url", result["error"])

        bad_payload = self.root / "bad.json"
        bad_payload.write_text("{not-json", encoding="utf-8")
        with mock.patch.object(odoo_push, "load_config", return_value=self._config()), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path):
            result = odoo_push.push_payload(
                config_path="config.local.json", payload_path=str(bad_payload)
            )
        self.assertIn("JSONDecodeError", result["error"])

    def test_push_single_item_uses_http_api_and_updates_index(self):
        cfg = self._config()
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch("odoo.platform.push_tracking") as push_mock, \
            mock.patch.object(odoo_push, "_record_successful_single_push_in_index") as index_mock:
            push_mock.return_value = self._response("updated")
            result = odoo_push.push_single_item(
                config_path="config.local.json",
                match_key="TN1",
                match_key_type="tracking_number",
                file_url="https://source.example/proof.pdf",
                local_path=str(self.local_file),
                source_name="CMC",
            )

        push_mock.assert_called_once()
        body = push_mock.call_args.args[1]
        self.assertEqual(
            body,
            {
                "pod_link": self.target_url,
                "tracking_number": "TN1",
                "delivery_type": "cmc",
            },
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "pushed_tracking")
        self.assertEqual(result["target_id"], 9001)
        self.assertEqual(result["target_model"], "stock.tracking")
        index_mock.assert_called_once()
        self.assertEqual(index_mock.call_args.kwargs["picking_id"], 101)

    def test_push_single_item_maps_not_found_ambiguous_and_platform_errors(self):
        cfg = self._config()
        cases = [
            (
                self._response("not_found", status=404),
                "not_found",
                False,
                True,
            ),
            (
                self._response("ambiguous", status=409, tracking_ids=[1, 2]),
                "multiple_tracking_matches",
                False,
                False,
            ),
            (
                self._response("create_not_allowed", status=409),
                "needs_review",
                False,
                False,
            ),
            (
                OdooPlatformError("Odoo HTTP request failed: timeout", status_code=0),
                "failed",
                False,
                True,
            ),
        ]
        for response, status, ok, retryable in cases:
            with self.subTest(status=status):
                side_effect = response if isinstance(response, Exception) else None
                return_value = None if side_effect else response
                with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
                    mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
                    mock.patch(
                        "odoo.platform.push_tracking",
                        side_effect=side_effect,
                        return_value=return_value,
                    ), \
                    mock.patch.object(odoo_push, "_record_successful_single_push_in_index"):
                    result = odoo_push._push_single_item_unlocked(
                        config_path="config.local.json",
                        match_key="TN1",
                        match_key_type="tracking_number",
                        file_url="https://source.example/proof.pdf",
                        local_path=str(self.local_file),
                        source_name="CMC",
                    )
                self.assertEqual(result["status"], status)
                self.assertEqual(result["ok"], ok)
                self.assertEqual(result["retryable"], retryable)

    def test_push_single_item_rejects_westerman_pool_bypass(self):
        cfg = self._config()
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch("odoo.platform.push_tracking") as push_mock:
            result = odoo_push._push_single_item_unlocked(
                config_path="config.local.json",
                match_key="WDB2B/OUT/001",
                match_key_type="picking_name",
                file_url="https://source.example/proof.pdf",
                local_path=str(self.local_file),
                source_name="Westerman",
            )

        push_mock.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["error_code"], "WESTERMAN_SINGLE_PUSH_REQUIRES_POOL_PAYLOAD"
        )

    def test_push_single_item_dry_run_and_incomplete_delivery_type(self):
        cfg = self._config()
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch("odoo.platform.push_tracking") as push_mock:
            dry_run = odoo_push._push_single_item_unlocked(
                config_path="config.local.json",
                match_key="TN1",
                match_key_type="tracking_number",
                file_url="https://source.example/proof.pdf",
                local_path=str(self.local_file),
                source_name="CMC",
                dry_run=True,
            )
            unknown = odoo_push._push_single_item_unlocked(
                config_path="config.local.json",
                match_key="TN1",
                match_key_type="tracking_number",
                file_url="https://source.example/proof.pdf",
                local_path=str(self.local_file),
                source_name="Legacy",
            )

        push_mock.assert_not_called()
        self.assertEqual(dry_run["status"], "dry_run_tracking")
        self.assertEqual(dry_run["request"]["delivery_type"], "cmc")
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["status"], "skipped")
        self.assertEqual(unknown["error"], "missing delivery_type")

    def test_push_payload_serializes_concurrent_jobs(self):
        active = 0
        max_active = 0
        counter_lock = threading.Lock()

        def fake_push(**_kwargs):
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with counter_lock:
                active -= 1
            return {"ok": True}

        with mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch.object(odoo_push, "_push_payload_unlocked", side_effect=fake_push):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [
                    executor.submit(
                        odoo_push.push_payload,
                        config_path="config.local.json",
                        payload_path=str(self.payload_path),
                    )
                    for _ in range(2)
                ]
                for future in futures:
                    future.result()

        self.assertEqual(max_active, 1)

    def test_single_and_batch_push_share_the_same_serialization_lock(self):
        active = 0
        max_active = 0
        counter_lock = threading.Lock()

        def fake_call(*_args, **_kwargs):
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with counter_lock:
                active -= 1
            return {"ok": True}

        with mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch.object(odoo_push, "_push_payload_unlocked", side_effect=fake_call), \
            mock.patch.object(odoo_push, "_push_single_item_unlocked", side_effect=fake_call):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [
                    executor.submit(
                        odoo_push.push_payload,
                        config_path="config.local.json",
                        payload_path=str(self.payload_path),
                    ),
                    executor.submit(
                        odoo_push.push_single_item,
                        config_path="config.local.json",
                        match_key="TN1",
                        match_key_type="tracking_number",
                        file_url="https://source.example/proof.pdf",
                        local_path=str(self.local_file),
                    ),
                ]
                for future in futures:
                    future.result()

        self.assertEqual(max_active, 1)

    def test_coalesces_duplicate_documents_before_limit(self):
        cfg = self._config()
        items = [
            self._item(
                key="TN-DUP", source="CMC", file_name="old.pdf",
                modified="2026-07-17T08:00:00Z",
            ),
            self._item(
                key="TN-DUP", source="CMC", file_name="new.pdf",
                modified="2026-07-17T09:00:00Z",
            ),
            self._item(
                key="TN-OTHER", source="CMC", file_name="other.pdf",
                modified="2026-07-17T08:30:00Z",
            ),
        ]
        payload_path = self._write_payload(items)
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch(
                "odoo.platform.push_tracking",
                return_value=self._response("created"),
            ) as push_mock:
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
                limit=1,
            )

        self.assertEqual(push_mock.call_count, 1)
        self.assertEqual(result["eligible_document_count"], 3)
        self.assertEqual(result["selected_target_count"], 2)
        self.assertEqual(result["coalesced_count"], 1)
        self.assertEqual(result["total"], 1)
        superseded = [
            detail for detail in result["details"] if detail["status"] == "superseded"
        ]
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0]["selected_file_name"], "new.pdf")
        self.assertEqual(
            superseded[0]["reason"], "coalesced_duplicate_odoo_target"
        )

    def test_cross_source_conflict_requires_manual_review(self):
        cfg = self._config()
        items = [
            self._item(key="SHARED", source="CMC", source_type="onedrive"),
            self._item(key="SHARED", source="EMTC", source_type="gdrive"),
        ]
        payload_path = self._write_payload(items)
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch("odoo.platform.push_tracking") as push_mock:
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
            )

        push_mock.assert_not_called()
        self.assertEqual(result["ambiguous"], 1)
        self.assertEqual(result["cross_source_conflict_count"], 1)
        self.assertEqual(result["business_status"], "attention")
        self.assertEqual(result["details"][0]["status"], "cross_source_conflict")
        self.assertEqual(
            result["details"][0]["conflict_providers"], ["cmc", "emtc"]
        )

    def test_source_filter_and_excluded_source_types_apply_before_coalescing(self):
        cfg = self._config()
        items = [
            self._item(key="SHARED", source="CMC", source_type="onedrive"),
            self._item(key="SHARED", source="EMTC", source_type="gdrive"),
        ]
        payload_path = self._write_payload(items)
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch(
                "odoo.platform.push_tracking",
                return_value=self._response("created"),
            ) as push_mock:
            filtered = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
                source_filter="CMC",
            )
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["ambiguous"], 0)
        self.assertEqual(push_mock.call_args.args[1]["delivery_type"], "cmc")

        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch(
                "odoo.platform.push_tracking",
                return_value=self._response("created"),
            ) as push_mock:
            excluded = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
                excluded_source_types={"gdrive"},
            )
        self.assertEqual(excluded["source_excluded"], 1)
        self.assertEqual(excluded["total"], 1)
        self.assertEqual(push_mock.call_args.args[1]["delivery_type"], "cmc")

    def test_missing_only_skips_only_complete_cached_exact_url(self):
        cfg = self._config()
        items = [
            self._item(key="TN-EXACT", source="CMC"),
            self._item(key="TN-UPDATE", source="CMC"),
            self._item(key="TN-REPAIR", source="CMC"),
        ]
        payload_path = self._write_payload(items)
        snapshot = self._snapshot(
            pickings=[
                self._picking(101, "WCB2B/OUT/001", source="cmc", tracking_number="TN-EXACT"),
                self._picking(102, "WCB2B/OUT/002", source="cmc", tracking_number="TN-UPDATE"),
                self._picking(103, "WCB2B/OUT/003", source="cmc", tracking_number="TN-REPAIR"),
            ],
            tracking=[
                self._tracking(
                    201, 101, source="cmc", tracking_number="TN-EXACT",
                    pod_link=self.target_url, pod_time="2026-07-17 09:00:00",
                    pod_state="pod", api_state="completed",
                ),
                self._tracking(
                    202, 102, source="cmc", tracking_number="TN-UPDATE",
                    pod_link="https://other.example/old.pdf",
                    pod_time="2026-07-17 08:00:00",
                    pod_state="pod", api_state="completed",
                ),
                self._tracking(
                    203, 103, source="cmc", tracking_number="TN-REPAIR",
                    pod_link=self.target_url,
                ),
            ],
        )
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch("odoo.reconcile_cache.refresh_reconcile_cache"), \
            mock.patch(
                "odoo.reconcile_cache.load_cached_push_resolution_state",
                return_value=snapshot,
            ), \
            mock.patch(
                "odoo.platform.push_tracking",
                return_value=self._response("updated"),
            ) as push_mock:
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
                missing_only=True,
            )

        pushed_keys = [call.args[1]["tracking_number"] for call in push_mock.call_args_list]
        self.assertEqual(pushed_keys, ["TN-UPDATE", "TN-REPAIR"])
        self.assertEqual(result["skipped_existing"], 1)
        self.assertEqual(result["total"], 2)

    def test_preflight_classifies_cache_resolution_states(self):
        cfg = self._config()
        items = [
            self._item(key="TN-EXACT", source="CMC"),
            self._item(key="TN-UPD", source="CMC"),
            self._item(key="TN-REP", source="CMC"),
            self._item(key="TN-MULTI", source="CMC"),
            self._item(key="WCB2BOUT001", key_type="picking_name", source="CMC"),
            self._item(key="WCB2BOUT002", key_type="picking_name", source="CMC"),
            self._item(key="WCB2BOUT003", key_type="picking_name", source="CMC"),
            self._item(key="WCB2BOUT004", key_type="picking_name", source="CMC"),
            self._item(
                key="WBB2BOUT001",
                key_type="picking_name",
                source="Burger",
                source_type="burger_api",
            ),
            self._item(key="TN-MISSING", source="EMTC", source_type="gdrive"),
            self._item(key="LEGACY-1", source="Legacy", source_type="custom"),
            self._item(key="", source="CMC"),
        ]
        payload_path = self._write_payload(items)
        snapshot = self._snapshot(
            pickings=[
                self._picking(101, "WCB2B/OUT/001", source="cmc"),
                self._picking(102, "WCB2B/OUT/002", source="cmc"),
                self._picking(103, "WCB2B/OUT/003", source="cmc"),
                self._picking(104, "WCB2B/OUT/004", source="cmc"),
            ],
            tracking=[
                self._tracking(
                    201, 110, source="cmc", tracking_number="TN-EXACT",
                    pod_link=self.target_url, pod_time="2026-07-17 09:00:00",
                    pod_state="pod", api_state="completed",
                ),
                self._tracking(
                    202, 111, source="cmc", tracking_number="TN-UPD",
                    pod_link="https://other.example/old.pdf",
                ),
                self._tracking(
                    203, 112, source="cmc", tracking_number="TN-REP",
                    pod_link=self.target_url,
                ),
                self._tracking(
                    204, 113, source="cmc", tracking_number="TN-MULTI",
                ),
                self._tracking(
                    205, 114, source="cmc", tracking_number="TN-MULTI",
                ),
                self._tracking(
                    220, 101, source="cmc", tracking_number="TN-PICK1",
                    pod_link="https://other.example/old.pdf",
                    picking_name="WCB2B/OUT/001",
                ),
                self._tracking(
                    206, 102, source="cmc", tracking_number="TN-PICK2",
                    pod_link=self.target_url, pod_time="2026-07-17 09:00:00",
                    pod_state="pod", api_state="completed",
                    picking_name="WCB2B/OUT/002",
                ),
                self._tracking(
                    207, 103, source="cmc", tracking_number="TN-PICK3A",
                    picking_name="WCB2B/OUT/003",
                ),
                self._tracking(
                    208, 103, source="cmc", tracking_number="TN-PICK3B",
                    picking_name="WCB2B/OUT/003",
                ),
            ],
        )
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch("odoo.reconcile_cache.refresh_reconcile_cache") as refresh_mock, \
            mock.patch(
                "odoo.reconcile_cache.load_cached_push_resolution_state",
                return_value=snapshot,
            ):
            result = odoo_push._preflight_payload_unredacted(
                config_path="config.local.json",
                payload_path=payload_path,
                limit=2,
            )

        refresh_mock.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 12)
        self.assertEqual(result["already_has_pod_count"], 2)
        self.assertEqual(result["not_found_count"], 1)
        self.assertEqual(result["invalid_count"], 1)
        self.assertEqual(result["manual_review_count"], 3)
        self.assertEqual(result["ready_to_push_count"], 5)
        self.assertEqual(result["selected_for_run_count"], 2)

        already = {item["key_value"] for item in result["already_has_pod"]}
        self.assertEqual(already, {"TN-EXACT", "WCB2B/OUT/002"})
        ready = {item["key_value"]: item["status"] for item in result["ready_to_push"]}
        self.assertEqual(ready["TN-UPD"], "ready_update_tracking")
        self.assertEqual(ready["TN-REP"], "ready_repair_tracking")
        self.assertEqual(ready["WCB2B/OUT/001"], "ready_update_tracking")
        self.assertEqual(ready["WBB2B/OUT/001"], "pending_remote_lookup")
        self.assertEqual(ready["LEGACY-1"], "pending_remote_lookup")
        review = {item["key_value"]: item["status"] for item in result["manual_review"]}
        self.assertEqual(review["TN-MULTI"], "multiple_tracking_matches")
        self.assertEqual(review["WCB2B/OUT/003"], "multiple_tracking_records")
        self.assertEqual(review["WCB2B/OUT/004"], "needs_review")
        self.assertEqual(result["not_found"][0]["key_value"], "TN-MISSING")
        self.assertEqual(result["invalid"][0]["key_value"], "")

    def test_preflight_reports_error_when_reconcile_cache_is_unavailable(self):
        cfg = self._config()
        payload_path = self._write_payload([self._item(key="TN1")])
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch("odoo.reconcile_cache.refresh_reconcile_cache"), \
            mock.patch(
                "odoo.reconcile_cache.load_cached_push_resolution_state",
                return_value={"available": False},
            ):
            result = odoo_push._preflight_payload_unredacted(
                config_path="config.local.json",
                payload_path=payload_path,
            )
        self.assertFalse(result["ok"])
        self.assertIn("对账缓存不可用", result["error"])

    def test_westerman_items_are_isolated_by_pool_gate(self):
        cfg = self._config()
        cfg["westerman_api"]["enabled"] = True
        items = [
            self._item(key="TN-CMC", source="CMC", source_type="onedrive"),
            self._item(
                key="WDB2BOUT001",
                key_type="picking_name",
                source="Westerman",
                source_type="westerman_api",
            ),
        ]
        payload_path = self._write_payload(items)
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch(
                "odoo.platform.push_tracking",
                return_value=self._response("created"),
            ) as push_mock:
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
            )

        self.assertEqual(push_mock.call_count, 1)
        self.assertEqual(result["westerman_pool_gate_status"], "missing_pool")
        self.assertEqual(result["westerman_pool_filtered"], 1)
        self.assertEqual(result["tracking_pushed"], 1)
        self.assertEqual(result["status"], "partial")

    def test_phase_westerman_gate_evidence_is_merged_when_payload_has_no_westerman(self):
        cfg = self._config()
        payload_path = self._write_payload(
            [self._item(key="TN-CMC", source="CMC", source_type="onedrive")]
        )
        (Path(payload_path).parent / "phase1a_summary.json").write_text(
            json.dumps(
                {
                    "westerman_source_gate": {
                        "status": "candidate_refresh_stale",
                        "filtered_record_count": 2,
                        "candidate_refresh_status": "complete",
                    }
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch(
                "odoo.platform.push_tracking",
                return_value=self._response("created"),
            ):
            result = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
            )

        self.assertEqual(result["westerman_pool_gate_status"], "candidate_refresh_stale")
        self.assertEqual(result["westerman_pool_filtered"], 2)
        self.assertEqual(result["westerman_candidate_refresh_status"], "complete")
        self.assertEqual(result["tracking_pushed"], 1)

    def test_evaluate_push_pool_candidate_states(self):
        cfg = self._config()
        snapshot = self._snapshot(
            pickings=[
                self._picking(101, "WCB2B/OUT/001", source="cmc", tracking_number="TN-CMPL"),
                self._picking(102, "WCB2B/OUT/002", source="cmc", tracking_number="TN-PEND"),
                self._picking(103, "WCB2B/OUT/003", source="cmc", tracking_number="TN-NOTRK"),
            ],
            tracking=[
                self._tracking(
                    201, 101, source="cmc", tracking_number="TN-CMPL",
                    pod_link=self.target_url, pod_time="2026-07-17 09:00:00",
                    pod_state="pod", api_state="completed",
                ),
                self._tracking(
                    202, 102, source="cmc", tracking_number="TN-PEND",
                    pod_link="https://other.example/old.pdf",
                ),
            ],
        )
        maps = odoo_push._push_resolution_maps(snapshot)
        settings = {
            "completed_audit_seconds": 3600,
            "not_found_retry_seconds": 7200,
            "review_retry_seconds": 10800,
        }

        def evaluate(item):
            candidate = odoo_push._prepare_push_pool_candidates([item], cfg)[0]
            return odoo_push._evaluate_push_pool_candidate(
                candidate, full_cfg=cfg, maps=maps, settings=settings
            )

        complete = evaluate(self._item(key="TN-CMPL", source="CMC"))
        update = evaluate(self._item(key="TN-PEND", source="CMC"))
        not_found = evaluate(self._item(key="TN-MISSING", source="CMC"))
        no_tracking = evaluate(
            self._item(key="WCB2BOUT003", key_type="picking_name", source="CMC")
        )
        unknown = evaluate(self._item(key="LEGACY", source="Legacy", source_type="custom"))
        missing_file = evaluate(
            self._item(key="TN1", source="CMC", local_path=str(self.root / "gone.pdf"))
        )
        conflict_item = dict(
            self._item(key="TN1", source="CMC"), _cross_source_conflict=True
        )
        conflict = odoo_push._evaluate_push_pool_candidate(
            odoo_push._prepare_push_pool_candidates([conflict_item], cfg)[0],
            full_cfg=cfg,
            maps=maps,
            settings=settings,
        )

        self.assertEqual((complete["state"], complete["status"]), ("completed", "cache_exact_complete"))
        self.assertEqual((update["state"], update["status"]), ("pending", "tracking_write_required"))
        self.assertEqual((not_found["state"], not_found["status"]), ("retry", "not_found"))
        self.assertEqual((no_tracking["state"], no_tracking["status"]), ("review", "tracking_create_not_allowed"))
        self.assertEqual((unknown["state"], unknown["status"]), ("pending", "live_check_required"))
        self.assertEqual((missing_file["state"], missing_file["status"]), ("retry", "missing_local_file"))
        self.assertEqual((conflict["state"], conflict["status"]), ("review", "cross_source_conflict"))

    def test_incremental_pool_completes_cached_exact_and_defers_not_found(self):
        cfg = self._config()
        payload_path = self._write_payload(
            [self._item(key="TN-CMPL", source="CMC")]
        )
        snapshot = self._snapshot(
            pickings=[
                self._picking(101, "WCB2B/OUT/001", source="cmc", tracking_number="TN-CMPL")
            ],
            tracking=[
                self._tracking(
                    201, 101, source="cmc", tracking_number="TN-CMPL",
                    pod_link=self.target_url, pod_time="2026-07-17 09:00:00",
                    pod_state="pod", api_state="completed",
                )
            ],
        )
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch(
                "odoo.reconcile_cache.refresh_reconcile_cache",
                return_value={"generation": 1, "refresh_kind": "full"},
            ), \
            mock.patch(
                "odoo.reconcile_cache.load_cached_push_resolution_state",
                return_value=snapshot,
            ), \
            mock.patch("odoo.platform.push_tracking") as push_mock:
            completed = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
                incremental_pool=True,
            )

        push_mock.assert_not_called()
        self.assertTrue(completed["incremental_pool_enabled"])
        self.assertEqual(completed["pool_states"], {"completed": 1})
        self.assertEqual(completed["business_status"], "complete")

        # A fresh pool for the not-found item; the first pool keeps its own db.
        cfg["odoo_push"]["pool_path"] = str(self.root / "push_pool_not_found.sqlite3")
        payload_path = self._write_payload(
            [self._item(key="TN-MISSING", source="CMC")]
        )
        empty_snapshot = self._snapshot()
        with mock.patch.object(odoo_push, "load_config", return_value=cfg), \
            mock.patch.object(odoo_push, "ODOO_PUSH_LOCK_PATH", self.lock_path), \
            mock.patch(
                "odoo.reconcile_cache.refresh_reconcile_cache",
                return_value={"generation": 1, "refresh_kind": "full"},
            ), \
            mock.patch(
                "odoo.reconcile_cache.load_cached_push_resolution_state",
                return_value=empty_snapshot,
            ), \
            mock.patch("odoo.platform.push_tracking") as push_mock:
            deferred = odoo_push.push_payload(
                config_path="config.local.json",
                payload_path=payload_path,
                incremental_pool=True,
            )

        push_mock.assert_not_called()
        self.assertEqual(deferred["pool_states"], {"retry": 1})
        self.assertEqual(deferred["business_status"], "attention")
        self.assertEqual(deferred["business_pending"], 1)
        from odoo.push_pool import OdooPushPool
        pool_summary = OdooPushPool(Path(cfg["odoo_push"]["pool_path"])).summary(generation=deferred["pool_generation"])
        self.assertEqual(pool_summary["statuses"], {"not_found": 1})

    def test_push_pool_candidate_key_builder_used_for_pool(self):
        expected_key = build_candidate_key("cmc", "tracking_number", "TN1")
        candidate = odoo_push._prepare_push_pool_candidates(
            [self._item(key="TN1", source="CMC")], self._config()
        )[0]
        self.assertEqual(candidate["candidate_key"], expected_key)
        self.assertEqual(candidate["initial_state"], "pending")


if __name__ == "__main__":
    unittest.main()
