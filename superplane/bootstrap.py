#!/usr/bin/env python3
"""Bootstrap a local SuperPlane workspace powered by Kimchi.

Generates local secrets, starts the pinned Docker Compose stack, configures
Kimchi as the model source, applies .superplane/, and runs a smoke automation.
"""
import base64
import gzip
import http.cookiejar
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = Path(os.environ.get("SUPERPLANE_REPO", str(ROOT.parent)))
PROJECT = os.environ.get("SUPERPLANE_PROJECT", "kimchi-superplane")
RUNTIME = ROOT / ".runtime"
PORT = int(os.environ.get("SUPERPLANE_PORT", "8000"))
BASE = f"http://127.0.0.1:{PORT}"
OWNER_EMAIL = os.environ.get("SUPERPLANE_OWNER_EMAIL", "owner@kimchi.local")
OWNER_PASSWORD = os.environ.get("SUPERPLANE_OWNER_PASSWORD")
KIMCHI_API_KEY = os.environ.get("KIMCHI_API_KEY")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_OWNER = os.environ.get("GITHUB_OWNER")
GITHUB_OWNER_TYPE = os.environ.get("GITHUB_OWNER_TYPE", "User Account")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY")
STATE_FILE = RUNTIME / "state.json"
OWNER_FILE = RUNTIME / "owner.json"
COOKIE_FILE = RUNTIME / "cookies.txt"
NETWORK = f"{PROJECT}_default"
RUNNER_VERSION = "v0.3.0"


def log(message):
    print(f"==> {message}", flush=True)


def random_hex(length):
    return secrets.token_hex(length)


def random_base64(length):
    return base64.b64encode(secrets.token_bytes(length)).decode()


def read_env(path):
    values = {}
    if not path.exists():
        return values
    for line in path.read_text().splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value
    return values


def write_if_missing(path, content, mode=0o600):
    if path.exists():
        return
    path.write_text(content)
    path.chmod(mode)


