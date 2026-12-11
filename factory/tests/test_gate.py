import importlib.machinery
import importlib.util
import contextlib
import io
import json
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


class GatePhaseTest(unittest.TestCase):
    """Fast/slow phases end to end: real temp scripts, a real temp repo, one log."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.base = gate_module.CONFIG["base_branch"]
        self.repo = self.root / "repo"
        (self.repo / "factory").mkdir(parents=True)
        (self.repo / "AGENTS.md").write_text("docs\n")
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("add", "AGENTS.md")
        self.git("commit", "-qm", "base")
        self.git("update-ref", f"refs/remotes/origin/{self.base}", "HEAD")
        self.git("checkout", "-qb", "feature")
        self.job_id = "090-phase"
        self.factory = self.root / "factory"
        self.job_folder = self.factory / "jobs" / self.job_id
        self.round_dir = self.job_folder / "round-1"
        self.round_dir.mkdir(parents=True)
        (self.job_folder / "job.json").write_text(json.dumps(
            {"id": self.job_id, "worktree": str(self.repo), "round": 1}))
        self.counter = self.root / "runs"
        self.checks = self.write_script("checks.sh", f"echo run >> {self.counter}\necho legacy out\n")
        patcher = mock.patch.object(gate_module, "FACTORY", self.factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(gate_module, "CHECKS", self.checks)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.temp.cleanup)

    def tearDown(self):
        mock.patch.stopall()

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True,
                       capture_output=True, text=True)

    def write_script(self, name, body):
        path = self.factory / name
        path.write_text("#!/usr/bin/env bash\n" + body)
        return path

    def run_gate(self, merge=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        status = 0
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                gate_module.gate(self.job_id, merge=merge)
            except SystemExit as error:
                status = error.code
        return status, stdout.getvalue(), stderr.getvalue()

    def test_fast_failure_skips_slow(self):
        self.write_script("checks-fast.sh", "echo fast out\nexit 1\n")
        self.write_script("checks-slow.sh", "touch slow-marker\necho slow out\n")
        status, out, _ = self.run_gate()
        self.assertEqual(status, 1)
        self.assertFalse((self.repo / "slow-marker").exists(), "slow must never run after a fast failure")
        log = (self.round_dir / "checks.log").read_text()
        self.assertIn("fast out", log)
        self.assertNotIn("slow out", log)
        self.assertIn("Slow checks: skipped (fast checks failed)", log)
        md = (self.round_dir / "checks.md").read_text()
        self.assertIn("GATE: FAIL", md)
        self.assertIn("- Fast checks: failed with exit 1", md)
        self.assertIn("- Slow checks: skipped (fast checks failed)", md)
        self.assertIn("GATE: FAIL (090-phase round 1, fast checks exit 1, "
                      "slow checks skipped (fast checks failed))", out)

    def test_fast_pass_runs_slow_passing_overall(self):
        self.write_script("checks-fast.sh", "echo fast-one\n")
        self.write_script("checks-slow.sh", "echo slow-one\n")
        status, out, _ = self.run_gate()
        self.assertEqual(status, 0)
        log = (self.round_dir / "checks.log").read_text()
        self.assertLess(log.index("fast-one"), log.index("slow-one"),
                        "the slow phase must run after the fast phase")
        self.assertIn("--- fast checks (checks-fast.sh) ---", log)
        self.assertIn("--- slow checks (checks-slow.sh) ---", log)
        md = (self.round_dir / "checks.md").read_text()
        self.assertIn("GATE: PASS", md)
        self.assertIn("- Fast checks: passed in", md)
        self.assertIn("- Slow checks: passed in", md)
        self.assertIn("GATE: PASS (090-phase round 1, fast checks exit 0 in", out)

    def test_slow_failure_fails_overall(self):
        self.write_script("checks-fast.sh", "echo fast-one\n")
        self.write_script("checks-slow.sh", "echo slow-one\nexit 3\n")
        status, out, _ = self.run_gate()
        self.assertEqual(status, 1)
        md = (self.round_dir / "checks.md").read_text()
        self.assertIn("GATE: FAIL", md)
        self.assertIn("- Fast checks: passed in", md)
        self.assertIn("- Slow checks: failed with exit 3", md)
        self.assertIn("GATE: FAIL (090-phase round 1, fast checks exit 0 in", out)

    def test_missing_slow_phase_is_not_configured_not_a_failure(self):
        self.write_script("checks-fast.sh", "echo fast-one\n")
        status, out, _ = self.run_gate()
        self.assertEqual(status, 0)
        md = (self.round_dir / "checks.md").read_text()
        self.assertIn("GATE: PASS", md)
        self.assertIn("- Slow checks: not configured", md)

    def test_missing_fast_phase_runs_slow_alone(self):
        self.write_script("checks-slow.sh", "echo slow-one\n")
        status, out, _ = self.run_gate()
        self.assertEqual(status, 0)
        md = (self.round_dir / "checks.md").read_text()
        self.assertIn("- Fast checks: not configured", md)
        self.assertIn("- Slow checks: passed in", md)

    def test_legacy_fallback_runs_checks_once(self):
        status, out, _ = self.run_gate()
        self.assertEqual(status, 0)
        self.assertEqual(self.counter.read_text().splitlines(), ["run"],
                         "checks.sh must run exactly once in the legacy fallback")
        log = (self.round_dir / "checks.log").read_text()
        self.assertIn("legacy out", log)
        self.assertNotIn("--- fast checks", log)
        md = (self.round_dir / "checks.md").read_text()
        self.assertIn("GATE: PASS", md)
        self.assertRegex(md, r"- checks\.sh passed in \d+s")
        self.assertIn("## checks.sh", md)
        self.assertIn("GATE: PASS (090-phase round 1, checks.sh exit 0 in", out)

    def test_merge_gate_uses_merge_files_and_leaves_checks_md(self):
        self.write_script("checks-fast.sh", "echo fast-one\n")
        self.write_script("checks-slow.sh", "echo slow-one\n")
        status, _, _ = self.run_gate(merge=False)
        self.assertEqual(status, 0)
        before = (self.round_dir / "checks.md").read_bytes()
        status, out, _ = self.run_gate(merge=True)
        self.assertEqual(status, 0)
        self.assertEqual((self.round_dir / "checks.md").read_bytes(), before,
                         "the merge gate must not touch checks.md")
        merge_log = (self.round_dir / "merge-checks.log").read_text()
        self.assertLess(merge_log.index("fast-one"), merge_log.index("slow-one"))
        merge_md = (self.round_dir / "merge-checks.md").read_text()
        self.assertIn("GATE: PASS", merge_md)
        self.assertIn("- Fast checks: passed in", merge_md)
        self.assertIn("- Slow checks: passed in", merge_md)
        self.assertIn("synced with the latest main before merging", merge_md)
        self.assertIn("GATE: PASS (090-phase round 1, fast checks exit 0 in", out)

    def test_a_failing_slow_phase_skips_the_release_tier(self):
        self.write_script("checks-fast.sh", "echo fast-one\n")
        self.write_script("checks-slow.sh", "echo slow-one\nexit 4\n")
        release = self.write_script("release-checks.sh",
                                    "touch \"$RELEASE_EVIDENCE_DIR/sentinel.png\"\nexit 0\n")
        patcher = mock.patch.object(gate_module, "RELEASE_CHECKS", release)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.job_folder / "job.json").write_text(json.dumps(
            {"id": self.job_id, "worktree": str(self.repo), "round": 1,
             "intake": {"surfaces": ["ui"]}}))
        status, _, _ = self.run_gate()
        self.assertEqual(status, 1)
        md = (self.round_dir / "checks.md").read_text()
        self.assertIn("GATE: FAIL", md)
        self.assertIn("Not run: slow gate phase failed", md)
        self.assertFalse((self.round_dir / "release").exists())

    def test_the_release_tier_still_runs_after_both_phases_pass(self):
        self.write_script("checks-fast.sh", "echo fast-one\n")
        self.write_script("checks-slow.sh", "echo slow-one\n")
        release = self.write_script("release-checks.sh",
                                    "echo \"release ran\"\nprintf png > \"$RELEASE_EVIDENCE_DIR/flow.png\"\n")
        patcher = mock.patch.object(gate_module, "RELEASE_CHECKS", release)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.job_folder / "job.json").write_text(json.dumps(
            {"id": self.job_id, "worktree": str(self.repo), "round": 1,
             "intake": {"surfaces": ["ui"]}}))
        status, out, _ = self.run_gate()
        self.assertEqual(status, 0)
        md = (self.round_dir / "checks.md").read_text()
        self.assertIn("GATE: PASS", md)
        self.assertIn("## Release checks", md)
        self.assertIn("release ran", md)
        self.assertIn("release exit 0", out)


if __name__ == "__main__":
    unittest.main()
