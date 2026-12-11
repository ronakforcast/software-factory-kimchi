import importlib.machinery
import importlib.util
import subprocess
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
                with mock.patch.object(gate_module.workspace, "run_checks", side_effect=remote_checks), \
                        mock.patch.object(gate_module, "remote_configured", return_value=True):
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


class BrainGuardTest(unittest.TestCase):
    """brain_changes() against a real temp repo: base commit, then a branch."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        self.base = gate_module.CONFIG["base_branch"]

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True,
                       capture_output=True, text=True)

    def make_base(self, with_brain=True):
        (self.repo / "factory").mkdir(parents=True)
        (self.repo / "AGENTS.md").write_text("docs\n")
        files = ["AGENTS.md"]
        if with_brain:
            (self.repo / "factory" / "brain.md").write_text("original brain\n")
            files.append("factory/brain.md")
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("add", *files)
        self.git("commit", "-qm", "base")
        self.git("update-ref", f"refs/remotes/origin/{self.base}", "HEAD")
        self.git("checkout", "-qb", "feature")

    def commit(self, *files):
        self.git("add", *files)
        self.git("commit", "-qm", "branch commit")

    def test_modified_existing_brain_is_a_hit(self):
        self.make_base()
        (self.repo / "factory" / "brain.md").write_text("tampered brain\n")
        self.commit("factory/brain.md")
        self.assertEqual(gate_module.brain_changes(self.repo), ["M factory/brain.md"])

    def test_deleted_existing_brain_is_a_hit(self):
        self.make_base()
        (self.repo / "factory" / "brain.md").unlink()
        self.commit("factory/brain.md")
        self.assertEqual(gate_module.brain_changes(self.repo), ["D factory/brain.md"])

    def test_renamed_existing_brain_is_a_hit(self):
        self.make_base()
        (self.repo / "factory" / "brain.md").rename(self.repo / "factory" / "renamed.md")
        self.git("add", "factory/brain.md", "factory/renamed.md")
        self.git("commit", "-qm", "branch commit")
        self.assertEqual(gate_module.brain_changes(self.repo), ["R factory/brain.md"])

    def test_added_brain_on_a_base_without_one_is_not_a_hit(self):
        self.make_base(with_brain=False)
        (self.repo / "factory" / "brain.md").write_text("new brain\n")
        self.commit("factory/brain.md")
        self.assertEqual(gate_module.brain_changes(self.repo), [])

    def test_unchanged_brain_is_not_a_hit(self):
        self.make_base()
        (self.repo / "AGENTS.md").write_text("updated docs\n")
        self.commit("AGENTS.md")
        self.assertEqual(gate_module.brain_changes(self.repo), [])


if __name__ == "__main__":
    unittest.main()
