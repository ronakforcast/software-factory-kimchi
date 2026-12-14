# Kimchi-powered SuperPlane factory

## Goal

Use SuperPlane as the workflow/control-plane foundation and Kimchi as the inference, agent, sandbox, tool, and cost layer. Deliver a localhost product first, then a multi-tenant Kimchi deployment.

## Constraints

- SuperPlane is Apache 2.0; prefer configuration and upstreamable extensions over a hard fork.
- Kimchi inference is the default model source; no Claude/ChatGPT subscriptions.
- The existing `factory/` setup is independent and must not be migrated, replaced, or modified by this product work.
- `product/` and old `.kimchi/` plans are reference material only.
- Local development must run on macOS with Docker; production target is a Linux VM first.
- Secrets stay in SuperPlane/Kimchi secret stores, never in `.superplane/` YAML or Git.
- Human approval remains required for merges and write-capable automation.

## Chunks

### 1. Local SuperPlane + Kimchi inference

Files Changed:
- `superplane/README.md`
- `superplane/docker-compose.override.yml`
- `superplane/.env.example`
- `.superplane/main.yml`
- `.superplane/automations/smoke.yml`

Depends On: none

Accept When:
- A fresh checkout can start SuperPlane locally from the documented commands.
- Kimchi is configured as an OpenAI-compatible model source (`https://llm.kimchi.dev/openai/v1`).
- A smoke automation runs through OpenCode on a Kimchi model and records task usage.

Test Coverage:
- Manual smoke script/curl checks for `/models` and one chat completion.
- One SuperPlane automation run with a visible task result.

Open Questions:
- Whether to pin a SuperPlane release image or track `main` during the spike.

### 2. Build a standalone product workflow in SuperPlane YAML

Files Changed:
- `.superplane/main.yml`
- `.superplane/automations/request.yml`
- `.superplane/automations/plan.yml`
- `.superplane/automations/build.yml`
- `.superplane/automations/verify.yml`
- `.superplane/automations/approve.yml`
- `.superplane/README.md`

Depends On: chunk 1

Accept When:
- A product request can move through a configurable SuperPlane workflow with a human approval gate.
- The workflow is independent of the existing `factory/` pipeline and does not read or write `factory/jobs/`.
- Task state, artifacts, and run history are visible in SuperPlane.

Test Coverage:
- One dry-run request in a test workspace.
- Verification that no product run writes `factory/jobs/*/job.json`.

Open Questions:
- Which stages should be native SuperPlane components versus Bash/Prompt steps.

### 3. First-class Kimchi provider and agent runtime

Files Changed:
- `integrations/superplane/kimchi-provider/README.md`
- `integrations/superplane/kimchi-provider/provider.go`
- `integrations/superplane/kimchi-provider/provider_test.go`
- `integrations/superplane/kimchi-runner/README.md`
- `integrations/superplane/kimchi-runner/component.go`
- `integrations/superplane/kimchi-runner/component_test.go`

Depends On: chunk 1

Accept When:
- Kimchi appears as a named model source with default URL and model catalog.
- Per-workspace API keys and model allowlists work.
- A `runnerKimchi` prototype can execute `kimchi -p` in a runner sandbox and capture its result.

Test Coverage:
- Go unit tests for provider configuration and model listing.
- A runner task using a Kimchi model with mocked credentials in CI.

Open Questions:
- Whether these packages live in a SuperPlane fork or are proposed upstream first.
- Whether the Kimchi-native runner replaces or complements OpenCode.

### 4. Kimchi Remote Workspace fleet provider

Files Changed:
- `integrations/superplane/kimchi-fleet/README.md`
- `integrations/superplane/kimchi-fleet/provider.go`
- `integrations/superplane/kimchi-fleet/provider_test.go`
- `integrations/superplane/kimchi-fleet/bootstrap.sh`
- `superplane/fleet.kimchi.example.yml`

Depends On: chunks 1 and 3

Accept When:
- Fleet Manager can create and delete a Kimchi Remote Workspace for a queued task.
- The workspace starts a SuperPlane runner through `initScript` and registers with the local control plane.
- The runner executes one task and the workspace is deleted afterward.

Test Coverage:
- Unit tests with a mocked Kimchi Workspaces API.
- One live workspace lifecycle test with explicit cleanup verification.

Open Questions:
- Secure delivery of the short-lived runner registration token (files versus a Kimchi secret).
- Workspace image contents: required Node/OpenCode/toolchains and startup time.
- Whether Kimchi exposes a supported non-PTY bootstrap path for arbitrary runner processes.

### 5. MCP, cost, and governance

Files Changed:
- `superplane/mcp.kimchi.example.json`
- `integrations/superplane/kimchi-cost/README.md`
- `integrations/superplane/kimchi-cost/sync.go`
- `integrations/superplane/kimchi-cost/sync_test.go`
- `docs/kimchi-superplane-architecture.md`

Depends On: chunks 1 and 2

Accept When:
- Kimchi MCP gateway servers are available to SuperPlane agents.
- Kimchi usage/cost is reconciled to SuperPlane tasks using workspace/project tags.
- The architecture document covers identity, RBAC, budgets, audit, and deployment.

Test Coverage:
- MCP tool invocation from one automation.
- Cost sync unit tests with recorded Kimchi API fixtures.

Open Questions:
- Kimchi API support for per-key/per-tag cost queries needed by the sync.

## Verification Strategy

- Start with the live smoke automation; do not build integrations before inference works.
- Every integration has a mocked offline test and one documented live check.
- Workspace lifecycle tests must prove deletion in success and failure paths.
- Run SuperPlane's own targeted tests for any upstream package changed.

## Decision Log

- **Keep the existing factory independent:** the current `factory/` setup is not migrated or replaced. SuperPlane is a separate product track.
- **Adopt SuperPlane for the new product rather than continue the native control plane:** it already provides workflows, boards, sandboxes, runners, approvals, and cost UI. Building those again is not differentiating.
- **Kimchi inference via OpenAI-compatible custom provider first:** validated with live `/models`, chat completion, and OpenCode. A branded provider is product polish, not a prerequisite.
- **OpenCode before a Kimchi-native harness:** it is SuperPlane's existing custom-provider harness and works today. `runnerKimchi` is a later option for native sessions/transcripts.
- **Remote Workspaces as a fleet provider, not a PTY gate:** the old PTY approach starts the Kimchi TUI. Runner bootstrap must use `initScript` or another non-interactive path.
- **No hard fork by default:** keep deployment/workflows in this repo and propose provider code upstream unless velocity requires a temporary fork.

## Risks

- SuperPlane is young; pin versions and keep the old factory as a fallback until the new path is proven.
- Remote Workspace bootstrap may not support arbitrary long-lived runner processes; validate before committing to the fleet design.
- Custom provider/runner features may be license-gated in hosted SuperPlane; self-hosting is the baseline.
- Kimchi model catalog and pricing change; avoid hardcoding model lists in workflows.
- Two systems can diverge; keep product code isolated and never route product runs through `factory/jobs/`.
