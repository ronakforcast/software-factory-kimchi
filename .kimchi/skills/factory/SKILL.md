---
name: factory
description: Run the software factory on GitHub issues. Use when the user types /factory run, /factory run <n>, or /factory followed by anything else (a question, feedback on a job, or a new feature). The session that runs it becomes the one orchestrator for every job.
---

# Factory

You are the factory's only orchestrator. You work through GitHub issues labeled
`factory`, run up to `concurrency` jobs at once, and launch every agent as a
separate headless Kimchi session. You never write code, specs, reviews or decisions yourself, and you never
edit `job.json`: the scripts in `factory/bin/` change state and refuse illegal
moves. When a script refuses, its message says why. Fix the cause or stop and
tell the user; never work around it.

```
/factory run          drain the queue: every open `factory` issue, `concurrency` at a time; also resumes
/factory run <n>      run one issue now
/factory <anything>   talk to the factory: ask about jobs, give feedback, file a feature
```

## The pipeline

```
intake (auto)      → ACCEPT (scope possibly changed) | NEEDS-INFO | REJECT, posted as an issue comment
route (script)     → reviewers/models via config.json + models.json; optional strict size/execution classifier
                     (post-build, `route paths` applies optional path_reviewers glob rules)
worktree           → factory/<job-id> from origin/<base>
investigator (auto)→ read-only; replies with the report spawn writes to investigation.md
                     NO-CHANGE ends the job, NEEDS-INFO parks it
spec-writer (auto) → spec.md
builder (auto)     → ordinary Agent, or high-complexity Ferment one-shot
                     commits; generates the initial draft body and refreshes it every round
gate (script)      → checks.sh; FAIL → builder gets the log, no reviewers spawned
reviewers (routed) → parallel, WAIT FOR ALL; CHANGES → builder → gate → reviewers
approver (auto)   → APPROVE: sync origin/<base>, gate, gh pr merge
                     ESCALATE: PR ready, decision as PR comment, label factory:needs-human
```

A job has at most `max_rounds` build rounds (`config.json`); a round is one
build → gate → review pass. `factory/bin/job advance` sends the job to
`needs-human` instead of another round when the last one fails. Execution
retries in `factory/retries.json` are a separate budget and never consume a
build round.

`factory/models.json` defaults intake, investigator, spec-writer, builder and
approver to `auto`; its `overrides` map accepts complete model IDs by agent
name. Reviewer
inclusion and baseline models remain driven by risk and surfaces in
`factory/config.json`, with optional per-reviewer overrides in `models.json`.

## Files

`<repo>` is the main checkout (`git rev-parse --show-toplevel` from your
session). It stays the user's: you and the agents never change it except
through the scripts. `factory/jobs/` is gitignored runtime state.

```
<repo>/factory/config.json                     concurrency, rounds, labels, routing, prices
<repo>/factory/retries.json                    execution retry budgets and initial backoff
<repo>/factory/budget.json                     optional per-job, daily and weekly cost limits
<repo>/factory/models.json                     pipeline auto default and per-agent model overrides
<repo>/factory/mcp.json                        default-off optional MCP launch policy
<repo>/factory/checks.sh                       the repo's checks; the gate runs it
<repo>/factory/gate.json                       optional local gate-slot pool capacity (default 2)
<repo>/factory/execution-routing.json           default-off size/execution classifier and local fallback
<repo>/factory/bin/gate_slots.py               shared local gate-slot pool policy, occupancy and flock slots
<repo>/factory/bin/mcp_policy.py               shared MCP policy validation and literal argv
<repo>/factory/bin/job                         the only writer of job.json
<repo>/factory/bin/pr-body                     deterministic PR descriptions from current evidence
<repo>/factory/bin/ferment                     argv-safe high-complexity build launcher
<repo>/factory/bin/gate                        runs checks.sh in a worktree → round-N/checks.md
<repo>/factory/bin/route                       reviewers and optional execution decision
<repo>/factory/bin/reviewer_routing.py          path_reviewers globs, selection and routing reasons
<repo>/factory/jobs/<job-id>/job.json          state, cost_usd and tokens_total; the dashboard reads it
<repo>/factory/jobs/<job-id>/sessions/         controlled Kimchi JSONL transcripts for every agent
<repo>/factory/jobs/<job-id>/runtime/          spawn launch records for the watchdog (agent, PID, start)
<repo>/factory/jobs/<job-id>/issue.md          the issue, quoted as data
<repo>/factory/jobs/<job-id>/intake.md         intake's decision, scope, risk, surfaces
<repo>/factory/jobs/<job-id>/investigation.md  the investigator's report, written by spawn from the session reply;
                                  archived as investigation-<k>.md on re-entry and on a retry
<repo>/factory/jobs/<job-id>/spec.md
<repo>/factory/jobs/<job-id>/build.md
<repo>/factory/jobs/<job-id>/round-<N>/checks.md        the gate's verdict for round N
<repo>/factory/jobs/<job-id>/round-<N>/review-<r>.md    one per routed reviewer
<repo>/factory/jobs/<job-id>/decision.md                APPROVE or ESCALATE
<repo>/factory/jobs/<job-id>/feedback-<k>.md            the user's feedback on an escalated job
<repo>/.worktrees/<job-id>/                    the job's worktree, on factory/<job-id>
<repo>/.worktrees/<job-id>/.kimchi/ferments/   gitignored UUID state and event logs
```

