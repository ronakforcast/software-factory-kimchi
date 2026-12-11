import csv
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from factory.tests.test_metrics import metrics


ROOT = Path(__file__).resolve().parents[2]
ANALYTICS = (ROOT / "factory" / "analytics.js").read_text(encoding="utf-8")


class AnalyticsDashboardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.jobs = Path(self.temporary.name) / "jobs"
        self.jobs.mkdir()

    def add_job(self, job_id, stage="build", started="2026-01-01T00:00:00Z", ended=None,
                cost=None, complexity="low", intervention=False, rounds=1, scores=None):
        directory = self.jobs / job_id
        directory.mkdir()
        job = {
            "stage": stage,
            "started": started,
            "round": rounds,
            "intake": {"complexity": complexity},
        }
        if ended is not None:
            job["ended"] = ended
        if cost is not None:
            job["cost_usd"] = cost
        if complexity is None:
            job["intake"]["complexity"] = None
        (directory / "job.json").write_text(json.dumps(job), encoding="utf-8")
        if intervention:
            (directory / "feedback-1.md").write_text("feedback", encoding="utf-8")
        if scores is not None:
            (directory / "scores.json").write_text(json.dumps(scores), encoding="utf-8")

    def clear_jobs(self):
        for path in sorted(self.jobs.iterdir(), reverse=True):
            for child in path.iterdir():
                child.unlink()
            path.rmdir()

    def run_node(self, checks):
        result = subprocess.run(["node", "-e", ANALYTICS + "\n" + checks], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def fixture_snapshots(self):
        self.add_job("a-cost", stage="merged", ended="2026-01-02T00:00:00Z", cost=10, intervention=True,
                     scores={"job_id": "a-cost", "issue": 61, "scored_at": "2026-01-03T00:00:00Z",
                             "scores": {"efficiency": {"score": 0.9, "threshold": 0.8, "passed": True}}})
        self.add_job("a-unknown", stage="merged", ended="2026-01-02T00:00:00Z", cost=4, complexity=None)
        for index in range(7):
            self.add_job(f"a-merged-{index}", stage="merged", ended="2026-01-02T00:00:00Z")
        self.add_job("a-scored", stage="merged", ended="2026-01-02T00:00:00Z", rounds=0,
                     scores={"job_id": "a-scored", "issue": 61, "scored_at": "2026-01-03T00:00:00Z",
                             "scores": {"efficiency": {"score": 0.3, "threshold": 0.8, "passed": False},
                                        "test-quality": {"score": 0.2, "threshold": 0.8, "passed": False}}})
        self.add_job("a-rejected", stage="rejected", ended="2026-01-02T00:00:00Z")
        first = metrics.build_snapshot(self.jobs, "2026-01-03T00:00:00Z")
        self.clear_jobs()
        self.add_job("b-merged", stage="merged", ended="2026-01-02T00:00:00Z", cost=2, rounds=4,
                     scores={"job_id": "b-merged", "issue": 61, "scored_at": "2026-01-03T01:00:00Z",
                             "scores": {"efficiency": {"score": 1.0, "threshold": 0.8, "passed": True},
                                        "test-quality": {"score": 1.0, "threshold": 0.8, "passed": True}}})
        self.add_job("b-cost-1", cost=2)
        self.add_job("b-cost-2", cost=2)
        self.add_job("b-human", stage="needs-human")
        second = metrics.build_snapshot(self.jobs, "2026-01-03T01:00:00Z")
        return first, second

    def test_combines_raw_counts_and_recomputes_rates_and_means(self):
        first, second = self.fixture_snapshots()
        checks = f'''
const assert = require('node:assert')
const first = {json.dumps(first)}
const second = {json.dumps(second)}
const combined = analyticsCombine([
  {{name: 'A', snapshot: analyticsValidateSnapshot(first)}},
  {{name: 'B', snapshot: analyticsValidateSnapshot(second)}},
], Date.parse('2026-01-03T02:00:00Z'))
assert.strictEqual(combined.outcomes.all_time.merged, 11)
assert.strictEqual(combined.outcomes.all_time.rejected, 1)
assert.strictEqual(combined.outcomes.all_time.merged_rate.value, 11 / 12)
assert.notStrictEqual(combined.outcomes.all_time.merged_rate.value, (10 / 11 + 1) / 2)
assert.strictEqual(combined.intervention.all_time.interventions, 2)
assert.strictEqual(combined.intervention.all_time.retained_jobs, 15)
assert.strictEqual(combined.intervention.all_time.rate.value, 2 / 15)
assert.notStrictEqual(combined.intervention.all_time.rate.value, (1 / 11 + 1 / 4) / 2)
assert.strictEqual(combined.cost_by_complexity.all_time.groups.low.eligible_jobs, 4)
assert.strictEqual(combined.cost_by_complexity.all_time.groups.low.total_usd, 16)
assert.strictEqual(combined.cost_by_complexity.all_time.groups.low.mean_usd, 4)
assert.strictEqual(combined.cost_by_complexity.all_time.groups.unknown.total_usd, 4)
assert.strictEqual(combined.generated_at, '2026-01-03T01:00:00Z')
assert.strictEqual(combined.current_week.period, '2026-W01')
assert.strictEqual(combined.current_week.throughput.started, 15)
assert.strictEqual(combined.current_week.throughput.completed, 12)
const incomplete = analyticsCombine([
  {{name: 'A', snapshot: first}},
  {{name: 'Offline', error: 'HTTP 404'}},
], Date.parse('2026-01-03T02:00:00Z'))
assert.strictEqual(incomplete.source.readable_jobs, first.source.readable_jobs)
assert.strictEqual(incomplete.source.available_snapshots, 1)
assert.strictEqual(incomplete.source.unavailable_sources, 1)
assert.strictEqual(incomplete.warnings[0].code, 'source_unavailable')
assert.match(incomplete.warnings[0].message, /not counted as zero/)
'''
        self.run_node(checks)

    def test_combines_unit_economics_scoring_and_mean_round(self):
        first, second = self.fixture_snapshots()
        checks = f'''
const assert = require('node:assert')
const first = {json.dumps(first)}
const second = {json.dumps(second)}
const combined = analyticsCombine([
  {{name: 'A', snapshot: analyticsValidateSnapshot(first)}},
  {{name: 'B', snapshot: analyticsValidateSnapshot(second)}},
], Date.parse('2026-01-03T02:00:00Z'))
const unit = combined.unit_economics.all_time
assert.strictEqual(unit.merged_jobs, 11)
assert.strictEqual(unit.total_cost_usd, 20)
assert.strictEqual(unit.cost_eligible_jobs, 5)
assert.strictEqual(unit.cost_per_merged_pr, 20 / 11)
assert.notStrictEqual(unit.cost_per_merged_pr, (first.unit_economics.all_time.cost_per_merged_pr + second.unit_economics.all_time.cost_per_merged_pr) / 2)
assert.strictEqual(unit.prs_per_1k_usd, 550)
assert.notStrictEqual(unit.prs_per_1k_usd, (first.unit_economics.all_time.prs_per_1k_usd + second.unit_economics.all_time.prs_per_1k_usd) / 2)
assert.strictEqual(unit.timed_merged_jobs, 11)
assert.strictEqual(unit.agent_hours, 264)
assert.strictEqual(unit.agent_hours_per_merged_pr, 24)
const scoring = combined.scoring.all_time
assert.strictEqual(scoring.scored_jobs, 3)
assert.deepStrictEqual(Object.keys(scoring.rubrics), ['efficiency', 'test-quality'])
assert.strictEqual(scoring.rubrics.efficiency.passed, 2)
assert.strictEqual(scoring.rubrics.efficiency.scored, 3)
assert.strictEqual(scoring.rubrics.efficiency.rate.value, 2 / 3)
assert.notStrictEqual(scoring.rubrics.efficiency.rate.value, (first.scoring.all_time.rubrics.efficiency.rate.value + second.scoring.all_time.rubrics.efficiency.rate.value) / 2)
assert.strictEqual(scoring.rubrics['test-quality'].passed, 1)
assert.strictEqual(scoring.rubrics['test-quality'].scored, 2)
assert.strictEqual(combined.rounds.all_time.mean_round, 17 / 15)
assert.notStrictEqual(combined.rounds.all_time.mean_round, (first.rounds.all_time.mean_round + second.rounds.all_time.mean_round) / 2)
assert.strictEqual(combined.current_week.rounds.mean_round, 17 / 15)
const weeklyScoring = combined.scoring.by_week.find((record) => record.period === '2026-W01')
assert.strictEqual(weeklyScoring.scored_jobs, 3)
const weeklyUnit = combined.unit_economics.by_week.find((record) => record.period === '2026-W01')
assert.strictEqual(weeklyUnit.merged_jobs, 11)
const stripped = JSON.parse(JSON.stringify(first))
delete stripped.unit_economics
delete stripped.scoring
delete stripped.coverage.scoring
analyticsValidateSnapshot(stripped)
const legacyCombined = analyticsCombine([
  {{name: 'old', snapshot: stripped}},
  {{name: 'B', snapshot: second}},
], Date.parse('2026-01-03T02:00:00Z'))
assert.strictEqual(legacyCombined.unit_economics.all_time.merged_jobs, 1)
assert.strictEqual(legacyCombined.unit_economics.all_time.total_cost_usd, 6)
assert.strictEqual(legacyCombined.scoring.all_time.scored_jobs, 1)
assert.strictEqual(legacyCombined.coverage.scoring.eligible, 1)
const onlyLegacy = analyticsCombine([{{name: 'old', snapshot: stripped}}], Date.parse('2026-01-03T02:00:00Z'))
assert.strictEqual(onlyLegacy.unit_economics.all_time.merged_jobs, 0)
assert.strictEqual(onlyLegacy.unit_economics.all_time.cost_per_merged_pr, null)
assert.strictEqual(onlyLegacy.scoring.all_time.scored_jobs, 0)
assert.deepStrictEqual(onlyLegacy.scoring.all_time.rubrics, {{}})
'''
        self.run_node(checks)

    def test_render_and_csv_unit_economics_and_scoring(self):
        first, second = self.fixture_snapshots()
        self.clear_jobs()
        self.add_job("waiting", stage="build", started="2025-12-30T00:00:00Z", cost=5)
        quiet = metrics.build_snapshot(self.jobs, "2025-12-31T00:00:00Z")
        checks = f'''
const assert = require('node:assert')
const combined = analyticsCombine([
  {{name: 'A', snapshot: analyticsValidateSnapshot({json.dumps(first)})}},
  {{name: 'B', snapshot: analyticsValidateSnapshot({json.dumps(second)})}},
], Date.parse('2026-01-03T02:00:00Z'))
const html = analyticsRender(combined)
if (!html.includes('Cost per merged PR') || !html.includes('PRs per $1K') ||
    !html.includes('Agent-hours per merged PR') ||
    !html.includes('Weekly started cohorts: unit economics')) throw new Error('missing unit economics tables')
if (!html.includes('All-time scorer pass rates') || !html.includes('Weekly started cohorts: scorer pass rates')) {{
  throw new Error('missing scoring tables')
}}
if (!html.includes('wall-clock')) throw new Error('missing basis note')
const quietCombined = analyticsCombine([
  {{name: 'quiet', snapshot: analyticsValidateSnapshot({json.dumps(quiet)})}},
], Date.parse('2025-12-31T02:00:00Z'))
const quietHtml = analyticsRender(quietCombined)
if (quietHtml.includes('All-time scorer pass rates') || quietHtml.includes('Weekly started cohorts: scorer pass rates')) {{
  throw new Error('scoring sections must be omitted without scores')
}}
if (!quietHtml.includes('Cost per merged PR')) throw new Error('unit economics must always render')
const start = quietHtml.indexOf('All-time unit economics')
const end = quietHtml.indexOf('Data coverage and exclusions')
if (start < 0 || end <= start) throw new Error('cannot locate the all-time unit economics table')
const unitTable = quietHtml.slice(start, end)
if (unitTable.indexOf('—') < 0) throw new Error('null unit economics must render as an em dash')
if (!unitTable.includes('$5.00')) throw new Error('total cost must render')
const rows = analyticsCsvRows(combined)
const sections = new Set(rows.map((row) => row.section))
for (const section of ['unit_economics_all_time', 'unit_economics_by_week', 'scoring_all_time', 'scoring_by_week']) {{
  if (!sections.has(section)) throw new Error('missing CSV section ' + section)
}}
const meanRound = rows.find((row) => row.section === 'rounds_all_time' && row.metric === 'mean_round')
if (!meanRound || meanRound.value !== 17 / 15) throw new Error('missing mean_round CSV row')
const rubricRow = rows.find((row) => row.section === 'scoring_all_time' && row.group === 'rubric:efficiency' && row.metric === 'rate.value')
if (!rubricRow || rubricRow.value !== 2 / 3) throw new Error('missing rubric CSV row')
const groups = rows.filter((row) => row.section === 'scoring_by_week').map((row) => row.group)
if (!groups.includes('rubric:test-quality')) throw new Error('rubric names must appear in the group column')
const quietRows = analyticsCsvRows(quietCombined)
const nullCell = quietRows.find((row) => row.section === 'unit_economics_all_time' && row.metric === 'cost_per_merged_pr')
if (!nullCell || nullCell.value !== null) throw new Error('null unit economics must export as null')
const weeklyNull = quietRows.find((row) => row.section === 'unit_economics_by_week' && row.metric === 'prs_per_1k_usd')
if (!weeklyNull || weeklyNull.value !== null) throw new Error('weekly null unit economics must export as null')
process.stdout.write(JSON.stringify({{csv: analyticsCsv(combined), quietCsv: analyticsCsv(quietCombined)}}))
'''
        output = json.loads(self.run_node(checks))
        records = list(csv.reader(io.StringIO(output["csv"], newline="")))
        self.assertEqual(records[0], ["source", "section", "period", "group", "metric", "value"])
        self.assertTrue(all(len(record) == 6 for record in records))
        unit_rows = [record for record in records if record[1] == "unit_economics_all_time"]
        self.assertTrue({"merged_jobs", "total_cost_usd", "cost_eligible_jobs", "cost_per_merged_pr",
                         "prs_per_1k_usd", "timed_merged_jobs", "agent_hours",
                         "agent_hours_per_merged_pr"}.issubset({record[4] for record in unit_rows}))
        cost_row = next(record for record in unit_rows if record[4] == "cost_per_merged_pr")
        self.assertEqual(float(cost_row[5]), 20 / 11)
        quiet_records = list(csv.reader(io.StringIO(output["quietCsv"], newline="")))
        self.assertEqual(
            [record for record in quiet_records
             if record[1] == "unit_economics_all_time" and record[4] == "cost_per_merged_pr"],
            [["combined", "unit_economics_all_time", "all_time", "combined", "cost_per_merged_pr", ""]])

    def test_render_json_csv_quoting_nulls_and_all_sections(self):
        first, second = self.fixture_snapshots()
        source_name = 'Alpha,"quoted"\r\nRepo'
        checks = f'''
const combined = analyticsCombine([
  {{name: {json.dumps(source_name)}, snapshot: {json.dumps(first)}}},
  {{name: 'B', snapshot: {json.dumps(second)}}},
  {{name: '<img src=x>', error: 'HTTP 404'}},
], Date.parse('2026-01-03T02:00:00Z'))
const html = analyticsRender(combined)
if (!html.includes('Current ISO week') || !html.includes('Daily issue-processing events') ||
    !html.includes('Weekly outcomes') || !html.includes('All-time cumulative cost') ||
    !html.includes('Weekly started cohorts: recorded rounds') ||
    !html.includes('Snapshot sources') || !html.includes('2026-01-03T01:00:00Z')) throw new Error('missing rendered analytics')
if (html.includes('<img src=x>')) throw new Error('unescaped source')
const nullMean = analyticsCsvRows(combined).find((row) => row.group === 'high' && row.metric === 'mean_usd')
if (!nullMean || nullMean.value !== null) throw new Error('expected null high-complexity mean')
process.stdout.write(JSON.stringify({{csv: analyticsCsv(combined), json: JSON.stringify(combined), html}}))
'''
        output = json.loads(self.run_node(checks))
        combined = json.loads(output["json"])
        self.assertEqual(combined["sources"][0]["name"], source_name)
        self.assertIn("&lt;img src=x&gt;", output["html"])
        records = list(csv.reader(io.StringIO(output["csv"], newline="")))
        self.assertEqual(records[0], ["source", "section", "period", "group", "metric", "value"])
        self.assertTrue(all(len(record) == 6 for record in records))
        self.assertIn([source_name, "source", "", "snapshot", "generated_at", "2026-01-03T00:00:00Z"], records)
        null_cells = [record for record in records if record[2:] == ["all_time", "high", "mean_usd", ""]]
        self.assertTrue(null_cells)
        sections = {record[1] for record in records[1:]}
        self.assertTrue({
            "source", "coverage", "warning", "throughput_by_day", "throughput_by_week",
            "outcomes_all_time", "outcomes_by_week", "cost_by_complexity_all_time",
            "cost_by_complexity_by_week", "intervention_all_time", "intervention_by_week",
            "rounds_all_time", "rounds_by_week", "current_week_throughput",
            "current_week_outcomes", "current_week_cost", "current_week_intervention",
            "current_week_rounds",
        }.issubset(sections))

    def test_iso_weeks_stale_and_missing_then_restored_refresh(self):
        snapshot = self.fixture_snapshots()[0]
        checks = f'''
const assert = require('node:assert')
assert.deepStrictEqual(analyticsIsoWeek('2025-01-01T00:00:00Z'), {{
  period: '2025-W01', week_start: '2024-12-30', week_end: '2025-01-05',
}})
assert.deepStrictEqual(analyticsIsoWeek('2026-01-01T00:00:00Z'), {{
  period: '2026-W01', week_start: '2025-12-29', week_end: '2026-01-04',
}})
assert.strictEqual(analyticsIsoWeek('2024-12-31T23:00:00-01:00').period, '2025-W01')
const stale = analyticsCombine([{{name: 'old', snapshot: {json.dumps(snapshot)}}}], Date.parse('2026-01-05T00:00:00Z'))
assert.strictEqual(stale.warnings[0].code, 'stale_snapshot')
assert.ok(stale.warnings[0].message.includes('factory/bin/metrics'))
;(async () => {{
  global.document = {{baseURI: 'https://example.test/factory/dashboard.html'}}
  global.loadRegistry = async () => {{ const error = new Error('missing'); error.status = 404; throw error }}
  let snapshotText = 'invalid json'
  global.fetchText = async () => snapshotText
  let loaded = await loadAnalyticsData()
  assert.strictEqual(loaded.generated_at, null)
  assert.strictEqual(loaded.sources[0].available, false)
  assert.match(loaded.warnings[0].message, /Snapshot unavailable/)
  snapshotText = JSON.stringify({json.dumps(snapshot)})
  loaded = await loadAnalyticsData()
  assert.strictEqual(loaded.sources[0].available, true)
  assert.strictEqual(loaded.generated_at, '2026-01-03T00:00:00Z')
  const changed = {json.dumps(snapshot)}
  changed.generated_at = '2026-01-03T12:00:00Z'
  snapshotText = JSON.stringify(changed)
  loaded = await loadAnalyticsData()
  assert.strictEqual(loaded.generated_at, changed.generated_at)
}})().catch((error) => {{ console.error(error); process.exit(1) }})
'''
        self.run_node(checks)

    def test_browser_local_downloads_and_object_url_revocation(self):
        snapshot = self.fixture_snapshots()[0]
        checks = f'''
const assert = require('node:assert')
const combined = analyticsCombine([{{name: 'Local', snapshot: {json.dumps(snapshot)}}}], Date.parse('2026-01-03T02:00:00Z'))
analyticsState = combined
let clicks = 0
let revocations = []
let blob
global.document = {{
  body: {{appendChild: (link) => {{ link.appended = true }}}},
  createElement: () => ({{click: () => {{ clicks++ }}, remove: () => {{ this.removed = true }}}}),
}}
URL.createObjectURL = (value) => {{ blob = value; return 'blob:analytics-test' }}
URL.revokeObjectURL = (url) => revocations.push(url)
global.setTimeout = (callback) => callback()
;(async () => {{
  downloadAnalytics('json')
  assert.strictEqual(clicks, 1)
  assert.deepStrictEqual(revocations, ['blob:analytics-test'])
  assert.strictEqual(JSON.parse(await blob.text()).generated_at, combined.generated_at)
  downloadAnalytics('csv')
  assert.strictEqual(clicks, 2)
  assert.strictEqual(revocations.length, 2)
  assert.match(await blob.text(), /^"source","section","period","group","metric","value"/)
}})().catch((error) => {{ console.error(error); process.exit(1) }})
'''
        self.run_node(checks)

    def test_dashboard_controls_and_existing_columns_remain(self):
        html = (ROOT / "factory" / "dashboard.html").read_text(encoding="utf-8")
        for element_id in ["board", "analytics", "analytics-reload", "analytics-export-json", "analytics-export-csv", "d-title"]:
            self.assertEqual(html.count(f'id="{element_id}"'), 1)
        self.assertIn('cache: \'no-store\'', html)
        result = subprocess.run(["node", "--check"], input=ANALYTICS, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
