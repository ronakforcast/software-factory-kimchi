"""Loopback HTTP transport for the API and the static application shell."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
from urllib.parse import unquote

from . import api, db
from .engine import Engine


HOST = "127.0.0.1"
DEFAULT_PORT = 5180
STATIC_ROOT = Path(__file__).resolve().with_name("static")
STATIC_TYPES = {".html": "text/html", ".css": "text/css", ".js": "application/javascript"}
MAX_JSON_BYTES = 1024 * 1024


def _reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


class ProductServer(ThreadingHTTPServer):
    def __init__(self, port, db_path):
        self.db_path = Path(db_path).expanduser().resolve()
        db.initialize(self.db_path)
        self.engine = None
        super().__init__((HOST, port), RequestHandler)
        hosts = (HOST, "localhost")
        self.allowed_hosts = {f"{host}:{self.server_port}" for host in hosts}
        if self.server_port == 80:
            self.allowed_hosts.update(hosts)

    def start_engine(self, runs_root=None):
        """Start the background run engine; its threads are daemons and never block exit."""
        if self.engine is None:
            self.engine = Engine(self.db_path, runs_root=runs_root)
            self.engine.start()
        return self.engine

    def server_close(self):
        if self.engine is not None:
            self.engine.stop()
        super().server_close()


class RequestHandler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format, *args):
        logging.getLogger(__name__).debug(format, *args)

    def __getattr__(self, name):
        # Route every HTTP method, including unknown ones, through the same 404/405 handling.
        if name.startswith("do_"):
            return self._handle_request
        raise AttributeError(name)

    def _handle_request(self):
        raw_path, _, query = self.path.partition("?")
        try:
            path = unquote(raw_path, errors="strict")
        except UnicodeDecodeError:
            path = raw_path

        # A public hostname must not reach this service through DNS rebinding.
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self.server.allowed_hosts:
            self._json(403, {"error": "Only loopback Host headers are allowed"})
            return
        if path == "/api" or path.startswith("/api/"):
            try:
                status, payload = api.dispatch(self.server.db_path, self.command, path, query, self._read_json)
            except api.APIError as exc:
                self._json(exc.status, {"error": str(exc)}, exc.headers)
            except Exception:
                logging.getLogger(__name__).exception("Product API request failed")
                self._json(500, {"error": "Internal server error"})
            else:
                self._json(status, payload)
        else:
            self._static(path)

    def _read_json(self):
        origins = self.headers.get_all("Origin", [])
        expected_origin = f"http://{self.headers['Host'].lower()}"
        if (origins and origins != [expected_origin]) or self.headers.get("Sec-Fetch-Site") not in (
            None, "same-origin", "none",
        ):
            raise api.APIError(403, "Cross-origin writes are not allowed")
        if self.headers.get_all("Transfer-Encoding"):
            raise api.APIError(400, "Request body requires Content-Length, not Transfer-Encoding")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            return {}
        try:
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
                raise ValueError
            length = int(lengths[0])
        except ValueError:
            raise api.APIError(400, "Content-Length must be a non-negative integer") from None
        if length > MAX_JSON_BYTES:
            raise api.APIError(413, "JSON body is too large")
        if length == 0:
            return {}
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            body = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise api.APIError(400, "Malformed JSON body") from None
        except TimeoutError:
            raise api.APIError(408, "Timed out reading JSON body") from None
        if not isinstance(body, dict):
            raise api.APIError(400, "JSON body must be an object")
        return body

    def _static(self, path):
        try:
            if not path.startswith("/") or "\\" in path or ".." in path.split("/"):
                raise ValueError
            target = (STATIC_ROOT / (path[1:] or "index.html")).resolve()
            if not target.is_relative_to(STATIC_ROOT):
                raise ValueError
            content_type = STATIC_TYPES[target.suffix]
            if not target.is_file():
                raise ValueError
            if self.command not in ("GET", "HEAD"):
                self._json(405, {"error": "Method not allowed"}, {"Allow": "GET, HEAD"})
                return
            content = target.read_bytes()
        except (KeyError, OSError, RuntimeError, ValueError):
            self._respond(404, b"Not found\n", "text/plain; charset=utf-8")
            return
        self._respond(200, content, f"{content_type}; charset=utf-8", {
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                                       "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        })

    def _json(self, status, payload, headers=None):
        body = b"" if status == 204 else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._respond(status, body, "application/json", {"Cache-Control": "no-store", **(headers or {})})

    def _respond(self, status, body, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)


def create_server(host=HOST, port=DEFAULT_PORT, db_path=db.DEFAULT_DB_PATH):
    """Initialize storage and bind an IPv4 loopback server without serving or opening a browser."""
    if host not in (HOST, "localhost"):
        raise ValueError(f"The product server must bind to {HOST}")
    return ProductServer(port, db_path)
