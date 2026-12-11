"""Routing order evals: classification first, labels follow classification.

`factory/bin/route` must run `job sync`, record the routed reviewers with
`job agents`, and only then run the optional execution classifier and record
its decision with `job execution`. With execution routing disabled, no
classifier or `job execution` call may happen at all.
"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support

route = support.route


def recorded_run(calls, classifier_stdout=support.CLASSIFIER_JSON):
    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        stdout = classifier_stdout if (cmd and cmd[0] == "kimchi") else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
    return fake_run


def operation(call):
    """Classify a recorded argv as one pipeline step."""
    if call[0] == "kimchi":
        return "classifier"
    return call[1]  # sync | agents | execution (argv[0] is the job binary)


class RoutingOrderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.job_id = "028-order-eval"
        self.job_dir = support.make_job_dir(self.root, self.job_id,
                                            risk="medium", surfaces=["security"])
        self.job_data = json.loads((self.job_dir / "job.json").read_text())
        self.intake = self.job_data["intake"]

    def run_main(self, enabled_config=None):
        """Run route.main against the temp job with every subprocess mocked."""
        calls = []
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(route, "FACTORY", self.root / "factory"))
            stack.enter_context(mock.patch.object(
                route.subprocess, "run", side_effect=recorded_run(calls)))
            if enabled_config is not None:
                stack.enter_context(mock.patch.object(route, "EXECUTION_CONFIG", enabled_config))
            output = io.StringIO()
            stack.enter_context(contextlib.redirect_stdout(output))
            route.main([self.job_id])
        return calls, output.getvalue()

    def test_order_is_sync_agents_classifier_execution(self):
        config = support.write_execution_config(self.root, enabled=True)
        calls, _ = self.run_main(enabled_config=config)
        steps = [operation(call) for call in calls]
        self.assertEqual(steps, ["sync", "agents", "classifier", "execution"])

    def test_agents_payload_is_the_reviewer_routing_for_the_intake(self):
        config = support.write_execution_config(self.root, enabled=True)
        calls, _ = self.run_main(enabled_config=config)
        agents_calls = [call for call in calls if operation(call) == "agents"]
        self.assertEqual(len(agents_calls), 1)
        payload = json.loads(agents_calls[0][3])
        self.assertEqual(payload, {"reviewers": route.reviewer_models(self.intake)})

    def test_reviewer_selection_is_computed_before_the_classifier_runs(self):
        config = support.write_execution_config(self.root, enabled=True)
        calls, _ = self.run_main(enabled_config=config)
        steps = [operation(call) for call in calls]
        self.assertLess(steps.index("agents"), steps.index("classifier"),
                        "job agents must be recorded before the classifier runs")
        self.assertLess(steps.index("classifier"), steps.index("execution"))

    def test_classifier_decision_records_local_execution(self):
        config = support.write_execution_config(self.root, enabled=True)
        calls, _ = self.run_main(enabled_config=config)
        execution_calls = [call for call in calls if operation(call) == "execution"]
        self.assertEqual(len(execution_calls), 1)
        decision = json.loads(execution_calls[0][3])
        self.assertEqual(decision["actual"], "local")

    def test_disabled_execution_routing_skips_classifier_and_execution(self):
        # The shipped factory/execution-routing.json has enabled=false and no
        # temp config is injected here, so route_execution() must return None
        # and neither the classifier nor `job execution` may be called.
        calls, output = self.run_main()
        steps = [operation(call) for call in calls]
        self.assertNotIn("classifier", steps)
        self.assertNotIn("execution", steps)
        decision = route.route_execution({"id": self.job_id},
                                         str(support.FACTORY_BIN / "job"))
        self.assertIsNone(decision)
        self.assertIn("reviewers", output)
        self.assertNotIn("execution", output)


if __name__ == "__main__":
    unittest.main()
