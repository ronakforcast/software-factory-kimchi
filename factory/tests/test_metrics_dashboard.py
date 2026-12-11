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
                cost=None, complexity="low", intervention=False):
        directory = self.jobs / job_id
        directory.mkdir()
        job = {
            "stage": stage,
            "started": started,
            "round": 1,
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
        self.add_job("a-cost", stage="merged", ended="2026-01-02T00:00:00Z", cost=10, intervention=True)
        self.add_job("a-unknown", stage="merged", ended="2026-01-02T00:00:00Z", cost=4, complexity=None)
        for index in range(7):
            self.add_job(f"a-merged-{index}", stage="merged", ended="2026-01-02T00:00:00Z")
        self.add_job("a-rejected", stage="rejected", ended="2026-01-02T00:00:00Z")
        first = metrics.build_snapshot(self.jobs, "2026-01-03T00:00:00Z")
        self.clear_jobs()
        self.add_job("b-merged", stage="merged", ended="2026-01-02T00:00:00Z", cost=2)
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
assert.strictEqual(combined.outcomes.all_time.merged, 10)
assert.strictEqual(combined.outcomes.all_time.rejected, 1)
assert.strictEqual(combined.outcomes.all_time.merged_rate.value, 10 / 11)
assert.notStrictEqual(combined.outcomes.all_time.merged_rate.value, (0.9 + 1) / 2)
assert.strictEqual(combined.intervention.all_time.interventions, 2)
assert.strictEqual(combined.intervention.all_time.retained_jobs, 14)
assert.strictEqual(combined.intervention.all_time.rate.value, 2 / 14)
assert.notStrictEqual(combined.intervention.all_time.rate.value, (0.1 + 0.25) / 2)
assert.strictEqual(combined.cost_by_complexity.all_time.groups.low.eligible_jobs, 4)
assert.strictEqual(combined.cost_by_complexity.all_time.groups.low.total_usd, 16)
assert.strictEqual(combined.cost_by_complexity.all_time.groups.low.mean_usd, 4)
assert.strictEqual(combined.cost_by_complexity.all_time.groups.unknown.total_usd, 4)
assert.strictEqual(combined.generated_at, '2026-01-03T01:00:00Z')
assert.strictEqual(combined.current_week.period, '2026-W01')
assert.strictEqual(combined.current_week.throughput.started, 14)
assert.strictEqual(combined.current_week.throughput.completed, 11)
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
