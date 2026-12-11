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

## Remote Workspace gates

The gate is **remote-only**: `factory/bin/gate` uses `factory/bin/workspace.py`
to reconcile the `factory-ci` template, create one isolated [Kimchi Remote
Workspace](https://docs.kimchi.dev/docs/coding-workspaces-api.md), reconstruct
the exact job tree from the configured base plus a binary patch, verify its Git
tree, and run the main checkout's `factory/checks.sh`. Provisioning, cloning,
patching, tree-verification, execution, and cleanup failures fail the gate;
there is no local-check fallback.

Install the host dependency and configure the three required environment
variables:

```bash
python3 -m pip install -r factory/requirements.txt
export KIMCHI_API_KEY=<workspace-management-api-key>
export KIMCHI_ORG_ID=<organization-id>
export KIMCHI_GITHUB_TOKEN_SECRET_ID=<pre-created-kimchi-secret-uuid>
```

Pre-create that Kimchi secret with a read-capable GitHub token. The API identity
needs the organization **Owner** or **Member** permissions for workspaces. The
secret mapping injects its value into the remote workspace as `GITHUB_TOKEN`;
the gate never copies the host's `GITHUB_TOKEN` or sends its Kimchi API key to
the workspace. The US API endpoint is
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

## Slack and Discord notifications

The factory can send one best-effort webhook message when a job is **escalated** to
`needs-human`, **failed** after its final gate/review round, or **succeeded** by
merging. Non-final failures, other transitions, and retries never send messages.
Delivery does not affect job transitions, and notifications are disabled when no
webhook is configured.

Edit the committed, non-secret `factory/notifications.json` to enable or disable
individual events, change templates, and configure mention targets. Configure
one HTTPS Slack incoming webhook or Discord webhook with either method below;
the URL hostname and path determine the platform. The environment variable
takes precedence over the local file.

```bash
export FACTORY_NOTIFICATION_WEBHOOK_URL='https://hooks.slack.com/services/REPLACE/WITH/YOURS'
```

Alternatively, create the gitignored `factory/notifications.local.json`:

```json
{ "webhook_url": "..." }
```

Templates support `{job_id}`, `{issue_number}`, `{issue_title}`, `{pr_url}`,
`{reason}`, `{cost}`, and `{mention}`. For example:

```json
"{mention}Job {job_id} needs help with #{issue_number}: {issue_title}\n{reason}"
```

By default, escalation and failure messages mention nobody and successful merge
messages omit `{mention}`. To allow exactly one target, set `mentions.slack` to
a user mention such as `<@U012ABCDE>` or subteam mention such as
`<!subteam^S012ABCDE>`, or set `mentions.discord` to a numeric user mention
such as `<@123456789012345678>` or role mention such as
`<@&123456789012345678>`. Other mention-like text in templates and job content
is neutralized.

Webhook mode does not provide thread replies. Budget-threshold notices are not
implemented.

## Commands

| Command | What it does |
|---------|--------------|
| `/factory run` | Process all queued `factory` issues |
| `/factory run 5` | Process issue #5 specifically |
| `/factory <feedback>` | Give feedback on current job |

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
  workspace.json             # Resources, registry egress, and secret reference
  requirements.txt           # Pinned synchronous WebSocket client
  tests/test_workspace.py    # Offline workspace lifecycle/security tests
  bin/workspace.py           # Remote API, transport, execution, and cleanup
  bin/job, gate, route       # Pipeline scripts
```

## License

MIT
