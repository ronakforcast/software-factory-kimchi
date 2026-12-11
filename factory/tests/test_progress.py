import fcntl
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "job"
LOADER = importlib.machinery.SourceFileLoader("factory_job", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_module = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_module)


def assistant(tool=None, name=None, tool_input=None):
    content = [] if tool is None else [{
        "type": "tool_use", "name": tool, "input": tool_input or {},
    }]
    return {"type": "assistant", "message": {"content": content}}


class ProgressTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.job_id = "008-progress"
        self.sessions = self.jobs / self.job_id / "sessions"
        self.sessions.mkdir(parents=True)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.job = {
            "id": self.job_id,
            "issue": 8,
            "worktree": str(self.worktree),
            "stage": "build",
            "round": 1,
            "gate": None,
        }
        self.jobs_patch = mock.patch.object(job_module, "JOBS", self.jobs)
        self.jobs_patch.start()

    def tearDown(self):
        self.jobs_patch.stop()
        self.temp.cleanup()

    def write_transcript(self, relative, entries, trailing="", mtime=None):
        path = self.sessions / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(entry) + "\n" for entry in entries)
        path.write_text(text + trailing)
        if mtime is not None:
            os.utime(path, ns=(mtime, mtime))
        return path

    def test_edit_and_write_select_current_file(self):
        for tool in ("edit", "write"):
            with self.subTest(tool=tool):
                self.write_transcript(f"{tool}.jsonl", [assistant(tool, tool_input={
                    "path": str(self.worktree / "factory/bin/job"),
                })])
                progress = job_module.derive_progress(self.job)
                verb = "Editing" if tool == "edit" else "Writing"
                self.assertEqual(progress["activity"], f"{verb} factory/bin/job")
                self.assertEqual(progress["current_file"], "factory/bin/job")

    def test_read_is_distinct_and_does_not_infer_an_edit(self):
        self.write_transcript("read.jsonl", [assistant("edit", tool_input={"path": "old.py"}),
                                               assistant("read", tool_input={"file_path": "new.py"})])
        progress = job_module.derive_progress(self.job)
        self.assertEqual(progress["activity"], "Reading new.py")
        self.assertNotIn("current_file", progress)

    def test_bash_is_bounded_and_has_no_file(self):
        self.write_transcript("bash.jsonl", [assistant("bash", tool_input={
            "command": "python3 -m unittest discover\n" + "x" * 400,
        })])
        progress = job_module.derive_progress(self.job)
        self.assertTrue(progress["activity"].startswith("Running python3 -m unittest discover x"))
        self.assertLessEqual(len(progress["activity"]), 200)
        self.assertLessEqual(len(progress["command"]), 200)
        self.assertNotIn("current_file", progress)

    def test_newest_file_order_not_directory_order(self):
        self.write_transcript("z-old.jsonl", [assistant("write", tool_input={"path": "old.py"})],
                              mtime=100)
        self.write_transcript("a-new.jsonl", [assistant("read", tool_input={"path": "new.py"})],
                              mtime=200)
        self.assertEqual(job_module.derive_activity(self.job)["activity"], "Reading new.py")

    def test_malformed_trailing_jsonl_is_ignored(self):
        self.write_transcript("partial.jsonl", [assistant("edit", tool_input={"path": "safe.py"})],
                              trailing="\n{\"type\":\"assistant\"")
        self.assertEqual(job_module.derive_activity(self.job)["current_file"], "safe.py")

    def test_empty_sessions_have_no_fabricated_activity(self):
        progress = job_module.derive_progress(self.job)
        self.assertIsNone(progress["activity"])
        self.assertNotIn("current_file", progress)
        self.assertNotIn("command", progress)

    def test_gate_output_prefers_summary_then_live_last_line(self):
        round_dir = self.jobs / self.job_id / "round-1"
        round_dir.mkdir()
        self.job["stage"] = "gate"
        self.assertEqual(job_module.gate_output(self.job), "Gate running; waiting for output")
        (round_dir / "checks.log").write_text("first\n\nlatest test line\n")
        self.assertEqual(job_module.gate_output(self.job), "latest test line")
        (round_dir / "checks.md").write_text("GATE: PASS\nCOMMIT: abc\n")
        self.assertEqual(job_module.gate_output(self.job), "Gate PASS")
        self.job["stage"] = "review"
        self.job["gate"] = "PASS"
        self.assertEqual(job_module.gate_output(self.job), "Gate PASS")

    def test_progress_payload_is_machine_readable_and_bounded(self):
        self.job["progress"] = {
            "activity": "Editing " + "a" * 400,
            "current_file": "dir\n" + "b" * 400,
            "command": "cmd\n" + "c" * 400,
            "test_output": "line one\nline two " + "d" * 400,
            "updated": "2026-01-02T03:04:05Z",
        }
        payload = json.loads(job_module.progress_payload(self.job))
        self.assertEqual(payload["updated"], "2026-01-02T03:04:05Z")
        for key in ("activity", "current_file", "command", "test_output"):
            self.assertLessEqual(len(payload[key]), 200)
            self.assertNotIn("\n", payload[key])

    @mock.patch.object(job_module, "gh_json")
    def test_progress_comment_is_created_once_then_patched(self, gh):
        gh.return_value = {"id": 456}
        job_module.publish_progress(self.job)
        self.job.setdefault("progress", {})["updated"] = "2026-01-02T03:04:06Z"
        job_module.publish_progress(self.job)
        self.assertEqual(gh.call_count, 2)
        self.assertEqual(self.job["progress_comment_id"], 456)
        self.assertEqual(gh.call_args_list[0].args[3], "POST")
        self.assertEqual(gh.call_args_list[1].args[3], "PATCH")
        body = gh.call_args_list[1].args[-1]
        self.assertIn("<!-- factory:progress -->", body)

    def test_every_sync_invokes_cost_and_progress_publishers(self):
        with mock.patch.object(job_module, "sync", side_effect=lambda job: job), \
                mock.patch.object(job_module, "publish_cost") as cost, \
                mock.patch.object(job_module, "publish_progress") as progress:
            job_module.sync_and_publish(self.job)
            job_module.sync_and_publish(self.job)
        self.assertEqual(cost.call_count, 2)
        self.assertEqual(progress.call_count, 2)

    def test_active_payloads_receive_a_fresh_utc_heartbeat(self):
        with mock.patch.object(job_module, "now", side_effect=[
                "2026-01-02T03:04:05Z", "2026-01-02T03:04:35Z"]):
            first = job_module.progress_payload({**self.job, "progress": job_module.derive_progress(self.job)})
            second = job_module.progress_payload({**self.job, "progress": job_module.derive_progress(self.job)})
        self.assertNotEqual(json.loads(first)["updated"], json.loads(second)["updated"])
        self.assertTrue(json.loads(second)["updated"].endswith("Z"))

    @mock.patch.object(job_module, "gh_json", side_effect=job_module.Refused("offline"))
    def test_real_publication_failure_does_not_prevent_local_save(self, _gh):
        with mock.patch.object(job_module, "sync", side_effect=lambda job: {
                **job, "cost_usd": 3.25, "progress": {"activity": "Reading x", "updated": "now"}}):
            job_module.sync_and_publish(self.job)
        saved = json.loads((self.jobs / self.job_id / "job.json").read_text())
        self.assertEqual(saved["cost_usd"], 3.25)
        self.assertEqual(saved["progress"]["activity"], "Reading x")


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.jobs = Path(self.temp.name) / "jobs"
        self.job_dir = self.jobs / "008-progress"
        self.job_dir.mkdir(parents=True)
        self.patch = mock.patch.object(job_module, "JOBS", self.jobs)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    def set_stage(self, stage):
        (self.job_dir / "job.json").write_text(json.dumps({"id": "008-progress", "stage": stage}))

    def result(self):
        return mock.Mock(returncode=0, stdout="", stderr="")

    def test_active_watch_syncs_immediately_then_schedules_thirty_seconds(self):
        self.set_stage("build")
        events = []

        def runner(*args, **kwargs):
            events.append("sync")
            return self.result()

        def sleeper(seconds):
            events.append(seconds)
            self.set_stage("needs-human")

        job_module.cmd_watch("008-progress", sleeper=sleeper, runner=runner)
        self.assertEqual(events, ["sync", 30])

    def test_waiting_and_terminal_jobs_exit_without_syncing(self):
        for stage in ("needs-info", "needs-human", "merged", "rejected"):
            with self.subTest(stage=stage):
                self.set_stage(stage)
                runner = mock.Mock()
                job_module.cmd_watch("008-progress", sleeper=mock.Mock(), runner=runner)
                runner.assert_not_called()

    def test_stage_changed_by_sync_exits_without_another_sleep(self):
        self.set_stage("build")
        sleeper = mock.Mock()

        def runner(*args, **kwargs):
            self.set_stage("merged")
            return self.result()

        job_module.cmd_watch("008-progress", sleeper=sleeper, runner=runner)
        sleeper.assert_not_called()

    def test_second_watch_lock_does_not_touch_transition_lock(self):
        self.set_stage("build")
        held = (self.job_dir / ".watch.lock").open("w")
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(job_module, "load") as transition_load:
                runner = mock.Mock()
                job_module.cmd_watch("008-progress", runner=runner)
                runner.assert_not_called()
                transition_load.assert_not_called()
        finally:
            held.close()


if __name__ == "__main__":
    unittest.main()
