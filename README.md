# Software Factory (Kimchi)

An AI-powered issue-to-PR pipeline. Label a GitHub issue with `factory`, run `/factory run` in Kimchi, and watch it build.

## Pipeline

```
GitHub Issue (labeled "factory")
       │
       ▼
   ┌────────┐  ergo-1.0
   │ Intake │────────────→ Accept/Reject/Needs-Info
   └────────┘
       │
       ▼
   ┌────────┐  kimi-k3.1-pro
   │  Spec  │────────────→ spec.md
   └────────┘
       │
       ▼
   ┌────────┐  kimi-k3.1-pro
   │ Build  │────────────→ Code + PR
   └────────┘
       │
       ▼
   ┌────────┐  checks.sh
   │  Gate  │────────────→ Lint/Test/Build
   └────────┘
       │
       ▼
   ┌────────┐  glm-5.3 / glm-5.3-flash
   │ Review │────────────→ Code/Security/UX/UI
   └────────┘
       │
       ▼
   ┌────────┐  kimi-k3.1-pro
   │Approve │────────────→ Merge or Escalate
   └────────┘
       │
       ▼
   Merged PR ✓
```

## Automatic execution retries

`factory/retries.json` configures a separate execution-error budget for every
stage. By default an operation gets its initial attempt plus up to three
retries, with blocking waits of **1 minute, 2 minutes, then 4 minutes**. Every
retry and the final exhaustion are recorded in `job.json`; exhaustion posts the
normal `factory:needs-human` alert. Agent crashes and tool errors retry, but
negative verdicts do not: gate failures, review changes, blocked builds and
approver escalations continue to use the existing build-round workflow rather
than consuming retry attempts.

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

## Commands

| Command | What it does |
|---------|--------------|
| `/factory run` | Process all queued `factory` issues |
| `/factory run 5` | Process issue #5 specifically |
| `/factory <feedback>` | Give feedback on current job |
| `factory/bin/job phase <job> complete` | Checkpoint the active phase after its validation and commit |

## High-risk sequential phases

An intake risk of `high` requires 2–5 ordered vertical slices in the spec's
`## Phases` section. The builder implements one active slice at a time, runs
its focused checks, commits it, and then uses the checkpoint command above.
`factory/bin/job`, the sole `job.json` writer, advances the plan and prevents
an unfinished build from entering the gate. After a factory or agent restart,
`job.json` is the resume source: skip completed phases, inspect the current
phase's work and commits, and continue at `current_phase`. Low- and
medium-risk jobs remain unphased.

The **local** dashboard (`factory/dashboard.html`) displays every pending,
active and completed phase and its progress. GitHub Projects does not store or
display this breakdown.

## GitHub Board

**Live board**: https://github.com/users/ronakforcast/projects/1

| Column | Meaning |
|--------|---------|
| Intake | Factory is analyzing the issue |
| Spec | Writing specification |
| Build | Implementing code |
| Review | Code review in progress |
| Needs Human | **Your turn** - merge PR or give feedback |
| Done | Merged or rejected |

Factory issues also have a **Cost** text field, displayed in USD (for example, `$1.23`). The local factory publishes its API-equivalent job cost as the job advances, and the board workflow refreshes the field from the resulting issue comment.

## Setup for New Projects

To use this factory in another repo:

1. **Copy the factory files:**
   ```bash
   cp -r .kimchi /path/to/your-repo/
   cp -r factory /path/to/your-repo/
   cp .github/workflows/factory-board.yml /path/to/your-repo/.github/workflows/
   ```

2. **Create labels:**
   ```bash
   cd /path/to/your-repo
   gh label create factory --color 5319E7
   gh label create factory:needs-info --color FBCA04
   gh label create factory:needs-human --color D93F0B
   ```

3. **Add PROJECT_TOKEN secret** (see below)

4. **Edit `factory/checks.sh`** with your repo's test commands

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

| Agent | Model | Purpose |
|-------|-------|---------|
| Intake | ergo-1.0 | Reasoning, scope decisions |
| Spec Writer | kimi-k3.1-pro | Architecture, planning |
| Builder | kimi-k3.1-pro | Implementation |
| Code Reviewer | glm-5.3-flash | Fast code review |
| Security Reviewer | glm-5.3 | Deep security analysis |
| UX Reviewer | glm-5.3-flash | UX review |
| UI Reviewer | glm-5.3-flash | UI review |
| Approver | kimi-k3.1-pro | Final decision |

## File Structure

```
.kimchi/
  skills/factory/SKILL.md    # Orchestrator
  agents/                    # Agent definitions
.github/workflows/
  factory-board.yml          # Auto-sync to GitHub Projects
factory/
  config.json                # Settings
  retries.json               # Execution retry budgets and backoff
  checks.sh                  # Your test/lint/build commands
  bin/job, gate, route       # Pipeline scripts
```

## License

MIT
