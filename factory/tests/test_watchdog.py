import contextlib
import importlib.machinery
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader("factory_job", str(ROOT / "factory/bin/job"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_script = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_script)

NOW = 1_800_000_000.0
OS_START = "Thu Dec 11 10:00:00 2026"
ALIVE = ("S", 0.2, OS_START)


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.jobs = Path(self.temp.name) / "jobs"
        self.jobs.mkdir()
        jobs_patcher = mock.patch.object(job_script, "JOBS", self.jobs)
        jobs_patcher.start()
        self.addCleanup(jobs_patcher.stop)
        # Nothing here may touch real processes.
        self.real_ps = job_script.ps_snapshot
        ps_patcher = mock.patch.object(job_script, "ps_snapshot", return_value=ALIVE)
        ps_patcher.start()
        self.addCleanup(ps_patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def make_job(self, job_id="001-test", stage="build", round=1):
        job_dir = self.jobs / job_id
        (job_dir / "runtime").mkdir(parents=True, exist_ok=True)
        (job_dir / "job.json").write_text(json.dumps(
            {"id": job_id, "stage": stage, "round": round}))
        return job_dir

    def write_record(self, job_dir, agent="builder", pid=4242, stage="build", round=1,
                     started_epoch=NOW, process_start=OS_START, raw=None, name=None):
        record = {
            "agent": agent,
            "pid": pid,
            "started_at": "2027-01-11T10:00:00Z",
            "started_epoch": started_epoch,
            "stage": stage,
            "round": round,
            "process_start": process_start,
        }
        target = job_dir / "runtime" / (name or f"{agent}-{pid}.json")
        if raw is not None:
            target.write_text(raw)
        else:
            target.write_text(json.dumps(record))
        return target

    def write_transcript(self, job_dir, relative, mtime):
        path = job_dir / "sessions" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"entry": 1}\n')
        import os
        stat = os.stat(path)
        os.utime(path, ns=(stat.st_atime_ns, int(mtime * 1e9)))
        return path

    def suspects(self, idle_minutes=15):
        return job_script.find_stalled_sessions(idle_minutes, current_epoch=NOW)

    # ---- Idle threshold (acceptance criterion 6) ----------------------------

    def test_stale_transcript_with_idle_process_is_reported(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 30 * 60)
        self.write_transcript(job_dir, "agent/2027-01-11/tasks/main.jsonl", NOW - 15 * 60)
        suspects = self.suspects()
        self.assertEqual(len(suspects), 1)
        suspect = suspects[0]
        self.assertEqual(suspect["job"], "001-test")
        self.assertEqual(suspect["agent"], "builder")
        self.assertEqual(suspect["pid"], 4242)
        self.assertAlmostEqual(suspect["idle_minutes"], 15.0)
        self.assertAlmostEqual(suspect["cpu"], 0.2)

    def test_a_more_recent_nested_transcript_suppresses_the_report(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 30 * 60)
        self.write_transcript(job_dir, "agent/old/tasks/main.jsonl", NOW - 20 * 60)
        self.write_transcript(job_dir, "agent/nested/deep/tasks/other.jsonl", NOW - 5 * 60)
        self.assertEqual(self.suspects(), [])

    def test_a_recent_launch_suppresses_old_or_missing_transcripts(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 5 * 60)
        self.write_transcript(job_dir, "agent/old/tasks/main.jsonl", NOW - 40 * 60)
        self.assertEqual(self.suspects(), [])

        fresh = self.make_job("002-fresh")
        self.write_record(fresh, started_epoch=NOW - 5 * 60)
        self.assertEqual(self.suspects(), [], "a missing transcript falls back to the start time")

    def test_a_launch_older_than_the_threshold_is_reported_without_transcripts(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 30 * 60)
        suspects = self.suspects()
        self.assertEqual(len(suspects), 1)
        self.assertAlmostEqual(suspects[0]["idle_minutes"], 30.0)

    def test_idle_minutes_changes_eligibility(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 15 * 60)
        self.assertEqual(job_script.find_stalled_sessions(16, current_epoch=NOW), [])
        self.assertEqual(len(job_script.find_stalled_sessions(14, current_epoch=NOW)), 1)

    def test_invalid_thresholds_are_rejected(self):
        for value in ("0", "-1", "1.5", "abc", ""):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    job_script.cmd_watchdog_args(["--idle-minutes", value])
                self.assertEqual(caught.exception.code, 1)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                job_script.cmd_watchdog_args(["--idle-minutes"])

    # ---- False positives (acceptance criterion 7) ---------------------------

    def test_busy_exited_zombie_or_reused_pids_are_skipped(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 30 * 60)
        cases = {
            "busy": ("R", 45.0, OS_START),
            "zombie": ("Z+", 0.0, OS_START),
            "reused": ("S", 0.0, "Wed Dec 10 09:00:00 2026"),
            "exited": None,
        }
        for label, snapshot in cases.items():
            with self.subTest(case=label), \
                    mock.patch.object(job_script, "ps_snapshot", return_value=snapshot):
                self.assertEqual(self.suspects(), [])

    def test_an_unverifiable_process_start_is_skipped(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 30 * 60, process_start=None)
        self.assertEqual(self.suspects(), [])

    def test_unparseable_ps_output_is_skipped(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 30 * 60)
        with mock.patch.object(job_script, "ps_snapshot", self.real_ps), \
                mock.patch.object(job_script.subprocess, "run",
                                  return_value=mock.Mock(returncode=0, stdout="S 0.2\n")):
            self.assertEqual(self.suspects(), [])

    def test_records_from_an_old_round_or_stage_are_skipped(self):
        job_dir = self.make_job(stage="review", round=3)
        self.write_record(job_dir, agent="reviewer-code", stage="review", round=2,
                          started_epoch=NOW - 30 * 60)
        self.assertEqual(self.suspects(), [])
        self.write_record(job_dir, agent="builder", stage="build", round=3,
                          started_epoch=NOW - 30 * 60, name="old-stage.json")
        self.assertEqual(self.suspects(), [])

    def test_waiting_and_finished_jobs_produce_no_alert(self):
        for stage in ("needs-human", "needs-info", "merged", "rejected", "no-change"):
            with self.subTest(stage=stage):
                job_dir = self.make_job(stage=stage)
                self.write_record(job_dir, started_epoch=NOW - 30 * 60)
                self.assertEqual(self.suspects(), [])

    def test_missing_or_malformed_records_do_not_hide_valid_sessions(self):
        healthy = self.make_job("002-healthy")
        self.write_record(healthy, started_epoch=NOW - 30 * 60)
        broken = self.make_job("001-broken")
        self.write_record(broken, raw="{not json", name="corrupt.json")
        self.write_record(broken, raw="[]", name="not-an-object.json")
        self.write_record(broken, raw=json.dumps({"agent": "builder"}),
                          name="missing-fields.json")
        self.write_record(broken, raw=json.dumps({"agent": "builder", "pid": "x",
                                                  "stage": "build", "round": 1,
                                                  "started_epoch": NOW - 30 * 60,
                                                  "process_start": OS_START}),
                          name="bad-pid.json")
        suspects = self.suspects()
        self.assertEqual([s["job"] for s in suspects], ["002-healthy"])

    # ---- Retry guidance (acceptance criterion 8) ----------------------------

    def test_builder_alert_offers_the_build_retry_command(self):
        job_dir = self.make_job(stage="build", round=1)
        self.write_record(job_dir, agent="builder", stage="build", round=1,
                          started_epoch=NOW - 30 * 60)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            job_script.print_watchdog_report(self.suspects(), 15)
        text = out.getvalue()
        self.assertIn("factory/bin/job retry 001-test build '", text)
        self.assertNotIn("--artifact", text)
        self.assertNotIn("--target", text)
        lowered = text.lower()
        self.assertIn("confirm the original attempt has stopped", lowered)
        self.assertIn("still in the build stage", lowered)

    def test_reviewer_alert_offers_the_targeted_review_retry_command(self):
        job_dir = self.make_job(stage="review", round=2)
        self.write_record(job_dir, agent="reviewer-code", stage="review", round=2,
                          started_epoch=NOW - 30 * 60)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            job_script.print_watchdog_report(self.suspects(), 15)
        text = out.getvalue()
        self.assertIn("factory/bin/job retry 001-test review --target code '", text)
        self.assertNotIn("--artifact", text)
        self.assertIn("confirm the original attempt has stopped", text.lower())
        self.assertIn("still in the review stage", text.lower())

    def test_a_quiet_scan_reports_no_stalls(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            job_script.print_watchdog_report([], 15)
        self.assertIn("no stalled sessions", out.getvalue())

    # ---- Read-only watchdog (acceptance criterion 9) -------------------------

    def test_scan_is_read_only_under_a_held_transition_lock(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 30 * 60)
        self.write_transcript(job_dir, "agent/tasks/main.jsonl", NOW - 30 * 60)

        def boom(*args, **kwargs):
            raise AssertionError("the watchdog must stay read-only")

        # A held job transition lock: load() takes the flock and keeps it.
        held = job_script.load("001-test")
        self.assertEqual(held["stage"], "build")
        with mock.patch.object(job_script, "gh", boom), \
                mock.patch.object(job_script, "gh_json", boom), \
                mock.patch.object(job_script, "save", boom), \
                mock.patch.object(job_script, "comment", boom), \
                mock.patch.object(job_script, "label", boom), \
                mock.patch.object(job_script, "cmd_retry", boom), \
                mock.patch("os.kill", boom):
            suspects = job_script.find_stalled_sessions(15, current_epoch=NOW)
        self.assertEqual(len(suspects), 1)
        self.assertEqual(suspects[0]["retry_command"],
                         "factory/bin/job retry 001-test build 'idle session suspected stall'")

    def test_watchdog_command_reports_without_touching_github(self):
        job_dir = self.make_job(stage="review", round=2)
        self.write_record(job_dir, agent="reviewer-code", stage="review", round=2,
                          started_epoch=NOW - 90 * 60)

        def boom(*args, **kwargs):
            raise AssertionError("the watchdog must not call GitHub")

        def dead(pid):
            return ("S", 0.0, OS_START)

        out = io.StringIO()
        with mock.patch.object(job_script, "gh", boom), \
                mock.patch.object(job_script, "save", boom), \
                mock.patch.object(job_script, "ps_snapshot", side_effect=dead), \
                mock.patch.object(job_script.time, "time", return_value=NOW), \
                contextlib.redirect_stdout(out):
            job_script.cmd_watchdog_args(["--idle-minutes", "60"])
        self.assertIn("factory/bin/job retry 001-test review --target code", out.getvalue())

    def test_watchdog_never_signals_a_process(self):
        job_dir = self.make_job()
        self.write_record(job_dir, started_epoch=NOW - 30 * 60)
        killed = []

        def fake_kill(pid, sig):
            killed.append(pid)

        with mock.patch("os.kill", side_effect=fake_kill):
            self.suspects()
        self.assertEqual(killed, [])


if __name__ == "__main__":
    unittest.main()
