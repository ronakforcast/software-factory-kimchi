import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "job"
LOADER = importlib.machinery.SourceFileLoader("factory_job_sync", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_module = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_module)


class ApprovalDecisionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.job = {"id": "020-example", "stage": "approve", "round": 1}
        self.dir_patch = mock.patch.object(job_module, "job_dir", return_value=self.directory)
        self.dir_patch.start()

    def tearDown(self):
        self.dir_patch.stop()
        self.temp.cleanup()

    def decide(self, text):
        (self.directory / "decision.md").write_text(text)

    def test_escalated_approval_moves_to_needs_human(self):
        self.decide("ESCALATE\n\n## Why\nNeeds a human.\n")
        moved = {"id": self.job["id"], "stage": "needs-human"}
        with mock.patch.object(job_module, "advance", return_value=moved) as advance:
            self.assertIs(job_module.apply_approval_decision(self.job), moved)
        advance.assert_called_once_with(self.job, "needs-human")

    def test_approved_job_stays_in_approve_for_merge(self):
        self.decide("APPROVE\n")
        with mock.patch.object(job_module, "advance") as advance:
            self.assertIs(job_module.apply_approval_decision(self.job), self.job)
        advance.assert_not_called()

    def test_other_stages_and_missing_decisions_are_untouched(self):
        for stage in ("review", "build", "needs-human"):
            with self.subTest(stage=stage):
                self.job["stage"] = stage
                self.decide("ESCALATE\n")
                with mock.patch.object(job_module, "advance") as advance:
                    self.assertIs(job_module.apply_approval_decision(self.job), self.job)
                advance.assert_not_called()
        self.job["stage"] = "approve"
        (self.directory / "decision.md").unlink()
        with mock.patch.object(job_module, "advance") as advance:
            self.assertIs(job_module.apply_approval_decision(self.job), self.job)
        advance.assert_not_called()

    def test_sync_and_publish_applies_the_decision(self):
        self.decide("ESCALATE\n")
        moved = {"id": self.job["id"], "stage": "needs-human"}
        with mock.patch.object(job_module, "sync", return_value=self.job), \
                mock.patch.object(job_module, "advance", return_value=moved) as advance, \
                mock.patch.object(job_module, "sync_teleport"), \
                mock.patch.object(job_module, "publish_cost"), \
                mock.patch.object(job_module, "publish_progress"), \
                mock.patch.object(job_module, "save"):
            self.assertIs(job_module.sync_and_publish(self.job), moved)
        advance.assert_called_once_with(self.job, "needs-human")


class BoardPublicationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.job = {"id": "001-example", "stage": "build"}
        self.repo_patch = mock.patch.object(job_module, "REPO", self.repo)
        self.repo_patch.start()

    def tearDown(self):
        self.repo_patch.stop()
        self.temp.cleanup()

    def test_real_job_dir_publishes_board(self):
        job_dir = self.repo / "factory" / "jobs" / self.job["id"]
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text("{}")
        with mock.patch.object(job_module.subprocess, "run") as run:
            job_module.publish_board(self.job)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-1], self.job["id"])

    def test_missing_job_dir_is_ignored(self):
        with mock.patch.object(job_module.subprocess, "run") as run:
            job_module.publish_board(self.job)
        run.assert_not_called()

    def test_a_missing_board_sync_script_never_fails_the_transition(self):
        job_dir = self.repo / "factory" / "jobs" / self.job["id"]
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text("{}")
        missing = self.repo / "factory" / "bin" / "board-sync"
        with mock.patch.object(job_module, "BIN", missing.parent), \
                mock.patch.object(job_module.subprocess, "run",
                                  side_effect=FileNotFoundError(2, "No such file")):
            job_module.publish_board(self.job)


if __name__ == "__main__":
    unittest.main()
