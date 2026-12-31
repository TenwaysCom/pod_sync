import unittest
from unittest.mock import patch

from odoo.platform import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_LIMIT,
    OdooPlatformError,
    query_all,
)


def _cfg() -> dict:
    return {
        "odoo": {
            "active": "test",
            "environments": {
                "test": {
                    "label": "测试",
                    "base_url": "http://test.example",
                    "app_key": "k",
                    "app_secret": "s",
                    "timeout_seconds": 1,
                }
            },
        }
    }


class QueryAllRetryTests(unittest.TestCase):
    def test_requests_large_page_limit_by_default(self):
        calls = []

        def fake_query_page(env, query_key, params, *, session=None):
            calls.append(dict(params))
            return {"data": [{"id": 1}, {"id": 2}]}

        with patch("odoo.platform._query_page", side_effect=fake_query_page):
            rows = query_all(_cfg(), "pod_scope_pickings", {"id_gt": 0})

        self.assertEqual(len(rows), 2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["limit"], DEFAULT_PAGE_SIZE)
        self.assertEqual(calls[0]["limit"], MAX_PAGE_LIMIT)

    def test_retries_same_cursor_after_connection_drop(self):
        calls = []
        sessions = []

        def fake_query_page(env, query_key, params, *, session=None):
            calls.append(dict(params))
            sessions.append(session)
            if len(calls) == 1:
                return {"data": [{"id": i} for i in range(1, 101)]}
            if len(calls) == 2:
                raise OdooPlatformError("Odoo 请求失败：Remote end closed connection")
            return {"data": [{"id": 101}]}

        with patch("odoo.platform._query_page", side_effect=fake_query_page), patch(
            "odoo.platform.time.sleep"
        ) as sleep:
            rows = query_all(_cfg(), "pod_scope_pickings", {"id_gt": 0}, page_size=100)

        self.assertEqual(len(rows), 101)
        self.assertEqual([call["id_gt"] for call in calls], [0, 100, 100])
        self.assertEqual([call["limit"] for call in calls], [100, 100, 100])
        self.assertEqual(
            [call["request_id"] for call in calls],
            [
                "pod-pod_scope_pickings-0",
                "pod-pod_scope_pickings-100",
                "pod-pod_scope_pickings-100",
            ],
        )
        self.assertEqual(sleep.call_count, 1)
        self.assertIs(sessions[0], sessions[1])
        self.assertIsNot(sessions[1], sessions[2])

    def test_falls_back_to_legacy_100_row_pages(self):
        calls = []

        def fake_query_page(env, query_key, params, *, session=None):
            calls.append(dict(params))
            if "limit" in params:
                raise OdooPlatformError(
                    "Odoo 查询 pod_scope_pickings 失败：包含不允许的参数: limit",
                    status_code=400,
                )
            if params["id_gt"] == 0:
                return {"data": [{"id": i} for i in range(1, 101)]}
            return {"data": [{"id": 101}]}

        with patch("odoo.platform._query_page", side_effect=fake_query_page), patch(
            "odoo.platform.time.sleep"
        ):
            rows = query_all(_cfg(), "pod_scope_pickings", {"id_gt": 0})

        self.assertEqual(len(rows), 101)
        self.assertEqual(len(calls), 3)
        self.assertIn("limit", calls[0])
        self.assertNotIn("limit", calls[1])
        self.assertEqual(calls[1]["id_gt"], 0)
        self.assertNotIn("limit", calls[2])
        self.assertEqual(calls[2]["id_gt"], 100)

    def test_non_retryable_client_error_raises_immediately(self):
        calls = []

        def fake_query_page(env, query_key, params, *, session=None):
            calls.append(params)
            raise OdooPlatformError("bad signature", status_code=401)

        with patch("odoo.platform._query_page", side_effect=fake_query_page):
            with self.assertRaises(OdooPlatformError) as ctx:
                query_all(_cfg(), "pod_scope_pickings", {"id_gt": 0})

        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
