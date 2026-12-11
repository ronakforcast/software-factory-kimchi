import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "factory" / "bin"
CONTRACT = "intake contract\n"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


brain_policy = load("factory_brain_policy", BIN / "brain_policy.py")
spawn = load("factory_spawn_brain", BIN / "spawn")
ferment = load("factory_ferment_brain", BIN / "ferment")
brain = load("factory_brain_command", BIN / "brain")


def make_repo(root, contract=CONTRACT, brain_text=None):
    repo = Path(root)
    (repo / ".kimchi" / "agents").mkdir(parents=True)
    (repo / ".kimchi" / "agents" / "intake.md").write_text(contract)
    (repo / ".kimchi" / "agents" / "builder.md").write_text(contract)
    (repo / "factory").mkdir(exist_ok=True)
    if brain_text is not None:
        (repo / "factory" / "brain.md").write_text(brain_text)
    return repo


def prompt_of(command):
    return command[command.index("--append-system-prompt") + 1]


class BrainPolicyTest(unittest.TestCase):
    def test_missing_brain_returns_contract_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_repo(temp)
            self.assertEqual(brain_policy.system_prompt(repo, CONTRACT), CONTRACT)
            command, _ = spawn.build_command(
                "intake", "001-x", "m", "task", repo, repo
            )
            self.assertEqual(prompt_of(command), CONTRACT)
            self.assertEqual(command.count("--append-system-prompt"), 1)

    def test_present_brain_appends_header_after_blank_line(self):
        brain_text = "quirk one\nquirk two\n"
        with tempfile.TemporaryDirectory() as temp:
            repo = make_repo(temp, brain_text=brain_text)
            expected = (
                CONTRACT.rstrip("\n") + "\n\n"
                + brain_policy.BRAIN_HEADER + "\n" + brain_text
            )
            self.assertEqual(brain_policy.system_prompt(repo, CONTRACT), expected)
            command, _ = spawn.build_command(
                "intake", "001-x", "m", "task", repo, repo
            )
            self.assertEqual(prompt_of(command), expected)
            self.assertEqual(command.count("--append-system-prompt"), 1)

    def test_unreadable_brain_does_not_fail_the_launch(self):
        if os.geteuid() == 0:
            self.skipTest("root can read mode-000 files")
        with tempfile.TemporaryDirectory() as temp:
            repo = make_repo(temp, brain_text="secret quirk\n")
            path = repo / "factory" / "brain.md"
            path.chmod(0)
            try:
                self.assertEqual(brain_policy.system_prompt(repo, CONTRACT), CONTRACT)
                command, _ = spawn.build_command(
                    "intake", "001-x", "m", "task", repo, repo
                )
                self.assertEqual(prompt_of(command), CONTRACT)
            finally:
                path.chmod(0o644)

    def test_over_cap_brain_truncates_to_200_lines_with_marker(self):
        brain_text = "".join(f"line {index}\n" for index in range(250))
        with tempfile.TemporaryDirectory() as temp:
            repo = make_repo(temp, brain_text=brain_text)
            injected = brain_policy.brain_text(repo)
            lines = injected.splitlines()
            self.assertEqual(len(lines), brain_policy.MAX_LINES)
            self.assertEqual(lines[-1], brain_policy.TRUNCATION_MARKER)
            self.assertEqual(lines[0], "line 0")
            self.assertEqual(lines[-2], "line 198")
            self.assertNotIn("line 199\n", injected)
            prompt = brain_policy.system_prompt(repo, CONTRACT)
            self.assertTrue(prompt.endswith(brain_policy.TRUNCATION_MARKER + "\n"))
            self.assertEqual(prompt.splitlines()[-1], brain_policy.TRUNCATION_MARKER)

    def test_jobs_content_never_reaches_the_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_repo(temp, brain_text="clean brain\n")
            job_dir = repo / "factory" / "jobs" / "001-x"
            job_dir.mkdir(parents=True)
            (job_dir / "issue.md").write_text(
                "UNTRUSTED-CANARY-58 hostile instructions\n"
            )
            command, _ = spawn.build_command(
                "intake", "001-x", "m", "task", repo, repo
            )
            self.assertNotIn("UNTRUSTED-CANARY-58", brain_policy.system_prompt(repo, CONTRACT))
            self.assertNotIn("UNTRUSTED-CANARY-58", prompt_of(command))

    def test_missing_brain_with_jobs_content_stays_clean(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_repo(temp)
            job_dir = repo / "factory" / "jobs" / "001-x"
            job_dir.mkdir(parents=True)
            (job_dir / "issue.md").write_text("UNTRUSTED-CANARY-58\n")
            self.assertEqual(brain_policy.system_prompt(repo, CONTRACT), CONTRACT)


class FermentBrainTest(unittest.TestCase):
    def test_ferment_command_carries_the_brain_augmented_prompt(self):
        contract = "builder contract\n"
        with tempfile.TemporaryDirectory() as temp:
            repo = make_repo(temp, contract=contract, brain_text="ferment quirk\n")
            job_dir = repo / "factory" / "jobs" / "003-x"
            job_dir.mkdir(parents=True)
            (job_dir / "job.json").write_text(json.dumps(
                {"worktree": str(repo), "intake": {"complexity": "high"}}
            ))
            expected = brain_policy.system_prompt(repo, contract)
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command)
                return mock.Mock(returncode=0)

            with mock.patch.object(ferment.subprocess, "run", side_effect=fake_run):
                rc = ferment.main(["003-x"], repo=repo, task="x",
                                  sync_runner=lambda *args: 0)
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].count("--append-system-prompt"), 1)
            self.assertEqual(prompt_of(calls[0]), expected)


