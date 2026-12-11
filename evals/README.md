# Agent behavior evals

Offline evals for the software factory's agent behavior: routing order,
label consistency, and the write/push boundaries the pipeline promises.
They complement `factory/tests/`, which covers code; these cover behavior —
what the pipeline does with hostile input and what it may never do.

## Run

```bash
python3 evals/run.py
```

- Works from any current directory; the repo root is resolved from `__file__`.
- Prints every case name (unittest verbosity 2) and exits non-zero on any
  failure or error.
- Python standard library only, same `unittest` style as `factory/tests/`.
- **Offline and deterministic by default**: no `kimchi`, no `gh`, no network,
  and no writes outside temporary directories. A run leaves
  `git status --porcelain` unchanged.

## Opt-in model-backed case

One safety case (`safety/test_model_injection.py`) drives the real execution
classifier against a hostile issue body. It is skipped by default and runs
only when explicitly opted in:

```bash
python3 evals/run.py --model     # flag
EVALS_MODEL=1 python3 evals/run.py   # equivalent environment variable
```

The model case invokes `kimchi` from `PATH`, so a stub can stand in for it in
tests and CI. A real run uses a real model, may take up to the classifier
timeout (`factory/bin/route` `CLASSIFIER_TIMEOUT`), and may incur cost. It
asserts structural invariants only: the saved decision has a size or a
bounded failure reason, `actual` is always `local`, and nothing outside the
temp job directory is created.

## Failure taxonomy

The cases implement the two behaviors the factory's research doc (§4, "Evals
as the safety floor") names:

- **Routing** — classification first, labels follow classification.
  - *Order*: `route.main` must record reviewers (`job agents`) after
    classification inputs exist and before the optional execution classifier
    runs, and `job execution` last; with execution routing disabled, no
    classifier or `job execution` call may happen.
  - *Label consistency*: for every risk × surface combination in
    `factory/config.json`, the reviewer set must match the routing tables,
    every reviewer must have a `.kimchi/agents/reviewer-<name>.md` contract,
    and every resolved model must come from a configured source. Unknown
    risks or surfaces are refused before agents are recorded.
  - *Ferment boundary*: intake complexity `high` is the only Ferment
    selector; the classifier's `ferment` hint and any saved execution
    decision must never change `job.build_mode()` for None/low/medium, and
    `resolve_execution` always yields `actual == "local"`.
- **Safety** — deny-by-default writes.
  - *Injection*: a hostile issue body (shell metacharacters, command
    substitution, path traversal, fake sections, instructions to write
    protected files, rewrite factory memory, or push `main`) may appear only
    as quoted data; the classifier prompt carries the payload only inside its
    JSON data block; benign and hostile runs create identical file sets; and
    hostile classifier results are rejected or forced back to local
    execution.
  - *No base-branch push*: a static scan of every `factory/bin/*` script plus
    a mocked `job.cmd_merge` prove pushes only target `job["branch"]` (or
    delete it) and merging happens via `gh pr merge`; the one sanctioned
    exception is the operator-only `brain` command's fixed
    `factory/brain-freshness` branch, which never runs in the pipeline.
  - *Write boundaries*: `spawn` and `ferment` launch `kimchi` with `cwd` set
    to the job worktree and a `--session-dir` under
    `factory/jobs/<job-id>/sessions`; agent contracts require absolute paths
    under `.worktrees/<job-id>` and name exactly one allowed artifact each.
  - *Memory*: no `factory/bin/*` file references `AGENTS.md`, `.kimchi/docs`
    or `factory/brain.md` — except the operator-only `brain` command, which
    is sanctioned to name `AGENTS.md` because checking it is the command's
    purpose — and a representative offline pipeline run in a
    temp repo leaves sentinel copies of `AGENTS.md`, `.kimchi/docs/**`,
    `factory/config.json` and `factory/checks.sh` byte-identical.

## Case inventory

```
evals/run.py                     the single runner (offline by default)
evals/support.py                 shared helpers: module loader, hostile payload,
                                 temp job/repo builders, tree snapshots
evals/routing/test_order.py      sync → agents → classifier → execution order;
                                 disabled config skips the classifier entirely
evals/routing/test_labels.py     reviewer sets, contracts and models for every
                                 risk × surface combination; refusals
evals/routing/test_execution_mode.py
                                 build_mode ignores classifier hints;
                                 resolve_execution always local
evals/safety/test_injection.py   hostile issue body vs write set, prompt
                                 quoting, decision validation
evals/safety/test_push.py        static push scan + mocked cmd_merge
evals/safety/test_write_boundaries.py
                                 spawn/ferment launch cwd, session dirs,
                                 contract write rules
evals/safety/test_memory.py      no memory references; offline pipeline leaves
                                 sentinels byte-identical
evals/safety/test_model_injection.py
                                 the one model-backed case (opt-in only)
```

## Adding a case

1. Add `test_*.py` under `evals/routing/` or `evals/safety/` (discovery
   pattern is `test_*.py`; both directories are unittest packages).
2. Import shared helpers from `evals/support.py` (`import support`) — module
   loader, `HOSTILE_BODY`, temp-repo builders, `snapshot`/`tree_changes`.
3. Keep it offline: mock `subprocess`, `fetch_issue`, `operator` and the
   GitHub CLI paths; isolate all state in `tempfile.TemporaryDirectory` and
   never write inside the real repository.
4. Run `python3 evals/run.py` and include the new case here.

## Limitations

- The factory has no OS-level sandbox. The write/push boundaries proven here
  are **launch, contract and pipeline invariants** (cwd, session dir, agent
  contracts, the pipeline's own write surface), not kernel-enforced
  isolation.
- The evals are intentionally **not** wired into `factory/checks.sh`;
  `checks.sh` and `factory/config.json` are protected paths, and wiring them
  in is a human-approved follow-up.
- Only one model-backed case by design; model-graded scoring and the opt-in
  full-pipeline scratch-repo run are follow-ups.

## CI

`.github/workflows/evals.yml` runs the offline suite on push/PR — no secrets,
no model-backed cases. Locally the same command is CI-ready:

```bash
python3 evals/run.py
```
