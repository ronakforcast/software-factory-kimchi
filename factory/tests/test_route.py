import contextlib
import importlib.machinery
import importlib.util
import io
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader("factory_route", str(ROOT / "factory/bin/route"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
route = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(route)


CONFIG = {
    "routing": {
        "low": {"code": "kimchi-dev/glm-5.3-flash"},
        "high": {"code": "kimchi-dev/glm-5.3"},
    },
    "surface_reviewers": {
        "ui": {
            "ux": "kimchi-dev/glm-5.3-flash",
            "ui": "kimchi-dev/glm-5.3-flash",
        },
        "security": {"security": "kimchi-dev/glm-5.3"},
    },
}


def policy(**overrides):
    return {"default": "auto", "overrides": overrides}


class RouteModelTests(unittest.TestCase):
    def test_pipeline_default_resolution(self):
        for agent in route.PIPELINE_AGENTS:
            with self.subTest(agent=agent):
                self.assertEqual(route.pipeline_model(agent, policy()), "auto")

    def test_pipeline_override_precedence(self):
        models = policy(builder="kimchi-dev/kimi-k3.1-pro")
        self.assertEqual(route.pipeline_model("builder", models), "kimchi-dev/kimi-k3.1-pro")
        for agent in ("intake", "investigator", "spec-writer", "approver"):
            self.assertEqual(route.pipeline_model(agent, models), "auto")

    def test_model_cli_prints_only_the_resolved_model(self):
        output = io.StringIO()
        with mock.patch.object(route, "MODELS", policy(intake="auto-router-test")), \
                contextlib.redirect_stdout(output):
            route.main(["model", "intake"])
        self.assertEqual(output.getvalue(), "auto-router-test\n")

    def test_reviewer_override_precedence_including_auto(self):
        intake = {"risk": "high", "surfaces": ["security", "ui"]}
        models = policy(**{
            "reviewer-code": "kimchi-dev/reviewer-code-override",
            "reviewer-security": "auto",
        })
        self.assertEqual(route.reviewer_models(intake, CONFIG, models), {
            "code": "kimchi-dev/reviewer-code-override",
            "security": "auto",
            "ux": "kimchi-dev/glm-5.3-flash",
            "ui": "kimchi-dev/glm-5.3-flash",
        })

    def test_reviewer_fallback_to_config_models(self):
        intake = {"risk": "high", "surfaces": ["security"]}
        self.assertEqual(route.reviewer_models(intake, CONFIG, policy()), {
            "code": "kimchi-dev/glm-5.3",
            "security": "kimchi-dev/glm-5.3",
        })

    def test_reviewer_inclusion_still_comes_from_risk_and_surfaces(self):
        low = route.reviewer_models({"risk": "low", "surfaces": []}, CONFIG, policy())
        self.assertEqual(low, {"code": "kimchi-dev/glm-5.3-flash"})
        high = route.reviewer_models(
            {"risk": "high", "surfaces": ["ui", "security"]}, CONFIG, policy())
        self.assertEqual(set(high), {"code", "ux", "ui", "security"})
        self.assertEqual(high["code"], "kimchi-dev/glm-5.3")
        self.assertEqual(high["security"], "kimchi-dev/glm-5.3")


if __name__ == "__main__":
    unittest.main()
