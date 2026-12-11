import importlib.util
from importlib.machinery import SourceFileLoader
import json
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
METRICS_PATH = ROOT / "factory" / "bin" / "metrics"
LOADER = SourceFileLoader("factory_metrics", str(METRICS_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
metrics = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(metrics)


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()

    def add_job(self, job_id, job, decision=None, feedback=0):
        directory = self.jobs / job_id
        directory.mkdir()
        (directory / "job.json").write_text(json.dumps(job), encoding="utf-8")
        if decision is not None:
            (directory / "decision.md").write_text(decision, encoding="utf-8")
        for index in range(feedback):
            (directory / f"feedback-{index}.md").write_text("feedback", encoding="utf-8")
        return directory

    def snapshot(self, now="2026-01-03T12:00:00Z"):
        return metrics.build_snapshot(self.jobs, now)

    def period(self, records, label):
        return next(record for record in records if record["period"] == label)

    def reset_jobs(self):
        shutil.rmtree(self.jobs)
        self.jobs.mkdir()

    def write_scores(self, job_id, document, raw=None):
        path = self.jobs / job_id / "scores.json"
        path.write_text(raw if raw is not None else json.dumps(document), encoding="utf-8")

    def test_throughput_outcomes_and_iso_boundaries(self):
        self.add_job("cross-week", {
            "stage": "merged", "started": "2025-12-31T23:30:00Z", "ended": "2026-01-05T00:15:00Z"
        })
        self.add_job("new-year", {
            "stage": "rejected", "started": "2025-12-31T23:30:00-01:00", "ended": "2026-01-01T23:59:59Z"
        })
        self.add_job("active", {"stage": "build", "started": "2025-12-30T12:00:00Z"})
        self.add_job("waiting", {
            "stage": "needs-info", "started": "2026-01-01T08:00:00Z", "ended": "2026-01-01T09:00:00Z"
        })
        self.add_job("merged-legacy", {"stage": "merged"})
        self.add_job("rejected-bad-time", {
            "stage": "rejected", "started": "2026-01-02T00:00:00Z", "ended": "not-a-time"
        })

        result = self.snapshot()
        self.assertEqual(result["throughput"]["all_time"], {"started": 5, "completed": 2})
        self.assertEqual(result["outcomes"]["all_time"]["merged"], 2)
        self.assertEqual(result["outcomes"]["all_time"]["rejected"], 2)
        self.assertEqual(result["outcomes"]["all_time"]["merged_rate"], {
            "numerator": 2, "denominator": 4, "value": 0.5
        })
        self.assertEqual(result["coverage"]["outcome_completion"], {
            "terminal_jobs": 4, "eligible": 2, "excluded": 2
        })

        days = {item["period"]: item for item in result["throughput"]["by_day"]}
        self.assertEqual(days["2025-12-30"], {"period": "2025-12-30", "started": 1, "completed": 0})
        self.assertEqual(days["2025-12-31"], {"period": "2025-12-31", "started": 1, "completed": 0})
        self.assertEqual(days["2026-01-01"], {"period": "2026-01-01", "started": 2, "completed": 1})
        self.assertEqual(days["2026-01-02"], {"period": "2026-01-02", "started": 1, "completed": 0})
        self.assertEqual(days["2026-01-05"], {"period": "2026-01-05", "started": 0, "completed": 1})

        first = self.period(result["throughput"]["by_week"], "2026-W01")
        self.assertEqual((first["started"], first["completed"]), (5, 1))
        self.assertEqual((first["week_start"], first["week_end"]), ("2025-12-29", "2026-01-04"))
        second = self.period(result["throughput"]["by_week"], "2026-W02")
        self.assertEqual((second["started"], second["completed"]), (0, 1))
        self.assertEqual(self.period(result["outcomes"]["by_week"], "2026-W01")["rejected"], 1)
        self.assertEqual(self.period(result["outcomes"]["by_week"], "2026-W02")["merged"], 1)

        current = result["current_week"]
        self.assertEqual(current["period"], "2026-W01")
        self.assertEqual(current["throughput"], {"started": 5, "completed": 1})
        self.assertEqual(current["outcomes"]["rejected"], 1)
        self.assertEqual(current["outcomes"]["merged_rate"]["value"], 0.0)
        self.assertEqual(current["outcomes"]["merged_rate"]["denominator"], 1)

    def test_no_change_is_a_terminal_non_merged_outcome(self):
        self.add_job("no-change", {
            "stage": "no-change", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z"
        })
        self.add_job("merged", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z"
        })

        result = self.snapshot()
        outcomes = result["outcomes"]["all_time"]
        self.assertEqual(outcomes["merged"], 1)
        self.assertEqual(outcomes["rejected"], 1)
        self.assertEqual(outcomes["terminal"], 2)
        self.assertEqual(result["coverage"]["outcome_completion"], {
            "terminal_jobs": 2, "eligible": 2, "excluded": 0
        })
        week = self.period(result["outcomes"]["by_week"], "2026-W01")
        self.assertEqual((week["merged"], week["rejected"]), (1, 1))

    def test_cost_by_complexity_zero_partial_unknown_and_invalid(self):
        self.add_job("low-zero", {
            "stage": "build", "started": "2026-01-01T00:00:00Z", "cost_usd": 0,
            "intake": {"complexity": "low"}
        })
        self.add_job("medium-positive", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z",
            "cost_usd": 2.5, "intake": {"complexity": "medium"}
        })
        self.add_job("high-positive", {
            "stage": "rejected", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z",
            "cost_usd": 4, "intake": {"complexity": "high"}
        })
        self.add_job("unknown-null", {
            "stage": "build", "started": "2026-01-01T00:00:00Z", "cost_usd": 1.5,
            "intake": {"complexity": None}
        })
        self.add_job("unknown-missing", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z",
            "cost_usd": 2.5
        })
        self.add_job("missing-cost", {"stage": "build", "intake": {"complexity": "medium"}})
        self.add_job("negative-cost", {"stage": "build", "cost_usd": -1, "intake": {"complexity": "low"}})
        self.add_job("string-cost", {"stage": "build", "cost_usd": "3", "intake": {"complexity": None}})

        result = self.snapshot()
        groups = result["cost_by_complexity"]["all_time"]["groups"]
        self.assertEqual(groups["low"], {
            "eligible_jobs": 1, "partial_jobs": 1, "total_usd": 0.0, "mean_usd": 0.0
        })
        self.assertEqual(groups["medium"]["total_usd"], 2.5)
        self.assertEqual(groups["medium"]["mean_usd"], 2.5)
        self.assertEqual(groups["high"]["total_usd"], 4.0)
        self.assertEqual(groups["unknown"], {
            "eligible_jobs": 2, "partial_jobs": 1, "total_usd": 4.0, "mean_usd": 2.0
        })
        self.assertEqual(result["coverage"]["cost"], {"eligible": 5, "excluded": 3})
        self.assertEqual(result["coverage"]["complexity"]["unknown"], 3)
        self.assertTrue(result["cost_by_complexity"]["all_time"]["active_costs_are_partial"])
        weekly = self.period(result["cost_by_complexity"]["by_week"], "2026-W01")
        self.assertEqual(weekly["groups"]["unknown"]["total_usd"], 4.0)

    def test_intervention_is_deduplicated_union_not_waiting_or_approval(self):
        jobs = [
            ("current", {"stage": "needs-human", "started": "2026-01-01T00:00:00Z"}),
            ("decision", {"stage": "approve", "started": "2026-01-01T00:00:00Z"}),
            ("feedback", {"stage": "build", "started": "2026-01-01T00:00:00Z"}),
            ("approve", {"stage": "approve", "started": "2026-01-01T00:00:00Z"}),
            ("needs-info", {"stage": "needs-info", "started": "2026-01-01T00:00:00Z"}),
            ("no-started", {"stage": "needs-human"}),
        ]
        for job_id, job in jobs:
            self.add_job(job_id, job)
        (self.jobs / "decision" / "decision.md").write_text("ESCALATE\nneeds review", encoding="utf-8")
        (self.jobs / "feedback" / "feedback-1.md").write_text("one", encoding="utf-8")
        (self.jobs / "feedback" / "feedback-2.md").write_text("two", encoding="utf-8")
        (self.jobs / "approve" / "decision.md").write_text("APPROVE\n", encoding="utf-8")

        result = self.snapshot()
        all_time = result["intervention"]["all_time"]
        self.assertEqual(all_time["interventions"], 4)
        self.assertEqual(all_time["retained_jobs"], 6)
        self.assertEqual(all_time["rate"], {"numerator": 4, "denominator": 6, "value": 4 / 6})
        week = self.period(result["intervention"]["by_week"], "2026-W01")
        self.assertEqual(week["interventions"], 3)
        self.assertEqual(week["retained_jobs"], 5)
        self.assertNotIn("prediction", all_time["basis"].lower())

    def test_round_distribution_and_independent_exclusions(self):
        valid = [("zero", 0), ("one", 1), ("many", 4), ("no-start", 2)]
        for job_id, value in valid:
            job = {"stage": "build", "round": value, "started": "2026-01-01T00:00:00Z"}
            if job_id == "no-start":
                del job["started"]
            self.add_job(job_id, job)
        invalid = [("negative", -1), ("float", 1.5), ("string", "2"), ("boolean", True), ("missing", None)]
        for job_id, value in invalid:
            job = {"stage": "build", "started": "2026-01-01T00:00:00Z"}
            if job_id != "missing":
                job["round"] = value
            self.add_job(job_id, job)

        result = self.snapshot()
        rounds = result["rounds"]["all_time"]
        self.assertEqual(rounds["distribution"], {"0": 1, "1": 1, "2": 1, "4": 1})
        self.assertEqual(rounds["eligible_jobs"], 4)
        self.assertEqual(rounds["unknown_rounds"], 5)
        self.assertEqual(result["coverage"]["round"], {"eligible": 4, "excluded": 5, "unknown": 5})
        week = self.period(result["rounds"]["by_week"], "2026-W01")
        self.assertEqual(week["distribution"], {"0": 1, "1": 1, "4": 1})
        self.assertEqual(week["unknown_rounds"], 5)

    def test_unit_economics_mixed_outcomes_and_durations(self):
        self.add_job("merged-timed", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z",
            "cost_usd": 6,
        })
        self.add_job("merged-untimed", {
            "stage": "merged", "started": "2026-01-01T06:00:00Z", "cost_usd": 4,
        })
        self.add_job("active", {"stage": "build", "started": "2026-01-01T00:00:00Z", "cost_usd": 2})
        self.add_job("rejected", {
            "stage": "rejected", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T12:00:00Z",
            "cost_usd": 8,
        })
        self.add_job("merged-legacy", {"stage": "merged"})

        result = self.snapshot()
        all_time = result["unit_economics"]["all_time"]
        self.assertEqual(all_time["merged_jobs"], 3)
        self.assertEqual(all_time["total_cost_usd"], 20.0)
        self.assertEqual(all_time["cost_eligible_jobs"], 4)
        self.assertEqual(all_time["cost_per_merged_pr"], 20.0 / 3)
        self.assertEqual(all_time["prs_per_1k_usd"], 1000 * 3 / 20.0)
        self.assertEqual(all_time["timed_merged_jobs"], 1)
        self.assertEqual(all_time["agent_hours"], 24.0)
        self.assertEqual(all_time["agent_hours_per_merged_pr"], 24.0)
        self.assertIn("whole-pipeline", all_time["basis"])
        self.assertIn("partial active or waiting", all_time["basis"])
        self.assertIn("wall-clock", all_time["basis"])
        self.assertIn("not summed session time", all_time["basis"])

        week = self.period(result["unit_economics"]["by_week"], "2026-W01")
        self.assertEqual(week["merged_jobs"], 2)
        self.assertEqual(week["total_cost_usd"], 20.0)
        self.assertEqual(week["cost_eligible_jobs"], 4)
        self.assertEqual(week["cost_per_merged_pr"], 10.0)
        self.assertEqual(week["prs_per_1k_usd"], 100.0)
        self.assertEqual(week["timed_merged_jobs"], 1)
        self.assertEqual(week["agent_hours"], 24.0)
        self.assertEqual(week["agent_hours_per_merged_pr"], 24.0)
        self.assertEqual((week["week_start"], week["week_end"]), ("2025-12-29", "2026-01-04"))
        self.assertEqual(len(result["unit_economics"]["by_week"]), 1)

    def test_unit_economics_null_and_zero_rules(self):
        self.add_job("active", {"stage": "build", "started": "2026-01-01T00:00:00Z", "cost_usd": 5})
        all_time = self.snapshot()["unit_economics"]["all_time"]
        self.assertIsNone(all_time["cost_per_merged_pr"])
        self.assertIsNone(all_time["prs_per_1k_usd"])
        self.assertIsNone(all_time["agent_hours_per_merged_pr"])
        self.assertEqual(all_time["merged_jobs"], 0)
        self.assertEqual(all_time["total_cost_usd"], 5.0)
        self.assertEqual(all_time["timed_merged_jobs"], 0)
        self.assertEqual(all_time["agent_hours"], 0.0)

        self.reset_jobs()
        self.add_job("merged-no-cost", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z"
        })
        all_time = self.snapshot()["unit_economics"]["all_time"]
        self.assertIsNone(all_time["cost_per_merged_pr"])
        self.assertIsNone(all_time["prs_per_1k_usd"])
        self.assertEqual(all_time["cost_eligible_jobs"], 0)
        self.assertEqual(all_time["agent_hours_per_merged_pr"], 24.0)

        self.reset_jobs()
        self.add_job("merged-zero-cost", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z",
            "cost_usd": 0,
        })
        all_time = self.snapshot()["unit_economics"]["all_time"]
        self.assertEqual(all_time["cost_per_merged_pr"], 0.0)
        self.assertIsNot(all_time["cost_per_merged_pr"], None)
        self.assertIsNone(all_time["prs_per_1k_usd"])

        self.reset_jobs()
        self.add_job("merged-untimed", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "cost_usd": 3
        })
        all_time = self.snapshot()["unit_economics"]["all_time"]
        self.assertEqual(all_time["cost_per_merged_pr"], 3.0)
        self.assertEqual(all_time["timed_merged_jobs"], 0)
        self.assertIsNone(all_time["agent_hours_per_merged_pr"])

        self.reset_jobs()
        result = self.snapshot()
        self.assertIsNone(result["unit_economics"]["all_time"]["cost_per_merged_pr"])
        self.assertIsNone(result["unit_economics"]["all_time"]["prs_per_1k_usd"])
        self.assertIsNone(result["unit_economics"]["all_time"]["agent_hours_per_merged_pr"])
        self.assertEqual(result["scoring"]["all_time"]["scored_jobs"], 0)
        self.assertEqual(result["scoring"]["all_time"]["rubrics"], {})
        self.assertEqual(result["scoring"]["by_week"], [])
        for section in ("throughput", "outcomes", "cost_by_complexity", "intervention", "rounds",
                        "unit_economics", "scoring"):
            self.assertIn(section, result)
            self.assertIn("all_time", result[section])
            self.assertIn("by_week", result[section])

    def test_rounds_mean_round(self):
        for job_id, value in [("zero", 0), ("one-a", 1), ("one-b", 1), ("four", 4)]:
            self.add_job(job_id, {"stage": "build", "started": "2026-01-01T00:00:00Z", "round": value})
        result = self.snapshot()
        self.assertEqual(result["rounds"]["all_time"]["mean_round"], 1.5)
        self.assertEqual(self.period(result["rounds"]["by_week"], "2026-W01")["mean_round"], 1.5)
        self.assertEqual(result["current_week"]["rounds"]["mean_round"], 1.5)

        self.reset_jobs()
        self.add_job("invalid", {"stage": "build", "started": "2026-01-01T00:00:00Z", "round": -1})
        result = self.snapshot()
        self.assertEqual(result["rounds"]["all_time"]["eligible_jobs"], 0)
        self.assertIsNone(result["rounds"]["all_time"]["mean_round"])
        self.assertIsNone(result["current_week"]["rounds"]["mean_round"])

    def test_scoring_per_rubric_aggregates_warnings_and_coverage(self):
        entry = lambda passed, score: {"score": score, "threshold": 0.8, "passed": passed,
                                       "rationale": "ok", "evidence": [], "model": "judge",
                                       "scored_at": "2026-01-03T00:00:00Z"}
        self.add_job("scored-mixed", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z"
        })
        self.write_scores("scored-mixed", {
            "job_id": "scored-mixed", "issue": 61, "scored_at": "2026-01-03T00:00:00Z",
            "scores": {"efficiency": entry(True, 0.9), "test-quality": entry(False, 0.4)},
        })
        self.add_job("scored-efficiency", {"stage": "merged", "started": "2026-01-01T12:00:00Z"})
        self.write_scores("scored-efficiency", {
            "job_id": "scored-efficiency", "issue": 61, "scored_at": "2026-01-03T00:00:00Z",
            "scores": {"efficiency": entry(True, 1.0)},
        })
        self.add_job("no-scores", {"stage": "merged", "started": "2026-01-01T00:00:00Z"})
        self.add_job("malformed-scores", {"stage": "build", "started": "2026-01-01T00:00:00Z"})
        self.write_scores("malformed-scores", None, raw="{")
        self.add_job("missing-boolean", {"stage": "build", "started": "2026-01-01T00:00:00Z"})
        self.write_scores("missing-boolean", {"scores": {"efficiency": {"score": 0.5}}})
        for index in range(metrics.MAX_WARNING_JOB_IDS + 2):
            self.add_job(f"unscored-{index:02d}", {"stage": "build", "started": "2026-01-01T00:00:00Z"})

        result = self.snapshot()
        scoring = result["scoring"]["all_time"]
        self.assertEqual(scoring["scored_jobs"], 2)
        self.assertEqual(scoring["rubrics"]["efficiency"], {
            "passed": 2, "scored": 2, "rate": {"numerator": 2, "denominator": 2, "value": 1.0},
        })
        self.assertEqual(scoring["rubrics"]["test-quality"], {
            "passed": 0, "scored": 1, "rate": {"numerator": 0, "denominator": 1, "value": 0.0},
        })
        self.assertIn("unscored jobs are excluded", scoring["basis"])
        self.assertEqual(len(result["scoring"]["by_week"]), 1)
        week = self.period(result["scoring"]["by_week"], "2026-W01")
        self.assertEqual(week["scored_jobs"], 2)
        self.assertEqual(week["rubrics"]["efficiency"]["scored"], 2)
        self.assertEqual(week["rubrics"]["test-quality"]["passed"], 0)
        self.assertEqual(result["coverage"]["scoring"], {"eligible": 2, "excluded": 25})
        unscored = next(w for w in result["warnings"] if w["code"] == "unscored_jobs")
        self.assertEqual(unscored["excluded_jobs"], 25)
        self.assertEqual(len(unscored["job_ids"]), metrics.MAX_WARNING_JOB_IDS)
        self.assertEqual(unscored["omitted_job_ids"], 5)
        for job_id in ("no-scores", "malformed-scores", "missing-boolean"):
            self.assertIn(job_id, unscored["job_ids"])
        self.assertNotIn("scored-mixed", unscored["job_ids"])

    def test_legacy_merged_job_stays_all_time_only(self):
        self.add_job("legacy-merged", {"stage": "merged"})
        self.add_job("scored-legacy", {"stage": "merged"})
        self.write_scores("scored-legacy", {
            "job_id": "scored-legacy", "issue": 61, "scored_at": "2026-01-03T00:00:00Z",
            "scores": {"efficiency": {"score": 0.9, "threshold": 0.8, "passed": True,
                                      "rationale": "ok", "evidence": [], "model": "judge",
                                      "scored_at": "2026-01-03T00:00:00Z"}},
        })

        result = self.snapshot()
        unit = result["unit_economics"]
        self.assertEqual(unit["all_time"]["merged_jobs"], 2)
        self.assertEqual(unit["all_time"]["cost_eligible_jobs"], 0)
        self.assertIsNone(unit["all_time"]["cost_per_merged_pr"])
        self.assertIsNone(unit["all_time"]["prs_per_1k_usd"])
        self.assertEqual(unit["all_time"]["timed_merged_jobs"], 0)
        self.assertIsNone(unit["all_time"]["agent_hours_per_merged_pr"])
        self.assertEqual(unit["by_week"], [])
        scoring = result["scoring"]
        self.assertEqual(scoring["all_time"]["scored_jobs"], 1)
        self.assertEqual(scoring["all_time"]["rubrics"]["efficiency"]["passed"], 1)
        self.assertEqual(scoring["by_week"], [])
        self.assertEqual(result["coverage"]["scoring"], {"eligible": 1, "excluded": 1})
        self.assertIsNone(result["current_week"]["rounds"]["mean_round"])
        self.assertEqual({w["code"] for w in result["warnings"]}, {
            "invalid_started", "terminal_without_ended", "invalid_cost", "invalid_round",
            "unscored_jobs", "unreadable_evidence",
        })
        unscored = next(w for w in result["warnings"] if w["code"] == "unscored_jobs")
        self.assertEqual(unscored["job_ids"], ["legacy-merged"])

    def test_empty_and_zero_denominators_are_null_without_synthetic_trends(self):
        result = self.snapshot()
        self.assertEqual(result["source"]["discovered_jobs"], 0)
        self.assertEqual(result["throughput"]["by_day"], [])
        self.assertEqual(result["throughput"]["by_week"], [])
        self.assertEqual(result["outcomes"]["by_week"], [])
        self.assertIsNone(result["outcomes"]["all_time"]["merged_rate"]["value"])
        self.assertIsNone(result["intervention"]["all_time"]["rate"]["value"])
        for group in result["cost_by_complexity"]["all_time"]["groups"].values():
            self.assertIsNone(group["mean_usd"])
        self.assertEqual(result["current_week"]["throughput"], {"started": 0, "completed": 0})
        self.assertEqual(result["current_week"]["outcomes"]["terminal"], 0)

    def test_malformed_jobs_are_bounded_warnings_and_healthy_jobs_survive(self):
        self.add_job("healthy", {"stage": "merged", "started": "2026-01-01T00:00:00Z", "round": 0})
        (self.jobs / "bad-json").mkdir()
        (self.jobs / "bad-json" / "job.json").write_text("{", encoding="utf-8")
        (self.jobs / "not-object").mkdir()
        (self.jobs / "not-object" / "job.json").write_text("[]", encoding="utf-8")
        for index in range(metrics.MAX_WARNING_JOB_IDS + 2):
            self.add_job(f"bad-round-{index:02d}", {"round": -1})

        result = self.snapshot()
        self.assertEqual(result["source"], {
            "jobs_dir": str(self.jobs.resolve()), "discovered_jobs": 25,
            "readable_jobs": 23, "skipped_jobs": 2,
        })
        unreadable = next(w for w in result["warnings"] if w["code"] == "unreadable_jobs")
        self.assertEqual(unreadable["job_ids"], ["bad-json", "not-object"])
        rounds = next(w for w in result["warnings"] if w["code"] == "invalid_round")
        self.assertEqual(len(rounds["job_ids"]), metrics.MAX_WARNING_JOB_IDS)
        self.assertEqual(rounds["omitted_job_ids"], 2)
        self.assertEqual(result["outcomes"]["all_time"]["merged"], 1)

    def test_cli_is_atomic_deterministic_and_cwd_independent(self):
        self.add_job("healthy", {
            "stage": "merged", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-02T00:00:00Z",
            "cost_usd": 0, "round": 1, "intake": {"complexity": "low"},
        })
        (self.jobs / "malformed").mkdir()
        (self.jobs / "malformed" / "job.json").write_text("not json", encoding="utf-8")
        output_dir = self.root / "output"
        output_dir.mkdir()
        output = output_dir / "metrics.json"
        command = [
            str(METRICS_PATH), "--jobs-dir", str(self.jobs), "--output", str(output),
            "--now", "2026-01-01T00:00:00Z",
        ]
        first = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual([path.name for path in output_dir.iterdir()], ["metrics.json"])
        original = output.read_bytes()
        parsed = json.loads(original)
        self.assertEqual(parsed["schema_version"], 1)
        self.assertEqual(parsed["generated_at"], "2026-01-01T00:00:00Z")
        self.assertIn("coverage", parsed)
        self.assertIn("current_week", parsed)

        second = subprocess.run(command, cwd=Path("/"), capture_output=True, text=True)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(output.read_bytes(), original)
        changed = subprocess.run(command[:-1] + ["2026-01-01T00:00:01Z"], capture_output=True, text=True)
        self.assertEqual(changed.returncode, 0, changed.stderr)
        later = json.loads(output.read_text())
        self.assertEqual(later["generated_at"], "2026-01-01T00:00:01Z")
        self.assertEqual({k: v for k, v in later.items() if k != "generated_at"},
                         {k: v for k, v in parsed.items() if k != "generated_at"})
        self.assertEqual([path.name for path in output_dir.iterdir()], ["metrics.json"])


if __name__ == "__main__":
    unittest.main()
