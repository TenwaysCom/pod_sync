import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from console import repository


class RepositorySearchHelperTests(unittest.TestCase):
    def test_split_search_terms_dedupes_and_limits(self):
        terms = repository.split_file_search_terms("EU22114  eu22114, WCB2B-OUT-1 ")
        self.assertEqual(terms, ["EU22114", "WCB2B-OUT-1"])

    def test_build_search_clauses_covers_multi_fields_and_separator_variants(self):
        clauses, params = repository.build_file_search_clauses("WCB2B-OUT-22114 EU22114")

        self.assertEqual(len(clauses), 2)
        sql = " OR ".join(clauses)
        for column in (
            "f.file_name",
            "f.relative_path",
            "f.odoo_picking_name",
            "f.identified_key",
            "f.identified_keys",
            "f.source_file_id",
        ):
            self.assertIn(column, sql)
        self.assertIn("ESCAPE '!'", sql)
        self.assertIn("%WCB2B/OUT/22114%", params)
        self.assertIn("%WCB2B-OUT-22114%", params)
        self.assertIn("%EU22114%", params)

    def test_build_search_clauses_escapes_like_wildcards(self):
        _clauses, params = repository.build_file_search_clauses("100%_a!")
        self.assertIn("%100!%!_a!!%", params)

    def test_list_files_passes_identify_filter_and_returns_status_counts(self):
        now = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)

        def file_row():
            return {
                "id": 1,
                "connector_id": "eu:cmc",
                "connector_name": "CMC OneDrive",
                "reserved": False,
                "file_name": "EU22114.pdf",
                "relative_path": "CMC/EU22114.pdf",
                "push_status": "pending",
                "push_reason": "",
                "odoo_picking_name": "",
                "source_url": "https://drive.example/1",
                "downloaded_at": now,
                "identified_key": "WCB2B/OUT/22114",
                "identified_key_type": "picking_name",
                "identified_keys": "WCB2B/OUT/22114",
                "identify_status": "ready",
                "identify_message": "",
                "manual_bind": False,
                "sha256": "",
                "updated_at": now,
            }

        calls = []

        class FakeResult:
            def __init__(self, rows):
                self.rows = rows

            def fetchone(self):
                return self.rows[0]

            def fetchall(self):
                return self.rows

        class FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def execute(self, sql, params=None):
                calls.append((sql, params))
                if "GROUP BY 1, 2" in sql:
                    return FakeResult(
                        [
                            {"push_status": "pending", "identify_status": "pending", "total": 2},
                            {"push_status": "failed", "identify_status": "ready", "total": 1},
                        ]
                    )
                if "SELECT COUNT(*) AS total" in sql:
                    return FakeResult([{"total": 1}])
                return FakeResult([file_row()])

        with mock.patch.object(repository, "connect", return_value=FakeConn()):
            payload = repository.list_files(
                "eu",
                statuses=["pending"],
                identify_statuses=["ready"],
                connector_id=None,
                query="WCB2B-OUT-22114",
                page=1,
                page_size=20,
            )

        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["files"][0]["id"], 1)
        self.assertEqual(
            payload["status_counts"],
            {
                "total": 3,
                "push": {"pending": 2, "needs_review": 0, "failed": 1, "pushed": 0},
                "identify": {"pending": 2, "needs_review": 0, "ready": 1},
            },
        )
        main_sql, main_params = next(
            (sql, params) for sql, params in calls if "LIMIT %s OFFSET %s" in sql
        )
        self.assertIn("identify_status", main_sql)
        self.assertIn("ANY(%s)", main_sql)
        self.assertIn(["ready"], main_params)
        self.assertIn(["pending"], main_params)


if __name__ == "__main__":
    unittest.main()
