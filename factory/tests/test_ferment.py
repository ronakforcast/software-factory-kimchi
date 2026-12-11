import importlib.machinery
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


job_module = load("factory_job_ferment", ROOT / "factory" / "bin" / "job")
ferment_module = load("factory_ferment", ROOT / "factory" / "bin" / "ferment")
UUID = "123e4567-e89b-42d3-a456-426614174000"
OTHER_UUID = "123e4567-e89b-42d3-a456-426614174001"


class ComplexityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.jobs = Path(self.temp.name) / "jobs"
        self.job_dir = self.jobs / "003-complexity"
        self.job_dir.mkdir(parents=True)
        self.patch = mock.patch.object(job_module, "JOBS", self.jobs)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    def sync(self, risk, complexity):
        lines = ["DECISION: ACCEPT", f"RISK: {risk}"]
        if complexity is not None:
            lines.append(f"COMPLEXITY: {complexity}")
        lines += ["SURFACES: security", "RESCOPED: no", ""]
        (self.job_dir / "intake.md").write_text("\n".join(lines))
        agents = {"reviewers": {"code": "risk-model", "security": "surface-model"}}
        job = {"id": "003-complexity", "round": 0, "stage": "build",
               "agents": agents, "worktree": self.temp.name}
        with mock.patch.object(job_module, "transcript_usage", return_value=(0, 0)), \
                mock.patch.object(job_module, "derive_progress", return_value={}):
            return job_module.sync(job)

    def test_complexity_is_independent_of_risk_and_routing(self):
        for risk, complexity in (("high", "low"), ("low", "high")):
            with self.subTest(risk=risk, complexity=complexity):
                job = self.sync(risk, complexity)
                self.assertEqual(job["intake"]["risk"], risk)
                self.assertEqual(job["intake"]["complexity"], complexity)
                self.assertEqual(job["agents"]["reviewers"],
                                 {"code": "risk-model", "security": "surface-model"})

    def test_only_explicit_high_complexity_selects_ferment(self):
        for complexity in ("low", "medium", None):
            with self.subTest(complexity=complexity):
                self.assertEqual(job_module.build_mode(self.sync("high", complexity)), "builder")
        self.assertEqual(job_module.build_mode(self.sync("low", "high")), "ferment")


class FermentStateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.worktree = Path(self.temp.name) / "worktree"
        self.runtime = self.worktree / ".kimchi" / "ferments"
        self.runtime.mkdir(parents=True)
        self.job = {"worktree": str(self.worktree), "intake": {"complexity": "high"},
                    "ferment": None}

    def tearDown(self):
        self.temp.cleanup()

    def write_state(self, state, ferment_id=UUID, mtime=None):
        path = self.runtime / f"{ferment_id}.json"
        path.write_text(json.dumps(state))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def fixture(self, status="running", name="Integration"):
        return {
            "id": UUID,
            "status": status,
            "activePhaseId": "phase-2",
            "grade": {"grade": "B", "rationale": "overall", "gradedAt": "2026-01-01T03:00:00Z"},
            "phases": [
                {"id": "phase-1", "index": 0, "name": "Research", "status": "complete",
                 "grade": {"grade": "A", "gradedAt": "2026-01-01T02:00:00Z"}, "steps": []},
                {"id": "phase-2", "index": 1, "name": name, "description": "Build it",
                 "status": "running",
                 "grade": {"grade": "C", "gradedAt": "2026-01-01T01:00:00Z"},
                 "steps": [
                     {"id": "step-1", "index": 0, "name": "Plan", "status": "complete",
                      "grade": {"grade": "A", "gradedAt": "2026-01-01T00:00:00Z"}},
                     {"id": "step-2", "index": 1, "description": "Implement", "status": "running",
                      "grade": {"grade": "A", "rationale": "newest", "gradedAt": "2026-01-01T04:00:00Z"}},
                 ]},
            ],
        }

    def test_snapshot_is_idempotent_and_normalizes_current_state_and_latest_grade(self):
        self.write_state(self.fixture())
        job_module.sync_ferment(self.job)
        first = json.loads(json.dumps(self.job["ferment"]))
        self.assertEqual(first["id"], UUID)
        self.assertEqual(first["phase"],
                         {"id": "phase-2", "index": 1, "name": "Integration",
                          "description": "Build it", "status": "running"})
        self.assertEqual(first["step"]["id"], "step-2")
        self.assertEqual(first["step"]["status"], "running")
        self.assertEqual(first["grade"]["grade"], "A")
        self.assertEqual(first["grade"]["rationale"], "newest")
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"], first)

        tied = self.fixture()
        tied["grade"]["gradedAt"] = "2026-01-01T04:00:00Z"
        self.write_state(tied)
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"]["grade"]["grade"], "B")

    def test_full_sync_saves_same_identity_idempotently(self):
        self.write_state(self.fixture())
        jobs = Path(self.temp.name) / "jobs"
        job_dir = jobs / "003-complexity"
        job_dir.mkdir(parents=True)
        self.job.update(id="003-complexity", stage="build", round=0, agents=None)
        with mock.patch.object(job_module, "JOBS", jobs), \
                mock.patch.object(job_module, "publish_cost"), \
                mock.patch.object(job_module, "publish_progress"), \
                mock.patch.object(job_module, "transcript_usage", return_value=(0, 0)), \
                mock.patch.object(job_module, "derive_progress", return_value={}):
            job_module.sync_and_publish(self.job)
            saved = json.loads((job_dir / "job.json").read_text())["ferment"]
            job_module.sync_and_publish(self.job)
            again = json.loads((job_dir / "job.json").read_text())["ferment"]
        self.assertEqual(saved["id"], UUID)
        self.assertEqual(again, saved)
        self.assertEqual(again["phase"]["name"], "Integration")
        self.assertEqual(again["grade"]["grade"], "A")

    def test_known_identity_survives_missing_and_malformed_state_then_recovers(self):
        path = self.write_state(self.fixture())
        job_module.sync_ferment(self.job)
        saved = self.job["ferment"]
        path.unlink()
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"], saved)
        path.write_text('{"id":')
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"], saved)
        restored = self.fixture(name="Recovered")
        self.write_state(restored)
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"]["phase"]["name"], "Recovered")

    def test_missing_state_is_null_for_flagged_and_ignored_for_ordinary_jobs(self):
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"],
                         {key: None for key in ("id", "status", "phase", "step", "grade")})
        ordinary = {"intake": {"complexity": "low"}}
        self.assertEqual(job_module.build_mode(ordinary), "builder")
        self.assertNotIn("ferment", ordinary)

    def test_nonterminal_identity_is_sticky_and_newer_run_replaces_terminal(self):
        first = self.fixture(status="complete")
        self.write_state(first, mtime=10)
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"]["id"], UUID)
        second = self.fixture(status="running")
        second["id"] = OTHER_UUID
        self.write_state(second, OTHER_UUID, mtime=20)
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"]["id"], OTHER_UUID)
        first["status"] = "running"
        self.write_state(first, UUID, mtime=30)
        job_module.sync_ferment(self.job)
        self.assertEqual(self.job["ferment"]["id"], OTHER_UUID)

    def test_runtime_snapshots_and_event_logs_are_gitignored(self):
        ignore = self.worktree / ".gitignore"
        ignore.write_text("/.kimchi/ferments/\n")
        subprocess.run(["git", "init", "-q"], cwd=self.worktree, check=True)
        subprocess.run(["git", "add", ".gitignore"], cwd=self.worktree, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "-qm", "init"], cwd=self.worktree, check=True)
        self.write_state(self.fixture())
        (self.runtime / f"{UUID}.events.jsonl").write_text("{}\n")
        status = subprocess.run(["git", "status", "--porcelain"], cwd=self.worktree,
                                check=True, capture_output=True, text=True).stdout
        self.assertEqual(status, "")


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        self.job_dir = self.repo / "factory" / "jobs" / "003-complexity"
        self.worktree = self.repo / ".worktrees" / "003-complexity"
        self.bin = self.repo / "bin"
        self.job_dir.mkdir(parents=True)
        self.worktree.mkdir(parents=True)
        self.bin.mkdir()
        (self.repo / ".kimchi" / "agents").mkdir(parents=True)
        self.contract = (ROOT / ".kimchi" / "agents" / "builder.md").read_text()
        (self.repo / ".kimchi" / "agents" / "builder.md").write_text(self.contract)
        self.capture = self.repo / "capture.json"
        stub = self.bin / "kimchi"
        stub.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ['CAPTURE']).write_text(json.dumps({
    'argv': sys.argv[1:], 'cwd': os.getcwd(), 'permissions': os.environ.get('KIMCHI_PERMISSIONS'),
    'active': os.environ.get('KIMCHI_ACTIVE_FERMENT'),
}))
sys.exit(int(os.environ.get('STUB_EXIT', '0')))
""")
        stub.chmod(0o755)
        self.env = mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "CAPTURE": str(self.capture),
            "KIMCHI_ACTIVE_FERMENT": "inherited-id",
            "KIMCHI_PERMISSIONS": "inherited-parent",
        })
        self.env.start()
        self.job = {"id": "003-complexity", "worktree": str(self.worktree),
                    "intake": {"complexity": "high", "risk": "low"}, "ferment": None}

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def save(self):
        (self.job_dir / "job.json").write_text(json.dumps(self.job))

    def launch(self, *args, task="build"):
        self.save()
        return ferment_module.main(["003-complexity", *args], repo=self.repo,
                                   task=task, sync_runner=lambda *_: 0)

    def captured(self):
        return json.loads(self.capture.read_text())

    def test_exact_argv_environment_cwd_contract_and_hostile_task(self):
        marker = self.repo / "injected"
        task = f'quotes " and \' ; $(touch {marker})\nnext line'
        self.assertEqual(self.launch(task=task), 0)
        captured = self.captured()
        self.assertEqual(captured["argv"][0:2], ["-p", task])
        self.assertIn("--ferment-oneshot", captured["argv"])
        self.assertIn("--approve", captured["argv"])
        self.assertEqual(captured["argv"][captured["argv"].index("--model") + 1],
                         "kimchi-dev/kimi-k3.1-pro")
        self.assertEqual(captured["argv"][captured["argv"].index("--session-dir") + 1],
                         str((self.job_dir / "sessions").resolve()))
        self.assertEqual(captured["argv"][captured["argv"].index("--append-system-prompt") + 1],
                         self.contract)
        self.assertEqual(captured["permissions"], "auto")
        self.assertIsNone(captured["active"])
        self.assertEqual(captured["cwd"], str(self.worktree.resolve()))
        self.assertFalse(marker.exists())
        self.assertEqual(os.environ.get("KIMCHI_PERMISSIONS"), "inherited-parent")

    def test_nonzero_status_is_preserved_after_sync(self):
        with mock.patch.dict(os.environ, {"STUB_EXIT": "37"}):
            sync = mock.Mock(return_value=0)
            self.save()
            result = ferment_module.main(["003-complexity"], repo=self.repo, task="x",
                                         sync_runner=sync)
        self.assertEqual(result, 37)
        self.assertEqual(sync.call_count, 2)

    def test_nonterminal_resume_attaches_exact_uuid(self):
        for status in ("running", "paused"):
            with self.subTest(status=status):
                self.capture.unlink(missing_ok=True)
                self.job["ferment"] = {"id": UUID, "status": status}
                self.assertEqual(self.launch("--resume"), 0)
                self.assertEqual(self.captured()["active"], UUID)

    def test_terminal_resume_never_invokes_kimchi(self):
        for status, artifact, expected in (("complete", True, 0), ("abandoned", False, 2)):
            with self.subTest(status=status, artifact=artifact):
                self.capture.unlink(missing_ok=True)
                if artifact:
                    (self.job_dir / "build.md").write_text("STATUS: READY\n")
                else:
                    (self.job_dir / "build.md").unlink(missing_ok=True)
                self.job["ferment"] = {"id": UUID, "status": status}
                self.assertEqual(self.launch("--resume"), expected)
                self.assertFalse(self.capture.exists())

    def test_new_round_does_not_attach_terminal_uuid(self):
        self.job["ferment"] = {"id": UUID, "status": "complete"}
        self.assertEqual(self.launch(), 0)
        self.assertIsNone(self.captured()["active"])

    def write_policy(self, policy):
        path = self.repo / "factory" / "mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(policy))
        return path

    def write_config(self, relative="mcp-servers.json"):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"mcpServers": {}}')
        return path

    def test_enabled_policy_adds_one_mcp_config_to_new_launch(self):
        config = self.write_config("config/mcp.json")
        self.write_policy({"enabled": True, "config_path": "config/mcp.json"})
        self.assertEqual(self.launch(), 0)
        argv = self.captured()["argv"]
        self.assertEqual(argv.count("--mcp-config"), 1)
        self.assertEqual(argv[argv.index("--mcp-config") + 1], str(config.resolve()))

    def test_enabled_policy_adds_one_mcp_config_to_nonterminal_resume(self):
        config = self.write_config()
        self.write_policy({"enabled": True, "config_path": "mcp-servers.json"})
        self.job["ferment"] = {"id": UUID, "status": "running"}
        self.assertEqual(self.launch("--resume"), 0)
        captured = self.captured()
        self.assertEqual(captured["active"], UUID)
        self.assertEqual(captured["argv"].count("--mcp-config"), 1)
        self.assertEqual(captured["argv"][captured["argv"].index("--mcp-config") + 1],
                         str(config.resolve()))

    def test_disabled_policy_omits_mcp_config(self):
        self.write_policy({"enabled": False, "config_path": "missing.json"})
        self.assertEqual(self.launch(), 0)
        self.assertNotIn("--mcp-config", self.captured()["argv"])

    def test_invalid_enabled_policy_fails_before_kimchi(self):
        self.write_policy({"enabled": True, "config_path": "missing.json"})
        self.assertEqual(self.launch(), 2)
        self.assertFalse(self.capture.exists())


if __name__ == "__main__":
    unittest.main()
