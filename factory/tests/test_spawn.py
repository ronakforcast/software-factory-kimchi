import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "spawn"
sys.path.insert(0, str(MODULE_PATH.parent))
LOADER = importlib.machinery.SourceFileLoader("factory_spawn", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
spawn = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(spawn)

OS_START = "Thu Dec 11 10:00:00 2026"
_PID = iter(range(4000, 100000))


class FakeChild:
    """A finished Kimchi child: the Popen seam spawn records and waits on."""

    def __init__(self, returncode=0, stdout=None, pid=None):
        self.returncode = returncode
        self.stdout = stdout
        self.pid = pid if pid is not None else next(_PID)

    def communicate(self):
        return self.stdout, ""

    def wait(self):
        return self.returncode


class SpawnTest(unittest.TestCase):
    def make_repo(self, root, job_id="001-test", agent="intake"):
        repo = Path(root)
        (repo / ".kimchi" / "agents").mkdir(parents=True)
        (repo / ".kimchi" / "agents" / f"{agent}.md").write_text(f"{agent} contract\n")
        job_dir = repo / "factory" / "jobs" / job_id
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(json.dumps(
            {"id": job_id, "worktree": str(repo), "stage": "build", "round": 1}))
        return repo

    def fake_launch(self, child=None, popen_error=None):
        """Patch the Kimchi Popen and every other subprocess; return the calls."""
        calls = {"popen": [], "run": []}

        def fake_popen(command, **kwargs):
            calls["popen"].append((command, kwargs))
            if popen_error is not None:
                raise popen_error
            return child if child is not None else FakeChild()

        def fake_run(command, **kwargs):
            calls["run"].append((command, kwargs))
            # process_start_time and the post-exit sync both land here.
            return mock.Mock(returncode=0, stdout="")

        popen_patcher = mock.patch.object(spawn.subprocess, "Popen", side_effect=fake_popen)
        run_patcher = mock.patch.object(spawn.subprocess, "run", side_effect=fake_run)
        popen_patcher.start()
        run_patcher.start()
        self.addCleanup(popen_patcher.stop)
        self.addCleanup(run_patcher.stop)
        return calls

    def launch(self, repo, task="hello", agent="intake", job_id="001-test", child=None):
        with mock.patch.object(spawn, "route_model", return_value="kimchi-dev/kimi-k2.6"):
            rc = spawn.main([agent, job_id], repo=repo, task=task)
        return rc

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

    def test_investigator_launches_read_only_in_plan_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp, agent="investigator")
            command, _ = spawn.build_command(
                "investigator", "001-test", "m", "look around", repo, repo
            )
            self.assertIn("--plan", command)
            self.assertIn("--no-approve", command)
            self.assertNotIn("--approve", command)
            denied = command[command.index("--deny-tool") + 1]
            for tool in ("web_fetch", "web_search", "curl", "wget"):
                self.assertIn(tool, denied)

    def test_extract_report_starts_at_the_outcome_line(self):
        text = ("[memory] no digest for this session\n"
                "OUTCOME: CONTINUE\n\n## Summary\n- checked\n")
        self.assertEqual(spawn.extract_report(text),
                         "OUTCOME: CONTINUE\n\n## Summary\n- checked\n")

    def test_extract_report_unwraps_a_fenced_reply(self):
        text = "Here is the report:\n```markdown\nOUTCOME: NEEDS-INFO\n\n## Questions\n1. Q\n```\n"
        self.assertEqual(spawn.extract_report(text),
                         "OUTCOME: NEEDS-INFO\n\n## Questions\n1. Q\n")

    def test_extract_report_returns_none_without_an_outcome_line(self):
        self.assertIsNone(spawn.extract_report("I could not finish the check.\n"))

    def test_investigator_reply_is_written_to_the_report(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp, agent="investigator")
            job_dir = repo / "factory" / "jobs" / "001-test"
            reply = ("OUTCOME: CONTINUE\n\n## Summary\n- checked\n\n"
                     "## Draft acceptance criteria\n1. The stage appears.\n")
            self.fake_launch(FakeChild(returncode=0, stdout=reply))
            rc = self.launch(repo, agent="investigator")

            self.assertEqual(rc, 0)
            report = job_dir / "investigation.md"
            self.assertTrue(report.exists())
            self.assertEqual(report.read_text(), reply)

    def test_investigator_launch_captures_stdout_instead_of_inheriting_it(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp, agent="investigator")
            calls = self.fake_launch(FakeChild(stdout="OUTCOME: CONTINUE\n"))
            self.launch(repo, agent="investigator")

            self.assertEqual(calls["popen"][0][1]["stdout"], spawn.subprocess.PIPE)
            self.assertEqual(calls["popen"][0][1]["text"], True)

    def test_ordinary_agents_keep_their_stdout_on_the_terminal(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp, agent="intake")
            calls = self.fake_launch()
            self.launch(repo)

            self.assertNotIn("stdout", calls["popen"][0][1])

    def test_a_failed_investigator_run_writes_no_report(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp, agent="investigator")
            job_dir = repo / "factory" / "jobs" / "001-test"
            self.fake_launch(FakeChild(returncode=3, stdout="OUTCOME: CONTINUE\n"))
            rc = self.launch(repo, agent="investigator")

            self.assertEqual(rc, 3)
            self.assertFalse((job_dir / "investigation.md").exists())

    def test_a_stale_report_is_archived_before_a_new_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp, agent="investigator")
            job_dir = repo / "factory" / "jobs" / "001-test"
            (job_dir / "investigation.md").write_text("OUTCOME: CONTINUE\nold\n")
            self.fake_launch(FakeChild(stdout="OUTCOME: CONTINUE\nnew\n"))
            self.launch(repo, agent="investigator")

            self.assertFalse((job_dir / "investigation.md").read_text().endswith("old\n"))
            self.assertTrue((job_dir / "investigation-1.md").exists())
            self.assertIn("old", (job_dir / "investigation-1.md").read_text())

    def test_a_reply_without_an_outcome_line_is_still_written(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp, agent="investigator")
            job_dir = repo / "factory" / "jobs" / "001-test"
            self.fake_launch(FakeChild(stdout="I could not finish the check.\n"))
            self.launch(repo, agent="investigator")

            written = (job_dir / "investigation.md").read_text()
            self.assertIn("could not finish", written)
            self.assertFalse(written.startswith("OUTCOME:"))

    def test_main_sets_plan_permissions_for_investigator_only(self):
        for agent, expected in (("investigator", "plan"), ("intake", "auto")):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as temp:
                repo = self.make_repo(temp, agent=agent)
                calls = self.fake_launch()
                self.launch(repo, agent=agent)
                self.assertEqual(calls["popen"][0][1]["env"]["KIMCHI_PERMISSIONS"], expected)
                command = calls["popen"][0][0]
                self.assertEqual("--approve" in command, expected == "auto")
                self.assertEqual("--plan" in command, expected == "plan")

    def write_policy(self, repo, policy=None, raw=None):
        path = repo / "factory" / "mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw if raw is not None else json.dumps(policy))
        return path

    def write_config(self, repo, relative="mcp-servers.json", content=None):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if content is not None else '{"mcpServers": {}}')
        return path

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
            calls = self.fake_launch()
            rc = self.launch(repo)

            self.assertEqual(rc, 0)
            self.assertEqual(calls["popen"][0][0][:3], ["kimchi", "-p", "hello"])
            self.assertEqual(calls["popen"][0][1]["env"]["KIMCHI_PERMISSIONS"], "auto")
            self.assertEqual(calls["popen"][0][1]["cwd"], repo.resolve())
            sync_calls = [c for c in calls["run"] if c[0][-2:] == ["sync", "001-test"]]
            self.assertEqual(len(sync_calls), 1, "the job is synced after the session exits")

    def test_main_falls_back_to_repo_when_worktree_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            job_dir = repo / "factory" / "jobs" / "001-test"
            (job_dir / "job.json").write_text(json.dumps(
                {"id": "001-test", "worktree": str(repo / "missing")}))
            calls = self.fake_launch()
            self.launch(repo)
            self.assertEqual(calls["popen"][0][1]["cwd"], repo.resolve())

    def test_main_propagates_kimchi_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            self.fake_launch(FakeChild(returncode=3))
            self.assertEqual(self.launch(repo), 3)

    def test_enabled_policy_adds_one_resolved_mcp_config(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            config = self.write_config(repo, "config/mcp.json")
            self.write_policy(repo, {"enabled": True, "config_path": "config/mcp.json"})
            command, _ = spawn.build_command(
                "intake", "001-test", "m", "do the work", repo, repo
            )
            self.assertEqual(command.count("--mcp-config"), 1)
            self.assertEqual(command[command.index("--mcp-config") + 1],
                             str(config.resolve()))

    def test_missing_or_disabled_policy_omits_flag_even_with_bad_target(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            self.write_policy(repo, {"enabled": False, "config_path": "missing.json"})
            calls = self.fake_launch()
            rc = self.launch(repo)
            self.assertEqual(rc, 0)
            self.assertNotIn("--mcp-config", calls["popen"][0][0])

    def test_enabled_launch_inherits_environment_without_leaking_config(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            marker = "credential-value-9d2f"
            placeholder = "${MCP_CREDENTIAL_MARKER}"
            self.write_config(repo, content=json.dumps({
                "mcpServers": {"jira": {"headers": {
                    "Authorization": f"Bearer {placeholder}"}}}
            }))
            self.write_policy(repo, {"enabled": True, "config_path": "mcp-servers.json"})
            stderr = io.StringIO()
            calls = self.fake_launch()
            with mock.patch.dict(os.environ, {"MCP_CREDENTIAL_MARKER": marker}), \
                 contextlib.redirect_stderr(stderr):
                rc = self.launch(repo)
            self.assertEqual(rc, 0)
            command, kwargs = calls["popen"][0]
            self.assertEqual(command.count("--mcp-config"), 1)
            self.assertEqual(kwargs["env"]["MCP_CREDENTIAL_MARKER"], marker)
            self.assertNotIn(marker, (repo / "factory/jobs/001-test/job.json").read_text())
            self.assertNotIn(marker, stderr.getvalue())
            self.assertNotIn(placeholder, stderr.getvalue())

    def test_invalid_enabled_policies_fail_before_kimchi(self):
        cases = [
            ("missing config_path", {"enabled": True}, None),
            ("non-string config_path", {"enabled": True, "config_path": 7}, None),
            ("empty config_path", {"enabled": True, "config_path": "  "}, None),
            ("missing target", {"enabled": True, "config_path": "absent.json"}, None),
            ("directory target", {"enabled": True, "config_path": "config-dir"}, "dir"),
            ("malformed target", {"enabled": True, "config_path": "bad.json"}, "bad"),
        ]
        for label, policy, target in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                repo = self.make_repo(temp)
                if target == "dir":
                    (repo / "config-dir").mkdir()
                elif target == "bad":
                    self.write_config(repo, "bad.json",
                                      '{"token": "credential-value-9d2f", broken}')
                self.write_policy(repo, policy)
                stderr = io.StringIO()
                calls = self.fake_launch()
                with contextlib.redirect_stderr(stderr):
                    rc = self.launch(repo)
                self.assertEqual(rc, 2)
                self.assertEqual(calls["popen"], [])
                self.assertNotIn("credential-value-9d2f", stderr.getvalue())
                self.assertNotIn("mcpServers", stderr.getvalue())

    def test_unreadable_target_fails_before_kimchi(self):
        if os.geteuid() == 0:
            self.skipTest("root can read mode-000 files")
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            config = self.write_config(repo)
            config.chmod(0)
            try:
                self.write_policy(repo, {"enabled": True, "config_path": "mcp-servers.json"})
                rc, calls = self.launch(repo), self.fake_launch()
            finally:
                config.chmod(0o600)
            self.assertEqual(rc, 2)
            self.assertEqual(calls["popen"], [])

    # ---- Launch metadata (acceptance criterion 5) ----------------------------

    def test_launch_records_agent_pid_and_start_time(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            job_dir = repo / "factory" / "jobs" / "001-test"
            child = FakeChild(pid=4242)
            calls = self.fake_launch(child)
            with mock.patch.object(spawn, "process_start_time", return_value=OS_START):
                rc = self.launch(repo)

            self.assertEqual(rc, 0)
            records = list((job_dir / "runtime").glob("*.json"))
            self.assertEqual(len(records), 1)
            record = json.loads(records[0].read_text())
            self.assertEqual(record["agent"], "intake")
            self.assertEqual(record["pid"], 4242)
            self.assertEqual(record["stage"], "build")
            self.assertEqual(record["round"], 1)
            self.assertEqual(record["process_start"], OS_START)
            self.assertRegex(record["started_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertIsInstance(record["started_epoch"], float)
            self.assertLessEqual(record["started_epoch"], time.time())
            self.assertNotIn("command", record)
            self.assertNotIn("env", record)

    def test_concurrent_reviewer_launches_get_distinct_records(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp, agent="reviewer-code")
            job_dir = repo / "factory" / "jobs" / "001-test"
            (job_dir / "job.json").write_text(json.dumps(
                {"id": "001-test", "worktree": str(repo), "stage": "review", "round": 2}))
            lock = threading.Lock()
            started = []
            both_started = threading.Event()

            class BlockingChild(FakeChild):
                def wait(self):
                    with lock:
                        started.append(self.pid)
                        if len(started) == 2:
                            both_started.set()
                    # Not a TestCase: assert on the outer test, not in the child.
                    both_started.wait(10)
                    return self.returncode

            children = iter([BlockingChild(pid=111), BlockingChild(pid=222)])

            def fake_popen(command, **kwargs):
                return next(children)

            def fake_run(command, **kwargs):
                return mock.Mock(returncode=0, stdout="")

            with mock.patch.object(spawn.subprocess, "Popen", side_effect=fake_popen), \
                 mock.patch.object(spawn.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(spawn, "route_model", return_value="m"), \
                 mock.patch.object(spawn, "process_start_time", return_value=OS_START):
                threads = [threading.Thread(
                    target=spawn.main,
                    args=(["reviewer-code", "001-test"],),
                    kwargs={"repo": repo, "task": "secret prompt words"}) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)
                self.assertEqual(len(started), 2, "both launches must start before either exits")
                self.assertTrue(both_started.is_set(), "both launches must run concurrently")

            records = sorted((job_dir / "runtime").glob("*.json"))
            self.assertEqual(len(records), 2)
            payloads = [json.loads(path.read_text()) for path in records]
            self.assertEqual({p["pid"] for p in payloads}, {111, 222})
            self.assertEqual({p["agent"] for p in payloads}, {"reviewer-code"})
            for payload in payloads:
                self.assertEqual(payload["stage"], "review")
                self.assertEqual(payload["round"], 2)
                self.assertNotIn("secret prompt", json.dumps(payload))
                self.assertNotIn("KIMCHI", json.dumps(payload))

    def test_a_failed_child_launch_leaves_no_record(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = self.make_repo(temp)
            job_dir = repo / "factory" / "jobs" / "001-test"
            calls = self.fake_launch(popen_error=OSError("kimchi missing"))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = self.launch(repo)

            self.assertEqual(rc, 2)
            runtime = job_dir / "runtime"
            self.assertFalse(runtime.exists() and any(runtime.glob("*.json")))
            # The post-exit sync still runs, like any other launch outcome.
            self.assertTrue(any(c[0][-2:] == ["sync", "001-test"] for c in calls["run"]))

    def test_process_start_time_uses_ps(self):
        with mock.patch.object(spawn.subprocess, "run",
                               return_value=mock.Mock(returncode=0,
                                                      stdout=f"{OS_START}\n")) as run:
            self.assertEqual(spawn.process_start_time(4242), OS_START)
            self.assertEqual(run.call_args[0][0], ["ps", "-p", "4242", "-o", "lstart="])
        with mock.patch.object(spawn.subprocess, "run",
                               return_value=mock.Mock(returncode=1, stdout="")):
            self.assertIsNone(spawn.process_start_time(4242))
        with mock.patch.object(spawn.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="")):
            self.assertIsNone(spawn.process_start_time(4242))


if __name__ == "__main__":
    unittest.main()
