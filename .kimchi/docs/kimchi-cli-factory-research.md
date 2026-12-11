# Kimchi CLI Research for Factory Automation

Source: https://docs.kimchi.dev/docs/kimchi-cli.md, coding-headless.md, coding-ferment-reference.md, model-router.md, coding-workspaces-api.md

## Headless mode (the factory's execution engine)

```bash
kimchi -p "prompt" --model provider/id[:thinking] --thinking high
```

- `-p` / `--print`: process prompt, write answer to stdout, exit
- Exit codes: 0 = finished (NOT necessarily succeeded), 74 = provider failed after retries, other = error
- **Always verify artifacts** - exit 0 doesn't mean the task happened

## Key flags for factory agents

| Flag | Factory use |
|------|-------------|
| `--model provider/id[:thinking]` | Per-stage model selection |
| `--thinking off..max` | Reasoning effort per stage |
| `--append-system-prompt "..."` | Inject stage-specific instructions |
| `--mcp-config /path` | Per-job MCP tools |
| `--deny-tool "web_fetch,curl"` | Restrict stage capabilities |
| `--allow-tool "bash"` | Allow specific tools |
| `--session-dir <dir>` | Factory-controlled transcript location |
| `--no-session` | Ephemeral runs |
| `--name "job-stage"` | Named sessions |
| `--resume <id>` / `--session <partial>` | Resume after crash |
| `--continue` | Resume most recent |
| `--approve` | Trust directory for one run |
| `--plan` | Read-only planning |
| `--ferment-oneshot` | Full autonomous ferment |
| `--mode json\|rpc` | Protocol streams (tool builders) |

## Environment variables

| Var | Use |
|-----|-----|
| `KIMCHI_API_KEY` | Auth for headless |
| `KIMCHI_PERMISSIONS=default\|plan\|auto\|yolo` | Permission mode |
| `KIMCHI_TAGS=job:003,stage:build` | Cost attribution per job |
| `KIMCHI_TELEMETRY_ENABLED=0` | Quiet CI runs |
| `KIMCHI_NO_UPDATE_CHECK=1` | No update probe |
| `KIMCHI_ACTIVE_FERMENT=<id>` | Attach ferment at startup |
| `KIMCHI_REGION=us\|eu` | Region |

## Auto model routing

- Model name `auto` routes each request to the best model
- Default for new sessions
- No markup; billed at the picked model's rate
- **Factory can use `--model auto` for any stage**

## Ferment headless

```bash
KIMCHI_PERMISSIONS=auto kimchi -p "<task>" --ferment-oneshot
```

- Creates ferment, scopes automatically, executes without prompts
- Always exits terminal (complete or abandoned)
- State file: `.kimchi/ferments/<uuid>.json` (stable schema, inspectable)
- `KIMCHI_ACTIVE_FERMENT=<id>` attaches a saved nonterminal run at startup

The factory uses this only for `COMPLEXITY: high` builds. `factory/bin/ferment`
passes the task as one literal argv element, adds `--approve`, the existing
builder model, an absolute job session directory, and the complete builder
contract through `--append-system-prompt`. Retries and orchestrator restarts use
`--resume` to attach the saved nonterminal UUID; a new build round does not.
Terminal runs are never reattached, artifacts are still verified by the normal
gate, and a failed Ferment never falls back to the ordinary builder.

## Remote Workspaces API

- Base: `https://api.cast.ai/ai-optimizer/v1beta/organizations/{orgId}/workspaces`
- Auth: `X-API-Key` header
- Create with spec: resources, dependencies, egressPolicy, initScript, files, secretMappings
- Templates for reusable config
- Sessions/events/usage/cost endpoints
- Delete after use

## Implications for factory issues

- **#3 Ferment**: Real integration possible via `--ferment-oneshot` + `KIMCHI_ACTIVE_FERMENT` + state file
- **#4 Auto-router**: `--model auto` - trivial
- **#7 Secure workspaces**: Workspaces API - buildable
- **#8 Progress**: `--session-dir` per job → parse JSONL transcripts for tool calls
- **#11 Retry**: Exit code 74 = provider failure → retry with backoff
- **#18 MCP**: `--mcp-config` per job

## Factory Teleport integration

Check prerequisites with `factory/bin/teleport check`, then let the watcher offer
one command after `factory/teleport.json` (`long_build_minutes: 30`, optional
`workspace: null`) is reached. A manual single pass is
`factory/bin/teleport poll <job-id>`. The exact handoff contract is:

```text
/teleport --fast --git-repo <validated-origin> --branch <job-branch> [--workspace <configured-ref>] factory-<job-id>
```

Only the user types this in Kimchi TUI 0.1.52+ (macOS/Linux with `rsync`); no
factory code invokes it, and it does not migrate the running builder subagent.
`--fast` carries the local diff. Do not add `--allow-dirty`, `--force`,
`--no-git-token`, or `--skip-session`. Cloud changes must use Kimchi's
user-consented push/pull workflow before the factory can resume them from origin.

With `KIMCHI_API_KEY` and `KIMCHI_ORG_ID`, the existing API client reads
`GET /organizations/{orgId}/workspaces/-/sessions`, following `nextPageCursor`.
Matching uses exact session `name`; configured workspace references are also
enforced. The fields used are `workspaceId`, `alive`, and session `name`/identifier
(`id` or `sessionId` when returned); `startedTime` and `agentMode` may be present
but are not ownership evidence. Ambiguous, missing or malformed matches never
complete a job. `alive: true` moves offered → active; `alive: false` records done
before synchronizing. `job.json` records timestamps, IDs, offer comment/baseline,
and a bounded redacted error, written only by `factory/bin/job`.

A finished session fetches the branch and requires new baseline descendants, a
clean local tree and a fast-forward. Success records the synchronized commit and
continues build → gate without inventing `build.md`. No new commits, divergence,
a dirty tree, failed pushed-branch/PR requirements, or ambiguous identity produce
`needs-human`; transient transport errors remain monitoring errors. Dashboard
`teleport offered` / `cloud` / `teleported` badges do not change stages.

Teleport monitors a persistent user workspace. This is completely separate from
`factory/bin/gate`'s disposable `factory-ci` workspace: Teleport never creates,
deletes, suspends or resizes it, and CI lifecycle behavior is unchanged.
