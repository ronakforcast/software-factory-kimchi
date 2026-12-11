"""Path-based reviewer routing: globs, precedence, state timing and audits."""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


sys.path.insert(0, str(ROOT / "factory" / "bin"))
import reviewer_routing  # noqa: E402

job = load("factory_job_path_routing", ROOT / "factory/bin/job")
route = load("factory_route_path_routing", ROOT / "factory/bin/route")

JOB_ID = "018-path-routing"
HEAD = "0f1e2d3c4b5a6978869554433221100ffeeddccb"


CONFIG = {
    "routing": {
        "low": {"code": "kimchi-dev/glm-5.3-flash"},
        "medium": {"code": "kimchi-dev/glm-5.3-flash"},
        "high": {"code": "kimchi-dev/glm-5.3"},
    },
    "surface_reviewers": {
        "ui": {"ux": "kimchi-dev/glm-5.3-flash", "ui": "kimchi-dev/glm-5.3-flash"},
        "security": {"security": "kimchi-dev/glm-5.3"},
    },
    "base_branch": "main",
    "path_reviewers": {
        "src/auth/**": ["security"],
        "src/components/**": ["ui", "ux"],
        "*.sql": ["security"],
        "Dockerfile*": ["security"],
    },
}


def policy(**overrides):
    return {"default": "auto", "overrides": overrides}


def routing_config(rules=None):
    """The factory config, with `rules=None` keeping the shipped example rules."""
    if rules is None:
        return dict(CONFIG)
    return {**CONFIG, "path_reviewers": dict(rules)}


def agents_for(intake, paths, rules=None, models=None, build_round=3, commit=HEAD):
    return reviewer_routing.path_agents(
        intake, routing_config(rules), models or policy(), paths, build_round, commit)


def medium_intake(surfaces=()):
    return {"decision": "ACCEPT", "risk": "medium", "surfaces": list(surfaces),
            "complexity": "medium"}


class GlobSemanticsTests(unittest.TestCase):
    """Requirement 3: case-sensitive `*`, `**` and prefix globs."""

    def test_recursive_pattern_matches_immediate_and_nested_descendants(self):
        for path in ("src/auth/login.py", "src/auth/session/refresh.py",
                     "src/auth/a/b/c.py"):
            with self.subTest(path=path):
                self.assertTrue(reviewer_routing.matches_path(path, "src/auth/**"))

    def test_recursive_pattern_rejects_near_misses(self):
        for path in ("src/auth", "src/authx/login.py", "src/authentication/x.py",
                     "auth/login.py", "SRC/AUTH/login.py", "src/other/login.py"):
            with self.subTest(path=path):
                self.assertFalse(reviewer_routing.matches_path(path, "src/auth/**"))

    def test_basename_sql_pattern_matches_at_every_depth(self):
        for path in ("seed.sql", "db/001.sql", "db/migrations/001.sql", "a/b/c/d.sql"):
            with self.subTest(path=path):
                self.assertTrue(reviewer_routing.matches_path(path, "*.sql"))

    def test_basename_near_misses_and_case_sensitivity(self):
        for path in ("README.md", "schema.sqlite", "001.sql.txt", "SCHEMA.SQL",
                     "migrations.001.sql.bak"):
            with self.subTest(path=path):
                self.assertFalse(reviewer_routing.matches_path(path, "*.sql"))

    def test_dockerfile_prefix_matches_root_and_variants(self):
        for path in ("Dockerfile", "Dockerfile.dev", "Dockerfile.prod"):
            with self.subTest(path=path):
                self.assertTrue(reviewer_routing.matches_path(path, "Dockerfile*"))
        for path in ("dockerfile", "dockerfile.dev", "Makefile"):
            with self.subTest(path=path):
                self.assertFalse(reviewer_routing.matches_path(path, "Dockerfile*"))

    def test_slash_patterns_are_root_anchored_and_star_stays_in_one_segment(self):
        self.assertTrue(reviewer_routing.matches_path("src/components/Button.tsx", "src/components/**"))
        self.assertFalse(reviewer_routing.matches_path("src/component/Button.tsx", "src/components/**"))
        self.assertTrue(reviewer_routing.matches_path("src/a/f.py", "src/*/f.py"))
        self.assertFalse(reviewer_routing.matches_path("src/a/b/f.py", "src/*/f.py"))


