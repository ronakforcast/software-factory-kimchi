import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "job"
LOADER = importlib.machinery.SourceFileLoader("factory_job_mcp", str(MODULE_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job_module = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job_module)

SECRET = "mcp-secret-marker-7f3a9c"


def tool_use(name, call_id=None, tool_input=None, native=False):
    block = {
        "type": "toolCall" if native else "tool_use",
        "name": name,
        "arguments" if native else "input": tool_input or {},
    }
    if call_id is not None:
        block["id"] = call_id
    return block


def assistant(*blocks, native=False):
    if native:
        return {"type": "message", "message": {"role": "assistant", "content": list(blocks)}}
    return {"type": "assistant", "message": {"content": list(blocks)}}


class McpUsageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs"
        self.job_id = "022-mcp-tool-integration"
        self.sessions = self.jobs / self.job_id / "sessions"
        self.sessions.mkdir(parents=True)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.job = {
            "id": self.job_id,
            "issue": 22,
            "worktree": str(self.worktree),
            "stage": "build",
            "round": 1,
            "agents": None,
        }
        self.patches = [
            mock.patch.object(job_module, "JOBS", self.jobs),
            mock.patch.object(job_module, "transcript_usage", return_value=(0.0, 0)),
            mock.patch.object(job_module, "derive_progress", return_value={}),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def write_jsonl(self, name, entries, trailing=""):
        path = self.sessions / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(entry) + "\n" for entry in entries) + trailing)
        return path

    def sync(self):
        return job_module.sync(self.job)

    def usage(self):
        return self.job["mcp_usage"]

    def test_new_job_without_sessions_gets_zero_usage(self):
        self.sync()
        self.assertEqual(self.usage(), {"total_calls": 0, "by_tool": {}, "by_stage": {}})

    def test_only_mcp_gateway_and_namespaced_calls_count(self):
        entries = [
            {"type": "user", "message": {"content": "ordinary prompt"}},
            assistant(
                tool_use("mcp", "gateway-1", {"tool": "jira_search", "token": SECRET}),
                tool_use("mcp__jira__search", "direct-1", {"query": SECRET}),
                tool_use("mcp__slack", "namespace-1", {"tool": "post", "text": SECRET}),
                tool_use("read", "read-1", {"path": "README.md"}),
                tool_use("bash", "bash-1", {"command": "echo hi"}),
                tool_use("gong_getCalls", "adapter-1", {}),
                {"type": "tool_result", "name": "mcp__jira__search", "content": SECRET},
            ),
            assistant(tool_use("mcp__jira__search", "native-1", {"query": "x"}, native=True),
                     native=True),
        ]
        self.write_jsonl("session.jsonl", entries)
        self.sync()
        self.assertEqual(self.usage()["total_calls"], 4)
        self.assertEqual(self.usage()["by_tool"], {
            "mcp": 1,
            "mcp__jira__search": 2,
            "mcp__slack": 1,
        })
        self.assertEqual(self.usage()["by_stage"], {"build": 4})
        self.assertEqual(self.usage()["total_calls"],
                         sum(self.usage()["by_tool"].values()))
        self.assertEqual(self.usage()["total_calls"],
                         sum(self.usage()["by_stage"].values()))
        self.assertNotIn(SECRET, json.dumps(self.job))

    def test_stage_attribution_idempotence_and_duplicate_call_ids(self):
        path = self.write_jsonl("session.jsonl", [
            assistant(tool_use("mcp__jira__search", "call-1")),
        ])
        self.sync()
        self.sync()
        self.assertEqual(self.usage()["by_stage"], {"build": 1})
        self.assertEqual(self.usage()["total_calls"], 1)

        self.job["stage"] = "review"
        with path.open("a") as handle:
            handle.write(json.dumps(assistant(tool_use("mcp__slack__post", "call-2"))) + "\n")
            handle.write(json.dumps(assistant(tool_use("mcp__slack__post", "call-2"))) + "\n")
            handle.write(json.dumps(assistant(tool_use("mcp__jira__search", "call-1"))) + "\n")
        self.sync()
        self.assertEqual(self.usage()["by_tool"],
                         {"mcp__jira__search": 1, "mcp__slack__post": 1})
        self.assertEqual(self.usage()["by_stage"], {"build": 1, "review": 1})
        self.assertEqual(self.usage()["total_calls"], 2)

    def test_removed_or_damaged_transcript_preserves_counts(self):
        path = self.write_jsonl("session.jsonl", [
            assistant(tool_use("mcp__jira__search", "call-1")),
        ])
        self.sync()
        saved = json.loads(json.dumps(self.usage()))
        path.unlink()
        self.sync()
        self.assertEqual(self.usage(), saved)
        path.write_text('{"type":"assistant"')
        self.sync()
        self.assertEqual(self.usage(), saved)

    def test_partial_and_malformed_records_are_repaired_once(self):
        first = assistant(tool_use("mcp__jira__search", "call-1", {"query": SECRET}))
        second = assistant(tool_use("mcp__slack__post", "call-2"))
        valid = json.dumps(first) + "\n"
        malformed = "{not json}\n"
        partial = json.dumps(second)
        path = self.sessions / "session.jsonl"
        path.write_text(valid + malformed + partial)
        self.sync()
        self.assertEqual(self.usage()["total_calls"], 1)
        self.assertEqual(self.usage()["by_tool"], {"mcp__jira__search": 1})

        path.write_text(valid + malformed + partial + "\n")
        self.sync()
        self.sync()
        self.assertEqual(self.usage()["total_calls"], 2)
        self.assertEqual(self.usage()["by_tool"],
                         {"mcp__jira__search": 1, "mcp__slack__post": 1})
        self.assertNotIn(SECRET, json.dumps(self.job))

    def test_tool_names_are_bounded_and_overflow_is_aggregated(self):
        entries = []
        for index in range(70):
            name = f"mcp__server__tool_{index}"
            if index == 5:
                name = "mcp__server__" + "x" * 200
            entries.append(assistant(tool_use(name, f"call-{index}")))
        self.write_jsonl("session.jsonl", entries)
        self.sync()
        usage = self.usage()
        self.assertLessEqual(len(usage["by_tool"]), 65)
        self.assertTrue(all(len(name) <= 128 for name in usage["by_tool"]))
        self.assertIn("__other__", usage["by_tool"])
        self.assertEqual(usage["total_calls"], 70)
        self.assertEqual(usage["by_stage"], {"build": 70})
        self.assertEqual(sum(usage["by_tool"].values()), 70)
        self.assertEqual(sum(usage["by_stage"].values()), 70)

    def test_missing_stage_uses_unknown(self):
        del self.job["stage"]
        self.write_jsonl("session.jsonl", [
            assistant(tool_use("mcp__jira__search", "call-1")),
        ])
        self.sync()
        self.assertEqual(self.usage()["by_stage"], {"unknown": 1})


if __name__ == "__main__":
    unittest.main()