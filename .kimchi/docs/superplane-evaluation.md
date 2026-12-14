# SuperPlane as the base for the Kimchi factory product

Date: 2026-12-11

## Sources

- SuperPlane repository (Apache 2.0): https://github.com/superplanehq/superplane
- Build your own software factory: https://docs.superplane.com/concepts/building-your-factory/
- How SuperPlane works: https://docs.superplane.com/get-started/how-superplane-works/
- Agents and sandboxes: https://docs.superplane.com/concepts/agents/
- Model sources: https://docs.superplane.com/billing/model-sources/
- Workspace as code: https://docs.superplane.com/workspaces/workspace-as-code/
- Self-hosting overview: https://docs.superplane.com/self-hosting/overview/
- Single-VM install: https://docs.superplane.com/self-hosting/single-vm/
- Kimchi inference (OpenAI-compatible): https://docs.kimchi.dev/docs/model-apis-overview
- Kimchi OpenCode recipe: https://docs.kimchi.dev/docs/opencode

## What SuperPlane already provides

SuperPlane is an Apache 2.0 automation engine purpose-built for software factories:

- Workspaces, stages, and boards; tasks as the shared record across runs.
- YAML workspace/automations as code in `.superplane/`.
- Intakes from GitHub/Jira/Linear/Sentry/webhooks/schedules.
- Automations with Bash and Prompt steps, triggers, approval points, and retries.
- A fresh sandbox per automation run, on hosted runners or self-hosted runners.
- Agent settings: repositories, setup steps, MCP servers, and skills.
- Model sources: managed models, Anthropic/OpenAI/OpenRouter/custom provider keys, ChatGPT subscriptions.
- Harness selection by provider: OpenCode, Claude Code, or Codex.
- Per-task and per-automation usage/cost tracking, budgets, and merge-confidence checks.
- Self-host on a single Linux VM with Docker Compose; Kubernetes/Enterprise is paid.

This covers most of the native control plane, board, workflow designer, run engine, and cost UI we scoped in #69–#75.

## Why Kimchi fits

Kimchi Inference is OpenAI-compatible at `https://llm.kimchi.dev/openai/v1` and has an OpenCode setup recipe. SuperPlane supports custom provider keys and uses OpenCode as a harness for compatible providers. That makes a Kimchi model source the lowest-friction integration path.

Kimchi's differentiation can sit below SuperPlane's workflow layer:

1. **Inference:** Kimchi models as the workspace model source, with per-request tags for project/team/cost attribution.
2. **Execution:** Kimchi Remote Workspaces or sandboxes as the runner/sandbox backend for automation runs.
3. **Tools:** Kimchi MCP gateway servers configured in SuperPlane Agent settings.
4. **Workflow:** our intake → investigate → spec → build → gate → review → approve pipeline expressed as SuperPlane YAML, reusing the agent contracts and checks we already built.
5. **Governance:** Kimchi org identity, budgets, model routing, and audit around the SuperPlane engine.

## Build-vs-adopt read

Building the native `product/` control plane means reimplementing workflow orchestration, sandboxes, runners, boards, approvals, cost tracking, RBAC, and integrations. SuperPlane already has those, is Apache 2.0, and is designed to be extended with custom models and runners.

Recommendation: **use SuperPlane as the engine and build the Kimchi integration, not a parallel control plane.** Keep the current `product/` work as a prototype until a spike proves the integration; do not start #72/#73/#75 native UI work until that decision is made.

Risks to validate:

- SuperPlane was described as alpha in its launch post; assess stability for our use case.
- Custom provider keys and self-hosted runners may be plan/license gated in cloud; verify the open-source single-VM path supports the Kimchi provider and custom runner integration.
- Runner integration with Kimchi Remote Workspaces is the largest unknown: runner architecture, task broker protocol, and whether a workspace can be a runner or must be driven by one.
- Avoid a hard fork; prefer configuration, plugins, or upstream contributions.

## Validated integration points (2026-12-11)