class PathRulesValidationTests(unittest.TestCase):
    """Requirement 10: every malformed shape is a clear configuration error."""

    def test_absent_and_empty_rules_disable_path_overrides(self):
        self.assertEqual(reviewer_routing.path_rules({}), {})
        self.assertEqual(reviewer_routing.path_rules({"other": 1}), {})
        self.assertEqual(reviewer_routing.path_rules({"path_reviewers": {}}), {})

    def test_rejects_non_object_path_reviewers(self):
        for bad in ([], "src/**", 5, True, ["src/**"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "must be an object"):
                reviewer_routing.path_rules({"path_reviewers": bad})

    def test_rejects_empty_or_non_string_patterns(self):
        for bad in ("", "   "):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "non-empty glob"):
                reviewer_routing.path_rules({"path_reviewers": {bad: ["security"]}})
        with self.assertRaisesRegex(ValueError, "non-empty glob"):
            reviewer_routing.path_rules({"path_reviewers": {5: ["security"]}})

    def test_rejects_bad_reviewer_values(self):
        for bad, message in (("security", "non-empty array"), ([], "non-empty array"),
                             (["cod3"], "unknown reviewer"), ([5], "strings"),
                             (["security", "security"], "duplicate")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, message):
                reviewer_routing.path_rules({"path_reviewers": {"src/**": bad}})

    def test_accepts_the_issues_example_rules(self):
        rules = CONFIG["path_reviewers"]
        self.assertEqual(reviewer_routing.path_rules({"path_reviewers": rules}), rules)


