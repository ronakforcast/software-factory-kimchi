import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from product import kimchi


SNAKE_USAGE = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 1,
               "cache_read_input_tokens": 2, "cost": {"total": 0.25}}
LEGACY_USAGE = {"input": 3, "output": 4, "cacheRead": 5, "cacheWrite": 6, "cost": {"total": 0.125}}


def write_transcript(path, lines):
    path.write_text("".join(json.dumps(line) + "\n" if not isinstance(line, str) else line + "\n"
                            for line in lines), encoding="utf-8")


class FakeProcess:
    """Stand-in for subprocess.Popen with a controllable lifetime."""

    def __init__(self, args, *, shell=False, cwd=None, env=None, stdout=None, stderr=None,
                 text=False, errors=None, hangs=True, stops_on_terminate=True, output=("", "")):
        self.args = args
        self.shell = shell
        self.cwd = cwd
        self.env = env
        self.returncode = None
        self.terminated = False
        self.killed = False
        self.hangs = hangs
        self.stops_on_terminate = stops_on_terminate
        self.output = output
        self.timeouts = 0

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        if self.returncode is None:
            self.returncode = 0
        return False

    def communicate(self, timeout=None):
        if self.hangs and not (self.terminated and self.stops_on_terminate):
            self.timeouts += 1
            raise subprocess.TimeoutExpired(self.args, timeout)
        if self.returncode is None:
            self.returncode = 0
        return self.output

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.hangs = False
        self.returncode = -9


class UsageExtractionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_sums_snake_legacy_nested_and_noisy_transcripts(self):
        sessions = self.root / "sessions"
        (sessions / "nested").mkdir(parents=True)
        write_transcript(sessions / "one.jsonl", [
            {"type": "user", "message": {"role": "user", "content": "hello"}},
            {"type": "assistant", "message": {"role": "assistant", "usage": SNAKE_USAGE}},
            {"type": "message", "message": {"role": "assistant", "usage": LEGACY_USAGE}},
            {"type": "assistant", "message": {"role": "assistant", "usage": {}}},
            "{not json",
            "",
        ])
        write_transcript(sessions / "nested" / "two.jsonl", [
            # A repeated message id keeps only the newest usage, as in factory/bin/job.
            {"type": "assistant", "message": {"role": "assistant", "id": "m1", "usage": {"input_tokens": 7}}},
            {"type": "assistant", "message": {"role": "assistant", "id": "m1", "usage": {"input_tokens": 9}}},
        ])
        usage = kimchi.extract_usage(sessions)
        self.assertEqual(usage["tokens_total"], 36 + 9)
        self.assertEqual(usage["cost_usd"], 0.375)

    def test_missing_or_empty_session_dirs_extract_to_zero(self):
        self.assertEqual(kimchi.extract_usage(self.root / "missing"), {"cost_usd": 0.0, "tokens_total": 0})
        sessions = self.root / "empty"
        sessions.mkdir()
        self.assertEqual(kimchi.extract_usage(sessions), {"cost_usd": 0.0, "tokens_total": 0})


class InvocationContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.contract = self.root / "agents" / "builder.md"
        self.contract.parent.mkdir(parents=True)
        self.contract.write_text("# builder contract\n", encoding="utf-8")

    def test_agent_command_matches_the_contract_exactly(self):
        argv = kimchi.agent_command("do the work", model="auto", sessions_dir=self.sessions,
                                    contract_path=self.contract)
        self.assertEqual(argv, [
            "kimchi", "-p", "do the work", "--model", "auto",
            "--session-dir", str(self.sessions),
            "--append-system-prompt", str(self.contract),
            "--approve",
        ])

    def test_run_agent_invokes_subprocess_with_contracted_argv_cwd_and_env(self):
        spawned = []

        def fake_popen(args, **kwargs):
            process = FakeProcess(args, hangs=False, **kwargs)
            spawned.append(process)
            return process

        with patch("product.kimchi.subprocess.Popen", fake_popen):
            result = kimchi.run_agent("do the work", model="auto", sessions_dir=self.sessions,
                                      contract_path=self.contract, worktree=self.worktree)
        self.assertEqual(result.returncode, 0)
        self.assertFalse(result.cancelled)
        process, = spawned
        self.assertEqual(process.args, [
            "kimchi", "-p", "do the work", "--model", "auto",
            "--session-dir", str(self.sessions),
            "--append-system-prompt", str(self.contract),
            "--approve",
        ])
        self.assertEqual(process.cwd, str(self.worktree))
        self.assertEqual(process.env["KIMCHI_PERMISSIONS"], "auto")

    def test_run_process_terminates_a_cancelled_subprocess(self):
        process = FakeProcess("sleep 1000")

        def fake_popen(args, **kwargs):
            return process

        with patch("product.kimchi.subprocess.Popen", fake_popen):
            result = kimchi.run_process("sleep 1000", shell=True, cwd=self.root, cancelled=lambda: True,
                                        poll_interval=0.01)
        self.assertTrue(result.cancelled)
        self.assertTrue(process.terminated)
        self.assertFalse(process.killed)
        self.assertEqual(result.returncode, -15)

    def test_run_process_kills_a_subprocess_that_ignores_termination(self):
        process = FakeProcess("sleep 1000", stops_on_terminate=False)

        def fake_popen(args, **kwargs):
            return process

        with patch("product.kimchi.subprocess.Popen", fake_popen):
            result = kimchi.run_process("sleep 1000", shell=True, cwd=self.root, cancelled=lambda: True,
                                        poll_interval=0.01)
        self.assertTrue(result.cancelled)
        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)
        self.assertEqual(result.returncode, -9)

    def test_run_process_returns_output_of_a_fast_subprocess(self):
        process = FakeProcess("echo ok", hangs=False, output=("ok\n", ""))

        def fake_popen(args, **kwargs):
            return process

        with patch("product.kimchi.subprocess.Popen", fake_popen):
            result = kimchi.run_process("echo ok", shell=True, cwd=self.root)
        self.assertEqual((result.returncode, result.stdout, result.stderr, result.cancelled), (0, "ok\n", "", False))


class ModelAndContractTests(unittest.TestCase):
    REPO = "/tmp/repo"

    def test_resolve_model_runs_route_inside_the_project_repo(self):
        calls = []

        def fake_run(args, cwd=None, **kwargs):
            calls.append((args, cwd))
            return subprocess.CompletedProcess(args, 0, stdout="auto\n", stderr="")

        with patch("product.kimchi.subprocess.run", fake_run):
            self.assertEqual(kimchi.resolve_model(self.REPO, "builder"), "auto")
        self.assertEqual(calls, [([f"{self.REPO}/factory/bin/route", "model", "builder"], self.REPO)])

    def test_resolve_model_failures_raise_instead_of_falling_back(self):
        cases = [
            subprocess.CompletedProcess([], 1, stdout="", stderr="no such agent"),
            subprocess.CompletedProcess([], 0, stdout="   \n", stderr=""),
        ]
        for result in cases:
            with self.subTest(returncode=result.returncode), \
                 patch("product.kimchi.subprocess.run", lambda args, cwd=None, **kw: result), \
                 self.assertRaises(kimchi.ModelResolutionError):
                kimchi.resolve_model(self.REPO, "builder")
        with self.subTest("missing route script"), \
             patch("product.kimchi.subprocess.run", side_effect=FileNotFoundError("gone")), \
             self.assertRaises(kimchi.ModelResolutionError):
            kimchi.resolve_model(self.REPO, "builder")

    def test_contract_path_requires_the_agent_contract_file(self):
        with self.assertRaisesRegex(kimchi.KimchiError, "Agent contract not found"):
            kimchi.contract_path(self.REPO, "builder")


class TaskPromptTests(unittest.TestCase):
    def test_task_prompt_carries_request_acceptance_prior_artifacts_and_output_path(self):
        request = {"title": "Native run", "body": "Build the engine", "acceptance": "All tests pass"}
        prior = [{"stage": "spec", "name": "spec.md", "content": "SPEC TEXT"}]
        artifacts = Path("/abs/run/artifacts")
        task = kimchi.build_task(request, "build", prior, artifacts)
        for expected in ("# Task: Native run", "Build the engine", "All tests pass", "SPEC TEXT",
                         "spec/spec.md", str(artifacts / "build.md")):
            self.assertIn(expected, task)
        self.assertIn(f"Write this stage's output to: {artifacts / 'build.md'}", task)

    def test_task_prompt_without_prior_artifacts_or_text_still_names_the_output(self):
        task = kimchi.build_task({"title": "T", "body": "", "acceptance": ""}, "intake", [], Path("/a"))
        self.assertIn("(no request body)", task)
        self.assertIn("(no acceptance criteria provided)", task)
        self.assertIn("(none yet)", task)
        self.assertIn(str(Path("/a") / "intake.md"), task)
