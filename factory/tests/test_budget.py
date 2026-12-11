import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader("factory_job", str(ROOT / "factory/bin/job"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_cli = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_cli)
UTC = timezone.utc


class BudgetTestCase(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        root = Path(self.tempdir.name)
        self.factory = root / "factory"
        self.jobs = self.factory / "jobs"
        self.jobs.mkdir(parents=True)
        self.budget = self.factory / "budget.json"
        self.current = datetime(2025, 1, 8, 12, 0, tzinfo=UTC)  # Wednesday
        self.costs = {}
        self.issues = []
        self.replies = {}

        patches = [
            mock.patch.object(job_cli, "REPO", root),
            mock.patch.object(job_cli, "FACTORY", self.factory),
            mock.patch.object(job_cli, "JOBS", self.jobs),
            mock.patch.object(job_cli, "BIN", self.factory / "bin"),
            mock.patch.object(job_cli, "BUDGET", self.budget),
            mock.patch.object(job_cli, "utc_now", side_effect=lambda: self.current),
            mock.patch.object(job_cli, "transcript_usage",
                              side_effect=lambda job: (
                                  self.costs.get(job["id"], job["cost_usd"]),
                                  job.get("tokens_total", 0),
                              )),
            mock.patch.object(job_cli, "publish_cost"),
            mock.patch.object(job_cli, "publish_progress"),
            mock.patch.object(job_cli, "comment"),
            mock.patch.object(job_cli, "label"),
            mock.patch.object(job_cli, "operator", return_value="operator"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        gh_patcher = mock.patch.object(job_cli, "gh_json", side_effect=self.fake_gh_json)
        self.gh_json = gh_patcher.start()
        self.addCleanup(gh_patcher.stop)

    def fake_gh_json(self, *args):
        if args[:2] == ("issue", "list"):
            return [{"body": "", "labels": [], "createdAt": None, **issue}
                    for issue in self.issues]
        if args[:2] == ("pr", "view") and "--json" in args and "isDraft" in args:
            return {"isDraft": False}
        if args[:2] == ("issue", "view"):
            return {"number": int(args[2])}
        raise AssertionError(f"unexpected gh_json call: {args}")

    def set_budget(self, **values):
        self.budget.write_text(json.dumps(values))

    def add_job(self, job_id="001-example", stage="build", cost=0.0,
                started="2025-01-08T09:00:00Z", issue=1, pr=None):
        directory = self.jobs / job_id
        directory.mkdir()
        (directory / ".lock").touch()
        value = {
            "id": job_id,
            "issue": issue,
            "title": job_id,
            "issue_url": f"https://example.test/{issue}",
            "pr": pr,
            "pr_url": None,
            "branch": f"factory/{job_id}",
            "worktree": str(Path(self.tempdir.name) / "missing-worktree"),
            "stage": stage,
            "round": 1,
            "round_limit": 3,
            "intake": None,
            "agents": None,
            "gate": None,
            "reviews": {},
            "cost_usd": cost,
            "started": started,
            "ended": None,
        }
        job_cli.save(value)
        self.costs[job_id] = cost
        return value

    def invoke(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            error = None
            try:
                job_cli.main(argv)
            except SystemExit as exc:
                error = exc
        return error, stdout.getvalue(), stderr.getvalue()

    def queue_output(self):
        error, stdout, stderr = self.invoke(["queue"])
        self.assertIsNone(error, stderr)
        rows = [line.split("\t") for line in stdout.splitlines()
                if not line.startswith("BUDGET WARNING:")]
        self.assertTrue(all(len(row) == 6 for row in rows))
        self.assertTrue(all(row[4] == "-" for row in rows if row[0] != "new"))
        return stdout

    def test_missing_file_and_shipped_defaults_disable_limits(self):
        self.assertEqual(job_cli.load_budget(), {"alert_at": 0.8})
        shipped = json.loads((ROOT / "factory/budget.json").read_text())
        self.assertEqual(shipped.get("alert_at", 0.8), 0.8)
        self.assertTrue(all(shipped.get(key) is None
                            for key in ("per_job_usd", "daily_usd", "weekly_usd")))
        self.set_budget(alert_at=None, per_job_usd=None, daily_usd=None, weekly_usd=None)
        self.assertEqual(job_cli.load_budget()["alert_at"], 0.8)
        self.assertIsNone(job_cli.factory_exhaustion([]))

    def test_start_time_attribution_includes_active_waiting_and_terminal_jobs(self):
        jobs = [
            self.add_job("001-active", "build", 1.25),
            self.add_job("002-waiting", "needs-human", 2.0, issue=2),
            self.add_job("003-finished", "merged", 3.0, issue=3),
            self.add_job("004-old", "build", 20.0,
                         started="2025-01-07T23:59:59Z", issue=4),
        ]
        spend = job_cli.budget_spend(jobs, self.current)
        self.assertEqual(spend, {"daily": 6.25, "weekly": 26.25})
        self.current = datetime(2025, 1, 9, 0, 0, tzinfo=UTC)
        self.assertEqual(job_cli.budget_spend(jobs, self.current),
                         {"daily": 0.0, "weekly": 26.25})

    def test_utc_midnight_and_iso_monday_boundaries_and_resets(self):
        monday = datetime(2025, 1, 13, 0, 0, tzinfo=UTC)
        this_week = self.add_job(started="2025-01-13T00:00:00Z", cost=4.0)
        last_week = self.add_job("002-old", started="2025-01-12T23:59:59Z",
                                 cost=7.0, issue=2)
        self.assertEqual(job_cli.budget_spend([this_week, last_week], monday),
                         {"daily": 4.0, "weekly": 4.0})
        self.assertEqual(job_cli.daily_reset(monday), datetime(2025, 1, 14, tzinfo=UTC))
        self.assertEqual(job_cli.weekly_reset(monday), datetime(2025, 1, 20, tzinfo=UTC))
        note = job_cli.exhaustion_note({"name": "weekly", "spend": 4.0, "limit": 4.0,
                                       "reset": job_cli.weekly_reset(monday)})
        self.assertIn("2025-01-20T00:00:00Z", note)

    def test_daily_exhaustion_refuses_create_before_files_and_holds_new_rows(self):
        self.add_job(cost=10.0)
        self.set_budget(daily_usd=10.0)
        error, stdout, stderr = self.invoke(["create", "9"])
        self.assertIsNotNone(error)
        self.assertIn("daily budget exhausted", stderr)
        self.assertIn("$10.00 of $10.00", stderr)
        self.assertIn("2025-01-09T00:00:00Z", stderr)
        self.assertFalse((self.jobs / "002-new").exists())

        self.issues = [{"number": 1, "title": "running"},
                       {"number": 9, "title": "new work"}]
        output = self.queue_output()
        rows = [line.split("\t") for line in output.splitlines()
                if not line.startswith("BUDGET WARNING:")]
        self.assertEqual(rows[0][:4], ["resume", "1", "001-example", "build"])
        self.assertEqual(rows[1][0], "hold")
        self.assertIn("daily budget exhausted", rows[1][5])

    def test_weekly_exhaustion_blocks_needs_info_resume_but_running_advances(self):
        running = self.add_job("001-running", "spec", 10.0)
        (self.jobs / running["id"] / "spec.md").write_text("# Spec\n")
        waiting = self.add_job("002-waiting", "needs-info", 0.0,
                               started="2025-01-07T10:00:00Z", issue=2)
        (self.jobs / waiting["id"] / "intake.md").write_text("DECISION: NEEDS-INFO\n\nQuestion\n")
        self.set_budget(weekly_usd=10.0)
        self.issues = [{"number": 1, "title": "running"},
                       {"number": 2, "title": "answered"}]
        self.replies[2] = True
        with mock.patch.object(job_cli, "replied_since_question", side_effect=lambda issue: self.replies[issue["number"]]):
            output = self.queue_output()
        rows = [line.split("\t") for line in output.splitlines()
                if not line.startswith("BUDGET WARNING:")]
        self.assertEqual(rows[0][0], "resume")
        self.assertEqual(rows[1][0], "hold")
        self.assertIn("weekly budget exhausted", rows[1][5])
        self.assertIn("2025-01-13T00:00:00Z", rows[1][5])

        error, _, stderr = self.invoke(["advance", waiting["id"], "intake"])
        self.assertIsNotNone(error)
        self.assertIn("weekly budget exhausted", stderr)
        self.assertEqual(job_cli.load(waiting["id"])["stage"], "needs-info")
        self.assertTrue((self.jobs / waiting["id"] / "intake.md").exists())

        error, _, stderr = self.invoke(["advance", running["id"], "build"])
        self.assertIsNone(error, stderr)
        self.assertEqual(job_cli.load(running["id"])["stage"], "build")

    def test_reset_or_raised_limit_restores_admission_without_pause_state(self):
        self.add_job(cost=10.0)
        self.set_budget(daily_usd=10.0)
        with self.assertRaises(job_cli.Refused):
            job_cli.require_factory_admission()
        self.current += timedelta(days=1)
        job_cli.require_factory_admission()
        self.current -= timedelta(days=1)
        self.set_budget(daily_usd=10.01)
        job_cli.require_factory_admission()
        self.assertFalse(any((self.jobs / job_id / "pause").exists()
                             for job_id in ("001-example",)))

    def test_earlier_reset_and_daily_tie_choose_the_reported_budget(self):
        sunday = datetime(2025, 1, 12, 23, 0, tzinfo=UTC)
        exhausted = job_cli.factory_exhaustion(
            [self.add_job(cost=10.0, started="2025-01-12T22:00:00Z")],
            {"alert_at": 0.8, "daily_usd": 10.0, "weekly_usd": 10.0}, sunday)
        self.assertEqual(exhausted["name"], "daily")
        self.assertEqual(exhausted["reset"], datetime(2025, 1, 13, tzinfo=UTC))

    def test_per_job_exact_boundary_and_overrun_escalation(self):
        exact = self.add_job(cost=10.0)
        self.set_budget(per_job_usd=10.0)
        error, output, stderr = self.invoke(["sync", exact["id"]])
        self.assertIsNone(error, stderr)
        self.assertEqual(job_cli.load(exact["id"])["stage"], "build")

        self.costs[exact["id"]] = 10.01
        error, output, stderr = self.invoke(["sync", exact["id"]])
        self.assertIsNone(error, stderr)
        stopped = job_cli.load(exact["id"])
        self.assertEqual(stopped["stage"], "needs-human")
        self.assertEqual(stopped["cost_usd"], 10.01)
        decision = (self.jobs / exact["id"] / "decision.md").read_text()
        self.assertIn("$10.01", decision)
        self.assertIn("$10.00", decision)
        self.assertIn("raise per_job_usd", decision)
        self.assertIn("reject", decision)

    def test_queue_refreshes_and_parks_over_budget_job(self):
        active = self.add_job(cost=11.0)
        self.set_budget(per_job_usd=10.0)
        self.issues = [{"number": 1, "title": "active"}]
        output = self.queue_output()
        self.assertIn("wait\t1\t001-example\tneeds-human", output)
        self.assertEqual(job_cli.load(active["id"])["stage"], "needs-human")

    def test_over_budget_advance_merge_and_feedback_cannot_continue(self):
        active = self.add_job("001-active", "build", 11.0)
        self.set_budget(per_job_usd=10.0)
        error, _, stderr = self.invoke(["advance", active["id"], "gate"])
        self.assertIsNotNone(error)
        self.assertIn("exceeds per_job_usd", stderr)
        self.assertEqual(job_cli.load(active["id"])["stage"], "needs-human")

        error, _, stderr = self.invoke(["feedback", active["id"]])
        self.assertIsNotNone(error)
        self.assertIn("raise per_job_usd", stderr)
        self.assertFalse(list((self.jobs / active["id"]).glob("feedback-*.md")))

        approved = self.add_job("002-approved", "approve", 12.0, issue=2)
        error, _, stderr = self.invoke(["merge", approved["id"]])
        self.assertIsNotNone(error)
        self.assertEqual(job_cli.load(approved["id"])["stage"], "needs-human")

    def test_raised_per_job_limit_resumes_through_feedback_and_rejection_still_works(self):
        stopped = self.add_job("001-stopped", "needs-human", 11.0)
        directory = self.jobs / stopped["id"]
        decision = directory / "decision.md"
        decision.write_text("ESCALATE\n\n## Why\nCost budget exceeded.\n")
        old = datetime.now().timestamp() - 10
        os.utime(decision, (old, old))
        self.set_budget(per_job_usd=10.0)
        error, _, _ = self.invoke(["advance", stopped["id"], "build"])
        self.assertIsNotNone(error)

        self.set_budget(per_job_usd=12.0)
        with mock.patch.object(job_cli.sys, "stdin", io.StringIO("Please continue")):
            error, _, stderr = self.invoke(["feedback", stopped["id"]])
        self.assertIsNone(error, stderr)
        self.assertEqual(job_cli.load(stopped["id"])["stage"], "build")
        self.assertTrue((directory / "feedback-1.md").exists())

        rejected = self.add_job("002-rejected", "needs-human", 11.0, issue=2)
        self.set_budget(per_job_usd=10.0)
        with mock.patch.object(job_cli.sys, "stdin", io.StringIO("Too expensive")):
            error, _, stderr = self.invoke(["reject", rejected["id"]])
        self.assertIsNone(error, stderr)
        self.assertEqual(job_cli.load(rejected["id"])["stage"], "rejected")

    def test_daily_warning_threshold_in_queue_and_summary(self):
        self.add_job(cost=7.99)
        self.set_budget(daily_usd=10.0)
        self.issues = [{"number": 1, "title": "active"}]
        self.assertNotIn("BUDGET WARNING:", self.queue_output())
        error, output, _ = self.invoke(["summary"])
        self.assertIsNone(error)
        self.assertNotIn("BUDGET WARNING:", output)

        self.costs["001-example"] = 8.0
        output = self.queue_output()
        self.assertIn("BUDGET WARNING: daily spend $8.00 of $10.00 (80.0%)", output)
        error, output, _ = self.invoke(["summary"])
        self.assertIsNone(error)
        self.assertIn("BUDGET WARNING: daily spend $8.00 of $10.00 (80.0%)", output)

        self.costs["001-example"] = 10.0
        output = self.queue_output()
        self.assertIn("BUDGET WARNING: daily spend $10.00 of $10.00 (100.0%)", output)
        self.assertTrue(any(line.startswith("resume\t") for line in output.splitlines()))

    def test_weekly_warning_threshold_and_no_limit_compatibility(self):
        self.add_job(cost=8.0)
        self.set_budget(weekly_usd=10.0)
        self.issues = [{"number": 1, "title": "active"}]
        self.assertIn("BUDGET WARNING: weekly spend $8.00 of $10.00 (80.0%)",
                      self.queue_output())
        error, output, _ = self.invoke(["summary"])
        self.assertIsNone(error)
        self.assertIn("BUDGET WARNING: weekly", output)

        self.budget.unlink()
        self.issues.append({"number": 9, "title": "new"})
        with mock.patch.object(job_cli, "CONCURRENCY", 0):
            output = self.queue_output()
        self.assertNotIn("BUDGET WARNING:", output)
        self.assertIn("hold\t9\t-\t-\t-\tconcurrency 0 reached", output)
        self.assertIn("resume\t1\t001-example\tbuild", output)

        ordinary = self.add_job("002-ordinary", "spec", 0.0, issue=2)
        (self.jobs / ordinary["id"] / "spec.md").write_text("# Spec\n")
        error, _, stderr = self.invoke(["advance", ordinary["id"], "build"])
        self.assertIsNone(error, stderr)
        self.assertEqual(job_cli.load(ordinary["id"])["stage"], "build")


if __name__ == "__main__":
    unittest.main()
