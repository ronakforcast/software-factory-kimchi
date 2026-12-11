import base64
import copy
import importlib.util
import json
import sys
import types
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("factory_workspace", ROOT / "factory/bin/workspace.py")
workspace = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(workspace)

ENV = {
    "KIMCHI_API_KEY": "test-api-key-sentinel",
    "KIMCHI_ORG_ID": "org / sentinel",
    "KIMCHI_GITHUB_TOKEN_SECRET_ID": "test-secret-reference-sentinel",
}
BASE = "a" * 40
TREE = "b" * 40
COMMIT = "c" * 40
ORIGIN = "https://github.com/example/project.git"
PATCH = b"binary patch payload sentinel\x00\xff"


class Response:
    def __init__(self, value=None):
        self.raw = json.dumps({} if value is None else value).encode()

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeSocket:
    def __init__(self, events=None, status=0, output="remote check output\n", malformed=False):
        self.events = events if events is not None else []
        self.status = status
        self.output = output
        self.malformed = malformed
        self.sent = []
        self.closed = False
        self.marker = None
        self.received = False

    def settimeout(self, value):
        self.timeout = value

    def send(self, value):
        self.sent.append(value)
        match = workspace.re.search(r"__FACTORY_EXIT_([0-9a-f]+)__%s", value)
        if match:
            self.marker = match.group(1)

    def recv(self):
        if self.received:
            return ""
        self.received = True
        if self.malformed:
            return "output without an exit marker\n"
        return self.output + f"__FACTORY_EXIT_{self.marker}__{self.status}\n"

    def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, events, delete_error=None):
        self.events = events
        self.delete_error = delete_error
        self.create_args = None
        self.deleted = []

    def reconcile_template(self, config):
        self.events.append("template reconciliation")

    def create_workspace(self, config, job_id, commit, gpu, secret_id):
        self.events.append("workspace creation")
        self.create_args = (job_id, commit, gpu, secret_id)

    def exchange_token(self, workspace_id):
        self.assert_workspace(workspace_id)
        self.events.append("token exchange")
        return "test-worker-token-sentinel"

    def workspace(self, workspace_id):
        self.assert_workspace(workspace_id)
        self.events.append("workspace active")
        return {"status": "ACTIVE", "uri": "wss://worker.example/ws"}

    def delete_workspace(self, workspace_id):
        self.assert_workspace(workspace_id)
        self.events.append("DELETE")
        self.deleted.append(workspace_id)
        if self.delete_error:
            raise workspace.WorkspaceError(self.delete_error)

    @staticmethod
    def assert_workspace(workspace_id):
        if workspace_id != "workspace-123":
            raise AssertionError(workspace_id)


def successful_run(test, output="remote check output\n", status=0, delete_error=None, malformed=False):
    events = []
    client = FakeClient(events, delete_error)
    # create_workspace must return an ID; keep this separate to inspect its arguments.
    original_create = client.create_workspace

    def create(*args):
        original_create(*args)
        return "workspace-123"

    client.create_workspace = create
    socket = FakeSocket(events, status, output, malformed)
    websocket = types.SimpleNamespace(
        WebSocketTimeoutException=TimeoutError,
        create_connection=lambda *args, **kwargs: (events.append("PTY connection"), socket)[1],
    )

    def ready(*args):
        events.append("readiness")
        return "wss://worker.example/ws"

    def pty(*args):
        events.append("PTY creation")

    with (
        mock.patch.object(workspace, "ApiClient", return_value=client),
        mock.patch.object(workspace, "_source", return_value=(BASE, TREE, COMMIT, ORIGIN, PATCH)),
        mock.patch.object(workspace, "_await_ready", side_effect=ready),
        mock.patch.object(workspace, "_create_pty", side_effect=pty),
        mock.patch.dict(sys.modules, {"websocket": websocket}),
        mock.patch.object(workspace.subprocess, "run") as local_process,
    ):
        result = workspace.run_checks(ROOT, ROOT / "factory/checks.sh", job_id="job-7", environ=ENV)
    return result, client, socket, events, local_process


