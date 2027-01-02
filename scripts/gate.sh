#!/usr/bin/env bash
# The whole check before a pull request is ready, the same steps CI runs (.github/workflows/ci.yml):
# lint, format, types, hygiene, the tests with the coverage floor, then the timing tests alone.
# It needs the git tags v0.5.0, v0.6.3, v0.7.1 and v0.9.0 (tests/compat runs those releases).
#
#   scripts/gate.sh [-j N] [--ui]
#
#   -j N   processes for the parallel test run (default 4, as in CI)
#   --ui   also build the web interface and run its browser tests (needs Node.js, and Playwright's
#          Chromium: `cd ui && npx playwright install chromium`). They use a fixed port, 9799, so
#          run only one at a time on a machine.
#
# Run it from the repository's root or from any folder in it. The whole output goes to
# gate-logs/ (ignored by git); the messages of a failure are printed. The last line is
# `GATE OK <commit>` (with `+changes` if the tree has uncommitted changes) and the exit code 0, or
# `GATE FAILED` and exit code 1. tests/test_gate_script.py fails if CI runs a step this does not.
set -u -o pipefail

JOBS=4
UI=0
while [ $# -gt 0 ]; do
    case "$1" in
        -j) JOBS="${2:-}"; shift 2 || { echo "-j needs a number" >&2; exit 2; } ;;
        -j*) JOBS="${1#-j}"; shift ;;
        --ui) UI=1; shift ;;
        -h|--help) sed -n '2,/^set -u/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
    esac
done
case "$JOBS" in ''|*[!0-9]*|0) echo "-j needs a number of 1 or more" >&2; exit 2 ;; esac

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 2
COMMIT="$(git rev-parse --short HEAD 2>/dev/null)" || {
    echo "GATE FAILED (not inside a git repository with a commit)"
    exit 1
}
mkdir -p gate-logs
LOG="gate-logs/gate-$(date +%Y%m%d-%H%M%S)-$$.txt"
STEP_OUT="$(mktemp)"
trap 'rm -f "$STEP_OUT"' EXIT

# step NAME COMMAND...: run one step, keep its output in the log, and stop the gate if it fails.
step() {
    local name="$1"; shift
    echo "=== $name: $*" >> "$LOG"
    if "$@" > "$STEP_OUT" 2>&1; then
        cat "$STEP_OUT" >> "$LOG"
        tail -n 1 "$STEP_OUT"
        return 0
    fi
    cat "$STEP_OUT" >> "$LOG"
    echo "--- $name failed: $*"
    { grep -E '^(E  |FAILED|ERROR)' "$STEP_OUT" || tail -n 20 "$STEP_OUT"; } | cut -c1-300 | head -n 40
    echo "GATE FAILED (whole output: $LOG)"
    exit 1
}

# tests/compat runs these releases from their git tags. Without them pytest skips those tests,
# which is right on a developer's machine and not for the gate.
for tag in v0.5.0 v0.6.3 v0.7.1 v0.9.0; do
    git rev-parse -q --verify "refs/tags/$tag" >/dev/null || {
        echo "the git tag $tag is missing. Fetch the release tags:"
        echo "    git fetch origin tag v0.5.0 tag v0.6.3 tag v0.7.1 tag v0.9.0"
        echo "(if origin has no tags, name the public repository's URL in place of origin)"
        echo "GATE FAILED (release tags missing)"
        exit 1
    }
done

step "install" uv sync --locked
step "lint" uv run ruff check .
step "format" uv run ruff format --check .
step "hygiene" uv run python scripts/check_hygiene.py
step "types" uv run mypy
step "tests" uv run pytest -n "$JOBS" -m "not timing"
step "timing" uv run pytest -m timing --no-cov

if [ "$UI" = 1 ]; then
    [ -d ui/node_modules ] || step "ui install" bash -c 'cd ui && npm ci'
    step "ui build" bash -c 'cd ui && npm run build'
    step "ui types" bash -c 'cd ui && npm run typecheck:site'
    step "ui tests" bash -c 'cd ui && npm run test:e2e'
fi

CHANGES=""
[ -n "$(git status --porcelain)" ] && CHANGES="+changes"
echo "GATE OK $COMMIT$CHANGES"
