import importlib.machinery
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "spawn"
sys.path.insert(0, str(MODULE_PATH.parent))
LOADER = importlib.machinery.SourceFileLoader("factory_spawn", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
spawn = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(spawn)


class SpawnTest(unittest.TestCase):
    def make_repo(self, root, job_id="001-test", agent="intake"):
        repo = Path(root)
        (repo / ".kimchi" / "agents").mkdir(parents=True)
        (repo / ".kimchi" / "agents" / f"{agent}.md").write_text(f"{agent} contract\n")
        job_dir = repo / "factory" / "jobs" / job_id
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(json.dumps({"id": job_id, "worktree": str(repo)}))
        return repo

    def test_build_command_uses_session_dir_model_and_contract(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            command, sessions = spawn.build_command(
                "intake", "001-test", "kimchi-dev/kimi-k2.6", "do the work", repo, repo
            )
            self.assertEqual(command[:3], ["kimchi", "-p", "do the work"])
            self.assertIn("--session-dir", command)
            self.assertEqual(command[command.index("--session-dir") + 1],
                             str(sessions))
            self.assertEqual(sessions, (repo / "factory" / "jobs" / "001-test" / "sessions").resolve())
            self.assertEqual(command[command.index("--model") + 1], "kimchi-dev/kimi-k2.6")
            self.assertEqual(command[command.index("--append-system-prompt") + 1],
                             "intake contract\n")
            self.assertIn("--approve", command)

    def test_main_rejects_unknown_job(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(spawn.main(["intake", "nope"], repo=temp, task="x"), 2)

    def test_main_rejects_empty_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            self.assertEqual(spawn.main(["intake", "001-test"], repo=repo, task="  \n"), 2)

    def test_main_runs_kimchi_and_syncs(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            calls = []

            def fake_run(command, **kwargs):
                calls.append((command, kwargs))
                return mock.Mock(returncode=0)

            with mock.patch.object(spawn.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(spawn, "route_model", return_value="kimchi-dev/kimi-k2.6"):
                rc = spawn.main(["intake", "001-test"], repo=repo, task="hello")

            self.assertEqual(rc, 0)
            self.assertEqual(calls[0][0][:3], ["kimchi", "-p", "hello"])
            self.assertEqual(calls[0][1]["env"]["KIMCHI_PERMISSIONS"], "auto")
            self.assertEqual(calls[0][1]["cwd"], repo.resolve())
            self.assertEqual(calls[1][0][-2:], ["sync", "001-test"])

    def test_main_falls_back_to_repo_when_worktree_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            job_dir = repo / "factory" / "jobs" / "001-test"
            (job_dir / "job.json").write_text(json.dumps(
                {"id": "001-test", "worktree": str(repo / "missing")}))
            calls = []

            def fake_run(command, **kwargs):
                calls.append((command, kwargs))
                return mock.Mock(returncode=0)

            with mock.patch.object(spawn.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(spawn, "route_model", return_value="m"):
                self.assertEqual(spawn.main(["intake", "001-test"], repo=repo, task="x"), 0)
            self.assertEqual(calls[0][1]["cwd"], repo.resolve())

    def test_main_propagates_kimchi_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)

            def fake_run(command, **kwargs):
                return mock.Mock(returncode=3 if command[0] == "kimchi" else 0)

            with mock.patch.object(spawn.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(spawn, "route_model", return_value="m"):
                self.assertEqual(spawn.main(["intake", "001-test"], repo=repo, task="x"), 3)


if __name__ == "__main__":
    unittest.main()
