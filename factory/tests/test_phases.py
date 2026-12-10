import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SOURCE_SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "job"
SOURCE_CONFIG = Path(__file__).resolve().parents[1] / "config.json"


class PhaseStateTests(unittest.TestCase):
    """Exercise the real CLI against an isolated factory directory."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.factory = self.repo / "factory"
        self.jobs = self.factory / "jobs"
        self.script = self.factory / "bin" / "job"
        self.script.parent.mkdir(parents=True)
        self.jobs.mkdir()
        shutil.copy2(SOURCE_SCRIPT, self.script)
        shutil.copy2(SOURCE_CONFIG, self.factory / "config.json")
        self.bin = self.repo / "commands"
        self.bin.mkdir()
        self.env = os.environ.copy()
        self.env.update({
            "HOME": str(self.repo),
            "KIMCHI_CONFIG_DIR": str(self.repo / "kimchi"),
            "PATH": str(self.bin),
        })
        self.job_id = "001-phases"

    def tearDown(self):
        self.temp.cleanup()

    @property
    def job_dir(self):
        return self.jobs / self.job_id

    @property
    def job_path(self):
        return self.job_dir / "job.json"

    def make_job(self, risk="high", stage="spec", phases=None, current_phase=0):
        self.job_dir.mkdir()
        job = {
            "id": self.job_id,
            "issue": 1,
            "title": "Phased work",
            "issue_url": "https://example.invalid/issues/1",
            "pr": None,
            "pr_url": None,
            "branch": "factory/001-phases",
            "worktree": str(self.repo / "worktree"),
            "stage": stage,
            "round": 0 if stage == "spec" else 1,
            "round_limit": 3,
            "intake": {"decision": "ACCEPT", "rescoped": False,
                       "risk": risk, "surfaces": []},
            "agents": {"reviewers": {}},
            "gate": None,
            "reviews": {},
            "phases": phases if phases is not None else [],
            "current_phase": current_phase,
            "cost_usd": 0.0,
            "cost_last_published": "$0.00",
            "started": "2026-01-01T00:00:00Z",
            "ended": None,
        }
        self.save(job)
        (self.job_dir / "intake.md").write_text(
            f"DECISION: ACCEPT\nRISK: {risk}\nSURFACES: none\n\nScope.\n")
        return job

    def save(self, job):
        self.job_path.write_text(json.dumps(job, indent=2) + "\n")

    def load(self):
        return json.loads(self.job_path.read_text())

    def write_spec(self, body):
        (self.job_dir / "spec.md").write_text(
            "# Phased work\n\n## Requirements\n\nDetails.\n\n" + body
            + "\n## Acceptance criteria\n\n1. It works.\n")

    def run_job(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, str(self.script), *args], cwd=self.repo, env=self.env,
            capture_output=True, text=True)
        self.assertEqual(expected, result.returncode,
                         f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")
        return result

    def test_high_risk_initializes_ordered_phases_and_first_is_active(self):
        self.make_job()
        self.write_spec("## Phases\n\n1. First slice\n2. Second slice\n3. Third slice\n\n")
        self.run_job("advance", self.job_id, "build")
        job = self.load()
        self.assertEqual("build", job["stage"])
        self.assertEqual(1, job["round"])
        self.assertEqual(1, job["current_phase"])
        self.assertEqual(["First slice", "Second slice", "Third slice"],
                         [p["title"] for p in job["phases"]])
        self.assertEqual(["active", "pending", "pending"],
                         [p["status"] for p in job["phases"]])

    def test_low_and_medium_risk_do_not_initialize_phases(self):
        for risk in ("low", "medium"):
            with self.subTest(risk=risk):
                self.tearDown()
                self.setUp()
                self.make_job(risk=risk)
                # Legacy jobs may not have either field.
                job = self.load()
                del job["phases"]
                del job["current_phase"]
                self.save(job)
                self.write_spec("## Requirements only\n\nNo plan is required.\n")
                self.run_job("advance", self.job_id, "build")
                transitioned = self.load()
                self.assertEqual("build", transitioned["stage"])
                self.assertEqual([], transitioned["phases"])
                self.assertEqual(0, transitioned["current_phase"])

    def test_missing_short_and_malformed_plans_are_refused_before_advancing(self):
        plans = {
            "missing": "## Other section\n\n1. Not a phase\n\n",
            "only one": "## Phases\n\n1. Only slice\n\n",
            "non-numbered content": "## Phases\n\n1. First\nnot a numbered title\n2. Second\n\n",
            "non-consecutive": "## Phases\n\n1. First\n3. Third\n\n",
            "too many": "## Phases\n\n" + "".join(f"{n}. Slice {n}\n" for n in range(1, 7)),
        }
        for name, plan in plans.items():
            with self.subTest(name=name):
                self.tearDown()
                self.setUp()
                self.make_job()
                self.write_spec(plan)
                before = self.job_path.read_text()
                result = self.run_job("advance", self.job_id, "build", expected=1)
                self.assertIn("Phases", result.stderr)
                self.assertEqual(before, self.job_path.read_text())
                self.assertEqual("spec", self.load()["stage"])
                self.assertEqual(0, self.load()["round"])

    def start_three_phase_build(self):
        self.make_job()
        self.write_spec("## Phases\n\n1. First slice\n2. Second slice\n3. Third slice\n\n")
        self.run_job("advance", self.job_id, "build")

    def test_checkpoint_progression_persists_across_process_reloads(self):
        self.start_three_phase_build()
        result = self.run_job("phase", self.job_id, "complete")
        self.assertIn("completed phase 1/3", result.stdout)
        self.assertIn("next: phase 2/3", result.stdout)
        # A new CLI process reloads the saved JSON for each subsequent checkpoint.
        job = self.load()
        self.assertEqual(["completed", "active", "pending"],
                         [p["status"] for p in job["phases"]])
        self.assertEqual(2, job["current_phase"])
        self.run_job("phase", self.job_id, "complete")
        self.assertEqual(3, self.load()["current_phase"])
        self.run_job("phase", self.job_id, "complete")
        job = self.load()
        self.assertEqual(["completed"] * 3, [p["status"] for p in job["phases"]])
        self.assertEqual(0, job["current_phase"])

    def test_completion_refused_when_complete_outside_build_or_unphased(self):
        self.start_three_phase_build()
        self.run_job("phase", self.job_id, "complete")
        self.run_job("phase", self.job_id, "complete")
        self.run_job("phase", self.job_id, "complete")
        before = self.job_path.read_text()
        result = self.run_job("phase", self.job_id, "complete", expected=1)
        self.assertIn("no active phase", result.stderr)
        self.assertEqual(before, self.job_path.read_text())

        self.tearDown()
        self.setUp()
        job = self.make_job(stage="spec")
        job["phases"] = [{"title": "First", "status": "active"},
                         {"title": "Second", "status": "pending"}]
        job["current_phase"] = 1
        self.save(job)
        before = self.job_path.read_text()
        result = self.run_job("phase", self.job_id, "complete", expected=1)
        self.assertIn("not build", result.stderr)
        self.assertEqual(before, self.job_path.read_text())

        self.tearDown()
        self.setUp()
        self.make_job(stage="build")
        before = self.job_path.read_text()
        result = self.run_job("phase", self.job_id, "complete", expected=1)
        self.assertIn("no phases", result.stderr)
        self.assertEqual(before, self.job_path.read_text())

    def test_incomplete_phase_blocks_gate_before_git_or_github(self):
        self.start_three_phase_build()
        self.run_job("phase", self.job_id, "complete")
        (self.job_dir / "build.md").write_text("STATUS: READY\n")
        before = self.job_path.read_text()
        result = self.run_job("advance", self.job_id, "gate", expected=1)
        self.assertIn("phase 2 is incomplete: Second slice", result.stderr)
        self.assertEqual(before, self.job_path.read_text())
        self.assertEqual("build", self.load()["stage"])

    def install_git_and_github_mocks(self):
        (self.repo / "worktree").mkdir()
        git = self.bin / "git"
        git.write_text("""#!/bin/sh
