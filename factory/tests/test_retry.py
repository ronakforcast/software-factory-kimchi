import contextlib
import importlib.machinery
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader("factory_job", str(ROOT / "factory/bin/job"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_script = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_script)


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        self.retries = self.root / "retries.json"
        self.write_policy()
        for name, value in (("JOBS", self.jobs), ("RETRIES", self.retries)):
            patcher = mock.patch.object(job_script, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sleep = mock.patch.object(job_script, "sleep").start()
        self.addCleanup(mock.patch.stopall)
        self.comment = mock.patch.object(job_script, "comment").start()
        self.label = mock.patch.object(job_script, "label").start()
        mock.patch.object(job_script, "gh_json", return_value={"isDraft": False}).start()
        mock.patch.object(job_script, "gh").start()
        self.publish_cost = job_script.publish_cost
        mock.patch.object(job_script, "publish_cost").start()
        mock.patch.object(job_script, "transcript_usage", return_value=(0.0, 0)).start()

    def tearDown(self):
        self.temp.cleanup()

    def write_policy(self, initial=60, **limits):
        stages = {stage: {"max_retries": 3} for stage in job_script.RETRY_STAGES}
        for stage, maximum in limits.items():
            stages[stage]["max_retries"] = maximum
        self.retries.write_text(json.dumps({
            "initial_delay_seconds": initial,
            "stages": stages,
        }))

    def make_job(self, job_id="001-test", stage="build", round=1, pr=None):
        folder = self.jobs / job_id
        folder.mkdir()
        (folder / f"round-{round}").mkdir()
        job = {
            "id": job_id,
            "issue": 11,
            "title": "Retry test",
            "pr": pr,
            "pr_url": None,
            "branch": "factory/001-test",
            "worktree": str(self.root),
            "stage": stage,
            "round": round,
            "round_limit": 3,
            "intake": None,
            "agents": {"reviewers": {"code": "model", "ux": "model"}},
            "gate": None,
            "reviews": {},
            "cost_usd": 0.0,
            "started": "2025-01-01T00:00:00Z",
            "ended": None,
        }
        job_script.save(job)
        return job

    def retry(self, job, stage=None, target=None, error="tool timed out"):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            job_script.cmd_retry(job, stage or job["stage"], target, error)
        return output.getvalue().splitlines()[0]

    def saved(self, job):
        return json.loads((self.jobs / job["id"] / "job.json").read_text())

    def test_exponential_backoff_history_and_final_exhaustion(self):
        job = self.make_job()
        original = (job["round"], job["round_limit"])
        results = [self.retry(job, error=f"failure-{n}") for n in range(1, 5)]

        self.assertEqual([r.split()[3] for r in results[:3]], ["1/3", "2/3", "3/3"])
        self.assertTrue(results[-1].startswith("EXHAUSTED:"))
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [60, 120, 240])
        saved = self.saved(job)
        self.assertEqual((saved["round"], saved["round_limit"]), original)
        self.assertEqual(saved["stage"], "needs-human")
        self.assertEqual(saved["retry_active"], {})
        self.assertEqual(len(saved["retries"]), 4)
        for number, entry in enumerate(saved["retries"][:3], 1):
            self.assertEqual(set(entry), {
                "stage", "round", "target", "error", "failed_at", "max_retries",
                "outcome", "retry", "delay_seconds",
            })
            self.assertEqual(entry["stage"], "build")
            self.assertIsNone(entry["target"])
            self.assertEqual(entry["outcome"], "retry")
            self.assertEqual(entry["retry"], number)
            self.assertEqual(entry["delay_seconds"], 60 * 2 ** (number - 1))
            self.assertEqual(entry["max_retries"], 3)
            self.assertRegex(entry["failed_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        exhausted = saved["retries"][-1]
        self.assertEqual(exhausted["outcome"], "exhausted")
        self.assertNotIn("delay_seconds", exhausted)
        self.assertNotIn("retry", exhausted)
        decision = (self.jobs / job["id"] / "decision.md").read_text()
        self.assertTrue(decision.startswith("ESCALATE"))
        self.assertIn("3 allowed retries", decision)
        self.assertIn("failure-4", decision)
        self.comment.assert_called_once()
        self.assertIn("failure-4", self.comment.call_args.args[2])
        self.label.assert_called_once_with("issue", 11, add=job_script.LABELS["needs_human"])

    def test_zero_limit_exhausts_without_sleep(self):
        self.write_policy(build=0)
        job = self.make_job()
        result = self.retry(job, error="first failure")
        self.assertTrue(result.startswith("EXHAUSTED:"))
        self.sleep.assert_not_called()
        self.assertEqual(len(self.saved(job)["retries"]), 1)
        self.assertEqual(self.saved(job)["stage"], "needs-human")

    def test_stage_limits_are_independent_and_validated(self):
        self.write_policy(build=1, gate=2)
        build = self.make_job("001-build", "build")
        gate = self.make_job("002-gate", "gate")
        self.assertIn("1/1", self.retry(build))
        self.assertIn("1/2", self.retry(gate))
        self.write_policy(investigate=2)
        investigation = self.make_job("003-investigate", "investigate")
        self.assertIn("1/2", self.retry(investigation))
        self.write_policy(initial=0)
        with self.assertRaisesRegex(job_script.Refused, "initial_delay_seconds"):
            job_script.retry_policy("build")
        self.write_policy(build=-1)
        with self.assertRaisesRegex(job_script.Refused, "non-negative integer"):
            job_script.retry_policy("build")
        self.write_policy()
        with self.assertRaisesRegex(job_script.Refused, "no retry budget"):
            job_script.retry_policy("unknown")

    def test_reviewers_are_independent_and_new_round_is_fresh(self):
        job = self.make_job(stage="review")
        self.assertIn("1/3", self.retry(job, target="code", error="code failed"))
        self.assertIn("1/3", self.retry(job, target="ux", error="ux failed"))
        self.assertIn("2/3", self.retry(job, target="code", error="code failed again"))

        job_script.next_round(job)
        job_script.save(job)
        self.assertIn("1/3", self.retry(job, target="code", error="new round failure"))
        saved = self.saved(job)
        self.assertEqual(len(saved["retries"]), 4)
        self.assertEqual([e["round"] for e in saved["retries"]], [1, 1, 1, 2])
        self.assertEqual([e["target"] for e in saved["retries"]], ["code", "ux", "code", "code"])
        self.assertEqual(saved["round_limit"], 3)

    def test_successful_stage_transition_clears_only_active_budget(self):
        job = self.make_job(stage="spec", round=0)
        self.retry(job, error="spec tool failed")
        (self.jobs / job["id"] / "spec.md").write_text("# Spec\n")
        job_script.save(job_script.advance(job, "build"))
        saved = self.saved(job)
        self.assertEqual(saved["retry_active"], {})
        self.assertEqual(len(saved["retries"]), 1)
        self.assertEqual(saved["round"], 1)
        self.assertIn("1/3", self.retry(saved, error="build tool failed"))

    def test_cost_publication_remains_best_effort_after_execution_errors(self):
        job = self.make_job()
        job.update(cost_usd=1.23, cost_comment_id=99)
        stderr = io.StringIO()
        with mock.patch.object(job_script, "gh_json",
                               side_effect=job_script.ExecutionError("GitHub unavailable")), \
                contextlib.redirect_stderr(stderr):
            self.publish_cost(job)
        self.assertIn("warning: couldn't publish cost", stderr.getvalue())
        self.assertIn("GitHub unavailable", stderr.getvalue())

    def test_stale_stage_is_a_deterministic_refusal(self):
        job = self.make_job(stage="build")
        with self.assertRaisesRegex(job_script.Refused, "doesn't match running stage"):
            job_script.cmd_retry(job, "gate", None, "stale gate error")
        self.assertNotIn("retries", self.saved(job))
        self.sleep.assert_not_called()

    def test_execution_errors_exit_2_and_refusals_exit_1(self):
        failed = subprocess.CompletedProcess(["tool"], 1, stdout="", stderr="unavailable")
        with mock.patch.object(job_script.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(job_script.ExecutionError, "unavailable"):
                job_script.run(["tool"])
        with self.assertRaises(job_script.Refused):
            job_script.require(False, "illegal transition")

        with mock.patch.object(job_script, "resolve", return_value=self.make_job("001-main")), \
                mock.patch.object(job_script, "cmd_merge", side_effect=job_script.ExecutionError("github down")), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                job_script.main(["merge", "001-main"])
        self.assertEqual(error.exception.code, 2)

        with mock.patch.object(job_script, "resolve", return_value=self.make_job("002-main")), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as refusal:
                job_script.main(["advance", "002-main", "approve"])
        self.assertEqual(refusal.exception.code, 1)

    def test_only_execution_results_invoke_mocked_orchestrator_retry(self):
        def handle(job, stage, result, error="failure"):
            if result == "execution":
                return self.retry(job, stage=stage, error=error)
            return result

        job = self.make_job(stage="build")
        self.assertIn("RETRY:", handle(job, "build", "execution", "agent crashed"))
        deliberate = ["BLOCKED", "CHANGES", "ESCALATE", "merge conflict", "post-sync gate FAIL"]
        for verdict in deliberate:
            self.assertEqual(handle(job, "build", verdict), verdict)
        gate = self.make_job("002-gate", "gate")
        self.assertIn("RETRY:", handle(gate, "gate", "execution", "gate exit 2"))
        self.assertEqual(handle(gate, "gate", "GATE: FAIL (exit 1)"), "GATE: FAIL (exit 1)")
        self.assertEqual(len(self.saved(job)["retries"]), 1)
        self.assertEqual(len(self.saved(gate)["retries"]), 1)
        self.assertEqual(self.sleep.call_count, 2)

    def test_exhausted_history_is_saved_before_pr_notification(self):
        self.write_policy(approve=0)
        job = self.make_job(stage="approve", pr=42, round=2)
        observations = []

        def observe_comment(kind, number, body):
            saved = self.saved(job)
            observations.append((kind, number, saved["retries"][-1]["outcome"]))
            self.assertTrue((self.jobs / job["id"] / "decision.md").exists())

        self.comment.side_effect = observe_comment
        with mock.patch.object(job_script, "gh_json", return_value={"isDraft": True}), \
                mock.patch.object(job_script, "gh") as gh:
            result = self.retry(job, error="final approver crash")
        self.assertTrue(result.startswith("EXHAUSTED:"))
        self.assertEqual(observations, [("pr", 42, "exhausted")])
        gh.assert_called_once_with("pr", "ready", "42")

    def test_merge_execution_errors_propagate_but_deliberate_failures_do_not_retry(self):
        job = self.make_job(stage="merging", pr=42)
        merge_ok = subprocess.CompletedProcess(["git", "merge"], 0, stdout="", stderr="")
        with mock.patch.object(job_script, "pr_state", return_value="OPEN"), \
                mock.patch.object(job_script, "git", return_value=merge_ok), \
                mock.patch.object(job_script.subprocess, "run",
                                  return_value=subprocess.CompletedProcess(["gate"], 2, stdout="", stderr="gate broke")):
            with self.assertRaisesRegex(job_script.ExecutionError, "gate broke"):
                job_script.cmd_merge(job)
        self.assertNotIn("retries", self.saved(job))

        conflict = self.make_job("002-conflict", stage="merging", pr=43)
        conflict_result = subprocess.CompletedProcess(["git", "merge"], 1, stdout="CONFLICT", stderr="")
        with mock.patch.object(job_script, "sync", side_effect=lambda value: value), \
                mock.patch.object(job_script, "pr_state", return_value="OPEN"), \
                mock.patch.object(job_script, "git", return_value=conflict_result):
            job_script.cmd_merge(conflict)
        self.assertEqual(self.saved(conflict)["stage"], "needs-human")
        self.assertNotIn("retries", self.saved(conflict))
        self.sleep.assert_not_called()

        gate_fail = self.make_job("003-gate-fail", stage="merging", pr=44)
        with mock.patch.object(job_script, "pr_state", return_value="OPEN"), \
                mock.patch.object(job_script, "git", return_value=merge_ok), \
                mock.patch.object(job_script.subprocess, "run",
                                  return_value=subprocess.CompletedProcess(["gate"], 1, stdout="FAIL", stderr="")):
            job_script.cmd_merge(gate_fail)
        self.assertEqual(self.saved(gate_fail)["stage"], "needs-human")
        self.assertNotIn("retries", self.saved(gate_fail))


if __name__ == "__main__":
    unittest.main()
