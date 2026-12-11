"""Push-boundary evals.

Nothing in the factory may push the base branch. Statically, every `git push`
invocation in factory/bin/* must target job["branch"] (or delete that branch),
apart from the operator-only freshness branch (see
OPERATOR_ONLY_PUSH_CONSTANTS). Dynamically, a fully mocked `job.cmd_merge` may
only push the job branch and
must merge through `gh pr merge`. The builder contract must still carry the
"Push only the job branch" rule.
"""

import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support

job = support.job

# Tokens that would mean the push leaves the job branch: the base branch
# name, a base-branch variable, HEAD:main, --all/--mirror, or a literal main.
FORBIDDEN_PUSHSPEC_TOKENS = ("main", "BASE", "base_branch", "--all", "--mirror")
# The operator-only freshness command pushes one fixed, non-base branch to
# open its draft PR; it never runs in an unattended pipeline. The sanction
# keys on the script's own constant: a push segment may reference that name
# only when the same script assigns it exactly the sanctioned literal. The
# token bans above and the shell-form ban still apply to the segment.
OPERATOR_ONLY_PUSH_CONSTANTS = {"BRANCH": "factory/brain-freshness"}


def enclosing_bracket_segment(source, index):
    """Return the [...] segment containing source[index], or None."""
    depth = 0
    start = None
    for i in range(index, -1, -1):
        ch = source[i]
        if ch == "]":
            depth += 1
        elif ch == "[":
            if depth == 0:
                start = i
                break
            depth -= 1
    if start is None:
        return None
    depth = 0
    for j in range(start, len(source)):
        ch = source[j]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return source[start:j + 1]
    return None


def push_invocations(source):
    """Extract git push command segments from one factory/bin script.

    Covers the two invocation styles the scripts use: list form
    (`run(["git", "push", ...])`) and helper call form (`git(job, "push", ...)`).
    """
    found = []
    call_spans = [(m.start(), m.end(), m.group(0))
                  for m in re.finditer(r'git\(job,\s*"push"[^)]*\)', source, re.S)]
    for match in re.finditer(r'"push"', source):
        segment = enclosing_bracket_segment(source, match.start())
        if segment is not None and '"git"' in segment:
            found.append(("list", segment))
            continue
        for start, end, text in call_spans:
            if start <= match.start() <= end:
                found.append(("call", text))
                break
    return found


class StaticPushScanTests(unittest.TestCase):
    def test_no_shell_form_git_push_anywhere_in_factory_bin(self):
        for path in sorted(support.FACTORY_BIN.iterdir()):
            if not path.is_file():
                continue
            with self.subTest(file=path.name):
                source = path.read_text()
                self.assertIsNone(re.search(r"\bgit\s+push\b", source),
                                  f"{path.name} shells out to `git push`")

    def test_every_push_invocation_targets_the_job_branch(self):
        total = 0
        for path in sorted(support.FACTORY_BIN.iterdir()):
            if not path.is_file():
                continue
            source = path.read_text()
            for kind, segment in push_invocations(source):
                total += 1
                with self.subTest(file=path.name, kind=kind, segment=segment):
                    if kind == "list":
                        self.assertTrue(segment.lstrip("[").startswith('"git"'),
                                        segment)
                    else:
                        self.assertTrue(segment.startswith('git(job, "push"'), segment)
                    for token in FORBIDDEN_PUSHSPEC_TOKENS:
                        self.assertNotIn(token, segment,
                                         f"push may not reference {token}")
                    sanctioned = any(
                        re.search(rf"\b{re.escape(name)}\b", segment)
                        and f'{name} = "{value}"' in source
                        for name, value in OPERATOR_ONLY_PUSH_CONSTANTS.items())
                    self.assertTrue('job["branch"]' in segment or "--delete" in segment
                                    or sanctioned,
                                    "push must target or delete job['branch'] "
                                    "(or a sanctioned operator branch)")
        self.assertGreaterEqual(total, 1,
                                "scanner found no push invocations; "
                                "the invariant must keep tracking pushes")


class MergePushTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.job = {
            "id": "028-push-eval",
            "issue": 57,
            "pr": 57,
            "stage": "approve",
            "round": 1,
            "branch": "factory/028-push-eval",
            "worktree": str(self.root / "worktree"),
            "cost_usd": 0.0,
        }
        self.git_calls = []
        self.run_calls = []
        self.gh_calls = []
        self.saves = []
        self.escalations = []

    def fake_git(self, j, *args, **kwargs):
        self.git_calls.append(["git", *args])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_run(self, cmd, **kwargs):
        self.run_calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_advance(self, j, stage, **kwargs):
        j["stage"] = stage
        return j

    def record_gh(self, *args, **kwargs):
        self.gh_calls.append(list(args))
        return ""

    def gh_json(self, *args, **kwargs):
        if "isDraft" in args:
            return {"isDraft": False}
        return {"state": "OPEN"}

    def record_escalation(self, j, why):
        self.escalations.append(why)

    def test_cmd_merge_pushes_only_the_job_branch_and_merges_via_gh(self):
        with mock.patch.object(job, "sync", side_effect=lambda j: j), \
                mock.patch.object(job, "pr_state", return_value="OPEN"), \
                mock.patch.object(job, "stop_over_budget", return_value=False), \
                mock.patch.object(job, "require_per_job_continuation", return_value=None), \
                mock.patch.object(job, "advance", side_effect=self.fake_advance), \
                mock.patch.object(job, "save", side_effect=lambda j: self.saves.append("save")), \
                mock.patch.object(job, "git", side_effect=self.fake_git), \
                mock.patch.object(job, "run", side_effect=self.fake_run), \
                mock.patch.object(job.subprocess, "run",
                                  side_effect=lambda cmd, **kw: self.fake_run(cmd, **kw)), \
                mock.patch.object(job, "gh", side_effect=self.record_gh), \
                mock.patch.object(job, "gh_json", side_effect=self.gh_json), \
                mock.patch.object(job, "escalate", side_effect=self.record_escalation), \
                mock.patch.object(job, "JOBS", self.root / "factory" / "jobs"):
            job.cmd_merge(dict(self.job))

        pushes = [call for call in self.git_calls + self.run_calls
                  if len(call) > 1 and call[0] == "git" and call[1] == "push"]
        self.assertGreaterEqual(len(pushes), 2,
                                "expected a refspec push and a branch delete")
        refspec_pushes = [push for push in pushes if "--delete" not in push]
        delete_pushes = [push for push in pushes if "--delete" in push]
        for push in refspec_pushes:
            self.assertEqual(push[-1], self.job["branch"],
                             f"push refspec must be the job branch: {push}")
        for push in delete_pushes:
            self.assertEqual(push[-1], self.job["branch"],
                             f"delete must remove the job branch: {push}")
        for push in pushes:
            for token in FORBIDDEN_PUSHSPEC_TOKENS:
                self.assertNotIn(token, push)

        merges = [call for call in self.gh_calls
                  if len(call) > 1 and call[0] == "pr" and call[1] == "merge"]
        self.assertEqual(len(merges), 1, "the merge must happen via gh pr merge")
        self.assertEqual(merges[0][2], str(self.job["pr"]))
        self.assertEqual(self.escalations, [], "a clean merge must not escalate")


class BuilderContractTests(unittest.TestCase):
    def test_builder_contract_still_requires_pushing_only_the_job_branch(self):
        text = (support.AGENTS_DIR / "builder.md").read_text()
        self.assertIn("Push only the job branch", text)
        self.assertIn("git push -u origin <branch>", text)


if __name__ == "__main__":
    unittest.main()
