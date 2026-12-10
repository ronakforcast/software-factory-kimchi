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

Add your project's test, lint, and build commands to `factory/checks.sh`.
Run the execution-retry regression tests with:

```bash
python3 -m unittest discover -s factory/tests -v
```

## Software Factory

`/factory run` builds every open GitHub issue labeled `factory` through
intake → spec → build → gate → review → approve, one PR per issue. State is in
`factory/jobs/` (gitignored); `factory/bin/job` is its only writer. Checks:
`factory/checks.sh`.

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

### High-risk sequential phases

Intake `RISK: high` makes the spec writer define 2–5 ordered vertical slices in
`## Phases`. `factory/bin/job` initializes them at `spec → build`; the builder
validates and commits the active slice, then checkpoints it with
`factory/bin/job phase <job> complete`. `job.json` is the resume source after
an orchestrator or agent restart: skip completed entries and continue at
`current_phase`. The build cannot enter the gate until every entry is complete.
The **local** `factory/dashboard.html` displays pending, active and completed
phases. Low- and medium-risk jobs remain unphased.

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
intake (fable) ── NEEDS-INFO → asks the author on the issue, waits for a reply
        │         REJECT     → says why on the issue, removes the label
        ▼ ACCEPT, maybe rescoped; rates risk + surfaces
route (script)    picks reviewers and models from config.json
        ▼
spec-writer (opus) → spec.md
        ▼
builder (opus) → commits, pushes, opens a draft PR "Closes #n"
        ▼            ▲
gate (script) ─FAIL──┤  factory/checks.sh; no reviewer runs on a failing build
        ▼ PASS       │
reviewers ─CHANGES───┘  code (haiku | sonnet), + ux & ui on UI changes, + security
        ▼ all PASS
approver (opus) ── APPROVE  → sync with main, gate again, gh pr merge
                └─ ESCALATE → PR ready for you, issue labeled factory:needs-human
```

## Project Structure

```
.kimchi/
  skills/factory/SKILL.md     the orchestrator: queue, concurrency, the pipeline
  agents/
    intake.md                 ergo-1.0       worth building? at what scope? risk + surfaces
    spec-writer.md            kimi-k3.1-pro  spec.md
    builder.md                kimi-k3.1-pro  code, commits, the PR, build.md
    reviewer-code.md          glm-5.3-flash  correctness, simplicity, tests
    reviewer-security.md      glm-5.3        only when intake flags `security`
    reviewer-ux.md            glm-5.3-flash  only when intake flags `ui`
    reviewer-ui.md            glm-5.3-flash  only when intake flags `ui`
    approver.md               kimi-k3.1-pro  APPROVE or ESCALATE
factory/
  config.json                 concurrency, rounds, labels, routing, protected paths, prices
  retries.json                per-stage execution-error budgets and exponential backoff
  checks.sh                   your repo's checks (add your commands here)
  bin/job                     the only writer of job.json; refuses illegal moves; merges
  bin/gate                    runs checks.sh in a job's worktree → round-N/checks.md
  bin/route                   risk + surfaces → the job's reviewers and models
  dashboard.html              the board
  repos.json                 optional read-only registry of local checkouts
```

Serve the static dashboard from the registered checkouts' common ancestor to
aggregate their job state on one board; it does not run jobs in those checkouts.

The local board's **Running now** section groups every live job above the seven
columns, with its stage-derived active agent, elapsed time, API-equivalent cost,
compact token total and live pulse. Its concurrency meter counts slots with the
same waiting/terminal exclusions as `factory/bin/job running()` and sums capacity
from every registered checkout's `factory/config.json` on each poll (or the local
`config.json` without a registry); unavailable or invalid config hides only the meter.
`factory/bin/job` records cumulative `tokens_total` alongside `cost_usd` during its
existing transcript scan and sync cadence.

Execution retries are separate from `max_rounds`: `factory/retries.json` sets
an independent `max_retries` budget for each stage, with waits of 1, 2 and 4
minutes under the default configuration. Only execution failures retry; a
negative gate, review, build or approver verdict still follows the normal
build-round workflow.
