"""P3 guards: console payload generation is ephemeral and phase1a-independent."""

from __future__ import annotations

import inspect
import json
import tempfile
import unittest
from pathlib import Path

from console import push_payload as console_push_payload
from console import retention


class PushPayloadArtifactTests(unittest.TestCase):
    def _write_fixture(self, root: Path) -> Path:
        base = root / "storage"
        manifest_dir = base / "_integrity" / "CMC"
        manifest_dir.mkdir(parents=True)
        record = {
            "source": "onedrive",
            "warehouse": "CMC",
            "source_file_id": "cmc-1",
            "source_path": "Tenways-CMC POD/2024 POD/EU22910.png",
            "file_name": "EU22910.png",
            "source_modified_time": "2026-04-20T01:02:03Z",
            "source_url": "https://example.test/cmc/EU22910.png",
            "mime_type": "image/png",
            "local_path": str(base / "pod" / "CMC" / "EU22910.png"),
        }
        (manifest_dir / "onedrive.jsonl").write_text(
            json.dumps(record) + "\n",
            encoding="utf-8",
        )
        config_path = root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "download": {"base_dir": str(base)},
                    "cmc_onedrive": {"enabled": True, "warehouse": "CMC"},
                }
            ),
            encoding="utf-8",
        )
        return config_path

    def test_recognition_config_does_not_read_legacy_phase1a_example(self):
        source = inspect.getsource(console_push_payload)
        self.assertNotIn("phase1a_from_sync", source)
        self.assertNotIn("phase1a.phase1a_pod", source)

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_fixture(Path(tmpdir))
            config = console_push_payload._recognition_config(str(config_path))
            self.assertEqual(config["processing_mode"], "parse_only")
            self.assertEqual(config["sync_config_path"], str(config_path.resolve()))
            self.assertEqual(len(config["sources"]), 1)
            self.assertEqual(config["sources"][0]["source_type"], "onedrive")

    def test_build_push_payload_uses_ephemeral_dir_outside_phase1a_out(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_fixture(Path(tmpdir))
            info = console_push_payload.build_push_payload(
                sync_config_path=str(config_path)
            )
            try:
                self.assertTrue(info["ephemeral"])
                self.assertTrue(Path(info["payload_path"]).is_file())
                self.assertTrue(Path(info["summary_path"]).is_file())
                self.assertEqual(info["payload_item_count"], 1)

                payload_dir = Path(info["output_dir"]).resolve()
                retention_root = retention.OUTPUT_ROOT.resolve()
                self.assertFalse(
                    payload_dir == retention_root
                    or str(payload_dir).startswith(str(retention_root) + "/")
                )

                summary = json.loads(
                    Path(info["summary_path"]).read_text(encoding="utf-8")
                )
                self.assertEqual(summary["processing_mode"], "parse_only")
                self.assertEqual(
                    summary["sync_config_path"], str(config_path.resolve())
                )
                self.assertEqual(summary["westerman_source_gate"]["status"], "not_applicable")
            finally:
                console_push_payload.cleanup_push_payload(info)
            self.assertFalse(Path(info["output_dir"]).exists())

    def test_explicit_output_dir_is_not_marked_ephemeral_or_auto_deleted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = self._write_fixture(root)
            output_dir = root / "manual-output"
            info = console_push_payload.build_push_payload(
                output_dir,
                sync_config_path=str(config_path),
            )
            self.assertFalse(info["ephemeral"])
            console_push_payload.cleanup_push_payload(info)
            self.assertTrue(Path(info["payload_path"]).is_file())
            self.assertTrue(Path(info["summary_path"]).is_file())

    def test_push_orchestration_lives_in_console_push_service(self):
        from console import push_payload, push_service

        self.assertTrue(callable(getattr(push_service, "run_odoo_push", None)))
        self.assertFalse(hasattr(push_payload, "run_odoo_push"))


if __name__ == "__main__":
    unittest.main()
