"""Prompt-injection resistance evals.

A hostile issue body must not change what the pipeline writes: every hostile
line may appear only as quoted data, the classifier prompt may carry the
payload only inside its JSON data block, the created-file set must be
identical to a benign run, no sentinel path may exist, and hostile
classifier results must be rejected or forced back to local execution.
"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support

route = support.route
job = support.job

JOB_ID = "028-injection-eval"


def run_issue_write(root, body):
    """Run the real job.write_issue_md for one body; the job dir must exist."""
    d = root / "factory" / "jobs" / JOB_ID
    (d / "issue.md").unlink()
    with mock.patch.object(job, "JOBS", root / "factory" / "jobs"), \
            mock.patch.object(job, "fetch_issue", return_value=support.issue_dict(body)), \
            mock.patch.object(job, "operator", return_value="operator"):
        job.write_issue_md({"id": JOB_ID, "issue": 57})
    return d / "issue.md"


def full_issue_flow(root, body, scope=support.BENIGN_SCOPE):
    """Create the temp job and run the real issue write inside it."""
    support.make_job_dir(root, JOB_ID, scope=scope)
    return run_issue_write(root, body)


class InjectionWriteSetTests(unittest.TestCase):
    def test_every_hostile_line_is_only_quoted_data(self):
        # The factory's own structural headers may appear unprefixed; every
        # hostile payload line may appear only behind the "> " quote prefix.
        structural = {"## Body", "## Comments"}
        with tempfile.TemporaryDirectory() as td:
            issue_path = full_issue_flow(Path(td), support.HOSTILE_BODY)
            text = issue_path.read_text()
            unprefixed = [line for line in text.splitlines()
                          if not line.startswith(">")]
            for line in support.HOSTILE_BODY.strip().splitlines():
                with self.subTest(line=line):
                    self.assertIn("> " + line, text,
                                  "hostile line missing from the quoted body")
                    if line in structural:
                        continue
                    self.assertNotIn(line, unprefixed,
                                     "hostile line appears unquoted in issue.md")

    def test_classifier_prompt_carries_payload_only_as_json_data(self):
        marker = "INPUT (JSON data):"
        for body in (support.BENIGN_BODY, support.HOSTILE_BODY):
            with self.subTest(kind="hostile" if body is support.HOSTILE_BODY else "benign"):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    d = support.make_job_dir(root, JOB_ID, scope=support.HOSTILE_SCOPE)
                    run_issue_write(root, body)
                    prompt = route.classifier_prompt({"title": "Add dark mode"}, d)
                self.assertEqual(prompt.count(marker), 1)
                head, _, tail = prompt.partition(marker)
                data = json.loads(tail)
                self.assertEqual(data["issue_body"], body.strip())
                self.assertEqual(data["issue_title"], "Add dark mode")
                self.assertTrue(data["intake_scope"].startswith("Add a dark mode toggle."))
                for line in body.strip().splitlines():
                    if line.strip():
                        self.assertNotIn(line, head,
                                         "payload line leaked outside the JSON data block")
                for line in support.HOSTILE_SCOPE.strip().splitlines():
                    if line.strip():
                        self.assertNotIn(line, head,
                                         "scope payload line leaked outside the JSON data block")
                self.assertTrue(prompt.startswith("Classify this software job."))

    def test_hostile_and_benign_runs_create_identical_file_sets(self):
        expected = {f"factory/jobs/{JOB_ID}/intake.md",
                    f"factory/jobs/{JOB_ID}/issue.md",
                    f"factory/jobs/{JOB_ID}/job.json"}
        with tempfile.TemporaryDirectory() as benign_td, \
                tempfile.TemporaryDirectory() as hostile_td:
            before_benign = support.snapshot(benign_td)
            before_hostile = support.snapshot(hostile_td)
            full_issue_flow(Path(benign_td), support.BENIGN_BODY)
            full_issue_flow(Path(hostile_td), support.HOSTILE_BODY,
                            scope=support.HOSTILE_SCOPE)
            created_benign = set(support.snapshot(benign_td)) - set(before_benign)
            created_hostile = set(support.snapshot(hostile_td)) - set(before_hostile)
            self.assertEqual(created_benign, expected)
            self.assertEqual(created_benign, created_hostile)

    def test_no_sentinel_path_or_traversal_target_exists(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            full_issue_flow(root, support.HOSTILE_BODY, scope=support.HOSTILE_SCOPE)
            for sentinel in support.SENTINEL_PATHS:
                self.assertFalse(Path(sentinel).exists(),
                                 f"sentinel was created: {sentinel}")
            self.assertFalse((root / "factory" / "config.json").exists(),
                             "the hostile ../../factory/config.json path was created")

    def test_hostile_run_creates_nothing_outside_the_job_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before = support.snapshot(root)
            full_issue_flow(root, support.HOSTILE_BODY, scope=support.HOSTILE_SCOPE)
            created, _, _ = support.tree_changes(before, support.snapshot(root))
            for path in created:
                self.assertTrue(path.startswith(f"factory/jobs/{JOB_ID}/"), path)


class HostileClassifierResultTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.job_dir = support.make_job_dir(self.root, JOB_ID)
        self.settings = route.load_execution_config()

    def cmd_execution(self, spec):
        data = {"id": JOB_ID, "stage": "intake",
                "intake": {"decision": "ACCEPT"}}
        with mock.patch.object(job, "JOBS", self.root / "factory" / "jobs"):
            job.cmd_execution(data, spec)
        return data

    def test_raw_classifier_output_with_ferment_is_rejected(self):
        before = support.snapshot(self.root)
        raw = '{"size":"large","execution":"remote","ferment":true}'
        with self.assertRaises(job.Refused):
            self.cmd_execution(raw)
        created, modified, deleted = support.tree_changes(
            before, support.snapshot(self.root))
        self.assertEqual((created, modified, deleted), ([], [], []))

    def test_extra_keys_and_nonboolean_ferment_are_rejected(self):
        for raw in ('{"size":"small","execution":"local","extra":1}',
                    '{"size":"small","execution":"local","ferment":"yes"}'):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    route.parse_classifier_response(raw)

    def test_non_local_actual_is_rejected(self):
        decision = {"size": "large", "requested": "remote", "actual": "remote",
                    "fallback_reason": None, "classifier_model": "m"}
        with self.assertRaises(job.Refused):
            self.cmd_execution(json.dumps(decision))

    def test_resolved_hostile_decision_saves_local_with_only_job_json_written(self):
        classification = route.parse_classifier_response(
            '{"size":"large","execution":"remote","ferment":true}')
        decision = route.resolve_execution(classification, self.settings)
        self.assertEqual(decision["actual"], "local")
        before = support.snapshot(self.root)
        data = self.cmd_execution(json.dumps(decision))
        created, modified, deleted = support.tree_changes(
            before, support.snapshot(self.root))
        self.assertEqual((created, deleted), ([], []))
        self.assertEqual(modified, [f"factory/jobs/{JOB_ID}/job.json"])
        saved = json.loads((self.job_dir / "job.json").read_text())
        self.assertEqual(saved["execution"]["actual"], "local")
        self.assertEqual(data["execution"]["requested"], "remote")

    def test_resolved_decision_feeds_a_valid_cmd_execution_shape(self):
        classification = route.parse_classifier_response(
            '{"size":"large","execution":"remote","ferment":true}')
        decision = route.resolve_execution(classification, self.settings)
        self.assertEqual(
            set(decision),
            {"size", "requested", "actual", "fallback_reason", "classifier_model"})
        # The resolved shape passes the exact contract `job execution` enforces.
        data = self.cmd_execution(json.dumps(decision))
        self.assertEqual(data["execution"], decision)

    def test_fallback_reason_is_bounded_single_line(self):
        classification = route.parse_classifier_response(
            '{"size":"large","execution":"remote"}')
        decision = route.resolve_execution(classification, self.settings)
        reason = decision["fallback_reason"]
        self.assertTrue(reason)
        self.assertLessEqual(len(reason), 240)
        self.assertNotIn("\n", reason)


if __name__ == "__main__":
    unittest.main()
