import importlib.util
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "check_sync_status", ROOT / "ops" / "check_sync_status.py"
)
check_sync_status = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_sync_status)


class CountRemoteGdriveTests(unittest.TestCase):
    def test_uses_refreshing_session_and_counts_files(self):
        gdrive_cfg = {"folder_id": "folder-1", "timeout_seconds": "45"}
        full_cfg = {"emtc_gdrive": gdrive_cfg, "download": {}}
        raw_session = mock.MagicMock()
        raw_session.__enter__.return_value = raw_session
        session = mock.MagicMock()
        session.prepare_headers.return_value = {"Authorization": "Bearer t"}
        items = [
            {"is_folder": True, "size": None},
            {"is_folder": False, "size": "10"},
            {"is_folder": False, "size": "5"},
            {"is_folder": False},
        ]
        with mock.patch.object(
            check_sync_status.requests, "Session", return_value=raw_session
        ), mock.patch.object(
            check_sync_status.gdrive_probe,
            "load_config",
            return_value=(full_cfg, gdrive_cfg, {}),
        ), mock.patch.object(
            check_sync_status.gdrive_probe,
            "RefreshingGDriveSession",
            return_value=session,
        ) as session_cls, mock.patch.object(
            check_sync_status.gdrive_probe, "has_refresh_flow", return_value=True
        ) as has_refresh, mock.patch.object(
            check_sync_status.gdrive_probe, "iter_items", return_value=iter(items)
        ) as iter_items:
            result = check_sync_status.count_remote_gdrive("config.local.json")

        self.assertEqual(result, {"count": 3, "total_size": 15})
        session_cls.assert_called_once_with(
            raw_session, gdrive_cfg, 45, full_cfg, "config.local.json"
        )
        has_refresh.assert_called_once_with(gdrive_cfg)
        session.prepare_headers.assert_called_once_with(force_refresh=True)
        args, kwargs = iter_items.call_args
        self.assertEqual(
            args,
            (
                session,
                gdrive_cfg,
                {"Authorization": "Bearer t"},
                45,
            ),
        )
        self.assertEqual(
            kwargs, {"recursive": True, "max_items": None, "emit": False}
        )


if __name__ == "__main__":
    unittest.main()
