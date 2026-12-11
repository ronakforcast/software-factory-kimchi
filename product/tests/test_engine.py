import json
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from product import db, kimchi
from product.engine import Engine
from product.server import create_server


SNAKE_USAGE = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 1,
               "cache_read_input_tokens": 2, "cost": {"total": 0.25}}
LEGACY_USAGE = {"input": 3, "output": 4, "cacheRead": 5, "cacheWrite": 6, "cost": {"total": 0.125}}
TRANSCRIPTS = [
    {"type": "assistant", "message": {"role": "assistant", "usage": SNAKE_USAGE}},
    {"type": "message", "message": {"role": "assistant", "usage": LEGACY_USAGE}},
]
OUTPUT_LINE = re.compile(r"Write this stage's output to: (.+)")
FACTORY_AGENTS = ("intake", "spec-writer", "builder", "reviewer-code")


def write_transcript(path, lines):
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def make_repo(path, *, agents=(), route="ok", checks=False):
    """Create a throwaway git repo with the fixtures a workflow stage needs."""
    path.mkdir(parents=True, exist_ok=True)

    def git(*args):
        result = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} in {path} failed "
                               f"(out={result.stdout!r}, err={result.stderr!r})")

    git("init", "-q")
    git("config", "user.email", "engine@example.test")
    git("config", "user.name", "Engine Tests")
    git("config", "commit.gpgsign", "false")
    for agent in agents:
        contract = path / ".kimchi" / "agents" / f"{agent}.md"
        contract.parent.mkdir(parents=True, exist_ok=True)
        contract.write_text(f"# {agent} contract\n", encoding="utf-8")
    script = path / "factory" / "bin" / "route"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/bin/sh\necho auto\n" if route == "ok" else "#!/bin/sh\necho nope >&2\nexit 1\n",
                      encoding="utf-8")
    script.chmod(0o755)
    if checks:
        checks_script = path / "factory" / "checks.sh"
        checks_script.write_text("#!/bin/sh\necho 'checks pass'\n", encoding="utf-8")
        checks_script.chmod(0o755)
    (path / "README.md").write_text("fixture repo\n", encoding="utf-8")
    git("add", ".")
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=path).returncode != 0
    if staged:
        git("commit", "-qm", "init")
    return path


