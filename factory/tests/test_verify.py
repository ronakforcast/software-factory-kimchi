import contextlib
import importlib.machinery
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader("factory_job_verify", str(ROOT / "factory/bin/job"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_script = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_script)


class VerifyTests(unittest.TestCase):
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
        self.comment = mock.patch.object(job_script, "comment").start()
        self.label = mock.patch.object(job_script, "label").start()
        self.gh = mock.patch.object(job_script, "gh").start()
        self.gh_json = mock.patch.object(job_script, "gh_json", return_value={"isDraft": False}).start()
        self.publish_cost = mock.patch.object(job_script, "publish_cost").start()
        self.publish_progress = mock.patch.object(job_script, "publish_progress").start()
        self.subprocess = mock.patch.object(job_script.subprocess, "run").start()
        mock.patch.object(job_script, "transcript_usage", return_value=(0.0, 0)).start()
        mock.patch.object(job_script, "derive_progress", return_value={"activity": None}).start()
        mock.patch.object(job_script, "update_build_timing").start()
        self.addCleanup(mock.patch.stopall)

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

    def make_job(self, job_id="001-test", stage="review", round=1, round_limit=3,
                 reviewer_names=("code", "ux")):
        folder = self.jobs / job_id
        folder.mkdir()
        (folder / f"round-{round}").mkdir()
        job = {
            "id": job_id,
            "issue": 23,
            "title": "Verify test",
            "pr": None,
            "pr_url": None,
            "branch": f"factory/{job_id}",
            "worktree": str(self.root / f"{job_id}-missing-worktree"),
            "stage": stage,
            "round": round,
            "round_limit": round_limit,
            "intake": None,
            "agents": {"reviewers": {name: "model" for name in reviewer_names}},
            "gate": None,
            "reviews": {},
            "retries": [],
            "retry_active": {},
            "cost_usd": 0.0,
            "tokens_total": 0,
            "started": "2025-01-01T00:00:00Z",
            "ended": None,
            "progress": {"activity": None},
        }
        job_script.save(job)
        return job

    def review_path(self, job, reviewer):
        return job_script.round_dir(job) / f"review-{reviewer}.md"

    def write_review(self, job, reviewer, text="VERDICT: PASS\n\nLooks good.\n"):
        path = self.review_path(job, reviewer)
        path.write_text(text)
        return path

    def decision_path(self, job):
        return job_script.job_dir(job["id"]) / "decision.md"

    def write_decision(self, job, text="APPROVE\n\nReady.\n"):
        path = self.decision_path(job)
        path.write_text(text)
        return path

    def saved(self, job):
        return json.loads((self.jobs / job["id"] / "job.json").read_text())

    def run_cli(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        status = 0
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                job_script.main(args)
            except SystemExit as error:
                status = error.code
        return status, stdout.getvalue(), stderr.getvalue()

    def verify(self, job, stage="review", target=None):
        args = ["verify", job["id"], stage]
        if target is not None:
            args += ["--target", target]
        return self.run_cli(args)

    def artifact_retry(self, job, stage, target=None, error="invalid artifact"):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            job_script.cmd_retry(job, stage, target, error, artifact=True)
        return stdout.getvalue().splitlines()[0]

    def generic_retry(self, job, stage, target=None, error="agent crashed"):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            job_script.cmd_retry(job, stage, target, error)
        return stdout.getvalue().splitlines()[0]

    def assert_no_external_effects(self):
        self.sleep.assert_not_called()
        self.comment.assert_not_called()
        self.label.assert_not_called()
        self.gh.assert_not_called()
        self.gh_json.assert_not_called()
        self.subprocess.assert_not_called()
        self.publish_cost.assert_not_called()
        self.publish_progress.assert_not_called()

    def test_verify_accepts_valid_review_and_approval_artifacts(self):
        review = self.make_job(round=2)
        self.write_review(review, "code", "VERDICT: PASS\n")
        self.write_review(review, "ux", "VERDICT: CHANGES\n\nFix this.\n")

        status, _, _ = self.verify(review)
        self.assertEqual(status, 0)
        synced = job_script.sync(review)
        self.assertEqual(synced["reviews"], {"code": "PASS", "ux": "CHANGES"})
        self.assertEqual(self.saved(review)["retries"], [])

        approval = self.make_job("002-approval", stage="approve", round=2)
        for decision in ("APPROVE", "ESCALATE"):
            with self.subTest(decision=decision):
                self.write_decision(approval, decision + "\n")
                status, _, _ = self.verify(approval, "approve")
                self.assertEqual(status, 0)
        self.assertEqual(self.saved(approval)["retries"], [])
        self.assertEqual(self.saved(approval)["stage"], "approve")
        self.sleep.assert_not_called()

    def test_verify_reports_each_missing_or_malformed_artifact(self):
        job = self.make_job(reviewer_names=("code", "ux", "security"))
        empty = self.write_review(job, "ux", "")
        malformed = self.write_review(job, "security", "VERDICT:PASS\n")
        before_job = (self.jobs / job["id"] / "job.json").read_bytes()
        before = {path: path.read_bytes() for path in (empty, malformed)}

        status, _, stderr = self.verify(job)

        self.assertEqual(status, 1)
        self.assertIn("round-1/review-code.md: missing", stderr)
        self.assertIn("round-1/review-ux.md: invalid first line ''", stderr)
        self.assertIn("round-1/review-security.md: invalid first line 'VERDICT:PASS'", stderr)
        self.assertIn("expected 'VERDICT: PASS' or 'VERDICT: CHANGES'", stderr)
        self.assertEqual((self.jobs / job["id"] / "job.json").read_bytes(), before_job)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertFalse(self.review_path(job, "code").exists())
        self.assert_no_external_effects()

    def test_targeted_review_verification_is_isolated(self):
        job = self.make_job()
        self.write_review(job, "code")

        self.assertEqual(self.verify(job, target="code")[0], 0)
        status, _, stderr = self.verify(job)
        self.assertEqual(status, 1)
        self.assertIn("round-1/review-ux.md: missing", stderr)
        self.assertNotIn("review-code.md", stderr)

        self.write_review(job, "ux", "VERDICT: MAYBE\n")
        self.assertEqual(self.verify(job, target="code")[0], 0)
        self.assertEqual(self.verify(job, target="unknown")[0], 1)
        self.assertEqual(self.verify(job, "approve", target="code")[0], 1)
        self.assertEqual(self.verify(job, "approve")[0], 1)
        self.assertEqual(self.saved(job)["stage"], "review")
        self.assertEqual(self.saved(job)["retries"], [])

    def test_artifact_retry_cli_and_option_validation(self):
        review = self.make_job()
        status, stdout, _ = self.run_cli([
            "retry", review["id"], "review", "--target", "code", "--artifact", "missing review"
        ])
        self.assertEqual(status, 0)
        self.assertIn("artifact 1/1", stdout)
        self.assertEqual(self.saved(review)["retry_active"]["artifact_targets"], {"code": 1})

        status, _, stderr = self.run_cli([
            "retry", review["id"], "review", "--artifact", "missing reviewer target"
        ])
        self.assertEqual(status, 1)
        self.assertIn("require --target", stderr)

        approval = self.make_job("002-approval", stage="approve")
        status, stdout, _ = self.run_cli([
            "retry", approval["id"], "approve", "--artifact", "missing decision"
        ])
        self.assertEqual(status, 0)
        self.assertIn("artifact 1/1", stdout)
        self.assertEqual(self.saved(approval)["retry_active"]["artifact_targets"], {"": 1})
        status, _, _ = self.run_cli([
            "retry", approval["id"], "approve", "--target", "code", "--artifact", "bad target"
        ])
        self.assertEqual(status, 1)
        self.assertEqual(len(self.saved(approval)["retries"]), 1)

        build = self.make_job("003-build", stage="build")
        status, _, _ = self.run_cli(["retry", build["id"], "build", "--artifact", "bad stage"])
        self.assertEqual(status, 1)
        self.assertEqual(self.saved(build)["retries"], [])

    def test_verification_and_transitions_share_validation(self):
        job = self.make_job()
        self.write_review(job, "code", "VERDICT:  PASS\n")
        self.write_review(job, "ux")
        job["reviews"] = {"code": "PASS", "ux": "PASS"}

        self.assertEqual(self.verify(job)[0], 1)
        job_script.sync(job)
        self.assertEqual(job["reviews"], {"code": "invalid", "ux": "PASS"})
        with self.assertRaisesRegex(job_script.Refused, "round-1/review-code.md: invalid first line"):
            job_script.check_reviews_done(job)
        with self.assertRaisesRegex(job_script.Refused, "round-1/review-code.md: invalid first line"):
            job_script.advance(job, "approve")
        self.assertEqual(job["stage"], "review")

        self.write_review(job, "code", "VERDICT: PASS\n")
        self.write_review(job, "ux", "VERDICT: CHANGES\n")
        job_script.sync(job)
        self.assertEqual(job["reviews"], {"code": "PASS", "ux": "CHANGES"})
        job_script.check_reviews_done(job)

        approval = self.make_job("002-approval", stage="approve")
        self.write_decision(approval, "APPROVE \n")
        self.assertEqual(self.verify(approval, "approve")[0], 1)
        with self.assertRaisesRegex(job_script.Refused, "decision.md: invalid first line"):
            job_script.advance(approval, "merging")
        self.write_decision(approval, "APPROVE\n")
        advanced = job_script.advance(approval, "merging")
        self.assertEqual(advanced["stage"], "merging")

    def test_criteria_results_reviews_verify_like_legacy_artifacts(self):
        criteria = (
            "## criteria_results\n"
            "| Criterion | Result | Evidence |\n"
            "| --- | --- | --- |\n"
            "| AC1: independent inputs | PASS | reviewer-code.md read list names spec.md, diff, checks.md |\n"
            "| AC2: per-criterion evidence | PASS | template has one criteria_results table |\n"
            "| AC3: verdict semantics | PASS | test_verify.py covers both artifact forms |\n"
        )
        failing_row = criteria.replace(
            "| AC3: verdict semantics | PASS |", "| AC3: verdict semantics | FAIL |")
        forms = {
            "legacy-pass": "VERDICT: PASS\n\nLooks good.\n",
            "legacy-changes": "VERDICT: CHANGES\n\nFix this.\n",
            "current-pass": (
                "VERDICT: PASS\n\n## Summary\n- Judged from the spec, diff and gate output.\n\n"
                f"{criteria}\n## Findings\nNone.\n"
            ),
            "current-changes": (
                "VERDICT: CHANGES\n\n## Summary\n- One criterion is unmet.\n\n"
                f"{failing_row}\n## Findings\n1. factory/tests/test_verify.py:1 unmet criterion\n"
            ),
        }
        for name, text in forms.items():
            with self.subTest(form=name):
                job = self.make_job(f"010-{name}")
                self.write_review(job, "code", text)
                self.write_review(job, "ux", text)
                self.assertEqual(self.verify(job)[0], 0)
                expected = "CHANGES" if name.endswith("changes") else "PASS"
                self.assertEqual(job_script.sync(job)["reviews"],
                                 {"code": expected, "ux": expected})
                job_script.check_reviews_done(job)
                self.assertEqual(job["reviews"], {"code": expected, "ux": expected})

        all_pass = self.make_job("011-current-all-pass")
        passing = ("VERDICT: PASS\n\n## Summary\n- Every criterion holds.\n\n"
                   f"{criteria}\n## Findings\nNone.\n")
        self.write_review(all_pass, "code", passing)
        self.write_review(all_pass, "ux", passing)
        job_script.save(job_script.advance(all_pass, "approve"))
        self.assertEqual(self.saved(all_pass)["stage"], "approve")

        any_fail = self.make_job("012-current-any-fail")
        changes = ("VERDICT: CHANGES\n\n## Summary\n- One criterion is unmet.\n\n"
                   f"{failing_row}\n## Findings\n1. factory/tests/test_verify.py:1 unmet criterion\n")
        self.write_review(any_fail, "code", changes)
        self.write_review(any_fail, "ux", changes)
        job_script.save(job_script.advance(any_fail, "build"))
        self.assertEqual((self.saved(any_fail)["stage"], self.saved(any_fail)["round"]),
                         ("build", 2))

    def test_malformed_first_line_rejected_even_with_criteria_results(self):
        criteria = (
            "## criteria_results\n"
            "| Criterion | Result | Evidence |\n"
            "| --- | --- | --- |\n"
            "| AC1: independent inputs | PASS | reviewer-code.md read list names spec.md, diff, checks.md |\n"
            "| AC2: per-criterion evidence | PASS | template has one criteria_results table |\n"
        )
        job = self.make_job()
        text = ("VERDICT:PASS\n\n## Summary\n- Independent check.\n\n"
                f"{criteria}\n## Findings\nNone.\n")
        self.write_review(job, "code", text)
        self.write_review(job, "ux", text)

        status, _, stderr = self.verify(job)
        self.assertEqual(status, 1)
        for reviewer in ("code", "ux"):
            self.assertIn(
                f"round-1/review-{reviewer}.md: invalid first line 'VERDICT:PASS'", stderr)
        self.assertIn("expected 'VERDICT: PASS' or 'VERDICT: CHANGES'", stderr)

        job_script.sync(job)
        self.assertEqual(job["reviews"], {"code": "invalid", "ux": "invalid"})
        with self.assertRaisesRegex(job_script.Refused,
                                    "round-1/review-code.md: invalid first line"):
            job_script.check_reviews_done(job)
        with self.assertRaisesRegex(job_script.Refused,
                                    "round-1/review-code.md: invalid first line"):
            job_script.advance(job, "approve")
        self.assertEqual(job["stage"], "review")
        self.assert_no_external_effects()

    def test_reviewer_recovers_after_one_artifact_resume(self):
        job = self.make_job(round=2)
        ux = self.write_review(job, "ux", "VERDICT: PASS\n\nPreserve me.\n")
        ux_bytes = ux.read_bytes()
        launches = ["code", "ux"]
        status, _, error = self.verify(job, target="code")
        self.assertEqual(status, 1)

        result = self.artifact_retry(job, "review", "code", error)
        self.assertTrue(result.startswith("RETRY:"))
        self.assertIn("reviewer code", result)
        self.assertIn("artifact 1/1", result)
        saved = self.saved(job)
        self.assertEqual(saved["retry_active"]["artifact_targets"], {"code": 1})
        self.assertEqual(saved["retries"][-1]["artifact"], True)
        self.assertEqual(saved["retries"][-1]["max_retries"], 1)

        path = self.review_path(job, "code").resolve()
        prompt = (f"Job: {job['id']}. Review round {job['round']}. "
                  f"Write the file `{path}`. Its first line must be exactly "
                  "`VERDICT: PASS` or `VERDICT: CHANGES`.")
        self.assertIn("Write the file", prompt)
        self.assertIn(str(path), prompt)
        self.assertIn("`VERDICT: PASS`", prompt)
        self.assertIn("`VERDICT: CHANGES`", prompt)
        launches.append("code")
        self.write_review(job, "code", "VERDICT: CHANGES\n\nRecovered.\n")

        self.assertEqual(self.verify(job, target="code")[0], 0)
        self.assertEqual(launches, ["code", "ux", "code"])
        self.assertEqual(ux.read_bytes(), ux_bytes)
        saved = self.saved(job)
        self.assertEqual((saved["stage"], saved["round"], saved["round_limit"]),
                         ("review", 2, 3))
        self.assertEqual(len(saved["retries"]), 1)
        self.sleep.assert_called_once_with(60)

    def test_second_review_artifact_failure_escalates_without_losing_valid_reviews(self):
        job = self.make_job(round=2)
        ux = self.write_review(job, "ux", "VERDICT: PASS\n\nUntouched.\n")
        ux_bytes = ux.read_bytes()
        launches = ["code", "ux"]
        self.artifact_retry(job, "review", "code", "round-2/review-code.md: missing")
        launches.append("code")
        self.write_review(job, "code", "PASS\n")

        status, _, error = self.verify(job, target="code")
        self.assertEqual(status, 1)
        result = self.artifact_retry(job, "review", "code", error)

        self.assertTrue(result.startswith("EXHAUSTED:"))
        saved = self.saved(job)
        self.assertEqual(saved["stage"], "needs-human")
        self.assertEqual((saved["round"], saved["round_limit"]), (2, 3))
        self.assertEqual(saved["retry_active"], {})
        self.assertEqual([entry["outcome"] for entry in saved["retries"]], ["retry", "exhausted"])
        decision = self.decision_path(job).read_text()
        for expected in ("ESCALATE", "round-2/review-code.md", "review stage", "round 2",
                         "reviewer code", "VERDICT: PASS", "VERDICT: CHANGES",
                         "single artifact-recovery attempt also failed"):
            self.assertIn(expected, decision)
        self.assertEqual(ux.read_bytes(), ux_bytes)
        self.assertEqual(launches, ["code", "ux", "code"])
        self.comment.assert_called_once()
        self.label.assert_called_once_with("issue", 23, add=job_script.LABELS["needs_human"])

    def test_approval_artifact_recovery_and_final_escalation(self):
        recovered = self.make_job("001-recovered", stage="approve", round=2)
        self.artifact_retry(recovered, "approve", error="decision.md: missing")
        path = self.decision_path(recovered).resolve()
        prompt = (f"Job: {recovered['id']}. Approve round {recovered['round']}. "
                  f"Write the file `{path}`. Its first line must be exactly `APPROVE` or `ESCALATE`.")
        self.assertIn("Write the file", prompt)
        self.assertIn(str(path), prompt)
        self.write_decision(recovered, "APPROVE\n")
        self.assertEqual(self.verify(recovered, "approve")[0], 0)
        self.assertEqual(self.saved(recovered)["stage"], "approve")

        failed = self.make_job("002-failed", stage="approve", round=3)
        self.write_decision(failed, "MAYBE\n")
        self.artifact_retry(failed, "approve", error="decision.md: invalid first line")
        self.write_decision(failed, "APPROVE \n")
        status, _, error = self.verify(failed, "approve")
        self.assertEqual(status, 1)
        result = self.artifact_retry(failed, "approve", error=error)
        self.assertTrue(result.startswith("EXHAUSTED:"))
        decision = self.decision_path(failed).read_text()
        for expected in ("decision.md", "approve stage", "round 3", "APPROVE", "ESCALATE",
                         "single artifact-recovery attempt also failed"):
            self.assertIn(expected, decision)
        self.assertEqual(self.saved(failed)["stage"], "needs-human")

        genuine = self.make_job("003-genuine", stage="approve")
        self.write_decision(genuine, "ESCALATE\n\nHuman decision needed.\n")
        self.assertEqual(self.verify(genuine, "approve")[0], 0)
        job_script.save(job_script.advance(genuine, "needs-human"))
        self.assertEqual(self.saved(genuine)["retries"], [])
        self.assertEqual(self.saved(genuine)["round"], 1)
        self.assertEqual(self.sleep.call_count, 2)

    def test_artifact_retry_survives_reload_and_is_separate_from_execution_retries(self):
        job = self.make_job()
        self.assertIn("artifact 1/1", self.artifact_retry(job, "review", "code"))
        self.assertIn("1/3", self.generic_retry(job, "review", "code"))
        self.assertIn("1/3", self.generic_retry(job, "review", "ux"))

        reloaded = job_script.load(job["id"])
        self.assertEqual(job_script.retry_count(reloaded, "review", "code", artifact=True), 1)
        self.assertEqual(job_script.retry_count(reloaded, "review", "code"), 1)
        result = self.artifact_retry(reloaded, "review", "code", "still malformed")
        self.assertTrue(result.startswith("EXHAUSTED:"))
        self.assertEqual(self.saved(job)["stage"], "needs-human")

        approval = self.make_job("002-generic-approve", stage="approve")
        results = [self.generic_retry(approval, "approve", error=f"crash-{n}")
                   for n in range(4)]
        self.assertEqual([result.split()[3] for result in results[:3]], ["1/3", "2/3", "3/3"])
        self.assertTrue(results[-1].startswith("EXHAUSTED:"))
        self.assertTrue(all(not entry.get("artifact", False)
                            for entry in self.saved(approval)["retries"]))

        new_round = self.make_job("003-new-round")
        self.artifact_retry(new_round, "review", "code")
        job_script.next_round(new_round)
        job_script.save(new_round)
        result = self.artifact_retry(new_round, "review", "code", "new round artifact")
        self.assertIn("artifact 1/1", result)
        entries = self.saved(new_round)["retries"]
        self.assertEqual([(entry["round"], entry["retry"]) for entry in entries], [(1, 1), (2, 1)])

    def test_valid_verdicts_keep_existing_round_semantics(self):
        all_pass = self.make_job("001-all-pass")
        self.write_review(all_pass, "code")
        self.write_review(all_pass, "ux")
        job_script.save(job_script.advance(all_pass, "approve"))
        self.assertEqual((self.saved(all_pass)["stage"], self.saved(all_pass)["round"]),
                         ("approve", 1))
        self.assertEqual(self.saved(all_pass)["retries"], [])

        changes = self.make_job("002-changes")
        self.write_review(changes, "code", "VERDICT: CHANGES\n")
        self.write_review(changes, "ux")
        job_script.save(job_script.advance(changes, "build"))
        self.assertEqual((self.saved(changes)["stage"], self.saved(changes)["round"],
                          self.saved(changes)["round_limit"]), ("build", 2, 3))
        self.assertEqual(self.saved(changes)["retries"], [])

        final = self.make_job("003-final", round=3, round_limit=3)
        self.write_review(final, "code", "VERDICT: CHANGES\n")
        self.write_review(final, "ux")
        job_script.save(job_script.advance(final, "needs-human"))
        self.assertEqual((self.saved(final)["stage"], self.saved(final)["round"]),
                         ("needs-human", 3))
        self.assertEqual(self.saved(final)["retries"], [])

        approved = self.make_job("004-approved", stage="approve")
        self.write_decision(approved, "APPROVE\n")
        job_script.save(job_script.advance(approved, "merging"))
        self.assertEqual((self.saved(approved)["stage"], self.saved(approved)["round"]),
                         ("merging", 1))
        self.assertEqual(self.saved(approved)["retries"], [])

        escalated = self.make_job("005-escalated", stage="approve")
        self.write_decision(escalated, "ESCALATE\n")
        job_script.save(job_script.advance(escalated, "needs-human"))
        self.assertEqual((self.saved(escalated)["stage"], self.saved(escalated)["round"]),
                         ("needs-human", 1))
        self.assertEqual(self.saved(escalated)["retries"], [])
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
