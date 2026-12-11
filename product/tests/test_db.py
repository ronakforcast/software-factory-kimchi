import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from product import db, models


SCHEMA = {
    "projects": "id name repo_path github_url default_workflow_id created_at",
    "workflows": "id project_id name definition_json created_at updated_at",
    "requests": "id project_id workflow_id title body acceptance created_at",
    "runs": "id request_id project_id workflow_id stage status branch worktree cost_usd "
            "tokens_total started_at ended_at error",
    "events": "id run_id ts kind message data_json",
    "artifacts": "id run_id stage name path content created_at",
    "approvals": "id run_id stage status decided_by decided_at note",
}

FACTORY_DEFINITION = {
    "name": "Factory",
    "stages": [
        {"id": "intake", "name": "Intake", "type": "agent", "agent": "intake"},
        {"id": "spec", "name": "Spec", "type": "agent", "agent": "spec-writer"},
        {"id": "build", "name": "Build", "type": "agent", "agent": "builder"},
        {"id": "gate", "name": "Gate", "type": "deterministic", "command": "factory/checks.sh"},
        {"id": "review", "name": "Review", "type": "agent", "agent": "reviewer-code"},
        {"id": "approve", "name": "Approve", "type": "human"},
    ],
}


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "product.db"
        db.initialize(self.path)

    def test_initializes_schema_and_seeds_factory_once(self):
        for _ in range(2):
            with db.connect(self.path) as conn:
                for table, columns in SCHEMA.items():
                    with self.subTest(table=table):
                        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
                        self.assertEqual([column["name"] for column in info], columns.split())
                        self.assertEqual((info[0]["type"], info[0]["pk"]), ("INTEGER", 1))
                rows = conn.execute("SELECT * FROM workflows").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["name"], "Factory")
                self.assertIsNone(rows[0]["project_id"])
                self.assertEqual(json.loads(rows[0]["definition_json"]), FACTORY_DEFINITION)
                self.assertRegex(rows[0]["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            db.initialize(self.path)

    def test_project_workflow_request_and_run_survive_reopen(self):
        definition = {"stages": [{"id": "verify", "name": "Verify", "type": "human"}]}
        with db.connect(self.path, write=True) as conn:
            project = db.create_project(conn, {"name": "Demo's repo", "repo_path": str(self.root)})
            workflow = db.create_workflow(conn, project["id"], {"name": "Custom", "definition": definition})
            project = db.update_project(conn, project["id"], {"default_workflow_id": workflow["id"]})
            workflow = db.update_workflow(conn, workflow["id"], {"name": "Custom checks"})
            request = db.create_request(conn, project["id"], {"title": "Work request"})
            run = db.create_run(conn, request["id"], {})

        db.initialize(self.path)
        with db.connect(self.path) as conn:
            self.assertEqual(db.list_projects(conn), [project])
            self.assertEqual(db.get_project(conn, project["id"]), project)
            self.assertEqual(db.list_workflows(conn, project["id"])[1:], [workflow])
            self.assertEqual(db.get_workflow(conn, workflow["id"])["definition"], definition)
            self.assertEqual(db.list_requests(conn, project["id"]), [request])
            self.assertEqual(db.get_request(conn, request["id"])["workflow_id"], workflow["id"])
            self.assertEqual((request["body"], request["acceptance"]), ("", ""))
            self.assertEqual(db.list_runs(conn, project["id"]), [run])
            self.assertEqual(db.get_run(conn, run["id"]), run)
            self.assertEqual((run["stage"], run["status"]), ("verify", "queued"))
            self.assertEqual((run["cost_usd"], run["tokens_total"]), (0.0, 0))
            for field in ("branch", "worktree", "started_at", "ended_at", "error"):
                self.assertIsNone(run[field])

        with db.connect(self.path, write=True) as conn:
            db.delete_workflow(conn, workflow["id"])
            with self.assertRaises(db.NotFound):
                db.get_workflow(conn, workflow["id"])
            self.assertEqual(db.get_request(conn, request["id"]), request)
            self.assertEqual(db.get_run(conn, run["id"]), run)
            replacement = db.create_workflow(conn, project["id"], {"name": "New", "definition": definition})
            self.assertNotEqual(replacement["id"], workflow["id"])
            self.assertEqual(db.create_run(conn, request["id"], {})["stage"], "intake")

    def test_initialization_preserves_removal_of_global_template(self):
        with db.connect(self.path, write=True) as conn:
            project = db.create_project(conn, {"name": "Demo", "repo_path": str(self.root)})
            factory, = db.list_workflows(conn, project["id"])
            db.delete_workflow(conn, factory["id"])

        db.initialize(self.path)
        with db.connect(self.path, write=True) as conn:
            self.assertEqual(db.list_workflows(conn, project["id"]), [])
            request = db.create_request(conn, project["id"], {"title": "Needs a workflow"})
            self.assertIsNone(request["workflow_id"])
            with self.assertRaises(db.Conflict):
                db.create_run(conn, request["id"], {})

    def test_validation_normalizes_home_directory_and_checks_optional_fields(self):
        with patch.dict("os.environ", {"HOME": str(self.root)}):
            fields = models.project_fields({"name": "Demo", "repo_path": "~"})
        self.assertEqual(fields["repo_path"], str(self.root.resolve()))
        for value in (None, False, "1", 1.5, 1 << 63):
            with self.subTest(workflow_id=value), self.assertRaisesRegex(models.ValidationError, "workflow_id"):
                models.request_fields({"title": "Demo", "workflow_id": value})
        self.assertEqual(models.request_fields({"title": "Demo"}), {
            "title": "Demo", "body": "", "acceptance": "", "workflow_id": None,
        })
        with self.assertRaisesRegex(models.ValidationError, "repo_path"):
            models.project_fields({"name": "Demo", "repo_path": str(self.path)})
        with self.assertRaisesRegex(models.ValidationError, "definition.stages"):
            models.workflow_fields({"name": "Demo", "definition": {"stages": [{}]}})
