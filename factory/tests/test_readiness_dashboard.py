import subprocess
import unittest
from pathlib import Path


class ReadinessDashboardTests(unittest.TestCase):
    """card(...) renders the readiness badge and lanes, escaped, per round."""

    def test_readiness_badge_lanes_escaping_and_stale_round(self):
        root = Path(__file__).resolve().parents[2]
        html = (root / "factory/dashboard.html").read_text()
        script = html.split("<script>", 1)[1].split("</script>", 1)[0]
        script = script.split("async function poll()", 1)[0]
        checks = r'''
const assert = require('node:assert')
const base = { id: '038-readiness', key: '0:038-readiness', issue: 68, issue_url: 'u', title: 't',
  stage: 'review', round: 2, cost_usd: 0, started: '2025-01-01T00:00:00Z', ended: null,
  agents: {reviewers: {}} }
const lanes = () => ({
  gate: {status: 'passed', detail: 'GATE: PASS'},
  reviews: {status: 'passed', detail: '', reviewers: {}},
  protected_paths: {status: 'passed', detail: 'None changed.'},
  pr: {status: 'not_run', detail: 'no CI checks reported yet'},
  ci: {status: 'not_run', detail: 'no CI checks reported yet'},
})

// READY renders with the good style and per-lane statuses.
const ready = card({...base, readiness: {verdict: 'READY', round: 2, lanes: lanes()}}, [], false)
assert.ok(ready.includes('class="readiness ready"'))
assert.ok(ready.includes('>READY</span>'))
assert.ok(ready.includes('<span class="lane lane-passed">gate: passed</span>'))
assert.ok(ready.includes('<span class="lane lane-not_run">PR: not_run</span>'))
assert.ok(ready.includes('<span class="lane lane-not_run">CI: not_run</span>'))

// NOT-READY renders with the stop/warn style.
const notReady = card({...base, readiness: {verdict: 'NOT-READY', round: 2,
  lanes: {...lanes(), pr: {status: 'failed', detail: 'closed'}}}}, [], false)
assert.ok(notReady.includes('class="readiness not-ready"'))
assert.ok(notReady.includes('>NOT-READY</span>'))
assert.ok(notReady.includes('<span class="lane lane-failed">PR: failed</span>'))

// A missing readiness or a stale round renders neutral "not run", never ready.
const missing = card(base, [], false)
assert.ok(missing.includes('class="readiness pending"'))
assert.ok(missing.includes('not run</span>'))
assert.ok(!missing.includes('class="readiness ready"'))
assert.ok(!missing.includes('class="readiness not-ready"'))
assert.ok(!missing.includes('>READY</span>'))
const stale = card({...base, readiness: {verdict: 'READY', round: 1, lanes: lanes()}}, [], false)
assert.ok(stale.includes('class="readiness pending"'))
assert.ok(!stale.includes('>READY</span>'))
assert.ok(!stale.includes('readiness-lanes'))

// not_run never uses the pass style, and every rendered value is escaped.
const hostile = card({...base, readiness: {verdict: 'READY', round: 2, lanes: {
  gate: {status: '<img src=x onerror=alert(1)>', detail: ''},
  reviews: {status: 'not_run', detail: '', reviewers: {}},
  protected_paths: {status: 'passed', detail: ''},
  pr: {status: 'not_run', detail: ''},
  ci: {status: 'not_run', detail: ''},
}}}, [], false)
assert.ok(hostile.includes('&lt;img src=x onerror=alert(1)&gt;'))
assert.ok(!hostile.includes('<img'))
assert.ok(!hostile.includes('lane-passed">gate'))
assert.ok(hostile.includes('lane-not_run">reviews'))
'''
        result = subprocess.run(["node", "-e", script + checks], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
