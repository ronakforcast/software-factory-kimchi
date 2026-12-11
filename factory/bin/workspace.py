#!/usr/bin/env python3
"""Run factory checks in a short-lived Kimchi Remote Workspace."""

import base64
import copy
import json
import os
import re
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_ROOT = "https://api.cast.ai/ai-optimizer/v1beta"
HTTP_TIMEOUT = 30
READY_TIMEOUT = 600
CHECK_TIMEOUT = 1800
CHUNK_SIZE = 512
REQUIRED_REGISTRIES = [
    "github.com:443",
    "registry.npmjs.org:443",
    "pypi.org:443",
    "files.pythonhosted.org:443",
]
SECRET_NAME = "KIMCHI_GITHUB_TOKEN_SECRET_ID"
TERMINAL_CONTROL = re.compile(
    r"(?:\x1b\][^\x07]*(?:\x07|\x1b\\))|(?:\x1bP.*?\x1b\\)|"
    r"(?:\x1b\[[0-?]*[ -/]*[@-~])|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)
last_run = {}


class WorkspaceError(Exception):
    pass


def _redact(text, values=()):
    result = str(text)
    for value in values:
        if value:
            result = result.replace(str(value), "<redacted>")
    result = re.sub(
        r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"']+",
        r"\1<redacted>",
        result,
    )
    return result


def _quantity(value, field):
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:\d+(?:\.\d*)?|\.\d+)(?:m|Ki|Mi|Gi|Ti)?", value
    ):
        raise WorkspaceError(f"workspace.json: {field} must be a positive quantity string")
    number = re.sub(r"(?:m|Ki|Mi|Gi|Ti)$", "", value)
    if float(number) <= 0:
        raise WorkspaceError(f"workspace.json: {field} must be positive")


def load_config(path, environ=None):
    environ = os.environ if environ is None else environ
    try:
        config = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkspaceError("workspace.json: unable to read valid JSON") from exc
    if not isinstance(config, dict) or set(config) != {"name", "description", "spec"}:
        raise WorkspaceError("workspace.json: expected only name, description, and spec")
    if not isinstance(config["name"], str) or not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", config["name"]
    ):
        raise WorkspaceError("workspace.json: invalid template name")
    if not isinstance(config["description"], str) or not config["description"].strip():
        raise WorkspaceError("workspace.json: description must be a non-empty string")
    spec = config["spec"]
    allowed_spec = {"resources", "dependencies", "egressPolicy", "initScript", "files", "secretMappings"}
    required_spec = {"resources", "dependencies", "egressPolicy", "initScript"}
    if not isinstance(spec, dict) or not required_spec <= set(spec) or set(spec) - allowed_spec:
        raise WorkspaceError("workspace.json: invalid or unknown spec fields")
    resources = spec["resources"]
    if not isinstance(resources, dict) or set(resources) != {"cpu", "memory", "pvcSize"}:
        raise WorkspaceError("workspace.json: resources require cpu, memory, and pvcSize")
    for field in resources:
        _quantity(resources[field], f"resources.{field}")
    if not isinstance(spec["dependencies"], list) or not all(
        isinstance(item, str) and item for item in spec["dependencies"]
    ):
        raise WorkspaceError("workspace.json: dependencies must be strings")
    if not isinstance(spec["initScript"], str):
        raise WorkspaceError("workspace.json: initScript must be a string")
    egress = spec["egressPolicy"]
    if (
        not isinstance(egress, dict)
        or set(egress) != {"denyByDefault", "allowed"}
        or egress.get("denyByDefault") is not True
        or not isinstance(egress.get("allowed"), list)
        or egress["allowed"] != REQUIRED_REGISTRIES
    ):
        raise WorkspaceError("workspace.json: insecure or incomplete registry egress policy")
    mappings = spec.get("secretMappings", {})
    if not isinstance(mappings, dict):
        raise WorkspaceError("workspace.json: secretMappings must be an object")
    for key, value in mappings.items():
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
            raise WorkspaceError("workspace.json: invalid secret mapping environment variable")
        if not isinstance(value, str) or not re.fullmatch(r"\$\{[A-Z_][A-Z0-9_]*\}", value):
            raise WorkspaceError("workspace.json: secret mappings must use ${...} references")
    if mappings.get("GITHUB_TOKEN") not in (None, "${KIMCHI_GITHUB_TOKEN_SECRET_ID}"):
        raise WorkspaceError("workspace.json: GITHUB_TOKEN must reference KIMCHI_GITHUB_TOKEN_SECRET_ID")
    if "files" in spec:
        files = spec["files"]
        if not isinstance(files, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in files.items()
        ):
            raise WorkspaceError("workspace.json: files must contain string paths and contents")
        if any(re.search(r"(?i)(credential|secret|token|\.npmrc|\.netrc|id_rsa|authorization)", key) for key in files):
            raise WorkspaceError("workspace.json: credential files are not allowed")
    required_env = ["KIMCHI_API_KEY", "KIMCHI_ORG_ID"]
    if mappings.get("GITHUB_TOKEN"):
        required_env.append(SECRET_NAME)
    missing = [name for name in required_env if not environ.get(name)]
    if missing:
        raise WorkspaceError("missing required environment variables: " + ", ".join(missing))
    gpu = environ.get("KIMCHI_CI_GPU", "0")
    if gpu not in ("0", "1"):
        raise WorkspaceError("KIMCHI_CI_GPU must be 0 or 1")
    return config


