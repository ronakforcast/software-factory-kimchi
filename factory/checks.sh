#!/usr/bin/env bash
# The repo's checks. Exit 0 only when the branch is fit to review.
#
# The gate runs this script from the main checkout with the job's worktree as
# the working directory. Keep it fast, deterministic and non-interactive: no
# watch modes, no prompts, nothing that rewrites files.
#
# Add this repo's real test, lint, typecheck and build commands below.
# Example for a Node.js project:
#
#   npm ci --prefer-offline
#   npm run lint
#   npm run typecheck
#   npm test -- --run
#   npm run build
#
# Example for a Python project:
#
#   pip install -e ".[dev]"
#   ruff check .
#   mypy .
#   pytest
set -euo pipefail

# TODO: Replace this with your project's actual checks
echo "✓ factory/checks.sh placeholder - add your project's test/lint/build commands"
exit 0