class ConfigurationTests(unittest.TestCase):
    def test_valid_configuration_and_exact_registry_policy(self):
        config = workspace.load_config(ROOT / "factory/workspace.json", ENV)
        self.assertTrue(config["spec"]["egressPolicy"]["denyByDefault"])
        self.assertEqual(config["spec"]["egressPolicy"]["allowed"], workspace.REQUIRED_REGISTRIES)
        self.assertNotIn("secretMappings", config["spec"])

    def test_missing_credentials_fail_closed(self):
        for name in ("KIMCHI_API_KEY", "KIMCHI_ORG_ID"):
            env = dict(ENV)
            del env[name]
            with self.subTest(name=name), self.assertRaisesRegex(workspace.WorkspaceError, name):
                workspace.load_config(ROOT / "factory/workspace.json", env)
        env = dict(ENV)
        del env[workspace.SECRET_NAME]
        self.assertNotIn("secretMappings", workspace.load_config(ROOT / "factory/workspace.json", env)["spec"])

    def test_malformed_and_insecure_configuration_rejected(self):
        original = json.loads((ROOT / "factory/workspace.json").read_text())
        cases = []
        unknown = copy.deepcopy(original)
        unknown["unexpected"] = True
        cases.append(unknown)
        egress = copy.deepcopy(original)
        egress["spec"]["egressPolicy"]["denyByDefault"] = False
        cases.append(egress)
        missing_registry = copy.deepcopy(original)
        missing_registry["spec"]["egressPolicy"]["allowed"].pop()
        cases.append(missing_registry)
        literal = copy.deepcopy(original)
        literal["spec"]["secretMappings"] = {"GITHUB_TOKEN": "not-a-placeholder"}
        cases.append(literal)
        non_object = copy.deepcopy(original)
        non_object["spec"]["secretMappings"] = ["GITHUB_TOKEN"]
        cases.append(non_object)
        resource = copy.deepcopy(original)
        resource["spec"]["resources"]["cpu"] = "-1"
        cases.append(resource)
        for config in cases:
            with self.subTest(config=config), mock.patch("pathlib.Path.read_text", return_value=json.dumps(config)):
                with self.assertRaises(workspace.WorkspaceError):
                    workspace.load_config(ROOT / "factory/workspace.json", ENV)

    def test_placeholder_resolution_uses_secret_id_not_host_github_token(self):
        client = workspace.ApiClient(ENV["KIMCHI_API_KEY"], ENV["KIMCHI_ORG_ID"])
        config = workspace.load_config(ROOT / "factory/workspace.json", ENV)
        config["spec"]["secretMappings"] = {"GITHUB_TOKEN": "${KIMCHI_GITHUB_TOKEN_SECRET_ID}"}
        with mock.patch.object(client, "request", return_value={"id": "workspace-123"}) as request:
            client.create_workspace(config, "job-7", COMMIT, "0", ENV[workspace.SECRET_NAME])
        body = request.call_args.args[2]
        self.assertEqual(body["spec"]["secretMappings"], {"GITHUB_TOKEN": ENV[workspace.SECRET_NAME]})
        self.assertNotIn("KIMCHI_API_KEY", json.dumps(body))
        self.assertNotIn("templateName", body)

    def test_no_secret_mappings_when_absent(self):
        client = workspace.ApiClient(ENV["KIMCHI_API_KEY"], ENV["KIMCHI_ORG_ID"])
        config = workspace.load_config(ROOT / "factory/workspace.json", ENV)
        with mock.patch.object(client, "request", return_value={"id": "workspace-123"}) as request:
            client.create_workspace(config, "job-7", COMMIT, "0", None)
        self.assertNotIn("secretMappings", request.call_args.args[2]["spec"])


class TemplateTests(unittest.TestCase):
    def setUp(self):
        self.client = workspace.ApiClient(ENV["KIMCHI_API_KEY"], ENV["KIMCHI_ORG_ID"])
        self.config = workspace.load_config(ROOT / "factory/workspace.json", ENV)
        self.desired = {
            "name": self.config["name"],
            "description": self.config["description"],
            "spec": workspace.template_spec(self.config["spec"]),
        }

    def test_template_create(self):
        with mock.patch.object(self.client, "request", side_effect=[{"items": []}, {}]) as request:
            self.assertEqual(self.client.reconcile_template(self.config), "created")
        self.assertEqual(request.call_args_list[1].args[:2], ("POST", self.client.org_path("workspace-templates")))
        self.assertNotIn("secretMappings", request.call_args_list[1].args[2]["spec"])

    def test_template_update(self):
        changed = copy.deepcopy(self.desired)
        changed["id"] = "template/id"
        changed["description"] = "old"
        with mock.patch.object(self.client, "request", side_effect=[{"items": [changed]}, {}]) as request:
            self.assertEqual(self.client.reconcile_template(self.config), "updated")
        self.assertEqual(request.call_args_list[1].args[0], "PATCH")
        self.assertIn("template%2Fid", request.call_args_list[1].args[1])
        self.assertEqual(request.call_args_list[1].args[2], self.desired)

    def test_template_reuse_and_pagination(self):
        pages = [
            {"items": [], "nextPageCursor": "next"},
            {"items": [dict(self.desired, id="template-1")]},
        ]
        with mock.patch.object(self.client, "request", side_effect=pages) as request:
            self.assertEqual(self.client.reconcile_template(self.config), "reused")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[1].kwargs["query"], {"page.cursor": "next"})

    def test_management_endpoint_encoding_timeout_and_auth_header(self):
        with mock.patch("urllib.request.urlopen", return_value=Response()) as urlopen:
            self.client.request("GET", self.client.org_path("workspaces/-/sessions"))
        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.startswith(workspace.API_ROOT))
        self.assertIn("org%20%2F%20sentinel", request.full_url)
        self.assertEqual(request.get_header("X-api-key"), ENV["KIMCHI_API_KEY"])
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 30)


