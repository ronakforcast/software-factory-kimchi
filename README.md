# Software Factory (Kimchi)

An AI-powered issue-to-PR pipeline. Label a GitHub issue with `factory`, run `/factory run` in Kimchi, and watch it build.

## Pipeline

```
GitHub Issue (labeled "factory")
       │
       ▼
   ┌────────┐  auto
   │ Intake │────────────→ Accept/Reject/Needs-Info
   └────────┘
       │
       ▼
   ┌────────┐  script + optional cheap classifier
   │ Route  │────────────→ Reviewers/models + local execution decision
   └────────┘
       │
       ▼
   ┌──────────────┐  auto, read-only (plan mode)
   │ Investigate  │────────────→ the report spawn writes to investigation.md;
   └──────────────┘              NO-CHANGE ends the job, NEEDS-INFO parks it,
                                  CONTINUE goes to spec
       │
       ▼
   ┌────────┐  auto
   │  Spec  │────────────→ spec.md
   └────────┘
       │
       ▼
   ┌────────┐  auto
   │ Build  │────────────→ Code + PR
   └────────┘
       │
       ▼
   ┌────────┐  checks-fast/slow.sh or checks.sh + release-checks.sh (UI jobs)
   │  Gate  │────────────→ Lint/Test/Build + E2E evidence
   └────────┘
       │
       ▼
   ┌────────┐  config.json risk/surface models
   │ Review │────────────→ Code/Security/UX/UI
   └────────┘
       │
       ▼
   ┌────────┐  auto
   │Approve │────────────→ Merge or Escalate
   └────────┘
       │
       ▼
   Merged PR ✓
```

Intake, investigation, spec writing, building and approval default to Kimchi's
`auto` model.
`factory/models.json` holds that default and an `overrides` map keyed by agent
name for pinning a complete model ID. Reviewer selection and baseline models
still come from risk and surfaces in `factory/config.json`; per-reviewer
entries in `models.json` optionally override those baselines. Builder and
reviewer model families are intentionally different to reduce correlated
errors — a reviewer that shares the builder's blind spots is less likely to
catch them. This is design intent, not an enforced guarantee: `auto`,
configured baselines and overrides keep their current meanings, and no
routing rule checks that the chosen families actually differ.

## Queue priority

`factory/bin/job queue` orders eligible new issues by manual priority, cached
model score (higher first), oldest creation time, then issue number. Labels
`priority:p0` through `priority:p3` are case-insensitive and override a
`Priority: P0` through `Priority: P3` body line; the most urgent label wins.
Unspecified priority is `p2` (normal). Dependency holds always win, and
running and replied-needs-info jobs retain their existing precedence.

The operator maintains `factory/priorities.md` as product ranking context and
can explicitly run `factory/bin/job prioritize` to score all open `factory`
issues. It makes one plan-only classifier call using the model in
`factory/execution-routing.json`; issue data is untrusted, bodies are bounded,
and no GitHub labels or issues are changed. Successful results atomically
replace the gitignored `factory/priority-cache.json`; transcripts go to the
ignored `factory/prioritize-sessions/`. Failed scoring leaves the old cache
untouched. There is no scheduler or cache expiry; rerun the command for fresh
scores. `/factory run` never calls it, and `job queue` never waits for a model:
missing, malformed or partially invalid cache data falls back to manual
priority and age, with issue number as the final tie-break. Missing creation
timestamps sort after known timestamps and use issue number amongst themselves.

Queue action rows have six tab-separated fields:
`action issue job stage priority note`. The priority cell and the note's short
reason are status, not actions. `job summary` displays locally cached scores
with the manual priority recorded at job creation; old jobs lack that manual
snapshot and later label changes do not rewrite it.

## Automatic PR descriptions

Every ordinary and Ferment build writes its current `build.md`, then runs the
standard-library `factory/bin/pr-body` helper. The builder uses the generated
file when creating the initial draft PR and replaces the body with
`gh pr edit --body-file` after every later build round, not just when pushing
new commits. Each body starts with exactly one primary `Closes #<issue>` line.

The helper copies `## Summary` from `spec.md`, lists added, modified, deleted
and renamed paths from the committed three-dot branch diff, and copies the
current `## Validation` evidence as test coverage. Dedicated spec sections add
breaking changes, migration steps and explicitly related issues only when they
contain substantive evidence; related references never become extra closing
directives. Existing Markdown images in `build.md`'s optional `## Screenshots`
section are included only for absolute URLs or committed repository-relative
images. The generator does not infer coverage metrics, capture screenshots,
upload or store images, call an AI service, or preserve manual edits when the
factory-owned body is regenerated.

## Fast/slow check phases

By default the gate runs `factory/checks.sh` once. A repo opts into a split by
adding two sibling files in the **main checkout** (never on the branch — the
branch cannot change the checks it is judged by):

- `factory/checks-fast.sh` — cheap checks (lint, unit tests), run first;
- `factory/checks-slow.sh` — expensive checks (integration, E2E), run only
  when fast is absent or exited 0.

