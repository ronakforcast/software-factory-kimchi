# Factory brain

This file is the operator-curated memory of this software factory. It is
read-only for pipeline agents: intake, spec-writer, builder, reviewers and the
approver must never edit, move or delete it. Only the operator writes it,
directly or through an operator-merged PR (see `factory/bin/brain`).

## Build quirks

- Tests run with `python3 -m unittest discover -s factory/tests -v` from the
  repo root; there is no pytest, no venv and no installed dependencies.
- `factory/checks.sh` is a placeholder, so a passing gate does not mean the
  branch was re-tested: run the unittest suite yourself before finishing.
- `factory/config.json` and `factory/checks.sh` are protected paths; the gate
  fails any branch that modifies or deletes them, and this job's spec cannot
  extend the list.
- Test files load `factory/bin/` scripts with
  `importlib.machinery.SourceFileLoader` and mock `subprocess.run`; follow
  `factory/tests/test_spawn.py` and `factory/tests/test_ferment.py` for the
  fixture and loading pattern.
- Each job builds in its own git worktree at `.worktrees/<job-id>`; the job
  folder `factory/jobs/<job-id>/` is gitignored and must never be committed.

## Verification gotchas

- Job state lives only in `factory/jobs/<job-id>/`; `factory/bin/job` is its
  only writer and refuses illegal state moves. Never edit `job.json` by hand.
- Offline unittest fixtures build repos in `tempfile.TemporaryDirectory()`
  with `main(argv, repo=...)`-style entry points, so commands must resolve
  their repo from a parameter or the script location, not from the cwd.
- Gate diffs run against `origin/main` (`config.json` `base_branch`); a test
  repo needs that remote-tracking ref to exist before a diff will work.
- Acceptance criteria that mention exact argv shapes are asserted byte for
  byte: keep the launch argv identical when an optional input is absent.

## Recurring findings

- Reviewers keep flagging missing offline tests for new `factory/bin/` scripts:
  every new launcher or policy module gets a `factory/tests/test_<name>.py`.
- Reviewers keep flagging secrets in error output: validate configs without
  printing their contents or environment values (see `factory/bin/mcp_policy.py`).
- Docs are part of the spec: `AGENTS.md` and `README.md` must list new files
  in their structure sections and stay accurate about launch behaviour.
