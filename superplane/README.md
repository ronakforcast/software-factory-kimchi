# Kimchi Factory on SuperPlane

This directory is the deployment home for the SuperPlane-based product. The
workflow definitions live in `.superplane/`; Kimchi-specific extensions will
live under `integrations/superplane/`.

## Architecture

```text
GitHub / Jira / Linear / webhooks
              |
              v
        SuperPlane control plane
  workspaces · stages · tasks · approvals
  automations · boards · run history · cost
              |
      +-------+--------+
      |                |
      v                v
Kimchi inference   Kimchi execution
OpenAI-compatible  Remote Workspaces
model source       fleet provider
      |
      v
OpenCode harness (first), Kimchi-native runner (later)
```

Kimchi MCP servers, skills, usage/cost data, and organization governance attach
to the same control plane.

## Quickstart

Prerequisites: Docker Desktop, Python 3.11+, OpenSSL, a Kimchi API key, and a
GitHub token that can read the target repository. If `gh auth login` is already
configured, `up.sh` reuses `gh auth token`; otherwise set `GITHUB_TOKEN`.

```bash
cd superplane
cp .env.example .env
$EDITOR .env          # Kimchi key, GitHub token/owner/repo, local owner password
./up.sh
```

`up.sh` starts the pinned SuperPlane images, generates local secrets, configures
Kimchi as the model source, connects GitHub, applies the workspace
configuration, and runs a smoke automation. Open `http://localhost:8000` (or
`SUPERPLANE_PORT`) when it finishes. Owner credentials come from `.env`;
generated credentials and API tokens stay in the gitignored
`superplane/.runtime/` directory.

The smoke run is verified end-to-end: SuperPlane starts an OpenCode agent on
Kimchi's `auto` model and returns `kimchi-superplane-ok`. A transient model or
runner failure is retried once; `SUPERPLANE_SMOKE_TIMEOUT` controls the
per-attempt timeout (300 seconds by default).

## Troubleshooting

- **GHCR returns `denied`:** stale Docker credentials can cause this. Run
  `docker logout ghcr.io` and retry; public images then pull anonymously.
- **Runner fleet is missing:** `bootstrap.py` runs `fleet-manager sync-fleets`
  after startup. Re-run `./up.sh` if the first sync raced the app.
- **Port already allocated:** set `SUPERPLANE_PORT` in `.env`.

## Development notes

The first spike used a sibling SuperPlane source checkout. Its Dockerfile
references a `gosec` image that is not pullable in this environment, so the
local-only workaround was to comment out that stage. The release-based
`docker-compose.yml` in this directory does not need that workaround.

## Kimchi model source

SuperPlane's custom provider path is OpenAI-compatible and runs through
OpenCode:

- Base URL: `https://llm.kimchi.dev/openai/v1`
- API type: `openai-compatible`
- API key: a Kimchi API key from the target organization
- Models: select from the Kimchi `/models` response; `auto`,
  `kimi-k3.1-pro`, and `minimax-m3.1-flash` are available.

The same provider can be configured through workspace Settings → Models or
`POST /api/v1/factories/{id}/model-source`.

## Workflow

`.superplane/main.yml` is the workspace manifest and
`.superplane/automations/` contains the automation definitions. Apply them
with the SuperPlane CLI after authenticating:

```bash
export SUPERPLANE_URL=http://localhost:8000
export SUPERPLANE_TOKEN=<local-api-token>
superplane workspace plan --workspace KIMCHI
superplane workspace apply --workspace KIMCHI --yes
```

`bootstrap.py` exports the live workspace, adds the smoke automation from
`.superplane/automations/`, and applies the configuration through SuperPlane's
API. No SuperPlane CLI is required. `.superplane/main.yml` documents the
standalone workflow blueprint. It does not migrate or replace the existing
`factory/` pipeline.

## Existing factory

The current `factory/` setup remains independent and is not modified by this
product work. SuperPlane product runs must not read or write
`factory/jobs/*/job.json`.

`product/` and the old `.kimchi/` plans are reference material only. New
product work belongs in `.superplane/`, `superplane/`, and
`integrations/superplane/`.
