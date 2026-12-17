#!/usr/bin/env bash
# Build MCParr's Python distributions into dist/: the web interface first, then the sdist and the wheel
# (built from the sdist, as an installer that starts from the sdist would). Both must hold the
# interface. Then the wheel and the sdist are each installed in a new virtual environment, which must
# report VERSION and, started on a loopback port with an empty data directory, serve the interface.
# VERSION must be the version in pyproject.toml. Usage: scripts/release_dists.sh VERSION
set -euo pipefail

version="${1:?usage: release_dists.sh VERSION}"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "'$version' is not MAJOR.MINOR.PATCH" >&2; exit 1; }
declared="$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml)"
[ "$declared" = "$version" ] || { echo "pyproject.toml says '$declared', not '$version'" >&2; exit 1; }

(cd ui && npm ci --no-audit --no-fund && npm run build)
rm -rf dist
uv build --out-dir dist
sdist="dist/mcparr-$version.tar.gz"
wheel="dist/mcparr-$version-py3-none-any.whl"
[ -f "$sdist" ] && [ -f "$wheel" ] || { echo "dist/ does not hold the sdist and the wheel" >&2; exit 1; }
[ "$(find dist -type f ! -name .gitignore | wc -l)" -eq 2 ] || { echo "dist/ holds more than the sdist and the wheel" >&2; exit 1; }
# Each listing is read whole before it is searched: `grep -q` stops at its first match, and with
# pipefail a lister writing on into the closed pipe would fail the check.
sdist_files="$(tar -tzf "$sdist")"
wheel_files="$(python3 -c 'import sys, zipfile; print("\n".join(zipfile.ZipFile(sys.argv[1]).namelist()))' "$wheel")"
for file in index.html favicon.svg; do
    grep -qx "mcparr-$version/src/mcparr/web/static/$file" <<<"$sdist_files" \
        || { echo "the sdist has no web/static/$file" >&2; exit 1; }
    grep -qx "mcparr/web/static/$file" <<<"$wheel_files" \
        || { echo "the wheel has no web/static/$file" >&2; exit 1; }
done

work="$(mktemp -d)"
pid=""
cleanup() {
    [ -z "$pid" ] || kill "$pid" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup EXIT

port="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
for dist in "$wheel" "$sdist"; do
    name="$(basename "$dist")"
    uv venv -q --python 3.12 "$work/$name/venv"
    uv pip install -q --python "$work/$name/venv/bin/python" "$dist"
    reported="$("$work/$name/venv/bin/mcparr" --version)"
    [ "$reported" = "mcparr $version" ] || { echo "$name reports '$reported'" >&2; exit 1; }
    mkdir "$work/$name/data"
    printf 'server:\n  port: %s\n' "$port" > "$work/$name/data/config.yaml"
    "$work/$name/venv/bin/mcparr" --data-dir "$work/$name/data" > "$work/$name/log" 2>&1 &
    pid=$!
    body=""
    for _ in $(seq 30); do
        body="$(curl -sf -H "Host: localhost" "http://127.0.0.1:$port/" || true)"
        [ -z "$body" ] || break
        sleep 1
    done
    kill "$pid"
    wait "$pid" 2>/dev/null || true
    pid=""
    grep -q '<title>MCParr</title>' <<<"$body" \
        || { cat "$work/$name/log" >&2; echo "$name did not serve the interface" >&2; exit 1; }
    echo "$name: installs, reports $version and serves the interface"
done