class PathAgentsTests(unittest.TestCase):
    """Requirements 4-6 and 9: per-path replacement, merging, models, audit."""

    def test_auth_only_diff_replaces_the_risk_selection(self):
        result = agents_for(medium_intake(), ["src/auth/login.py"])
        self.assertEqual(result["reviewers"], {"security": "kimchi-dev/glm-5.3"})
        detail = result["routing"]["paths"]["src/auth/login.py"]
        self.assertEqual(detail["matched_patterns"], ["src/auth/**"])
        self.assertEqual(detail["risk_reviewers"], ["code"])
        self.assertEqual(detail["selected_reviewers"], ["security"])

    def test_one_unmatched_path_retains_the_risk_reviewers(self):
        result = agents_for(medium_intake(), ["src/auth/login.py", "README.md"])
        self.assertEqual(set(result["reviewers"]), {"code", "security"})
        self.assertEqual(result["routing"]["paths"]["README.md"]["matched_patterns"], [])
        self.assertEqual(result["routing"]["paths"]["README.md"]["selected_reviewers"], ["code"])

    def test_every_path_matched_drops_code_for_the_union(self):
        result = agents_for(
            medium_intake(), ["src/auth/login.py", "src/components/Button.tsx"])
        self.assertEqual(set(result["reviewers"]), {"security", "ui", "ux"})
        self.assertEqual(result["routing"]["final_reviewers"], ["security", "ui", "ux"])

    def test_multiple_matching_rules_union_and_replace_for_one_path(self):
        result = agents_for(
            medium_intake(), ["src/auth/seed.sql"],
            rules={"src/auth/**": ["security"], "*.sql": ["code"]})
        detail = result["routing"]["paths"]["src/auth/seed.sql"]
        self.assertEqual(detail["matched_patterns"], ["*.sql", "src/auth/**"])
        self.assertEqual(detail["selected_reviewers"], ["code", "security"])
        self.assertEqual(set(result["reviewers"]), {"code", "security"})

    def test_mandatory_surfaces_survive_and_deduplicate(self):
        result = agents_for(
            medium_intake(surfaces=["ui"]), ["src/auth/login.py"],
            rules={"src/auth/**": ["security", "ui"]})
        self.assertEqual(set(result["reviewers"]), {"security", "ui", "ux"})
        self.assertEqual(result["routing"]["surface_reviewers"], {"ui": ["ui", "ux"]})
        self.assertEqual(result["routing"]["final_reviewers"], ["security", "ui", "ux"])

    def test_path_introduced_reviewer_uses_its_surface_baseline(self):
        result = agents_for(medium_intake(), ["src/auth/login.py"])
        self.assertEqual(result["reviewers"]["security"], "kimchi-dev/glm-5.3")
        overridden = agents_for(medium_intake(), ["src/auth/login.py"],
                                models=policy(**{"reviewer-security": "auto"}))
        self.assertEqual(overridden["reviewers"], {"security": "auto"})
        retained = agents_for(medium_intake(), ["src/auth/login.py", "README.md"],
                              models=policy(**{"reviewer-code": "kimchi-dev/kimi-k3.1-pro"}))
        self.assertEqual(retained["reviewers"]["code"], "kimchi-dev/kimi-k3.1-pro")

    def test_absent_empty_and_unmatched_rules_keep_risk_plus_surfaces(self):
        intake = medium_intake(surfaces=["ui", "security"])
        expected = reviewer_routing.reviewer_models(intake, routing_config(), policy())
        self.assertEqual(route.reviewer_models(intake, routing_config(), policy()), expected)
        for rules in (None, {}, {"*.sql": ["security"]}):
            with self.subTest(rules=rules):
                result = agents_for(intake, ["README.md"], rules=rules)
                self.assertEqual(result["reviewers"], expected)
        empty = agents_for(intake, [])
        self.assertEqual(empty["reviewers"], expected)

    def test_routing_audit_explains_the_decision(self):
        result = agents_for(medium_intake(surfaces=["ui"]),
                            ["README.md", "src/auth/login.py"])
        routing = result["routing"]
        self.assertEqual(routing["round"], 3)
        self.assertEqual(routing["commit"], HEAD)
        self.assertEqual(routing["changed_paths"], ["README.md", "src/auth/login.py"])
        self.assertEqual(sorted(routing["paths"]), ["README.md", "src/auth/login.py"])
        matched = routing["paths"]["src/auth/login.py"]
        self.assertEqual(matched["matched_patterns"], ["src/auth/**"])
        self.assertEqual(matched["risk_reviewers"], ["code"])
        self.assertEqual(matched["selected_reviewers"], ["security"])
        unmatched = routing["paths"]["README.md"]
        self.assertEqual(unmatched["matched_patterns"], [])
        self.assertEqual(unmatched["risk_reviewers"], ["code"])
        self.assertEqual(unmatched["selected_reviewers"], ["code"])
        self.assertEqual(routing["final_reviewers"], sorted(result["reviewers"]))
        reasons = routing["reasons"]
        self.assertTrue(all(isinstance(r, str) and r.strip() for r in reasons))
        self.assertTrue(any("src/auth/login.py" in r and "src/auth/**" in r and "replace" in r
                            for r in reasons))
        self.assertTrue(any("README.md" in r and "retain" in r for r in reasons))
        self.assertTrue(any("surface" in r and "ui" in r for r in reasons))

    def test_no_rules_and_no_match_record_their_reasons(self):
        no_rules = agents_for(medium_intake(), ["README.md"], rules={})
        self.assertTrue(any("No path_reviewers rules are configured" in r
                           for r in no_rules["routing"]["reasons"]))
        unmatched = agents_for(medium_intake(), ["README.md"], rules={"*.sql": ["security"]})
        self.assertTrue(any("No configured path rule matched" in r
                           for r in unmatched["routing"]["reasons"]))
        self.assertTrue(any("README.md" in r for r in unmatched["routing"]["reasons"]))

    def test_repeated_routing_is_deterministic(self):
        first = agents_for(medium_intake(), ["src/auth/login.py", "db/001.sql"])
        second = agents_for(medium_intake(), ["db/001.sql", "src/auth/login.py"])
        self.assertEqual(first, second)


