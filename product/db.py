"""SQLite storage for the local product, independent of factory job files."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3

from . import models


DEFAULT_DB_PATH = Path(__file__).resolve().with_name("factory.db")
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

# Workflow IDs on projects, requests and runs are deliberately not foreign keys:
# deleting a workflow must not change the recorded IDs or let a new workflow reuse one.
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS projects (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        repo_path TEXT NOT NULL,
        github_url TEXT,
        default_workflow_id INTEGER,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS workflows (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER REFERENCES projects(id),
        name TEXT NOT NULL,
        definition_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        workflow_id INTEGER,
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        acceptance TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY,
        request_id INTEGER NOT NULL REFERENCES requests(id),
        project_id INTEGER NOT NULL REFERENCES projects(id),
        workflow_id INTEGER NOT NULL,
        stage TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'waiting', 'passed', 'failed', 'cancelled')),
        branch TEXT,
        worktree TEXT,
        cost_usd REAL NOT NULL DEFAULT 0,
        tokens_total INTEGER NOT NULL DEFAULT 0,
        started_at TEXT,
        ended_at TEXT,
        error TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        ts TEXT NOT NULL,
        kind TEXT NOT NULL,
        message TEXT NOT NULL,
        data_json TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS artifacts (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        stage TEXT NOT NULL,
        name TEXT NOT NULL,
        path TEXT,
        content TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS approvals (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        stage TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
        decided_by TEXT,
        decided_at TEXT,
        note TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS workflows_by_project ON workflows(project_id)",
    "CREATE INDEX IF NOT EXISTS requests_by_project ON requests(project_id)",
    "CREATE INDEX IF NOT EXISTS runs_by_project ON runs(project_id)",
    "CREATE INDEX IF NOT EXISTS events_by_run ON events(run_id)",
    "CREATE INDEX IF NOT EXISTS artifacts_by_run ON artifacts(run_id)",
    "CREATE INDEX IF NOT EXISTS approvals_by_run ON approvals(run_id)",
)


@contextmanager
def connect(path, *, write=False):
    """Open one transaction and close its connection, including on failure."""
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            # Serialize writers before they resolve defaults or look up pending approvals.
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn


def initialize(path):
    with connect(path, write=True) as conn:
        for statement in SCHEMA:
            conn.execute(statement)
        # Seed only during first initialization, even if the template is later deleted.
        if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
            existing = conn.execute(
                "SELECT id FROM workflows WHERE project_id IS NULL AND name = ?", ("Factory",)
            ).fetchone()
            if existing is None:
                now = models.utc_now()
                conn.execute(
                    """INSERT INTO workflows (project_id, name, definition_json, created_at, updated_at)
                       VALUES (NULL, ?, ?, ?, ?)""",
                    ("Factory", json.dumps(FACTORY_DEFINITION), now, now),
                )
            conn.execute("PRAGMA user_version = 1")


class NotFound(LookupError):
    pass


class Conflict(ValueError):
    pass


def _get(conn, table, record_id, label):
    # Table and column names come from this module or the fixed model field maps.
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (record_id,)).fetchone()
    if row is None:
        raise NotFound(f"{label} not found")
    return row


def _insert(conn, table, fields):
    columns = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    cursor = conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(fields.values()))
    return cursor.lastrowid


def _update(conn, table, record_id, fields):
    assignments = ", ".join(f"{field} = ?" for field in fields)
    conn.execute(f"UPDATE {table} SET {assignments} WHERE id = ?", (*fields.values(), record_id))


def _check_workflow_id(conn, workflow_id, field):
    if workflow_id is not None:
        row = conn.execute("SELECT id FROM workflows WHERE id = ?", (workflow_id,)).fetchone()
        if row is None:
            raise models.ValidationError(f"{field} must reference an existing workflow")


def list_projects(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM projects ORDER BY id")]


def get_project(conn, project_id):
    return dict(_get(conn, "projects", project_id, "Project"))


def create_project(conn, data):
    fields = models.project_fields(data)
    _check_workflow_id(conn, fields.get("default_workflow_id"), "default_workflow_id")
    return get_project(conn, _insert(conn, "projects", {**fields, "created_at": models.utc_now()}))


def update_project(conn, project_id, data):
    get_project(conn, project_id)
    fields = models.project_fields(data, partial=True)
    _check_workflow_id(conn, fields.get("default_workflow_id"), "default_workflow_id")
    _update(conn, "projects", project_id, fields)
    return get_project(conn, project_id)


def list_workflows(conn, project_id):
    get_project(conn, project_id)
    rows = conn.execute(
        "SELECT * FROM workflows WHERE project_id IS NULL OR project_id = ? ORDER BY id", (project_id,)
    )
    return [models.workflow_row(row) for row in rows]


def get_workflow(conn, workflow_id):
    return models.workflow_row(_get(conn, "workflows", workflow_id, "Workflow"))


def create_workflow(conn, project_id, data):
    get_project(conn, project_id)
    fields = models.workflow_fields(data)
    now = models.utc_now()
    workflow_id = _insert(conn, "workflows", {
        **fields, "project_id": project_id, "created_at": now, "updated_at": now,
    })
    return get_workflow(conn, workflow_id)


def update_workflow(conn, workflow_id, data):
    get_workflow(conn, workflow_id)
    fields = models.workflow_fields(data, partial=True)
    _update(conn, "workflows", workflow_id, {**fields, "updated_at": models.utc_now()})
    return get_workflow(conn, workflow_id)


def delete_workflow(conn, workflow_id):
    if not conn.execute("DELETE FROM workflows WHERE id = ?", (workflow_id,)).rowcount:
        raise NotFound("Workflow not found")


def _resolve_workflow(conn, *candidate_ids):
    for workflow_id in candidate_ids:
        if workflow_id is not None:
            row = conn.execute("SELECT * FROM workflows WHERE id = ?", (workflow_id,)).fetchone()
            if row is not None:
                return row
    return conn.execute(
        "SELECT * FROM workflows WHERE project_id IS NULL AND name = ? ORDER BY id LIMIT 1", ("Factory",)
    ).fetchone()


def list_requests(conn, project_id):
    get_project(conn, project_id)
    rows = conn.execute("SELECT * FROM requests WHERE project_id = ? ORDER BY id", (project_id,))
    return [dict(row) for row in rows]


def get_request(conn, request_id):
    return dict(_get(conn, "requests", request_id, "Request"))


def create_request(conn, project_id, data):
    project = get_project(conn, project_id)
    fields = models.request_fields(data)
    _check_workflow_id(conn, fields["workflow_id"], "workflow_id")
    if fields["workflow_id"] is None:
        default = _resolve_workflow(conn, project["default_workflow_id"])
        if default is not None:
            fields["workflow_id"] = default["id"]
    request_id = _insert(conn, "requests", {**fields, "project_id": project_id, "created_at": models.utc_now()})
    return get_request(conn, request_id)


def list_runs(conn, project_id=None):
    if project_id is None:
        rows = conn.execute("SELECT * FROM runs ORDER BY id")
    else:
        rows = conn.execute("SELECT * FROM runs WHERE project_id = ? ORDER BY id", (project_id,))
    return [dict(row) for row in rows]


def get_run(conn, run_id):
    return dict(_get(conn, "runs", run_id, "Run"))


def create_run(conn, request_id, data):
    request = get_request(conn, request_id)
    project = get_project(conn, request["project_id"])
    workflow = _resolve_workflow(
        conn, models.optional_id(data, "workflow_id"), request["workflow_id"], project["default_workflow_id"],
    )
    if workflow is None:
        raise Conflict("No workflow can be resolved for this request")
    definition = models.workflow_row(workflow)["definition"]
    run_id = _insert(conn, "runs", {
        "request_id": request_id,
        "project_id": project["id"],
        "workflow_id": workflow["id"],
        "stage": definition["stages"][0]["id"],
        "status": "queued",
    })
    return get_run(conn, run_id)


def append_event(conn, run_id, kind, message, data=None):
    event_id = _insert(conn, "events", {
        "run_id": run_id, "ts": models.utc_now(), "kind": kind, "message": message,
        "data_json": json.dumps(data, allow_nan=False) if data is not None else None,
    })
    return models.event_row(_get(conn, "events", event_id, "Event"))


def list_events(conn, run_id, after=0):
    get_run(conn, run_id)
    rows = conn.execute(
        "SELECT * FROM events WHERE run_id = ? AND id > ? ORDER BY id",
        (run_id, max(-(1 << 63), min(after, models.MAX_ID))),
    )
    return [models.event_row(row) for row in rows]


def add_artifact(conn, run_id, stage, name, *, path=None, content=None):
    artifact_id = _insert(conn, "artifacts", {
        "run_id": run_id, "stage": stage, "name": name, "path": path, "content": content,
        "created_at": models.utc_now(),
    })
    return dict(_get(conn, "artifacts", artifact_id, "Artifact"))


def create_approval(conn, run_id, stage):
    approval_id = _insert(conn, "approvals", {"run_id": run_id, "stage": stage, "status": "pending"})
    return dict(_get(conn, "approvals", approval_id, "Approval"))


def run_detail(conn, run_id):
    run = get_run(conn, run_id)
    rows = conn.execute("SELECT * FROM events WHERE run_id = ? ORDER BY id", (run_id,))
    run["events"] = [models.event_row(row) for row in rows]
    for table in ("artifacts", "approvals"):
        rows = conn.execute(f"SELECT * FROM {table} WHERE run_id = ? ORDER BY id", (run_id,))
        run[table] = [dict(row) for row in rows]
    return run


def decide_approval(conn, run_id, data, *, status):
    get_run(conn, run_id)
    fields = models.decision_fields(data)
    stage = fields.pop("stage")
    pending = conn.execute(
        """SELECT id FROM approvals WHERE run_id = ? AND status = 'pending'
           AND (? IS NULL OR stage = ?) ORDER BY id LIMIT 1""",
        (run_id, stage, stage),
    ).fetchone()
    if pending is None:
        raise Conflict("Run has no matching pending approval")
    approval_id = pending["id"]
    _update(conn, "approvals", approval_id, {**fields, "status": status, "decided_at": models.utc_now()})
    return dict(_get(conn, "approvals", approval_id, "Approval"))


def cancel_run(conn, run_id):
    run = get_run(conn, run_id)
    if run["status"] not in ("queued", "running", "waiting"):
        raise Conflict(f"Run is already {run['status']}")
    _update(conn, "runs", run_id, {"status": "cancelled", "ended_at": models.utc_now()})
    return get_run(conn, run_id)
