#!/usr/bin/env bash
# Smoke-test a built MCParr image: it runs as a user that is not root, starts with an empty data
# volume, serves the interface to an allowed Host and refuses any other. It talks only to the
# container it starts, published on loopback. With "hardened" it runs the service with a read-only
# root filesystem and no-new-privileges, and a named volume at /config, as the docs advise.
# Usage: scripts/smoke_container.sh IMAGE [hardened]
set -euo pipefail

image="${1:?usage: smoke_container.sh IMAGE [hardened]}"
opts=()
cleanup_volume=""
case "${2:-}" in
    "") ;;
    hardened)
        volume="mcparr-smoke-$$"
        opts=(--read-only --security-opt no-new-privileges:true -v "$volume:/config")
        cleanup_volume="$volume"
        ;;
    *) echo "unknown mode '$2'" >&2; exit 2 ;;
esac

cid=""
trap '[ -z "$cid" ] || { docker logs "$cid" >&2 || true; docker rm -f "$cid" >/dev/null 2>&1 || true; }
      [ -z "$cleanup_volume" ] || docker volume rm "$cleanup_volume" >/dev/null 2>&1 || true' EXIT

uid="$(docker run --rm --entrypoint id "$image" -u)"
[ "$uid" != 0 ] || { echo "the image runs as root" >&2; exit 1; }
docker run --rm ${opts[@]+"${opts[@]}"} "$image" --version

cid="$(docker run -d -p 127.0.0.1::9797 ${opts[@]+"${opts[@]}"} "$image")"
port="$(docker port "$cid" 9797/tcp | head -n 1 | sed 's/.*://')"
url="http://127.0.0.1:${port}/"

status() { curl -s -o /dev/null -w '%{http_code}' -H "Host: $1" "$url" || true; }

for _ in $(seq 30); do
    [ "$(status localhost)" = 200 ] && break
    sleep 1
done
[ "$(status localhost)" = 200 ] || { echo "the interface did not answer localhost" >&2; exit 1; }
[ "$(status mcparr.example.com)" = 403 ] || { echo "a Host off the allowlist was not refused" >&2; exit 1; }

mode="$(docker exec "$cid" stat -c '%u %a' /config/credentials.json)"
[ "$mode" = "$uid 600" ] || { echo "credentials.json is '$mode', not '$uid 600'" >&2; exit 1; }
echo "container smoke test passed"
