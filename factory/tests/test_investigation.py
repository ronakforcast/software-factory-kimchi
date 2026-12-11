import contextlib
import importlib.machinery
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]

LOADER = importlib.machinery.SourceFileLoader("factory_job_investigation", str(ROOT / "factory/bin/job"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_script = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_script)

ROUTE_LOADER = importlib.machinery.SourceFileLoader("factory_route_investigation", str(ROOT / "factory/bin/route"))
ROUTE_SPEC = importlib.util.spec_from_loader(ROUTE_LOADER.name, ROUTE_LOADER)
route = importlib.util.module_from_spec(ROUTE_SPEC)
ROUTE_LOADER.exec_module(route)

SPAWN_LOADER = importlib.machinery.SourceFileLoader(
    "factory_spawn_investigation", str(ROOT / "factory/bin/spawn"))
SPAWN_SPEC = importlib.util.spec_from_loader(SPAWN_LOADER.name, SPAWN_LOADER)
spawn = importlib.util.module_from_spec(SPAWN_SPEC)
SPAWN_LOADER.exec_module(spawn)

JOB_ID = "026-investigate"
ACCEPT_INTAKE = ("DECISION: ACCEPT\nRISK: medium\nCOMPLEXITY: medium\nSURFACES: ui\n"
                 "RESCOPED: no\n\n## Summary\n- Fine as scoped.\n\n## Scope\nBuild the widget.\n\n## Why\nClear.\n")
QUESTION = "1. Should the widget sort ascending or descending?\n"
EVIDENCE = "- `bin/widget sort` already exists and `tests/test_widget.py` covers it.\n"

REPORT_TEMPLATE = """OUTCOME: {outcome}

## Summary
- Checked the checkout against the issue's claims.

## Checks
- Ran `python3 -m unittest discover -s factory/tests -v`: it passed.

## Findings
- Verified: the widget renders (`src/widget.py`).

## Draft acceptance criteria
{criteria}

## Evidence
{evidence}

## Questions
{questions}
"""


def report(outcome="CONTINUE", criteria="1. The stage appears in the summary.\n",
           evidence="", questions=""):
    return REPORT_TEMPLATE.format(outcome=outcome, criteria=criteria,
                                  evidence=evidence, questions=questions)


def commands(mocked_run):
    return [" ".join(call.args[0]) for call in mocked_run.call_args_list]


class AdvanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        self.dir = self.jobs / JOB_ID
        self.dir.mkdir()
        self.worktree = self.root / "worktree"
        for name, value in (("JOBS", self.jobs), ("RETRIES", ROOT / "factory" / "retries.json")):
            patcher = mock.patch.object(job_script, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.comment = mock.patch.object(job_script, "comment").start()
        self.label = mock.patch.object(job_script, "label").start()
        self.run = mock.patch.object(
            job_script, "run", return_value=SimpleNamespace(returncode=0)).start()
        self.write_issue = mock.patch.object(job_script, "write_issue_md").start()
        self.admission = mock.patch.object(job_script, "require_factory_admission").start()
        mock.patch.object(job_script, "gh_json", return_value={"isDraft": False}).start()
        mock.patch.object(job_script, "gh").start()
        mock.patch.object(job_script, "publish_cost").start()
        mock.patch.object(job_script, "publish_progress").start()
        mock.patch.object(job_script, "transcript_usage", return_value=(0.0, 0)).start()
        self.addCleanup(mock.patch.stopall)

    def tearDown(self):
        self.temp.cleanup()

    def make_job(self, stage="intake", intake=ACCEPT_INTAKE):
        (self.dir / "intake.md").write_text(intake)
        job = {
            "id": JOB_ID, "issue": 55, "title": "Investigation station",
            "pr": None, "pr_url": None, "branch": f"factory/{JOB_ID}",
            "worktree": str(self.worktree), "stage": stage, "round": 0,
            "round_limit": 3,
            "intake": {"decision": "ACCEPT", "risk": "medium", "complexity": "medium",
                       "surfaces": ["ui"], "rescoped": False},
            "agents": {"reviewers": {"code": "auto"}}, "gate": None, "reviews": {},
            "retries": [], "retry_active": {}, "cost_usd": 0.0, "tokens_total": 0,
            "started": "2026-01-01T00:00:00Z", "ended": None,
        }
        job_script.save(job)
        return job

    def saved(self):
        return json.loads((self.dir / "job.json").read_text())

    def write_report(self, **kwargs):
        (self.dir / "investigation.md").write_text(report(**kwargs))

    def test_intake_to_spec_is_refused(self):
        job = self.make_job()
        with self.assertRaisesRegex(job_script.Refused, "not a legal transition"):
            job_script.advance(job, "spec")
        self.assertEqual(self.saved()["stage"], "intake")

    def test_intake_to_investigate_requires_accept_decision(self):
        job = self.make_job(intake=ACCEPT_INTAKE.replace("ACCEPT", "NEEDS-INFO"))
        with self.assertRaisesRegex(job_script.Refused, "DECISION: NEEDS-INFO"):
            job_script.advance(job, "investigate")
        job = self.make_job()
        (self.dir / "intake.md").unlink()
        with self.assertRaisesRegex(job_script.Refused, "DECISION: None"):
            job_script.advance(job, "investigate")

    def test_intake_to_investigate_requires_routed_agents(self):
        job = self.make_job()
        job["agents"] = None
        with self.assertRaisesRegex(job_script.Refused, "route the job first"):
            job_script.advance(job, "investigate")

    def test_intake_to_investigate_comments_and_creates_the_worktree(self):
        job = self.make_job()
        job_script.advance(job, "investigate")
        self.assertEqual(job["stage"], "investigate")
        body = self.comment.call_args.args[2]
        self.assertIn("### Factory intake: ACCEPT", body)
        self.assertIn("Build the widget.", body)
        ran = commands(self.run)
        self.assertTrue(any("fetch origin main" in c for c in ran), ran)
        self.assertTrue(any(
            f"worktree add -B factory/{JOB_ID} {self.worktree} origin/main" in c for c in ran), ran)

    def test_reentered_intake_archives_the_stale_report(self):
        job = self.make_job()
        self.write_report()
        job_script.save(job_script.advance(job, "investigate"))
        self.assertFalse((self.dir / "investigation.md").exists())
        self.assertTrue((self.dir / "investigation-1.md").exists())

        self.write_report(outcome="NEEDS-INFO", questions=QUESTION)
        job_script.save(job_script.advance(self.saved(), "needs-info"))
        self.assertEqual(self.saved()["stage"], "needs-info")
        job_script.save(job_script.advance(self.saved(), "intake"))
        self.assertEqual(self.saved()["stage"], "intake")
        self.assertIsNone(self.saved()["intake"])
        self.assertTrue((self.dir / "intake-1.md").exists())

        # The intake agent re-runs on the author's reply and writes a fresh intake.md.
        self.make_job()
        job_script.save(job_script.advance(self.saved(), "investigate"))
        self.assertFalse((self.dir / "investigation.md").exists())
        self.assertTrue((self.dir / "investigation-2.md").exists())

    def test_investigate_to_spec_requires_continue_and_draft_criteria(self):
        job = self.make_job("investigate")
        with self.assertRaisesRegex(job_script.ExecutionError, "doesn't exist"):
            job_script.advance(job, "spec")
        self.assertEqual(self.saved()["stage"], "investigate")

        self.write_report(outcome="NEEDS-INFO", questions=QUESTION)
        with self.assertRaisesRegex(job_script.Refused, "OUTCOME: NEEDS-INFO, not CONTINUE"):
            job_script.advance(job, "spec")

        (self.dir / "investigation.md").write_text("not a report\n\n## Draft acceptance criteria\n1. x\n")
        with self.assertRaisesRegex(job_script.ExecutionError, "no OUTCOME header"):
            job_script.advance(job, "spec")

        self.write_report(criteria="")
        with self.assertRaisesRegex(job_script.ExecutionError, "Draft acceptance criteria"):
            job_script.advance(job, "spec")
        self.assertEqual(self.saved()["stage"], "investigate")

        self.write_report()
        job_script.advance(job, "spec")
        self.assertEqual(job["stage"], "spec")
        self.assertEqual(job["round"], 0)

    def test_investigate_needs_info_posts_questions_and_resumes(self):
        job = self.make_job("investigate")
        self.write_report(outcome="NEEDS-INFO", questions=QUESTION)
        job_script.save(job_script.advance(job, "needs-info"))
        self.assertEqual(job["stage"], "needs-info")
        self.assertTrue(job["ended"])
        body = self.comment.call_args.args[2]
        self.assertIn("investigation needs info", body)
        self.assertIn("sort ascending", body)
        self.label.assert_called_once_with("issue", 55, add=job_script.LABELS["needs_info"])

        job_script.save(job_script.advance(self.saved(), "intake"))
        self.assertEqual(self.saved()["stage"], "intake")
        self.assertTrue((self.dir / "intake-1.md").exists())
        self.assertTrue((self.dir / "investigation.md").exists())

        self.make_job()
        job_script.save(job_script.advance(self.saved(), "investigate"))
        self.assertEqual(self.saved()["stage"], "investigate")
        self.assertTrue((self.dir / "investigation-1.md").exists())
        self.assertFalse((self.dir / "investigation.md").exists())

    def test_needs_info_report_requires_questions(self):
        job = self.make_job("investigate")
        self.write_report(outcome="NEEDS-INFO")
        with self.assertRaisesRegex(job_script.ExecutionError, "## Questions"):
            job_script.advance(job, "needs-info")
        self.assertEqual(self.saved()["stage"], "investigate")

    def test_no_change_is_terminal_and_removes_the_queue_label(self):
        job = self.make_job("investigate")
        self.worktree.mkdir()
        self.write_report(outcome="NO-CHANGE", evidence=EVIDENCE)
        job_script.advance(job, "no-change")
        self.assertEqual(job["stage"], "no-change")
        self.assertTrue(job["ended"])
        body = self.comment.call_args.args[2]
        self.assertIn("no change needed", body)
        self.assertIn("test_widget.py", body)
        self.label.assert_called_once_with("issue", 55, remove=job_script.LABELS["queue"])
        ran = commands(self.run)
        self.assertTrue(any("worktree remove" in c for c in ran), ran)

    def test_no_change_report_requires_evidence(self):
        job = self.make_job("investigate")
        self.write_report(outcome="NO-CHANGE")
        with self.assertRaisesRegex(job_script.ExecutionError, "## Evidence"):
            job_script.advance(job, "no-change")
        self.assertEqual(self.saved()["stage"], "investigate")
        self.assertIsNone(self.saved()["ended"])

    def test_no_change_job_is_skipped_by_queue_and_listed_by_summary(self):
        job = self.make_job("investigate")
        self.write_report(outcome="NO-CHANGE", evidence=EVIDENCE)
        job_script.save(job_script.advance(job, "no-change"))

        output = io.StringIO()
        with mock.patch.object(job_script, "sync", side_effect=lambda value: value), \
                mock.patch.object(job_script, "budget_warnings", return_value=[]), \
                contextlib.redirect_stdout(output):
            job_script.cmd_summary([JOB_ID])
        self.assertIn("no-change", output.getvalue())

        queue = io.StringIO()
        with mock.patch.object(job_script, "all_jobs", return_value=[self.saved()]), \
                mock.patch.object(job_script, "gh_json", return_value=[{
                    "number": 55, "title": "t", "body": "", "labels": [],
                    "state": "OPEN"}]), \
                contextlib.redirect_stdout(queue):
            job_script.cmd_queue()
        self.assertIn("no change needed", queue.getvalue())

    def test_investigate_retry_budget_and_exhaustion_escalate(self):
        shipped = json.loads((ROOT / "factory" / "retries.json").read_text())
        self.assertEqual(shipped["stages"]["investigate"], {"max_retries": 3})
        delay, maximum = job_script.retry_policy("investigate")
        self.assertEqual((delay, maximum), (shipped["initial_delay_seconds"], 3))

        retries = self.root / "retries.json"
        retries.write_text(json.dumps({
            "initial_delay_seconds": 60,
            "stages": {stage: {"max_retries": 3} for stage in job_script.RETRY_STAGES},
        }))
        with mock.patch.object(job_script, "RETRIES", retries), \
                mock.patch.object(job_script, "sleep") as sleeper:
            job = self.make_job("investigate")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                job_script.cmd_retry(job, "investigate", None, "investigator crashed")
            self.assertRegex(output.getvalue(), r"RETRY: .* investigate 1/3 after 60s")
            self.assertEqual(self.saved()["retry_active"]["targets"][""], 1)

            for number in range(2, 5):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    job_script.cmd_retry(self.saved(), "investigate", None, f"failure {number}")
            self.assertTrue(output.getvalue().startswith("EXHAUSTED:"))
            saved = self.saved()
            self.assertEqual(saved["stage"], "needs-human")
            self.assertEqual([call.args[0] for call in sleeper.call_args_list], [60, 120, 240])
            decision = (self.dir / "decision.md").read_text()
            self.assertTrue(decision.startswith("ESCALATE"))
            self.assertIn("investigate", decision)
            self.assertIn("failure 4", decision)


class LauncherReportTests(unittest.TestCase):
    """The launcher's captured reply is what makes the artifact exist.

    A plan-mode agent cannot write files, so the launcher writes the report
    from the session's reply. These tests cover that path end to end: the
    launcher produces the artifact and the stage validation accepts it.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        # The launcher looks for the job under <repo>/factory/jobs/<id>.
        self.jobs = self.root / "factory" / "jobs"
        self.jobs.mkdir(parents=True)
        self.dir = self.jobs / JOB_ID
        self.dir.mkdir()
        self.worktree = self.root / "worktree"
        for name, value in (("JOBS", self.jobs), ("RETRIES", ROOT / "factory" / "retries.json")):
            patcher = mock.patch.object(job_script, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        mock.patch.object(job_script, "comment").start()
        mock.patch.object(job_script, "label").start()
        mock.patch.object(
            job_script, "run", return_value=SimpleNamespace(returncode=0)).start()
        mock.patch.object(job_script, "write_issue_md").start()
        mock.patch.object(job_script, "require_factory_admission").start()
        mock.patch.object(job_script, "gh_json", return_value={"isDraft": False}).start()
        mock.patch.object(job_script, "gh").start()
        mock.patch.object(job_script, "publish_cost").start()
        mock.patch.object(job_script, "publish_progress").start()
        mock.patch.object(job_script, "transcript_usage", return_value=(0.0, 0)).start()
        self.addCleanup(mock.patch.stopall)

    def tearDown(self):
        self.temp.cleanup()

    def make_repo(self):
        repo = self.root
        (repo / ".kimchi" / "agents").mkdir(parents=True, exist_ok=True)
        (repo / ".kimchi" / "agents" / "investigator.md").write_text("investigator contract\n")
        return repo

    def make_job(self, stage="investigate"):
        (self.dir / "intake.md").write_text(ACCEPT_INTAKE)
        job = {
            "id": JOB_ID, "issue": 55, "title": "Investigation station",
            "pr": None, "pr_url": None, "branch": f"factory/{JOB_ID}",
            "worktree": str(self.worktree), "stage": stage, "round": 0,
            "round_limit": 3,
            "intake": {"decision": "ACCEPT", "risk": "medium", "complexity": "medium",
                       "surfaces": ["ui"], "rescoped": False},
            "agents": {"reviewers": {"code": "auto"}}, "gate": None, "reviews": {},
            "retries": [], "retry_active": {}, "cost_usd": 0.0, "tokens_total": 0,
            "started": "2026-01-01T00:00:00Z", "ended": None,
        }
        job_script.save(job)
        return job

    def spawn_investigator(self, reply, repo):
        def fake_run(command, **kwargs):
            return mock.Mock(returncode=0, stdout=reply)

        with mock.patch.object(spawn.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(spawn, "route_model", return_value="auto"):
            return spawn.main(["investigator", JOB_ID], repo=repo, task="look around")

    def test_the_launcher_writes_the_report_the_stage_validates(self):
        repo = self.make_repo()
        job = self.make_job()
        reply = report()
        self.assertEqual(self.spawn_investigator(reply, repo), 0)

        written = (self.dir / "investigation.md").read_text()
        self.assertEqual(written, reply.strip() + "\n")
        self.assertTrue(written.startswith("OUTCOME: CONTINUE"))

        job_script.advance(job, "spec")
        self.assertEqual(job["stage"], "spec")

    def test_a_launcher_report_without_an_outcome_is_a_retryable_failure(self):
        repo = self.make_repo()
        job = self.make_job()
        self.assertEqual(self.spawn_investigator("I ran out of time.\n", repo), 0)

        with self.assertRaisesRegex(job_script.ExecutionError, "no OUTCOME header"):
            job_script.advance(job, "spec")
        self.assertEqual(job_script.load(JOB_ID)["stage"], "investigate")

    def test_a_failed_run_leaves_no_report_to_validate(self):
        repo = self.make_repo()
        job = self.make_job()

        def fake_run(command, **kwargs):
            return mock.Mock(returncode=3, stdout=report())

        with mock.patch.object(spawn.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(spawn, "route_model", return_value="auto"):
            self.assertEqual(spawn.main(["investigator", JOB_ID], repo=repo, task="x"), 3)

        with self.assertRaisesRegex(job_script.ExecutionError, "doesn't exist"):
            job_script.advance(job, "spec")
        self.assertEqual(job_script.load(JOB_ID)["stage"], "investigate")

    def test_a_retried_run_cannot_reuse_the_previous_report(self):
        repo = self.make_repo()
        job = self.make_job()
        self.assertEqual(self.spawn_investigator(report(), repo), 0)
        self.assertTrue((self.dir / "investigation.md").exists())

        # The run crashes: its reply never becomes a report.
        def fake_run(command, **kwargs):
            return mock.Mock(returncode=3, stdout=report())

        with mock.patch.object(spawn.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(spawn, "route_model", return_value="auto"):
            spawn.main(["investigator", JOB_ID], repo=repo, task="x")

        self.assertFalse((self.dir / "investigation.md").exists())
        self.assertTrue((self.dir / "investigation-1.md").exists())
        with self.assertRaisesRegex(job_script.ExecutionError, "doesn't exist"):
            job_script.advance(job, "spec")


class ContractAndSurfaceTests(unittest.TestCase):
    def read(self, *parts):
        return ROOT.joinpath(*parts).read_text()

    def test_investigator_contract_limits_tools_and_demands_evidence(self):
        text = self.read(".kimchi", "agents", "investigator.md")
        front_matter = text.split("---\n")[1]
        self.assertIn("name: investigator", front_matter)
        self.assertEqual(
            [line for line in front_matter.splitlines() if line.startswith("tools:")],
            ["tools: read, grep, find, ls, bash"])
        self.assertIn("untrusted", text)
        self.assertIn("intake.md", text)
        self.assertIn("binding", text)
        self.assertIn("investigation.md", text)
        self.assertIn("could not run", text)
        self.assertIn("OUTCOME: CONTINUE | NO-CHANGE | NEEDS-INFO", text)
        for heading in ("## Summary", "## Checks", "## Findings",
                        "## Draft acceptance criteria", "## Evidence", "## Questions"):
            self.assertIn(heading, text)
        self.assertIn("positive evidence", text)
        self.assertIn("security vulnerabilities", text)
        # The agent replies with the report; the factory writes the file.
        self.assertIn("Your reply **is** the report", text)
        self.assertIn("never write that file yourself", text)

    def test_investigator_contract_reports_the_read_only_boundary(self):
        text = self.read(".kimchi", "agents", "investigator.md")
        self.assertIn("plan mode", text)
        self.assertIn("cannot edit or write files", text)

    def test_spec_writer_consumes_the_report_when_present(self):
        text = self.read(".kimchi", "agents", "spec-writer.md")
        self.assertIn("investigation.md", text)
        self.assertIn("when present", text)
        self.assertIn("binding", text)

    def test_route_resolves_investigator_from_the_shipped_models(self):
        self.assertIn("investigator", route.PIPELINE_AGENTS)
        self.assertEqual(route.pipeline_model("investigator"), "auto")

    def test_dashboard_maps_new_stages_into_existing_columns(self):
        html = self.read("factory", "dashboard.html")
        spec_column = next(line for line in html.splitlines() if "label: 'Spec'" in line)
        self.assertIn("'investigate'", spec_column)
        done_column = next(line for line in html.splitlines() if "label: 'Done'" in line)
        self.assertIn("'no-change'", done_column)
        columns = [line for line in html.splitlines() if "label: '" in line]
        self.assertEqual(len(columns), 7)
        self.assertIn("investigate: 'investigator'", html)
        self.assertIn("'intake', 'investigate', 'spec'", html)
        self.assertIn("no-change", next(
            line for line in html.splitlines() if "NO_SLOT" in line))

    def test_metrics_counts_no_change_as_terminal_non_merged(self):
        loader = importlib.machinery.SourceFileLoader(
            "factory_metrics_investigation", str(ROOT / "factory/bin/metrics"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        metrics = importlib.util.module_from_spec(spec)
        loader.exec_module(metrics)
        self.assertEqual(metrics.TERMINAL_STAGES, {"merged", "rejected", "no-change"})


if __name__ == "__main__":
    unittest.main()