Local source inspected at SuperPlane commit `9512f585b8e14097872afd901d2f3381ee59f531` and Kimchi commit from `getkimchi/kimchi`.

### 1. Inference: configuration first, first-class provider second

SuperPlane's custom provider path is implemented in:

- `pkg/integrations/customllm/customllm.go` — accepts `baseURL`, `apiKey`, and API type `openai-compatible`.
- `pkg/grpc/actions/factories/switch_factory_model_source.go` — stores the provider and rewrites workspace agents to `runnerOpenRouter` with `llmProvider=custom`.
- `pkg/components/runner/openrouter/run.js` — writes an OpenCode config whose provider uses `@ai-sdk/openai-compatible`, the configured base URL/key, and the selected model allowlist.

Validated live:

- `GET https://llm.kimchi.dev/openai/v1/models` returns 60 models, including `auto`, `kimi-k3.1-pro`, and `minimax-m3.1-flash`.
- OpenCode with the Kimchi provider returned `kimchi-opencode-ok` from `kimi-k3.1-pro`.

Product work: a Kimchi-branded model source (default URL, model catalog, per-workspace keys/tags) rather than a generic custom provider. No engine fork is needed for basic inference.

### 2. Agents: OpenCode now, Kimchi-native harness later

SuperPlane agent settings already supply repositories, setup steps, MCP servers, and skills to every run. Two Kimchi paths:

- **Now:** Kimchi inference through SuperPlane's OpenCode harness. This works with the custom provider path.
- **Later:** a `runnerKimchi` component that invokes `kimchi -p` directly, preserving Kimchi sessions, transcripts, model routing, and cost accounting. This is analogous to the existing `claude/`, `codex/`, and `openrouter/` runner components.

Kimchi skills and agent contracts (`.kimchi/skills`, `.kimchi/agents`) can be mounted as SuperPlane workspace skills or setup assets.

### 3. Sandboxes/remote workloads: Kimchi fleet provider

SuperPlane's extension seam is `pkg/fleets/provider.Provider`:

- `Name`, `List`, `BuildBootstrap`, `Create`, `Delete`.
- Existing implementations: Docker, AWS, Azure, GCP, and Daytona (`pkg/fleets/provider/daytona/provider.go` is the closest model).
- Fleet Manager reconciles queued task demand and starts one ephemeral runner per sandbox.

Kimchi Remote Workspaces expose workspace/template/session APIs and a worker API (`src/sandbox/worker` in `getkimchi/kimchi`). A Kimchi provider should create a workspace, start the SuperPlane runner inside it, and delete it when the runner exits. The most promising bootstrap path is the workspace `initScript` plus files/secret handling; the PTY path used by the old gate is not suitable because it starts the Kimchi TUI.

This is the largest engineering item and should be a separate milestone after inference/agents work in local SuperPlane.

### 4. MCP and tools

SuperPlane writes enabled workspace MCP servers into each run's OpenCode config (`pkg/components/runner/workspace_agent_resources.go` and `openrouter/run.js`). Kimchi MCP gateway servers can be registered as workspace MCP servers with headers/secrets, so no engine change is required for the first version.

### 5. Cost and governance

SuperPlane records per-task/per-automation tokens and estimated cost. Kimchi remains the inference billing authority. Use Kimchi API keys per workspace/project and request tags (`project:`, `team:`) for attribution, then reconcile Kimchi usage/cost back to SuperPlane tasks. Kimchi org identity, budgets, and model routing are later control-plane integrations.

## Revised plan

1. Finish the local SuperPlane dev install and owner setup.
2. Configure Kimchi as the custom OpenAI-compatible model source and run one automation end-to-end.
3. Port one factory stage into `.superplane/` YAML and verify task state, artifacts, MCP, and cost.
4. Prototype the Kimchi fleet provider using workspace `initScript` bootstrap; keep the old PTY gate out of the design.
5. Re-scope the backlog into Kimchi/SuperPlane integration issues and archive the native product path.
