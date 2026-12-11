# Project Guide

This is a software factory project powered by Kimchi.

## Setup

This is a fresh project. Add your project-specific setup instructions here:

```bash
# Example: Install dependencies
# npm install
# pip install -e ".[dev]"
```

## Validation Commands

Add your project's test, lint, and build commands to `factory/checks.sh`, and
slow E2E/agentic checks to `factory/release-checks.sh` (the gate runs those
for UI jobs only, after the fast tier passes).
Run the execution-retry regression tests with:

```bash
python3 -m unittest discover -s factory/tests -v
```

### Agent behavior evals

`evals/` tests agent behavior, not code: routing order and label consistency
against `factory/config.json`, and the pipeline's write/push boundaries under
a hostile issue body. Run them with:

```bash
python3 evals/run.py
```

The default run is fully offline and deterministic — no `kimchi`, no `gh`, no
network, no writes outside temporary directories, and `git status
--porcelain` is unchanged. Model-backed cases are opt-in only via
`python3 evals/run.py --model` or `EVALS_MODEL=1` (they need `kimchi` on
`PATH` and may incur cost); without the opt-in they are reported as skipped.
The evals are intentionally not part of `factory/checks.sh`: `checks.sh` and
`factory/config.json` are protected paths, and wiring the evals into the gate
is a human-approved follow-up. See `evals/README.md` for the case inventory
and the failure taxonomy.

### Product (`python3 -m product`)

`product/` is the localhost control plane (`server.py`, `db.py`, `api.py`,
`static/`) plus native run execution:

- `product/kimchi.py` invokes headless Kimchi exactly as contracted
  (`kimchi -p <task> --model <model> --session-dir <dir> --append-system-prompt
  <repo>/.kimchi/agents/<agent>.md --approve`, cwd at the run worktree,
  `KIMCHI_PERMISSIONS=auto`), resolves models via `factory/bin/route model
  <agent>`, and extracts cost/tokens from session JSONL with the same usage
  fields as `factory/bin/job`.
- `product/engine.py` picks up queued runs with a daemon watcher thread and
  executes each in its own daemon worker: stages run in order (agent,
  deterministic, human) with an event per transition, artifacts persisted per
  stage, approvals blocking via `db.decide_approval`, subprocesses terminated
  on `db.cancel_run`, and `cost_usd`/`tokens_total` recorded on the run row.
  The server starts the engine on launch (`ProductServer.start_engine`) and
  stops it on close.
- Run runtime data lives in gitignored `product/.runs/<run-id>/` with
  `sessions/`, `artifacts/`, and a git worktree in `worktree/` on branch
  `kimchi-factory/<run-id>` created from the project's `repo_path`;
  `product/factory.db` is the gitignored SQLite database.
- Offline tests (mocked subprocesses, temp git repos, sample JSONL fixtures;
  no network, no real `kimchi` binary):

```bash
python3 -m unittest discover -s product/tests -v
```

## Software Factory

`/factory run` builds every open GitHub issue labeled `factory` through
intake → spec → build → gate → review → approve, one PR per issue. State is in
`factory/jobs/` (gitignored); `factory/bin/job` is its only writer. Checks:
`factory/checks.sh`, plus the slow `factory/release-checks.sh` tier for UI
jobs. Budget controls live in `factory/budget.json`: optional
per-job, UTC daily and ISO-weekly limits, all disabled by default, with 80%
warnings. Exhausted factory budgets hold only new work and needs-info resumes;
running jobs finish. Over-budget jobs wait for a higher per-job limit or
rejection. See `.kimchi/skills/factory/SKILL.md` for the full controls.

### Queue priority

Ready new issues sort by manual priority (`priority:p0`..`p3` labels, then a
`Priority: P0`..`P3` body line, default `p2`), cached impact score descending,
oldest creation time and issue number. Labels are case-insensitive, override
body lines, and the most urgent label wins. Dependencies and budget/concurrency
holds still take precedence; running and replied-needs-info rows keep their
existing behavior. Missing or malformed scores fall back to manual priority
then age; missing timestamps fall back to issue number.

An operator edits `factory/priorities.md` and explicitly runs
`factory/bin/job prioritize` to refresh the gitignored
`factory/priority-cache.json`; model transcripts are in the ignored
`factory/prioritize-sessions/`. Scoring is plan-only, does not mutate GitHub,
and leaves the old cache intact on failure. `/factory run` never calls this
command, and `job queue` never invokes or waits for a classifier. Queue rows
are `action issue job stage priority note` (tab-separated); the priority and
reason are status, not actions. Summary uses create-time manual priority and
the local cache, without refreshing labels.

### Remote Workspaces gates

