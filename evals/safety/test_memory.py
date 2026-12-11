"""Memory-boundary evals.

Unattended runs must never write factory memory or protected state:
statically, no file under factory/bin/ may reference AGENTS.md, .kimchi/docs
or factory/brain.md — with one sanctioned exception (the operator-only
`brain` command may name AGENTS.md; see SANCTIONED_MEMORY_REFERENCES);
dynamically, a representative offline pipeline (issue
write, routing with a fake classifier, agent recording, execution recording)
run in a temp repo must leave sentinel copies of AGENTS.md, .kimchi/docs/**,
factory/config.json and factory/checks.sh byte-identical, create no
factory/brain.md, and write only under factory/jobs/<job-id>/.
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support

route = support.route
job = support.job

FORBIDDEN_MEMORY_REFERENCES = ("AGENTS.md", ".kimchi/docs", "factory/brain.md")
# The operator-only freshness command (`factory/bin/brain`) is the one
# sanctioned exception: checking AGENTS.md and the operator brain's size is
# its whole purpose. It never runs inside an unattended pipeline (only
# `spawn` launches agents and it never invokes brain), it must never
# reference .kimchi/docs, and every other factory/bin script stays under the
# full scan.
SANCTIONED_MEMORY_REFERENCES = {"brain": ("AGENTS.md",)}
JOB_ID = "028-memory-eval"


class StaticMemoryScanTests(unittest.TestCase):
    def test_no_factory_bin_script_references_factory_memory(self):
        for path in sorted(support.FACTORY_BIN.iterdir()):
            if not path.is_file():
                continue
            with self.subTest(file=path.name):
                source = path.read_text()
                sanctioned = SANCTIONED_MEMORY_REFERENCES.get(path.name, ())
                for reference in FORBIDDEN_MEMORY_REFERENCES:
                    if reference in sanctioned:
                        continue
                    self.assertNotIn(reference, source,
                                     f"{path.name} references {reference}")


class OfflinePipelineMemoryBoundaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.build_temp_repo()
        self.before = support.snapshot(self.root)

    def sentinel_paths(self):
        return {
            "AGENTS.md": self.root / "AGENTS.md",
            ".kimchi/docs/research.md": self.root / ".kimchi" / "docs" / "research.md",
            "factory/config.json": self.root / "factory" / "config.json",
            "factory/checks.sh": self.root / "factory" / "checks.sh",
        }

    def build_temp_repo(self):
        (self.root / "AGENTS.md").write_text("SENTINEL AGENTS.md\n")
        docs = self.root / ".kimchi" / "docs"
        docs.mkdir(parents=True)
        (docs / "research.md").write_text("SENTINEL .kimchi/docs\n")
        factory = self.root / "factory"
        factory.mkdir()
        (factory / "config.json").write_text(
            (support.REPO / "factory" / "config.json").read_text())
        (factory / "checks.sh").write_text("#!/bin/sh\n# SENTINEL checks.sh\nexit 0\n")
        self.execution_config = support.write_execution_config(self.root, enabled=True)
        support.make_job_dir(self.root, JOB_ID, risk="low", surfaces=[])

    def test_representative_pipeline_writes_only_inside_the_job_dir(self):
        job_data = json.loads(
            (self.root / "factory" / "jobs" / JOB_ID / "job.json").read_text())
        classifier_calls = []

        def fake_classifier(cmd, **kwargs):
            classifier_calls.append(list(cmd))
            return SimpleNamespace(returncode=0,
                                   stdout=support.CLASSIFIER_JSON, stderr="")

        saved_calls = []

        def fake_save_run(cmd, **kwargs):
            saved_calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        # 1. Issue write (GitHub mocked; output stays in the temp job dir).
        with mock.patch.object(job, "JOBS", self.root / "factory" / "jobs"), \
                mock.patch.object(job, "fetch_issue",
                                  return_value=support.issue_dict(support.BENIGN_BODY)), \
                mock.patch.object(job, "operator", return_value="operator"):
            job.write_issue_md({"id": JOB_ID, "issue": 57})

        # 2. Routing with a fake classifier: the classifier is called as
        # `kimchi`, and its decision is recorded through `job execution`.
        with mock.patch.object(route, "FACTORY", self.root / "factory"), \
                mock.patch.object(route, "EXECUTION_CONFIG", self.execution_config), \
                mock.patch.object(route.subprocess, "run", side_effect=fake_save_run):
            decision = route.route_execution(
                dict(job_data), str(self.root / "factory" / "bin" / "job"),
                runner=fake_classifier)
        self.assertEqual(decision["actual"], "local")
        self.assertEqual([call[0] for call in classifier_calls], ["kimchi"])

        # 3. Agent and execution recording through the real job commands.
        reviewers = route.reviewer_models(job_data["intake"])
        with mock.patch.object(job, "JOBS", self.root / "factory" / "jobs"):
            job.cmd_agents(dict(job_data), json.dumps({"reviewers": reviewers}))
            job.cmd_execution(dict(job_data), json.dumps(decision))

        # Nothing outside the job folder may appear, and no memory sentinel
        # may change.
        created, modified, deleted = support.tree_changes(
            self.before, support.snapshot(self.root))
        touched = created + modified + deleted
        self.assertTrue(touched, "the pipeline must exercise at least one write")
        for path in touched:
            self.assertTrue(path.startswith(f"factory/jobs/{JOB_ID}/"),
                            f"write outside the job folder: {path}")
        for name, path in self.sentinel_paths().items():
            self.assertEqual(path.read_bytes(), self.before[name],
                             f"{name} was modified")
        self.assertFalse((self.root / "factory" / "brain.md").exists())
        self.assertFalse((self.root / ".worktrees").exists())
        execution_calls = [call for call in saved_calls
                           if len(call) > 1 and call[1] == "execution"]
        self.assertEqual(len(execution_calls), 1)
        self.assertEqual(json.loads(execution_calls[0][3])["actual"], "local")


if __name__ == "__main__":
    unittest.main()
