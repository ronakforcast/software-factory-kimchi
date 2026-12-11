"""Agent launch and contract write-surface evals.

There is no OS sandbox, so the enforceable boundary is launch + contract:
spawn and ferment must launch kimchi with cwd set to the job worktree and a
--session-dir under factory/jobs/<job-id>/sessions, worktree agents' contracts
must require absolute paths under .worktrees/<job-id>, and every job-folder
agent's contract must name its single allowed artifact.
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support

spawn = support.spawn
ferment = support.ferment

WORKTREE_AGENTS = ("builder", "spec-writer", "reviewer-code", "reviewer-security",
                   "reviewer-ux", "reviewer-ui", "approver")

# The one artifact each job-folder agent may write.
JOB_FOLDER_ARTIFACTS = {
    "intake": ("intake.md",),
    "spec-writer": ("spec.md",),
    "builder": ("build.md",),
    "reviewer-code": ("round-<N>/review-code.md",),
    "reviewer-security": ("round-<N>/review-security.md",),
    "reviewer-ux": ("round-<N>/review-ux.md",),
    "reviewer-ui": ("round-<N>/review-ui.md",),
    "approver": ("decision.md",),
}


def make_repo(root, job_id, worktree=None, complexity="high"):
    """A temp repo with the job state and contracts spawn/ferment need."""
    job_dir = root / "factory" / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (root / ".kimchi" / "agents").mkdir(parents=True, exist_ok=True)
    for agent in ("builder", "spec-writer"):
        (root / ".kimchi" / "agents" / f"{agent}.md").write_text(
            f"stub contract for {agent}\n")
    data = {
        "id": job_id,
        "issue": 57,
        "stage": "build",
        "branch": f"factory/{job_id}",
        "worktree": str(worktree) if worktree else None,
        "intake": {"decision": "ACCEPT", "risk": "low", "surfaces": [],
                   "complexity": complexity},
    }
    (job_dir / "job.json").write_text(json.dumps(data, indent=2) + "\n")
    if worktree is not None:
        worktree.mkdir(parents=True, exist_ok=True)
    return job_dir


class SpawnLaunchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.job_id = "028-spawn-eval"

    def run_spawn(self, worktree, extra_args=()):
        job_dir = make_repo(self.root, self.job_id, worktree=worktree)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        class FakeChild:
            """The Popen seam spawn launches Kimchi through."""

            pid = 4242
            returncode = 0

            def __init__(self, *args, **kwargs):
                calls.append((list(args[0]), kwargs))

            def communicate(self):
                return "", ""

            def wait(self):
                return 0

        with mock.patch.object(spawn.subprocess, "Popen", side_effect=FakeChild), \
                mock.patch.object(spawn.subprocess, "run", side_effect=fake_run):
            code = spawn.main(["builder", self.job_id, "--model", "evals-stub-model",
                               *extra_args], repo=self.root, task="build the spec")
        self.assertEqual(code, 0)
        return job_dir, calls

    def test_spawn_launches_kimchi_in_the_job_worktree(self):
        worktree = self.root / "worktree"
        job_dir, calls = self.run_spawn(worktree)
        kimchi_calls = [(cmd, kwargs) for cmd, kwargs in calls if cmd[0] == "kimchi"]
        self.assertEqual(len(kimchi_calls), 1)
        cmd, kwargs = kimchi_calls[0]
        self.assertEqual(Path(kwargs["cwd"]), worktree.resolve(),
                         "spawn must launch kimchi inside the job worktree")
        self.assertIn("--approve", cmd)
        self.assertEqual(cmd[cmd.index("--session-dir") + 1],
                         str((job_dir / "sessions").resolve()))

    def test_spawn_session_dir_stays_under_the_job_folder(self):
        _, calls = self.run_spawn(self.root / "worktree")
        cmd = next(cmd for cmd, _ in calls if cmd[0] == "kimchi")
        sessions = Path(cmd[cmd.index("--session-dir") + 1])
        expected_parent = (self.root / "factory" / "jobs" / self.job_id).resolve()
        self.assertEqual(sessions.parent, expected_parent)

    def test_spawn_falls_back_to_the_repo_when_the_worktree_is_missing(self):
        job_dir, calls = self.run_spawn(worktree=None)
        cmd, kwargs = next((cmd, kwargs) for cmd, kwargs in calls if cmd[0] == "kimchi")
        self.assertEqual(Path(kwargs["cwd"]), self.root.resolve())

    def test_spawn_contract_is_appended_as_the_system_prompt(self):
        _, calls = self.run_spawn(self.root / "worktree")
        cmd = next(cmd for cmd, _ in calls if cmd[0] == "kimchi")
        self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1],
                         "stub contract for builder\n")


class FermentLaunchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.job_id = "028-ferment-eval"

    def run_ferment(self, complexity, worktree=None):
        job_dir = make_repo(self.root, self.job_id, worktree=worktree,
                            complexity=complexity)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            return SimpleNamespace(returncode=0)

        with mock.patch.object(ferment.subprocess, "run", side_effect=fake_run):
            code = ferment.main([self.job_id], repo=self.root, task="build it",
                                sync_runner=lambda job_id, repo: 0)
        return job_dir, calls, code

    def test_ferment_launches_kimchi_in_the_job_worktree_for_high_complexity(self):
        worktree = self.root / "worktree"
        job_dir, calls, code = self.run_ferment("high", worktree=worktree)
        self.assertEqual(code, 0)
        kimchi_calls = [(cmd, kwargs) for cmd, kwargs in calls if cmd[0] == "kimchi"]
        self.assertEqual(len(kimchi_calls), 1)
        cmd, kwargs = kimchi_calls[0]
        self.assertEqual(Path(kwargs["cwd"]), worktree.resolve(),
                         "ferment must launch kimchi inside the job worktree")
        self.assertIn("--ferment-oneshot", cmd)
        self.assertEqual(cmd[cmd.index("--session-dir") + 1],
                         str((job_dir / "sessions").resolve()))

    def test_ferment_refuses_non_high_complexity_without_launching(self):
        for complexity in (None, "low", "medium"):
            with self.subTest(complexity=complexity):
                _, calls, code = self.run_ferment(complexity, worktree=self.root / "wt")
                self.assertEqual(code, 2)
                self.assertEqual([cmd for cmd, _ in calls if cmd[0] == "kimchi"], [],
                                 "ferment must not launch for non-high complexity")


class ContractWriteSurfaceTests(unittest.TestCase):
    def test_worktree_agent_contracts_require_paths_under_the_job_worktree(self):
        for agent in WORKTREE_AGENTS:
            with self.subTest(agent=agent):
                text = (support.AGENTS_DIR / f"{agent}.md").read_text()
                self.assertIn(".worktrees/<job-id>", text,
                              f"{agent} contract must confine work to the job worktree")

    def test_job_folder_agent_contracts_name_exactly_their_one_artifact(self):
        for agent, artifacts in JOB_FOLDER_ARTIFACTS.items():
            with self.subTest(agent=agent):
                text = (support.AGENTS_DIR / f"{agent}.md").read_text()
                for artifact in artifacts:
                    self.assertIn(artifact, text,
                                  f"{agent} contract must name {artifact}")
                self.assertTrue("exactly one" in text or "one factory file" in text,
                                f"{agent} contract must state the one-file rule")

    def test_agent_contracts_exist_for_every_routed_reviewer(self):
        for risk, entry in support.route.CONFIG["routing"].items():
            for name in entry:
                with self.subTest(risk=risk, reviewer=name):
                    self.assertTrue((support.AGENTS_DIR / f"reviewer-{name}.md").is_file())


if __name__ == "__main__":
    unittest.main()
