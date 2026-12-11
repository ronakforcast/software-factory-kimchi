import importlib.machinery
import importlib.util
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "gate"
sys.path.insert(0, str(MODULE_PATH.parent))
LOADER = importlib.machinery.SourceFileLoader("factory_gate", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
gate_module = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(gate_module)


class GateStreamingTest(unittest.TestCase):
    def test_first_line_is_in_log_before_remote_check_exits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release = root / "release"
            log = root / "checks.log"
            log.write_text("stale output from an earlier run\n")
            output = "first line\nsecond line\nstderr line\n"
            result = {}

            def remote_checks(worktree, checks, base_branch, job_id, on_output):
                self.assertEqual(worktree, root)
                self.assertEqual(job_id, "job-7")
                on_output("first line\n")
                while not release.exists():
                    time.sleep(0.02)
                on_output("second line\nstderr line\n")
                return 7, output, 1

            def run():
                with mock.patch.object(gate_module.workspace, "run_checks", side_effect=remote_checks):
                    result["value"] = gate_module.run_checks(root, log, "job-7")

            thread = threading.Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 5
            try:
                while time.monotonic() < deadline:
                    if log.exists() and "first line" in log.read_text():
                        break
                    time.sleep(0.02)
                self.assertIn("first line", log.read_text())
                self.assertNotIn("stale output", log.read_text())
                self.assertTrue(thread.is_alive(), "the remote check must still be blocked")
            finally:
                release.touch()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            code, captured, _seconds = result["value"]
            self.assertEqual(code, 7)
            self.assertEqual(captured, output)
            self.assertEqual(log.read_text(), output)


if __name__ == "__main__":
    unittest.main()
