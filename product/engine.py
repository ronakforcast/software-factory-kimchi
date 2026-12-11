"""Workflow state machine and background run execution for the product control plane."""

from dataclasses import dataclass, field
import logging
from pathlib import Path
import subprocess
import threading

from . import db, kimchi, models


logger = logging.getLogger(__name__)

# Runtime data lives under product/.runs/ (gitignored), next to the package.
DEFAULT_RUNS_ROOT = Path(__file__).resolve().with_name(".runs")
BRANCH_PREFIX = "kimchi-factory"
# How often the watcher polls for queued runs and workers poll decisions/cancellation.
WATCH_INTERVAL = 1.0
CHECK_INTERVAL = 0.1


class EngineError(Exception):
    """A run could not be prepared, e.g. its git worktree could not be created."""


@dataclass
class _RunContext:
    """Everything one executing run needs across its stage handlers."""

    run_id: int
    request: dict
    stages: list
    repo_path: str
    sessions_dir: Path
    artifacts_dir: Path
    worktree: Path = None
    branch: str = None
    cancel_noted: bool = field(default=False)


class Engine:
    """Pick up queued runs and execute them, one worker thread per run."""

    def __init__(self, db_path, *, runs_root=None, watch_interval=WATCH_INTERVAL, check_interval=CHECK_INTERVAL):
        self.db_path = Path(db_path)
        self.runs_root = Path(runs_root).resolve() if runs_root is not None else DEFAULT_RUNS_ROOT
        self.watch_interval = watch_interval
        self.check_interval = check_interval
        self._stop = threading.Event()
        self._watcher = None
        self._lock = threading.Lock()
        self._active = set()

    def start(self):
        """Start the daemon watcher thread that claims queued runs."""
        if self._watcher is not None:
            return self
        self._stop.clear()
        self._watcher = threading.Thread(target=self._watch_loop, name="engine-watcher", daemon=True)
        self._watcher.start()
        return self

    def stop(self):
        """Stop the watcher; running workers are daemon threads and never block exit."""
        self._stop.set()
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            watcher.join(timeout=5)

    def _watch_loop(self):
        while True:
            try:
                self.claim_queued()
            except Exception:
                logger.exception("Engine queue poll failed")
            if self._stop.wait(self.watch_interval):
                return

    def claim_queued(self):
        """Spawn a worker for every queued run not already claimed by this engine."""
        for run_id in self.queued_run_ids():
            with self._lock:
                if run_id in self._active:
                    continue
                self._active.add(run_id)
            threading.Thread(target=self._worker, args=(run_id,), name=f"engine-run-{run_id}",
                             daemon=True).start()

    def queued_run_ids(self):
        with db.connect(self.db_path) as conn:
            return [row["id"] for row in
                    conn.execute("SELECT id FROM runs WHERE status = 'queued' ORDER BY id")]

    def _worker(self, run_id):
        try:
            self.execute_run(run_id)
        except Exception:
            logger.exception("Run %s crashed the engine worker", run_id)
            self._contain_crash(run_id)
        finally:
            with self._lock:
                self._active.discard(run_id)

    def _contain_crash(self, run_id):
        """Mark a crashed run failed without disturbing other runs or terminal states."""
        try:
            with db.connect(self.db_path, write=True) as conn:
                error = "Engine error while running the workflow"
                cursor = conn.execute(
                    "UPDATE runs SET status = 'failed', ended_at = ?, error = ? "
                    "WHERE id = ? AND status IN ('running', 'waiting')",
                    (models.utc_now(), error, run_id),
                )
                if cursor.rowcount == 1:
                    db.append_event(conn, run_id, "run", f"Run failed: {error}", {"error": error})
        except Exception:
            logger.exception("Run %s could not be marked failed after a crash", run_id)

    def execute_run(self, run_id):
        """Execute one queued run synchronously to a terminal state; return its status."""
        with db.connect(self.db_path, write=True) as conn:
            run = db.get_run(conn, run_id)
            if run["status"] != "queued":
                return run["status"]
            request = db.get_request(conn, run["request_id"])
            project = db.get_project(conn, run["project_id"])
            workflow = db.get_workflow(conn, run["workflow_id"])
            cursor = conn.execute(
                "UPDATE runs SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
                (models.utc_now(), run_id),
            )
            if cursor.rowcount != 1:
                return "cancelled"
            db.append_event(conn, run_id, "run", "Run started",
                            {"request": request["title"], "workflow": workflow["name"]})

        run_dir = self.runs_root / str(run_id)
        ctx = _RunContext(
            run_id=run_id, request=request, stages=workflow["definition"]["stages"],
            repo_path=project["repo_path"], sessions_dir=run_dir / "sessions",
            artifacts_dir=run_dir / "artifacts",
        )
        ctx.sessions_dir.mkdir(parents=True, exist_ok=True)
        ctx.artifacts_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._create_worktree(ctx)
        except EngineError as exc:
            return self._fail(ctx, str(exc))

        for stage in ctx.stages:
            if self._stop.is_set():
                return "stopped"
            if self._is_cancelled(run_id):
                return self._note_cancelled(ctx)
            self._begin_stage(ctx, stage)
            if stage["type"] == "agent":
                outcome = self._run_agent_stage(ctx, stage)
            elif stage["type"] == "deterministic":
                outcome = self._run_deterministic_stage(ctx, stage)
            else:
                outcome = self._run_human_stage(ctx, stage)
            if outcome is not None:
                return outcome
        return self._finish_passed(ctx)

    # -- stage handlers ------------------------------------------------------

    def _run_agent_stage(self, ctx, stage):
        stage_id = stage["id"]
        try:
            contract = kimchi.contract_path(ctx.repo_path, stage["agent"])
            model = kimchi.resolve_model(ctx.repo_path, stage["agent"])
        except kimchi.KimchiError as exc:
            return self._fail(ctx, str(exc), stage_id)
        task = kimchi.build_task(ctx.request, stage_id, self._prior_artifacts(ctx.run_id), ctx.artifacts_dir)
        result = kimchi.run_agent(
            task, model=model, sessions_dir=ctx.sessions_dir, contract_path=contract,
            worktree=ctx.worktree, cancelled=lambda: self._is_cancelled(ctx.run_id),
            poll_interval=self.check_interval,
        )
        if result.cancelled:
            return self._note_cancelled(ctx)
        if result.returncode != 0:
            error = f"Agent stage '{stage_id}' failed with exit code {result.returncode}"
            if result.stderr.strip():
                error += f": {kimchi.tail(result.stderr)}"
            return self._fail(ctx, error, stage_id)
        output = ctx.artifacts_dir / f"{stage_id}.md"
        if output.is_file():
            self._persist_artifact(ctx, stage_id, output)
        self._record_usage(ctx.run_id, ctx.sessions_dir)
        self._stage_completed(ctx, stage)
        return None

    def _run_deterministic_stage(self, ctx, stage):
        stage_id = stage["id"]
        result = kimchi.run_process(
            stage["command"], shell=True, cwd=ctx.worktree,
            cancelled=lambda: self._is_cancelled(ctx.run_id), poll_interval=self.check_interval,
        )
        if result.cancelled:
            return self._note_cancelled(ctx)
        output = result.stdout
        if result.stderr:
            output = f"{output}\n{result.stderr}" if output else result.stderr
        artifact = ctx.artifacts_dir / f"{stage_id}.log"
        artifact.write_text(output, encoding="utf-8")
        self._persist_artifact(ctx, stage_id, artifact)
        if result.returncode != 0:
            return self._fail(ctx, f"Deterministic stage '{stage_id}' failed with exit code "
                                   f"{result.returncode}", stage_id)
        self._stage_completed(ctx, stage)
        return None

    def _run_human_stage(self, ctx, stage):
        stage_id = stage["id"]
        with db.connect(self.db_path, write=True) as conn:
            approval = db.create_approval(conn, ctx.run_id, stage_id)
            db.append_event(conn, ctx.run_id, "approval", f"Approval requested for stage '{stage_id}'",
                            {"stage": stage_id, "approval_id": approval["id"]})
            conn.execute("UPDATE runs SET status = 'waiting' WHERE id = ? AND status = 'running'",
                         (ctx.run_id,))
        while not self._stop.is_set():
            if self._is_cancelled(ctx.run_id):
                return self._note_cancelled(ctx)
            with db.connect(self.db_path) as conn:
                row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval["id"],)).fetchone()
            if row is None:
                return self._fail(ctx, f"Approval for stage '{stage_id}' disappeared", stage_id)
            if row["status"] == "approved":
                with db.connect(self.db_path, write=True) as conn:
                    db.append_event(conn, ctx.run_id, "approval", f"Approval for stage '{stage_id}' approved",
                                    {"stage": stage_id, "decided_by": row["decided_by"], "note": row["note"]})
                    conn.execute("UPDATE runs SET status = 'running' WHERE id = ? AND status = 'waiting'",
                                 (ctx.run_id,))
                self._stage_completed(ctx, stage)
                return None
            if row["status"] == "rejected":
                with db.connect(self.db_path, write=True) as conn:
                    db.append_event(conn, ctx.run_id, "approval", f"Approval for stage '{stage_id}' rejected",
                                    {"stage": stage_id, "decided_by": row["decided_by"], "note": row["note"]})
                reason = row["note"] or "(no note provided)"
                return self._fail(ctx, f"Approval for stage '{stage_id}' rejected: {reason}", stage_id)
            self._stop.wait(self.check_interval)
        return "stopped"

    # -- state helpers -------------------------------------------------------

    def _create_worktree(self, ctx):
        """Create the run's git worktree and record branch and path on the run row."""
        branch = f"{BRANCH_PREFIX}/{ctx.run_id}"
        worktree = self.runs_root / str(ctx.run_id) / "worktree"
        try:
            result = subprocess.run(
                ["git", "worktree", "add", "-b", branch, str(worktree), "HEAD"],
                cwd=ctx.repo_path, capture_output=True, text=True,
            )
        except OSError as exc:
            raise EngineError(f"Could not run git for run {ctx.run_id}: {exc}") from None
        if result.returncode != 0:
            raise EngineError(f"Could not create git worktree '{worktree}' on branch '{branch}': "
                              f"{kimchi.tail(result.stderr)}")
        ctx.branch = branch
        ctx.worktree = worktree
        with db.connect(self.db_path, write=True) as conn:
            conn.execute("UPDATE runs SET branch = ?, worktree = ? WHERE id = ?",
                         (branch, str(worktree), ctx.run_id))
            db.append_event(conn, ctx.run_id, "worktree", f"Worktree ready on branch '{branch}'",
                            {"branch": branch, "worktree": str(worktree)})

    def _begin_stage(self, ctx, stage):
        with db.connect(self.db_path, write=True) as conn:
            conn.execute("UPDATE runs SET stage = ? WHERE id = ?", (stage["id"], ctx.run_id))
            db.append_event(conn, ctx.run_id, "stage", f"Stage '{stage['id']}' started",
                            {"stage": stage["id"], "type": stage["type"]})

    def _stage_completed(self, ctx, stage):
        with db.connect(self.db_path, write=True) as conn:
            db.append_event(conn, ctx.run_id, "stage", f"Stage '{stage['id']}' completed",
                            {"stage": stage["id"]})

    def _prior_artifacts(self, run_id):
        with db.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT stage, name, content FROM artifacts WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def _persist_artifact(self, ctx, stage_id, path):
        content = path.read_text(encoding="utf-8", errors="replace")
        with db.connect(self.db_path, write=True) as conn:
            row = db.add_artifact(conn, ctx.run_id, stage_id, path.name, path=str(path), content=content)
            db.append_event(conn, ctx.run_id, "artifact",
                            f"Artifact '{path.name}' saved for stage '{stage_id}'", {"artifact": row["id"]})

    def _record_usage(self, run_id, sessions_dir):
        """Store the transcripts' cumulative cost and tokens on the run row."""
        usage = kimchi.extract_usage(sessions_dir)
        with db.connect(self.db_path, write=True) as conn:
            conn.execute("UPDATE runs SET cost_usd = ?, tokens_total = ? WHERE id = ?",
                         (usage["cost_usd"], usage["tokens_total"], run_id))

    def _is_cancelled(self, run_id):
        with db.connect(self.db_path) as conn:
            return db.get_run(conn, run_id)["status"] == "cancelled"

    def _note_cancelled(self, ctx):
        with db.connect(self.db_path, write=True) as conn:
            self._emit_cancel_event(conn, ctx)
        self._record_usage(ctx.run_id, ctx.sessions_dir)
        return "cancelled"

    def _emit_cancel_event(self, conn, ctx):
        if ctx.cancel_noted:
            return
        ctx.cancel_noted = True
        run = db.get_run(conn, ctx.run_id)
        db.append_event(conn, ctx.run_id, "run", "Run cancelled", {"stage": run["stage"]})

    def _fail(self, ctx, error, stage_id=None):
        with db.connect(self.db_path, write=True) as conn:
            if stage_id is not None:
                db.append_event(conn, ctx.run_id, "stage", f"Stage '{stage_id}' failed: {error}",
                                {"stage": stage_id, "error": error})
            else:
                db.append_event(conn, ctx.run_id, "error", f"Run error: {error}", {"error": error})
            if self._transition_terminal(conn, ctx.run_id, "failed", error):
                db.append_event(conn, ctx.run_id, "run", f"Run failed: {error}", {"error": error})
            else:
                self._emit_cancel_event(conn, ctx)
        self._record_usage(ctx.run_id, ctx.sessions_dir)
        return "failed"

    def _finish_passed(self, ctx):
        self._record_usage(ctx.run_id, ctx.sessions_dir)
        with db.connect(self.db_path, write=True) as conn:
            if self._transition_terminal(conn, ctx.run_id, "passed", None):
                db.append_event(conn, ctx.run_id, "run", "Run passed",
                                {"stages": [stage["id"] for stage in ctx.stages]})
            else:
                self._emit_cancel_event(conn, ctx)
        return "passed"

    @staticmethod
    def _transition_terminal(conn, run_id, status, error):
        """Write a terminal status unless the run was already cancelled or decided."""
        cursor = conn.execute(
            "UPDATE runs SET status = ?, ended_at = ?, error = ? "
            "WHERE id = ? AND status IN ('running', 'waiting')",
            (status, models.utc_now(), error, run_id),
        )
        return cursor.rowcount == 1
