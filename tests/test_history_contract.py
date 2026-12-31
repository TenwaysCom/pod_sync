"""Guards for the two non-negotiable data contracts.

1. Historical POD links written to Odoo must keep resolving through
   ``/storage/files/...`` as long as ``storage/pod`` layout, ``pod_sync.base_url``
   and ``pod_sync.file_url_secret`` stay unchanged.
2. Historical logs stored in PostgreSQL and ``runtime/`` must not be deleted by
   retention or cleanup code.

These tests intentionally use temporary directories and fake secrets; they never
touch production storage, PostgreSQL data or runtime files.
"""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, quote, unquote, urlsplit

from fastapi import HTTPException
from fastapi.responses import FileResponse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from console import retention
from webapp import app as app_module
from core.file_url import get_local_file_url
from core.signed_urls import (
    build_signed_storage_url,
    is_valid_file_url_secret,
    sign_storage_path,
    verify_storage_path_token,
)

TEST_SECRET = "history-contract-test-secret-0123456789abcdef"
HISTORY_TABLES = ("pod_files", "sync_runs", "push_logs", "connector_status")


class StorageLinkContractTests(unittest.TestCase):
    def _make_storage(self, root: Path, relative: str) -> Path:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 legacy pod file")
        return path

    def test_signed_storage_url_serves_legacy_file_through_storage_route(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            relative = "CMC/2025 POD/EU34564.pdf"
            stored = self._make_storage(root, relative)
            url = build_signed_storage_url("https://pod.eleways.online", relative, TEST_SECRET)

            parsed = urlsplit(url)
            self.assertEqual(parsed.scheme, "https")
            self.assertEqual(parsed.netloc, "pod.eleways.online")
            self.assertTrue(parsed.path.startswith("/storage/files/"))
            route_path = unquote(parsed.path[len("/storage/files/"):])
            self.assertEqual(route_path, relative)

            token = parse_qs(parsed.query)["token"][0]
            self.assertTrue(verify_storage_path_token(route_path, token, TEST_SECRET))

            with (
                mock.patch.object(app_module, "_storage_secret", return_value=TEST_SECRET),
                mock.patch.object(app_module, "resolve_storage_dir", return_value=root),
            ):
                response = app_module.storage_file(route_path, token=token)

            self.assertIsInstance(response, FileResponse)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(Path(response.path).resolve(), stored.resolve())

    def test_storage_route_rejects_missing_or_wrong_token_when_secret_configured(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            relative = "EMTC/2026-03-19_3SYZXG8293874.png"
            self._make_storage(root, relative)

            with (
                mock.patch.object(app_module, "_storage_secret", return_value=TEST_SECRET),
                mock.patch.object(app_module, "resolve_storage_dir", return_value=root),
            ):
                with self.assertRaises(HTTPException) as missing:
                    app_module.storage_file(relative, token=None)
                with self.assertRaises(HTTPException) as wrong:
                    app_module.storage_file(relative, token="0" * 64)

            self.assertEqual(missing.exception.status_code, 403)
            self.assertEqual(wrong.exception.status_code, 403)

    def test_storage_route_serves_unsigned_links_when_secret_is_not_configured(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            relative = "Westerman/WDB2BOUT01358.pdf"
            stored = self._make_storage(root, relative)

            with (
                mock.patch.object(app_module, "_storage_secret", return_value=""),
                mock.patch.object(app_module, "resolve_storage_dir", return_value=root),
            ):
                response = app_module.storage_file(relative, token=None)

            self.assertIsInstance(response, FileResponse)
            self.assertEqual(Path(response.path).resolve(), stored.resolve())

    def test_get_local_file_url_keeps_storage_files_path_schema(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "pod"
            relative = "CMC/2025 POD/EU34564.pdf"
            local = self._make_storage(root, relative)
            full_cfg = {
                "pod_sync": {"base_url": "https://pod.eleways.online/"},
                "download": {"base_dir": str(root)},
            }

            unsigned = get_local_file_url(full_cfg, str(local))
            self.assertEqual(
                unsigned,
                "https://pod.eleways.online/storage/files/"
                + "/".join(quote(part, safe="") for part in relative.split("/")),
            )

            signed_cfg = {
                **full_cfg,
                "pod_sync": {
                    "base_url": "https://pod.eleways.online",
                    "file_url_secret": TEST_SECRET,
                },
            }
            signed = get_local_file_url(signed_cfg, str(local))
            self.assertTrue(signed.startswith("https://pod.eleways.online/storage/files/"))
            parsed = urlsplit(signed)
            token = parse_qs(parsed.query)["token"][0]
            self.assertEqual(token, sign_storage_path(relative, TEST_SECRET))
            self.assertTrue(is_valid_file_url_secret(TEST_SECRET))


class RetentionContractTests(unittest.TestCase):
    def test_retention_only_removes_stale_phase1a_runs_and_keeps_storage(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            output_root = base / "phase1a" / "out"
            old_run = output_root / "202612010001"
            recent_run = output_root / "202612180001"
            non_run_dir = output_root / "keep-this"
            for directory in (old_run, recent_run, non_run_dir):
                directory.mkdir(parents=True)
                (directory / "phase1a_summary.json").write_text("{}", encoding="utf-8")

            pod_root = base / "storage" / "pod"
            pod_file = pod_root / "CMC" / "EU34564.pdf"
            pod_file.parent.mkdir(parents=True)
            pod_file.write_bytes(b"legacy pod")

            with mock.patch.object(retention, "OUTPUT_ROOT", output_root):
                removed = retention.purge_reconciliation_history(
                    keep_days=7,
                    today=date(2026, 12, 18),
                )

            self.assertEqual(removed, ["202612010001"])
            self.assertFalse(old_run.exists())
            self.assertTrue(recent_run.is_dir())
            self.assertTrue(non_run_dir.is_dir())
            self.assertEqual(pod_file.read_bytes(), b"legacy pod")

    def test_retention_root_is_phase1a_output_not_storage(self):
        self.assertEqual(retention.OUTPUT_ROOT, PROJECT_ROOT / "phase1a" / "out")
        self.assertNotIn("storage", retention.OUTPUT_ROOT.parts)


class HistoryLogContractTests(unittest.TestCase):
    def test_history_tables_remain_in_schema(self):
        schema = (PROJECT_ROOT / "console" / "schema.sql").read_text(encoding="utf-8")
        for table in HISTORY_TABLES:
            self.assertRegex(
                schema,
                rf"(?i)CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{re.escape(table)}\b",
            )

    def test_console_code_never_deletes_history_tables(self):
        pattern = re.compile(
            r"(?is)\b(?:DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?)"
            r"\s+(?:[a-z_]+\.)?[\"']?(pod_files|sync_runs|push_logs|connector_status)\b"
        )
        offenders = []
        for path in sorted((PROJECT_ROOT / "console").glob("*")):
            if path.suffix not in {".py", ".sql"}:
                continue
            text = path.read_text(encoding="utf-8")
            for match in pattern.finditer(text):
                offenders.append(f"{path.name}: {match.group(0)}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