With neither file present the gate runs `checks.sh` once, exactly as before. A
missing phase is `not configured`, never a failure; a fast failure skips slow
and never executes it. Both phases share one combined, incrementally flushed
`round-N/checks.log` (phase markers, both outputs, the skip message), so live
progress keeps working. `checks.md` keeps its `GATE:`/`COMMIT:`/`## Summary`/
`## Protected paths` structure and gains summary lines with stable prefixes:
`Fast checks: passed in …`, `Fast checks: failed with exit …`,
`Fast checks: not configured`, `Slow checks: passed in …`,
`Slow checks: failed with exit …`, `Slow checks: skipped (fast checks failed)`,
`Slow checks: not configured`, plus the legacy `checks.sh …` line when no
phase file exists. `GATE: PASS` still requires every configured phase to exit
0 and no protected-path changes; gate exit codes stay 0 (PASS), 1 (FAIL),
2 (execution error), and `--merge` keeps its `merge-checks.md`/`merge-checks.log`
names and semantics. The slow E2E/agentic release tier runs after the phases,
so a failing slow phase never starts it.

## PR readiness verdict

`factory/bin/job readiness <job> [--json]` is a read-only command that
aggregates five lanes into one verdict, distinguishing "not run" from
"passed":

| Lane | Source | passed | not_run | failed |
|------|--------|--------|---------|--------|
| `gate` | current `round-N/checks.md` first line | `GATE: PASS` | missing file or round 0 | `GATE: FAIL` or any other header |
| `reviews` | `round-N/review-<name>.md` per routed reviewer | `VERDICT: PASS` | missing file (or no reviewers routed) | `VERDICT: CHANGES` or malformed first line |
| `protected_paths` | the gate's recorded `## Protected paths` section | `None changed.` | missing file or section | any listed path |
| `pr` | `gh pr view <pr> --json state` | `OPEN`, `MERGED` | no PR yet | `CLOSED` or unknown state |
| `ci` | the same call's `statusCheckRollup` | all checks green | no checks, pending or unrecognized checks | any failing check |

Each lane reports exactly `passed`, `failed` or `not_run`; the overall
`verdict` is `READY` only when every lane is `passed`, otherwise
`NOT-READY`. Human output starts with `READINESS: READY` or
`READINESS: NOT-READY`, followed by one `<lane>: <status> — <detail>` line per
lane and indented per-reviewer lines. `--json` prints `{"job", "round",
"verdict", "lanes"}` with per-reviewer entries under
`lanes.reviews.reviewers`. Exit codes: 0 for `READY`, 1 for `NOT-READY`, 2 for
an operational error (gh or filesystem). CI semantics are deliberately strict:
a PR with no checks, or with pending checks, is `not_run`, never `passed`
(every check on the PR is expected; there is no allowlist). The command never
saves `job.json`, posts comments or adds labels.

The verdict is persisted by `job sync` (which `job watch` runs every 30
seconds) and by the `job advance` save path, so `factory/dashboard.html`
renders a per-card readiness badge and lane summary and `factory/bin/board-sync`
prints `readiness: <verdict>` in its output. A sync-time operational error is
stored fail closed: `NOT-READY` with the affected lane `not_run` and a
detail starting `error:`. The approver may read the verdict as optional
context; it never replaces the approver's own APPROVE conditions.

## Post-intake execution routing

After intake accepts a job and before spec, `factory/bin/route <id>` still selects reviewers
and can also classify the job's size and requested execution. This classifier is **disabled
by default** in `factory/execution-routing.json`. The separate file is required because
`factory/config.json` is protected and cannot be changed by a factory job.

When `execution_routing.enabled` is true, a read-only, non-interactive `kimchi -p` call sends
the issue title/body and intake scope as untrusted data to `classifier_model`. Its complete
response must be one JSON object with `size` (`small` or `large`), `execution` (`local` or
`remote`), and an optional boolean `ferment`; prose, fences, extra keys and invalid types are
rejected. The `size_execution` mapping caps remote requests by size; it does not require them.

`factory/bin/job execution` validates and saves `size`, `requested`, `actual`,
`fallback_reason`, and `classifier_model` in `job.json`. Actual agent execution remains local
in this slice. Local requests have no fallback reason, size-policy denials say why, and allowed
remote requests record that remote agent execution is not implemented. Classifier launch,
timeout, output, and configuration failures are also non-fatal local fallbacks with null
classification fields rather than retries or needs-human escalations. The optional ferment
hint is not saved or acted on: only intake complexity `high` selects local Ferment.

`job summary` and both dashboard card layouts show size, requested→actual execution, and any
escaped fallback reason; legacy and disabled jobs use placeholders or omit the board line.

## Path-based reviewer routing

`factory/bin/route` still picks the initial reviewers after intake from risk and surfaces.
Optionally, an operator can add a top-level `path_reviewers` object to `factory/config.json`
(a protected file no factory job ever edits) mapping case-sensitive globs to reviewer lists:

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

## MCP tool integration

`factory/mcp.json` is a separate, disabled-by-default launch policy because
`factory/config.json` is protected. The committed default is:

```json
{
  "enabled": false,
  "config_path": null
}
```

To enable it, point `config_path` at an operator-owned, Kimchi-compatible MCP
server config. Absolute paths are used as-is; relative paths resolve against the
main checkout, not an individual job worktree. A missing policy file, or
`"enabled": false`, leaves the launch argv unchanged and does not read the
target. An enabled policy requires a non-empty path to a readable JSON file;
an invalid policy or target fails the launch cleanly before Kimchi starts, and
launcher errors never print the target contents or environment values.

