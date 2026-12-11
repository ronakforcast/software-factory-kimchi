import contextlib
import importlib.machinery
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "board-sync"
LOADER = importlib.machinery.SourceFileLoader("factory_board_sync", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
board_sync = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(board_sync)


class ReadinessVerdictTests(unittest.TestCase):
    """The helper surfaces the saved verdict; the aggregation stays in bin/job."""

    def test_saved_verdict_and_unknown_default(self):
        self.assertEqual(board_sync.readiness_verdict({"readiness": {"verdict": "READY"}}), "READY")
        self.assertEqual(
            board_sync.readiness_verdict({"readiness": {"verdict": "NOT-READY"}}), "NOT-READY")
        self.assertEqual(board_sync.readiness_verdict({}), "unknown")
        self.assertEqual(board_sync.readiness_verdict({"readiness": {}}), "unknown")
        self.assertEqual(board_sync.readiness_verdict({"readiness": {"verdict": "   "}}), "unknown")
        self.assertEqual(board_sync.readiness_verdict({"readiness": "READY"}), "unknown")
        self.assertEqual(board_sync.readiness_verdict({"readiness": {"verdict": 5}}), "unknown")

    def test_sync_output_includes_saved_verdict_without_extra_calls(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for job_id, issue, stage, pr, readiness in (
                    ("038-x", 68, "review", 12, {"verdict": "READY", "round": 1, "lanes": {}}),
                    ("039-y", 70, "build", None, None)):
                folder = root / "factory" / "jobs" / job_id
                folder.mkdir(parents=True)
                (folder / "job.json").write_text(json.dumps(
                    {"id": job_id, "issue": issue, "stage": stage, "pr": pr,
                     "branch": f"factory/{job_id}", "readiness": readiness}))
            gh_calls = []
            fake_subprocess = mock.MagicMock()
            fake_subprocess.run.return_value = subprocess.CompletedProcess(
                [], 0, stdout=str(root), stderr="")

            def record_gh(args):
                gh_calls.append(args)
                return None

            with mock.patch.object(board_sync, "subprocess", fake_subprocess), \
                    mock.patch.object(board_sync, "run_gh", side_effect=record_gh), \
                    mock.patch.object(board_sync, "get_project_items",
                                      return_value=({"68": "item-1", "70": "item-2"},
                                                    {"12": "pr-1"})), \
                    mock.patch.object(board_sync, "add_project_item", return_value="new-item"), \
                    mock.patch.object(board_sync, "update_status", return_value="ok"), \
                    mock.patch.object(board_sync, "job_pr_number",
                                      side_effect=lambda job: job.get("pr")), \
                    mock.patch.object(board_sync, "repo_url",
                                      return_value="https://example.com/repo"):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    self.assertTrue(board_sync.sync_job("038-x"))
                    self.assertTrue(board_sync.sync_job("039-y"))
            out = stdout.getvalue()
            self.assertIn("#68 → review (readiness: READY)", out)
            self.assertIn("PR #12 → review (readiness: READY)", out)
            self.assertIn("#70 → build (readiness: unknown)", out)
            # Surfacing the verdict needs no GitHub call of its own.
            self.assertEqual(gh_calls, [])


if __name__ == "__main__":
    unittest.main()
