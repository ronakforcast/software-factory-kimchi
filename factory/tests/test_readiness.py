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
LOADER = importlib.machinery.SourceFileLoader("factory_job_readiness", str(ROOT / "factory/bin/job"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_script = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_script)


def readiness_of(job):
    return job_script.readiness(job)


class ReadinessLaneTests(unittest.TestCase):
    """Each lane reports exactly passed, failed or not_run, independently."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        jobs_patcher = mock.patch.object(job_script, "JOBS", self.jobs)
        jobs_patcher.start()
        self.addCleanup(jobs_patcher.stop)

    def make_job(self, job_id="001-ready", stage="review", round=1, pr=None,
                 reviewer_names=("code", "ux")):
        folder = self.jobs / job_id
        folder.mkdir()
        (folder / f"round-{round}").mkdir()
        job = {
            "id": job_id,
            "issue": 23,
            "title": "Readiness test",
            "pr": pr,
            "pr_url": f"https://example.com/pr/{pr}" if pr else None,
            "branch": f"factory/{job_id}",
            "worktree": str(self.root / f"{job_id}-missing-worktree"),
            "stage": stage,
            "round": round,
            "round_limit": 3,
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

    def checks_md(self, job, text):
        (job_script.round_dir(job) / "checks.md").write_text(text)

    def review_md(self, job, reviewer, text):
        (job_script.round_dir(job) / f"review-{reviewer}.md").write_text(text)

    # ---- gate lane ----

    def test_gate_lane_missing_pass_fail_and_malformed(self):
        job = self.make_job()
        self.assertEqual(readiness_of(job)["lanes"]["gate"],
                         {"status": "not_run", "detail": "round-1/checks.md is missing"})
        job_round0 = self.make_job(job_id="002-round0", round=0)
        self.assertEqual(readiness_of(job_round0)["lanes"]["gate"],
                         {"status": "not_run", "detail": "no gate has run yet"})
        self.checks_md(job, "GATE: PASS\nCOMMIT: abc\n")
        self.assertEqual(readiness_of(job)["lanes"]["gate"]["status"], "passed")
        self.checks_md(job, "GATE: FAIL\nCOMMIT: abc\n")
        self.assertEqual(readiness_of(job)["lanes"]["gate"]["status"], "failed")
        self.checks_md(job, "GARBAGE HEADER\n\nbody\n")
        lane = readiness_of(job)["lanes"]["gate"]
        self.assertEqual(lane["status"], "failed")
        self.assertIn("GARBAGE HEADER", lane["detail"])

    # ---- reviews lane ----

    def test_review_lane_per_reviewer_states(self):
        job = self.make_job()
        self.review_md(job, "code", "VERDICT: PASS\n\nfine\n")
        self.review_md(job, "ux", "VERDICT: CHANGES\n\nneeds work\n")
        lanes = readiness_of(job)["lanes"]
        self.assertEqual(lanes["reviews"]["reviewers"]["code"],
                         {"status": "passed", "detail": "VERDICT: PASS"})
        self.assertEqual(lanes["reviews"]["reviewers"]["ux"],
                         {"status": "failed", "detail": "VERDICT: CHANGES"})
        self.assertEqual(lanes["reviews"]["status"], "failed")

    def test_review_lane_missing_malformed_and_aggregates(self):
        job = self.make_job()
        self.review_md(job, "code", "no verdict here\n")
        lanes = readiness_of(job)["lanes"]
        self.assertEqual(lanes["reviews"]["reviewers"]["code"]["status"], "failed")
        self.assertIn("no verdict here", lanes["reviews"]["reviewers"]["code"]["detail"])
        self.assertEqual(lanes["reviews"]["status"], "failed")

        job = self.make_job(job_id="003-pending")
        self.review_md(job, "code", "VERDICT: PASS\n")
        lanes = readiness_of(job)["lanes"]
        self.assertEqual(lanes["reviews"]["reviewers"]["ux"],
                         {"status": "not_run", "detail": "no review yet"})
        self.assertEqual(lanes["reviews"]["status"], "not_run")

        job = self.make_job(job_id="004-allpass")
        self.review_md(job, "code", "VERDICT: PASS\n")
        self.review_md(job, "ux", "VERDICT: PASS\n")
        self.assertEqual(readiness_of(job)["lanes"]["reviews"]["status"], "passed")

    def test_review_lane_without_routed_reviewers_is_not_run(self):
        job = self.make_job(reviewer_names=())
        self.assertEqual(readiness_of(job)["lanes"]["reviews"]["status"], "not_run")
        job = self.make_job(job_id="005-noagents", reviewer_names=())
        job["agents"] = None
        self.assertEqual(readiness_of(job)["lanes"]["reviews"]["status"], "not_run")

    # ---- protected paths lane ----

    def test_protected_lane_missing_passed_and_listed(self):
        job = self.make_job()
        self.assertEqual(readiness_of(job)["lanes"]["protected_paths"],
                         {"status": "not_run", "detail": "round-1/checks.md is missing"})
        self.checks_md(job, "GATE: PASS\nCOMMIT: abc\n\n## Protected paths\nNone changed.\n")
        self.assertEqual(readiness_of(job)["lanes"]["protected_paths"],
                         {"status": "passed", "detail": "None changed."})
        self.checks_md(job, "GATE: FAIL\nCOMMIT: abc\n\n## Protected paths\n"
                             "- M factory/checks.sh\n- D factory/config.json\n")
        lane = readiness_of(job)["lanes"]["protected_paths"]
        self.assertEqual(lane["status"], "failed")
        self.assertIn("factory/checks.sh", lane["detail"])
        self.assertIn("factory/config.json", lane["detail"])

    def test_protected_lane_without_section_is_not_run(self):
        job = self.make_job()
        self.checks_md(job, "GATE: PASS\nCOMMIT: abc\n\n## Summary\n- nothing\n")
        self.assertEqual(readiness_of(job)["lanes"]["protected_paths"],
                         {"status": "not_run", "detail": "no protected-path result recorded"})

    # ---- pr and ci lanes ----

    def pr_data(self, state, rollup):
        return {"state": state, "statusCheckRollup": rollup}

    def test_pr_lane_states(self):
        job = self.make_job()
        self.assertEqual(readiness_of(job)["lanes"]["pr"],
                         {"status": "not_run", "detail": "no pull request yet"})
        job = self.make_job(job_id="006-pr", pr=12)
        for state, expected in (("OPEN", "passed"), ("MERGED", "passed"),
                                ("CLOSED", "failed"), ("WHATEVER", "failed")):
            with mock.patch.object(job_script, "gh_json", return_value=self.pr_data(state, [])):
                lane = readiness_of(job)["lanes"]["pr"]
            self.assertEqual(lane["status"], expected, state)
            self.assertIn(str(12), lane["detail"])

    def test_ci_lane_empty_and_rollup_shapes(self):
        job = self.make_job(job_id="007-ci", pr=12)

        def ci_with(rollup):
            with mock.patch.object(job_script, "gh_json", return_value=self.pr_data("OPEN", rollup)):
                return readiness_of(job)["lanes"]["ci"]

        self.assertEqual(ci_with([]),
                         {"status": "not_run", "detail": "no CI checks reported"})
        self.assertEqual(ci_with(None)["status"], "not_run")

        # A pending check run is not_run, never passed.
        lane = ci_with([{"name": "build", "status": "IN_PROGRESS", "conclusion": None}])
        self.assertEqual(lane["status"], "not_run")
        self.assertIn("build", lane["detail"])

        # All-success check runs pass.
        lane = ci_with([
            {"name": "one", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "two", "status": "COMPLETED", "conclusion": "NEUTRAL"},
            {"name": "three", "status": "COMPLETED", "conclusion": "SKIPPED"},
        ])
        self.assertEqual(lane["status"], "passed")

        # One failure fails the lane, with the failing name in the detail.
        lane = ci_with([
            {"name": "good", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "bad", "status": "COMPLETED", "conclusion": "TIMED_OUT"},
        ])
        self.assertEqual(lane["status"], "failed")
        self.assertIn("bad", lane["detail"])

        # Status contexts: SUCCESS passes, FAILURE/ERROR fail, PENDING waits.
        self.assertEqual(ci_with([{"context": "ctx", "state": "SUCCESS"}])["status"], "passed")
        self.assertEqual(ci_with([{"context": "ctx", "state": "FAILURE"}])["status"], "failed")
        self.assertEqual(ci_with([{"context": "ctx", "state": "PENDING"}])["status"], "not_run")

        # not_run outranks passed; failed outranks not_run.
        lane = ci_with([
            {"name": "done", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "waiting", "status": "QUEUED", "conclusion": None},
        ])
        self.assertEqual(lane["status"], "not_run")
        lane = ci_with([
            {"name": "waiting", "status": "QUEUED", "conclusion": None},
            {"name": "bad", "status": "COMPLETED", "conclusion": "FAILURE"},
        ])
        self.assertEqual(lane["status"], "failed")

        # An unrecognizable conclusion is not_run, and unknown shapes too.
        self.assertEqual(ci_with([{"name": "x", "status": "COMPLETED",
                                   "conclusion": "SOMETHING"}])["status"], "not_run")
        self.assertEqual(ci_with([{"name": "x"}])["status"], "not_run")

    # ---- overall verdict ----

    def test_verdict_ready_only_when_every_lane_passed(self):
        job = self.make_job(job_id="008-verdict", pr=12)
        self.checks_md(job, "GATE: PASS\nCOMMIT: abc\n\n## Protected paths\nNone changed.\n")
        self.review_md(job, "code", "VERDICT: PASS\n")
        self.review_md(job, "ux", "VERDICT: PASS\n")
        all_green = self.pr_data("OPEN", [{"name": "ci", "status": "COMPLETED",
                                           "conclusion": "SUCCESS"}])
        with mock.patch.object(job_script, "gh_json", return_value=all_green):
            document = readiness_of(job)
        self.assertEqual(document["verdict"], "READY")
        self.assertEqual({name: lane["status"] for name, lane in document["lanes"].items()},
                         {"gate": "passed", "reviews": "passed", "protected_paths": "passed",
                          "pr": "passed", "ci": "passed"})

        # A pending CI check alone keeps the verdict at NOT-READY.
        pending = self.pr_data("OPEN", [{"name": "ci", "status": "PENDING", "conclusion": None}])
        with mock.patch.object(job_script, "gh_json", return_value=pending):
            document = readiness_of(job)
        self.assertEqual(document["verdict"], "NOT-READY")

        # A failed review alone keeps the verdict at NOT-READY.
        self.review_md(job, "ux", "VERDICT: CHANGES\n")
        with mock.patch.object(job_script, "gh_json", return_value=all_green):
            document = readiness_of(job)
        self.assertEqual(document["verdict"], "NOT-READY")


class ReadinessCliTests(unittest.TestCase):
    """Exit codes, JSON shape, read-only behavior and the sync save path."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        patchers = [mock.patch.object(job_script, name, value)
                    for name, value in (("JOBS", self.jobs),)]
        for patcher in patchers:
            patcher.start()
        self.addCleanup(mock.patch.stopall)
        self.save = mock.patch.object(job_script, "save", wraps=job_script.save).start()
        self.comment = mock.patch.object(job_script, "comment").start()
        self.label = mock.patch.object(job_script, "label").start()
        self.gh = mock.patch.object(job_script, "gh").start()
        self.gh_json = mock.patch.object(
            job_script, "gh_json",
            return_value={"state": "OPEN",
                          "statusCheckRollup": [{"name": "ci", "status": "COMPLETED",
                                                 "conclusion": "SUCCESS"}]}).start()
        self.publish_cost = mock.patch.object(job_script, "publish_cost").start()
        self.publish_progress = mock.patch.object(job_script, "publish_progress").start()
        mock.patch.object(job_script, "transcript_usage", return_value=(0.0, 0)).start()
        mock.patch.object(job_script, "derive_progress", return_value={"activity": None}).start()
        mock.patch.object(job_script, "update_build_timing").start()

    def make_job(self, job_id="010-cli", stage="review", round=1, pr=12):
        folder = self.jobs / job_id
        folder.mkdir()
        (folder / f"round-{round}").mkdir()
        job = {
            "id": job_id, "issue": 68, "title": "CLI readiness", "pr": pr,
            "pr_url": "https://example.com/pr/12", "branch": f"factory/{job_id}",
            "worktree": str(self.root / f"{job_id}-missing-worktree"), "stage": stage,
            "round": round, "round_limit": 3, "intake": None,
            "agents": {"reviewers": {"code": "model", "ux": "model"}},
            "gate": "PASS", "reviews": {}, "retries": [], "retry_active": {},
            "cost_usd": 0.0, "tokens_total": 0, "started": "2025-01-01T00:00:00Z",
            "ended": None, "progress": {"activity": None},
        }
        job_script.save(job)
        (job_script.round_dir(job) / "checks.md").write_text(
            "GATE: PASS\nCOMMIT: abc\n\n## Protected paths\nNone changed.\n")
        for name in ("code", "ux"):
            (job_script.round_dir(job) / f"review-{name}.md").write_text("VERDICT: PASS\n\nok\n")
        return job

    def run_cli(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        status = 0
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                job_script.main(args)
            except SystemExit as error:
                status = error.code
        return status, stdout.getvalue(), stderr.getvalue()

    def ready_job(self):
        job = self.make_job()
        return job

    def test_human_output_exit_codes(self):
        job = self.ready_job()
        status, out, _ = self.run_cli(["readiness", job["id"]])
        self.assertEqual(status, 0)
        self.assertTrue(out.startswith("READINESS: READY"))
        self.assertIn("gate: passed", out)
        self.assertIn("reviews: passed", out)
        self.assertIn("protected_paths: passed", out)
        self.assertIn("pr: passed", out)
        self.assertIn("ci: passed", out)
        self.assertIn("  code: passed", out)

        # Any not_run lane makes it NOT-READY with exit 1.
        (job_script.round_dir(job) / "review-ux.md").unlink()
        status, out, _ = self.run_cli(["readiness", job["id"]])
        self.assertEqual(status, 1)
        self.assertTrue(out.startswith("READINESS: NOT-READY"))

    def test_json_shape_and_exit_codes(self):
        job = self.ready_job()
        status, out, _ = self.run_cli(["readiness", job["id"], "--json"])
        self.assertEqual(status, 0)
        document = json.loads(out)
        self.assertEqual(set(document), {"job", "round", "verdict", "lanes"})
        self.assertEqual(document["job"], job["id"])
        self.assertEqual(document["round"], job["round"])
        self.assertEqual(document["verdict"], "READY")
        self.assertEqual(set(document["lanes"]),
                         {"gate", "reviews", "protected_paths", "pr", "ci"})
        self.assertEqual(set(document["lanes"]["reviews"]["reviewers"]), {"code", "ux"})

        (job_script.round_dir(job) / "review-code.md").write_text("VERDICT: CHANGES\n")
        status, out, _ = self.run_cli(["readiness", job["id"], "--json"])
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(out)["verdict"], "NOT-READY")

    def test_readiness_is_read_only(self):
        job = self.ready_job()
        path = self.jobs / job["id"] / "job.json"
        before = path.read_bytes()
        save_calls = []

        def recording_save(candidate):
            save_calls.append(candidate)

        with mock.patch.object(job_script, "save", side_effect=recording_save):
            status, out, _ = self.run_cli(["readiness", job["id"], "--json"])
        self.assertEqual(status, 0)
        self.assertEqual(save_calls, [])
        self.assertEqual(path.read_bytes(), before, "job.json must be byte-for-byte unchanged")
        self.comment.assert_not_called()
        self.label.assert_not_called()
        self.gh.assert_not_called()
        for call in self.gh_json.call_args_list:
            self.assertEqual(call.args[0], "pr")
            self.assertEqual(call.args[1], "view")

    def test_operational_gh_error_exits_2(self):
        job = self.ready_job()
        with mock.patch.object(job_script, "gh_json",
                               side_effect=job_script.ExecutionError("`gh` failed: no auth")):
            status, out, err = self.run_cli(["readiness", job["id"]])
        self.assertEqual(status, 2)
        self.assertIn("gh", err)

    def test_sync_saves_the_same_verdict(self):
        job = self.ready_job()
        _, json_out, _ = self.run_cli(["readiness", job["id"], "--json"])
        expected = json.loads(json_out)
        status, out, _ = self.run_cli(["sync", job["id"]])
        self.assertEqual(status, 0)
        saved = json.loads((self.jobs / job["id"] / "job.json").read_text())
        self.assertEqual(saved["readiness"], expected)
        self.assertEqual(saved["readiness"]["round"], saved["round"])

    def test_sync_gh_failure_stores_fail_closed(self):
        job = self.ready_job()
        with mock.patch.object(job_script, "gh_json",
                               side_effect=job_script.ExecutionError("`gh` failed: offline")):
            status, out, _ = self.run_cli(["sync", job["id"]])
        self.assertEqual(status, 0, "a sync-time readiness error must not fail the sync")
        saved = json.loads((self.jobs / job["id"] / "job.json").read_text())
        self.assertEqual(saved["readiness"]["verdict"], "NOT-READY")
        self.assertEqual(saved["readiness"]["lanes"]["pr"]["status"], "not_run")
        self.assertTrue(saved["readiness"]["lanes"]["pr"]["detail"].startswith("error:"))
        self.assertTrue(saved["readiness"]["lanes"]["ci"]["detail"].startswith("error:"))

    def test_summary_performs_no_gh_calls(self):
        job = self.ready_job()
        self.gh_json.side_effect = AssertionError("job summary must not call GitHub")
        with mock.patch.object(job_script, "gh",
                               side_effect=AssertionError("job summary must not call gh")):
            status, out, _ = self.run_cli(["summary", job["id"]])
        self.assertEqual(status, 0)
        self.assertIn(job["id"], out)


if __name__ == "__main__":
    unittest.main()
