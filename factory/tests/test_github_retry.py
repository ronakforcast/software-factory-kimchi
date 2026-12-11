import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader(
    "factory_job_github_retry", str(ROOT / "factory/bin/job")
)
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_script = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_script)


class GitHubRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        mock.patch.object(job_script, "JOBS", self.jobs).start()
        self.sleep = mock.patch.object(job_script, "sleep").start()
        self.process = mock.patch.object(job_script.subprocess, "run").start()
        self.addCleanup(mock.patch.stopall)

    @staticmethod
    def result(returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(
            ["gh"], returncode, stdout=stdout, stderr=stderr
        )

    def assert_gh_calls(self, args, count):
        self.assertEqual(self.process.call_count, count)
        for invocation in self.process.call_args_list:
            self.assertEqual(invocation.args[0], ["gh", *args])

    def test_immediate_success_does_not_sleep_or_log(self):
        self.process.return_value = self.result(stdout="successful output\n")
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            output = job_script.gh("api", "rate_limit")

        self.assertEqual(output, "successful output\n")
        self.assert_gh_calls(("api", "rate_limit"), 1)
        self.sleep.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")

    def test_transient_recovery_uses_shared_gh_path(self):
        cases = [
            (f"HTTP {status}", f"gh: Server Error (HTTP {status})")
            for status in (500, 502, 503, 504)
        ] + [
            ("connection reset", "read tcp: read: connection reset by peer"),
            ("DNS failure", "dial tcp: lookup api.github.com: no such host"),
            ("timeout", "Post https://api.github.com: context deadline exceeded"),
        ]

        for label, detail in cases:
            with self.subTest(label=label):
                self.process.reset_mock()
                self.process.side_effect = [
                    self.result(1, stderr=detail),
                    self.result(stdout="recovered stdout\n"),
                ]
                self.sleep.reset_mock()
                stderr = io.StringIO()

                with contextlib.redirect_stderr(stderr):
                    output = job_script.gh("api", "rate_limit")

                self.assertEqual(output, "recovered stdout\n")
                self.assert_gh_calls(("api", "rate_limit"), 2)
                self.assertEqual(self.sleep.call_args_list, [mock.call(1)])
                self.assertIn("gh:", stderr.getvalue())
                self.assertIn("retry 1/3 in 1s", stderr.getvalue())

    def test_gh_json_recovers_through_the_same_path(self):
        self.process.side_effect = [
            self.result(1, stderr="gh: Service Unavailable (HTTP 503)"),
            self.result(stdout='{"state": "OPEN"}'),
        ]

        with contextlib.redirect_stderr(io.StringIO()):
            value = job_script.gh_json("pr", "view", "42", "--json", "state")

        self.assertEqual(value, {"state": "OPEN"})
        self.assert_gh_calls(("pr", "view", "42", "--json", "state"), 2)
        self.assertEqual(self.sleep.call_args_list, [mock.call(1)])

    def test_retry_exhaustion_uses_one_two_four_second_backoff(self):
        detail = "gh: Bad Gateway (HTTP 502): final upstream failure"
        self.process.side_effect = [
            self.result(1, stderr="gh: Bad Gateway (HTTP 502): failure-1"),
            self.result(1, stderr="gh: Bad Gateway (HTTP 502): failure-2"),
            self.result(1, stderr="gh: Bad Gateway (HTTP 502): failure-3"),
            self.result(1, stderr=detail),
        ]
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(job_script.ExecutionError) as raised:
                job_script.gh("api", "rate_limit")

        self.assertEqual(
            str(raised.exception), f"`gh api rate_limit` failed: {detail}"
        )
        self.assert_gh_calls(("api", "rate_limit"), 4)
        self.assertEqual(
            self.sleep.call_args_list, [mock.call(1), mock.call(2), mock.call(4)]
        )
        diagnostics = stderr.getvalue().splitlines()
        self.assertEqual(len(diagnostics), 3)
        for number, (delay, diagnostic) in enumerate(zip((1, 2, 4), diagnostics), 1):
            self.assertIn("gh:", diagnostic)
            self.assertIn("HTTP 502", diagnostic)
            self.assertIn(f"retry {number}/3 in {delay}s", diagnostic)

    def test_non_transient_failures_are_not_retried(self):
        cases = [
            (f"HTTP {status}", f"gh: Request failed (HTTP {status})")
            for status in (400, 401, 403, 404, 422)
        ] + [
            ("authentication", "gh: Bad credentials; authenticate with gh auth login"),
            ("validation", "gh: Validation Failed: title is too long"),
        ]

        for label, detail in cases:
            with self.subTest(label=label):
                self.process.reset_mock()
                self.process.side_effect = [self.result(1, stderr=detail)]
                self.sleep.reset_mock()
                stderr = io.StringIO()

                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(job_script.ExecutionError) as raised:
                        job_script.gh("api", "rate_limit")

                self.assertEqual(
                    str(raised.exception), f"`gh api rate_limit` failed: {detail}"
                )
                self.assert_gh_calls(("api", "rate_limit"), 1)
                self.sleep.assert_not_called()
                self.assertEqual(stderr.getvalue(), "")

    def test_malformed_successful_json_is_not_retried(self):
        self.process.return_value = self.result(stdout="not valid JSON")
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(json.JSONDecodeError):
                job_script.gh_json("api", "rate_limit")

        self.assert_gh_calls(("api", "rate_limit"), 1)
        self.sleep.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")

    def test_unrelated_commands_do_not_retry_even_with_transient_text(self):
        commands = [
            ("run", lambda: job_script.run(["python3", "script.py"])),
            (
                "git",
                lambda: job_script.git({"worktree": str(self.root)}, "status"),
            ),
        ]

        for label, invoke in commands:
            with self.subTest(command=label):
                self.process.reset_mock()
                self.process.return_value = self.result(1, stderr="HTTP 502")
                self.sleep.reset_mock()
                stderr = io.StringIO()

                with contextlib.redirect_stderr(stderr):
                    with self.assertRaisesRegex(job_script.ExecutionError, "HTTP 502"):
                        invoke()

                self.assertEqual(self.process.call_count, 1)
                self.assertNotEqual(self.process.call_args.args[0][0], "gh")
                self.sleep.assert_not_called()
                self.assertEqual(stderr.getvalue(), "")

    def test_advance_survives_an_initial_502(self):
        job_id = "025-github-retry"
        folder = self.jobs / job_id
        folder.mkdir()
        (folder / "round-1").mkdir()
        (folder / "decision.md").write_text("ESCALATE\n\n## Why\nNeeds another round.\n")
        feedback = folder / "feedback-1.md"
        feedback.write_text("Try the advance again.\n")
        os.utime(folder / "decision.md", (1_700_000_000, 1_700_000_000))
        os.utime(feedback, (1_700_000_001, 1_700_000_001))
        job = {
            "id": job_id,
            "issue": 24,
            "title": "Retry transient GitHub API failures",
            "pr": None,
            "pr_url": None,
            "branch": f"factory/{job_id}",
            "worktree": str(self.root / "worktree"),
            "stage": "needs-human",
            "round": 1,
            "round_limit": 1,
            "intake": None,
            "agents": {"reviewers": {}},
            "gate": None,
            "reviews": {},
            "cost_usd": 0.0,
            "started": "2025-01-01T00:00:00Z",
            "ended": "2026-01-01T00:00:00Z",
        }
        job_script.save(job)
        self.process.side_effect = [
            self.result(1, stderr="gh: Bad Gateway (HTTP 502)"),
            self.result(stdout=""),
        ]
        stderr = io.StringIO()
        stdout = io.StringIO()

        with mock.patch.object(job_script, "sync", side_effect=lambda value: value), \
                mock.patch.object(job_script, "stop_over_budget", return_value=False), \
                mock.patch.object(job_script, "require_per_job_continuation"), \
                mock.patch.object(job_script, "publish_cost"), \
                mock.patch.object(job_script, "publish_progress"), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            job_script.main(["advance", job_id, "build"])

        saved = json.loads((folder / "job.json").read_text())
        self.assertEqual(saved["stage"], "build")
        self.assertEqual(saved["round"], 2)
        self.assertEqual(saved["retry_active"], {})
        self.assertNotIn("retries", saved)
        self.assertEqual(self.process.call_count, 2)
        self.assertTrue(all(
            invocation.args[0][0] == "gh"
            for invocation in self.process.call_args_list
        ))
        self.assertEqual(self.sleep.call_args_list, [mock.call(1)])
        self.assertIn("retry 1/3 in 1s", stderr.getvalue())
        self.assertIn("HTTP 502", stderr.getvalue())
        self.assertIn(f"{job_id}: build (round 2)", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
