import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


rollback = load("factory_rollback", ROOT / "factory/bin/rollback")
job_script = load("factory_job_rollback", ROOT / "factory/bin/job")

SHA = "a" * 40
OTHER_SHA = "b" * 40
PR_NUMBER = 120
ISSUE_NUMBER = 16
RUN_URL = "https://github.com/example/factory/actions/runs/999"
REVERT_URL = "https://github.com/example/factory/pull/999"
BRANCH = f"factory/revert-{SHA}"
MERGED_AT = "2025-01-01T00:00:00Z"
COMPLETED_AT = "2025-01-01T00:10:00Z"


def event(**changes):
    data = {
        "action": "completed",
        "workflow_run": {
            "name": "Factory Main CI",
            "event": "push",
            "head_branch": "main",
            "conclusion": "failure",
            "head_sha": SHA,
            "html_url": RUN_URL,
            "updated_at": COMPLETED_AT,
        },
    }
    nested = changes.pop("workflow_run", {})
    data.update(changes)
    data["workflow_run"].update(nested)
    return data


def merge_message(pr=PR_NUMBER, issue=ISSUE_NUMBER):
    return f"Factory change\n\nFactory-Merged-PR: {pr}\nFactory-Merged-Issue: {issue}"


class FakeGithubGit:
    """In-memory subprocess boundary; no command reaches a real executable."""

    def __init__(self):
        self.message = merge_message()
        self.original_pr = {
            "number": PR_NUMBER,
            "state": "MERGED",
            "mergedAt": MERGED_AT,
            "mergeCommit": {"oid": SHA},
            "baseRefName": "main",
            "headRefName": "factory/020-test",
            "url": "https://github.com/example/factory/pull/120",
        }
        self.original_issue = {
            "number": ISSUE_NUMBER,
            "state": "CLOSED",
            "url": "https://github.com/example/factory/issues/16",
        }
        self.revert_prs = []
        self.remote_branches = set()
        self.comments = {PR_NUMBER: [], ISSUE_NUMBER: []}
        self.issue_labels = set()
        self.pr_labels = set()
        self.repository_labels = set()
        self.calls = []
        self.failures = []
        self.next_comment_id = 1

    def fail_once(self, method, predicate, message="injected failure"):
        self.failures.append({"method": method, "predicate": predicate,
                              "message": message, "once": True})

    def _maybe_fail(self, method, args):
        for failure in list(self.failures):
            if failure["method"] == method and failure["predicate"](args):
                if failure["once"]:
                    self.failures.remove(failure)
                raise rollback.RollbackError(failure["message"])

    @staticmethod
    def _body(args):
        if "--body" in args:
            return args[args.index("--body") + 1]
        prefix = "body="
        return next(value[len(prefix):] for value in args if value.startswith(prefix))

    def gh_json(self, *args):
        self.calls.append(("gh_json", args))
        self._maybe_fail("gh_json", args)
        if args[:2] == ("api", f"repos/{{owner}}/{{repo}}/commits/{SHA}"):
            return {"commit": {"message": self.message}}
        if args[:2] == ("pr", "view"):
            return copy.deepcopy(self.original_pr)
        if args[:2] == ("issue", "view"):
            if self.original_issue is None:
                raise rollback.RollbackError("original issue not found")
            return {"number": self.original_issue["number"],
                    "state": self.original_issue["state"],
                    "url": self.original_issue["url"]}
        if args[:2] == ("pr", "list"):
            return copy.deepcopy(self.revert_prs)
        if args[:2] == ("api", f"repos/{{owner}}/{{repo}}/issues/{PR_NUMBER}/comments"):
            return [copy.deepcopy(self.comments[PR_NUMBER])]
        if args[:2] == ("api", f"repos/{{owner}}/{{repo}}/issues/{ISSUE_NUMBER}/comments"):
            return [copy.deepcopy(self.comments[ISSUE_NUMBER])]
        raise AssertionError(f"unexpected gh_json call: {args}")

    def gh(self, *args):
        self.calls.append(("gh", args))
        self._maybe_fail("gh", args)
        if args[:2] == ("pr", "create"):
            body = self._body(args)
            data = {
                "number": 999,
                "url": REVERT_URL,
                "body": body,
                "headRefName": args[args.index("--head") + 1],
                "baseRefName": args[args.index("--base") + 1],
                "isDraft": False,
                "state": "OPEN",
            }
            self.revert_prs.append(data)
            return REVERT_URL + "\n"
        if args[:2] == ("issue", "reopen"):
            self.original_issue["state"] = "OPEN"
            return ""
        if args[:2] == ("label", "create"):
            self.repository_labels.add(args[2])
            return ""
        if args[:2] == ("issue", "edit"):
            if self.original_issue is None:
                raise rollback.RollbackError("original issue not found")
            self.issue_labels.add(args[args.index("--add-label") + 1])
            return ""
        if args[:2] == ("pr", "edit"):
            self.pr_labels.add(args[args.index("--add-label") + 1])
            return ""
        if args[0] == "api" and "-X" in args:
            method = args[args.index("-X") + 1]
            body = self._body(args)
            if method == "POST":
                for number in (PR_NUMBER, ISSUE_NUMBER):
                    if args[1] == f"repos/{{owner}}/{{repo}}/issues/{number}/comments":
                        self.comments[number].append({"id": self.next_comment_id, "body": body})
                        self.next_comment_id += 1
                        return "{}"
            if method == "PATCH":
                for comments in self.comments.values():
                    for comment in comments:
                        if args[1].endswith(f"/issues/comments/{comment['id']}"):
                            comment["body"] = body
                            return "{}"
        raise AssertionError(f"unexpected gh call: {args}")

    def git(self, *args, check=True):
        self.calls.append(("git", args, check))
        self._maybe_fail("git", args)
        result = SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:1] == ("ls-remote",):
            branch = args[-1].removeprefix("refs/heads/")
            if branch not in self.remote_branches:
                result.returncode = 2
            else:
                result.stdout = f"{OTHER_SHA}\t{args[-1]}\n"
        elif args[:1] == ("push",):
            self.remote_branches.add(args[-1])
        return result

    def gh_calls(self, *prefix):
        return [call for call in self.calls if call[0] == "gh" and call[1][:len(prefix)] == prefix]

    def git_calls(self, *prefix):
        return [call for call in self.calls if call[0] == "git" and call[1][:len(prefix)] == prefix]

    def install(self, test):
        for name, value in (("gh", self.gh), ("gh_json", self.gh_json), ("git", self.git)):
            patcher = mock.patch.object(rollback, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)

    def existing_revert(self):
        body = rollback.revert_pr_body(SHA, PR_NUMBER, ISSUE_NUMBER, RUN_URL)
        data = {"number": 999, "url": REVERT_URL, "body": body,
                "headRefName": BRANCH, "baseRefName": "main", "isDraft": False,
                "state": "OPEN"}
        self.revert_prs.append(data)
        self.remote_branches.add(BRANCH)
        return data


class RollbackTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "rollback.json"
        self.write_window(10)
        patcher = mock.patch.object(rollback, "ROLLBACK_CONFIG", self.config)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake = FakeGithubGit()
        self.fake.install(self)

    def tearDown(self):
        self.temp.cleanup()

    def write_window(self, value=None, raw=None, missing=False):
        if raw is not None:
            self.config.write_text(raw)
        else:
            settings = {} if missing else {"monitoring_window_minutes": value}
            self.config.write_text(json.dumps(settings))

    def process(self, payload=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = rollback.process_event(payload or event())
        return result, stdout.getvalue(), stderr.getvalue()

    def assert_failure_recovery(self, result, issue=True):
        self.assertEqual(result, 1)
        self.assertFalse(self.fake.revert_prs and not self.fake.revert_prs[0]["url"])
        self.assertNotIn("factory:reverted", self.fake.issue_labels)
        if issue:
            self.assertIn("factory:needs-human", self.fake.issue_labels)
        else:
            self.assertIn("factory:needs-human", self.fake.pr_labels)
        marked = [comment for comments in self.fake.comments.values() for comment in comments
                  if comment["body"].startswith(rollback.rollback_marker(SHA))]
        self.assertTrue(marked)
        self.assertTrue(all("needs human intervention" in comment["body"] for comment in marked))


class ParserAndWindowTests(RollbackTestCase):
    def test_shipped_config_and_inclusive_boundary(self):
        shipped = json.loads((ROOT / "factory/rollback.json").read_text())
        self.assertEqual(shipped, {"monitoring_window_minutes": 10})
        merged = rollback.timestamp(MERGED_AT, "mergedAt")
        self.assertTrue(rollback.within_window(
            merged, merged + timedelta(seconds=600), 10))
        self.assertFalse(rollback.within_window(
            merged, merged + timedelta(seconds=601), 10))
        self.assertFalse(rollback.within_window(
            merged, merged - timedelta(seconds=1), 10))
        self.assertTrue(rollback.within_window(
            merged, merged + timedelta(seconds=30), 0.5))

    def test_parser_accepts_exact_pair_and_ignores_unrelated_manual_merge(self):
        self.assertEqual(rollback.parse_attribution(merge_message()), (PR_NUMBER, ISSUE_NUMBER))
        for message in ("ordinary squash merge", "", "Factory-Merged: 120"):
            with self.subTest(message=message):
                self.assertIsNone(rollback.parse_attribution(message))

    def test_parser_rejects_partial_duplicate_and_malformed_attribution(self):
        invalid = [
            "Factory-Merged-PR: 120",
            "Factory-Merged-Issue: 16",
            merge_message() + "\nFactory-Merged-PR: 120",
            merge_message() + "\nFactory-Merged-Issue: 17",
            merge_message() + "\nFactory-Merged-Other: 1",
            "Factory-Merged-PR: zero\nFactory-Merged-Issue: 16",
            "Factory-Merged-PR: 0\nFactory-Merged-Issue: 16",
            "Factory-Merged-PR: 120 extra\nFactory-Merged-Issue: 16",
            "Factory-Merged-PR: 120\nFactory-Merged-PR: 121",
            " Factory-Merged-PR: 120\nFactory-Merged-Issue: 16",
        ]
        for message in invalid:
            with self.subTest(message=message):
                with self.assertRaises(rollback.AttributionError):
                    rollback.parse_attribution(message)

    def test_at_600_seconds_succeeds_and_601_seconds_is_a_noop(self):
        result, _, _ = self.process()
        self.assertEqual(result, 0)
        self.assertEqual(len(self.fake.revert_prs), 1)

        self.setUp()
        late = event(workflow_run={"updated_at": "2025-01-01T00:10:01Z"})
        result, _, _ = self.process(late)
        self.assertEqual(result, 0)
        self.assertFalse(self.fake.revert_prs)
        self.assertFalse(self.fake.git_calls())
        self.assertFalse(self.fake.issue_labels)

    def test_custom_window_is_honored(self):
        self.write_window(5)
        result, _, _ = self.process(event(workflow_run={"updated_at": "2025-01-01T00:06:00Z"}))
        self.assertEqual(result, 0)
        self.assertFalse(self.fake.revert_prs)

    def test_invalid_window_values_fail_closed_after_attribution(self):
        invalid = [None, 0, -1, True, False, "10", [], {}, float("nan"), float("inf")]
        for value in invalid:
            with self.subTest(value=value):
                self.setUp()
                self.write_window(value)
                result, _, _ = self.process()
                self.assert_failure_recovery(result)
                self.assertFalse(self.fake.revert_prs)
                self.assertFalse(self.fake.git_calls("switch"))
        for raw, missing in (("{", False), ("null", False), (None, True)):
            with self.subTest(raw=raw, missing=missing):
                self.setUp()
                self.write_window(raw=raw, missing=missing)
                result, _, _ = self.process()
                self.assert_failure_recovery(result)
                self.assertFalse(self.fake.revert_prs)


class FilterTests(RollbackTestCase):
    def test_all_nonfailure_conclusions_are_noops(self):
        for conclusion in ("success", "cancelled", "skipped", "neutral", "timed_out"):
            with self.subTest(conclusion=conclusion):
                self.setUp()
                result, _, _ = self.process(event(workflow_run={"conclusion": conclusion}))
                self.assertEqual(result, 0)
                self.assertEqual(self.fake.calls, [])

    def test_unrelated_workflow_event_branch_and_action_are_noops(self):
        cases = [
            event(workflow_run={"name": "Other CI"}),
            event(workflow_run={"event": "pull_request"}),
            event(workflow_run={"head_branch": "release"}),
            event(action="requested"),
            {"action": "completed"},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                self.setUp()
                result, _, _ = self.process(payload)
                self.assertEqual(result, 0)
                self.assertEqual(self.fake.calls, [])

    def test_manual_merge_without_factory_trailers_is_noop(self):
        self.fake.message = "Manual squash merge\n"
        result, _, _ = self.process()
        self.assertEqual(result, 0)
        self.assertFalse(self.fake.gh_calls())
        self.assertFalse(self.fake.git_calls())
        self.assertFalse(self.fake.issue_labels or self.fake.pr_labels)

    def test_negative_interval_and_late_run_do_not_escalate(self):
        for completed in ("2024-12-31T23:59:59Z", "2025-01-01T00:10:01Z"):
            with self.subTest(completed=completed):
                self.setUp()
                result, _, _ = self.process(event(workflow_run={"updated_at": completed}))
                self.assertEqual(result, 0)
                self.assertFalse(self.fake.gh_calls())
                self.assertFalse(self.fake.issue_labels or self.fake.pr_labels)


class AttributionTests(RollbackTestCase):
    def test_valid_attribution_reaches_rollback(self):
        result, _, _ = self.process()
        self.assertEqual(result, 0)
        self.assertEqual(len(self.fake.revert_prs), 1)

    def test_invalid_pr_and_commit_attribution_escalates_without_revert(self):
        cases = []
        for field, value in (("mergeCommit", {"oid": OTHER_SHA}),
                             ("state", "OPEN"), ("mergedAt", None),
                             ("baseRefName", "release"),
                             ("headRefName", "feature/manual")):
            data = copy.deepcopy(self.fake.original_pr)
            data[field] = value
            cases.append((f"{field}={value}", data, merge_message()))
        cases.extend([
            ("partial", copy.deepcopy(self.fake.original_pr), "Factory-Merged-PR: 120"),
            ("duplicate", copy.deepcopy(self.fake.original_pr),
             merge_message() + "\nFactory-Merged-PR: 120"),
            ("malformed", copy.deepcopy(self.fake.original_pr),
             "Factory-Merged-PR: invalid\nFactory-Merged-Issue: 16"),
        ])
        for name, pr_data, message in cases:
            with self.subTest(name=name):
                self.setUp()
                self.fake.original_pr = pr_data
                self.fake.message = message
                result, _, _ = self.process()
                self.assertEqual(result, 1)
                self.assertFalse(self.fake.revert_prs)
                self.assertFalse(self.fake.git_calls("fetch"))
                self.assertNotIn("factory:reverted", self.fake.issue_labels)
                self.assertTrue(self.fake.issue_labels or self.fake.pr_labels)
                comments = [c for values in self.fake.comments.values() for c in values]
                self.assertTrue(any("needs human intervention" in c["body"] for c in comments))

    def test_missing_original_issue_labels_the_original_pr_as_fallback(self):
        self.fake.original_issue = None
        result, _, _ = self.process()
        self.assertEqual(result, 1)
        self.assertFalse(self.fake.revert_prs)
        self.assertIn("factory:needs-human", self.fake.pr_labels)
        self.assertNotIn("factory:reverted", self.fake.issue_labels)


class SuccessAndDuplicateTests(RollbackTestCase):
    def test_success_commands_pr_body_links_reopen_and_labels(self):
        result, _, _ = self.process()
        self.assertEqual(result, 0)
        self.assertEqual(len(self.fake.revert_prs), 1)
        expected = [
            ("fetch", "origin", "main"),
            ("fetch", "origin", SHA),
            ("switch", "-c", BRANCH, "origin/main"),
            ("revert", "--no-edit", SHA),
            ("push", "origin", BRANCH),
        ]
        git_args = [call[1] for call in self.fake.git_calls()
                    if call[1][:1] != ("ls-remote",)]
        self.assertEqual(git_args, list(expected))

        create = self.fake.gh_calls("pr", "create")[0][1]
        self.assertEqual(create[create.index("--base") + 1], "main")
        self.assertNotIn("--draft", create)
        body = self._body_if_present(create)
        for required in (f"Reverts #{PR_NUMBER}", f"Original issue: #{ISSUE_NUMBER}",
                         RUN_URL, SHA):
            self.assertIn(required, body)
        self.assertNotIn("closes", body.lower())
        all_argv = " ".join(" ".join(call[1]) for call in self.fake.calls if call[0] != "gh_json")
        for forbidden in ("push origin main", "--force-with-lease", "pr merge",
                          "--auto", "deploy"):
            self.assertNotIn(forbidden, all_argv)
        for push in self.fake.git_calls("push"):
            self.assertFalse(any(arg.startswith("--force") for arg in push[1]))

        self.assertEqual(len(self.fake.comments[PR_NUMBER]), 1)
        self.assertEqual(len(self.fake.comments[ISSUE_NUMBER]), 1)
        for number in (PR_NUMBER, ISSUE_NUMBER):
            comment = self.fake.comments[number][0]["body"]
            self.assertIn(RUN_URL, comment)
            self.assertIn(REVERT_URL, comment)
            self.assertTrue(comment.startswith(rollback.rollback_marker(SHA)))
        self.assertEqual(self.fake.original_issue["state"], "OPEN")
        self.assertEqual(len(self.fake.gh_calls("issue", "reopen")), 1)
        self.assertIn("factory:reverted", self.fake.issue_labels)
        self.assertIn("factory:reverted", self.fake.repository_labels)

    @staticmethod
    def _body_if_present(args):
        return FakeGithubGit._body(args)

    def test_already_open_issue_is_not_reopened(self):
        self.fake.original_issue["state"] = "OPEN"
        result, _, _ = self.process()
        self.assertEqual(result, 0)
        self.assertFalse(self.fake.gh_calls("issue", "reopen"))

    def test_redelivery_reuses_pr_and_one_comment_thread_per_target(self):
        first, _, _ = self.process()
        second, _, _ = self.process()
        self.assertEqual((first, second), (0, 0))
        self.assertEqual(len(self.fake.revert_prs), 1)
        self.assertEqual(len(self.fake.gh_calls("pr", "create")), 1)
        self.assertEqual(len(self.fake.git_calls("revert", "--no-edit")), 1)
        self.assertEqual(len(self.fake.git_calls("push")), 1)
        for number in (PR_NUMBER, ISSUE_NUMBER):
            self.assertEqual(len(self.fake.comments[number]), 1)
        self.assertTrue(self.fake.gh_calls("api", "repos/{owner}/{repo}/issues/comments/1",
                                           "-X", "PATCH"))

    def test_partial_notification_failure_is_completed_on_redelivery(self):
        self.fake.fail_once(
            "gh", lambda args: args[:2] == ("api", f"repos/{{owner}}/{{repo}}/issues/{ISSUE_NUMBER}/comments")
            and "POST" in args)
        first, _, _ = self.process()
        self.assertEqual(first, 1)
        self.assertEqual(len(self.fake.revert_prs), 1)
        self.assertIn("factory:needs-human", self.fake.issue_labels)
        self.assertNotIn("factory:reverted", self.fake.issue_labels)

        second, _, _ = self.process()
        self.assertEqual(second, 0)
        self.assertEqual(len(self.fake.revert_prs), 1)
        self.assertEqual(len(self.fake.gh_calls("pr", "create")), 1)
        self.assertEqual(len(self.fake.git_calls("revert", "--no-edit")), 1)
        self.assertEqual(len(self.fake.comments[PR_NUMBER]), 1)
        self.assertEqual(len(self.fake.comments[ISSUE_NUMBER]), 1)
        self.assertIn("factory:reverted", self.fake.issue_labels)
        for number in (PR_NUMBER, ISSUE_NUMBER):
            self.assertIn("revert PR is ready", self.fake.comments[number][0]["body"])

    def test_preexisting_valid_pr_is_reused_without_git_writes(self):
        self.fake.existing_revert()
        result, _, _ = self.process()
        self.assertEqual(result, 0)
        self.assertEqual(len(self.fake.revert_prs), 1)
        self.assertFalse(self.fake.git_calls("fetch"))
        self.assertFalse(self.fake.git_calls("push"))
        self.assertFalse(self.fake.gh_calls("pr", "create"))


class FailurePathTests(RollbackTestCase):
    def test_fetch_and_revert_conflict_escalate(self):
        for args_prefix in (("fetch",), ("revert", "--no-edit")):
            with self.subTest(failing=args_prefix):
                self.setUp()
                self.fake.fail_once("git", lambda args, prefix=args_prefix:
                                    args[:len(prefix)] == prefix)
                result, _, _ = self.process()
                self.assert_failure_recovery(result)
                self.assertFalse(self.fake.revert_prs)
                if args_prefix[0] == "revert":
                    self.assertTrue(self.fake.git_calls("revert", "--abort"))

    def test_push_and_pr_create_failures_do_not_claim_success(self):
        for method, predicate in (
                ("git", lambda args: args[:1] == ("push",)),
                ("gh", lambda args: args[:2] == ("pr", "create"))):
            with self.subTest(method=method):
                self.setUp()
                self.fake.fail_once(method, predicate)
                result, _, _ = self.process()
                self.assert_failure_recovery(result)
                self.assertFalse(self.fake.revert_prs)
                comments = [c for values in self.fake.comments.values() for c in values]
                self.assertTrue(all("revert PR is ready" not in c["body"] for c in comments))

    def test_notification_and_reopen_failures_remove_success_claims(self):
        cases = [
            lambda fake: fake.fail_once(
                "gh", lambda args: args[:2] == ("api", f"repos/{{owner}}/{{repo}}/issues/{ISSUE_NUMBER}/comments")
                and "POST" in args),
            lambda fake: fake.fail_once("gh", lambda args: args[:2] == ("issue", "reopen")),
        ]
        for inject in cases:
            with self.subTest(inject=inject):
                self.setUp()
                inject(self.fake)
                result, _, _ = self.process()
                self.assertEqual(result, 1)
                self.assertEqual(len(self.fake.revert_prs), 1)
                self.assertIn("factory:needs-human", self.fake.issue_labels)
                self.assertNotIn("factory:reverted", self.fake.issue_labels)
                for comment in self.fake.comments[PR_NUMBER]:
                    self.assertNotIn("revert PR is ready", comment["body"])
                    self.assertIn("needs human intervention", comment["body"])

    def test_unexpected_remote_branch_or_pr_is_never_overwritten(self):
        for existing_pr in (False, True):
            with self.subTest(existing_pr=existing_pr):
                self.setUp()
                self.fake.remote_branches.add(BRANCH)
                if existing_pr:
                    data = self.fake.existing_revert()
                    data["body"] = "human-owned PR"
                result, _, _ = self.process()
                self.assert_failure_recovery(result)
                self.assertFalse(self.fake.git_calls("switch"))
                self.assertFalse(self.fake.git_calls("push"))
                self.assertFalse(self.fake.gh_calls("pr", "create"))

    def test_label_failure_is_not_reported_as_reverted(self):
        self.fake.fail_once("gh", lambda args: args[:2] == ("label", "create"))
        result, _, _ = self.process()
        self.assertEqual(result, 1)
        self.assertNotIn("factory:reverted", self.fake.issue_labels)
        self.assertIn("factory:needs-human", self.fake.issue_labels)


class WorkflowWiringAndMergeTests(unittest.TestCase):
    def test_main_checks_are_read_only_and_check_out_triggering_sha(self):
        text = (ROOT / ".github/workflows/factory-main-checks.yml").read_text()
        for required in ("name: Factory Main CI", "push:", "branches: [main]",
                         "contents: read", "ref: ${{ github.sha }}",
                         "run: bash factory/checks.sh"):
            self.assertIn(required, text)
        for forbidden in ("contents: write", "pull-requests: write", "issues: write",
                          "GH_TOKEN", "PROJECT_TOKEN"):
            self.assertNotIn(forbidden, text)

    def test_rollback_workflow_has_filters_permissions_concurrency_and_event_file(self):
        text = (ROOT / ".github/workflows/factory-rollback.yml").read_text()
        for required in ("workflow_run:", "workflows: [Factory Main CI]", "types: [completed]",
                         "contents: write", "pull-requests: write", "issues: write",
                         "concurrency:", "github.event.workflow_run.head_sha",
                         "cancel-in-progress: false", "ref: main",
                         'python3 factory/bin/rollback "$GITHUB_EVENT_PATH"'):
            self.assertIn(required, text)
        self.assertIn("github.event.workflow_run.conclusion == 'failure'", text)
        self.assertIn("github.event.workflow_run.event == 'push'", text)
        self.assertIn("github.event.workflow_run.head_branch == 'main'", text)
        self.assertNotIn("pull_request_target", text)
        self.assertNotIn("github.event.workflow_run.pull_requests", text)
        self.assertNotIn("actions: write", text)

    def test_job_merge_adds_exact_trailers_and_preserves_squash_subject_default(self):
        payload = {"id": "020-test", "issue": ISSUE_NUMBER, "pr": PR_NUMBER,
                   "stage": "merging", "branch": "factory/020-test", "worktree": str(ROOT),
                   "round": 1}
        completed = subprocess.CompletedProcess(["gate"], 0, stdout="", stderr="")
        patches = [
            mock.patch.object(job_script, "sync", side_effect=lambda value: value),
            mock.patch.object(job_script, "pr_state", return_value="OPEN"),
            mock.patch.object(job_script, "stop_over_budget", return_value=False),
            mock.patch.object(job_script, "require_per_job_continuation"),
            mock.patch.object(job_script, "git", return_value=completed),
            mock.patch.object(job_script, "run", return_value=completed),
            mock.patch.object(job_script.subprocess, "run", return_value=completed),
            mock.patch.object(job_script, "gh_json", return_value={"isDraft": False}),
            mock.patch.object(job_script, "advance", side_effect=lambda value, stage: dict(value, stage=stage)),
            mock.patch.object(job_script, "save"),
        ]
        for patcher in patches:
            patcher.start()
        self.addCleanup(mock.patch.stopall)
        with mock.patch.object(job_script, "gh") as gh:
            job_script.cmd_merge(payload)
        merge = next(call for call in gh.call_args_list if call.args[:2] == ("pr", "merge"))
        args = merge.args
        self.assertIn("--squash", args)
        self.assertNotIn("--subject", args)
        body = args[args.index("--body") + 1]
        self.assertEqual(body, f"Factory-Merged-PR: {PR_NUMBER}\nFactory-Merged-Issue: {ISSUE_NUMBER}")
        self.assertEqual(len(body.splitlines()), 2)
        self.assertEqual(sum(line.startswith("Factory-Merged-PR:") for line in body.splitlines()), 1)
        self.assertEqual(sum(line.startswith("Factory-Merged-Issue:") for line in body.splitlines()), 1)


class EntrypointTests(RollbackTestCase):
    def test_event_file_is_passed_as_data_and_bad_json_is_nonzero(self):
        path = Path(self.temp.name) / "event.json"
        path.write_text(json.dumps(event(workflow_run={"conclusion": "success"})))
        self.assertEqual(rollback.main([str(path)]), 0)
        self.assertEqual(self.fake.calls, [])
        path.write_text("not json")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rollback.main([str(path)]), 2)


if __name__ == "__main__":
    unittest.main()