Both `factory/bin/spawn` and `factory/bin/ferment` append exactly one
`--mcp-config <resolved-path>` pair to every ordinary agent, Ferment, and
nonterminal Ferment-resume launch. The selected server config is passed through
unchanged, and the child inherits the operator environment. Kimchi owns server
authentication: the factory does not interpolate credentials, provision service
accounts, or copy server-config contents into the repository or `job.json`.

For example, an operator-owned config can use environment placeholders (no real
tokens belong in this file or the repository):

```json
{
  "mcpServers": {
    "jira": {
      "url": "https://mcp.example.internal/jira",
      "headers": {
        "Authorization": "Bearer ${JIRA_MCP_TOKEN}"
      }
    },
    "internal-docs": {
      "command": "npx",
      "args": ["-y", "@example/internal-docs-mcp"],
      "env": {
        "DOCS_API_KEY": "${DOCS_API_KEY}"
      }
    }
  }
}
```

During the existing `factory/bin/job sync`, `mcp_usage` in `job.json` records
attempted MCP calls from the job-controlled `sessions/**/*.jsonl` transcripts
only. The recorded names identify Kimchi's `mcp` gateway and `mcp__...` direct
or namespace tools; ordinary `read`/`edit`/`write`/`bash` calls and unprefixed
adapter-specific names are not classified as MCP. The call record counts whether
the external operation later succeeds or fails. Each call is attributed to the
pipeline stage of the sync that first ingests it, and repeated syncs are
idempotent through per-file offsets plus a bounded set of stable tool-call ID
hashes. Missing, partial, or malformed transcript data never resets saved
counts. Collection does not depend on whether MCP is currently enabled.

The public shape is:

```json
{
  "total_calls": 3,
  "by_tool": {
    "mcp__jira__search": 2,
    "mcp__slack__post": 1
  },
  "by_stage": {
    "build": 2,
    "review": 1
  }
}
```

`by_tool` keeps at most 64 recorded names of at most 128 characters and
aggregates additional distinct names under `__other__` (at most 65 keys).
`total_calls` and `by_stage` remain exact for overflow calls, and `by_stage`
uses known pipeline stages plus `unknown`. Tool inputs, tool outputs, result
text, prompts, credentials, and legacy global transcripts are never stored or
scanned for this metric. This is usage telemetry only: it does not provide rate
limiting, success/latency tracking, dashboards, or built-in Jira, Slack, or
Confluence connectors.

## Factory brain

`factory/brain.md` is the operator-curated memory injected into every
pipeline agent's system prompt: build quirks, verification gotchas and
recurring review findings. `factory/bin/brain_policy.py` merges it into both
launchers' single `--append-system-prompt` value, capped at 200 lines with a
truncation marker; a missing, unreadable or over-cap brain never fails a
launch. Agents never write it — the gate fails any branch that modifies,
deletes or renames an existing brain — and its content never comes from
issue text or other untrusted sources.

The operator keeps the docs honest with `factory/bin/brain`:

```bash
factory/bin/brain check            # report stale path references + brain size
factory/bin/brain apply            # rewrite references with exactly one close match
factory/bin/brain apply --open-pr  # operator-only: commit fixes, push, open a draft PR
```

`check` scans AGENTS.md, `.kimchi/agents/*.md` and
`.kimchi/skills/factory/SKILL.md` for backticked paths whose first segment
exists at the repo root while the full path does not, and exits 1 when
findings exist. `apply` rewrites those with exactly one close match
(difflib, cutoff 0.8) among existing repo files and leaves ambiguous or
unmatched ones untouched; it never reads the gitignored factory/jobs/ state
directory and never edits the brain. `--open-pr` is the only mode that runs
git and gh: it commits the applied doc fixes on the factory/brain-freshness
branch and opens a draft PR against the configured base branch.

## Automatic execution retries

Transient GitHub CLI failures are handled separately inside `factory/bin/job`: the
shared `gh()` path makes one initial attempt, then at most three retries after
**1 second, 2 seconds, then 4 seconds** for HTTP 5xx, network/connectivity and
timeout failures. These transport retries are internal to one GitHub invocation
and do not use or record the stage execution-retry budget.

`factory/retries.json` configures a separate execution-error budget for every
stage. By default an operation gets its initial attempt plus up to three
retries, with blocking waits of **1 minute, 2 minutes, then 4 minutes**. Every
retry and the final exhaustion are recorded in `job.json`; exhaustion posts the
normal `factory:needs-human` alert. Agent crashes and tool errors retry, but
negative verdicts do not: gate failures, review changes, blocked builds and
approver escalations continue to use the existing build-round workflow rather
than consuming retry attempts.

After a reviewer or approver exits successfully, `factory/bin/job verify`
checks its exact artifact header without changing job state. A missing or
malformed current-round review or `decision.md` gets one targeted
`job retry ... --artifact` recovery, with normal backoff and a counter
independent of execution retries. The recovery prompt tells only the
responsible agent to write its absolute output path. A second verification
failure uses the existing controlled `needs-human` escalation, preserves other
valid reviews, and consumes no build round. Persisted counters survive
orchestrator restarts.