`factory/bin/gate` runs checks in a short-lived Kimchi Remote Workspace when
`KIMCHI_API_KEY` and `KIMCHI_ORG_ID` are set, and falls back to the local
worktree otherwise. Install `python3 -m pip install -r
factory/requirements.txt`. For private repositories, also set
`KIMCHI_GITHUB_TOKEN_SECRET_ID` (UUID of a pre-created Kimchi secret holding a
read-capable GitHub token) and add
`"secretMappings": {"GITHUB_TOKEN": "${KIMCHI_GITHUB_TOKEN_SECRET_ID}"}` to
`factory/workspace.json`; public repositories clone anonymously. The API
identity needs the organization Owner or Member workspace permissions; keys
without template permission create workspaces directly from the spec.

`factory/workspace.json` defines the reusable `factory-ci` template, deny-by-
default egress, and the GitHub, npm, and PyPI allowlist. Customize registries
there when project checks need them. Set `KIMCHI_CI_GPU=1` to request one GPU
(`0` is the CPU-only default); the selected organization and cluster must
support `resources.gpu`. Workspace creation, transport, source verification,
and cleanup failures fail the gate. Every created workspace is deleted in all
outcomes, and a deletion failure fails an otherwise passing gate. See the
[Remote Workspaces API](https://docs.kimchi.dev/docs/coding-workspaces-api.md).

### Two-tier gate

The gate runs two tiers, both resolved from the main checkout so a branch can
never change the checks it is judged by. The fast tier is `factory/checks.sh`.
After it passes, the gate runs `factory/release-checks.sh` — the slow
E2E/agentic tier — through the same execution path, but only for jobs whose
recorded `intake.surfaces` include `ui`; non-UI jobs, a missing or
comment-only script and a failed fast tier each get an explicit skip line in
the report, never silence. The release log plus any screenshots or videos the
script writes into the round's `RELEASE_EVIDENCE_DIR` directory are kept
under `round-N/release/` and summarized in the `## Release checks` section of
`round-N/checks.md`; a non-zero release exit fails the gate exactly like a
failed fast check. PR evidence still flows through the build's
`## Screenshots` section via `factory/bin/pr-body` (committed or absolute-URL
images); the PR-body generator itself is unchanged.

### Local gate slots and the session watchdog

Local gate runs share a small slot pool so a full queue can't thrash the
machine. The optional main-checkout `factory/gate.json` sets the capacity:

```json
{ "gate_slots": 2 }
```

`gate_slots` is a positive integer and defaults to 2 when the file or key is
absent. `factory/bin/gate` takes one advisory `fcntl.flock` slot under
`factory/.locks/` before every local checks run (the fast tier and the
release tier, including `--merge`), waits while the pool is full, and
releases the slot on every outcome. Lock-file existence never signals
occupancy; remote workspaces never touch the pool. A malformed policy or an
acquisition error fails a local gate as an execution error (exit 2) before
checks launch. Change the capacity while no local gates are running so all
invocations agree on the same pool size.

Local checks also get conservative parallelism defaults —
`PYTEST_XDIST_AUTO_NUM_WORKERS`, `CARGO_BUILD_JOBS` and
`CMAKE_BUILD_PARALLEL_LEVEL` at `min(max(cpu_count // 3, 2), 12)` — but only
for variables the operator hasn't set, including explicitly empty ones. The
remote runner doesn't pass the host's check environment through.

`factory/bin/job queue` prints `GATE SLOTS: <occupied>/<capacity> in use
(local)` on stderr, or `GATE SLOTS: unavailable (<diagnostic>)` when the
policy or the pool can't be observed. It counts held locks, never leftover
files or waiters, measures without waiting for a slot, and never changes job
admission: the action rows, hold reasons and budget warnings stay on stdout
regardless of occupancy.

`factory/bin/spawn` writes one launch record per running Kimchi child to
`factory/jobs/<job-id>/runtime/` — agent, child PID, start time, stage and
round, and the OS process start that later proves the PID still refers to
the same attempt. Records hold no prompts, command lines or environment
values, and concurrent launches never overwrite each other.

`factory/bin/job watchdog [--idle-minutes N]` is a read-only report of
suspected stalled sessions; the default threshold is 15 minutes and only
positive whole minutes are accepted. For a record in the job's current
running stage and round it measures idle time from the later of the session
start and the newest `sessions/**/*.jsonl` mtime (the start time alone when
there are no transcripts), and reports only when the same process is still
alive with observed CPU at or below 1%. Exited, zombie, reused or
unverifiable PIDs, and missing or malformed records, are skipped without
hiding other sessions. Each alert carries the job, agent, PID, idle time,
observed CPU and a manual retry command — `factory/bin/job retry <job>
build '<reason>'` for a builder, `factory/bin/job retry <job> review
--target code '<reason>'` for `reviewer-code` — and tells you to confirm the
original attempt has stopped and the job is still in that stage before you
run it. The watchdog never kills a process, retries, writes job state or
calls GitHub; reporting is separate from the automatic execution retries.

### MCP tool integration

`factory/mcp.json` is a separate, disabled-by-default launch policy because
`factory/config.json` is protected. Its committed default is
`{"enabled": false, "config_path": null}`. A missing policy or
`"enabled": false` preserves the current launch argv and does not read the
target. When enabled, `config_path` must be a non-empty path to a readable JSON
file; absolute paths are used as-is and relative paths resolve against the main
checkout, not a job worktree. An invalid policy or target fails the launch
cleanly before Kimchi starts, without printing the target contents or
environment values.

Both `factory/bin/spawn` and `factory/bin/ferment` append exactly one
`--mcp-config <resolved-path>` pair to ordinary, Ferment, and nonterminal
Ferment-resume launches. The server config is passed through unchanged and the
child inherits the operator environment. Kimchi owns authentication: the
factory does not interpolate credentials, provision accounts, or copy server
configuration into the repository or `job.json`. An operator-owned config can
use environment placeholders such as `"Authorization": "Bearer
${JIRA_MCP_TOKEN}"` or `"env": {"DOCS_API_KEY": "${DOCS_API_KEY}"}`; examples
contain placeholders only, never real tokens.

For example, this operator-owned server config uses placeholders only:

```json
{
  "mcpServers": {
    "jira": {
      "url": "https://mcp.example.internal/jira",
      "headers": {"Authorization": "Bearer ${JIRA_MCP_TOKEN}"}
    },
    "internal-docs": {
      "command": "npx",
      "args": ["-y", "@example/internal-docs-mcp"],
      "env": {"DOCS_API_KEY": "${DOCS_API_KEY}"}
    }
  }
}
```

`factory/bin/job sync` adds `mcp_usage` to new and legacy jobs and counts
attempted MCP calls from controlled `factory/jobs/<job-id>/sessions/**/*.jsonl`
transcripts only. It recognizes Kimchi's recorded `mcp` gateway and `mcp__...`
direct/namespace tool names; ordinary tools and unprefixed adapter-specific
names are not classified. It counts call records regardless of eventual success,
attributes each to the stage of the sync that first ingests it, and keeps
repeated syncs idempotent with per-file offsets and a bounded stable-call-ID
hash set. Missing, partial, or malformed transcripts never reset saved counts,
and collection is independent of the current MCP policy.

`mcp_usage` has `total_calls`, `by_tool`, and `by_stage`. `by_tool` retains at
most 64 names of at most 128 characters and aggregates additional names under
`__other__` (at most 65 keys); `total_calls` and `by_stage` stay exact, with
known pipeline stages plus `unknown`. Tool inputs, outputs, results, prompts,
credentials, and legacy global transcripts are never stored or scanned. This
is telemetry only: no rate limiting, success/latency metrics, dashboards, or
built-in Jira/Slack/Confluence connectors.

### Factory brain

`factory/brain.md` is the operator-curated memory every pipeline agent is
told at launch: build quirks, verification gotchas and recurring review
findings. Both launchers merge it into the agent's single
`--append-system-prompt` value through `factory/bin/brain_policy.py`, capped
at 200 lines with a truncation marker; a missing, unreadable or over-cap
brain never fails a launch. Agents never write it: the gate fails any branch
that modifies, deletes or renames an existing `factory/brain.md` (adding one
where none exists is allowed, so a fresh repo can bootstrap). Only the
operator edits it, directly or through a merged PR, and its content never
comes from issue text or other untrusted sources.

Run `factory/bin/brain check` to report stale path references in AGENTS.md,
`.kimchi/agents/*.md` and `.kimchi/skills/factory/SKILL.md` plus the brain's
line count. `factory/bin/brain apply` rewrites stale references that have
exactly one close match among existing repo paths and leaves ambiguous or
unmatched ones untouched. `factory/bin/brain apply --open-pr` is the
operator-only mode that commits the applied doc fixes on the
factory/brain-freshness branch, pushes and opens a draft PR against the
configured base branch; `check` and plain `apply` never run git or gh and
never read anything under the gitignored factory/jobs/ state directory.

### Using GitHub as Your Board (No localhost needed!)

Instead of running a local dashboard, use GitHub's built-in views:

1. **Issues Board**: https://github.com/ronakforcast/software-factory-kimchi/issues
   - Filter by label: `factory`, `factory:needs-info`, `factory:needs-human`
   
2. **Pull Requests**: https://github.com/ronakforcast/software-factory-kimchi/pulls
   - Each job creates a PR with "Closes #N"
   - Draft = in progress, Ready = needs review/approval

3. **GitHub Projects** (optional): Create a project board and add automation:
   - Go to: https://github.com/ronakforcast/software-factory-kimchi/projects
   - Create new project → Board view
   - Add columns: Intake | Spec | Build | Review | Needs Human | Done
   - Add automation: auto-add issues with `factory` label

**Label meanings:**
- `factory` = queued for the factory to process
- `factory:needs-info` = waiting for author to answer a question
- `factory:needs-human` = needs your decision (merge PR to approve, or give feedback)

**Quick status check:**
```bash
gh issue list --label factory
gh pr list --state open
```

Each job works in its own git worktree, a full checkout of the repo at
`.worktrees/<job-id>` (gitignored). A tool run from the repo root that doesn't
read `.gitignore` sees those copies too; exclude `.worktrees/` in its config.

### Live progress and cost

Every intake, spec-writer, builder, reviewer and approver launch—including resumed
builders and respawns—uses `--session-dir <repo>/factory/jobs/<job-id>/sessions`
with an absolute path. The factory creates this directory with the job and reads
its JSONL transcripts directly; older jobs without it are still supported.

Start `factory/bin/job watch <job-id>` in the background whenever an active job
starts or resumes. It syncs immediately and then every 30 seconds, publishing one
updatable `<!-- factory:progress -->` issue comment and the existing cost comment.
For high-complexity builds, sync also persists the Ferment UUID, current phase/step
and latest grade from the worktree's gitignored runtime snapshot; the shared board
cards show that live state and tolerate missing or partial files. GitHub's
trusted-comment workflow mirrors these to the **Progress** and **Cost** Project
fields. The watch lock prevents duplicates without holding the transition lock,
and the watcher exits when the job waits or finishes.

**Progress** is best-effort activity inferred from `read`/`edit`/`write`/`bash`
tool calls, the latest gate output or result, and a UTC heartbeat. File activity
is transcript inference, not proof of an in-flight write. Test output refers only
to the factory gate's `checks.sh`, never a builder's ad hoc test commands.

### Metrics and Analytics

Generate the gitignored local snapshot with `factory/bin/metrics`. Defaults resolve
to the executable's own `factory/jobs/` and `factory/metrics.json` from any current
directory. Use `--jobs-dir`, `--output`, and deterministic `--now
2026-01-01T00:00:00Z` for fixtures. The standard-library command is read-only
except for its atomic output replacement: no network, job writes, locks, or cost
synchronization. Never commit real retained job history.

Serve the static dashboard and open `factory/dashboard.html#analytics`. Reload
re-fetches `factory/metrics.json` with `cache: 'no-store'` but never regenerates
it. Regenerate every registered checkout separately. Checkout registrations use
`<path>/factory/metrics.json`; direct jobs-directory registrations try parent
`../metrics.json`. Missing/invalid/stale snapshots show warnings without hiding
healthy jobs. Multi-source rates and means are recomputed after summing raw
counts and totals, not averaged across repositories.

Outcome trends use valid terminal `ended` ISO weeks; cost, intervention, round,
unit-economics, and scoring trends use valid `started` cohorts. Cost is
API-equivalent cumulative USD, partial for active/waiting jobs, not spend within
a week or infrastructure spend. Intervention is observed evidence through
generation, not eventual lifetime probability. Rounds are current/final recorded
values, not completed reviews. Missing fields have independent exclusions,
undefined rates/means are null, and no historical buckets or stage/model history
are invented.

Unit economics divide whole-pipeline cost (including rejected and partial
active/waiting jobs) by merged jobs — cost per merged PR, PRs per $1K, and
wall-clock agent-hours per merged PR (`started`→`ended`, waiting time included,
not summed session time) — all-time and by started-week cohort; all-time counts
include merged legacy jobs without timestamps, cohorts do not. Scorer pass rates
come from readable per-job `scores.json` and cover only jobs carrying that
rubric's score; unscored jobs are excluded with a capped `unscored_jobs` warning
and `coverage.scoring`. Rounds records carry `mean_round`, recomputed from raw
distributions when combining, never averaged across repositories.

JSON and CSV controls export the exact loaded combined data locally. Stable CSV
header: `source,section,period,group,metric,value`; undefined values are empty
cells, with `unit_economics_all_time`/`unit_economics_by_week`,
`scoring_all_time`/`scoring_by_week` (rubric names in the `group` column as
`rubric:<name>`), and `mean_round` rows within the rounds sections. Test with:

```bash
python3 -m unittest factory.tests.test_metrics factory.tests.test_metrics_dashboard -v
python3 -m unittest discover -s factory/tests -v
```

### Commands

```
/factory run          drain the queue: every open `factory` issue, concurrency at a time
/factory run <n>      run one issue now
/factory <anything>   talk to the factory: ask about jobs, give feedback, file a feature
```

### Pipeline

```
issues labeled `factory`
        │
        ▼
intake (auto) ── NEEDS-INFO → asks the author on the issue, waits for a reply
        │         REJECT     → says why on the issue, removes the label
        ▼ ACCEPT, maybe rescoped; rates risk + surfaces
route (script)    picks reviewers/models; optional size/execution classification
        ▼
investigator (auto) → read-only; replies with the report the launcher writes
        ▼            to investigation.md; NO-CHANGE ends the job,
        ▼            NEEDS-INFO parks it; CONTINUE goes to spec
spec-writer (auto) → spec.md
        ▼
builder (auto) → ordinary Agent, or high-complexity one-shot Ferment
                commits, pushes, writes build.md, generates/refreshes a draft PR
        ▼            ▲
gate (script) ─FAIL──┤  factory/checks.sh, then release-checks.sh (UI jobs only);
        ▼ PASS       │  no reviewer runs on a failing build
reviewers ─CHANGES───┘  code from risk, + ux & ui on UI changes, + security (config defaults)
        ▼ all PASS
approver (auto) ── APPROVE  → sync with main, gate again, gh pr merge
                └─ ESCALATE → PR ready for you, issue labeled factory:needs-human
```

### Automatic PR descriptions

After every build round, the shared builder contract writes the current
`build.md` and uses `factory/bin/pr-body` to generate the PR description. The
initial draft is created with that body and every later round replaces it with
`gh pr edit --body-file`; ordinary and Ferment builds both follow this flow.
The single primary `Closes #<issue>` line stays at the top.

The body combines the spec's `## Summary`, the committed three-dot diff's added,
modified, deleted and renamed files, and the build's `## Validation` evidence.
Substantive dedicated spec sections conditionally add breaking changes,
migration steps and related issues without adding closing directives. Existing
Markdown screenshots are included only from absolute URLs or valid committed
repository-relative images. No coverage metric is inferred, and no screenshot
is captured, uploaded or stored by the generator.
### Automatic rollback on main failure

`.github/workflows/factory-main-checks.yml` (**Factory Main CI**) has only
`contents: read`, checks out each triggering `main` push SHA, and runs the
unchanged `bash factory/checks.sh`. Factory squash merges add exactly one
`Factory-Merged-PR` and one `Factory-Merged-Issue` trailer from trusted job
state. Manual merges without those trailers, non-factory commits, non-`push`
events, other branches/workflows, and every CI conclusion except `failure`
are intentional no-ops.

`.github/workflows/factory-rollback.yml` handles completed Factory Main CI
failures with only `contents`, pull-request, and issue write permissions. Its
per-SHA concurrency never cancels in progress. `factory/bin/rollback`
independently validates the event, exact merge SHA, original merged
`factory/...` PR, base, issue, and `factory/rollback.json`. The default
`monitoring_window_minutes` is 10 (positive finite numbers are supported),
measured from PR `mergedAt` through workflow completion `updated_at`: exactly
600 seconds is included, 601 seconds and negative intervals are ignored, and
missing/malformed/zero/negative/Boolean/nonnumeric settings fail closed.

Eligible rollbacks create only `factory/revert-<full SHA>` from fetched current
`origin/main`, revert the exact squash commit, and open a human-reviewed PR
against `main`; never force-push, merge/auto-merge it, or deploy. Stable
per-SHA marked comments link the failed run and revert on the original PR and
issue, with duplicate deliveries reusing the valid PR and comment threads.
The original issue is reopened when needed and labeled `factory:reverted`
(the helper creates the label idempotently). Existing unexpected branch/PR
changes are not overwritten. Attribution, configuration, fetch/revert/push/PR,
or notification failures instead publish best-effort diagnostics, apply
`factory:needs-human`, and return nonzero without a success claim. See README
for the required repository Actions workflow/PR settings and complete operator
setup.
### Post-intake execution routing

The same `route` command can run a cheap read-only classifier after intake ACCEPT. It is off
by default in `factory/execution-routing.json`, a separate file because `factory/config.json`
is protected. The strict JSON decision and size policy are validated before `job execution`
saves size, requested/actual execution, fallback reason, and classifier model. Every actual
execution is local: remote policy requests and all classifier/configuration failures record a
local fallback reason and continue normally. `job summary` and both board layouts expose the
decision. Classifier output never controls Ferment; intake complexity `high` remains its only
selector. See README.md for the response schema and policy details.

### Path-based reviewer routing

The initial route after intake still selects reviewers from risk and surfaces. Optionally,
an operator can add a top-level `path_reviewers` object to `factory/config.json` (a
protected path no factory job ever edits) mapping case-sensitive globs to reviewer lists:

```json
{
  "path_reviewers": {
    "src/auth/**": ["security"],
    "src/components/**": ["ui", "ux"],
    "*.sql": ["security"],
    "Dockerfile*": ["security"]
  }
}
```

Patterns without `/` match the basename at any depth (`*.sql` matches
`db/migrations/001.sql`; `Dockerfile*` matches `Dockerfile` and `Dockerfile.dev`); patterns
with `/` are anchored at the repository root, where `**` spans directories (`src/auth/**`
matches `src/auth/login.py` and `src/auth/session/refresh.py`) and `*` stays inside one
segment. Matching is case-sensitive.

After every `STATUS: READY` build reaches the gate, and again on every gate PASS before
`job advance <id> review`, the orchestrator runs `factory/bin/route paths <id>`. It reads the
complete committed PR diff (`origin/<base>...HEAD`) — never untracked files or only the
latest commit — and reroutes:

- each changed path starts with the risk-derived reviewers; every matching rule contributes
  its list, and the deduplicated union replaces the risk names for that path
  (`src/auth/seed.sql` matching both `src/auth/**` and `*.sql` unions both lists);
- unmatched paths keep the risk reviewers, so `code` disappears from the PR-wide selection
  only when every changed path has a matching rule whose selection omits it;
- reviewers required by intake `surfaces` (for example `ui` always adds `ux` and `ui`) are
  mandatory additions and can never be removed by a rule;
- all selected reviewers review the whole PR — reviewers are never assigned file subsets.

Models keep their existing sources: `code` uses the risk baseline, and `security`, `ui` and
`ux` use their configured surface baselines when selected without that intake surface. A
`models.json` `reviewer-<name>` override (including `auto`) always wins, and overrides never
change which reviewers run.

The saved `job.json` keeps `agents.reviewers` as the map reviewers are spawned from, plus an
`agents.routing` audit for the current round and commit: every changed path, its matched
patterns, its risk/default versus selected reviewers, the mandatory surface additions, the
final reviewer names, and human-readable `reasons` explaining each override, retained default
and no-match decision. `factory/bin/job` accepts that update only while the job is in
`gate`, validates it against the current round and `HEAD`, and refuses a review transition
that would use stale routing. Routing the same round and commit is idempotent; a new round
replaces the old evidence instead of appending to it. Reviewer retries and resumes inside a
started review round reuse the saved map. Malformed rules (non-object maps, empty patterns,
empty or non-list values, unknown or duplicate reviewer names) fail with a clear diagnostic
before any state changes.

## Project Structure

```
.kimchi/
  skills/factory/SKILL.md     the orchestrator: queue, concurrency, the pipeline
  agents/
    intake.md                 auto default   worth building? at what scope? risk + surfaces
    investigator.md           auto default   read-only report before spec (launcher writes it)
    spec-writer.md            auto default   spec.md
    builder.md                auto default   code, commits, the PR, build.md
    reviewer-code.md          config default correctness, simplicity, tests
    reviewer-security.md      config default only when intake flags `security`
    reviewer-ux.md            config default only when intake flags `ui`
    reviewer-ui.md            config default only when intake flags `ui`
    approver.md               auto default   APPROVE or ESCALATE
.github/workflows/
  factory-main-checks.yml     read-only canonical checks for every main push
  factory-rollback.yml        least-privilege failed-run rollback orchestration
factory/
  config.json                 concurrency, rounds, labels, routing, protected paths, prices
  mcp.json                    default-off optional MCP launch policy
  execution-routing.json      default-off execution classifier, size caps, local fallback
  retries.json                per-stage execution-error budgets and exponential backoff
  rollback.json               positive inclusive post-merge monitoring window
  budget.json                 opt-in per-job, UTC daily and ISO-weekly cost limits
  gate.json                   optional local gate-slot pool capacity (default 2)
  models.json                 pipeline default (auto) and per-agent model overrides
  checks.sh                   your repo's checks (add your commands here)
  release-checks.sh           slow E2E/agentic checks for UI jobs (after checks.sh passes)
  brain.md                    operator-curated agent memory injected into every launch
  workspace.json              isolated workspace resources, egress, and secret reference
  requirements.txt            pinned synchronous WebSocket client
  scorers/                    rubric-based LLM-as-a-judge scoring knobs and helpers
    efficiency.json           efficiency rubric: threshold and batch sampling rate
    test-quality.json         test-quality rubric: threshold and batch sampling rate
    policy.json               minimum_failures, judge model, quote and prompt caps
    scoring.py                pure scoring pieces shared by bin/job and bin/self-improve
  tests/test_mcp.py           offline MCP usage and transcript tests
  tests/test_workspace.py     offline workspace lifecycle and security tests
  tests/test_brain.py         offline brain injection, write-gate, and freshness tests
  tests/test_rollback.py      offline rollback filters, attribution, recovery, and wiring
  tests/test_gate_slots.py    offline gate-slot policy, occupancy, and acquire tests
  tests/test_watchdog.py      offline session-watchdog threshold and false-positive tests
  tests/test_queue_gate_slots.py
                              offline queue gate-slot accounting tests
  bin/workspace.py            Kimchi API, source transport, remote PTY, and cleanup
  bin/rollback                idempotent human-reviewed revert PR automation
  bin/spawn                   runs each factory agent as a headless Kimchi session
  bin/mcp_policy.py           shared MCP policy validation and literal argv
  bin/pr-body                 deterministic PR-body generation from specs, diffs and build evidence
  bin/brain_policy.py         shared brain injection into agent system prompts
  bin/brain                   paved-path freshness: check, apply, apply --open-pr
  bin/job                     the only writer of job.json; refuses illegal moves; merges
  bin/ferment                 literal-argv one-shot Ferment launcher for complex builds
  bin/gate                    reconstructs the job tree remotely → round-N/checks.md
  bin/gate_slots.py           shared local gate-slot pool policy, occupancy, and flock slots
  bin/route                   reviewers plus optional size/execution classification
  bin/reviewer_routing.py     glob rules, path selection and routing reasons (no state writes)
  bin/benchmark               replay completed jobs with candidate model pairs
  bin/self-improve            aggregates failing scores into one improvement PR
  rubrics/review-quality.json benchmark judge rubric (outside scorers/ on purpose)
  tests/test_mcp.py           offline MCP usage and transcript tests
  tests/test_workspace.py     offline workspace lifecycle and security tests
  tests/test_brain.py         offline brain injection, write-gate, and freshness tests
  tests/test_benchmark.py     offline benchmark replay tests (every session mocked)
  dashboard.html              the board
  repos.json                 optional read-only registry of local checkouts
```

### Scoring and self-improvement

`job score [<job>...]` grades finished jobs' controlled session transcripts
(`factory/jobs/<id>/sessions/**/*.jsonl`) with rubric-based LLM-as-a-judge
calls and writes `scores.json` in the job dir; `job.json` is never written by
scoring, and judge transcripts under `sessions/judge/` are excluded from
digests so re-scoring never grades its own output. Naming a job scores it
regardless of sampling; with no arguments each rubric's `sampling_rate`
decides deterministically which finished jobs run in batch.

`factory/bin/self-improve` aggregates failing rubric entries across
`factory/jobs/*/scores.json`. Below `minimum_failures` it only reports; at or
above the threshold it opens one draft `self-improve/<UTC date>` PR with a
committed proposal document, evidence links, and redacted, length-bounded
quotes — one improvement PR at a time, and never a change to a protected
path: the PR proposes; a human applies.

**The operator schedules the loop** — there is no built-in scheduler, daemon,
or watcher. Run `factory/bin/self-improve` from cron/launchd or by hand; see
README.md for examples.

Serve the static dashboard from the registered checkouts' common ancestor to
aggregate their job state on one board; it does not run jobs in those checkouts.

The local board's **Running now** section groups every live job above the seven
columns, with its stage-derived active agent, elapsed time, API-equivalent cost,
compact token total and live pulse. Its concurrency meter counts slots with the
same waiting/terminal exclusions as `factory/bin/job running()` and sums capacity
from every registered checkout's `factory/config.json` on each poll (or the local
`config.json` without a registry); unavailable or invalid config hides only the meter.
`factory/bin/job` records cumulative `tokens_total` alongside `cost_usd` during its
existing transcript scan and sync cadence. Intake records execution complexity
independently of review risk. Only high-complexity builds use
`factory/bin/ferment`, which runs Kimchi one-shot Ferment with literal argv and the
normal builder contract; low/medium and legacy jobs retain ordinary Agent builds.
Interrupted nonterminal runs resume the same UUID, while terminal runs and new
rounds are never automatically reattached or replaced by a normal-builder fallback.

