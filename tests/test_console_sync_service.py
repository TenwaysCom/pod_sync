import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from console import sync_service


class NotePullResultsTests(unittest.TestCase):
    def test_westerman_message_reports_waiting_pod_and_retry(self):
        report = {
            "westerman_sync": {
                "status": "ok",
                "exit_code": 0,
                "failed_count": 0,
                "checked_count": 4,
                "downloaded_count": 2,
                "already_downloaded_count": 3,
                "waiting_pod_count": 5,
                "retry_count": 1,
            }
        }
        with mock.patch.object(sync_service, "note_connector_sync") as note:
            sync_service._note_pull_results("eu", report)
        note.assert_called_once_with(
            "eu:westerman", "ok", "下载 2，跳过 3，失败 0，检查 4，等待 POD 5，重试 1"
        )

    def test_westerman_zero_result_keeps_http_status_ok(self):
        report = {
            "westerman_sync": {
                "status": "ok",
                "exit_code": 0,
                "failed_count": 0,
                "downloaded_count": 0,
                "already_downloaded_count": 0,
                "waiting_pod_count": 0,
                "retry_count": 0,
            }
        }
        with mock.patch.object(sync_service, "note_connector_sync") as note:
            sync_service._note_pull_results("eu", report)
        note.assert_called_once_with("eu:westerman", "ok", "下载 0，跳过 0，失败 0")

    def test_cmc_and_emtc_keep_skipped_files_mapping(self):
        report = {
            "cmc_sync": {
                "status": "ok",
                "exit_code": 0,
                "downloaded_files": 4,
                "skipped_files": 10,
                "failed_files": 1,
            },
            "emtc_sync": {
                "status": "failed",
                "exit_code": 1,
                "downloaded_files": 2,
                "skipped_files": 8,
                "failed_files": 0,
                "error_code": "X",
            },
        }
        with mock.patch.object(sync_service, "note_connector_sync") as note:
            sync_service._note_pull_results("eu", report)
        self.assertEqual(
            [call.args for call in note.call_args_list],
            [
                ("eu:cmc", "failed", "下载 4，跳过 10，失败 1"),
                ("eu:emtc", "failed", "下载 2，跳过 8，失败 0，X"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
