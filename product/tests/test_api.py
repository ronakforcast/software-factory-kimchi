from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from product import db
from product.server import create_server


class APITests(unittest.TestCase):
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
        if status == 204:
            self.assertEqual(response, b"")
            return None
        self.assertEqual(headers.get_content_type(), "application/json")
        return json.loads(response)

    def test_health_and_api_routing(self):
        self.assertEqual(self.api("GET", "/api/health", 200), {"status": "ok"})
        self.assertEqual(set(self.api("GET", "/api/does-not-exist", 404)), {"error"})
        self.assertEqual(set(self.api("TRACE", "/api/projects", 405)), {"error"})
        status, headers, _ = self.http("PUT", "/api/projects/1")
        self.assertEqual(status, 405)
        self.assertEqual(headers["Allow"], "GET, PATCH")

    def project(self, name="demo"):
        return self.api("POST", "/api/projects", 201, {"name": name, "repo_path": str(self.root)})

    def workflow(self, project_id, stage="verify"):
        return self.api("POST", f"/api/projects/{project_id}/workflows", 201, {
            "name": "Custom",
            "definition": {"stages": [{"id": stage, "name": "Verify", "type": "human"}]},
        })

    def request(self, project_id, **fields):
        return self.api("POST", f"/api/projects/{project_id}/requests", 201, {"title": "My request", **fields})

    def run_for(self, request_id):
        return self.api("POST", f"/api/requests/{request_id}/runs", 201)

    def test_projects_create_read_and_patch(self):
        self.assertEqual(self.api("GET", "/api/projects", 200), [])
        project = self.project("Demo's repo 🛠")
        self.assertEqual(set(project), {"id", "name", "repo_path", "github_url", "default_workflow_id", "created_at"})
        self.assertEqual(project["repo_path"], str(self.root.resolve()))
        url = f"/api/projects/{project['id']}"
        workflow = self.workflow(project["id"])
        repo = self.root / "another repo"
        repo.mkdir()
        updated = self.api("PATCH", url, 200, {
            "name": "Renamed", "repo_path": str(repo), "github_url": "https://example.test/demo",
            "default_workflow_id": workflow["id"],
        })
        self.assertEqual(updated, {
            **project, "name": "Renamed", "repo_path": str(repo.resolve()), "github_url": "https://example.test/demo",
            "default_workflow_id": workflow["id"],
        })
        self.assertEqual(self.api("GET", url, 200), updated)
        self.assertEqual(self.api("GET", "/api/projects", 200), [updated])
        self.assertIn("name", self.api("PATCH", url, 400, {})["error"])
        self.assertIn("default_workflow_id", self.api("PATCH", url, 400, {"default_workflow_id": 999})["error"])
        self.assertIn("github_url", self.api("PATCH", url, 400, {"github_url": None})["error"])
        self.api("GET", "/api/projects/999", 404)
        self.api("PATCH", "/api/projects/999", 404, {"name": "Missing"})

    def test_project_validation_and_malformed_json(self):
        bad_projects = [
            ({"repo_path": str(self.root)}, "name"),
            ({"name": " ", "repo_path": str(self.root)}, "name"),
            ({"name": "Demo", "repo_path": str(self.root / "missing")}, "repo_path"),
            ({"name": "Demo", "repo_path": str(self.path)}, "repo_path"),
            ({"name": "Demo", "repo_path": False}, "repo_path"),
            ({"name": "Demo", "repo_path": str(self.root), "default_workflow_id": True}, "default_workflow_id"),
        ]
        for body, field in bad_projects:
            with self.subTest(body=body):
                error = self.api("POST", "/api/projects", 400, body)
                self.assertEqual(set(error), {"error"})
                self.assertIn(field, error["error"])
        for malformed in (b"{", b"[]", b"null", b'{"name": NaN}', bytes([255])):
            with self.subTest(malformed=malformed):
                status, headers, body = self.http("POST", "/api/projects", malformed)
                self.assertEqual(status, 400)
                self.assertEqual(headers.get_content_type(), "application/json")
                self.assertIn("JSON", json.loads(body)["error"])
        self.assertEqual(self.api("GET", "/api/projects", 200), [])

    def test_workflows_are_scoped_and_updates_are_partial(self):
        first, second = self.project(), self.project("Other")
        first_url = f"/api/projects/{first['id']}/workflows"
        second_url = f"/api/projects/{second['id']}/workflows"
        factory, = self.api("GET", first_url, 200)
        self.assertEqual((factory["name"], factory["project_id"]), ("Factory", None))
        workflow = self.workflow(first["id"])
        self.assertEqual(set(workflow), {"id", "project_id", "name", "definition", "created_at", "updated_at"})
        url = f"/api/workflows/{workflow['id']}"
        self.assertEqual(self.api("GET", url, 200), workflow)
        updated = self.api("PUT", url, 200, {"name": "Manual"})
        self.assertEqual(updated["name"], "Manual")
        self.assertEqual(updated["definition"], workflow["definition"])
        replacement = {"stages": [{"id": "test", "name": "Test", "type": "deterministic", "command": "checks.sh"}]}
        updated = self.api("PUT", url, 200, {"definition": replacement})
        self.assertEqual(updated["definition"], replacement)
        self.assertEqual(updated["created_at"], workflow["created_at"])
        self.assertGreaterEqual(updated["updated_at"], workflow["updated_at"])
        self.assertEqual(self.api("GET", first_url, 200), [factory, updated])
        self.assertEqual(self.api("GET", second_url, 200), [factory])
        self.api("PUT", url, 400, {})
        self.api("DELETE", url, 204)
        for method in ("GET", "PUT", "DELETE"):
            self.api(method, url, 404)
        for method in ("GET", "POST"):
            self.api(method, "/api/projects/999/workflows", 404)

    def test_rejects_malformed_workflow_definitions(self):
        project_id = self.project()["id"]
        url = f"/api/projects/{project_id}/workflows"
        human = {"id": "review", "name": "Review", "type": "human"}
        cases = [
            ("{not JSON}", "definition"),
            ({}, "stages"),
            ({"stages": []}, "stages"),
            ({"stages": ["review"]}, "stages[0]"),
            ({"stages": [{**human, "id": " "}]}, ".id"),
            ({"stages": [{**human, "name": None}]}, ".name"),
            ({"stages": [{**human, "type": "unknown"}]}, ".type"),
            ({"stages": [{**human, "type": "agent"}]}, ".agent"),
            ({"stages": [{**human, "type": "deterministic"}]}, ".command"),
            ({"stages": [human, human]}, "unique"),
        ]
        for definition, field in cases:
            with self.subTest(definition=definition):
                error = self.api("POST", url, 400, {"name": "Bad workflow", "definition": definition})
                self.assertIn(field, error["error"])
        self.assertIn("name", self.api("POST", url, 400, {"name": " ", "definition": {"stages": [human]}})["error"])
        self.assertEqual(len(self.api("GET", url, 200)), 1)

    def test_full_create_read_flow_survives_server_restart(self):
        project = self.project()
        workflow = self.workflow(project["id"])
        request = self.request(project["id"], body="Implement it", acceptance="Tests pass")
        self.assertEqual(set(request), {"id", "project_id", "workflow_id", "title", "body", "acceptance", "created_at"})
        run = self.run_for(request["id"])
        run_url = f"/api/runs/{run['id']}"
        project_url = f"/api/projects/{project['id']}"
        factory, scoped = self.api("GET", project_url + "/workflows", 200)
        self.assertEqual(scoped, workflow)
        self.assertEqual([stage["id"] for stage in factory["definition"]["stages"]], [
            "intake", "spec", "build", "gate", "review", "approve",
        ])
        self.assertEqual(request["workflow_id"], factory["id"])
        self.assertEqual(run, {
            "id": run["id"], "request_id": request["id"], "project_id": project["id"], "workflow_id": factory["id"],
            "stage": "intake", "status": "queued", "branch": None, "worktree": None, "cost_usd": 0.0,
            "tokens_total": 0, "started_at": None, "ended_at": None, "error": None,
        })
        detail = {**run, "events": [], "artifacts": [], "approvals": []}
        self.assertEqual(self.api("GET", run_url, 200), detail)
        self.assertEqual(self.api("GET", f"/api/requests/{request['id']}", 200), request)
        self.assertEqual(self.api("GET", "/api/runs", 200), [run])
        self.assertEqual(self.api("GET", f"/api/runs?project_id={project['id']}", 200), [run])
        self.assertEqual(self.api("GET", "/api/runs?project_id=999", 200), [])
        self.api("GET", "/api/runs?project_id=bad", 400)
        self.assertEqual(list(self.root.iterdir()), [self.path])

        self.server_stack.close()
        self.port = self.server_stack.enter_context(self.running_server())
        self.assertEqual(self.api("GET", "/api/projects", 200), [project])
        self.assertEqual(self.api("GET", project_url + "/workflows", 200), [factory, workflow])
        self.assertEqual(self.api("GET", project_url + "/requests", 200), [request])
        self.assertEqual(self.api("GET", run_url, 200), detail)

    def test_request_validation_and_workflow_resolution_precedence(self):
        project_id = self.project()["id"]
        project_url = f"/api/projects/{project_id}"
        request_url = project_url + "/requests"
        factory, = self.api("GET", project_url + "/workflows", 200)
        base = self.workflow(project_id, "base")
        override = self.workflow(project_id, "override")
        self.api("PATCH", project_url, 200, {"default_workflow_id": base["id"]})
        request = self.request(project_id)
        self.assertEqual(request["workflow_id"], base["id"])
        run_url = f"/api/requests/{request['id']}/runs"
        self.api("PATCH", project_url, 200, {"default_workflow_id": override["id"]})
        self.assertEqual(self.api("POST", run_url, 201)["stage"], "base")
        self.assertEqual(self.api("POST", run_url, 201, {"workflow_id": factory["id"]})["stage"], "intake")
        explicit = self.request(project_id, workflow_id=factory["id"])
        self.assertEqual(explicit["workflow_id"], factory["id"])
        self.api("DELETE", f"/api/workflows/{base['id']}", 204)
        self.assertEqual(self.api("POST", run_url, 201)["stage"], "override")
        self.api("DELETE", f"/api/workflows/{override['id']}", 204)
        self.assertEqual(self.api("POST", run_url, 201)["stage"], "intake")
        self.api("DELETE", f"/api/workflows/{factory['id']}", 204)
        self.api("POST", run_url, 409)
        for fields, field in (({"title": " "}, "title"), ({"workflow_id": 999}, "workflow_id"),
                              ({"body": []}, "body"), ({"acceptance": 0}, "acceptance")):
            with self.subTest(field=field):
                self.assertIn(field, self.api("POST", request_url, 400, {"title": "Title", **fields})["error"])
        self.api("GET", "/api/requests/999", 404)
        self.api("POST", "/api/requests/999/runs", 404)
        for method in ("GET", "POST"):
            self.api(method, "/api/projects/999/requests", 404)

    def test_run_history_and_event_cursor(self):
        request_id = self.request(self.project()["id"])["id"]
        run = self.run_for(request_id)
        other = self.run_for(request_id)
        with db.connect(self.path, write=True) as conn:
            first = db.append_event(conn, run["id"], "status", "Queued")
            db.append_event(conn, other["id"], "status", "Another run")
            second = db.append_event(conn, run["id"], "log", "Check passed", {"result": ["ok"]})
            third = db.append_event(conn, run["id"], "log", "Check saved")
            artifact = db.add_artifact(conn, run["id"], "gate", "checks.md", path="checks.md", content="PASS")
            approval = db.create_approval(conn, run["id"], "approve")
        self.assertEqual(set(second), {"id", "run_id", "ts", "kind", "message", "data"})
        self.assertIsNone(first["data"])
        self.assertEqual(second["data"], {"result": ["ok"]})
        run_url = f"/api/runs/{run['id']}"
        self.assertEqual(self.api("GET", run_url, 200), {
            **run, "events": [first, second, third], "artifacts": [artifact], "approvals": [approval],
        })
        self.assertEqual(self.api("GET", run_url + "/events", 200), [first, second, third])
        self.assertEqual(self.api("GET", run_url + f"/events?after={first['id']}", 200), [second, third])
        self.assertEqual(self.api("GET", run_url + f"/events?after={third['id']}", 200), [])
        for after in ("abc", "", "1.1"):
            self.assertIn("after", self.api("GET", run_url + f"/events?after={after}", 400)["error"])
        self.api("GET", "/api/runs/999", 404)
        self.api("GET", "/api/runs/999/events", 404)

    def test_records_approvals_and_cancellation_without_running_work(self):
        run = self.run_for(self.request(self.project()["id"])["id"])
        run_url = f"/api/runs/{run['id']}"
        with db.connect(self.path, write=True) as conn:
            pending = db.create_approval(conn, run["id"], "approve")
            other = db.create_approval(conn, run["id"], "other")
        self.api("POST", run_url + "/approve", 409, {"stage": "missing"})
        approved = self.api("POST", run_url + "/approve", 200, {"decided_by": "reviewer", "note": "OK", "stage": "approve"})
        self.assertEqual(approved, {**pending, "status": "approved", "decided_by": "reviewer", "note": "OK",
                                    "decided_at": approved["decided_at"]})
        self.assertRegex(approved["decided_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.api("POST", run_url + "/approve", 409, {"stage": "approve"})
        rejected = self.api("POST", run_url + "/reject", 200)
        self.assertEqual(rejected, {**other, "status": "rejected", "decided_by": "local", "note": None,
                                    "decided_at": rejected["decided_at"]})
        self.assertRegex(rejected["decided_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.api("POST", run_url + "/reject", 409)
        self.assertEqual(self.api("GET", run_url, 200), {
            **run, "events": [], "artifacts": [], "approvals": [approved, rejected],
        })
        cancelled = self.api("POST", run_url + "/cancel", 200)
        self.assertEqual(cancelled, {**run, "status": "cancelled", "ended_at": cancelled["ended_at"]})
        self.assertRegex(cancelled["ended_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.api("POST", run_url + "/cancel", 409)
        for action in ("approve", "reject", "cancel"):
            self.api("POST", f"/api/runs/999/{action}", 404)

    def test_concurrent_approval_requests_cannot_both_decide(self):
        run_id = self.run_for(self.request(self.project()["id"])["id"])["id"]
        with db.connect(self.path, write=True) as conn:
            db.create_approval(conn, run_id, "approve")
        with ThreadPoolExecutor(2) as pool:
            results = pool.map(lambda action: self.http("POST", f"/api/runs/{run_id}/{action}")[0], ("approve", "reject"))
            self.assertEqual(sorted(results), [200, 409])

    def test_external_hosts_and_cross_origin_writes_are_blocked(self):
        status, _, _ = self.http("GET", "/api/projects", headers={"Host": "example.test"})
        self.assertEqual(status, 403)
        run = self.run_for(self.request(self.project()["id"])["id"])
        url = f"/api/runs/{run['id']}/cancel"
        for headers in ({"Origin": "https://example.test"}, {"Sec-Fetch-Site": "same-site"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.http("POST", url, headers=headers)[0], 403)
        self.assertEqual(self.api("GET", f"/api/runs/{run['id']}", 200)["status"], "queued")

    def test_static_paths_are_confined_to_static_root(self):
        public = self.root / "static"
        public.mkdir()
        secret = self.root / "private.js"
        secret.write_text("private fixture content", encoding="utf-8")
        (public / "linked.js").symlink_to(secret)
        (public / "valid.js").write_text("export {};", encoding="utf-8")
        with patch("product.server.STATIC_ROOT", public.resolve()):
            self.assertEqual(self.http("GET", "/valid.js")[0], 200)
            for path in ("/%2e%2e/private.js", "/nested/%2e%2e%2f%2e%2e/private.js", "/linked.js"):
                with self.subTest(path=path):
                    status, _, body = self.http("GET", path)
                    self.assertEqual(status, 404)
                    self.assertNotIn(b"private fixture content", body)
            self.assertEqual(self.api("GET", "/api/health", 200), {"status": "ok"})

    def test_serves_shell_and_assets_with_correct_types(self):
        for path, content_type in (("/", "text/html"), ("/index.html", "text/html"), ("/css/app.css", "text/css"),
                                   ("/js/api.js", "application/javascript"), ("/js/app.js", "application/javascript")):
            with self.subTest(path=path):
                status, headers, body = self.http("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get_content_type(), content_type)
                self.assertTrue(body)
                if content_type == "text/html":
                    for expected in (b"/css/app.css", b"/js/api.js", b"/js/app.js", b"board", b"workflows", b"runs", b"projects"):
                        self.assertIn(expected, body.lower())
        self.assertEqual(self.http("GET", "/missing.css")[0], 404)