case "$*" in
  "status --porcelain") exit 0 ;;
  "rev-list --count origin/main..HEAD") echo 1; exit 0 ;;
  "fetch origin factory/001-phases") exit 0 ;;
  "rev-parse HEAD") echo abc123; exit 0 ;;
  "rev-parse origin/factory/001-phases") echo abc123; exit 0 ;;
  *) echo "unexpected git call: $*" >&2; exit 1 ;;
esac
""")
        git.chmod(0o755)
        gh = self.bin / "gh"
        gh.write_text("""#!/bin/sh
if [ "$*" = "pr list --head factory/001-phases --state open --json number,url" ]; then
  echo '[{"number": 1, "url": "https://example.invalid/pr/1"}]'
  exit 0
fi
echo "unexpected gh call: $*" >&2
exit 1
""")
        gh.chmod(0o755)

    def test_completed_phases_use_normal_gate_and_survive_later_round(self):
        self.start_three_phase_build()
        for _ in range(3):
            self.run_job("phase", self.job_id, "complete")
        self.install_git_and_github_mocks()
        (self.job_dir / "build.md").write_text("STATUS: READY\n")
        self.run_job("advance", self.job_id, "gate")
        self.assertEqual("gate", self.load()["stage"])
        self.assertEqual(1, self.load()["pr"])

        round_dir = self.job_dir / "round-1"
        (round_dir / "checks.md").write_text("GATE: FAIL\nCOMMIT: abc123\n")
        self.run_job("advance", self.job_id, "build")
        job = self.load()
        self.assertEqual("build", job["stage"])
        self.assertEqual(2, job["round"])
        self.assertEqual(["completed"] * 3, [p["status"] for p in job["phases"]])
        self.assertEqual(0, job["current_phase"])


if __name__ == "__main__":
    unittest.main()
