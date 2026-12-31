import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from console import identify


class IdentifyRunTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(identify._state)

    def tearDown(self):
        identify._state.clear()
        identify._state.update(self._saved)

    def test_manual_reidentify_is_local_only(self):
        with mock.patch.object(identify, "reidentify", return_value=2) as reid:
            identify._run("eu", None)
        self.assertIsNone(reid.call_args.kwargs["on_ready_rows"])
        self.assertFalse(identify._state["running"])
        self.assertIn("仅本地，不回写 Odoo", identify._state["message"])

    def test_instant_push_flag_wires_ready_callback(self):
        def fake_reidentify(*args, **kwargs):
            identify._state["processed"] = 3
            identify._state["total"] = 3
            return 2

        with mock.patch.object(identify, "reidentify", side_effect=fake_reidentify) as reid:
            identify._run("eu", "eu:cmc", instant_push=True)
        self.assertTrue(callable(reid.call_args.kwargs["on_ready_rows"]))
        self.assertFalse(identify._state["running"])
        self.assertEqual(identify._state["updated"], 2)
        self.assertIn("已识别 3 个文件，更新 2 个", identify._state["message"])
        self.assertNotIn("仅本地", identify._state["message"])


if __name__ == "__main__":
    unittest.main()