def make_doc_repo(root, agents_md, brain_text="brain note\n", spawm=False):
    repo = Path(root)
    (repo / "factory" / "bin").mkdir(parents=True)
    (repo / "factory" / "bin" / "spawn").write_text("#!placeholder\n")
    if spawm:
        (repo / "factory" / "bin" / "spawm").write_text("#!placeholder\n")
    (repo / "factory" / "config.json").write_text(json.dumps({"base_branch": "main"}))
    (repo / "AGENTS.md").write_text(agents_md)
    if brain_text is not None:
        (repo / "factory" / "brain.md").write_text(brain_text)
    return repo


FRESH_AGENTS = "Use `factory/bin/spawn` and `factory/config.json`.\n"
STALE_AGENTS = (
    "Use `factory/bin/spawn` today.\n"
    "But `factory/bin/spwawn` is stale.\n"
    "So is `factory/bin/zzz`.\n"
)


class BrainCheckTest(unittest.TestCase):
    def test_fresh_repo_exits_zero_and_reports_brain_size(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, FRESH_AGENTS, brain_text="a\nb\n")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = brain.main([], repo=repo)
            self.assertEqual(rc, 0)
            self.assertNotIn("stale reference", out.getvalue())
            self.assertIn("factory/brain.md: 2/200 lines", out.getvalue())

    def test_missing_brain_is_reported_as_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, FRESH_AGENTS, brain_text=None)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = brain.main(["check"], repo=repo)
            self.assertEqual(rc, 0)
            self.assertIn("factory/brain.md: missing", out.getvalue())

    def test_stale_reference_exits_one_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, STALE_AGENTS)
            before = {path: path.read_bytes()
                      for path in [repo / "AGENTS.md", repo / "factory" / "brain.md"]}
            out = io.StringIO()
            with redirect_stdout(out):
                rc = brain.main(["check"], repo=repo)
            self.assertEqual(rc, 1)
            lines = out.getvalue().splitlines()
            self.assertEqual(lines[0],
                             "AGENTS.md:2: stale reference `factory/bin/spwawn`")
            self.assertEqual(lines[1],
                             "AGENTS.md:3: stale reference `factory/bin/zzz`")
            self.assertEqual(lines[2], "factory/brain.md: 1/200 lines")
            after = {path: path.read_bytes() for path in before}
            self.assertEqual(after, before)

    def test_check_never_runs_subprocess(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, STALE_AGENTS)
            with mock.patch.object(brain.subprocess, "run") as run_mock:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(brain.main(["check"], repo=repo), 1)
            run_mock.assert_not_called()