def ensure_configuration():
    RUNTIME.mkdir(exist_ok=True)
    env_path = ROOT / "superplane.env"
    if not env_path.exists():
        db_password = random_hex(16)
        rabbit_password = random_hex(16)
        env = f"""APP_ENV=production
APPLICATION_NAME=superplane
BASE_URL={BASE}
WEBHOOKS_BASE_URL={BASE}
SUPERPLANE_DOMAIN=127.0.0.1
PUBLIC_API_BASE_PATH=/api/v1
WEB_BASE_PATH=
REDIRECT_HTTP_REQUESTS=no
DB_HOST=db
DB_PORT=5432
DB_NAME=superplane
DB_USERNAME=postgres
DB_PASSWORD={db_password}
POSTGRES_DB=superplane
POSTGRES_PASSWORD={db_password}
POSTGRES_DB_SSL=false
RABBITMQ_DEFAULT_USER=superplane
RABBITMQ_DEFAULT_PASS={rabbit_password}
RABBITMQ_URL=amqp://superplane:{rabbit_password}@rabbitmq:5672
BLOB_STORAGE_PROVIDER=filesystem
BLOB_STORAGE_LOCAL_PATH=/var/lib/superplane/blobs
BLOB_STORAGE_SIGNING_KEY={random_hex(32)}
SWAGGER_BASE_PATH=/app/api/swagger
RBAC_MODEL_PATH=/app/rbac/rbac_model.conf
RBAC_ORG_POLICY_PATH=/app/rbac/rbac_org_policy.csv
TEMPLATE_DIR=/app/templates
ENCRYPTION_MASTER_KEYS=env://host-v1:{random_base64(32)}
JWT_SECRET={random_hex(32)}
OIDC_KEYS_PATH=/app/oidc-keys
FLEET_MANAGER_API_TOKEN={random_hex(32)}
OWNER_SETUP_ENABLED=yes
BLOCK_SIGNUP=yes
ENABLE_PASSWORD_LOGIN=yes
START_PUBLIC_API=yes
START_WEB_SERVER=yes
START_EVENT_DISTRIBUTER=yes
START_CONSUMERS=yes
START_EVENT_ROUTER=yes
START_RUN_FINALIZER=yes
START_RUN_INITIALIZER=yes
START_NODE_EXECUTOR=yes
START_EXECUTION_TERMINATOR=yes
START_NODE_QUEUE_WORKER=yes
START_NODE_REQUEST_WORKER=yes
START_APP_MESSAGE_WORKER=yes
START_INTEGRATION_REQUEST_WORKER=yes
START_WEBHOOK_PROVISIONER=yes
START_WEBHOOK_CLEANUP_WORKER=yes
START_INTEGRATION_CLEANUP_WORKER=yes
START_CANVAS_CLEANUP_WORKER=yes
START_NODE_REQUEST_CLEANUP_WORKER=yes
START_ORGANIZATION_CLEANUP_WORKER=yes
START_FACTORY_CLEANUP_WORKER=yes
START_FILE_CLEANUP_WORKER=yes
START_FACTORY_VELOCITY_SYNC_WORKER=yes
START_PRICE_BOOK_SYNC_WORKER=yes
START_SEAT_RENEWAL_SYNC_WORKER=yes
START_PLANNING_SESSION_CLEANUP_WORKER=yes
START_EVENT_RETENTION_WORKER=yes
START_VCS_PROVIDER_CATALOG_WORKER=yes
START_RUNNER_API=yes
START_RUNNER_LOG_COMPACTOR=yes
START_RUNNER_CLEANUP_WORKER=yes
START_RUNNER_TASK_SCHEDULER=yes
RUNNER_ACTIVE_LOG_FS_PATH=/var/lib/superplane/runner-active-logs
RUNNER_STABLE_VERSION={RUNNER_VERSION}
SUPERPLANE_RUNNER_MAX_CAPACITY=5
SUPERPLANE_RUNNER_WARM_CAPACITY=1
SENTRY_DSN=
SENTRY_ENVIRONMENT=local
SUPERPLANE_BEACON_ENABLED=no
SUPERPLANE_INSTALLATION_TYPE=single-host
SUPERPLANE_BILLING_ENABLED=no
OTEL_ENABLED=no
"""
        write_if_missing(env_path, env)
    values = read_env(env_path)
    write_if_missing(
        ROOT / "rabbitmq.env",
        f"RABBITMQ_DEFAULT_USER={values['RABBITMQ_DEFAULT_USER']}\n"
        f"RABBITMQ_DEFAULT_PASS={values['RABBITMQ_DEFAULT_PASS']}\n",
    )
    write_if_missing(
        ROOT / "fleet-manager.env",
        f"INSTALLATION_ADMIN_TOKEN={values['FLEET_MANAGER_API_TOKEN']}\n"
        f"FLEET_MANAGER_API_TOKEN={values['FLEET_MANAGER_API_TOKEN']}\n",
    )
    write_if_missing(
        ROOT / "fleet-manager.yaml",
        f"""id: local
superplaneUrl: http://app:8000
reconciliation:
  pollTimeout: 30s
  errorRetryInterval: 2s
http:
  requestTimeout: 60s
fleets:
  - id: e1-large-amd64
    provider: docker
    runnerVersion: {RUNNER_VERSION}
    warmCapacity: 1
    maxCapacity: 5
    spec:
      operatingSystem: linux
      architecture: amd64
      cpuMillicores: 2000
      memoryMb: 8192
      diskGb: 30
      capabilities: []
    docker:
      image: ghcr.io/superplanehq/runner:{RUNNER_VERSION}
      architecture: amd64
      runnerApiUrl: http://app:8000
      network: {NETWORK}
      extraHosts:
        - host.docker.internal:host-gateway
""",
    )
    oidc = ROOT / "oidc"
    oidc.mkdir(exist_ok=True)
    if not any(oidc.iterdir()):
        key = oidc / f"{int(time.time())}.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:4096", "-out", str(key)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        key.chmod(0o644)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


jar = http.cookiejar.MozillaCookieJar(str(COOKIE_FILE))
opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPCookieProcessor(jar))
ORG_ID = None