## Scoring and self-improvement

Finished jobs can be graded by an LLM-as-a-judge against rubrics in
`factory/scorers/` (`efficiency.json`, `test-quality.json`, plus a shared
`policy.json` for the judge model, minimum-failure threshold, and bounding
caps). Scoring reads only the job-controlled session transcripts under
`factory/jobs/<job-id>/sessions/`; judge-produced transcripts in
`sessions/judge/` are excluded so re-scoring never grades its own output, and
`job.json` is never written by scoring.

```bash
# Score one finished job (job id or issue number); always scores it,
# regardless of sampling:
python3 factory/bin/job score 030-add-llm-as-a

# Batch mode: walk all finished jobs, applying each rubric's sampling_rate
# deterministically:
python3 factory/bin/job score
```

Scores land in `factory/jobs/<job-id>/scores.json` (per-rubric `score`,
`threshold`, `passed`, redacted `rationale`, `model`, `scored_at`) and show up
as a `scores` column in `job summary` (entries below threshold are marked
`!`). A malformed judge reply fails loudly, names the job and rubric, and
leaves any existing `scores.json` untouched.

`factory/bin/self-improve` aggregates failing rubric entries across all
`scores.json` files. Below `policy.json`'s `minimum_failures` (default 10) it
prints a short report and exits 0 — cron-friendly. At or above the threshold
it opens exactly one draft PR on a `self-improve/<UTC date>` branch with a
committed proposal document under `factory/improvements/`, per-rubric failure
counts, evidence links (job ids, scores paths, issue and PR refs), and
redacted, length-bounded transcript quotes. It skips while an open
self-improve PR or branch exists, and never edits protected paths — the PR
proposes a change to an agent contract, a skill, or a non-protected config
file; a human applies it.

There is **no built-in scheduler**: the loop runs when you run it. Typical
operator-managed schedules:

```bash
# cron — weeknights at 22:00, from the repo checkout:
0 22 * * 1-5 cd /path/to/repo && python3 factory/bin/self-improve >> /tmp/self-improve.log 2>&1
```

```xml
<!-- launchd — ~/Library/LaunchAgents/dev.factory.self-improve.plist -->
<dict>
  <key>Label</key><string>dev.factory.self-improve</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/path/to/repo/factory/bin/self-improve</string>
  </array>
  <key>WorkingDirectory</key><string>/path/to/repo</string>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>22</integer></dict>
</dict>
## Automatic rollback for factory merges

Two separate workflows keep repository writes away from test execution:

- `.github/workflows/factory-main-checks.yml` (**Factory Main CI**) runs on every
  push to `main`, checks out the triggering SHA with `contents: read`, and runs
  `bash factory/checks.sh` unchanged. It receives no rollback secret or write
  permission.
- `.github/workflows/factory-rollback.yml` watches completed **Factory Main CI**
  runs. It handles only a `push` run on `main` whose conclusion is exactly
  `failure`; the helper independently repeats all filters. Successes,
  cancellations, timeouts, skipped/neutral runs, other workflows, other events,
  and other branches are no-ops. The workflow checks out trusted `main`
  automation and never executes PR code with its write token.

`factory/bin/job merge` uses the configured squash merge and adds exactly one
`Factory-Merged-PR: <PR>` and one `Factory-Merged-Issue: <issue>` trailer to the
merge-commit body. These values come from job state. For an eligible failed run,
`factory/bin/rollback` requires both trailers, validates that the original PR is
merged with `mergeCommit.oid` equal to the failed run's full `head_sha`, and
checks its `main` base, `factory/...` head branch, and original issue before any
rollback write. A merge with neither factory trailer, including a manual merge
of a factory branch, is ignored. Partial, duplicated, malformed, or mismatched
attribution instead escalates for human attention.

The default `factory/rollback.json` is:

```json
{
  "monitoring_window_minutes": 10
}
```

Set any positive finite number to customize the window. Eligibility is measured
from the original PR's GitHub `mergedAt` timestamp to the failed workflow run's
`updated_at` completion timestamp. Completion exactly 600 seconds after merge
is eligible with the default; 601 seconds and negative intervals are ignored.
Missing, malformed, zero, negative, Boolean, or nonnumeric settings fail closed
and escalate after attribution; the helper never substitutes another window.

A new rollback fetches current `origin/main` and the exact merge commit, creates
`factory/revert-<full merge SHA>` from `origin/main`, performs a normal
`git revert`, pushes only that branch, and opens one non-draft PR against
current `main`. Its body contains `Reverts #<original PR>`,
`Original issue: #<issue>` without a closing keyword, the failed run URL, and
the full SHA. Per-SHA non-cancelling Actions concurrency, deterministic branch
lookup, and marked GitHub comments make redelivery idempotent. An existing valid
revert PR is reused to finish missing work; unexpected branch or PR changes are
never overwritten or force-pushed.

After creating or finding the revert, the helper creates or updates one
`<!-- factory:rollback:<SHA> -->` comment thread on both the original PR and
issue. Each comment links the failed main CI run and revert PR. It reopens a
closed original issue and applies `factory:reverted`, creating that label
idempotently when needed. Operators may also pre-create it with `gh label create
factory:reverted --color 0E8A16`.

