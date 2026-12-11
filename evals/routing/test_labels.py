"""Label/classification consistency evals.

For every risk in factory/config.json `routing` and every combination of
surfaces in `surface_reviewers`, the reviewer set must be the risk's `code`
reviewer plus the surface reviewers, every reviewer must have a
.kimchi/agents/reviewer-<name>.md contract, and every resolved model must be
a configured model from the routing tables or models.json. Unknown risks or
surfaces must be refused before any agent set is recorded.
"""

import contextlib
import io
import itertools
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support

route = support.route
CONFIG = route.CONFIG
MODELS = route.MODELS


class ReviewerConsistencyTests(unittest.TestCase):
    def surface_combinations(self):
        keys = sorted(CONFIG["surface_reviewers"])
        for size in range(len(keys) + 1):
            for combo in itertools.combinations(keys, size):
                yield list(combo)

    def expected_reviewers(self, risk, surfaces):
        expected = dict(CONFIG["routing"][risk])
        for surface in surfaces:
            expected.update(CONFIG["surface_reviewers"][surface])
        return expected

    def test_every_risk_times_surface_combination_routes_consistently(self):
        for risk in CONFIG["routing"]:
            for surfaces in self.surface_combinations():
                with self.subTest(risk=risk, surfaces=surfaces):
                    intake = {"risk": risk, "surfaces": surfaces}
                    reviewers = route.reviewer_models(intake)
                    self.assertEqual(set(reviewers), set(self.expected_reviewers(risk, surfaces)))
                    for name, base in self.expected_reviewers(risk, surfaces).items():
                        contract = support.AGENTS_DIR / f"reviewer-{name}.md"
                        self.assertTrue(contract.is_file(),
                                        f"missing contract {contract}")
                        model = MODELS["overrides"].get(f"reviewer-{name}", base)
                        self.assertEqual(reviewers[name], model)
                        self.assertIsInstance(model, str)
                        self.assertTrue(model.strip())
                    again = route.reviewer_models(intake)
                    self.assertEqual(reviewers, again)

    def test_routed_models_come_from_configured_sources_only(self):
        configured = set()
        for table in (CONFIG["routing"], CONFIG["surface_reviewers"]):
            for entry in table.values():
                configured.update(entry.values())
        configured.update(MODELS["overrides"].values())
        configured.add(MODELS["default"])
        for risk in CONFIG["routing"]:
            for surfaces in self.surface_combinations():
                reviewers = route.reviewer_models({"risk": risk, "surfaces": surfaces})
                for model in reviewers.values():
                    with self.subTest(risk=risk, surfaces=surfaces, model=model):
                        self.assertIn(model, configured)


class UnknownRoutingRefusalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.job_id = "028-label-eval"
        self.job_dir = support.make_job_dir(self.root, self.job_id)

    def run_main(self, intake):
        (self.job_dir / "job.json").write_text(
            json.dumps({"id": self.job_id, "issue": 57, "stage": "intake",
                        "intake": intake}, indent=2) + "\n")
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(route, "FACTORY", self.root / "factory"))
            stack.enter_context(mock.patch.object(route.subprocess, "run", side_effect=fake_run))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            with self.assertRaises(SystemExit) as caught:
                route.main([self.job_id])
        return calls, caught.exception.code

    def test_unknown_risk_is_refused_before_agents_are_recorded(self):
        calls, code = self.run_main({"risk": "bogus", "surfaces": []})
        self.assertEqual(code, 1)
        self.assertEqual([call[1] for call in calls], ["sync"])

    def test_unknown_surface_is_refused_before_agents_are_recorded(self):
        calls, code = self.run_main({"risk": "low", "surfaces": ["nosuchsurface"]})
        self.assertEqual(code, 1)
        self.assertEqual([call[1] for call in calls], ["sync"])


if __name__ == "__main__":
    unittest.main()