def github_origin(value):
    value = value.strip()
    ssh = re.fullmatch(r"(?:git@github\.com:|ssh://git@github\.com/)([^/]+)/([^/]+?)(?:\.git)?", value)
    if ssh:
        owner, repo = ssh.groups()
        value = f"https://github.com/{owner}/{repo}.git"
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise WorkspaceError("origin must be a GitHub HTTPS URL without userinfo or query")
    match = re.fullmatch(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", parsed.path)
    if not match:
        raise WorkspaceError("origin must identify one GitHub owner and repository")
    owner, repo = match.groups()
    if repo.endswith(".git"):
        repo = repo[:-4]
    return f"https://github.com/{owner}/{repo}.git"


def _local_git(worktree, *args, binary=False):
    result = subprocess.run(
        ["git", *args], cwd=worktree, capture_output=True, text=not binary, timeout=60
    )
    if result.returncode:
        raise WorkspaceError(f"local git {args[0]} failed")
    return result.stdout


class ApiClient:
    def __init__(self, api_key, org_id):
        self.api_key = api_key
        self.org_id = org_id

    def _url(self, path, query=None):
        url = API_ROOT + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return url

    def request(self, method, path, body=None, query=None):
        data = None if body is None else json.dumps(body, separators=(",", ":")).encode()
        request = urllib.request.Request(
            self._url(path, query),
            data=data,
            method=method,
            headers={"X-API-Key": self.api_key, "Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": "factory-gate/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise WorkspaceError(f"Kimchi API {method} {path} returned HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WorkspaceError(f"Kimchi API {method} {path} failed: {type(exc).__name__}") from None
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise WorkspaceError(f"Kimchi API {method} {path} returned malformed JSON") from None
        if not isinstance(value, dict):
            raise WorkspaceError(f"Kimchi API {method} {path} returned a malformed response")
        return value

    def org_path(self, suffix):
        return f"/organizations/{urllib.parse.quote(self.org_id, safe='')}/{suffix}"

    def list_sessions(self):
        """Return every Remote Workspace session, following API pagination."""
        sessions = []
        cursor = None
        seen = set()
        path = self.org_path("workspaces/-/sessions")
        while True:
            query = {"page.cursor": cursor} if cursor else None
            response = self.request("GET", path, query=query)
            items = response.get("items")
            if not isinstance(items, list):
                raise WorkspaceError("Kimchi session list returned a malformed response")
            sessions.extend(items)
            cursor = response.get("nextPageCursor")
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in seen:
                raise WorkspaceError("Kimchi session list returned an invalid page cursor")
            seen.add(cursor)
        return sessions

    def reconcile_template(self, config):
        desired = {
            "name": config["name"],
            "description": config["description"],
            "spec": template_spec(config["spec"]),
        }
        cursor = None
        found = None
        path = self.org_path("workspace-templates")
        while True:
            query = {"page.cursor": cursor} if cursor else None
            response = self.request("GET", path, query=query)
            items = response.get("items")
            if not isinstance(items, list):
                raise WorkspaceError("Kimchi template list returned a malformed response")
            found = next((item for item in items if isinstance(item, dict) and item.get("name") == config["name"]), found)
            cursor = response.get("nextPageCursor")
            if not cursor:
                break
            if not isinstance(cursor, str):
                raise WorkspaceError("Kimchi template list returned an invalid page cursor")
        if found is None:
            self.request("POST", path, desired)
            return "created"
        template_id = found.get("id")
        if not isinstance(template_id, str) or not template_id:
            raise WorkspaceError("Kimchi template is missing its ID")
        current = {key: found.get(key) for key in desired}
        if current != desired:
            self.request(
                "PATCH",
                self.org_path("workspace-templates/" + urllib.parse.quote(template_id, safe="")),
                desired,
            )
            return "updated"
        return "reused"

    def create_workspace(self, config, job_id, commit, gpu, secret_id):
        spec = template_spec(config["spec"])
        mappings = config["spec"].get("secretMappings") or {}
        if mappings:
            spec["secretMappings"] = {key: secret_id for key in mappings}
        if gpu == "1":
            spec["resources"]["gpu"] = "1"
        response = self.request(
            "POST",
            self.org_path("workspaces"),
            {
                "clientType": "factory-gate",
                "description": f"Factory gate {job_id} at {commit}",
                "spec": spec,
            },
        )
        workspace_id = response.get("id")
        if not isinstance(workspace_id, str) or not workspace_id:
            raise WorkspaceError("workspace creation returned no workspace ID")
        return workspace_id

    def workspace(self, workspace_id):
        return self.request(
            "GET", self.org_path("workspaces/" + urllib.parse.quote(workspace_id, safe=""))
        )

    def delete_workspace(self, workspace_id):
        self.request("DELETE", self.org_path("workspaces/" + urllib.parse.quote(workspace_id, safe="")))

    def exchange_token(self, workspace_id):
        response = self.request("POST", "/workspace-tokens:exchange", {"workspaceId": workspace_id})
        token = response.get("token")
        if not isinstance(token, str) or not token:
            raise WorkspaceError("workspace token exchange returned no token")
        return token


def template_spec(spec):
    result = {
        key: copy.deepcopy(value)
        for key, value in spec.items()
        if key in ("resources", "dependencies", "egressPolicy", "initScript", "files")
    }
    result["resources"].pop("gpu", None)
    return result


def _worker_urls(uri, session_name=None):
    if isinstance(uri, str) and uri and not uri.startswith("wss://"):
        uri = "wss://" + uri
    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme != "wss" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise WorkspaceError("workspace returned an invalid worker URI")
    path = parsed.path.rstrip("/")
    http = urllib.parse.urlunsplit(("https", parsed.netloc, path, "", ""))
    websocket = urllib.parse.urlunsplit(("wss", parsed.netloc, path, "", ""))
    if session_name is not None:
        name = urllib.parse.quote(session_name, safe="")
        return http, websocket + f"/session/{name}/connect"
    return http, websocket


def _worker_request(url, token):
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            response.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        raise WorkspaceError("workspace readiness request failed") from None


def _create_pty(http_base, token, name):
    boundary = "factory-" + secrets.token_hex(16)
    payload = json.dumps({"agentMode": "PTY"}, separators=(",", ":"))
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"request\"\r\n"
        f"Content-Type: application/json\r\n\r\n{payload}\r\n--{boundary}--\r\n"
    ).encode()
    url = http_base + "/api/session/" + urllib.parse.quote(name, safe="")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            response.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        raise WorkspaceError("workspace PTY creation failed") from None


def _await_ready(client, workspace_id, token, deadline):
    uri = None
    while time.monotonic() < deadline:
        workspace = client.workspace(workspace_id)
        status = workspace.get("status")
        if status in ("FAILED", "TERMINATED", "DELETING"):
            raise WorkspaceError(f"workspace entered {status} state")
        if status == "ACTIVE":
            uri = workspace.get("uri")
            if isinstance(uri, str) and uri:
                break
        time.sleep(1)
    if uri is None:
        raise WorkspaceError("workspace did not become active before the readiness timeout")
    http_base, _ = _worker_urls(uri)
    while time.monotonic() < deadline:
        try:
            _worker_request(http_base + "/api/startupcompletedz", token)
            return uri
        except WorkspaceError:
            time.sleep(1)
    raise WorkspaceError("workspace startup did not complete before the readiness timeout")


def _source(worktree, base_branch):
    base = _local_git(worktree, "rev-parse", f"origin/{base_branch}").strip()
    tree = _local_git(worktree, "rev-parse", "HEAD^{tree}").strip()
    commit = _local_git(worktree, "rev-parse", "HEAD").strip()
    origin = github_origin(_local_git(worktree, "config", "--get", "remote.origin.url"))
    patch = _local_git(worktree, "diff", "--binary", f"{base}..HEAD", binary=True)
    return base, tree, commit, origin, patch


def _remote_script(nonce, origin, base, tree, checks_name, patch_name):
    root = f"/tmp/factory-ci/{nonce}"
    repo = f"{root}/repo"
    checks = f"/tmp/factory-ci/{checks_name}"
    patch = f"{root}/{patch_name}"
    return f"""set +x
status=1
if [ -z \"${{GITHUB_TOKEN:-}}\" ]; then
  echo 'GitHub token secret mapping is unavailable'
elif ! base64 -d {root}/checks.b64 > {checks} || ! base64 -d {root}/patch.b64 > {patch}; then
  echo 'Unable to decode gate inputs'
elif ! GIT_TERMINAL_PROMPT=0 git -c http.extraHeader=\"Authorization: Bearer ${{GITHUB_TOKEN}}\" clone --no-checkout {origin} {repo}; then
  echo 'Unable to clone the base repository'
elif ! git -C {repo} checkout --detach {base}; then
  echo 'Unable to check out the base commit'
elif ! git -C {repo} apply --whitespace=nowarn {patch}; then
  echo 'Unable to apply the job patch'
elif ! git -C {repo} add -A; then
  echo 'Unable to stage the reconstructed tree'
else
  actual=$(git -C {repo} write-tree)
  if [ \"$actual\" != {tree} ]; then
    echo 'Reconstructed Git tree does not match the job tree'
  else
    (cd {repo} && bash {checks})
    status=$?
  fi
fi
printf '\\n__FACTORY_EXIT_{nonce}__%s\\n' \"$status\"
"""


def _execute(uri, token, checks_bytes, patch, origin, base, tree, on_output=None):
    import websocket

    nonce = secrets.token_hex(16)
    session = "factory-gate-" + nonce
    http_base, socket_url = _worker_urls(uri, session)
    _create_pty(http_base, token, session)
    ws = websocket.create_connection(
        socket_url,
        header={"Authorization": f"Bearer {token}"},
        timeout=HTTP_TIMEOUT,
    )
    output = ""
    pending = ""
    marker = re.compile(r"__FACTORY_EXIT_" + re.escape(nonce) + r"__(\d+)")
    sensitive = [token, patch.decode("utf-8", "ignore"), base64.b64encode(patch).decode()]
    try:
        ws.settimeout(1)
        ws.send("stty -echo\n")
        setup = (
            "umask 077\n"
            f"rm -rf /tmp/factory-ci/{nonce}\n"
            f"mkdir -p /tmp/factory-ci/{nonce}\n"
            f": > /tmp/factory-ci/{nonce}/checks.b64\n"
            f": > /tmp/factory-ci/{nonce}/patch.b64\n"
        )
        ws.send(setup)
        for target, data in (("checks", checks_bytes), ("patch", patch)):
            encoded = base64.b64encode(data).decode()
            sensitive.append(encoded)
            for offset in range(0, len(encoded), CHUNK_SIZE):
                chunk = encoded[offset : offset + CHUNK_SIZE]
                sensitive.append(chunk)
                ws.send(f"printf '%s' '{chunk}' >> /tmp/factory-ci/{nonce}/{target}.b64\n")
        ws.send(_remote_script(nonce, origin, base, tree, "checks.sh", "job.patch"))
        deadline = time.monotonic() + CHECK_TIMEOUT
        while time.monotonic() < deadline:
            try:
                incoming = ws.recv()
            except (socket.timeout, TimeoutError, websocket.WebSocketTimeoutException):
                continue
            if incoming is None or incoming == "":
                break
            if isinstance(incoming, bytes):
                incoming = incoming.decode("utf-8", "replace")
            output += incoming
            pending += incoming
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                if on_output is not None and not marker.search(line):
                    line = _redact(line, sensitive)
                    line = TERMINAL_CONTROL.sub("", line).replace("\r", "")
                    on_output(line + "\n")
            if marker.search(output):
                break
        else:
            raise WorkspaceError("remote checks exceeded the 30 minute timeout")
        matches = marker.findall(output)
        if len(matches) != 1:
            raise WorkspaceError("remote checks ended without one unambiguous exit marker")
        output = marker.sub("", output)
        output = _redact(output, sensitive)
        output = TERMINAL_CONTROL.sub("", output).replace("\r", "")
        return int(matches[0]), _redact(output, sensitive)
    except WorkspaceError:
        raise
    except Exception as exc:
        raise WorkspaceError(f"remote workspace execution failed: {type(exc).__name__}") from None
    finally:
        try:
            ws.close()
        except Exception:
            pass


def run_checks(worktree, checks, base_branch="main", job_id="unknown", environ=None, on_output=None):
    start = time.monotonic()
    environ = os.environ if environ is None else environ
    global last_run
    last_run = {"workspace_id": "not created", "deletion": "not attempted"}
    code = 1
    log = ""
    client = None
    workspace_id = None
    sensitive = [
        environ.get("KIMCHI_API_KEY"),
        environ.get(SECRET_NAME),
        "${KIMCHI_GITHUB_TOKEN_SECRET_ID}",
    ]
    try:
        config = load_config(Path(checks).with_name("workspace.json"), environ)
        base, tree, commit, origin, patch = _source(worktree, base_branch)
        client = ApiClient(environ["KIMCHI_API_KEY"], environ["KIMCHI_ORG_ID"])
        try:
            client.reconcile_template(config)
        except WorkspaceError as exc:
            # Keys without template permission can still create workspaces from spec.
            if "HTTP 403" not in str(exc):
                raise
        workspace_id = client.create_workspace(
            config, job_id, commit, environ.get("KIMCHI_CI_GPU", "0"), environ.get(SECRET_NAME)
        )
        last_run["workspace_id"] = workspace_id
        token = client.exchange_token(workspace_id)
        sensitive.append(token)
        uri = _await_ready(client, workspace_id, token, time.monotonic() + READY_TIMEOUT)
        code, log = _execute(
            uri, token, Path(checks).read_bytes(), patch, origin, base, tree, on_output=on_output
        )
    except WorkspaceError as exc:
        log = _redact(str(exc), sensitive)
        code = 1
    except Exception as exc:
        log = f"remote gate failed: {type(exc).__name__}"
        code = 1
    finally:
        if workspace_id is not None and client is not None:
            try:
                client.delete_workspace(workspace_id)
                last_run["deletion"] = "deleted"
                log += ("\n" if log else "") + f"Workspace {workspace_id} deleted."
            except Exception as exc:
                last_run["deletion"] = "failed"
                log += ("\n" if log else "") + f"Workspace {workspace_id} deletion failed: {type(exc).__name__}."
                if code == 0:
                    code = 1
    return code, _redact(log, sensitive), int(time.monotonic() - start)