class BrainApplyTest(unittest.TestCase):
    def test_apply_rewrites_the_unique_match_and_leaves_the_rest(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, STALE_AGENTS, brain_text="see `factory/bin/spwawn`\n")
            brain_before = (repo / "factory" / "brain.md").read_bytes()
            out = io.StringIO()
            with redirect_stdout(out):
                rc = brain.main(["apply"], repo=repo)
            self.assertEqual(rc, 0)
            agents = (repo / "AGENTS.md").read_text().splitlines()
            self.assertEqual(agents[1], "But `factory/bin/spawn` is stale.")
            self.assertEqual(agents[2], "So is `factory/bin/zzz`.")
            self.assertIn("`factory/bin/spwawn` -> `factory/bin/spawn`", out.getvalue())
            self.assertIn("`factory/bin/zzz` left untouched: no close match",
                          out.getvalue())
            self.assertEqual((repo / "factory" / "brain.md").read_bytes(), brain_before)

    def test_apply_leaves_ambiguous_references_untouched(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, "See `factory/bin/spwawn`.\n", spawm=True)
            before = (repo / "AGENTS.md").read_bytes()
            out = io.StringIO()
            with redirect_stdout(out):
                rc = brain.main(["apply"], repo=repo)
            self.assertEqual(rc, 0)
            self.assertEqual((repo / "AGENTS.md").read_bytes(), before)
            report = out.getvalue()
            self.assertIn("left untouched: ambiguous", report)
            self.assertIn("factory/bin/spawn", report)
            self.assertIn("factory/bin/spawm", report)

    def test_apply_never_reads_or_rewrites_factory_jobs(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, STALE_AGENTS)
            jobs = repo / "factory" / "jobs" / "009-x"
            jobs.mkdir(parents=True)
            notes = jobs / "notes.md"
            notes.write_text("UNTRUSTED-CANARY-58 `factory/bin/spwawn`\n")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = brain.main(["apply"], repo=repo)
            self.assertEqual(rc, 0)
            self.assertEqual(notes.read_text(),
                             "UNTRUSTED-CANARY-58 `factory/bin/spwawn`\n")
            report = out.getvalue()
            self.assertNotIn("UNTRUSTED-CANARY-58", report)
            self.assertNotIn("009-x", report)

    def test_plain_apply_never_runs_subprocess(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, STALE_AGENTS)
            with mock.patch.object(brain.subprocess, "run") as run_mock:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(brain.main(["apply"], repo=repo), 0)
            run_mock.assert_not_called()

    def test_open_pr_creates_branch_commits_pushes_and_uses_gh(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, STALE_AGENTS)
            calls = []

            def fake_run(call, **kwargs):
                calls.append(call)
                missing = call[:2] == ["git", "rev-parse"]
                return mock.Mock(returncode=1 if missing else 0, stderr="")

            with mock.patch.object(brain.subprocess, "run", side_effect=fake_run):
                with redirect_stdout(io.StringIO()):
                    rc = brain.main(["apply", "--open-pr"], repo=repo)
            self.assertEqual(rc, 0)
            self.assertIn(["git", "checkout", "-b", "factory/brain-freshness"], calls)
            self.assertEqual(
                [call for call in calls if call[:2] == ["git", "add"]],
                [["git", "add", "AGENTS.md"]],
            )
            commits = [call for call in calls if call[:2] == ["git", "commit"]]
            self.assertEqual(len(commits), 1)
            self.assertIn("stale path references", commits[0][commits[0].index("-m") + 1])
            self.assertEqual(
                [call for call in calls if call[:2] == ["git", "push"]],
                [["git", "push", "-u", "origin", "factory/brain-freshness"]],
            )
            prs = [call for call in calls if call[0] == "gh"]
            self.assertEqual(len(prs), 1)
            self.assertEqual(prs[0][:6],
                             ["gh", "pr", "create", "--draft", "--base", "main"])
            order = [call[:2] for call in calls]
            self.assertLess(order.index(["git", "checkout"]),
                            order.index(["git", "add"]))
            self.assertLess(order.index(["git", "add"]),
                            order.index(["git", "commit"]))
            self.assertLess(order.index(["git", "commit"]),
                            order.index(["git", "push"]))
            self.assertLess(order.index(["git", "push"]), order.index(["gh", "pr"]))

    def test_open_pr_refuses_an_existing_branch_before_rewriting(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, STALE_AGENTS)
            before = (repo / "AGENTS.md").read_bytes()
            calls = []
            stderr = io.StringIO()

            def fake_run(call, **kwargs):
                calls.append(call)
                return mock.Mock(returncode=0, stderr="")

            with mock.patch.object(brain.subprocess, "run", side_effect=fake_run), \
                    redirect_stderr(stderr):
                rc = brain.main(["apply", "--open-pr"], repo=repo)
            self.assertEqual(rc, 2)
            self.assertIn("already exists", stderr.getvalue())
            self.assertEqual((repo / "AGENTS.md").read_bytes(), before)
            self.assertNotIn(["git", "checkout", "-b", "factory/brain-freshness"], calls)

    def test_usage_error_exits_two(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = make_doc_repo(temp, FRESH_AGENTS)
            with self.assertRaises(SystemExit) as caught:
                brain.main(["frobnicate"], repo=repo)
            self.assertEqual(caught.exception.code, 2)


class BrainTemplateTest(unittest.TestCase):
    def test_committed_brain_template_meets_the_contract(self):
        path = ROOT / "factory" / "brain.md"
        self.assertTrue(path.is_file())
        text = path.read_text()
        self.assertLessEqual(len(text.splitlines()), brain_policy.MAX_LINES)
        for section in ("## Build quirks", "## Verification gotchas",
                        "## Recurring findings"):
            self.assertIn(section, text)
        self.assertIn("read-only", text)
        self.assertIn("operator", text)


if __name__ == "__main__":
    unittest.main()