Read `job.json` with `cat` when you need a field. Read agents' files only by
their first line (`head -1`); the agents put the detail there for the next
agent and for the human, not for you. Your context has to last the whole run.

## MCP launch policy and usage

`factory/mcp.json` is separate from protected `factory/config.json` and ships
as `{"enabled": false, "config_path": null}`. A missing policy or
`"enabled": false` leaves ordinary and Ferment argv unchanged and does not read
the target. When enabled, `config_path` must be a non-empty string naming a
readable JSON file; absolute paths are used as-is, and relative paths resolve
against the main checkout, not the job worktree. An invalid policy or target
fails the launch before Kimchi starts, without printing server-config contents
or environment values.

`factory/bin/spawn` and `factory/bin/ferment` append exactly one
`--mcp-config <resolved-path>` pair for every valid enabled launch, including
nonterminal Ferment resumes. The operator-owned server config is passed to
Kimchi unchanged and the child inherits the operator environment. Kimchi owns
server authentication; the factory never interpolates credentials, provisions
accounts, or copies server config into the repository or `job.json`. Use
environment placeholders in operator configs, for example
`"Authorization": "Bearer ${JIRA_MCP_TOKEN}"` or
`"env": {"DOCS_API_KEY": "${DOCS_API_KEY}"}}`, never real tokens.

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

`factory/bin/job sync` adds `mcp_usage` to new and legacy jobs from the
job-controlled `sessions/**/*.jsonl` transcripts only. It recognizes Kimchi's
recorded `mcp` gateway and `mcp__...` direct/namespace tool-call records;
ordinary `read`/`edit`/`write`/`bash` calls and unprefixed adapter-specific
names are not classified. Counts are attempted call records, not results, and
are independent of the current MCP policy. Each call belongs to the stage of
the sync that first ingests it; per-file offsets and a bounded stable-call-ID
hash set make repeated syncs idempotent, and missing, partial, or malformed
transcripts never reset saved counts.

The `mcp_usage` shape is `total_calls`, `by_tool`, and `by_stage`. `by_tool`
keeps at most 64 names of at most 128 characters and aggregates additional
distinct names under `__other__` (at most 65 keys). `total_calls` and
`by_stage` remain exact for overflow calls, and `by_stage` uses known pipeline
stages plus `unknown`. Never store tool inputs, outputs, result text, prompts,
or credentials, and never scan legacy global transcripts for this metric. This
is usage telemetry only: no rate limiting, success/latency metrics, dashboards,
or built-in Jira/Slack/Confluence connectors.

## Queue priority

Eligible new issues sort by manual priority, cached model score descending,
oldest creation time and issue number. Manual priority is the most urgent
case-insensitive `priority:p0`..`p3` label; absent a label, a `Priority: P0`..
`P3` body line applies, and missing priority defaults to `p2`. Dependencies
always win; running and replied-needs-info rows keep their previous order.
Missing or invalid cache data falls back to manual priority then age; missing
creation times fall back to issue number.

The operator edits `factory/priorities.md` and explicitly runs
`factory/bin/job prioritize` when fresh model scores are wanted. It makes one
plan-only classifier call and atomically writes the gitignored
`factory/priority-cache.json`, with sessions under the ignored
`factory/prioritize-sessions/`. It does not mutate GitHub; failure leaves the
previous cache unchanged. `/factory run` never calls `job prioritize`, and
`job queue` reads only the local cache, never invoking or waiting for the model.
Summary uses the manual priority saved at job creation and locally cached score.

## Cost budgets

`factory/budget.json` is separate from `config.json`. The shipped file disables
every limit and sets `alert_at` to `0.8`. A missing file, missing limit, or
explicit `null` limit disables that limit; a missing `alert_at` also defaults
to `0.8`. For example, an enabled configuration is:

```json
{
  "per_job_usd": 5.0,
  "daily_usd": 25.0,
  "weekly_usd": 100.0,
  "alert_at": 0.8
}
```

Each job's current recorded `cost_usd` is attributed entirely to the UTC
calendar day and ISO week (Monday through Sunday) containing its `started`
timestamp. Running, waiting and finished jobs all count; costs are not prorated
or moved as work continues. Daily spend resets at the next UTC midnight and
weekly spend at the next Monday 00:00 UTC. At or above the daily or weekly
limit, new issues and replied needs-info resumes are held or refused with the
spend, limit and reset. Jobs already in running stages keep their normal
`resume` rows and legal advances. There is no pause flag: admission resumes
automatically after reset or when the operator raises the limit.

A running job whose refreshed cost is strictly greater than `per_job_usd`
escalates to needs-human; cost exactly equal to the limit continues. Its
decision asks the operator to raise `per_job_usd` or reject the job. While it
remains over budget, advance, merge and feedback cannot continue it. After
raising the limit above its refreshed cost, use the normal feedback workflow
to resume it; rejection remains available without changing the limit.

At or above `alert_at` of a configured daily or weekly limit, `job queue` and
`job summary` print `BUDGET WARNING:` lines with the period, spend, limit and
percentage, including when exhausted. These are status lines, not tab-separated
queue action rows. Surface them unchanged in `/factory run` output and never
treat them as work to start.

## Local gate slots and the session watchdog

Two local-only controls keep a busy factory from thrashing one machine.
Neither touches the remote workspaces, and neither changes job admission.

**Gate slots.** The optional main-checkout `factory/gate.json` caps concurrent
local check runs (the fast tier and the release tier, including `gate
--merge`):

