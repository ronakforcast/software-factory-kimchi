#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi
if [[ -z "${KIMCHI_API_KEY:-}" ]]; then
  echo "KIMCHI_API_KEY is required (copy .env.example to .env)" >&2
  exit 1
fi
if [[ -z "${GITHUB_TOKEN:-}" ]] && command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  GITHUB_TOKEN="$(gh auth token)"
  export GITHUB_TOKEN
fi
if [[ -z "${GITHUB_OWNER:-}" ]] && command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  GITHUB_OWNER="$(gh api user --jq .login 2>/dev/null || true)"
  export GITHUB_OWNER
fi
if [[ -z "${GITHUB_TOKEN:-}" ]]; then
  echo "GITHUB_TOKEN is required to connect the workspace repository" >&2
  exit 1
fi
python3 bootstrap.py
