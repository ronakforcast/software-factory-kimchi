import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "job"
LOADER = importlib.machinery.SourceFileLoader("factory_job_cost", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_module = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_module)


def message(message_id, model, input_tokens=0, output_tokens=0):
    return {
        "type": "assistant",
        "message": {
            "id": message_id,
            "model": model,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    }


class ControlledSessionCostTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.sessions = self.jobs / "008-progress" / "sessions" / "nested"
        self.sessions.mkdir(parents=True)
        self.global_transcripts = self.root / "global"
        self.job = {"id": "008-progress"}
        self.patches = [
            mock.patch.object(job_module, "JOBS", self.jobs),
            mock.patch.object(job_module, "transcripts_dirs", return_value=[self.global_transcripts]),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def write_jsonl(self, path, entries):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))

    def controlled_fixture(self):
        # $2/M input + $10/M output = $12. Duplicate IDs are one message.
        usage = message("known", "kimchi-dev/ergo-1.0", 1_000_000, 1_000_000)
        self.write_jsonl(self.sessions / "session.jsonl", [
            {"type": "user", "message": {"content": "No job prompt is needed here"}},
            usage,
            usage,
            message("unknown", "not-a-priced-model", 1000, 1000),
            message("zero", "kimchi-dev/ergo-1.0"),
        ])

    def test_controlled_session_contributes_expected_cost(self):
        self.controlled_fixture()
        self.assertEqual(job_module.cost_usd(self.job), 12.00)
        self.assertEqual(job_module.transcript_usage(self.job), (12.00, 2_002_000))

    def test_kimchi_message_usage_contributes_cost_and_dedupes_response_id(self):
        usage = {
            "type": "message",
            "message": {
                "role": "assistant",
                "responseId": "classifier-response",
                "model": "kimchi-dev/glm-5.3-flash",
                "usage": {
                    "input": 1_000_000,
                    "output": 1_000_000,
                    "cacheRead": 1_000_000,
                    "cacheWrite": 2_000_000,
                },
            },
        }
        self.write_jsonl(self.sessions / "session.jsonl", [
            usage,
            usage,
            {
                "type": "message",
                "message": {
                    "role": "user",
                    "responseId": "user-response",
                    "model": "kimchi-dev/glm-5.3-flash",
                    "usage": {"input": 1_000_000, "output": 1_000_000},
                },
            },
        ])
        # $0.50/M input + $2.50/M output + $0.05/M read + $0.625/M write.
        self.assertEqual(job_module.cost_usd(self.job), 4.30)
        self.assertEqual(job_module.transcript_usage(self.job), (4.30, 5_000_000))

    def test_controlled_and_legacy_sources_coexist_without_double_counting(self):
        self.controlled_fixture()
        legacy = self.global_transcripts / "parent" / "subagents" / "agent-1.jsonl"
        needle = f"Job folder: {self.jobs / '008-progress'}/"
        self.write_jsonl(legacy, [
            {"type": "user", "message": {"content": needle}},
            message("legacy", "kimchi-dev/ergo-1.0", 500_000, 500_000),
        ])
        self.assertEqual(job_module.cost_usd(self.job), 18.00)
        # Unknown-model tokens count toward the dashboard but add no cost.
        self.assertEqual(job_module.transcript_usage(self.job), (18.00, 3_002_000))


if __name__ == "__main__":
    unittest.main()