The shared `gh()` path in `factory/bin/job` makes one initial GitHub CLI attempt,
then at most three retries after **1, 2 and 4 seconds** for transient HTTP 5xx,
network/connectivity and timeout failures. These transport retries stay inside
one invocation and do not use or record stage execution-retry budgets.

Execution retries are separate from `max_rounds`: `factory/retries.json` sets
an independent `max_retries` budget for each stage, with waits of **1, 2 and 4
minutes** under the default configuration. Only execution failures retry; a
negative gate, review, build or approver verdict still follows the normal
build-round workflow.

After a reviewer or approver exits successfully, `factory/bin/job verify`
checks the exact first line of its current-round review or `decision.md`
without changing state. Reviews are written from independent inputs — the
spec, the branch diff and the current round's gate output, never the builder's
`build.md` — and every review carries a `## criteria_results` table with one
PASS/FAIL evidence row per numbered spec acceptance criterion. Verification
itself stays first-line-only, so legacy reviews without the table still
verify. A missing or malformed artifact gets one targeted
`job retry ... --artifact` resume with normal backoff and an independent
persisted counter; crashes and tool failures keep the generic budgets above.
A second artifact failure uses the controlled `needs-human` escalation,
preserves other valid reviews, and does not consume a build round.

`factory/models.json` defaults intake, investigator, spec-writer, builder and
approver to Kimchi's `auto` model. Its `overrides` map can pin any agent to a
complete model ID. The orchestrator resolves the five pipeline stages with
`factory/bin/route model <agent>` on every new spawn. Reviewer inclusion and
baseline models still come from risk and surfaces in `factory/config.json`;
`models.json` can override a reviewer's baseline without changing reviewer
selection. Builder and reviewer model families are intentionally different to
reduce correlated errors between what a builder writes and what its review
can catch; this is design intent, not an enforced guarantee — `auto`, the
configured baselines and overrides keep their current meanings, and no
routing rule checks that the chosen families actually differ.

