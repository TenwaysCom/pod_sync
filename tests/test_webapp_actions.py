import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import paths as actions
from console import download_pipeline as pipeline_runner


class WebAppPathHelperTests(unittest.TestCase):
    def test_resolve_project_path_handles_relative_and_absolute_paths(self):
        self.assertEqual(
            actions.resolve_project_path(None, actions.DEFAULT_SYNC_CONFIG_REL),
            (PROJECT_ROOT / actions.DEFAULT_SYNC_CONFIG_REL).resolve(),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            absolute = Path(tmpdir) / "config.json"
            self.assertEqual(
                actions.resolve_project_path(str(absolute), actions.DEFAULT_SYNC_CONFIG_REL),
                absolute.resolve(),
            )

    def test_resolve_storage_dir_uses_config_relative_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            config_path = tmp / "config.local.json"
            config_path.write_text(
                json.dumps({"download": {"base_dir": "./pod"}}),
                encoding="utf-8",
            )
            self.assertEqual(
                actions.resolve_storage_dir(str(config_path)),
                (tmp / "pod").resolve(),
            )

    def test_resolve_storage_dir_falls_back_to_default_without_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "missing.json"
            self.assertEqual(
                actions.resolve_storage_dir(str(missing)),
                (PROJECT_ROOT / "storage" / "pod").resolve(),
            )


class DownloadPipelineTests(unittest.TestCase):
    def _write_config(self, tmp: Path, *, westerman_enabled: bool = True) -> Path:
        config_path = tmp / "config.local.json"
        config_path.write_text(
            json.dumps(
                {
                    "westerman_api": {"enabled": westerman_enabled},
                    "cmc_onedrive": {"enabled": True},
                    "emtc_gdrive": {"enabled": True},
                }
            ),
            encoding="utf-8",
        )
        return config_path

    def test_run_pipeline_only_runs_download_steps(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_config(Path(tmpdir))
            labels = []
            commands = {}

            def fake_run_step(label, command):
                labels.append(label)
                commands[label] = command
                return 0, ""

            with mock.patch.object(pipeline_runner, "_run_step", side_effect=fake_run_step):
                result = pipeline_runner.run_pipeline(
                    config_path=str(config_path),
                    cmc_workers=4,
                    emtc_workers=5,
                    westerman_limit=25,
                    westerman_workers=2,
                )

            self.assertEqual(
                labels,
                ["Westerman API 同步", "CMC OneDrive 同步", "EMTC Google Drive 同步"],
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["soft_failed_steps"], [])
            self.assertEqual(
                [step["step"] for step in result["steps"]],
                ["westerman_sync", "cmc_sync", "emtc_sync"],
            )
            self.assertEqual(
                set(result["data_report"]),
                {"westerman_sync", "cmc_sync", "emtc_sync"},
            )
            self.assertIn("--incremental", commands["CMC OneDrive 同步"])
            self.assertIn("--workers", commands["CMC OneDrive 同步"])
            self.assertEqual(
                commands["EMTC Google Drive 同步"][
                    commands["EMTC Google Drive 同步"].index("--workers") + 1
                ],
                "5",
            )
            self.assertEqual(
                commands["Westerman API 同步"][
                    commands["Westerman API 同步"].index("--limit") + 1
                ],
                "25",
            )

    def test_run_pipeline_supports_independent_incremental_modes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_config(Path(tmpdir), westerman_enabled=False)
            commands = {}

            def fake_run_step(label, command):
                commands[label] = command
                return 0, ""

            with mock.patch.object(pipeline_runner, "_run_step", side_effect=fake_run_step):
                result = pipeline_runner.run_pipeline(
                    config_path=str(config_path),
                    cmc_incremental=True,
                    emtc_incremental=False,
                )

            self.assertNotIn("Westerman API 同步", commands)
            self.assertIn("--incremental", commands["CMC OneDrive 同步"])
            self.assertNotIn("--incremental", commands["EMTC Google Drive 同步"])
            self.assertEqual(
                [step["step"] for step in result["steps"]],
                ["cmc_sync", "emtc_sync"],
            )

    def test_run_pipeline_skips_selected_sources(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_config(Path(tmpdir))
            labels = []

            def fake_run_step(label, _command):
                labels.append(label)
                return 0, ""

            with mock.patch.object(pipeline_runner, "_run_step", side_effect=fake_run_step):
                result = pipeline_runner.run_pipeline(
                    config_path=str(config_path),
                    skip_cmc=True,
                    skip_westerman=True,
                )

            self.assertEqual(labels, ["EMTC Google Drive 同步"])
            self.assertTrue(result["ok"])
            self.assertEqual(result["steps"][0]["step"], "emtc_sync")

    def test_westerman_failure_is_soft_and_cmc_emtc_continue(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_config(Path(tmpdir))
            labels = []

            def fake_run_step(label, _command):
                labels.append(label)
                if label == "Westerman API 同步":
                    summary = {
                        "candidate_count": 8,
                        "due_count": 5,
                        "checked_count": 0,
                        "waiting_pod_count": 0,
                        "downloaded_count": 0,
                        "already_downloaded_count": 0,
                        "retry_count": 0,
                        "failed_count": 5,
                        "scan_truncated": True,
                        "candidate_refresh_status": "truncated",
                        "error_code": "CANDIDATE_SCAN_TRUNCATED",
                    }
                    return 2, "provider authentication failed\n" + json.dumps(summary, indent=2) + "\n"
                return 0, ""

            with mock.patch.object(pipeline_runner, "_run_step", side_effect=fake_run_step):
                result = pipeline_runner.run_pipeline(config_path=str(config_path))

            self.assertEqual(
                labels,
                ["Westerman API 同步", "CMC OneDrive 同步", "EMTC Google Drive 同步"],
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "partial")
            self.assertTrue(result["degraded"])
            self.assertEqual(result["failed_step"], "westerman_sync")
            self.assertEqual(result["soft_failed_steps"], ["westerman_sync"])
            report = result["data_report"]["westerman_sync"]
            self.assertEqual(report["candidate_count"], 8)
            self.assertEqual(report["failed_count"], 5)
            self.assertTrue(report["scan_truncated"])
            self.assertEqual(report["candidate_refresh_status"], "truncated")
            self.assertEqual(report["error_code"], "CANDIDATE_SCAN_TRUNCATED")

    def test_cmc_or_emtc_failure_isolated_to_its_source(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_config(Path(tmpdir), westerman_enabled=False)

            def fake_run_step(label, _command):
                if label == "CMC OneDrive 同步":
                    return 1, "network timeout\n"
                if label == "EMTC Google Drive 同步":
                    summary = {
                        "event": "sync_summary",
                        "downloaded_files": 2,
                        "skipped_files": 5,
                        "failed_files": 0,
                        "downloaded_bytes": 123,
                    }
                    return 0, json.dumps(summary) + "\n"
                return 0, ""

            with mock.patch.object(pipeline_runner, "_run_step", side_effect=fake_run_step):
                result = pipeline_runner.run_pipeline(config_path=str(config_path))

            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["soft_failed_steps"], ["cmc_sync"])
            self.assertEqual(result["data_report"]["cmc_sync"]["status"], "failed")
            self.assertEqual(result["data_report"]["emtc_sync"]["status"], "ok")
            self.assertEqual(result["data_report"]["emtc_sync"]["downloaded_files"], 2)
            self.assertEqual(result["data_report"]["emtc_sync"]["skipped_files"], 5)
            self.assertEqual(
                [step["step"] for step in result["steps"]],
                ["cmc_sync", "emtc_sync"],
            )

    def test_run_pipeline_parses_cmc_summary_and_cursor_events(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_config(Path(tmpdir), westerman_enabled=False)

            def fake_run_step(label, _command):
                if label == "CMC OneDrive 同步":
                    summary = {
                        "event": "sync_summary",
                        "downloaded_files": 3,
                        "skipped_files": 7,
                        "failed_files": 1,
                        "downloaded_bytes": 456,
                    }
                    cursor_events = [
                        {"source": "onedrive", "event": "collection_cursor_restart"},
                        {"source": "onedrive", "event": "collection_cursor_failed"},
                    ]
                    output = (
                        json.dumps(summary)
                        + "\n"
                        + "\n".join(json.dumps(event) for event in cursor_events)
                        + "\n"
                    )
                    return 0, output
                return 0, ""

            with mock.patch.object(pipeline_runner, "_run_step", side_effect=fake_run_step):
                result = pipeline_runner.run_pipeline(
                    config_path=str(config_path),
                    skip_emtc=True,
                )

            report = result["data_report"]["cmc_sync"]
            self.assertEqual(report["downloaded_files"], 3)
            self.assertEqual(report["skipped_files"], 7)
            self.assertEqual(report["failed_files"], 1)
            self.assertEqual(report["cursor_restart_count"], 1)
            self.assertEqual(report["cursor_failure_count"], 1)
            self.assertEqual(report["cursor_recovered_count"], 0)

    def test_run_pipeline_drops_legacy_push_phase1a_and_report_parameters(self):
        parameters = inspect.signature(pipeline_runner.run_pipeline).parameters
        for retired in (
            "phase1a_config_path",
            "skip_phase1a",
            "skip_reports",
            "skip_odoo_push",
            "odoo_push_limit",
            "odoo_push_payload_path",
        ):
            self.assertNotIn(retired, parameters)

        source = Path(pipeline_runner.__file__).read_text(encoding="utf-8")
        self.assertNotIn("phase1a", source)
        self.assertNotIn("odoo_push", source)
        self.assertNotIn("odoo_missing_report", source)
        self.assertNotIn("odoo_pod_compare", source)

    def test_console_sync_service_calls_download_pipeline_only(self):
        source = (PROJECT_ROOT / "console" / "sync_service.py").read_text(encoding="utf-8")
        self.assertIn("from console.download_pipeline import run_pipeline", source)
        self.assertNotIn("skip_phase1a", source)
        self.assertNotIn("skip_odoo_push", source)
        self.assertNotIn("skip_reports", source)


if __name__ == "__main__":
    unittest.main()