def request(method, path, body=None, form=None, ok=(200, 201), token=None, raw=False):
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        content_type = "application/x-www-form-urlencoded"
    else:
        data = None if body is None else json.dumps(body).encode()
        content_type = "application/json"
    headers = {
        "Content-Type": content_type,
        "Accept": "application/json",
        "Origin": BASE,
        "Referer": BASE + "/",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if ORG_ID:
        headers["X-Organization-Id"] = ORG_ID
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with opener.open(req, timeout=120) as response:
            payload = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        status = exc.code
    if status not in ok:
        raise RuntimeError(f"{method} {path} -> {status}: {payload[:1000].decode(errors='replace')}")
    if raw:
        return payload
    if not payload:
        return {}
    return json.loads(payload)


def wait_for_health():
    deadline = time.time() + 600
    while time.time() < deadline:
        try:
            with opener.open(BASE + "/health", timeout=5) as response:
                if response.status == 200:
                    return
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError("SuperPlane did not become healthy")


def load_json(path):
    if path.exists():
        return json.loads(path.read_text())
    return {}


def save_json(path, value):
    path.write_text(json.dumps(value, indent=2))
    path.chmod(0o600)


def ensure_owner():
    global ORG_ID
    state = load_json(STATE_FILE)
    owner = load_json(OWNER_FILE)
    status = request("GET", "/api/v1/setup-owner/status")
    if status.get("status") == "required":
        password = OWNER_PASSWORD or secrets.token_urlsafe(18)
        response = request(
            "POST",
            "/api/v1/setup-owner",
            {
                "email": OWNER_EMAIL,
                "first_name": "Kimchi",
                "last_name": "Owner",
                "password": password,
                "share_owner_identity": False,
            },
        )
        ORG_ID = response["organization_id"]
        save_json(OWNER_FILE, {"email": OWNER_EMAIL, "password": password, "organization_id": ORG_ID})
        log(f"created owner {OWNER_EMAIL}")
    else:
        password = OWNER_PASSWORD or owner.get("password")
        if not password:
            raise RuntimeError("set SUPERPLANE_OWNER_PASSWORD to log in to the existing owner")
        request("POST", "/login", form={"email": OWNER_EMAIL, "password": password}, ok=(200, 303))
        ORG_ID = os.environ.get("SUPERPLANE_ORG_ID") or owner.get("organization_id") or state.get("organization_id")
        if not ORG_ID:
            raise RuntimeError("set SUPERPLANE_ORG_ID for the existing installation")
        log("logged in to existing owner")
    jar.save(ignore_discard=True, ignore_expires=True)
    return state


def enable_features():
    for feature in (
        "factories",
        "organization_byok",
        "organization_byok_custom_provider",
        "organization_runners",
        "factory-as-code",
        "workspace_skills",
        "new_integration_setup_flow",
    ):
        request(
            "POST",
            f"/admin/api/organizations/{ORG_ID}/experimental-features/{feature}",
            {},
            ok=(200, 201, 204, 409),
        )
    request(
        "PUT",
        f"/admin/api/organizations/{ORG_ID}/features",
        {"feature_key": "byo_key", "enabled": True},
    )


def ensure_api_token(state):
    if state.get("api_token"):
        return state["api_token"]
    response = request(
        "POST",
        "/api/v1/api-keys",
        {
            "name": f"kimchi-local-{int(time.time())}",
            "description": "Kimchi local product",
            "role": "org_admin",
        },
    )
    state["api_token"] = response["token"]
    save_json(STATE_FILE, state)
    return response["token"]


def api(method, path, body=None, ok=(200, 201), token=None):
    return request(method, path, body=body, ok=ok, token=token)


def ensure_factory(token):
    factories = api("GET", "/api/v1/factories", token=token).get("factories", [])
    factory = next((item for item in factories if item.get("key") == "KIM"), None)
    if factory is None:
        factory = api(
            "POST",
            "/api/v1/factories",
            {"name": "Kimchi Factory", "description": "Kimchi-powered SuperPlane product", "key": "KIM"},
            token=token,
        )["factory"]
    return factory


def configure_kimchi(token, factory_id):
    api(
        "POST",
        f"/api/v1/factories/{factory_id}/model-source",
        {
            "source": "custom",
            "apiKey": KIMCHI_API_KEY,
            "baseUrl": "https://llm.kimchi.dev/openai/v1",
            "apiType": "openai-compatible",
        },
        token=token,
    )


def github_api(path):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        headers={
            "Authorization": "Bearer " + (GITHUB_TOKEN or ""),
            "Accept": "application/vnd.github+json",
            "User-Agent": "kimchi-superplane-bootstrap",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.loads(response.read())


def integration_step(token, integration_id, inputs=None, capabilities=None):
    body = {"inputs": inputs or {}}
    if capabilities is not None:
        body["capabilities"] = capabilities
    return api(
        "PATCH",
        f"/api/v1/organizations/{ORG_ID}/integrations/{integration_id}/next",
        body,
        token=token,
    )["integration"]


def ensure_github_integration(token):
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN is required to connect the workspace repository")
    integrations = api("GET", f"/api/v1/organizations/{ORG_ID}/integrations", token=token).get("integrations", [])
    for integration in integrations:
        if integration["metadata"]["integrationName"] != "github":
            continue
        if integration["status"]["state"] == "ready":
            return integration["metadata"]["id"]
        api(
            "DELETE",
            f"/api/v1/organizations/{ORG_ID}/integrations/{integration['metadata']['id']}",
            token=token,
            ok=(200, 204),
        )
    owner = GITHUB_OWNER or github_api("/user")["login"]
    created = api(
        "POST",
        f"/api/v1/organizations/{ORG_ID}/integrations",
        {
            "name": f"github-{int(time.time())}",
            "integration_name": "github",
            "configuration": {},
        },
        token=token,
    )["integration"]
    integration_id = created["metadata"]["id"]
    for _ in range(8):
        integration = api(
            "GET",
            f"/api/v1/organizations/{ORG_ID}/integrations/{integration_id}",
            token=token,
        )["integration"]
        step = (integration["status"].get("setupState") or {}).get("currentStep") or {}
        name = step.get("name")
        if step.get("type") == "DONE" or name == "done":
            integration = integration_step(token, integration_id)
            break
        if name == "selectOwner":
            integration = integration_step(
                token,
                integration_id,
                {
                    "githubLocation": "github.com",
                    "ownerType": GITHUB_OWNER_TYPE,
                    "owner": owner,
                },
            )
        elif name == "capabilitySelection":
            integration = integration_step(
                token,
                integration_id,
                capabilities=step.get("capabilities") or [],
            )
        elif name == "selectAuthMethod":
            integration = integration_step(token, integration_id, {"authMethod": "pat"})
        elif name == "enterPAT":
            integration = integration_step(token, integration_id, {"pat": GITHUB_TOKEN})
        else:
            raise RuntimeError(f"unexpected GitHub setup step: {name}")
    if integration["status"]["state"] != "ready":
        integration = integration_step(token, integration_id)
    if integration["status"]["state"] != "ready":
        raise RuntimeError("GitHub integration did not become ready")
    log("connected GitHub integration")
    return integration_id


def materialize_builtin(token, factory_id, line_id):
    factory = api("GET", f"/api/v1/factories/{factory_id}", token=token)["factory"]
    line = next(item for item in factory["lines"] if item["id"] == line_id)
    current_id = line["steps"][0]["app"]["app"]
    automations = api("GET", f"/api/v1/factories/{factory_id}/automations", token=token)["automations"]
    current = next((item for item in automations if item["id"] == current_id), None)
    if current and current.get("templateId") == "line-implementation":
        return current_id
    if current:
        api(
            "DELETE",
            f"/api/v1/factories/{factory_id}/automations/{current_id}",
            token=token,
            ok=(200, 204),
        )
    created = api(
        "POST",
        f"/api/v1/factories/{factory_id}/automations",
        {
            "name": "Implement",
            "template_id": "line-implementation",
            "install_params": {"lineId": line_id, "stageKey": "phase-0"},
        },
        token=token,
    )["automation"]
    return created["id"]


def complete_onboarding(token, factory_id, line_id):
    factory = api("GET", f"/api/v1/factories/{factory_id}", token=token)["factory"]
    line = next(item for item in factory["lines"] if item["id"] == line_id)
    integrations = api("GET", f"/api/v1/organizations/{ORG_ID}/integrations", token=token)["integrations"]
    vcs = next(
        item for item in integrations
        if item["metadata"]["integrationName"] == "github" and item["status"]["state"] == "ready"
    )
    agent = next(
        item for item in integrations
        if item["metadata"]["integrationName"] == "customLlm" and item["status"]["state"] == "ready"
    )
    owner = GITHUB_OWNER or github_api("/user")["login"]
    repository = GITHUB_REPOSITORY or f"{owner}/kimchi-local"
    api(
        "PATCH",
        f"/api/v1/factories/{factory_id}/onboarding",
        {
            "app_repository": repository,
            "backlog_repository": repository,
            "vcs_integration_id": vcs["metadata"]["id"],
            "agent_integration_id": agent["metadata"]["id"],
            "issues_source": "ISSUES_SOURCE_SKIP",
            "agent_harness": "AGENT_HARNESS_CLAUDE_CODE",
            "provisioned_app_id": line["steps"][0]["app"]["app"],
            "provisioned_line_id": line_id,
            "complete": True,
        },
        token=token,
    )


def stage_canvas(token, canvas_id, name, nodes, edges=None):
    document = {
        "apiVersion": "v1",
        "kind": "Canvas",
        "metadata": {"name": name},
        "spec": {"nodes": nodes, "edges": edges or []},
    }
    content = base64.b64encode(json.dumps(document).encode()).decode()
    api(
        "PUT",
        f"/api/v1/canvases/{canvas_id}/staging",
        {"operations": [{"path": "canvas.yaml", "content": content}]},
        token=token,
    )
    api(
        "POST",
        f"/api/v1/canvases/{canvas_id}/staging/commit",
        {"commit_message": "Configure canvas"},
        token=token,
    )


def ensure_line(token, factory):
    lines = factory.get("lines") or []
    if lines:
        return lines[0]["id"]
    placeholder = api(
        "POST",
        f"/api/v1/factories/{factory['id']}/automations",
        {"name": "Bootstrap Placeholder"},
        token=token,
    )["automation"]
    stage_canvas(
        token,
        placeholder["id"],
        "Bootstrap Placeholder",
        [{
            "id": "start",
            "name": "Start",
            "type": "TYPE_TRIGGER",
            "component": "onRun",
            "position": {"x": 0, "y": 0},
        }],
    )
    line = api(
        "POST",
        f"/api/v1/factories/{factory['id']}/lines",
        {
            "name": "Default",
            "steps": [{
                "type": "runApp",
                "app": {"app": placeholder["id"], "entrypoint": "start"},
            }],
        },
        token=token,
    )["line"]
    return line["id"]


def inject_smoke(manifest):
    if "kimchi-smoke" in manifest:
        return manifest
    output = []
    in_verify = False
    inserted = False
    for line in manifest.splitlines():
        if line.startswith("  - id:"):
            in_verify = line.strip() == "- id: verify"
        if in_verify and not inserted and line.strip() in ("automations:", "automations: []"):
            indent = line[: len(line) - len(line.lstrip())]
            if line.strip() == "automations: []":
                output.append(indent + "automations:")
            else:
                output.append(line)
            output.extend([
                indent + "  - id: kimchi-smoke",
                indent + "    name: Kimchi smoke",
                indent + "    uses: automations/smoke.yml",
            ])
            inserted = True
            continue
        output.append(line)
    if not inserted:
        raise RuntimeError("could not find the Verify stage in the exported workspace")
    return "\n".join(output) + "\n"


def delete_smoke_automation(token, factory_id):
    automations = api("GET", f"/api/v1/factories/{factory_id}/automations", token=token)["automations"]
    for automation in automations:
        if automation.get("name") == "Kimchi smoke":
            api(
                "DELETE",
                f"/api/v1/factories/{factory_id}/automations/{automation['id']}",
                token=token,
                ok=(200, 204),
            )


def apply_workspace(token, factory_id, line_id):
    delete_smoke_automation(token, factory_id)
    bundle = api(
        "GET",
        f"/api/v1/factories/{factory_id}/configuration?line_id={line_id}",
        token=token,
    )["bundle"]
    files = {item["path"]: item["content"] for item in bundle.get("files", [])}
    manifest_path = bundle.get("manifest_path") or bundle.get("manifestPath")
    files[manifest_path] = inject_smoke(files[manifest_path])
    for path in sorted((REPO / ".superplane" / "automations").rglob("*")):
        if path.is_file():
            relative = path.relative_to(REPO).as_posix()
            files[relative] = path.read_text()
    bundle["files"] = [{"path": path, "content": content} for path, content in sorted(files.items())]
    plan = api(
        "POST",
        f"/api/v1/factories/{factory_id}/configuration:plan",
        {"line_id": line_id, "bundle": bundle},
        token=token,
    )
    if plan.get("diagnostics"):
        raise RuntimeError("workspace plan failed: " + json.dumps(plan["diagnostics"]))
    api(
        "POST",
        f"/api/v1/factories/{factory_id}/configuration:apply",
        {
            "line_id": line_id,
            "bundle": bundle,
            "base_state_token": plan.get("base_state_token") or plan.get("baseStateToken"),
        },
        token=token,
    )


def find_smoke_automation(token, factory_id):
    automations = api("GET", f"/api/v1/factories/{factory_id}/automations", token=token)["automations"]
    for automation in automations:
        if automation.get("name") == "Kimchi smoke":
            return automation["id"]
    raise RuntimeError("Kimchi smoke automation was not created")


def run_smoke_once(token, factory_id, canvas_id):
    run = api(
        "POST",
        f"/api/v1/factories/{factory_id}/custom-automations/{canvas_id}:run",
        {},
        token=token,
    )
    run_id = run["runId"]
    deadline = time.time() + int(os.environ.get("SUPERPLANE_SMOKE_TIMEOUT", "300"))
    while time.time() < deadline:
        detail = api("GET", f"/api/v1/canvases/{canvas_id}/runs/{run_id}", token=token)["run"]
        if detail["state"] == "STATE_FINISHED":
            break
        time.sleep(5)
    else:
        raise RuntimeError("smoke run did not finish")
    if detail["result"] != "RESULT_PASSED":
        messages = [execution.get("resultMessage", "") for execution in detail.get("executions", [])]
        raise RuntimeError("smoke run failed: " + "; ".join(filter(None, messages)))
    execution_id = detail["executions"][0]["id"]
    payload = request(
        "GET",
        f"/api/v1/canvases/{canvas_id}/node-executions/{execution_id}/runner-logs",
        token=token,
        raw=True,
    )
    if payload[:2] == b"\x1f\x8b":
        payload = gzip.decompress(payload)
    text = payload.decode(errors="replace")
    if "kimchi-superplane-ok" not in text:
        raise RuntimeError("smoke output did not contain kimchi-superplane-ok")
    log("smoke passed: kimchi-superplane-ok")


def run_smoke(token, factory_id, canvas_id):
    last_error = None
    for attempt in range(1, 3):
        try:
            run_smoke_once(token, factory_id, canvas_id)
            return
        except Exception as exc:
            last_error = exc
            log(f"smoke attempt {attempt} failed: {exc}")
            if attempt < 2:
                time.sleep(5)
    raise RuntimeError(f"smoke failed after 2 attempts: {last_error}")


def main():
    if not KIMCHI_API_KEY:
        raise RuntimeError("KIMCHI_API_KEY is required")
    ensure_configuration()
    log("starting SuperPlane")
    subprocess.run(
        ["docker", "compose", "--project-name", PROJECT, "up", "-d", "--wait"],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [
            "docker", "compose", "--project-name", PROJECT,
            "exec", "-T", "fleet-manager", "/usr/local/bin/fleet-manager", "sync-fleets",
        ],
        cwd=ROOT,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    wait_for_health()
    state = ensure_owner()
    enable_features()
    token = ensure_api_token(state)
    factory = ensure_factory(token)
    configure_kimchi(token, factory["id"])
    line_id = ensure_line(token, factory)
    ensure_github_integration(token)
    materialize_builtin(token, factory["id"], line_id)
    complete_onboarding(token, factory["id"], line_id)
    apply_workspace(token, factory["id"], line_id)
    smoke_id = find_smoke_automation(token, factory["id"])
    run_smoke(token, factory["id"], smoke_id)
    save_json(
        STATE_FILE,
        {
            "base_url": BASE,
            "organization_id": ORG_ID,
            "factory_id": factory["id"],
            "line_id": line_id,
            "smoke_automation_id": smoke_id,
            "api_token": token,
        },
    )
    log(f"ready at {BASE}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
