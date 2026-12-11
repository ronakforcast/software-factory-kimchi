"""Route the local JSON API to one SQLite transaction per request."""

from dataclasses import dataclass
from functools import partial
import re
from typing import Callable
from urllib.parse import parse_qs

from . import db, models


class APIError(Exception):
    def __init__(self, status, message, *, headers=None):
        super().__init__(message)
        self.status = status
        self.headers = headers or {}


def _query_integer(query, field, default=None):
    values = query.get(field)
    if values is None:
        return default
    if len(values) == 1 and re.fullmatch(r"[+-]?[0-9]+", values[0]):
        try:
            return int(values[0])
        except ValueError:
            pass
    raise models.ValidationError(f"{field} must be an integer")


def _runs(conn, query):
    project_id = _query_integer(query, "project_id")
    if project_id is not None and not 1 <= project_id <= models.MAX_ID:
        raise models.ValidationError("project_id must be a positive integer ID")
    return db.list_runs(conn, project_id)


def _events(conn, run_id, query):
    return db.list_events(conn, run_id, _query_integer(query, "after", 0))


@dataclass(frozen=True)
class Endpoint:
    status: int
    handler: Callable
    body: bool = False
    query: bool = False


ROUTES = (
    (r"health", {"GET": Endpoint(200, lambda conn: {"status": "ok"})}),
    (r"projects", {
        "GET": Endpoint(200, db.list_projects),
        "POST": Endpoint(201, db.create_project, body=True),
    }),
    (r"projects/([0-9]+)", {
        "GET": Endpoint(200, db.get_project),
        "PATCH": Endpoint(200, db.update_project, body=True),
    }),
    (r"projects/([0-9]+)/workflows", {
        "GET": Endpoint(200, db.list_workflows),
        "POST": Endpoint(201, db.create_workflow, body=True),
    }),
    (r"workflows/([0-9]+)", {
        "GET": Endpoint(200, db.get_workflow),
        "PUT": Endpoint(200, db.update_workflow, body=True),
        "DELETE": Endpoint(204, db.delete_workflow),
    }),
    (r"projects/([0-9]+)/requests", {
        "GET": Endpoint(200, db.list_requests),
        "POST": Endpoint(201, db.create_request, body=True),
    }),
    (r"requests/([0-9]+)", {"GET": Endpoint(200, db.get_request)}),
    (r"requests/([0-9]+)/runs", {"POST": Endpoint(201, db.create_run, body=True)}),
    (r"runs", {"GET": Endpoint(200, _runs, query=True)}),
    (r"runs/([0-9]+)", {"GET": Endpoint(200, db.run_detail)}),
    (r"runs/([0-9]+)/events", {"GET": Endpoint(200, _events, query=True)}),
    (r"runs/([0-9]+)/approve", {
        "POST": Endpoint(200, partial(db.decide_approval, status="approved"), body=True),
    }),
    (r"runs/([0-9]+)/reject", {
        "POST": Endpoint(200, partial(db.decide_approval, status="rejected"), body=True),
    }),
    (r"runs/([0-9]+)/cancel", {"POST": Endpoint(200, db.cancel_run)}),
)


def _route(method, path):
    if path.startswith("/api/"):
        for pattern, methods in ROUTES:
            match = re.fullmatch(pattern, path[5:])
            if match is None:
                continue
            if method not in methods:
                raise APIError(405, "Method not allowed", headers={"Allow": ", ".join(methods)})
            try:
                ids = [int(value) for value in match.groups()]
                if all(1 <= value <= models.MAX_ID for value in ids):
                    return methods[method], ids
            except ValueError:
                pass
            break
    raise APIError(404, "API route not found")


def dispatch(db_path, method, path, query_string, read_json):
    endpoint, args = _route(method, path)
    write = method != "GET"
    if write:
        body = read_json()
        if endpoint.body:
            args.append(body)
    if endpoint.query:
        args.append(parse_qs(query_string, keep_blank_values=True))
    try:
        with db.connect(db_path, write=write) as conn:
            return endpoint.status, endpoint.handler(conn, *args)
    except models.ValidationError as exc:
        raise APIError(400, str(exc)) from None
    except db.NotFound as exc:
        raise APIError(404, str(exc)) from None
    except db.Conflict as exc:
        raise APIError(409, str(exc)) from None
