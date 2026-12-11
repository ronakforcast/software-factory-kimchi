import subprocess
import unittest
from pathlib import Path


class DashboardTests(unittest.TestCase):
    def test_badges_duration_escaping_and_unchanged_columns(self):
        root = Path(__file__).resolve().parents[2]
        html = (root / "factory/dashboard.html").read_text()
        script = html.split("<script>", 1)[1].split("</script>", 1)[0]
        script = script.split("async function poll()", 1)[0]
        checks = r'''
const assert = require('node:assert')
assert.strictEqual(COLUMNS.length, 7)
assert.strictEqual(COLUMNS.some(c => c.label.toLowerCase().includes('teleport')), false)
const base = { id: '015-test', key: '0:015-test', issue: 5, issue_url: 'url', title: 'test',
  stage: 'build', round: 1, cost_usd: 0, started: '2025-01-01T00:00:00Z', ended: null,
  build_elapsed_seconds: 1800, long_build: true, agents: {reviewers: {}} }
for (const [state, label] of [['offered', 'teleport offered'], ['active', 'cloud'], ['done', 'teleported']]) {
  const rendered = card({...base, teleport: {state, session_name: 'factory-015-test',
    workspace: '<img src=x>'}}, [], true)
  assert.ok(rendered.includes(label))
  assert.ok(rendered.includes('build 30m · long'))
  assert.ok(rendered.includes('&lt;img src=x&gt;'))
  assert.ok(!rendered.includes('<img src=x>'))
}
'''
        result = subprocess.run(["node", "-e", script + checks], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