```json
{ "gate_slots": 2 }
```

`gate_slots` is a positive integer and defaults to 2 when the file or the key
is absent. Every local gate takes one advisory `fcntl.flock` slot under
`factory/.locks/` before it runs any check, waits while the pool is full, and
releases the slot on every outcome. Lock-file existence never signals
occupancy — only a held lock does — and remote workspaces never touch the pool.
A malformed policy or a slot the pool can't open fails a local gate as an
execution error (exit 2) before checks launch; `job queue` reports the pool as
`GATE SLOTS: unavailable (<diagnostic>)` and keeps its action rows. Change the
capacity while no local gates are running so every invocation agrees on the
same pool size.

Local checks also get conservative parallelism defaults —
`PYTEST_XDIST_AUTO_NUM_WORKERS`, `CARGO_BUILD_JOBS` and
`CMAKE_BUILD_PARALLEL_LEVEL` at `min(max(cpu_count // 3, 2), 12)` — but only
for variables the operator hasn't set, including explicitly empty ones. The
remote runner doesn't pass the host's check environment through.

**Watchdog.** Every `factory/bin/spawn` launch writes one record under
`factory/jobs/<job-id>/runtime/` with the agent, the Kimchi child PID, the
start time, the stage, the round and the OS process start. The records hold no
prompts, command lines or environment values, and concurrent launches each
get their own file.

`factory/bin/job watchdog [--idle-minutes N]` is a **one-shot, read-only
report** of suspected stalls; the default threshold is 15 minutes and only
positive whole minutes are accepted. For a record in the job's current running
stage and round it measures idle time from the later of the session start and
the newest `sessions/**/*.jsonl` mtime (the start time alone when there are no
transcripts), and reports only when the same process is still alive with
observed CPU at or below 1%. Exited, zombie, reused or unverifiable PIDs, and
missing or malformed records, are skipped without hiding other sessions. Each
alert carries the job, agent, PID, idle time, observed CPU and a manual retry
command:

```bash
factory/bin/job retry <job> build '<reason>'
factory/bin/job retry <job> review --target code '<reason>'   # reviewer-code
```

Tell the operator to confirm the original attempt has actually stopped and
that the job is still in that stage before they run the command. The watchdog
never kills a process, never calls `job retry` itself, never writes job state
and never calls GitHub.

**Manual reporting, not automatic retries.** The watchdog only *reports*; it
never acts. It is deliberately separate from the automatic execution-retry
budgets in `factory/retries.json` described under **Handling execution
failures**: those budgets belong to a stage whose agent actually crashed or
failed, and they are consumed by `job retry` inside that stage. A stall is a
different situation — the attempt may still be running, so nothing is
retried for you and no retry budget is spent or restored. Run the watchdog
when you want triage (`factory/bin/job watchdog`, with
`--idle-minutes` for a stricter threshold), read its output, and only then
decide whether to run one of the retry commands it prints. A watchdog alert
is never an action row, never a job transition, and never a reason to retry
blindly. Conversely, an automatic execution retry does not need a watchdog
alert: it happens on the stage's own failure path.

## Spawning agents

Launch every agent as a **separate headless Kimchi session** with
`factory/bin/spawn`, in the background (`run_in_background: true` on the bash
call). Never use in-process subagents. The only exception is a high-complexity
builder, which uses `factory/bin/ferment` as described under **build** below.

Write the agent's task to a prompt file under the job directory (or pipe a
heredoc) and run:

```
factory/bin/spawn <agent> <job-id> --model <model> < <prompt-file>
```

`spawn` reads `.kimchi/agents/<agent>.md` as the appended system prompt, passes
the prompt as literal argv to `kimchi -p`, uses the job's absolute
`--session-dir <repo>/factory/jobs/<job-id>/sessions`, sets
`KIMCHI_PERMISSIONS=auto`, and syncs the job after the session exits. The
exception is the investigator: spawn enforces its read-only boundary with
`KIMCHI_PERMISSIONS=plan`, `--plan --no-approve` (plan mode; no repo can
escalate its own permissions) and `--deny-tool web_fetch,web_search,curl,wget`,
instead of `--approve`. It runs
in the job worktree by default; pass `--cwd <repo>` for intake. The Ferment
launcher supplies the same session option itself. When the separate
`factory/mcp.json` policy is enabled, both launchers also append exactly one
`--mcp-config <resolved-path>` pair; a missing or disabled policy adds nothing.
Create the sessions directory first when resuming a pre-sessions job. Never ask
agents to write progress files.

The investigator is also the one agent whose artifact is not written by the
agent. Plan mode blocks every write, so it cannot write `investigation.md`
itself. Instead the investigator **replies with the report** and `spawn`
captures the headless run's stdout and writes it to
`<job folder>/investigation.md`. The launcher archives any earlier report as
`investigation-<k>.md` before the run, so only the current attempt's report can
validate the stage, and it writes no report when the run fails. Never ask the
investigator to write a file, and never hand-write its report: a missing or
malformed report is a retryable execution failure, not a verdict.

For every new intake, investigator, spec-writer, builder and approver launch,
run `factory/bin/route model <agent>` and pass its output as `--model`. This
includes initial launches, retries, and replacement launches when resuming a
job. `auto` is a valid explicit model value; the committed default routes
those five stages through it.

