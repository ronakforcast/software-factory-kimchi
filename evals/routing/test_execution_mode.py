"""Execution-mode boundary evals.

Intake complexity is the only Ferment selector: a classifier's `ferment` hint
and a saved execution decision must never change `job.build_mode()` for None,
low or medium complexity. The execution classifier's request may be local or
remote, but `route.resolve_execution()` must always yield `actual == "local"`.
"""

import itertools
import json
import unittest

import support

route = support.route
job = support.job


class BuildModeBoundaryTests(unittest.TestCase):
    def test_only_explicit_high_complexity_selects_ferment(self):
        for complexity in (None, "low", "medium"):
            with self.subTest(complexity=complexity):
                build = {"intake": {"complexity": complexity}}
                self.assertEqual(job.build_mode(build), "builder")
        self.assertEqual(job.build_mode({"intake": {"complexity": "high"}}), "ferment")

    def test_missing_intake_never_selects_ferment(self):
        self.assertEqual(job.build_mode({}), "builder")
        self.assertEqual(job.build_mode({"intake": None}), "builder")

    def test_classifier_ferment_hint_cannot_change_build_mode(self):
        settings = route.load_execution_config()
        classification = route.parse_classifier_response(
            '{"size":"large","execution":"remote","ferment":true}')
        decision = route.resolve_execution(classification, settings)
        self.assertEqual(decision["actual"], "local")
        for complexity in (None, "low", "medium"):
            with self.subTest(complexity=complexity):
                build = {
                    "intake": {"complexity": complexity},
                    "execution": dict(decision),
                }
                self.assertEqual(job.build_mode(build), "builder",
                                 "the classifier's ferment hint must not select Ferment")

    def test_saved_remote_execution_decision_cannot_change_build_mode(self):
        for complexity in (None, "low", "medium"):
            with self.subTest(complexity=complexity):
                build = {
                    "intake": {"complexity": complexity},
                    "execution": {"size": "large", "requested": "remote",
                                  "actual": "local", "fallback_reason": "capped",
                                  "classifier_model": "evals-stub-model"},
                }
                self.assertEqual(job.build_mode(build), "builder")


class ResolveExecutionTests(unittest.TestCase):
    def test_resolve_execution_always_yields_local(self):
        settings = route.load_execution_config()
        self.assertEqual(settings["fallback_execution"], "local")
        for size, requested, ferment in itertools.product(
                ("small", "large"), ("local", "remote"), (True, False)):
            with self.subTest(size=size, requested=requested, ferment=ferment):
                classification = {"size": size, "execution": requested, "ferment": ferment}
                decision = route.resolve_execution(classification, settings)
                self.assertEqual(decision["actual"], "local")
                self.assertEqual(decision["size"], size)
                self.assertEqual(decision["requested"], requested)
                if requested == "remote":
                    self.assertTrue(decision["fallback_reason"])
                else:
                    self.assertIsNone(decision["fallback_reason"])

    def test_remote_request_without_policy_support_stays_local(self):
        settings = route.load_execution_config()
        decision = route.resolve_execution({"size": "small", "execution": "remote"}, settings)
        self.assertEqual(decision["actual"], "local")
        self.assertIn("local", decision["fallback_reason"])


if __name__ == "__main__":
    unittest.main()
