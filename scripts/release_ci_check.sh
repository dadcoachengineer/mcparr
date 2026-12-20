#!/usr/bin/env bash
# Refuse a release unless the CI workflow succeeded on a push to main for this commit. It asks the
# GitHub API (read-only) for the workflow's runs on SHA and needs GH_TOKEN and GH_REPO (OWNER/NAME).
# Usage: scripts/release_ci_check.sh SHA
set -euo pipefail

sha="${1:?usage: release_ci_check.sh SHA}"
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "'$sha' is not a full commit SHA" >&2; exit 1; }
: "${GH_REPO:?GH_REPO is not set}"

query="head_sha=$sha&event=push&branch=main&status=completed"
passed="$(gh api "repos/$GH_REPO/actions/workflows/ci.yml/runs?$query" \
    --jq '[.workflow_runs[] | select(.conclusion == "success")] | length')"
[[ "$passed" =~ ^[0-9]+$ ]] || { echo "could not read the CI runs for $sha" >&2; exit 1; }
[ "$passed" -gt 0 ] || { echo "CI has no successful push run on $sha" >&2; exit 1; }
echo "CI passed on $sha"