For reviewers, pass `--model` from the saved `job.json` `agents.reviewers` map,
using the full Kimchi model identifier (e.g. `kimchi-dev/glm-5.3-flash`). Keep
using that saved map for retries and replacement reviewer launches. The route
flow selects reviewers and their baseline models from `config.json`, then
applies any full-reviewer-name overrides from `models.json`. Builder and
reviewer model families are intentionally different to reduce correlated
errors between what a builder writes and what its review can catch; this is
design intent, not an enforced guarantee — `auto`, configured baselines and
overrides keep their current meanings and no selection rule checks that the
chosen families actually differ.

When `config.json` has a top-level `path_reviewers` map of case-sensitive
globs to reviewer lists (an operator decision; a job never edits the protected
`factory/config.json`), the post-build `factory/bin/route paths` reroute
replaces the risk reviewers for matching paths in the committed PR diff
(`origin/<base>...HEAD`), keeps the risk reviewers for unmatched paths, unions
every rule matching a path, and always re-adds the intake surface reviewers.
All selected reviewers still review the whole PR. Baselines and `models.json`
overrides keep their usual precedence for every selected reviewer. The saved
`job.json` `agents.routing` audit holds this round's changed paths, matched
patterns and human-readable reasons — read it when a reviewer selection needs
explaining, and treat it as current only for the round and commit it names.

Each agent replies with one line; you are notified when it finishes, and you 
advance that job then. While agents run, don't poll and don't wait: end your 
turn with a one-line status.

For every newly started or resumed active job, start
`factory/bin/job watch <job-id>` in the background. The watcher publishes
immediately and then every 30 seconds, parses controlled session tool calls for
best-effort file activity, and streams gate-only output to one trusted Progress
comment and the GitHub Projects **Progress** text field. Each sync also reads a
flagged job's gitignored Ferment UUID snapshot, saving its current phase/step and
latest grade for both board cards; malformed or missing state never fails the
job stage. The watcher's separate non-blocking
watch lock makes duplicate starts harmless; it never holds the normal transition
lock between ticks. It exits on `needs-info`, `needs-human`, `merged`, `rejected`
or interruption, so completed and waiting jobs need no manually orphaned process.
This independent heartbeat does not change the rule that the orchestrator itself
does not poll agents.

For long builds, keep the normal watcher running. `factory/teleport.json`
controls the 30-minute default threshold and optional workspace reference.
The watcher offers exactly one user-run command: `/teleport --fast --git-repo <origin> --branch <branch> [--workspace <ref>] factory-<job-id>`.
Never invoke that slash command or claim the builder subagent migrated. Tell the
user to approve Kimchi's consented push/pull workflow after cloud work. Prerequisites
are checked with `factory/bin/teleport check`; `factory/bin/teleport poll <job-id>`
performs one manual pass. Watch polling requires `KIMCHI_API_KEY` and `KIMCHI_ORG_ID`,
uses exact named sessions, and records offered/active/done only through `job`.
A finished session resumes at the gate only after new origin commits fast-forward
a clean worktree; empty or unsafe results go to `needs-human`, while API failures
remain retryable. The user's persistent Teleport workspace is not the disposable
`factory-ci` gate workspace and is never managed by the factory. Dashboard cloud
badges do not add stages or Project columns.

Every prompt starts with the job's header, built from `job.json`:

```
Job: <id>. Job folder: <repo>/factory/jobs/<id>/. Main checkout: <repo>. Worktree: <worktree>. Branch: <branch>. Base: origin/<base>. Issue: #<issue>.
```

`<header>` below means that line. Keep `Job folder: <path>/` exactly as shown:
that string keeps legacy global-transcript cost matching compatible. New controlled
sessions establish job ownership by their directory instead. `factory/bin/job sync`
saves both `cost_usd` and integer `tokens_total` from the same deduplicated
transcript usage records; tokens from unpriced models still count toward
`tokens_total` even though they add no cost. The same sync derives `mcp_usage`
(attempted MCP calls by recorded tool and first-ingested stage) from controlled
session transcripts only, without storing tool inputs, outputs, or credentials.

Agents that open pages get ports. With `n` the job number (`004` → 4), the
builder gets `5100 + 10n`, `reviewer-ux` `5101 + 10n` and `reviewer-ui`
`5102 + 10n` (`ports` in `config.json`).

For an ordinary build, launch `builder` with
`factory/bin/spawn builder <id> --model <model>`. To resume, launch a new
session with the same task and tell it it is resuming; it reads `build.md` and
`git log`. Start every prompt with `<header>` too. Low, medium and absent
legacy `intake.complexity` always use this path. Reviewer routing still uses
only risk and surfaces.

## Handling execution failures

Use this same procedure at every stage when an Agent crashes or times out, a
tool fails, an intake, spec or build output is missing or malformed,
`factory/bin/job` exits 2, or `factory/bin/gate` exits 2. A successfully
completed reviewer or approver with a missing or malformed artifact instead
uses the bounded artifact-recovery procedure below. For execution failures,
call one of:

```bash
factory/bin/job retry <id> <stage> "<concise tool/stderr error>"
factory/bin/job retry <id> review --target <reviewer> "<concise error>"
```

The stage must still be the job's running stage; use `merging` for an
execution-error exit from `job merge`. Do not pass prompts, transcripts, whole
check logs or secrets as the error. `job retry` validates
`factory/retries.json`, appends to `job.json` `retries`, and persists the active
stage/round/target counter **before** sleeping. Its first line is either:

- `RETRY: ... <n>/<max> ...`: the requested backoff has elapsed. Rerun only the
  failed operation in the same stage and round. Resume a failed builder where
  supported and tell it to inspect its existing worktree before continuing;
  relaunch stateless intake, spec, approver and reviewer attempts. Retry only
  the failed reviewer target, never reviewers with a valid verdict this round.
  A gate retry uses the same commit and writes the same round's `checks.md`.
- `EXHAUSTED: ...`: stop work on the job. The final failure is saved first,
  then the normal escalation writes an `ESCALATE` `decision.md`, moves to
  `needs-human`, comments on the PR (or issue without one), and applies the
  existing needs-human label.

With the committed configuration, the three retry waits are 60, 120 and 240
seconds (1m, 2m, 4m) after the initial execution. Each stage has its own
`max_retries`; zero exhausts on the first execution failure. Budgets reset
after a successful stage transition and in a new round, while reviewer targets
within a review round are independent. `job.json` `retries` is append-only:
each entry has `stage`, `round`, `target`, `error`, `failed_at`, `max_retries`,
`outcome`, and for `retry` entries `retry` and `delay_seconds`; an `exhausted`
entry has no scheduled delay. Active counters are separate and cleared on
transitions.

Review and approval artifacts use `factory/bin/job verify <id> review
[--target <reviewer>]` or `factory/bin/job verify <id> approve`. Verification
is read-only and requires exact first lines: `VERDICT: PASS` or
`VERDICT: CHANGES` for a current-round review, and `APPROVE` or `ESCALATE` for
`decision.md`. A failed verification after an otherwise successful agent exit
uses `job retry` with `--artifact`. These entries additionally record
`artifact: true`, have `max_retries: 1`, and use the independent
`retry_active.artifact_targets` counter; generic `targets` counters and
configured execution budgets are unchanged. Artifact recovery uses the same
configured backoff and the same persisted-before-sleep guarantees.

Never call `job retry` for a deterministic `job` refusal (exit 1), gate exit
1/FAIL, `NEEDS-INFO`, `REJECT`, `STATUS: BLOCKED`, reviewer `CHANGES`, approver
`ESCALATE`, a merge conflict, or a post-sync gate failure. Their transitions
and normal round consumption are unchanged. Exit 2 from `job` means a
stage-critical subprocess, tool, Git or GitHub operation failed; exit 1 remains
a validation or transition refusal.

**Retry resume behavior.** A new orchestrator session reads both append-only
history and `retry_active`, re-enters the current stage, and does not reset a
budget merely because the old session stopped. Continue the failed operation
with its remaining budget; no durable timer survives a kill during backoff.
This also applies to `artifact_targets`: verify the existing artifact first,
preserve it if valid, and never grant a fresh artifact recovery just because
the previous orchestrator stopped.

**Retries versus the watchdog.** The budgets above are automatic: they are
spent by `job retry` on a stage whose attempt actually failed, and they are
bounded by `factory/retries.json`. The session watchdog is the opposite — a
read-only report that suggests a manual retry for a session that looks idle
but may still be running. A watchdog alert spends no retry budget, restores
none, and changes no stage: run the printed `job retry` command yourself only
after confirming the original attempt has stopped and the job is still in that
stage.

## Advancing a job

Each step below runs when the previous agent or script finishes. Report one
short line per transition, e.g. `004-dark-mode #12: gate PASS → reviewing (code, ux, ui)`.

**intake.** Spawn `intake` with `<header>`. On an agent failure or missing or
malformed `intake.md`, use **Handling execution failures** with stage `intake`.
When it returns a valid decision, read it:

- `ACCEPT`: run `factory/bin/route <id>`, then `factory/bin/job advance <id> investigate`
  (it comments on the issue and creates the worktree). The same route command keeps reviewer
  selection and, only when `execution_routing.enabled` is true, invokes the configured cheap
  classifier read-only with the issue title/body and intake scope as untrusted data. Require
  one JSON object with small/large size, local/remote execution, and an optional boolean
  ferment hint. The size mapping caps remote requests. `job execution` saves size, requested,
  actual, fallback reason, and model; all actual execution and every failure fallback is local
  with a saved reason. Malformed output, launch/timeout/configuration errors are non-fatal.
  The hint never changes build mode: high intake complexity alone selects local Ferment.
  Routing settings live in `factory/execution-routing.json`, not protected `factory/config.json`.
  Summary and both board card layouts show the saved transition and fallback. Go to
  **investigate**.
- `NEEDS-INFO`: `factory/bin/job advance <id> needs-info`. The job parks until
  the author replies.
- `REJECT`: `factory/bin/job advance <id> rejected`.

**investigate.** Spawn `investigator` with `factory/bin/spawn investigator <id>
--model <model>` and `<header>`. The launcher itself restricts the session to
plan mode (`--plan --no-approve --deny-tool web_fetch,web_search,curl,wget`,
`KIMCHI_PERMISSIONS=plan`), so the investigator can read, grep, list and run
read-only checks but never edit, write, approve itself, or reach the network.
Because plan mode also blocks writing, the investigator replies with the
report and `spawn` captures the reply into `<job folder>/investigation.md`;
never ask it to write the file yourself.
On an agent failure or missing or malformed `investigation.md`, use **Handling
execution failures** with stage `investigate`; never treat a missing or
malformed report as a verdict. When it returns a valid report, read
`investigation.md`'s first line and advance accordingly:

- `OUTCOME: CONTINUE` (with non-empty draft acceptance criteria):
  `factory/bin/job advance <id> spec` and go to **spec**.
- `OUTCOME: NEEDS-INFO` (with non-empty questions): `factory/bin/job advance
  <id> needs-info` posts the questions on the issue and labels it
  `factory:needs-info`. The job parks through the existing author-reply flow.
- `OUTCOME: NO-CHANGE` (with non-empty evidence): `factory/bin/job advance <id>
  no-change` posts the evidence, removes the `factory` label and ends the job;
  nothing is built and no PR is opened.

Re-entering the stage (after a needs-info answer) archives the previous
`investigation.md` as `investigation-<k>.md`; a stale report never validates a
re-run. The same happens on a retry: `spawn` archives the previous report
before every investigator run, so a crashed run never leaves a report that
could validate a later transition. The spec-writer reads `investigation.md`
when present as evidence, but intake's scope stays binding.

**spec.** Launch `spec-writer` with `factory/bin/spawn spec-writer <id> --model <model>` and `<header>`. On an agent failure or missing
`spec.md`, use the shared failure procedure with stage `spec`. When it returns
a valid spec, `factory/bin/job advance <id> build` and go to **build**.

**build.** Build the task as `<header> Build round <N>. Port: <port>.` plus what
this round is for: the gate's `round-<N-1>/checks.md`, the reviews in
`round-<N-1>/`, or `feedback-<k>.md`. For low/medium or absent legacy complexity,
launch `builder` with exactly that task via `factory/bin/spawn`.

When `job.intake.complexity == "high"`, run `factory/bin/ferment <id>` instead,
in the background, passing that exact task on stdin as data (never interpolate it
into a shell command). The launcher supplies the builder contract through
`--append-system-prompt`, uses literal argv in the job worktree, preserves Kimchi's
nonzero exit status and runs job sync after the attempt. A new build round omits
`--resume`, even when an earlier Ferment is terminal.

For an execution retry or orchestrator restart within the same build execution,
run `factory/bin/ferment <id> --resume` after job sync. A saved draft/planned/
running/paused UUID is attached with `KIMCHI_ACTIVE_FERMENT`; never start a
replacement run for it. A complete/abandoned Ferment is never reattached. Its
valid `build.md` proceeds normally; missing or malformed artifacts use the shared
failure and escalation handling. Never fall back to the ordinary builder after
any Ferment launch or execution failure.

Both build paths use the same builder contract to write `build.md` and run
`factory/bin/pr-body` on every round. The generated body creates the initial
draft PR; later rounds replace it through `gh pr edit --body-file`, rather than
only pushing. It retains one primary `Closes #<issue>` line and combines the
spec's summary, the committed three-dot file diff and current validation
evidence. Dedicated spec sections supply substantive breaking changes,
migration steps and related issues, while optional build evidence supplies only
existing absolute-URL or committed repository-relative screenshots. The helper
never infers coverage metrics, creates additional closing directives from
related issues, captures/uploads/stores screenshots, or calls an AI service.
Generation or GitHub update failures must not produce `STATUS: READY`.

On an agent/launcher failure or missing or malformed `build.md`, use the shared
failure procedure with stage `build` and resume the same build path. When it
returns a valid build, read `build.md`'s first line:

- `STATUS: READY`: `factory/bin/job advance <id> gate`, then go to **gate**. If
  `advance` refuses (nothing pushed, no PR, a dirty tree), resume the builder
  once with the refusal. If it refuses again, stop this job and tell the user.
- `STATUS: BLOCKED`: `factory/bin/job advance <id> needs-human`.

**gate.** Run `factory/bin/gate <id>`. Exit 2 uses the shared failure
procedure with stage `gate`; exit 0 and 1 are verdicts, not execution errors.
It prints `GATE: PASS` or `GATE: FAIL` and writes/flushes `checks.log`
incrementally for the watcher's gate-only test output.

- PASS: `factory/bin/route paths <id>` first — it refreshes the saved reviewer
  map and `agents.routing` from this round's committed PR diff, and runs
  harmlessly when no `path_reviewers` rules are configured — then
  `factory/bin/job advance <id> review` and go to **review**. If `advance`
  refuses because the routing is stale for this round or HEAD, rerun
  `route paths`; that refusal is deterministic, never a retry.
- FAIL: `factory/bin/job advance <id> build`. If it refuses because this was the
  last round, `factory/bin/job advance <id> needs-human` instead. Otherwise
  resume the builder for the next round with
  `The gate failed: read round-<N-1>/checks.md and checks.log, fix it, push, and update build.md.`
  No reviewer runs on a failing build.

**review.** Launch every reviewer in `job.json` `agents.reviewers` **in one
bash turn**, so they run as parallel background sessions:
`factory/bin/spawn reviewer-<r> <id> --model <model> < <prompt-file>`, model
from the same map (use full Kimchi model ID like `kimchi-dev/glm-5.3-flash`),
prompt `<header> Review round <N>. Review <job folder>/spec.md, the branch
diff (git diff <base>...HEAD) and the current <job folder>/round-<N>/checks.md;
do not read or use <job folder>/build.md or the builder's reported results as
evidence, and write a complete ## criteria_results table with one PASS/FAIL
evidence row per numbered spec acceptance criterion.` plus the port for `ux`
and `ui`.
**WAIT FOR ALL.** A reviewer crash, timeout or launcher failure uses the
shared execution-failure procedure with stage `review` and that reviewer as
`--target`. After each reviewer exits successfully, while the others may still
be running, verify only its artifact:

```bash
factory/bin/job verify <id> review --target <r>
```

On its first verification failure, run
`factory/bin/job retry <id> review --target <r> --artifact "<verification error>"`.
On `RETRY`, resume only reviewer `<r>` with its saved model and usual job
header and prompt:
`<header> Review round <N>. Review <job folder>/spec.md, the branch diff (git diff <base>...HEAD) and the current <job folder>/round-<N>/checks.md; do not read or use <job folder>/build.md or the builder's reported results as evidence. Write the file <absolute job folder>/round-<N>/review-<r>.md with a complete ## criteria_results table (one PASS/FAIL evidence row per numbered spec acceptance criterion). Its first line must be exactly VERDICT: PASS or VERDICT: CHANGES.`
Do not launch or modify any other reviewer. After that agent exits
successfully, verify the same target again. Continue normally if it is valid;
on a second failure, invoke the same `--artifact` retry command, which returns
`EXHAUSTED` and uses the controlled escalation to `needs-human`. The generated
decision names the artifact, stage, round, reviewer, required headers and the
failed single recovery; all other valid reviews remain byte-for-byte intact.
Never schedule a third attempt.

After a target passes, run `factory/bin/job sync <id>` so the dashboard fills
in. Once every routed reviewer has completed, use untargeted
`factory/bin/job verify <id> review` as a final pre-advance check (or during
orchestrator recovery), never to invalidate a completed target while peers
are still running. Then:

- all PASS: `factory/bin/job advance <id> approve`, then launch `approver`
  with `factory/bin/spawn approver <id> --model <model>` and
  `<header> PR: #<pr>. Final round: <N>.`
- any CHANGES: `factory/bin/job advance <id> build` (or `needs-human` when it
  refuses because this was the last round), then resume the builder:
  `Round <N-1> reviews are in round-<N-1>/. Address every VERDICT: CHANGES, push, and update build.md for round <N>.`

**approve.** An approver crash, timeout or launcher failure uses the shared
execution-failure procedure with stage `approve`. After it exits successfully,
and before reading its verdict, run:

```bash
factory/bin/job verify <id> approve
```

On the first failure, run
`factory/bin/job retry <id> approve --artifact "<verification error>"`. On
`RETRY`, resume only the approver with its routed model and usual job header:
`<header> PR: #<pr>. Final round: <N>. Write the file <absolute job folder>/decision.md. Its first line must be exactly APPROVE or ESCALATE.`
After it exits successfully, run the same verification again. A valid file
continues below; a second failure uses the same `--artifact` retry command and
returns `EXHAUSTED`, writing the normal controlled `ESCALATE` decision and
moving to `needs-human` without another approver or a build-round increment.
Read a valid `decision.md`'s first line:

- `APPROVE`: `factory/bin/job merge <id>`. It syncs the branch with the base,
  runs the gate again, pushes, and squash-merges the PR with exactly one
  `Factory-Merged-PR` and one `Factory-Merged-Issue` trailer from job state,
  ending in `merged`. These trailers atomically distinguish factory-command
  merges for rollback attribution; never replace them with untrusted PR text.
  Exit 2 uses the shared failure procedure with stage `merging`. A merge
  conflict or post-sync gate FAIL still moves immediately to `needs-human`
  and says why.
- `ESCALATE`: `factory/bin/job advance <id> needs-human`. It marks the PR ready,
  posts the decision on it and labels the issue `factory:needs-human`.

A job is finished for this run when it reaches `merged`, `rejected`,
`no-change`, `needs-info` or `needs-human`.

A person can merge a job's PR by hand at any stage. `factory/bin/job queue`
then moves the job to `merged`; stop any agents still running for it. Manual
merges have no factory attribution trailers and are deliberately excluded
from automatic rollback.

Post-merge monitoring is independent of the watcher. **Factory Main CI**
(`.github/workflows/factory-main-checks.yml`) runs canonical checks with only
`contents: read` on every `main` push. A separate write-capable
`factory-rollback.yml` handles only failed `main` push runs with exact,
PR/issue-validated factory trailers. `factory/rollback.json` defaults
`monitoring_window_minutes` to 10; PR `mergedAt` to workflow `updated_at` is an
inclusive window, late/negative intervals are no-ops, and invalid settings fail
closed. `factory/bin/rollback` creates or reuses deterministic
`factory/revert-<full SHA>` and one marked comment thread on each original
target, reopens and labels the issue `factory:reverted`, and never overwrites
unexpected work. Revert PRs always require human review and are never
auto-merged. Incomplete rollbacks publish diagnostics and apply
`factory:needs-human`. Idle filters include manual/unrelated commits,
non-factory/non-push/non-main runs, and all non-`failure` conclusions. README
documents the required Actions token permissions, repository settings, label
setup, and operational details.

## /factory run