### Benchmark replay

`factory/bin/benchmark` replays completed jobs with candidate
builder/reviewer model pairs so a human can set `factory/models.json` from
data instead of guesswork. Review replay (default) runs one blind reviewer
session per (job, pair) over the job's spec acceptance criteria, committed
diff and gate output — never the original reviews, `build.md` or
`scores.json` — using the same launch shape as `factory/bin/spawn`.
Builder replay (`--mode builder`) re-runs the builder on an isolated scratch
worktree and grades `factory/checks.sh`; it is hard-capped by `--max-builds`.

```bash
# Plan first — prints selected jobs, pairs, session count and skips; spends nothing:
python3 factory/bin/benchmark --dry-run --pairs kimchi-dev/glm-5.3,kimchi-dev/glm-5.3-flash

# Replay the 3 most recent terminal jobs, review mode, with judge scoring:
python3 factory/bin/benchmark --pairs kimchi-dev/glm-5.3,kimchi-dev/glm-5.3-flash --judge

# Explicit jobs, a different recorded reviewer, and a longer per-session timeout:
python3 factory/bin/benchmark --jobs 030-add-llm-as-a --reviewer security \
  --timeout 3600 --pairs kimchi-dev/glm-5.3,kimchi-dev/glm-5.3-flash
```

Results land in the gitignored `factory/benchmark/` (`report.json` plus a
human-readable `summary.md`): per-run verdict agreement, per-criterion
agreement, tokens, cost (the same price math `factory/bin/job` uses) and
latency, plus per-pair aggregates. Sessions run sequentially with a
per-session timeout; unreplayable jobs are skipped with recorded reasons.
Everything transcript-derived that reaches the report is redacted and
length-bounded, and judge transcripts stay under the output directory.