def wait_for(predicate, *, timeout=10.0, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {message}")


class EngineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "product.db"
        # The engine resolves runs_root, so compare against the resolved path.
        self.runs_root = (self.root / "runs").resolve()
        db.initialize(self.db_path)
        # No test may ever launch the real Kimchi CLI; each one stubs what it needs.
        guard = patch("product.kimchi.run_agent",
                      side_effect=AssertionError("test must stub kimchi.run_agent"))
        guard.start()
        self.addCleanup(guard.stop)

    def make_repo(self, **kwargs):
        # db.create_project resolves repo_path, so keep the fixture path resolved too.
        self.repo = make_repo(self.root / "repo", **kwargs).resolve()
        return self.repo

    def make_run(self, definition=None, *, repo=None):
        """Create project, request and queued run; None uses the seeded Factory workflow."""
        if repo is None:
            repo = getattr(self, "repo", None)
        if repo is None:
            repo = self.make_repo()
        with db.connect(self.db_path, write=True) as conn:
            project = db.create_project(conn, {"name": "Demo", "repo_path": str(repo)})
            workflow_id = None
            if definition is not None:
                workflow = db.create_workflow(conn, project["id"], {"name": "Custom", "definition": definition})
                workflow_id = workflow["id"]
            request = db.create_request(conn, project["id"], {
                "title": "Native run", "body": "Build the engine", "acceptance": "All tests pass",
                **({"workflow_id": workflow_id} if workflow_id is not None else {}),
            })
            return db.create_run(conn, request["id"], {})["id"]

    def agent_stub(self, *, exit_code=0, stderr="", transcripts=()):
        """Replace kimchi.run_agent: record calls, write the stage output and session fixtures."""
        calls = []

        def run_agent(task, **kwargs):
            calls.append({"task": task, **kwargs})
            if exit_code == 0:
                output = Path(OUTPUT_LINE.search(task).group(1))
                output.write_text(f"# {output.stem} complete\n", encoding="utf-8")
                if transcripts:
                    write_transcript(kwargs["sessions_dir"] / f"session-{len(calls)}.jsonl", transcripts)
            return kimchi.ProcessResult(args=["kimchi", "-p", task], returncode=exit_code,
                                        stdout="", stderr=stderr)

        run_agent.calls = calls
        return run_agent

    def run_row(self, run_id):
        with db.connect(self.db_path) as conn:
            return db.get_run(conn, run_id)

    def approval(self, run_id):
        with db.connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM approvals WHERE run_id = ? ORDER BY id LIMIT 1",
                               (run_id,)).fetchone()
            return dict(row) if row else None

    def event_messages(self, run_id):
        with db.connect(self.db_path) as conn:
            return [row["message"] for row in
                    conn.execute("SELECT message FROM events WHERE run_id = ? ORDER BY id", (run_id,))]

    def artifacts(self, run_id):
        with db.connect(self.db_path) as conn:
            rows = conn.execute("SELECT * FROM artifacts WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
            return {row["name"]: dict(row) for row in rows}

    def decide(self, run_id, status, **fields):
        with db.connect(self.db_path, write=True) as conn:
            return db.decide_approval(conn, run_id, fields, status=status)

    # -- the full pipeline ---------------------------------------------------

    def test_queued_run_passes_agent_deterministic_and_human_stages(self):
        self.make_repo(agents=FACTORY_AGENTS, checks=True)
        run_id = self.make_run()
        stub = self.agent_stub(transcripts=TRANSCRIPTS)
        patcher = patch("product.kimchi.run_agent", stub)
        patcher.start()
        self.addCleanup(patcher.stop)
        engine = Engine(self.db_path, runs_root=self.runs_root, watch_interval=0.05)
        engine.start()
        self.addCleanup(engine.stop)

        wait_for(lambda: self.approval(run_id) is not None, message="the pending approval")
        self.assertEqual(self.run_row(run_id)["status"], "waiting")
        self.decide(run_id, "approved", decided_by="tester", note="ship it")
        wait_for(lambda: self.run_row(run_id)["status"] in ("passed", "failed"),
                 message="a terminal run status")

        run = self.run_row(run_id)
        self.assertEqual(run["status"], "passed")
        self.assertEqual(run["stage"], "approve")
        self.assertIsNotNone(run["started_at"])
        self.assertIsNotNone(run["ended_at"])
        self.assertEqual(run["branch"], f"kimchi-factory/{run_id}")
        self.assertEqual(run["worktree"], str(self.runs_root / str(run_id) / "worktree"))
        self.assertEqual(run["tokens_total"], 4 * 36)
        self.assertEqual(run["cost_usd"], 4 * 0.375)

        for name in ("sessions", "artifacts", "worktree"):
            self.assertTrue((self.runs_root / str(run_id) / name).is_dir(), name)

        stored = self.artifacts(run_id)
        self.assertEqual(set(stored), {"intake.md", "spec.md", "build.md", "review.md", "gate.log"})
        for stage in ("intake", "spec", "build", "review"):
            artifact = stored[f"{stage}.md"]
            self.assertEqual(artifact["stage"], stage)
            self.assertEqual(artifact["path"], str(self.runs_root / str(run_id) / "artifacts" / f"{stage}.md"))
            self.assertEqual(artifact["content"], f"# {stage} complete\n")
        self.assertEqual(stored["gate.log"]["stage"], "gate")
        self.assertIn("checks pass", stored["gate.log"]["content"])

        messages = self.event_messages(run_id)
        for expected in ("Run started", "Run passed", "Approval requested for stage 'approve'",
                         "Approval for stage 'approve' approved"):
            self.assertIn(expected, messages)
        for stage in ("intake", "spec", "build", "gate", "review", "approve"):
            self.assertIn(f"Stage '{stage}' started", messages)
            self.assertIn(f"Stage '{stage}' completed", messages)

        artifacts_dir = self.runs_root / str(run_id) / "artifacts"
        intake, spec, build, review = stub.calls
        for expected in ("# Task: Native run", "Build the engine", "All tests pass", str(artifacts_dir)):
            self.assertIn(expected, intake["task"])
        self.assertIn("# intake complete", spec["task"])
        self.assertEqual(build["model"], "auto")
        self.assertEqual(build["contract_path"], self.repo / ".kimchi" / "agents" / "builder.md")
        self.assertEqual(build["worktree"], Path(run["worktree"]))
        self.assertEqual(build["sessions_dir"], self.runs_root / str(run_id) / "sessions")
        self.assertIn("# build complete", review["task"])

    def test_deterministic_failure_captures_output_and_fails_the_run(self):
        self.make_repo()
        definition = {"stages": [{"id": "gate", "name": "Gate", "type": "deterministic",
                                  "command": "python3 -c \"import sys; print('boom', file=sys.stderr); sys.exit(3)\""}]}
        run_id = self.make_run(definition)
        engine = Engine(self.db_path, runs_root=self.runs_root)

        self.assertEqual(engine.execute_run(run_id), "failed")
        run = self.run_row(run_id)
        self.assertEqual(run["status"], "failed")
        self.assertIsNotNone(run["ended_at"])
        self.assertIn("gate", run["error"])
        self.assertIn("3", run["error"])
        self.assertEqual(run["stage"], "gate")
        artifact = self.artifacts(run_id)["gate.log"]
        self.assertIn("boom", artifact["content"])
        messages = self.event_messages(run_id)
        self.assertIn("Stage 'gate' failed: Deterministic stage 'gate' failed with exit code 3", messages)
        self.assertIn("Run failed: Deterministic stage 'gate' failed with exit code 3", messages)

    def test_rejected_approval_fails_the_run_with_the_note(self):
        self.make_repo()
        run_id = self.make_run({"stages": [{"id": "signoff", "name": "Signoff", "type": "human"}]})
        engine = Engine(self.db_path, runs_root=self.runs_root)
        worker = threading.Thread(target=engine.execute_run, args=(run_id,))
        worker.start()
        wait_for(lambda: self.approval(run_id) is not None, message="the pending approval")

        self.decide(run_id, "rejected", decided_by="tester", note="not good")
        worker.join(timeout=30)
        self.assertFalse(worker.is_alive())

        run = self.run_row(run_id)
        self.assertEqual(run["status"], "failed")
        self.assertIn("not good", run["error"])
        approval = self.approval(run_id)
        self.assertEqual(approval["status"], "rejected")
        messages = self.event_messages(run_id)
        self.assertIn("Approval for stage 'signoff' rejected", messages)
        self.assertIn("Run failed: Approval for stage 'signoff' rejected: not good", messages)

    def test_agent_failure_fails_the_run_and_the_engine_keeps_working(self):
        self.make_repo(agents=("builder",))
        definition = {"stages": [{"id": "build", "name": "Build", "type": "agent", "agent": "builder"}]}
        run_id = self.make_run(definition)
        engine = Engine(self.db_path, runs_root=self.runs_root)

        with patch("product.kimchi.run_agent", self.agent_stub(exit_code=1, stderr="agent kaboom")):
            self.assertEqual(engine.execute_run(run_id), "failed")
        run = self.run_row(run_id)
        self.assertEqual(run["status"], "failed")
        self.assertIn("Agent stage 'build' failed with exit code 1", run["error"])
        self.assertIn("agent kaboom", run["error"])
        for name in ("sessions", "artifacts", "worktree"):
            self.assertTrue((self.runs_root / str(run_id) / name).is_dir(), name)

        second = self.make_run(definition, repo=self.repo)
        with patch("product.kimchi.run_agent", self.agent_stub()):
            self.assertEqual(engine.execute_run(second), "passed")
        self.assertEqual(self.run_row(second)["status"], "passed")

    # -- cancellation --------------------------------------------------------

    def test_cancellation_terminates_the_active_subprocess(self):
        self.make_repo(agents=("builder",))
        definition = {"stages": [{"id": "build", "name": "Build", "type": "agent", "agent": "builder"}]}
        run_id = self.make_run(definition)
        spawned = []
        spawned_event = threading.Event()

        class Hanging:
            """Fake Popen: hangs under the engine's timed poll loop until terminated."""

            def __init__(self, args, **kwargs):
                self.args = args
                self.returncode = None
                self.terminated = False
                self.killed = False
                spawned.append(self)
                spawned_event.set()

            def poll(self):
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode

            def __enter__(self):
                return self

            def __exit__(self, *exception):
                if self.returncode is None:
                    self.returncode = 0
                return False

            def communicate(self, input=None, timeout=None):
                # subprocess.run (worktree creation) polls without a timeout and
                # must pass straight through; only run_process passes one.
                if timeout is not None and not self.terminated:
                    raise subprocess.TimeoutExpired(self.args, timeout)
                return "", ""

            def terminate(self):
                self.terminated = True
                self.returncode = -15

            def kill(self):
                self.killed = True
                self.returncode = -9

        engine = Engine(self.db_path, runs_root=self.runs_root, watch_interval=0.05, check_interval=0.05)

        def hanging_run_agent(task, *, model, sessions_dir, contract_path, worktree,
                              cancelled=None, poll_interval=None):
            argv = kimchi.agent_command(task, model=model, sessions_dir=sessions_dir,
                                        contract_path=contract_path)
            return kimchi.run_process(argv, cwd=worktree, cancelled=cancelled,
                                      poll_interval=poll_interval or 0.05)

        with patch("product.kimchi.subprocess.Popen", Hanging), \
                patch("product.kimchi.resolve_model", return_value="auto"), \
                patch("product.kimchi.run_agent", hanging_run_agent):
            engine.start()
            self.addCleanup(engine.stop)
            self.assertTrue(spawned_event.wait(10), "the mocked subprocess never spawned")
            with db.connect(self.db_path, write=True) as conn:
                db.cancel_run(conn, run_id)
            # spawned[0] is the worktree git call; the agent's subprocess is last.
            wait_for(lambda: spawned and spawned[-1].terminated, message="subprocess termination")

        process = spawned[-1]
        self.assertTrue(process.terminated)
        self.assertFalse(process.killed)
        run = self.run_row(run_id)
        self.assertEqual(run["status"], "cancelled")
        self.assertIsNotNone(run["ended_at"])
        self.assertIn("Run cancelled", self.event_messages(run_id))
        time.sleep(0.3)
        self.assertEqual(self.run_row(run_id)["status"], "cancelled")

    def test_cancelled_queued_run_is_never_executed(self):
        self.make_repo(agents=("builder",))
        run_id = self.make_run({"stages": [{"id": "build", "name": "Build", "type": "agent", "agent": "builder"}]})
        with db.connect(self.db_path, write=True) as conn:
            db.cancel_run(conn, run_id)
        engine = Engine(self.db_path, runs_root=self.runs_root, watch_interval=0.05)
        engine.start()
        self.addCleanup(engine.stop)
        time.sleep(0.3)
        self.assertEqual(self.run_row(run_id)["status"], "cancelled")
        self.assertFalse((self.runs_root / str(run_id)).exists())

    # -- preparation failures ------------------------------------------------

    def test_worktree_failure_fails_the_run(self):
        plain = self.root / "plain"
        plain.mkdir()
        run_id = self.make_run({"stages": [{"id": "gate", "name": "Gate", "type": "deterministic",
                                            "command": "true"}]}, repo=plain)
        engine = Engine(self.db_path, runs_root=self.runs_root)

        self.assertEqual(engine.execute_run(run_id), "failed")
        run = self.run_row(run_id)
        self.assertEqual(run["status"], "failed")
        self.assertIn("worktree", run["error"])
        self.assertIsNone(run["branch"])
        self.assertTrue((self.runs_root / str(run_id) / "artifacts").is_dir())

    def test_missing_agent_contract_fails_the_run(self):
        self.make_repo()
        run_id = self.make_run({"stages": [{"id": "build", "name": "Build", "type": "agent", "agent": "builder"}]})
        engine = Engine(self.db_path, runs_root=self.runs_root)

        self.assertEqual(engine.execute_run(run_id), "failed")
        run = self.run_row(run_id)
        self.assertEqual(run["status"], "failed")
        self.assertIn("Agent contract not found", run["error"])

    def test_model_resolution_failure_fails_the_run(self):
        self.make_repo(agents=("builder",), route="broken")
        run_id = self.make_run({"stages": [{"id": "build", "name": "Build", "type": "agent", "agent": "builder"}]})
        engine = Engine(self.db_path, runs_root=self.runs_root)

        self.assertEqual(engine.execute_run(run_id), "failed")
        run = self.run_row(run_id)
        self.assertEqual(run["status"], "failed")
        self.assertIn("model", run["error"])

    # -- containment and wiring ----------------------------------------------

    def test_worker_crash_fails_only_its_own_run(self):
        self.make_repo(agents=("builder",))
        definition = {"stages": [{"id": "build", "name": "Build", "type": "agent", "agent": "builder"}]}
        run_id = self.make_run(definition)
        engine = Engine(self.db_path, runs_root=self.runs_root, watch_interval=0.05)

        with patch("product.kimchi.build_task", side_effect=RuntimeError("stub exploded")):
            engine.start()
            self.addCleanup(engine.stop)
            wait_for(lambda: self.run_row(run_id)["status"] == "failed",
                     message="the crashed run being marked failed")

        run = self.run_row(run_id)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["error"], "Engine error while running the workflow")
        self.assertIn("Run failed: Engine error while running the workflow", self.event_messages(run_id))

        second = self.make_run(definition, repo=self.repo)
        with patch("product.kimchi.run_agent", self.agent_stub()):
            self.assertEqual(engine.execute_run(second), "passed")

    def test_server_starts_the_engine_and_stops_it_on_close(self):
        self.make_repo()
        server = create_server(port=0, db_path=self.db_path)
        try:
            engine = server.start_engine(runs_root=self.root / "server-runs")
            self.assertIsNotNone(engine._watcher)
            run_id = self.make_run({"stages": [{"id": "gate", "name": "Gate", "type": "deterministic",
                                                "command": "true"}]})
            wait_for(lambda: self.run_row(run_id)["status"] == "passed", message="the server-run execution")
        finally:
            server.server_close()
        self.assertIsNone(server.engine._watcher)
