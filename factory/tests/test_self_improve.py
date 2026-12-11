import contextlib
import importlib.machinery
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scorers import scoring

ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader(
    "factory_self_improve", str(ROOT / "factory/bin/self-improve"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
self_improve = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(self_improve)

DATE = "2026-01-01"
BRANCH = f"self-improve/{DATE}"
DOC_REL = f"factory/improvements/{DATE}-efficiency-rubric.md"
LEAKED = "then the builder echoed ghp_ABCDEFGHIJKLMNOPQRSTUVWX to the console"


class SelfImproveTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        (self.repo / "factory" / "jobs").mkdir(parents=True)
        (self.repo / "factory" / "scorers").mkdir()
        (self.repo / "factory" / "scorers" / "policy.json").write_text(json.dumps({
            "minimum_failures": 10, "judge_model": "test-judge",
            "max_quotes": 3, "max_quote_chars": 120, "max_prompt_chars": 24000}))
        self.worktree = Path(self.temp.name) / "worktree"
        self.worktree.mkdir()
        self.gh_calls = []
        self.git_calls = []
        self.pr_list = "[]"

        def fake_gh(cwd, *args):
            self.gh_calls.append(args)
            if args[:2] == ("pr", "list"):
                return self.pr_list
            return ""

        def fake_git(cwd, *args):
            self.git_calls.append(args)
            return ""

        self.gh = mock.patch.object(self_improve, "gh", side_effect=fake_gh).start()
        self.git = mock.patch.object(self_improve, "git", side_effect=fake_git).start()
        mock.patch.object(self_improve.tempfile, "mkdtemp",
                          return_value=str(self.worktree)).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.temp.cleanup)

    def tearDown(self):
        self.temp.cleanup()

    def add_failure(self, job_id, issue, pr, rubric="efficiency", score=0.42,
                    rationale="Quality gap: " + "detail " * 40, evidence=None):
        folder = self.repo / "factory" / "jobs" / job_id
        folder.mkdir(parents=True)
        (folder / "job.json").write_text(json.dumps(
            {"id": job_id, "issue": issue, "pr": pr, "stage": "merged"}))
        scores = {"job_id": job_id, "issue": issue, "scored_at": "2026-01-01T00:00:00Z",
                  "scores": {
                      "efficiency": {"score": 0.9, "threshold": 0.6, "passed": True,
                                     "rationale": "fine", "evidence": [],
                                     "model": "m", "scored_at": "2026-01-01T00:00:00Z"},
                      "test-quality": {"score": 0.9, "threshold": 0.6, "passed": True,
                                       "rationale": "fine", "evidence": [],
                                       "model": "m", "scored_at": "2026-01-01T00:00:00Z"},
                  }}
        if rubric:
            scores["scores"][rubric] = {
                "score": score, "threshold": 0.6, "passed": score >= 0.6,
                "rationale": rationale, "evidence": evidence or [],
                "model": "m", "scored_at": "2026-01-01T00:00:00Z"}
        (folder / "scores.json").write_text(json.dumps(scores))

    def failures(self, count):
        for index in range(count):
            self.add_failure(f"{index:03d}-job", 10 + index, 40 + index,
                             rubric="efficiency" if index < 6 else "test-quality",
                             rationale=LEAKED if index == 0 else "muddled build loop",
                             evidence=[f"evidence-{index} " + "word " * 40])

    def run_main(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = self_improve.main(["--repo", str(self.repo), "--now", DATE])
        return status, stdout.getvalue(), stderr.getvalue()

    def gh_called(self, *prefix):
        return [call for call in self.gh_calls if call[:len(prefix)] == prefix]

    def test_below_threshold_reports_without_calling_gh(self):
        self.failures(9)
        status, stdout, stderr = self.run_main()
        self.assertEqual(status, 0)
        self.assertIn("9 failing rubric entries", stdout)
        self.assertIn("minimum_failures is 10", stdout)
        self.assertIn("efficiency: 6", stdout)
        self.assertIn("test-quality: 3", stdout)
        self.assertIn("000-job", stdout)
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(self.git_calls, [])
        self.assertFalse((self.repo / "factory" / "improvements").exists())

    def test_zero_failures_reports_quietly(self):
        self.add_failure("001-clean", 11, 41, rubric=None)
        status, stdout, _ = self.run_main()
        self.assertEqual(status, 0)
        self.assertIn("0 failing rubric entries", stdout)
        self.assertEqual(self.gh_calls, [])

    def test_at_threshold_opens_one_draft_pr_with_committed_proposal(self):
        self.failures(10)
        status, stdout, _ = self.run_main()
        self.assertEqual(status, 0)
        self.assertIn("opened draft PR on self-improve/2026-01-01", stdout)

        # The branch was created from a throwaway worktree against the base.
        self.assertIn(("worktree", "add", str(self.worktree), "-b", BRANCH, "main"),
                      self.git_calls)
        # The proposal document was written and committed on that branch.
        doc = self.worktree / DOC_REL
        self.assertTrue(doc.exists())
        proposal = doc.read_text()
        self.assertIn("Self-improvement proposal: efficiency rubric (2026-01-01)", proposal)
        self.assertIn("## Proposed change", proposal)
        self.assertIn("`.kimchi/agents/builder.md`", proposal)
        self.assertIn("factory/jobs/000-job/scores.json", proposal)
        self.assertIn((("add", DOC_REL)), self.git_calls)
        self.assertIn((("commit", "-m", mock.ANY)), self.git_calls)
        self.assertIn((("push", "-u", "origin", BRANCH)), self.git_calls)

        # Exactly one draft PR with the aggregate body.
        creates = self.gh_called("pr", "create")
        self.assertEqual(len(creates), 1)
        args = creates[0]
        self.assertIn("--draft", args)
        self.assertEqual(args[args.index("--head") + 1], BRANCH)
        body = args[args.index("--body") + 1]
        self.assertIn("efficiency: 6", body)
        self.assertIn("test-quality: 4", body)
        self.assertIn("factory/jobs/000-job/scores.json", body)
        self.assertIn("issue #10", body)
        self.assertIn("PR #40", body)
        quotes = [line for line in body.splitlines() if line.startswith("> ")]
        self.assertLessEqual(len(quotes), 3)
        self.assertLessEqual(max(len(quote) for quote in quotes), 122)  # "> " + 120
        self.assertNotIn("ghp_", body)
        self.assertIn("[redacted]", body)

    def test_existing_open_self_improve_pr_skips(self):
        self.failures(10)
        self.pr_list = json.dumps(
            [{"headRefName": "self-improve/2025-12-01", "number": 7, "title": "old"}])
        status, stdout, _ = self.run_main()
        self.assertEqual(status, 0)
        self.assertIn("skipping", stdout)
        self.assertIn("open PR #7", stdout)
        self.assertEqual(self.gh_called("pr", "create"), [])

    def test_existing_self_improve_branch_skips_without_creating_a_pr(self):
        self.failures(10)

        def fake_git(cwd, *args):
            self.git_calls.append(args)
            return "  self-improve/2025-12-01\n" if args[0] == "branch" else ""

        self.git.side_effect = fake_git
        status, stdout, _ = self.run_main()
        self.assertEqual(status, 0)
        self.assertIn("skipping", stdout)
        self.assertEqual(self.gh_called("pr", "create"), [])

    def test_real_git_and_gh_failures_exit_nonzero(self):
        self.failures(10)
        with mock.patch.object(self_improve, "gh", side_effect=RuntimeError("gh down")):
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                status = self_improve.cli(["--repo", str(self.repo), "--now", DATE])
        self.assertEqual(status, 2)
        self.assertIn("gh down", stderr.getvalue())

    def test_collect_failures_tolerates_unreadable_scores(self):
        self.failures(2)
        (self.repo / "factory" / "jobs" / "001-job" / "scores.json").write_text("{broken")
        (self.repo / "factory" / "jobs" / "002-orphan").mkdir()
        (self.repo / "factory" / "jobs" / "002-orphan" / "scores.json").write_text(
            json.dumps({"job_id": "002-orphan", "scores": {
                "efficiency": {"score": 0.1, "threshold": 0.6, "passed": False,
                               "rationale": "r", "evidence": [], "model": "m",
                               "scored_at": "2026-01-01T00:00:00Z"}}}))
        stdout = io.StringIO()
        with contextlib.redirect_stderr(stdout):
            failures = self_improve.collect_failures(self.repo / "factory" / "jobs")
        self.assertEqual(len(failures), 2)
        orphan = next(f for f in failures if f["job_id"] == "002-orphan")
        self.assertIsNone(orphan["issue"])
        self.assertIsNone(orphan["pr"])
        self.assertIn("unreadable", stdout.getvalue())

    def test_quote_composition_redacts_and_bounds(self):
        self.failures(10)
        policy = scoring.load_policy(self.repo / "factory" / "scorers")
        failures = self_improve.collect_failures(self.repo / "factory" / "jobs")
        quotes = self_improve.failure_quotes(failures, policy)
        self.assertEqual(len(quotes), 3)
        for quote in quotes:
            self.assertLessEqual(len(quote), 120)
        self.assertTrue(any(scoring.REDACTED in quote for quote in quotes))
        self.assertFalse(any("ghp_" in quote for quote in quotes))

    def test_proposal_targets_are_never_protected_paths(self):
        for target, _ in self_improve.PROPOSAL_TARGETS.values():
            self.assertNotIn("config.json", target)
            self.assertNotIn("checks.sh", target)


if __name__ == "__main__":
    unittest.main()
