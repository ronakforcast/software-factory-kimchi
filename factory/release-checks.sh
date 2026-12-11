#!/usr/bin/env bash
# The repo's slow release checks: E2E and agentic commands the gate runs after
# the fast factory/checks.sh tier passes, for jobs whose intake surfaces
# include "ui". Unlike factory/checks.sh this file is not a protected path —
# the operator edits it — but the gate still resolves it from the main
# checkout, so a branch can never change the checks it is judged by.
#
# Contract (see factory/bin/gate):
#   - Run with the job's worktree as the working directory.
#   - RELEASE_EVIDENCE_DIR is set to the round's evidence directory
#     (round-N/release/evidence/). Screenshots, videos or any other files the
#     script writes there are collected as release evidence and listed in the
#     round's checks.md.
#   - Exit 0 passes; any other exit code fails the gate exactly like a failed
#     fast check.
#
# Keep it deterministic and non-interactive: no watch modes, no prompts,
# nothing that rewrites files outside RELEASE_EVIDENCE_DIR.
set -euo pipefail

# TODO: Replace this with your project's actual E2E/agentic checks
echo "✓ factory/release-checks.sh placeholder - add your project's E2E/agentic commands"
exit 0
