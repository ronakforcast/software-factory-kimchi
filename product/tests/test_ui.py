from contextlib import ExitStack, contextmanager
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from product.server import create_server


class UITests(unittest.TestCase):
    """Offline checks for the served shell assets and the board's API contract."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "product.db"
        self.server_stack = ExitStack()
        self.addCleanup(self.server_stack.close)
        self.port = self.server_stack.enter_context(self.running_server())

    @contextmanager
    def running_server(self):
        with create_server(port=0, db_path=self.path) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                self.assertEqual(server.server_address[0], "127.0.0.1")
                yield server.server_address[1]
            finally:
                server.shutdown()
                thread.join()

    def http(self, method, path, body=None, *, headers=None):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            client.request(method, path, body, headers or {})
            response = client.getresponse()
            return response.status, response.headers, response.read()
        finally:
            client.close()

    def api(self, method, path, status, data=None):
        body = json.dumps(data).encode() if data is not None else None
        actual, headers, response = self.http(method, path, body, headers={"Content-Type": "application/json"})
        self.assertEqual(actual, status, response)
        self.assertEqual(headers.get_content_type(), "application/json")
        return json.loads(response)

    def project(self, name="demo"):
        return self.api("POST", "/api/projects", 201, {"name": name, "repo_path": str(self.root)})

    def workflow(self, project_id, first_stage="plan"):
        return self.api("POST", f"/api/projects/{project_id}/workflows", 201, {
            "name": "Custom",
            "definition": {"stages": [
                {"id": first_stage, "name": "Plan", "type": "agent", "agent": "planner"},
                {"id": "verify", "name": "Verify", "type": "human"},
            ]},
        })

    def request(self, project_id, **fields):
        return self.api("POST", f"/api/projects/{project_id}/requests", 201, {"title": "My request", **fields})

    def run_for(self, request_id):
        return self.api("POST", f"/api/requests/{request_id}/runs", 201)

    def test_serves_shell_assets_with_board_module(self):
        for path, content_type in (
            ("/", "text/html"), ("/index.html", "text/html"), ("/css/app.css", "text/css"),
            ("/js/api.js", "application/javascript"), ("/js/app.js", "application/javascript"),
            ("/js/board.js", "application/javascript"),
        ):
            with self.subTest(path=path):
                status, headers, body = self.http("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get_content_type(), content_type)
                self.assertTrue(body)
        _, _, index = self.http("GET", "/")
        self.assertIn(b"/js/board.js", index)
        _, csp_headers, _ = self.http("GET", "/js/board.js")
        policy = csp_headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertIn("script-src 'self'", policy)

    def test_run_list_is_scoped_to_the_requested_project(self):
        first, second = self.project("First"), self.project("Second")
        first_run = self.run_for(self.request(first["id"])["id"])
        second_run = self.run_for(self.request(second["id"])["id"])
        self.assertEqual(self.api("GET", f"/api/runs?project_id={first['id']}", 200), [first_run])
        self.assertEqual(self.api("GET", f"/api/runs?project_id={second['id']}", 200), [second_run])
        self.assertEqual(self.api("GET", "/api/runs", 200), [first_run, second_run])
        self.assertEqual(self.api("GET", f"/api/runs?project_id={second['id']}", 200), [second_run])
        self.assertEqual(self.api("GET", "/api/runs?project_id=999", 200), [])

    def test_create_run_starts_queued_at_the_resolved_first_stage(self):
        project = self.project()
        custom = self.workflow(project["id"])
        self.api("PATCH", f"/api/projects/{project['id']}", 200, {"default_workflow_id": custom["id"]})
        run = self.run_for(self.request(project["id"])["id"])
        self.assertEqual(run["status"], "queued")
        self.assertEqual(run["stage"], "plan")
        self.assertEqual(run["workflow_id"], custom["id"])
        self.assertIsNone(run["started_at"])
        self.assertEqual(run["cost_usd"], 0.0)

        fallback_project = self.project("Fallback")
        fallback_run = self.run_for(self.request(fallback_project["id"])["id"])
        factory, = self.api("GET", f"/api/projects/{fallback_project['id']}/workflows", 200)
        self.assertEqual((factory["name"], factory["project_id"]), ("Factory", None))
        self.assertEqual(fallback_run["stage"], factory["definition"]["stages"][0]["id"])
        self.assertEqual(fallback_run["workflow_id"], factory["id"])

    def test_project_creation_rejects_a_missing_repo_path(self):
        error = self.api("POST", "/api/projects", 400, {
            "name": "Demo", "repo_path": str(self.root / "missing"),
        })
        self.assertEqual(set(error), {"error"})
        self.assertIn("repo_path", error["error"])
        self.assertEqual(self.api("GET", "/api/projects", 200), [])


if __name__ == "__main__":
    unittest.main()
