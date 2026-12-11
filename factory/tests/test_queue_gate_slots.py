import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader("factory_job", str(ROOT / "factory/bin/job"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_script = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_script)


def hold(path):
    """Hold one flock slot like a running local gate would."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


class QueueGateSlotsTest(unittest.TestCase):
    """`job queue` reports local gate-slot occupancy on stderr, changing nothing."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.factory = Path(self.temp.name) / "factory"
        self.factory.mkdir()
        self.locks = self.factory / ".locks"
        patchers = [
            mock.patch.object(job_script, "FACTORY", self.factory),
            mock.patch.object(job_script, "load_budget", return_value={}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.temp.cleanup)
        self.fds = []
        self.addCleanup(self.release_all)

    def release_all(self):
        for fd in self.fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def hold(self, index):
        fd = hold(self.locks / f"gate-slot-{index}.lock")
        self.fds.append(fd)
        return fd

    def make_job(self, job_id="001-test", issue=11, stage="build"):
        return {
            "id": job_id,
            "issue": issue,
            "title": "Queue test",
            "pr": None,
            "stage": stage,
            "round": 1,
            "cost_usd": 0.0,
            "started": "2026-12-11T00:00:00Z",
        }

    def run_queue(self, jobs, issues):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(job_script, "all_jobs", return_value=jobs), \
                mock.patch.object(job_script, "gh_json", return_value=issues), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            job_script.cmd_queue()
        return stdout.getvalue(), stderr.getvalue()

    def issue(self, number=11, title="Queue test", body=None):
        return {"number": number, "title": title, "body": body}

    def slots_line(self, stderr):
        lines = [line for line in stderr.splitlines() if line.startswith("GATE SLOTS:")]
        self.assertEqual(len(lines), 1, f"exactly one GATE SLOTS line expected: {stderr!r}")
        return lines[0]

    def test_reports_zero_of_two_slots_on_an_absent_pool(self):
        jobs = [self.make_job()]
        stdout, stderr = self.run_queue(jobs, [self.issue()])
        self.assertEqual(self.slots_line(stderr), "GATE SLOTS: 0/2 in use (local)")
        self.assertFalse(self.locks.exists(), "queue observation must not create the pool")

    def test_reports_one_and_two_occupied_slots(self):
        jobs = [self.make_job()]
        issues = [self.issue()]
        _, stderr = self.run_queue(jobs, issues)
        self.assertIn("0/2", stderr)
        self.hold(0)
        _, stderr = self.run_queue(jobs, issues)
        self.assertEqual(self.slots_line(stderr), "GATE SLOTS: 1/2 in use (local)")
        self.hold(1)
        _, stderr = self.run_queue(jobs, issues)
        self.assertEqual(self.slots_line(stderr), "GATE SLOTS: 2/2 in use (local)")

    def test_leftover_unlocked_files_are_not_counted(self):
        self.locks.mkdir()
        (self.locks / "gate-slot-7.lock").touch()
        jobs = [self.make_job()]
        _, stderr = self.run_queue(jobs, [self.issue()])
        self.assertEqual(self.slots_line(stderr), "GATE SLOTS: 0/2 in use (local)")

    def test_queue_does_not_wait_for_a_slot_with_a_gate_queued_behind(self):
        self.locks.mkdir()
        self.hold(0)
        self.hold(1)
        waiting = threading.Event()

        def sleeper(seconds):
            waiting.set()

        thread = threading.Thread(
            target=lambda: gate_acquire_with_sleeper(self.factory, sleeper), daemon=True)
        thread.start()
        self.assertTrue(waiting.wait(5), "the waiting gate must be blocked on the pool")
        started = time.monotonic()
        jobs = [self.make_job()]
        _, stderr = self.run_queue(jobs, [self.issue()])
        elapsed = time.monotonic() - started
        self.assertEqual(self.slots_line(stderr), "GATE SLOTS: 2/2 in use (local)")
        self.assertLess(elapsed, 2.0, "the queue must observe the pool without waiting")
        self.assertTrue(thread.is_alive(), "the waiting gate must still wait")

    def test_stdout_rows_are_identical_regardless_of_occupancy(self):
        jobs = [self.make_job(), self.make_job("002-test", issue=22, stage="review")]
        issues = [self.issue(), self.issue(22, "Second")]
        empty_stdout, _ = self.run_queue(jobs, issues)
        self.hold(0)
        one_stdout, _ = self.run_queue(jobs, issues)
        self.hold(1)
        full_stdout, _ = self.run_queue(jobs, issues)
        self.assertEqual(empty_stdout, one_stdout)
        self.assertEqual(one_stdout, full_stdout)
        self.assertIn("resume\t11\t001-test\tbuild", empty_stdout)
        self.assertIn("resume\t22\t002-test\treview", empty_stdout)

    def test_gate_slots_do_not_change_admission(self):
        # A brand-new issue stays startable while both slots are held.
        self.locks.mkdir()
        self.hold(0)
        self.hold(1)
        stdout, _ = self.run_queue([], [self.issue(33, "Brand new")])
        self.assertIn("new\t33", stdout)
        self.assertNotIn("hold", stdout)

    def test_unavailable_policy_reports_a_diagnostic_without_changing_rows(self):
        (self.factory / "gate.json").write_text('{"gate_slots": 0}')
        jobs = [self.make_job()]
        baseline, _ = self.run_queue(jobs, [self.issue()])
        (self.factory / "gate.json").write_text("{broken")
        stdout, stderr = self.run_queue(jobs, [self.issue()])
        self.assertEqual(stdout, baseline, "actions must survive an unreadable policy")
        line = self.slots_line(stderr)
        self.assertTrue(line.startswith("GATE SLOTS: unavailable"), line)
        self.assertIn("not valid JSON", line)

    def test_configured_capacity_is_reported(self):
        (self.factory / "gate.json").write_text('{"gate_slots": 1}')
        self.hold(0)
        _, stderr = self.run_queue([self.make_job()], [self.issue()])
        self.assertEqual(self.slots_line(stderr), "GATE SLOTS: 1/1 in use (local)")


def gate_acquire_with_sleeper(factory_dir, sleeper):
    with sys.modules["gate_slots"].acquire(factory_dir, 2, sleeper=sleeper):
        pass


if __name__ == "__main__":
    unittest.main()
