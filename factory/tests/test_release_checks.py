import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "gate"
sys.path.insert(0, str(MODULE_PATH.parent))
LOADER = importlib.machinery.SourceFileLoader("factory_gate", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
gate_module = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(gate_module)

JOB = "job-1"


class WantsReleaseChecksTest(unittest.TestCase):
    def test_missing_intake_or_surfaces_is_non_ui(self):
        self.assertFalse(gate_module.wants_release_checks({}))
        self.assertFalse(gate_module.wants_release_checks({"intake": {}}))
        self.assertFalse(gate_module.wants_release_checks({"intake": {"surfaces": []}}))
        self.assertFalse(gate_module.wants_release_checks({"intake": {"surfaces": ["security"]}}))

    def test_ui_surface_is_selected(self):
        self.assertTrue(gate_module.wants_release_checks({"intake": {"surfaces": ["ui"]}}))
        self.assertTrue(gate_module.wants_release_checks(
            {"intake": {"surfaces": ["ui", "security"]}}))


class ReleaseScriptReadyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.script = Path(temp.name) / "release-checks.sh"
        patcher = mock.patch.object(gate_module, "RELEASE_CHECKS", self.script)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(temp.cleanup)

    def test_absent_zero_byte_and_comment_only_scripts_are_not_ready(self):
        self.assertFalse(gate_module.release_script_ready())
        self.script.write_text("")
        self.assertFalse(gate_module.release_script_ready())
        self.script.write_text("#!/usr/bin/env bash\n# TODO: real checks\n\n# more notes\n")
        self.assertFalse(gate_module.release_script_ready())

    def test_script_with_commands_is_ready(self):
        self.script.write_text("#!/usr/bin/env bash\nset -euo pipefail\necho hi\n")
        self.assertTrue(gate_module.release_script_ready())


class PlaceholderScriptTest(unittest.TestCase):
    """The committed placeholder documents the contract the gate relies on."""

    def test_header_documents_the_contract(self):
        text = (Path(__file__).resolve().parents[1] / "release-checks.sh").read_text()
        self.assertIn("set -euo pipefail", text)
        self.assertIn("worktree", text)
        self.assertIn("RELEASE_EVIDENCE_DIR", text)
        self.assertIn("exit 0", text)


class ReleaseGateTest(unittest.TestCase):
    """gate() end to end against a temp repo and a temp main-checkout factory dir."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.repo = root / "repo"
        self.factory = root / "factory"
        self.round_dir = self.factory / "jobs" / JOB / "round-1"
        self.round_dir.mkdir(parents=True)
        self.fast = self.factory / "checks.sh"
        self.release = self.factory / "release-checks.sh"
        self.fast.write_text("#!/usr/bin/env bash\nexit 0\n")
        self.init_repo()
        self.write_job(intake={"surfaces": ["ui"]})

    def tearDown(self):
        self.temp.cleanup()

    def init_repo(self):
        self.repo.mkdir()
        (self.repo / "README.md").write_text("docs\n")
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("add", "README.md")
        self.git("commit", "-qm", "base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True)

    def write_job(self, intake):
        job = {"id": JOB, "worktree": str(self.repo), "round": 1}
        if intake is not None:
            job["intake"] = intake
        (self.factory / "jobs" / JOB / "job.json").write_text(json.dumps(job))

    def write_release(self, body):
        self.release.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)

    def run_gate(self, merge=False):
        with mock.patch.object(gate_module, "FACTORY", self.factory), \
                mock.patch.object(gate_module, "CHECKS", self.fast), \
                mock.patch.object(gate_module, "RELEASE_CHECKS", self.release), \
                mock.patch.object(gate_module, "remote_configured", return_value=False):
            with self.assertRaises(SystemExit) as exited:
                gate_module.gate(JOB, merge=merge)
        return exited.exception.code

    def read_checks(self, merge=False):
        name = "merge-checks.md" if merge else "checks.md"
        return (self.round_dir / name).read_text()

    def test_ui_job_runs_the_script_and_collects_evidence(self):
        self.write_release('echo "release ran"\nprintf png > "$RELEASE_EVIDENCE_DIR/flow.png"\n')
        self.assertEqual(self.run_gate(), 0)
        checks = self.read_checks()
        self.assertTrue(checks.startswith("GATE: PASS\nCOMMIT: "))
        self.assertLess(checks.index("## checks.sh"), checks.index("## Release checks"))
        self.assertIn("Exit 0 in", checks)
        log = self.round_dir / "release" / "release-checks.log"
        self.assertEqual(log.read_text().strip(), "release ran")
        evidence = self.round_dir / "release" / "evidence" / "flow.png"
        self.assertEqual(evidence.read_bytes(), b"png")
        self.assertIn("flow.png (3 bytes)", checks)

    def test_release_failure_fails_the_gate(self):
        self.write_release('echo "boom" >&2\nexit 3\n')
        self.assertEqual(self.run_gate(), 1)
        checks = self.read_checks()
        self.assertTrue(checks.startswith("GATE: FAIL\n"))
        self.assertRegex(checks, r"COMMIT: [0-9a-f]{40}")
        self.assertIn("Exit 3 in", checks)

    def test_fast_fail_skips_the_release_tier(self):
        self.fast.write_text("#!/usr/bin/env bash\necho fast failed\nexit 1\n")
        self.write_release('touch "$RELEASE_EVIDENCE_DIR/sentinel.png"\nexit 0\n')
        self.assertEqual(self.run_gate(), 1)
        checks = self.read_checks()
        self.assertTrue(checks.startswith("GATE: FAIL\n"))
        self.assertIn("Not run: fast gate failed", checks)
        self.assertFalse((self.round_dir / "release").exists())

    def test_protected_path_failure_skips_the_release_tier(self):
        (self.repo / "factory").mkdir()
        (self.repo / "factory" / "checks.sh").write_text("#!/usr/bin/env bash\nexit 0\n")
        self.git("add", "factory/checks.sh")
        self.git("commit", "-qm", "base with the fast script")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        (self.repo / "factory" / "checks.sh").write_text("#!/usr/bin/env bash\nexit 9\n")
        self.git("add", "factory/checks.sh")
        self.git("commit", "-qm", "tamper with the fast script")
        self.write_release('touch "$RELEASE_EVIDENCE_DIR/sentinel.png"\nexit 0\n')
        self.assertEqual(self.run_gate(), 1)
        checks = self.read_checks()
        self.assertTrue(checks.startswith("GATE: FAIL\n"))
        self.assertIn("Not run: fast gate failed", checks)
        self.assertFalse((self.round_dir / "release").exists())

    def test_non_ui_surfaces_skip_without_running_the_script(self):
        self.write_job(intake={"surfaces": ["security"]})
        self.write_release('touch "$RELEASE_EVIDENCE_DIR/sentinel.png"\nexit 0\n')
        self.assertEqual(self.run_gate(), 0)
        checks = self.read_checks()
        self.assertTrue(checks.startswith("GATE: PASS\nCOMMIT: "))
        self.assertIn("Skipped: non-UI job", checks)
        self.assertFalse((self.round_dir / "release").exists())

    def test_missing_intake_surfaces_skip_as_non_ui(self):
        self.write_job(intake=None)
        self.write_release('touch "$RELEASE_EVIDENCE_DIR/sentinel.png"\nexit 0\n')
        self.assertEqual(self.run_gate(), 0)
        checks = self.read_checks()
        self.assertTrue(checks.startswith("GATE: PASS\nCOMMIT: "))
        self.assertIn("Skipped: non-UI job", checks)
        self.assertFalse((self.round_dir / "release").exists())

    def test_missing_release_script_skips_cleanly(self):
        self.assertEqual(self.run_gate(), 0)
        checks = self.read_checks()
        self.assertTrue(checks.startswith("GATE: PASS\nCOMMIT: "))
        self.assertIn("Skipped: factory/release-checks.sh missing or empty", checks)
        self.assertFalse((self.round_dir / "release").exists())

    def test_comment_only_release_script_skips_cleanly(self):
        self.release.write_text("#!/usr/bin/env bash\n# TODO: real checks\n\n# more notes\n")
        self.assertEqual(self.run_gate(), 0)
        checks = self.read_checks()
        self.assertTrue(checks.startswith("GATE: PASS\nCOMMIT: "))
        self.assertIn("Skipped: factory/release-checks.sh missing or empty", checks)
        self.assertFalse((self.round_dir / "release").exists())

    def test_merge_mode_behaves_the_same(self):
        self.write_release('printf png > "$RELEASE_EVIDENCE_DIR/flow.png"\nexit 0\n')
        self.assertEqual(self.run_gate(merge=True), 0)
        merged = self.read_checks(merge=True)
        self.assertTrue(merged.startswith("GATE: PASS\nCOMMIT: "))
        self.assertIn("## Release checks", merged)
        self.assertIn("Exit 0 in", merged)
        self.assertIn("flow.png", merged)
        self.assertTrue((self.round_dir / "release" / "evidence" / "flow.png").exists())


if __name__ == "__main__":
    unittest.main()