class JobAgentsContractTests(unittest.TestCase):
    """Requirements 7, 8 and 10: the validated state-writer contract."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.jobs = Path(self.temp.name)
        self.patches = [
            mock.patch.object(job, "JOBS", self.jobs),
            mock.patch.object(job, "CONFIG", dict(CONFIG)),
            mock.patch.object(job, "git",
                              return_value=SimpleNamespace(stdout=HEAD + "\n")),
            mock.patch.object(job, "comment"),
            mock.patch.object(job, "label"),
            mock.patch.object(job, "gh"),
            mock.patch.object(job, "gh_json"),
            mock.patch.object(job, "publish_cost"),
            mock.patch.object(job, "publish_progress"),
            mock.patch.object(job, "transcript_usage", return_value=(0.0, 0)),
        ]
        for patch in self.patches:
            patch.start()
        self.addCleanup(self.temp.cleanup)

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()

    def make_job(self, stage="gate", round=1, reviewers=None):
        folder = self.jobs / JOB_ID
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"round-{round}").mkdir(exist_ok=True)
        data = {
            "id": JOB_ID, "issue": 14, "title": "Path routing", "pr": 7, "pr_url": None,
            "branch": f"factory/{JOB_ID}", "worktree": str(Path(self.temp.name) / "wt"),
            "stage": stage, "round": round, "round_limit": 3,
            "intake": medium_intake(),
            "agents": {"reviewers": reviewers or {"code": "kimchi-dev/glm-5.3-flash"}},
            "gate": None, "reviews": {}, "cost_usd": 0.0,
            "started": "2026-01-01T00:00:00Z", "ended": None,
        }
        job.save(data)
        return data

    def path_payload(self, data, paths, rules=None):
        return reviewer_routing.path_agents(
            data["intake"], routing_config(rules), policy(),
            paths, data["round"], HEAD)

    def saved(self):
        return json.loads((self.jobs / JOB_ID / "job.json").read_text())

    def saved_bytes(self):
        return (self.jobs / JOB_ID / "job.json").read_bytes()

    def agents(self, data, spec):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            job.cmd_agents(data, spec)

    def test_intake_route_still_saves_a_plain_reviewer_map(self):
        data = self.make_job(stage="intake")
        payload = {"reviewers": {"code": "kimchi-dev/glm-5.3-flash"}}
        self.agents(data, json.dumps(payload))
        self.assertEqual(self.saved()["agents"], payload)

    def test_intake_rejects_routing_evidence(self):
        data = self.make_job(stage="intake")
        before = self.saved_bytes()
        payload = self.path_payload(data, ["src/auth/login.py"])
        with self.assertRaisesRegex(job.Refused, "exactly the reviewers map"):
            self.agents(data, json.dumps(payload))
        self.assertEqual(self.saved_bytes(), before)

    def test_gate_stage_saves_reviewers_and_routing(self):
        data = self.make_job()
        payload = self.path_payload(data, ["src/auth/login.py"])
        self.agents(data, json.dumps(payload))
        saved = self.saved()
        self.assertEqual(saved["agents"], payload)
        self.assertEqual(saved["stage"], "gate")

    def test_gate_rejects_bad_payloads_without_touching_state(self):
        data = self.make_job()
        before = self.saved_bytes()
        payload = self.path_payload(data, ["src/auth/login.py"])
        broken = [
            {**payload, "reviewers": {"cod3": "model"}},
            {**payload, "reviewers": {"code": ""}},
            {"reviewers": payload["reviewers"]},
            {**payload, "routing": {k: v for k, v in payload["routing"].items()
                                     if k != "reasons"}},
            {**payload, "routing": {**payload["routing"], "round": 9}},
            {**payload, "routing": {**payload["routing"], "commit": "0" * 40}},
            {**payload, "routing": {**payload["routing"],
                                    "final_reviewers": ["code"]}},
            {**payload, "routing": {**payload["routing"], "reasons": []}},
        ]
        for spec in broken:
            with self.subTest(spec=json.dumps(spec)[:80]), \
                    self.assertRaises((job.Refused, ValueError)):
                self.agents(data, json.dumps(spec))
        self.assertEqual(self.saved_bytes(), before)
        self.assertEqual(self.saved()["reviews"], {})

    def test_unknown_reviewer_names_never_become_spawn_targets(self):
        data = self.make_job()
        before = self.saved_bytes()
        with self.assertRaisesRegex(job.Refused, "unknown reviewer"):
            self.agents(data, json.dumps(
                {"reviewers": {"cod3": "model"}, "routing": self.path_payload(
                    data, [])["routing"]}))
        self.assertEqual(self.saved_bytes(), before)

    def test_unrelated_stages_are_refused(self):
        for stage in ("build", "review", "approve", "spec", "merged"):
            data = self.make_job(stage=stage)
            before = self.saved_bytes()
            with self.subTest(stage=stage), \
                    self.assertRaises(SystemExit) as refused:
                self.agents(data, json.dumps({"reviewers": {"code": "m"}}))
            self.assertEqual(refused.exception.code, 1)
            self.assertEqual(self.saved_bytes(), before)

    def test_fresh_routing_requirement_only_applies_with_rules(self):
        data = self.make_job()
        head = HEAD
        job.CONFIG = {k: v for k, v in CONFIG.items() if k != "path_reviewers"}
        job.require_fresh_routing(data, head)  # unconfigured: no routing needed
        job.CONFIG = dict(CONFIG)
        with self.assertRaisesRegex(job.Refused, "path routing is stale"):
            job.require_fresh_routing(data, head)  # configured but never routed
        data["agents"]["routing"] = reviewer_routing.path_agents(
            data["intake"], routing_config(), policy(), ["x.py"], data["round"], head)["routing"]
        job.require_fresh_routing(data, head)  # this round and commit: fresh
        data["round"] += 1
        with self.assertRaisesRegex(job.Refused, "path routing is stale"):
            job.require_fresh_routing(data, head)
        job.CONFIG = dict(CONFIG, path_reviewers={"src/**": "not-a-list"})
        with self.assertRaisesRegex(job.Refused, "configuration is invalid"):
            job.require_fresh_routing(data, head)


class RoutePathsIntegrationTests(unittest.TestCase):
    """Acceptance criteria 5 and 6: committed diffs drive real pending reviews."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.origin = self.root / "origin.git"
        self.git(["init", "--bare", str(self.origin)])
        self.git(["-C", str(self.origin), "symbolic-ref", "HEAD", "refs/heads/main"])
        seed = self.root / "seed"
        self.git(["clone", str(self.origin), str(seed)])
        (seed / "README.md").write_text("base\n")
        self.git(["-C", str(seed), "add", "README.md"])
        self.git(["-C", str(seed), "commit", "-m", "base"])
        self.git(["-C", str(seed), "push", "origin", "main"])
        self.repo = self.root / "repo"
        self.git(["clone", str(self.origin), str(self.repo)])
        self.worktree = self.root / "wt"
        self.branch = f"factory/{JOB_ID}"
        self.git(["-C", str(self.repo), "worktree", "add", "-b", self.branch,
                  str(self.worktree), "origin/main"])
        self.factory = self.repo / "factory"
        self.jobs = self.factory / "jobs" / JOB_ID
        (self.jobs / "sessions").mkdir(parents=True)
        (self.jobs / "build.md").write_text("STATUS: READY\n\n## Summary\n- ready\n")
        (self.jobs / "intake.md").write_text(
            "DECISION: ACCEPT\nRISK: medium\nCOMPLEXITY: medium\nSURFACES: none\n\n"
            "## Scope\nRoute by path.\n\n## Why\nTesting.\n")
        (self.root / "retries.json").write_text(json.dumps({
            "initial_delay_seconds": 60,
            "stages": {stage: {"max_retries": 3} for stage in job.RETRY_STAGES},
        }))
        self.data = {
            "id": JOB_ID, "issue": 14, "title": "Path routing", "pr": 7,
            "pr_url": "https://example.invalid/pr/7", "branch": self.branch,
            "worktree": str(self.worktree), "stage": "build", "round": 1,
            "round_limit": 3, "intake": medium_intake(),
            "agents": {"reviewers": {"code": "kimchi-dev/glm-5.3-flash"}},
            "gate": None, "reviews": {}, "cost_usd": 0.0,
            "started": "2026-01-01T00:00:00Z", "ended": None,
        }
        self.config = dict(CONFIG)
        self.real_run = subprocess.run  # captured before route.subprocess.run is patched
        self.patches = [
            mock.patch.object(job, "JOBS", self.factory / "jobs"),
            mock.patch.object(job, "CONFIG", self.config),
            mock.patch.object(job, "RETRIES", self.root / "retries.json"),
            mock.patch.object(job, "comment"),
            mock.patch.object(job, "label"),
            mock.patch.object(job, "gh"),
            mock.patch.object(job, "gh_json"),
            mock.patch.object(job, "publish_cost"),
            mock.patch.object(job, "publish_progress"),
            mock.patch.object(job, "transcript_usage", return_value=(0.0, 0)),
            mock.patch.object(job, "sleep"),
            mock.patch.object(route, "FACTORY", self.factory),
            mock.patch.object(route, "CONFIG", self.config),
            mock.patch.object(route, "MODELS", policy()),
        ]
        for patch in self.patches:
            patch.start()
        self.addCleanup(self.temp.cleanup)

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()

    # -- helpers ------------------------------------------------------------

    def git(self, args, cwd=None):
        env = {**os.environ, "GIT_AUTHOR_NAME": "factory", "GIT_AUTHOR_EMAIL": "f@x",
               "GIT_COMMITTER_NAME": "factory", "GIT_COMMITTER_EMAIL": "f@x"}
        res = subprocess.run(["git", *args], cwd=cwd, env=env,
                             capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def save(self):
        (self.jobs / "job.json").write_text(json.dumps(self.data, indent=2) + "\n")

    def load(self):
        return json.loads((self.jobs / "job.json").read_text())

    def commit(self, message, **files):
        for name, text in files.items():
            path = self.worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            self.git(["add", name], cwd=self.worktree)
        self.git(["commit", "-m", message], cwd=self.worktree)

    def remove(self, path):
        self.git(["rm", path], cwd=self.worktree)

    def push(self):
        self.git(["push", "origin", self.branch], cwd=self.worktree)

    def head(self):
        return self.git(["rev-parse", "HEAD"], cwd=self.worktree).strip()

    def advance(self, stage):
        job.save(job.advance(self.load(), stage))

    def write_checks(self, verdict):
        round_dir = self.jobs / f"round-{self.load()['round']}"
        round_dir.mkdir(exist_ok=True)
        (round_dir / "checks.md").write_text(f"GATE: {verdict}\nCOMMIT: {self.head()}\n")

    def route_paths(self):
        def boundary(argv, **kwargs):
            if argv[0] == "git":
                return self.real_run(argv, **kwargs)
            current = self.load()
            command = argv[1]
            if command == "sync":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if command == "agents":
                try:
                    job.cmd_agents(current, argv[3])
                except job.Refused as error:
                    return SimpleNamespace(returncode=1, stdout="", stderr=f"job: {error}\n")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(command)
        output = io.StringIO()
        with mock.patch.object(route.subprocess, "run", side_effect=boundary), \
                contextlib.redirect_stdout(output):
            route.main(["paths", JOB_ID])
        return output.getvalue()

    def reach_gate(self, **files):
        self.commit("round 1 work", **files)
        self.push()
        self.save()
        self.advance("gate")
        self.write_checks("PASS")

    # -- tests ---------------------------------------------------------------

    def test_gate_pass_reroutes_from_the_committed_diff_only(self):
        self.reach_gate(**{"src/auth/login.py": "def login(): pass\n"})
        (self.worktree / "untracked.txt").write_text("never committed\n")
        self.route_paths()
        saved = self.load()
        self.assertEqual(saved["stage"], "gate")
        self.assertEqual(saved["agents"]["reviewers"], {"security": "kimchi-dev/glm-5.3"})
        routing = saved["agents"]["routing"]
        self.assertEqual(routing["round"], 1)
        self.assertEqual(routing["commit"], self.head())
        self.assertEqual(routing["changed_paths"], ["src/auth/login.py"])
        self.assertNotIn("untracked.txt", json.dumps(routing))
        self.assertTrue(any("replace" in reason for reason in routing["reasons"]))
        self.advance("review")
        self.assertEqual(self.load()["reviews"], {"security": "pending"})

    def test_gate_fail_keeps_the_normal_next_round_without_reviewers(self):
        self.reach_gate(**{"src/auth/login.py": "def login(): pass\n"})
        (self.jobs / "round-1" / "checks.md").write_text(
            f"GATE: FAIL\nCOMMIT: {self.head()}\n")
        with self.assertRaisesRegex(job.Refused, "the gate didn't pass"):
            self.advance("review")
        before = json.dumps(self.load()["agents"])
        self.advance("build")
        saved = self.load()
        self.assertEqual(saved["round"], 2)
        self.assertEqual(saved["reviews"], {})
        self.assertEqual(json.dumps(saved["agents"]), before)

    def test_repeated_routing_for_the_same_round_and_commit_is_idempotent(self):
        self.reach_gate(**{"src/auth/login.py": "def login(): pass\n",
                           "db/migrations/001.sql": "-- migration\n"})
        self.route_paths()
        first = self.load()["agents"]
        self.route_paths()
        second = self.load()["agents"]
        self.assertEqual(first, second)
        routing = second["routing"]
        self.assertEqual(routing["changed_paths"], ["db/migrations/001.sql",
                                                   "src/auth/login.py"])
        self.assertEqual(routing["final_reviewers"], ["security"])
        self.assertEqual(len(routing["reasons"]), len(set(routing["reasons"])))

    def test_new_round_reroutes_and_drops_stale_evidence(self):
        self.reach_gate(**{"src/auth/login.py": "def login(): pass\n"})
        self.route_paths()
        self.advance("review")
        (self.jobs / "round-1" / "review-security.md").write_text(
            "VERDICT: CHANGES\n\nPlease widen coverage.\n")
        job.save(job.sync(self.load()))
        self.advance("build")
        self.assertEqual(self.load()["round"], 2)
        self.remove("src/auth/login.py")
        self.commit("round 2 work", **{"src/components/Button.tsx": "<button />\n"})
        self.push()
        self.advance("gate")
        self.write_checks("PASS")
        with self.assertRaisesRegex(job.Refused, "path routing is stale"):
            self.advance("review")
        self.route_paths()
        saved = self.load()
        routing = saved["agents"]["routing"]
        self.assertEqual(routing["round"], 2)
        self.assertEqual(routing["commit"], self.head())
        self.assertEqual(routing["changed_paths"], ["src/components/Button.tsx"])
        self.assertEqual(set(saved["agents"]["reviewers"]), {"ui", "ux"})
        self.assertNotIn("src/auth", json.dumps(routing))
        self.assertTrue(any("src/components/**" in reason for reason in routing["reasons"]))
        self.advance("review")
        self.assertEqual(self.load()["reviews"], {"ui": "pending", "ux": "pending"})

    def test_review_retries_and_resumes_reuse_the_saved_map(self):
        self.reach_gate(**{"src/auth/login.py": "def login(): pass\n"})
        self.route_paths()
        self.advance("review")
        current = self.load()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            job.cmd_retry(current, "review", "security", "reviewer crashed")
        self.assertIn("1/3", output.getvalue())
        with self.assertRaisesRegex(job.Refused, "unknown reviewer"):
            job.cmd_retry(self.load(), "review", "code", "code crashed too")
        self.assertEqual(set(self.load()["agents"]["reviewers"]), {"security"})
        stderr = io.StringIO()  # stage is review now: rerouting is refused, map kept
        with self.assertRaises(SystemExit) as refused, contextlib.redirect_stderr(stderr):
            self.route_paths()
        self.assertEqual(refused.exception.code, 1)
        self.assertIn("gate", stderr.getvalue())
        self.assertEqual(set(self.load()["agents"]["reviewers"]), {"security"})

    def test_malformed_rules_fail_without_corrupting_state(self):
        self.reach_gate(**{"src/auth/login.py": "def login(): pass\n"})
        before = (self.jobs / "job.json").read_bytes()
        for bad in ({"src/**": "security"}, {"src/**": []}, {"src/**": ["cod3"]},
                    {"": ["security"]}, {"src/**": ["security", "security"]}):
            with self.subTest(bad=bad):
                self.config["path_reviewers"] = bad
                stderr = io.StringIO()
                with self.assertRaises(SystemExit) as refused, \
                        contextlib.redirect_stderr(stderr):
                    self.route_paths()
                self.assertEqual(refused.exception.code, 1)
                self.assertIn("path_reviewers", stderr.getvalue())
                with self.assertRaisesRegex(job.Refused, "path_reviewers"):
                    self.advance("review")
                self.assertEqual((self.jobs / "job.json").read_bytes(), before)
        self.assertEqual(self.load()["reviews"], {})
        self.assertEqual(self.load()["stage"], "gate")
        self.assertEqual(set(self.load()["agents"]["reviewers"]), {"code"})

    def test_route_paths_needs_a_ready_build_in_gate(self):
        self.save()
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as refused, contextlib.redirect_stderr(stderr):
            self.route_paths()
        self.assertEqual(refused.exception.code, 1)
        self.assertIn("gate", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