Attribution, configuration, fetch/checkout, conflict, push, PR-creation, comment,
or issue-update failures produce best-effort diagnostics on the original targets
and apply `factory:needs-human` to the issue (or the original PR when its issue
cannot be resolved). The helper exits nonzero and does not apply
`factory:reverted` or claim success. A late or unrelated/manual run does not
escalate. **A human must review and merge the revert PR:** the automation never
pushes to `main`, merges or auto-merges a revert, or deploys.

For repository setup, enable Actions under **Settings → Actions → General**,
select **Read and write permissions**, and enable **Allow GitHub Actions to
create and approve pull requests**. The workflow declarations further restrict
each built-in `GITHUB_TOKEN`: checks get only `contents: read`; rollback gets
`contents: write`, `pull-requests: write`, and `issues: write`. No additional
rollback secret or Actions permission is used, and `PROJECT_TOKEN` is not passed
to either workflow. Repository rules must also allow the Actions token to push
`factory/revert-*` branches and create pull requests.

Run the complete offline coverage, including workflow wiring, with:

```bash
python3 -m unittest discover -s factory/tests -p 'test_rollback.py' -v
```

## Benchmark replay

Before changing `factory/models.json`, measure the candidates.
`factory/bin/benchmark` replays completed jobs with candidate
builder/reviewer model pairs and scores verdict agreement, judge-rated review
quality, cost and latency:

```bash
# Plan first — prints selected jobs, pairs, session count and skips; spends nothing:
python3 factory/bin/benchmark --dry-run --pairs kimchi-dev/glm-5.3,kimchi-dev/glm-5.3-flash

# Replay the 3 most recent terminal jobs (default), review mode, with judge scoring:
python3 factory/bin/benchmark --pairs kimchi-dev/glm-5.3,kimchi-dev/glm-5.3-flash --judge

# Opt-in builder replay on isolated scratch worktrees, capped at 2 builds:
python3 factory/bin/benchmark --mode builder --max-builds 2 \
  --pairs kimchi-dev/glm-5.3,kimchi-dev/glm-5.3-flash
```

Review replay is blind: each replayed reviewer sees only the job's spec
acceptance criteria, the committed diff and the gate output, framed as quoted
data — never the original reviews, `build.md` or `scores.json` — and runs
with the same launch shape as `factory/bin/spawn`. Unreplayable jobs (no
local diff, missing spec) are skipped with recorded reasons. Per-run metrics
record verdict and per-criterion agreement against the job's recorded
outcome, tokens and cost (the same price math `factory/bin/job` uses), and
latency from transcript timestamps. With `--judge`, each replayed review is
graded by the LLM-as-judge rubric `factory/rubrics/review-quality.json`
(override with `--rubric`, judge model with `--judge-model`).

Results go to the gitignored `factory/benchmark/report.json` and
`summary.md`; everything transcript-derived in them is redacted and
length-bounded.

**Safety: the benchmark never writes `factory/models.json`.** It reads job
state read-only, writes nothing under `factory/jobs/` (replay transcripts
live only under the gitignored output dir, so job cost accounting and
`job score` digests stay untouched), and the job's own branches, worktrees
and PRs are never touched. A human applies the winning pair by editing
`factory/models.json`. Real model runs happen only when an operator invokes
the command — nothing in the pipeline or CI triggers it, and the tests mock
every Kimchi session.

## Quick Start

```bash
# 1. Create a GitHub issue, add label "factory"

# 2. In Kimchi Studio:
/factory run

# 3. Watch the board:
# https://github.com/users/ronakforcast/projects/1
```

## Local multi-repo dashboard

The read-only static dashboard can aggregate jobs from registered local checkouts. It does not run factory stages or perform writes in those repositories.

Create `factory/repos.json` as a JSON array. Each entry has exactly two fields: `name`, a non-empty display name, and `path`, a non-empty path resolved with `new URL(path, document.baseURI)` relative to `factory/dashboard.html`.

```json
[
  { "name": "Alpha", "path": ".." },
  { "name": "Beta", "path": "../../beta" }
]
```

A `path` can identify either a repository checkout (jobs are read from `<path>/factory/jobs/`) or a jobs directory itself (jobs are read directly from `<path>/`). The checkout form is tried first. For example, the Beta entry above can instead be:

```json
{ "name": "Beta", "path": "../../beta/factory/jobs" }
```

Serve the common ancestor of every registered path so all dashboard files remain beneath one HTTP server root:

```text
factory-board/                 # run the server here
├── alpha/
│   └── factory/
│       ├── dashboard.html
│       ├── repos.json
│       └── jobs/
└── beta/
    └── factory/
        └── jobs/
```

```bash
cd factory-board
python3 -m http.server 8000
```

Open `http://localhost:8000/alpha/factory/dashboard.html`. The browser refreshes the board every two seconds. An unavailable repository produces a banner without hiding jobs from healthy repositories.

The registry is optional. If `factory/repos.json` is absent, the dashboard reads only its existing relative `jobs/` directory and keeps the single-repository card appearance without repository labels. When a registry is present it is authoritative, so include the current checkout explicitly.