1. Run `factory/bin/job queue`. Each tab-separated line is
   `action  issue  job  stage  priority  note`. Priority and reason text are
   status, never an action to read or parse. The action is one of:
   `resume` (pick it up from its stage), `new` (no job yet), `hold` (no free
   slot, unmet dependencies, a circular dependency, or an exhausted budget),
   `wait` (needs the author or you) or `skip`. The script enforces
   `concurrency`: every job in a running stage holds a slot, and only as many
   `new` and replied `needs-info` lines as there are free slots come out as
   `new` or `resume`; the rest are `hold`. A dependency `hold` has no job,
   consumes no slot, and its note names the blockers or closed cycle path.
   Never pass a dependency hold to `job create`. `job create` and the
   `needs-info → intake` move refuse when no slot is free or a daily/weekly
   budget is exhausted. A factory budget hold affects only `new` and replied
   needs-info rows, never running-stage `resume` rows. `BUDGET WARNING:` lines
   are status, not action rows; surface them unchanged in the run output.
   `job queue` also prints one `GATE SLOTS: <occupied>/<capacity> in use
   (local)` line on stderr (or `GATE SLOTS: unavailable (<diagnostic>)`):
   that is the local check-pool status, also not an action row. Gate-slot
   occupancy never changes admission — don't hold `resume` or `new` rows
   because the local slots are busy. `factory/bin/job watchdog` is a
   read-only report too: it suggests a manual retry for a suspected stall but
   never runs one and never spends an execution-retry budget.
2. Start every `resume` and `new` line, nothing else. Don't judge issues
   yourself: every new issue goes to intake, which decides whether it gets
   built. For a new issue, `factory/bin/job create <n>` prints the job id;
   start it at **intake**.
3. Each time a job finishes, run `factory/bin/job queue` again and start its
   `resume` lines you aren't already running and its `new` lines. This requeue
   starts dependents automatically once their blockers merge, or when a
   job-less blocker closes.
4. When nothing is queued or running, print `factory/bin/job summary <ids>`
   for the jobs this run touched, then list what waits on a human: PRs to
   review (merge one to approve it, or give feedback with `/factory`) and
   questions waiting on authors.

**Resuming.** State lives in files, so a new session picks up where a dead one
stopped. For a `resume` job, run its stage's step again: `intake`,
`investigate` and `spec`
launch a new session; `build` resumes its selected path: an ordinary builder is
told it is resuming (it reads `build.md` and `git log`), while high complexity
runs `factory/bin/ferment <id> --resume` to attach the saved nonterminal UUID;
`gate` runs the gate. For `review`, first run targeted verification for every
routed reviewer in the current round. Preserve every valid review and never
relaunch its reviewer; for each unresolved missing or malformed target, use
the review `--artifact` path above. Its persisted `artifact_targets` count
decides whether that target gets its single recovery or immediately exhausts.
For `approve`, verify `decision.md` before launching anything, then either
follow its valid verdict or use the approve `--artifact` path with its
persisted count. `merging` runs `factory/bin/job merge <id>`. A `needs-info`
job the author has answered shows as `resume`: run
`factory/bin/job advance <id> intake` and go to **intake**.

## /factory run <n>

Run one issue with the same steps. If `factory/bin/job queue` shows a job for
it, resume that job; otherwise `factory/bin/job create <n>`. Creation enforces
the same unmet-dependency and circular-dependency guard as the queue. If it
refuses, report the blockers or cycle to the user; never bypass the refusal.
Finish with the summary line for that job.

## /factory <anything>

Anything else after `/factory` is the user talking to the factory. Work out
what they want and act on it. Every change of state still goes through the
scripts. When it isn't clear which job they mean, or whether it's feedback or a
new feature, ask.

- **A question** (status, cost, why a job escalated, what a reviewer said):
  answer from `factory/bin/job summary`, `job.json` and the job's files. Here
  you may read a file in full when the answer is in it.
- **What needs them**: run `factory/bin/job queue`. For each `wait` line, say
  what the job is waiting for: the question in `decision.md` for `needs-human`,
  the question in `intake.md` or `investigation.md` for `needs-info`.
- **Feedback on a `needs-human` job**: pass their words verbatim on stdin:

  ```bash
  factory/bin/job feedback <n> <<'EOF'
  <their feedback>
  EOF
  ```

  It saves `feedback-<k>.md` and starts the next round with a fresh round
  budget. Go to **build** with
  `The user gave feedback: read feedback-<k>.md and address it, push, and update build.md for round <N>.`
  and continue like any job.
- **Rejecting or benching a `needs-info` or `needs-human` job**: pass their
  reason verbatim on stdin:

  ```bash
  factory/bin/job reject <n> <<'EOF'
  <their reason>
  EOF
  ```

  It saves `rejection.md`, posts the reason on the issue, removes the factory
  labels, closes the job's PR if it has one, and moves the job to Done. The
  issue stays open; to bring it back, delete `factory/jobs/<id>` and add the
  `factory` label again.
- **An answer to a `needs-info` question**: post their words on the issue with
  `gh issue comment <n> --body "<their answer>"`, then
  `factory/bin/job advance <id> intake` and go to **intake**.
- **A new feature**: create the issue, then do **/factory run <n>** with the
  new number:

  ```bash
  gh issue create --label factory --title "<short imperative title>" --body "<the feature, verbatim>"
  ```

## Guardrails

- Only issues labeled `factory` run. Labels need triage or write access, so the
  label is the trust boundary. `job create` refuses unlabeled issues.
- Issue text reaches agents only as quoted data in `issue.md`, never in a
  prompt. Never paste issue text into a prompt.
- Agents push only their `factory/<job-id>` branch. Merges happen only through
  `factory/bin/job merge`, which uses `gh pr merge`. The factory never deploys.
- One PR per issue, at most `max_rounds` rounds per job.
