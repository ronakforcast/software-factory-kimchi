import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader(
    "factory_post_merge_scan", str(ROOT / "factory/bin/post-merge-scan"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
scan = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(scan)

TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
SETTINGS = f'API_URL = "https://example.test"\nTOKEN = "{TOKEN}"\n'
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
SLACK_TOKEN = "xoxb-" + "1234567890-abcdefghijklmnop"
PEM = ("-----BEGIN RSA PRIVATE KEY-----\nMIIB\n"
       "-----END RSA PRIVATE KEY-----\n")


def boom(_snapshot):
    raise RuntimeError("regex exploded")


class PostMergeScanTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.real_run = subprocess.run
        self.real_mkdtemp = tempfile.mkdtemp
        self.git_calls = []
        self.gh_calls = []
        self.published_bodies = []
        self.gh_issues = []
        self.gh_create_url = "https://github.com/acme/widgets/issues/7\n"
        self.gh_fail = False
        self.gh_fail_detail = "gh: Bad credentials"
        self.snapshot_dirs = []

        def fake_mkdtemp(*args, **kwargs):
            path = self.real_mkdtemp(*args, **kwargs)
            self.snapshot_dirs.append(path)
            return path

        def fake_run(cmd, **kwargs):
            argv = list(cmd)
            if argv[0] == "git":
                self.git_calls.append(argv)
                return self.real_run(argv, **kwargs)
            if argv[0] == "gh":
                self.gh_calls.append(argv)
                return self.gh_reply(argv)
            return self.real_run(argv, **kwargs)

        mock.patch.object(scan.subprocess, "run", side_effect=fake_run).start()
        mock.patch.object(scan.tempfile, "mkdtemp",
                          side_effect=fake_mkdtemp).start()
        self.addCleanup(mock.patch.stopall)

    # -- fake gh --------------------------------------------------------------

    def gh_reply(self, argv):
        if self.gh_fail:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr=self.gh_fail_detail)
        if argv[1:3] == ["repo", "view"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="acme/widgets\n", stderr="")
        if argv[1:3] == ["issue", "list"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(self.gh_issues), stderr="")
        if argv[1:3] in (["issue", "create"], ["issue", "edit"]):
            body = self.read_body_arg(argv)
            if body is not None:  # --reopen edits carry no body file
                self.published_bodies.append((argv, body))
            stdout = self.gh_create_url if argv[2] == "create" else ""
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def read_body_arg(self, argv):
        if "--body-file" in argv:
            path = Path(argv[argv.index("--body-file") + 1])
            return path.read_text(encoding="utf-8")
        return None

    # -- fixture helpers ------------------------------------------------------

    def git(self, repo, *args):
        result = self.real_run(["git", "-C", str(repo), *args],
                               capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def make_repo(self, commit_files=(), working_files=(), branch_files=(),
                  base="main"):
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "-b", base)
        self.git(repo, "config", "user.email", "factory@example.com")
        self.git(repo, "config", "user.name", "Factory Test")
        for name, text in commit_files:
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-m", "initial")
        self.git(repo, "update-ref", f"refs/remotes/origin/{base}",
                 self.git(repo, "rev-parse", "HEAD"))
        if branch_files:
            self.git(repo, "checkout", "-b", "feature")
            for name, text in branch_files:
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            self.git(repo, "add", "-A")
            self.git(repo, "commit", "-m", "feature work")
            self.git(repo, "checkout", base)
        for name, text in working_files:
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return repo

    def commit_to_origin_base(self, repo, changes, message):
        for name, text in changes:
            path = repo / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-m", message)
        self.git(repo, "update-ref", "refs/remotes/origin/main",
                 self.git(repo, "rev-parse", "HEAD"))

    def run_main(self, *argv, cwd=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        previous = os.getcwd()
        if cwd is not None:
            os.chdir(cwd)
        try:
            with contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                try:
                    code = scan.main(list(argv))
                except SystemExit as exit_code:  # argparse --help / usage errors
                    code = exit_code.code
        finally:
            os.chdir(previous)
        return code, stdout.getvalue(), stderr.getvalue()

    def gh_subcommand_calls(self, *sub):
        return [argv for argv in self.gh_calls if argv[1:3] == list(sub)]

    def tracking_issue(self, number, state="open", body=None):
        return {"number": number, "title": scan.TITLE, "state": state,
                "body": body if body is not None else scan.MARKER + "\n"}

    # -- tests ----------------------------------------------------------------

    def test_help_is_offline_and_complete(self):
        code, out, err = self.run_main("--help")
        self.assertEqual(code, 0)
        self.assertIn("--repo", out)
        self.assertIn("--base", out)
        self.assertIn("origin/", out)
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(self.git_calls, [])
        self.assertEqual(err, "")

    def test_help_cli_subprocess_exits_zero(self):
        result = self.real_run(
            [sys.executable, str(ROOT / "factory/bin/post-merge-scan"), "--help"],
            capture_output=True, text=True, cwd=str(self.root))
        self.assertEqual(result.returncode, 0)
        self.assertIn("--repo", result.stdout)
        self.assertIn("--base", result.stdout)

    def test_scans_only_the_committed_base_tree(self):
        repo = self.make_repo(
            commit_files=[("config/settings.py", SETTINGS)],
            branch_files=[("feature_leak.txt", AWS_KEY + "\n")],
            working_files=[(".env", "SLACK=" + SLACK_TOKEN + "\n")])
        expected_sha = self.git(repo, "rev-parse", "origin/main")

        code, out, err = self.run_main("--repo", str(repo), cwd=self.root)

        self.assertEqual(code, 0)
        self.assertIn("Scanned ref: origin/main", out)
        self.assertIn(f"Commit: {expected_sha}", out)
        self.assertIn("secrets: config/settings.py:2", out)
        self.assertNotIn("feature_leak.txt", out)
        self.assertNotIn(".env", out)
        body = self.published_bodies[-1][1]
        self.assertIn("secrets: config/settings.py:2", body)
        self.assertNotIn("feature_leak.txt", body)
        self.assertNotIn(".env", body)

    def test_creates_marked_tracking_issue_with_redacted_findings(self):
        repo = self.make_repo(commit_files=[("config/settings.py", SETTINGS)])
        sha = self.git(repo, "rev-parse", "origin/main")

        code, out, err = self.run_main("--repo", str(repo))

        self.assertEqual(code, 0)
        creates = self.gh_subcommand_calls("issue", "create")
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0][creates[0].index("--title") + 1], scan.TITLE)
        for argv in self.gh_calls:
            if argv[1:3] != ["repo", "view"]:
                self.assertIn("--repo", argv)
                self.assertIn("acme/widgets", argv)
        body = self.published_bodies[-1][1]
        self.assertTrue(body.startswith(scan.MARKER))
        self.assertIn("secrets: config/settings.py:2", body)
        self.assertIn("Scanned ref: origin/main", body)
        self.assertIn(sha, body)
        self.assertIn("not a security or compliance certification", body)
        self.assertIn("Tracking issue: created #7", out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn(TOKEN, body)
        self.assertNotIn("API_URL", out)

    def test_redaction_and_length_caps(self):
        long_dir = "d" * 250
        repo = self.make_repo(commit_files=[
            (f"{long_dir}/leak.txt", f'KEY = "{TOKEN}"\n'),
            ("server.pem", PEM),
            ("factory/metrics.json", "{}\n"),
            (".env", "X=1\n"),
            (".github/workflows/ci.yml",
             "on:\n  pull_request_target\npermissions: write-all\n"),
        ])

        code, out, err = self.run_main("--repo", str(repo))

        self.assertEqual(code, 0)
        body = self.published_bodies[-1][1]
        finding_lines = [line for line in out.splitlines() + body.splitlines()
                         if line.startswith("- ")]
        self.assertTrue(finding_lines)
        for line in finding_lines:
            self.assertLessEqual(len(line), scan.MAX_FINDING_CHARS)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn(TOKEN, body)
        self.assertNotIn("MIIB", out)
        self.assertNotIn("MIIB", body)
        self.assertNotIn(long_dir, out)
        self.assertIn("...", out)
        self.assertIn("tracked-state: server.pem", out)
        self.assertIn("tracked-state: factory/metrics.json", out)
        self.assertIn("tracked-state: .env", out)
        self.assertIn("workflow-risk: .github/workflows/ci.yml:2", out)
        self.assertIn("workflow-risk: .github/workflows/ci.yml:3", out)

    def test_clean_first_run_creates_nothing(self):
        repo = self.make_repo(commit_files=[("README.md", "clean\n")])

        code, out, err = self.run_main("--repo", str(repo), cwd=self.root)

        self.assertEqual(code, 0)
        self.assertIn("Scanned ref: origin/main", out)
        self.assertIn("No findings.", out)
        self.assertIn("no tracking issue exists and none was created", out)
        self.assertEqual(self.gh_subcommand_calls("issue", "create"), [])
        self.assertEqual(self.gh_subcommand_calls("issue", "edit"), [])
        self.assertEqual(self.gh_subcommand_calls("issue", "close"), [])
        self.assertEqual(len(self.gh_subcommand_calls("issue", "list")), 1)

    def test_repeated_identical_runs_reuse_one_issue(self):
        repo = self.make_repo(commit_files=[("config/settings.py", SETTINGS)])
        code, out, _ = self.run_main("--repo", str(repo))
        self.assertEqual(code, 0)
        self.gh_issues = [self.tracking_issue(7)]

        code, out, err = self.run_main("--repo", str(repo))

        self.assertEqual(code, 0)
        self.assertEqual(len(self.gh_subcommand_calls("issue", "create")), 1)
        self.assertEqual(len(self.gh_subcommand_calls("issue", "edit")), 1)
        self.assertIn("Tracking issue: updated #7", out)
        body = self.published_bodies[-1][1]
        self.assertTrue(body.startswith(scan.MARKER))
        self.assertIn("secrets: config/settings.py:2", body)

    def test_findings_change_then_clear_then_reopen_same_issue(self):
        repo = self.make_repo(commit_files=[("config/settings.py", SETTINGS)])
        self.run_main("--repo", str(repo))  # run 1: creates issue #7
        self.assertEqual(len(self.gh_subcommand_calls("issue", "create")), 1)

        self.commit_to_origin_base(
            repo, [("extra.py", f'K = "{TOKEN}"\n')], "more secrets")
        self.gh_issues = [self.tracking_issue(7)]
        code, out, _ = self.run_main("--repo", str(repo))  # run 2: updates #7
        self.assertEqual(code, 0)
        body = self.published_bodies[-1][1]
        self.assertIn("config/settings.py:2", body)
        self.assertIn("extra.py:1", body)
        self.assertIn("Tracking issue: updated #7", out)

        self.commit_to_origin_base(
            repo,
            [("config/settings.py", 'TOKEN = "safe"\n'), ("extra.py", None)],
            "clean up")
        code, out, _ = self.run_main("--repo", str(repo))  # run 3: closes #7
        self.assertEqual(code, 0)
        closes = self.gh_subcommand_calls("issue", "close")
        self.assertEqual(len(closes), 1)
        self.assertEqual(closes[0][3], "7")
        clean_body = self.published_bodies[-1][1]
        self.assertTrue(clean_body.startswith(scan.MARKER))
        self.assertIn("No findings in this scan.", clean_body)
        self.assertIn("No findings; closed tracking issue #7", out)

        self.commit_to_origin_base(
            repo, [("config/settings.py", SETTINGS)], "secrets return")
        self.gh_issues = [self.tracking_issue(7, state="closed",
                                              body=clean_body)]
        code, out, _ = self.run_main("--repo", str(repo))  # run 4: reopens #7
        self.assertEqual(code, 0)
        self.assertTrue(any("--reopen" in argv
                            for argv in self.gh_subcommand_calls("issue", "edit")))
        self.assertIn("Tracking issue: reopened and updated #7", out)
        self.assertIn("config/settings.py:2", self.published_bodies[-1][1])
        self.assertEqual(len(self.gh_subcommand_calls("issue", "create")), 1)

    def test_gh_failure_with_findings_is_visible_and_unpublished(self):
        repo = self.make_repo(commit_files=[("config/settings.py", SETTINGS)])
        self.gh_fail = True

        code, out, err = self.run_main("--repo", str(repo))

        self.assertNotEqual(code, 0)
        self.assertIn("secrets: config/settings.py:2", out)
        self.assertNotIn("No findings.", out)
        self.assertNotIn("Tracking issue:", out)
        self.assertIn("gh", err)
        self.assertIn(self.gh_fail_detail, err)
        self.assertEqual(self.gh_subcommand_calls("issue", "create"), [])
        self.assertEqual(self.gh_subcommand_calls("issue", "edit"), [])

    def test_gh_failure_on_clean_run_exits_nonzero(self):
        repo = self.make_repo(commit_files=[("README.md", "clean\n")])
        self.gh_fail = True

        code, out, err = self.run_main("--repo", str(repo))

        self.assertNotEqual(code, 0)
        self.assertNotIn("No findings.", out)
        self.assertNotIn("Tracking issue:", out)
        self.assertIn("gh", err)

    def test_missing_base_ref_fails_visibly(self):
        repo = self.make_repo(commit_files=[("README.md", "clean\n")])

        code, out, err = self.run_main("--repo", str(repo), "--base", "nope")
        self.assertNotEqual(code, 0)
        self.assertIn("cannot resolve base ref 'origin/nope'", err)
        self.assertIn("git fetch", err)
        self.assertEqual(self.gh_calls, [])

        self.git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        code, out, err = self.run_main("--repo", str(repo))
        self.assertNotEqual(code, 0)
        self.assertIn("cannot resolve base ref 'origin/main'", err)
        self.assertEqual(self.gh_calls, [])

    def test_non_repository_repo_fails_visibly(self):
        plain = self.root / "plain"
        plain.mkdir()
        (plain / "x.txt").write_text("hello\n")

        code, out, err = self.run_main("--repo", str(plain))

        self.assertNotEqual(code, 0)
        self.assertIn("not a git repository", err)
        self.assertIn(str(plain), err)
        self.assertEqual(self.gh_calls, [])

    def test_erroring_check_is_visible_and_unpublished(self):
        repo = self.make_repo(commit_files=[("config/settings.py", SETTINGS)])
        patched = tuple(
            (name, boom if name == "secrets" else function)
            for name, function in scan.CHECKS)

        with mock.patch.object(scan, "CHECKS", patched):
            code, out, err = self.run_main("--repo", str(repo))

        self.assertNotEqual(code, 0)
        self.assertIn("secrets check failed", err)
        self.assertIn("regex exploded", err)
        self.assertIn("incomplete scan", out)
        self.assertIn("nothing was published", err)
        self.assertNotIn("No findings.", out)
        self.assertNotIn("Tracking issue:", out)
        self.assertEqual(self.gh_subcommand_calls("issue", "create"), [])
        self.assertEqual(self.gh_subcommand_calls("issue", "edit"), [])

    def test_duplicate_tracking_issues_refuse_to_publish(self):
        repo = self.make_repo(commit_files=[("config/settings.py", SETTINGS)])
        self.gh_issues = [self.tracking_issue(7), self.tracking_issue(8)]

        code, out, err = self.run_main("--repo", str(repo))

        self.assertNotEqual(code, 0)
        self.assertIn("found 2 tracking issues", err)
        self.assertIn("#7", err)
        self.assertIn("#8", err)
        self.assertEqual(self.gh_subcommand_calls("issue", "create"), [])
        self.assertEqual(self.gh_subcommand_calls("issue", "edit"), [])

    def test_title_match_without_marker_is_not_the_tracking_issue(self):
        repo = self.make_repo(commit_files=[("config/settings.py", SETTINGS)])
        self.gh_issues = [self.tracking_issue(9, body="no marker here\n")]

        code, out, err = self.run_main("--repo", str(repo))

        self.assertEqual(code, 0)
        self.assertEqual(len(self.gh_subcommand_calls("issue", "create")), 1)
        self.assertEqual(self.gh_subcommand_calls("issue", "edit"), [])
        self.assertIn("Tracking issue: created #7", out)

    def test_base_branch_defaults_from_config(self):
        repo = self.make_repo(
            base="trunk",
            commit_files=[("factory/config.json",
                           json.dumps({"base_branch": "trunk"})),
                          ("config/settings.py", SETTINGS)])

        code, out, err = self.run_main("--repo", str(repo))

        self.assertEqual(code, 0)
        self.assertIn("Scanned ref: origin/trunk", out)
        self.assertIn("secrets: config/settings.py:2", out)

    def test_unreadable_config_falls_back_loudly_to_main(self):
        repo = self.make_repo(
            commit_files=[("factory/config.json", "{not json"),
                          ("config/settings.py", SETTINGS)])

        code, out, err = self.run_main("--repo", str(repo))

        self.assertEqual(code, 0)
        self.assertIn("Scanned ref: origin/main", out)
        self.assertIn("warning", err)
        self.assertIn("could not read", err)
        self.assertIn("factory/config.json", err)

    def test_config_without_base_branch_falls_back_loudly_to_main(self):
        repo = self.make_repo(
            commit_files=[("factory/config.json", json.dumps({"other": 1})),
                          ("config/settings.py", SETTINGS)])

        code, out, err = self.run_main("--repo", str(repo))

        self.assertEqual(code, 0)
        self.assertIn("Scanned ref: origin/main", out)
        self.assertIn("warning", err)
        self.assertIn("no usable 'base_branch'", err)

    def test_unsafe_archive_member_is_refused(self):
        repo = self.make_repo(commit_files=[("README.md", "clean\n")])
        tar_bytes = self.real_run(
            ["git", "-C", str(repo), "archive", "--format=tar",
             "origin/main"], capture_output=True).stdout

        class EvilTar:
            """A tarfile whose members all point outside the snapshot."""

            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False

            def getmembers(self):
                return [mock.Mock(name="../escape.txt")]

        with mock.patch.object(scan.tarfile, "open",
                               return_value=EvilTar(tar_bytes)):
            code, out, err = self.run_main("--repo", str(repo))

        self.assertNotEqual(code, 0)
        self.assertIn("unsafe archive member", err)
        self.assertNotIn("No findings.", out)
        for path in self.snapshot_dirs:
            self.assertFalse(Path(path).exists())

    def test_branch_safety(self):
        repo = self.make_repo(
            commit_files=[("config/settings.py", SETTINGS)],
            working_files=[(".env", "SLACK=" + SLACK_TOKEN + "\n")])
        before_head = self.git(repo, "rev-parse", "HEAD")
        before_branch = self.git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        before_status = self.git(repo, "status", "--porcelain")

        code, out, err = self.run_main("--repo", str(repo))

        self.assertEqual(code, 0)
        self.assertTrue(self.git_calls)
        mutating = {"commit", "push", "checkout", "merge", "rebase", "reset",
                    "clean", "stash", "tag", "branch", "worktree", "rm", "mv",
                    "restore", "switch", "update-ref", "init", "clone"}
        for argv in self.git_calls:
            self.assertEqual(argv[0], "git")
            self.assertEqual(argv[1], "-C")
            self.assertNotIn(argv[3], mutating)
            self.assertIn(argv[3], scan.GIT_ALLOWED)
        self.assertEqual(self.git(repo, "rev-parse", "HEAD"), before_head)
        self.assertEqual(self.git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
                         before_branch)
        self.assertEqual(self.git(repo, "status", "--porcelain"), before_status)
        self.assertTrue(self.snapshot_dirs)
        for path in self.snapshot_dirs:
            self.assertFalse(Path(path).exists())


if __name__ == "__main__":
    unittest.main()
