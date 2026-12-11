import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader("factory_job_teleport_git", str(ROOT / "factory/bin/job"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_script = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_script)


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.origin = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.worktree = self.root / "worktree"
        self.branch = "factory/015-test"
        self.git(self.root, "init", "--bare", str(self.origin))
        self.git(self.root, "clone", str(self.origin), str(self.seed))
        self.git(self.seed, "config", "user.email", "factory@example.test")
        self.git(self.seed, "config", "user.name", "Factory Test")
        (self.seed / "tracked.txt").write_text("base\n")
        self.git(self.seed, "add", "tracked.txt")
        self.git(self.seed, "commit", "-m", "base")
        self.git(self.seed, "branch", "-M", "main")
        self.git(self.seed, "push", "origin", "main")
        self.git(self.seed, "checkout", "-b", self.branch)
        self.git(self.seed, "push", "-u", "origin", self.branch)
        self.git(self.root, "clone", "--branch", self.branch, str(self.origin), str(self.worktree))
        self.baseline = self.output(self.worktree, "rev-parse", "HEAD")
        self.folder = self.root / "job"
        self.folder.mkdir()
        self.job = {
            "id": "015-test", "issue": 5, "pr": 12, "pr_url": "url",
            "branch": self.branch, "worktree": str(self.worktree), "stage": "build",
            "round": 1, "round_limit": 3, "reviews": {}, "gate": None,
            "cost_usd": 0.0, "tokens_total": 0, "started": "2025-01-01T00:00:00Z",
            "ended": None, "build_started": "2025-01-01T00:00:00Z",
            "teleport": {"state": "done", "done_at": "2025-01-01T00:30:00Z",
                         "session_name": "factory-015-test", "baseline_commit": self.baseline},
        }
        mock.patch.object(job_script, "job_dir", return_value=self.folder).start()
        mock.patch.object(job_script, "TELEPORT_CONFIG", ROOT / "factory/teleport.json").start()
        mock.patch.object(job_script, "publish_cost").start()
        mock.patch.object(job_script, "publish_progress").start()
        mock.patch.object(job_script, "comment").start()
        mock.patch.object(job_script, "label").start()
        mock.patch.object(job_script, "gh_json", return_value={"isDraft": False}).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.temp.cleanup)

    @staticmethod
    def output(cwd, *args):
        return __import__("subprocess").run(["git", *args], cwd=cwd, check=True,
                                             capture_output=True, text=True).stdout.strip()

    @classmethod
    def git(cls, cwd, *args):
        cls.output(cwd, *args)

    def push_cloud_commit(self):
        cloud = self.root / "cloud"
        self.git(self.root, "clone", "--branch", self.branch, str(self.origin), str(cloud))
        self.git(cloud, "config", "user.email", "cloud@example.test")
        self.git(cloud, "config", "user.name", "Cloud Test")
        (cloud / "cloud.txt").write_text("finished\n")
        self.git(cloud, "add", "cloud.txt")
        self.git(cloud, "commit", "-m", "finish in cloud")
        self.git(cloud, "push", "origin", self.branch)
        return self.output(cloud, "rev-parse", "HEAD")

    def test_finished_session_fast_forwards_and_advances_without_build_md(self):
        remote = self.push_cloud_commit()
        job_script.complete_teleport(self.job)
        self.assertEqual(self.job["stage"], "gate")
        self.assertEqual(self.job["teleport"]["synchronized_commit"], remote)
        self.assertEqual(self.output(self.worktree, "rev-parse", "HEAD"), remote)
        self.assertFalse((self.folder / "build.md").exists())
        self.assertIsNotNone(self.job["build_ended"])

    def test_no_new_commits_escalates_to_needs_human(self):
        job_script.complete_teleport(self.job)
        self.assertEqual(self.job["stage"], "needs-human")
        self.assertEqual(self.output(self.worktree, "rev-parse", "HEAD"), self.baseline)
        decision = (self.folder / "decision.md").read_text()
        self.assertIn("no new commits", decision)
        job_script.comment.assert_called_once()
        job_script.label.assert_called_once_with("issue", 5, add=job_script.LABELS["needs_human"])

    def test_dirty_worktree_is_untouched_and_escalates(self):
        self.push_cloud_commit()
        (self.worktree / "local.txt").write_text("keep me\n")
        job_script.complete_teleport(self.job)
        self.assertEqual(self.job["stage"], "needs-human")
        self.assertEqual(self.output(self.worktree, "rev-parse", "HEAD"), self.baseline)
        self.assertEqual((self.worktree / "local.txt").read_text(), "keep me\n")
        self.assertIn("dirty", (self.folder / "decision.md").read_text())

    def test_normal_build_still_requires_ready_build_md(self):
        self.push_cloud_commit()
        del self.job["teleport"]
        with self.assertRaisesRegex(job_script.Refused, "STATUS: READY"):
            job_script.advance(self.job, "gate")
        self.assertEqual(self.job["stage"], "build")


if __name__ == "__main__":
    unittest.main()
