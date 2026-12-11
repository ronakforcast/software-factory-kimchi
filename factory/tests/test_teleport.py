import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def load_source(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


job = load_source("factory_job_teleport", ROOT / "factory/bin/job")
helper = load_source("factory_teleport_helper", ROOT / "factory/bin/teleport")
workspace = job.workspace


class TeleportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        self.config = self.root / "teleport.json"
        self.write_config()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        for name, value in (("JOBS", self.jobs), ("TELEPORT_CONFIG", self.config)):
            mock.patch.object(job, name, value).start()
        mock.patch.object(job, "transcript_usage", return_value=(0.0, 0)).start()
        mock.patch.object(job, "derive_progress", return_value={}).start()
        mock.patch.object(job, "publish_cost").start()
        mock.patch.object(job, "publish_progress").start()
        mock.patch.object(job, "comment").start()
        mock.patch.object(job, "label").start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.temp.cleanup)

    def write_config(self, minutes=30, ref=None, raw=None):
        self.config.write_text(raw or json.dumps({"long_build_minutes": minutes, "workspace": ref}))

    def make_job(self, stage="build", elapsed=None, pr=12):
        job_id = "015-teleport-support-for-long"
        folder = self.jobs / job_id
        folder.mkdir(exist_ok=True)
        (folder / "round-1").mkdir(exist_ok=True)
        value = {
            "id": job_id, "issue": 5, "title": "Teleport", "pr": pr, "pr_url": "url",
            "branch": f"factory/{job_id}", "worktree": str(self.worktree), "stage": stage,
            "round": 1, "round_limit": 3, "intake": None, "agents": {"reviewers": {}},
            "gate": None, "reviews": {}, "cost_usd": 0.0, "tokens_total": 0,
            "started": "2025-01-01T00:00:00Z", "ended": None,
        }
        if elapsed is not None:
            start = datetime(2025, 1, 1, tzinfo=timezone.utc)
            value["build_started"] = "2025-01-01T00:00:00Z"
            self.fixed = datetime.fromtimestamp(start.timestamp() + elapsed, timezone.utc)
        job.save(value)
        return value

    def at(self, seconds):
        fixed = datetime.fromtimestamp(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() + seconds,
                                       timezone.utc)
        return mock.patch.object(job, "datetime", wraps=datetime, now=mock.Mock(return_value=fixed))

    def test_threshold_boundaries_custom_config_and_legacy_job(self):
        value = self.make_job(elapsed=0)
        fixed = datetime(2025, 1, 1, 0, 29, 59, tzinfo=timezone.utc)
        job.update_build_timing(value, fixed)
        self.assertEqual((value["build_elapsed_seconds"], value["long_build"]), (1799, False))
        job.update_build_timing(value, fixed.replace(minute=30, second=0))
        self.assertEqual((value["build_elapsed_seconds"], value["long_build"]), (1800, True))
        self.write_config(minutes=0.5)
        fixed = datetime(2025, 1, 1, 0, 0, 29, tzinfo=timezone.utc)
        job.update_build_timing(value, fixed)
        self.assertFalse(value["long_build"])
        job.update_build_timing(value, fixed.replace(second=30))
        self.assertTrue(value["long_build"])
        legacy = self.make_job(elapsed=None)
        job.update_build_timing(legacy)
        self.assertIsNone(legacy["build_elapsed_seconds"])
        self.assertFalse(legacy["long_build"])

    def test_new_round_starts_clock_but_retry_does_not(self):
        value = self.make_job()
        with mock.patch.object(job, "now", return_value="2025-02-01T00:00:00Z"):
            job.next_round(value)
        started = value["build_started"]
        with mock.patch.object(job, "retry_policy", return_value=(60, 1)), \
                mock.patch.object(job, "sleep"), mock.patch.object(job, "now", return_value="2025-02-01T00:20:00Z"):
            job.cmd_retry(value, "build", None, "offline")
        self.assertEqual(value["build_started"], started)
        self.assertIsNone(value["build_ended"])

    def test_invalid_configuration(self):
        invalid = ["{", "[]", '{"long_build_minutes": 0}', '{"long_build_minutes": true}',
                   '{"long_build_minutes": "30"}', '{"long_build_minutes": 30, "workspace": 4}',
                   '{"long_build_minutes": 30, "workspace": "two words"}']
        for raw in invalid:
            self.write_config(raw=raw)
            with self.subTest(raw=raw), self.assertRaises(job.Refused):
                job.teleport_config()

    def test_one_offer_target_normalized_origin_and_workspace(self):
        value = self.make_job(elapsed=1800)
        job.update_build_timing(value, datetime(2025, 1, 1, 0, 30, tzinfo=timezone.utc))
        results = [mock.Mock(stdout="git@github.com:owner/repo.git\n"), mock.Mock(stdout="a" * 40 + "\n")]
        created = []
        with mock.patch.object(job, "git", side_effect=results), \
                mock.patch.object(job, "now", return_value="2025-01-01T00:30:00Z"), \
                mock.patch.object(job, "gh_json", side_effect=lambda *args: created.append(args) or {"id": 91}):
            job.offer_teleport(value, job.teleport_config())
            job.offer_teleport(value, job.teleport_config())
        self.assertEqual(len(created), 1)
        self.assertIn("/issues/12/comments", created[0][1])
        body = created[0][-1]
        command = "/teleport --fast --git-repo https://github.com/owner/repo.git --branch factory/015-teleport-support-for-long factory-015-teleport-support-for-long"
        self.assertIn(command, body)
        self.assertNotIn("--workspace", body)
        self.assertIn(job.TELEPORT_MARKER, body)
        self.assertEqual(value["teleport"]["comment_id"], 91)
        self.assertEqual(value["teleport"]["baseline_commit"], "a" * 40)
        self.assertNotIn("--allow-dirty", body)

    def test_optional_workspace_and_issue_target(self):
        self.write_config(ref="chosen-workspace")
        value = self.make_job(elapsed=1800, pr=None)
        value["long_build"] = True
        results = [mock.Mock(stdout="https://github.com/owner/repo\n"), mock.Mock(stdout="b" * 40)]
        with mock.patch.object(job, "git", side_effect=results), \
                mock.patch.object(job, "gh_json", return_value={"id": 92}) as github:
            job.offer_teleport(value, job.teleport_config())
        self.assertIn("/issues/5/comments", github.call_args.args[1])
        self.assertIn("--workspace chosen-workspace factory-015", github.call_args.args[-1])

    def test_polling_transitions_absence_ambiguity_errors_and_redaction(self):
        value = self.make_job()
        value["teleport"] = {"state": "offered", "session_name": f"factory-{value['id']}",
                             "baseline_commit": "a" * 40}
        sessions = [[{"name": f"factory-{value['id']}", "workspaceId": "w1", "alive": True}],
                    [{"name": f"factory-{value['id']}", "workspaceId": "w1", "alive": False}]]
        with mock.patch.dict(os.environ, {"KIMCHI_API_KEY": "secret-sentinel", "KIMCHI_ORG_ID": "org"}), \
                mock.patch.object(job, "complete_teleport") as complete, \
                mock.patch.object(workspace.ApiClient, "list_sessions", side_effect=sessions):
            job.poll_teleport(value)
            self.assertEqual(value["teleport"]["state"], "active")
            self.assertEqual(value["teleport"]["workspace_id"], "w1")
            job.poll_teleport(value)
        self.assertEqual(value["teleport"]["state"], "done")
        self.assertIn("done_at", value["teleport"])
        complete.assert_called_once()

        for response, expected in [([], "not visible"),
                                   ([{"name": value["teleport"]["session_name"], "workspaceId": "w", "alive": True}] * 2,
                                    "ambiguous")]:
            value["teleport"].update(state="offered")
            value["teleport"].pop("done_at", None)
            with mock.patch.dict(os.environ, {"KIMCHI_API_KEY": "secret", "KIMCHI_ORG_ID": "org"}), \
                    mock.patch.object(workspace.ApiClient, "list_sessions", return_value=response):
                job.poll_teleport(value)
            self.assertEqual(value["teleport"]["state"], "offered")
            self.assertIn(expected, value["teleport"]["last_error"])
        with mock.patch.dict(os.environ, {"KIMCHI_API_KEY": "secret-sentinel", "KIMCHI_ORG_ID": "org"}), \
                mock.patch.object(workspace.ApiClient, "list_sessions", side_effect=workspace.WorkspaceError("key=secret-sentinel")):
            job.poll_teleport(value)
        self.assertNotIn("secret-sentinel", json.dumps(value))

    def test_summary_displays_build_and_long(self):
        value = self.make_job(elapsed=1800)
        value["build_elapsed_seconds"] = 1800
        value["long_build"] = True
        with mock.patch.object(job, "resolve", return_value=value), \
                mock.patch.object(job, "sync_teleport"), \
                mock.patch.object(job, "update_build_timing"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            job.cmd_summary([value["id"]])
        self.assertRegex(output.getvalue(), r"time\s+build[\s\S]*build 30m long")
        legacy = self.make_job(elapsed=None, pr=None)
        self.assertEqual(job.build_duration(legacy), "-")

    def test_repeated_summary_posts_no_teleport_comments(self):
        value = self.make_job(elapsed=1800)
        with mock.patch.object(job, "resolve", return_value=value), \
                mock.patch.object(job, "gh_json") as github, \
                mock.patch.object(job, "git") as git, \
                contextlib.redirect_stdout(io.StringIO()):
            job.cmd_summary([value["id"]])
            job.cmd_summary([value["id"]])
        github.assert_not_called()
        git.assert_not_called()
        job.comment.assert_not_called()
        self.assertNotIn("teleport", value)


class SessionRequestTests(unittest.TestCase):
    def test_authenticated_paginated_session_list(self):
        pages = [{"items": [{"name": "one"}], "nextPageCursor": "next"},
                 {"items": [{"name": "two"}]}]
        calls = []

        def open_url(request, timeout):
            calls.append((request, timeout))
            return mock.MagicMock(read=mock.Mock(return_value=json.dumps(pages[len(calls) - 1]).encode()),
                                  __enter__=lambda s: s, __exit__=lambda *args: False)

        client = workspace.ApiClient("api-sentinel", "org / id")
        with mock.patch.object(urllib.request, "urlopen", side_effect=open_url):
            self.assertEqual(client.list_sessions(), [{"name": "one"}, {"name": "two"}])
        self.assertEqual(calls[0][0].get_header("X-api-key"), "api-sentinel")
        self.assertIn("/organizations/org%20%2F%20id/workspaces/-/sessions", calls[0][0].full_url)
        self.assertEqual(calls[0][1], workspace.HTTP_TIMEOUT)
        self.assertIn("page.cursor=next", calls[1][0].full_url)


class PrerequisiteTests(unittest.TestCase):
    def run_check(self, system="Darwin", rsync="/usr/bin/rsync", output="kimchi 0.1.52", code=0):
        result = mock.Mock(returncode=code, stdout=output, stderr="")
        with mock.patch.object(helper.platform, "system", return_value=system), \
                mock.patch.object(helper.shutil, "which", return_value=rsync), \
                mock.patch.object(helper.subprocess, "run", return_value=result), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            return helper.check(), errors.getvalue()

    def test_supported_versions_and_actionable_failures(self):
        self.assertEqual(self.run_check()[0], 0)
        self.assertEqual(self.run_check(system="Linux")[0], 0)
        for kwargs in ({"system": "Windows"}, {"rsync": None}, {"output": "kimchi 0.1.51"},
                       {"output": "not a version"}, {"code": 1}):
            code, error = self.run_check(**kwargs)
            self.assertNotEqual(code, 0)
            self.assertTrue(error.strip())

    def test_poll_invokes_job_not_tui(self):
        with mock.patch.object(helper.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(helper.main(["poll", "015-test"]), 0)
        self.assertEqual(run.call_args.args[0][1:], ["teleport", "015-test", "poll"])


if __name__ == "__main__":
    unittest.main()