class ExecutionTests(unittest.TestCase):
    def test_orchestration_executes_isolated_workspace_in_order(self):
        (code, log, _), client, socket, events, local_process = successful_run(self)
        self.assertEqual(code, 0)
        self.assertIn("remote check output", log)
        self.assertEqual(client.deleted, ["workspace-123"])
        self.assertEqual(
            events,
            [
                "template reconciliation",
                "workspace creation",
                "token exchange",
                "readiness",
                "PTY creation",
                "PTY connection",
                "DELETE",
            ],
        )
        local_process.assert_not_called()
        commands = "".join(socket.sent)
        self.assertLess(commands.index("stty -echo"), commands.index("printf"))
        self.assertIn("clone --no-checkout", commands)
        self.assertIn(f"checkout --detach {BASE}", commands)
        self.assertIn("apply --whitespace=nowarn", commands)
        self.assertIn("write-tree", commands)
        self.assertIn(f'[ "$actual" != {TREE} ]', commands)
        self.assertIn("bash /tmp/factory-ci/", commands)
        self.assertIn("/checks.sh", commands)
        self.assertNotIn("set -x", commands)
        self.assertTrue(socket.closed)

    def test_merge_gate_uses_base_binary_patch_and_supplied_tree(self):
        (code, _, _), _, socket, _, _ = successful_run(self)
        self.assertEqual(code, 0)
        commands = "".join(socket.sent)
        self.assertIn(base64.b64encode(PATCH).decode(), commands)
        self.assertIn(f"checkout --detach {BASE}", commands)
        self.assertIn("git -C", commands)
        self.assertIn(f'[ "$actual" != {TREE} ]', commands)
        self.assertLess(commands.index("apply --whitespace=nowarn"), commands.index("write-tree"))

    def test_tree_mismatch_fails_before_checks(self):
        (code, log, _), client, _, _, _ = successful_run(
            self, status=1, output="Reconstructed Git tree does not match the job tree\n"
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("remote check output", log)
        self.assertEqual(client.deleted, ["workspace-123"])
        mismatch_script = workspace._remote_script("nonce", ORIGIN, BASE, TREE, "checks.sh", "job.patch")
        self.assertIn('else\n    (cd', mismatch_script)
        tree_check = mismatch_script.index('if [ "$actual" != b')
        check_call = mismatch_script.index("&& bash")
        self.assertLess(tree_check, check_call)
        self.assertIn("Reconstructed Git tree does not match", mismatch_script)

    def test_check_failure_exit_propagates_and_deletes(self):
        (code, log, _), client, _, _, _ = successful_run(self, output="failed test output\n", status=17)
        self.assertEqual(code, 17)
        self.assertIn("failed test output", log)
        self.assertEqual(client.deleted, ["workspace-123"])

    def test_delete_failure_turns_success_into_failure_and_preserves_output(self):
        (code, log, _), client, _, _, _ = successful_run(self, delete_error="delete failed")
        self.assertEqual(code, 1)
        self.assertIn("remote check output", log)
        self.assertIn("deletion failed", log)
        self.assertEqual(client.deleted, ["workspace-123"])

    def test_delete_failure_preserves_nonzero_check_status(self):
        (code, log, _), client, _, _, _ = successful_run(self, status=3, delete_error="delete failed")
        self.assertEqual(code, 3)
        self.assertIn("remote check output", log)
        self.assertIn("deletion failed", log)
        self.assertEqual(client.deleted, ["workspace-123"])

    def test_redaction_and_no_patch_or_authorization_values_in_artifacts(self):
        output = (
            "test-api-key-sentinel test-secret-reference-sentinel test-worker-token-sentinel\n"
            "${KIMCHI_GITHUB_TOKEN_SECRET_ID} Authorization: Bearer another-secret\n"
            + PATCH.decode("utf-8", "ignore")
            + "\n"
        )
        (code, log, _), _, socket, _, _ = successful_run(self, output=output, status=1)
        self.assertEqual(code, 1)
        for sentinel in (
            "test-api-key-sentinel",
            "test-secret-reference-sentinel",
            "test-worker-token-sentinel",
            "another-secret",
            "binary patch payload sentinel",
            base64.b64encode(PATCH).decode(),
        ):
            self.assertNotIn(sentinel, log)
            self.assertNotIn(sentinel, json.dumps(workspace.last_run))
        self.assertNotIn("${KIMCHI_GITHUB_TOKEN_SECRET_ID}", log)
        self.assertIn("deleted", log)

    def test_missing_exit_marker_fails_and_deletes(self):
        (code, log, _), client, _, _, _ = successful_run(self, malformed=True)
        self.assertNotEqual(code, 0)
        self.assertIn("exit marker", log)
        self.assertEqual(client.deleted, ["workspace-123"])


class RequestAndLifecycleTests(unittest.TestCase):
    def test_gpu_opt_in_opt_out_and_invalid_value(self):
        client = workspace.ApiClient(ENV["KIMCHI_API_KEY"], ENV["KIMCHI_ORG_ID"])
        config = workspace.load_config(ROOT / "factory/workspace.json", ENV)
        for gpu, expected in (("0", None), ("1", "1")):
            with self.subTest(gpu=gpu), mock.patch.object(client, "request", return_value={"id": "workspace-123"}) as request:
                client.create_workspace(config, "job-7", COMMIT, gpu, ENV[workspace.SECRET_NAME])
                body = request.call_args.args[2]
                self.assertEqual(body["spec"]["resources"].get("gpu"), expected)
                self.assertNotIn("templateName", body)
        with self.assertRaisesRegex(workspace.WorkspaceError, "0 or 1"):
            workspace.load_config(ROOT / "factory/workspace.json", dict(ENV, KIMCHI_CI_GPU="yes"))

    def test_worker_endpoints_bearer_auth_and_pty_protocol(self):
        token = "test-worker-token-sentinel"
        http, socket_url = workspace._worker_urls("wss://worker.example/root", "session/name")
        self.assertEqual(http, "https://worker.example/root")
        self.assertEqual(socket_url, "wss://worker.example/root/session/session%2Fname/connect")
        with mock.patch("urllib.request.urlopen", return_value=Response()) as urlopen:
            workspace._worker_request(http + "/api/startupcompletedz", token)
            workspace._create_pty(http, token, "session")
        readiness, pty = [call.args[0] for call in urlopen.call_args_list]
        self.assertEqual(readiness.get_header("Authorization"), f"Bearer {token}")
        self.assertTrue(readiness.full_url.endswith("/api/startupcompletedz"))
        self.assertEqual(pty.get_header("Authorization"), f"Bearer {token}")
        self.assertTrue(pty.full_url.endswith("/api/session/session"))
        self.assertIn(b'"agentMode":"PTY"', pty.data)

    def test_github_origin_conversion_and_validation(self):
        self.assertEqual(workspace.github_origin("git@github.com:owner/repo.git"), ORIGIN.replace("example/project", "owner/repo"))
        for value in (
            "https://user:pass@github.com/owner/repo.git",
            "https://github.com/owner/repo.git?token=value",
            "https://gitlab.com/owner/repo.git",
        ):
            with self.subTest(value=value), self.assertRaises(workspace.WorkspaceError):
                workspace.github_origin(value)

    def test_creation_then_injected_failures_always_delete(self):
        failures = ("readiness failure", "PTY failure", "execution timeout", "malformed response")
        for message in failures:
            with self.subTest(message=message):
                client = FakeClient([])
                with (
                    mock.patch.object(workspace, "ApiClient", return_value=client),
                    mock.patch.object(workspace, "_source", return_value=(BASE, TREE, COMMIT, ORIGIN, PATCH)),
                    mock.patch.object(workspace, "_await_ready", side_effect=workspace.WorkspaceError(message)),
                    mock.patch.object(client, "create_workspace", return_value="workspace-123"),
                ):
                    code, log, _ = workspace.run_checks(ROOT, ROOT / "factory/checks.sh", environ=ENV)
                self.assertNotEqual(code, 0)
                self.assertIn(message, log)
                self.assertEqual(client.deleted, ["workspace-123"])

    def test_terminal_failure_state_is_malformed_lifecycle_failure(self):
        client = workspace.ApiClient(ENV["KIMCHI_API_KEY"], ENV["KIMCHI_ORG_ID"])
        with mock.patch.object(client, "workspace", return_value={"status": "FAILED"}):
            with self.assertRaisesRegex(workspace.WorkspaceError, "FAILED"):
                workspace._await_ready(client, "workspace-123", "token", workspace.time.monotonic() + 1)


if __name__ == "__main__":
    unittest.main()