### Local analytics snapshot

Generate `factory/metrics.json` before opening the **Analytics** view:

```bash
# Defaults resolve relative to this executable's checkout, from any current directory.
factory/bin/metrics

# Explicit offline input/output and deterministic generation time:
factory/bin/metrics \
  --jobs-dir /path/to/factory/jobs \
  --output /path/to/factory/metrics.json \
  --now 2026-01-01T00:00:00Z
```

The standard-library command only reads retained `job.json`, `decision.md`, and `feedback-*.md` files. It makes no network calls, takes no job locks, synchronizes no costs, and atomically replaces only the requested snapshot. `--now` accepts a timezone-aware ISO 8601/RFC 3339 timestamp and is intended for deterministic tests. The generated `factory/metrics.json` is gitignored local runtime state; do not commit retained job history.

Serve the dashboard as above and open `http://localhost:8000/alpha/factory/dashboard.html#analytics`. **Reload snapshot** re-fetches with `cache: 'no-store'`; it does **not** regenerate data or change jobs. Run the CLI again to refresh values. Every source's generation timestamp is shown, snapshots older than 24 hours produce a stale warning, and missing or invalid snapshots leave the jobs board usable with a reload retry path.

For multiple registered checkouts, regenerate each one independently:

```bash
(cd /path/to/alpha && factory/bin/metrics)
(cd /path/to/beta && factory/bin/metrics)
```

A checkout registration reads `<path>/factory/metrics.json`. A direct jobs-directory registration tries its parent `../metrics.json` (normally `<path>/factory/jobs/../metrics.json`); if that parent snapshot is unavailable, run the command with an appropriate `--output` or register the checkout instead. Missing sources are reported as incomplete coverage, never as zero-history repositories. Available snapshots are combined by summing raw counts, numerators, denominators, eligible jobs, and USD totals before rates and means are recomputed—never by averaging repository percentages or averages.

Analytics reports:

- Started and completed issue-processing records independently by UTC day and ISO week. Only `merged` and `rejected` jobs with valid `ended` timestamps are completions; a waiting `ended` timestamp is not.
- Merged/rejected outcomes over terminal jobs, with weekly trends attributed to valid terminal `ended` weeks. Terminal legacy jobs without `ended` remain in all-time outcomes but are excluded from completion buckets.
- API-equivalent cumulative USD by recorded intake complexity (`low`, `medium`, `high`, or `unknown`), including valid zero and active-job costs. Weekly cost trends describe the cumulative cost of jobs **started** in that cohort at generation time, not spend incurred during that week. Active and waiting costs are partial. Unknown cost is excluded rather than converted to zero.
- Observed human intervention from the union of current `needs-human`, a first-line `ESCALATE` decision, and retained feedback files. `needs-info` and `APPROVE` alone do not count. Rates are observed through snapshot generation over readable retained jobs, not predictions of eventual intervention.
- The current/final recorded nonnegative integer round, including zero and an explicit unknown bucket. This is not a count of completed reviews or rounds to success. Every rounds record also carries `mean_round` — Σ(round × count) ÷ eligible jobs over the valid-round distribution — and it is recomputed from raw distributions when combining, never averaged across repositories.
- Unit economics per merged PR, all-time and by started-week cohort. Cost per merged PR and PRs per $1K USD divide whole-pipeline valid cost — every retained job with valid `cost_usd`, including rejected and partial active/waiting costs — by merged jobs; both are null (never 0 or Infinity) when there are no merged jobs, no cost-eligible jobs, or a non-positive total. Agent-hours are wall-clock from valid `started` to `ended` on merged jobs, including waiting time, not summed session time; agent-hours per merged PR is null when no merged job has both timestamps. All-time counts include merged legacy jobs without timestamps; weekly cohorts do not.
- Per-rubric scorer pass rates from readable per-job `scores.json`, reported only when at least one source has scored jobs and otherwise omitted. A job counts toward a rubric only when that entry is an object with a boolean `passed`; jobs without a usable `scores.json` (missing, malformed, or no valid entries) are excluded from scoring with a capped `unscored_jobs` warning and counted in `coverage.scoring`. Score magnitude trends are out of scope — only boolean pass rates are reported.

The current-week summary uses the latest loaded snapshot's ISO week and shows zero counts or null undefined rates honestly. Missing/invalid fields exclude only dependent calculations; there are no synthetic historical buckets or timestamp backfills. Coverage tables and bounded warnings show malformed jobs and per-metric exclusions.

**Export JSON** and **Export CSV** download the exact combined analytics currently displayed, including source timestamps, raw values, unknown groups, and coverage warnings. Neither export writes to a server or GitHub. CSV is stable long form with the header `source,section,period,group,metric,value`; undefined values are empty cells and commas, quotes, and CR/LF are quoted. It includes `unit_economics_all_time`/`unit_economics_by_week` and `scoring_all_time`/`scoring_by_week` sections (rubric names appear in the `group` column as `rubric:<name>`, the way rounds use `round:<n>`) plus `mean_round` rows within the rounds sections. Temporary browser object URLs are revoked after download.