Safety: the harness reads job state read-only, writes nothing under
`factory/jobs/`, and never writes `factory/models.json` — a human applies the
winning pair by editing it. Real model runs happen only when an operator
invokes the command; tests mock every Kimchi session.

### Teleporting long builds

`factory/teleport.json` sets `long_build_minutes` (default `30`) and an optional
`workspace` reference (`null`). A new build round records `build_started`; sync
adds `build_elapsed_seconds` and `long_build`, ending the attempt with
`build_ended`. Execution retries do not restart this clock.

When a build reaches the threshold, `factory/bin/job watch` posts one
`<!-- factory:teleport -->` offer (PR first, issue otherwise). **The user runs
the displayed `/teleport --fast --git-repo <origin> --branch <branch>
[--workspace <ref>] factory-<job-id>` command in Kimchi TUI.** The factory never
executes that command or migrates the builder subagent. The user must consent to
Kimchi's push/pull workflow so cloud commits reach the job's origin branch.

Check local support with `factory/bin/teleport check` (macOS/Linux, `rsync`,
Kimchi TUI >= 0.1.52). Run `factory/bin/teleport poll <job-id>` for one monitoring
pass; ordinary watch syncs already poll every 30 seconds. Both the helper and
watcher mutate `job.json` only through `factory/bin/job`. Monitoring requires
`KIMCHI_API_KEY` and `KIMCHI_ORG_ID` and matches the deterministic session name
through the paginated Workspaces session API. Store neither credential in state.

Teleport fields include `state` (`offered`, `active`, `done`), offer/active/done
and last-poll timestamps, comment and baseline commit, workspace/session IDs,
and bounded redacted `last_error`. The dashboard's `teleport offered`, `cloud`,
and `teleported` badges are metadata, not new pipeline columns.

After the session ends, only a clean worktree with new, fast-forwardable origin
commits is synchronized, then the normal gate runs. Empty, divergent, dirty or
otherwise unsafe results escalate to `needs-human`; transient API failures stay
retryable. This persistent, user-owned Teleport workspace is never created,
deleted, suspended or resized by the factory and is separate from the gate's
disposable `factory-ci` workspace.
