import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from clients.westerman_api import candidates


class WestermanCandidateTests(unittest.TestCase):
    def _config(self):
        return {
            "westerman_api": {
                "enabled": True,
                "carrier_delivery_type": "westman",
            },
            "odoo": {
                "active": "test",
                "environments": {
                    "test": {
                        "base_url": "https://odoo.example.test",
                        "api_token": "token",
                        "app_key": "key",
                        "app_secret": "secret",
                    }
                },
            },
        }

    def test_fetch_candidates_uses_pod_westerman_candidates_query(self):
        rows = [
            {
                "id": 1391,
                "name": "WDB2B/OUT/01391",
                "state": "done",
                "wms_status": "ref_back",
                "carrier_tracking_ref": "U260203465",
                "has_pod_link": True,
            },
            {
                "id": 1436,
                "name": "WDB2B/OUT/01436",
                "state": "assigned",
                "wms_status": "sent",
                "carrier_tracking_ref": False,
                "has_pod_link": False,
            },
        ]
        with mock.patch(
            "odoo.platform.fetch_westerman_candidates",
            return_value=rows,
        ) as fetch_mock:
            result = candidates.fetch_candidates(self._config())

        fetch_mock.assert_called_once_with(mock.ANY, has_pod="")
        self.assertEqual(result["scanned_count"], 2)
        self.assertEqual(result["already_completed_count"], 1)
        self.assertEqual(result["completed_references"], ["WDB2B/OUT/01391"])
        self.assertEqual(
            result["candidates"],
            [
                {
                    "shipment_reference": "WDB2B/OUT/01436",
                    "odoo_picking_id": 1436,
                    "tracking_number": None,
                    "picking_state": "assigned",
                    "wms_status": "sent",
                }
            ],
        )

    def test_rows_without_id_or_reference_are_skipped(self):
        rows = [
            {"id": 0, "name": "WDB2B/OUT/00001", "has_pod_link": False},
            {"id": 2, "name": "", "has_pod_link": False},
            {"id": 3, "name": "WDB2B/OUT/00003", "has_pod_link": False},
        ]
        with mock.patch(
            "odoo.platform.fetch_westerman_candidates",
            return_value=rows,
        ):
            result = candidates.fetch_candidates(self._config())

        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(
            [row["shipment_reference"] for row in result["candidates"]],
            ["WDB2B/OUT/00003"],
        )

    def test_disabled_source_does_not_query_odoo(self):
        with mock.patch(
            "odoo.platform.fetch_westerman_candidates"
        ) as fetch_mock:
            result = candidates.fetch_candidates({"westerman_api": {"enabled": False}})
            missing = candidates.fetch_candidates({})
            missing_flag = candidates.fetch_candidates({"westerman_api": {}})
            truthy_int = candidates.fetch_candidates({"westerman_api": {"enabled": 1}})

        fetch_mock.assert_not_called()
        for item in (result, missing, missing_flag, truthy_int):
            self.assertEqual(item["candidate_count"], 0)
            self.assertEqual(item["candidates"], [])
            self.assertFalse(item["scan_truncated"])

    def test_now_and_models_arguments_remain_accepted(self):
        with mock.patch(
            "odoo.platform.fetch_westerman_candidates",
            return_value=[],
        ) as fetch_mock:
            candidates.fetch_candidates(
                self._config(),
                models=object(),
                now=datetime(2026, 7, 17, tzinfo=timezone.utc),
            )
        fetch_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