Retained snapshots cannot reconstruct deleted/duplicated issue history, stage-transition timing, time per stage, or actual per-model usage/pricing. Aggregate `tokens_total` is not a model breakdown. Costs are not cloud or infrastructure spend.

Run the focused offline analytics tests, or the complete suite (Node is required for dashboard helpers):

```bash
python3 -m unittest factory.tests.test_metrics factory.tests.test_metrics_dashboard -v
python3 -m unittest discover -s factory/tests -v
```

## Remote Workspace gates

The gate runs in an isolated [Kimchi Remote
Workspace](https://docs.kimchi.dev/docs/coding-workspaces-api.md) when
`KIMCHI_API_KEY` and `KIMCHI_ORG_ID` are set, and **falls back to the local
worktree** otherwise. The remote path reconciles the `factory-ci` template,
creates one workspace, reconstructs the exact job tree from the configured base
plus a binary patch, verifies its Git tree, and runs the main checkout's
`factory/checks.sh` and, for UI jobs after it passes, `factory/release-checks.sh`.
Provisioning, cloning, patching, tree-verification,
execution, and cleanup failures fail the gate.

Install the host dependency and configure the environment:

```bash
python3 -m pip install -r factory/requirements.txt
export KIMCHI_API_KEY=<workspace-management-api-key>
export KIMCHI_ORG_ID=<organization-id>
```

For **private repositories**, also pre-create a Kimchi Remote Credential with a
read-capable GitHub token and set:

```bash
export KIMCHI_GITHUB_TOKEN_SECRET_ID=<pre-created-kimchi-secret-uuid>
```

Then add `"secretMappings": {"GITHUB_TOKEN": "${KIMCHI_GITHUB_TOKEN_SECRET_ID}"}`
back to `factory/workspace.json`. Public repositories need no token: the
workspace clones anonymously. The API identity needs organization **Owner** or
**Member** permissions for workspaces; keys without template permission create
workspaces directly from the spec. The US API endpoint is
`https://api.cast.ai/ai-optimizer/v1beta`.

`factory/workspace.json` requests 2 CPU, 4 GiB memory, and 20 GiB storage. Its
deny-by-default egress policy allows exactly `github.com:443`,
`registry.npmjs.org:443`, `pypi.org:443`, and
`files.pythonhosted.org:443`; customize this allowlist there if checks require
other registries. The default remains CPU-only. Opt in to one GPU with
`KIMCHI_CI_GPU=1` (`0` disables it); the selected organization and cluster must
support the workspace `resources.gpu` field.

The reusable template remains in place. Each created workspace is automatically
deleted after success or failure. A cleanup failure turns an otherwise passing
gate into a failure, while an existing check failure remains the primary
result. Gate logs retain only sanitized diagnostics and non-sensitive workspace
and deletion metadata.

Run the offline tests (no credentials or network required):

```bash
python3 -m unittest discover -s factory/tests -v
```

## Commands

| Command | What it does |
|---------|--------------|
| `/factory run` | Process all queued `factory` issues |
| `/factory run 5` | Process issue #5 specifically |
| `/factory <feedback>` | Give feedback on current job |
| `factory/bin/job prioritize` | Explicitly refresh the local impact-score cache |

## GitHub Board

**Live board**: https://github.com/users/ronakforcast/projects/1

| Column | Meaning |
|--------|---------|
| Intake | Factory is analyzing the issue |
| Spec | Writing specification |
| Build | Implementing code |
| Review | Code review in progress |
| Needs Info | Waiting for the author to answer a question |
| Needs Human | **Your turn** - merge PR or give feedback |
| Rejected | Rejected by the factory or a human |
| Done | Merged |

Factory issues also have **Cost** and **Progress** text fields. Cost displays the rounded API-equivalent factory-agent cost in USD (for example, `$1.23`) and continues accumulating while agents work.

Every agent writes its Kimchi JSONL transcript to the job-controlled `factory/jobs/<job-id>/sessions/` directory. On every newly started or resumed active job, the orchestrator starts `factory/bin/job watch <job-id>` in the background. It syncs immediately and every 30 seconds, then exits when the job waits or finishes. A separate watch lock makes duplicate starts harmless and does not block job transitions.

The watcher maintains one trusted `<!-- factory:progress -->` issue comment with a UTC heartbeat, and GitHub's `issue_comment` created/edited workflow mirrors it to **Progress** after checking the author's repository permission. The field shows best-effort activity inferred from `read`/`edit`/`write`/`bash` transcript tool calls and the latest gate output or result. File activity is not proof that a write is still in flight, and test output refers only to the factory gate's `checks.sh`, not builder-initiated test runs. The gate writes and flushes its log incrementally. Existing `<!-- factory:cost -->` comments retain the same trusted publishing and **Cost** field flow.

## Setup for New Projects

To use this factory in another repo:

1. **Copy the factory files:**
   ```bash
   cp -r .kimchi /path/to/your-repo/
   cp -r factory /path/to/your-repo/
   cp .github/workflows/factory-*.yml /path/to/your-repo/.github/workflows/
   ```

2. **Create labels:**
   ```bash
   cd /path/to/your-repo
   gh label create factory --color 5319E7
   gh label create factory:needs-info --color FBCA04
   gh label create factory:needs-human --color D93F0B
   gh label create factory:reverted --color 0E8A16
   ```

3. **Add PROJECT_TOKEN secret** (see below)

4. **Edit `factory/checks.sh`** with your repo's test commands, and
   `factory/release-checks.sh` with slow E2E/agentic checks (run by the gate
   for UI jobs only, after the fast tier passes). Optionally add
   `factory/checks-fast.sh` and `factory/checks-slow.sh` to split the gate
   into a fast phase that runs first and a slow phase that only runs when fast
   passes (see [Fast/slow check phases](#fastslow-check-phases)).

5. **Configure Actions** with read/write workflow permissions and allow Actions
   to create pull requests, as detailed in **Automatic rollback for factory merges**

## Setup PROJECT_TOKEN

The GitHub Action needs a token with `project` scope:

1. Go to https://github.com/settings/tokens?type=beta
2. Click **Generate new token**
3. Name: `Factory Board`
4. Expiration: 90 days (or longer)
5. Repository access: Select your repos
6. Permissions:
   - **Repository**: Issues (Read/Write), Pull requests (Read/Write)
   - **Organization**: Projects (Read/Write) — or **Account**: Projects if personal
7. Generate and copy the token
8. In your repo: Settings → Secrets → Actions → New secret
   - Name: `PROJECT_TOKEN`
   - Value: paste the token

## Models Used

| Agent | Model source | Purpose |
|-------|--------------|---------|
| Intake | `auto` (`models.json` default) | Reasoning, scope decisions |
| Investigator | `auto` (`models.json` default) | Read-only claim verification before spec; its reply becomes `investigation.md` |
| Spec Writer | `auto` (`models.json` default) | Architecture, planning |
| Builder | `auto` (`models.json` default) | Implementation |
| Code Reviewer | `config.json` risk default | Fast code review |
| Security Reviewer | `config.json` security default | Deep security analysis |
| UX Reviewer | `config.json` UI-surface default | UX review |
| UI Reviewer | `config.json` UI-surface default | UI review |
| Approver | `auto` (`models.json` default) | Final decision |

Any agent can instead use its complete model ID from `models.json` `overrides`.
An override does not change which reviewers run.

## Agent behavior evals

`evals/` holds offline evals for agent behavior — routing order and label
consistency against `factory/config.json`, and the pipeline's write/push
boundaries under a hostile issue body. The default run is fully offline and
deterministic (no `kimchi`, no `gh`, no writes outside temp directories);
model-backed cases are opt-in behind `--model` / `EVALS_MODEL=1`:

```bash
python3 evals/run.py
```

See `evals/README.md` for the failure taxonomy, the case inventory and the
opt-in mode. The evals are intentionally not part of `factory/checks.sh`.

Builder and reviewer model families are intentionally different to reduce
correlated errors — the reviewer should not share the builder's blind spots.
This is design intent, not an enforced guarantee: `auto`, the configured
baselines and overrides keep their current meanings, and no routing rule
checks that the selected families actually differ.

## File Structure

```
.kimchi/
  skills/factory/SKILL.md    # Orchestrator
  agents/                    # Agent definitions, including investigator.md (read-only, replies with its report)
.github/workflows/
  factory-board.yml          # Auto-sync to GitHub Projects
  evals.yml                  # Offline agent-behavior evals on push/PR
  factory-main-checks.yml    # Read-only canonical checks on each main push
  factory-rollback.yml       # Failure-driven, human-reviewed revert PRs
evals/
  run.py                     # Single offline eval runner (routing + safety)
  routing/, safety/          # Eval suites (unittest, stdlib only)
factory/
  config.json                # Settings
  mcp.json                   # Default-off optional MCP launch policy
  execution-routing.json     # Default-off job size/execution classifier and local fallback
  retries.json               # Execution retry budgets and backoff
  rollback.json              # Inclusive post-merge monitoring window
  models.json                # Pipeline auto default and per-agent overrides
  checks.sh                  # Your test/lint/build commands
  checks-fast.sh             # Optional fast gate phase (lint, unit), run first
  checks-slow.sh             # Optional slow gate phase, run only when fast passes
  release-checks.sh          # Slow E2E/agentic checks for UI jobs (after checks.sh passes)
  brain.md                   # Operator-curated agent memory injected into prompts
  workspace.json             # Resources, registry egress, and secret reference
  requirements.txt           # Pinned synchronous WebSocket client
  tests/test_mcp.py          # Offline MCP usage and transcript tests
  tests/test_workspace.py    # Offline workspace lifecycle/security tests
  tests/test_brain.py        # Offline brain injection, write-gate, freshness tests
  tests/test_rollback.py     # Offline rollback, attribution, and workflow tests
  scorers/                   # LLM-as-a-judge rubrics, policy, and pure scoring helpers
  bin/self-improve           # Failure aggregation into one improvement PR (operator-scheduled)
  bin/mcp_policy.py          # Shared MCP policy validation and argv
  bin/brain_policy.py        # Shared brain injection into agent prompts
  bin/brain                  # Doc freshness check and operator PR command
  bin/workspace.py           # Remote API, transport, execution, and cleanup
  bin/rollback               # Validated, idempotent main-failure rollback helper
  bin/job, gate, route       # Pipeline scripts
```

## License

MIT
