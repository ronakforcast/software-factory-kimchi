import importlib.machinery
import importlib.util
import fcntl
import os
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

import gate_slots  # noqa: E402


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


def hold_slot(path):
    """Hold one flock slot like a running local gate would."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


class LocalChecksTest(unittest.TestCase):
    """The local path of run_checks: gate slots and worker env defaults."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.factory = root / "factory"
        self.factory.mkdir()
        self.worktree = root / "worktree-a"
        self.worktree.mkdir()
        self.log = root / "checks.log"
        self.fds = []
        self.addCleanup(self.temp.cleanup)

    def tearDown(self):
        for fd in self.fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def local(self, **patches):
        patches.setdefault("remote_configured", mock.Mock(return_value=False))
        return mock.patch.multiple(gate_module, FACTORY=self.factory, **patches)

    def test_worker_defaults_for_mocked_cpu_counts(self):
        for cpu, expected in ((1, "2"), (18, "6"), (96, "12"), (None, "2")):
            with self.subTest(cpu=cpu), \
                    mock.patch.object(gate_module.os, "cpu_count", return_value=cpu):
                env = gate_module.local_check_env({})
                for key in gate_module.PARALLEL_DEFAULT_KEYS:
                    self.assertEqual(env[key], expected)

    def test_operator_parallelism_values_win_including_explicitly_empty(self):
        base = {"PYTEST_XDIST_AUTO_NUM_WORKERS": "8",
                "CARGO_BUILD_JOBS": "",
                "CMAKE_BUILD_PARALLEL_LEVEL": ""}
        with mock.patch.object(gate_module.os, "cpu_count", return_value=96):
            env = gate_module.local_check_env(base)
        self.assertEqual(env["PYTEST_XDIST_AUTO_NUM_WORKERS"], "8")
        self.assertEqual(env["CARGO_BUILD_JOBS"], "")
        self.assertEqual(env["CMAKE_BUILD_PARALLEL_LEVEL"], "")

    def test_local_checks_receive_the_defaulted_environment(self):
        seen = {}

        def fake_run(command, **kwargs):
            seen.update(kwargs)
            return mock.Mock(returncode=0, stdout="ok\n", stderr="")

        with self.local(), mock.patch.object(gate_module.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(gate_module.os, "cpu_count", return_value=18):
            code, output, _ = gate_module.run_checks(self.worktree, self.log)
        self.assertEqual(code, 0)
        self.assertEqual(seen["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"], "6")
        self.assertEqual(seen["env"]["CARGO_BUILD_JOBS"], "6")
        self.assertEqual(seen["env"]["CMAKE_BUILD_PARALLEL_LEVEL"], "6")
        self.assertEqual(self.log.read_text(), "ok\n")

    def test_invalid_policy_fails_the_local_gate_with_exit_2_before_checks(self):
        for raw in ('{"gate_slots": 0}', '{"gate_slots": "2"}',
                    '{"gate_slots": true}', '{broken'):
            with self.subTest(raw=raw):
                (self.factory / "gate.json").write_text(raw)
                launched = []

                def fail_launch(command, **kwargs):
                    launched.append(command)
                    return mock.Mock(returncode=0, stdout="", stderr="")

                with self.local(), mock.patch.object(gate_module.subprocess, "run",
                                                     side_effect=fail_launch):
                    with self.assertRaises(SystemExit) as caught:
                        gate_module.run_checks(self.worktree, self.log)
                self.assertEqual(caught.exception.code, 2)
                self.assertEqual(launched, [], "no check may start on a bad policy")
                self.assertFalse((self.factory / ".locks").exists())

    def test_three_local_invocations_share_two_slots_including_a_merge_gate(self):
        (self.factory / "gate.json").write_text('{"gate_slots": 2}')
        lock = threading.Lock()
        started, finished = [], []
        two_started = threading.Event()
        proceed = threading.Event()

        def fake_run(command, **kwargs):
            worktree = str(kwargs["cwd"])
            with lock:
                started.append(worktree)
                if len(started) == 2:
                    two_started.set()
            self.assertTrue(proceed.wait(10), "a started check must finish")
            with lock:
                finished.append(worktree)
            return mock.Mock(returncode=0, stdout="ok\n", stderr="")

        worktrees = []
        for name in ("check-1", "check-2", "merge"):
            path = self.worktree.parent / f"worktree-{name}"
            path.mkdir()
            worktrees.append(path)

        with self.local(), mock.patch.object(gate_module.subprocess, "run", side_effect=fake_run):
            results = {}

            def invoke(worktree, log):
                results[str(worktree)] = gate_module.run_checks(worktree, log, "job-9")

            logs = [self.log, self.log.parent / "b.log", self.log.parent / "merge-checks.log"]
            threads = [threading.Thread(target=invoke, args=(worktree, log))
                       for worktree, log in zip(worktrees, logs)]
            for thread in threads:
                thread.start()
            self.assertTrue(two_started.wait(10), "two checks must start against two slots")
            time.sleep(0.1)
            with lock:
                self.assertEqual(len(started), 2, "the third check must wait for a slot")
                waiting = {str(w) for w in worktrees} - set(started)
            proceed.set()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual(len(finished), 3, "every check must run once a slot frees")
        for worktree in worktrees:
            self.assertEqual(results[str(worktree)][0], 0)
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)
        # The merge gate produced its own round log like any other invocation.
        self.assertEqual(logs[2].read_text(), "ok\n")
        self.assertTrue(waiting, "one invocation must have waited")

    def test_single_slot_serializes_local_checks(self):
        (self.factory / "gate.json").write_text('{"gate_slots": 1}')
        lock = threading.Lock()
        started = []
        one_started = threading.Event()
        proceed = threading.Event()

        def fake_run(command, **kwargs):
            with lock:
                started.append(str(kwargs["cwd"]))
                if len(started) == 1:
                    one_started.set()
            self.assertTrue(proceed.wait(10))
            return mock.Mock(returncode=0, stdout="ok\n", stderr="")

        with self.local(), mock.patch.object(gate_module.subprocess, "run", side_effect=fake_run):
            def invoke(worktree, log):
                gate_module.run_checks(worktree, log, "job-9")

            threads = [threading.Thread(target=invoke, args=(self.worktree, self.log)),
                       threading.Thread(target=invoke,
                                        args=(self.worktree, self.log.parent / "second.log"))]
            for thread in threads:
                thread.start()
            self.assertTrue(one_started.wait(10))
            time.sleep(0.1)
            with lock:
                self.assertEqual(len(started), 1, "one slot must run one check at a time")
            proceed.set()
            for thread in threads:
                thread.join(timeout=10)
        self.assertEqual(gate_slots.occupancy(self.factory, 1), 0)

    def test_slot_is_released_after_a_nonzero_check_exit(self):
        (self.factory / "gate.json").write_text("{}")

        def fake_run(command, **kwargs):
            return mock.Mock(returncode=3, stdout="boom\n", stderr="err\n")

        with self.local(), mock.patch.object(gate_module.subprocess, "run", side_effect=fake_run):
            code, output, _ = gate_module.run_checks(self.worktree, self.log)
        self.assertEqual(code, 3)
        self.assertEqual(output, "boom\nerr\n")
        self.assertEqual(self.log.read_text(), "boom\nerr\n")
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)
        self.assertTrue((self.factory / ".locks" / "gate-slot-0.lock").exists())

    def test_slot_is_released_after_a_check_launch_error(self):
        def fake_run(command, **kwargs):
            raise OSError("no bash")

        with self.local(), mock.patch.object(gate_module.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(OSError):
                gate_module.run_checks(self.worktree, self.log)
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)
        self.assertTrue((self.factory / ".locks" / "gate-slot-0.lock").exists())

    def test_remote_gate_skips_local_slots_entirely(self):
        locks = self.factory / ".locks"
        locks.mkdir()
        self.fds.append(hold_slot(locks / "gate-slot-0.lock"))
        self.fds.append(hold_slot(locks / "gate-slot-1.lock"))
        calls = []

        def remote_checks(worktree, checks, base_branch, job_id, on_output=None):
            calls.append(job_id)
            return 0, "remote ok\n", 1

        with self.local(remote_configured=mock.Mock(return_value=True)), \
                mock.patch.object(gate_module.workspace, "run_checks", side_effect=remote_checks):
            code, output, _ = gate_module.run_checks(self.worktree, self.log, "job-3")
        self.assertEqual(calls, ["job-3"], "the remote gate must run without waiting")
        self.assertEqual(code, 0)
        self.assertEqual(output, "remote ok\n")
        self.assertEqual(self.log.read_text(), "remote ok\n")
        # Both local slots are still only held by this test: the remote path
        # used none of them.
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 2)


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
