#!/usr/bin/env bash
# Smoke-test a built website image: it runs as a user that is not root, on a read-only root
# filesystem, serves the page and its assets with the security headers, and answers 404 for a
# path that is not there. It talks only to the container it starts, published on loopback.
# Usage: scripts/smoke_site.sh IMAGE
set -euo pipefail

image="${1:?usage: smoke_site.sh IMAGE}"

uid="$(docker run --rm --entrypoint id "$image" -u)"
[ "$uid" != 0 ] || { echo "the image runs as root" >&2; exit 1; }

cid="$(docker run -d --read-only --tmpfs /tmp -p 127.0.0.1::8080 "$image")"
trap 'docker logs "$cid" >&2 || true; docker rm -f "$cid" >/dev/null' EXIT
port="$(docker port "$cid" 8080/tcp | head -n 1 | sed 's/.*://')"
base="http://127.0.0.1:${port}"

for _ in $(seq 30); do
    curl -s -o /dev/null "$base/" && break
    sleep 1
done

status() { curl -s -o /dev/null -w '%{http_code}' "$base$1" || true; }
[ "$(status /)" = 200 ] || { echo "the page did not answer" >&2; exit 1; }
[ "$(status /style.css)" = 200 ] || { echo "style.css did not answer" >&2; exit 1; }
[ "$(status /assets/mark.svg)" = 200 ] || { echo "the mark did not answer" >&2; exit 1; }
[ "$(status /assets/screenshots/instances-dark.png)" = 200 ] || { echo "a screenshot did not answer" >&2; exit 1; }
[ "$(status /assets/demo/poster.jpg)" = 200 ] || { echo "the demo poster did not answer" >&2; exit 1; }
[ "$(status /assets/social-card.png)" = 200 ] || { echo "the link-preview card did not answer" >&2; exit 1; }
[ "$(status /no-such-page)" = 404 ] || { echo "a missing path did not answer 404" >&2; exit 1; }

# Every response carries the security headers: the page, an asset and a 404 alike.
for path in / /assets/mark.svg /no-such-page; do
    headers="$(curl -s -D - -o /dev/null "$base$path" | tr -d '\r')"
    grep -qi "^content-security-policy: default-src 'none'" <<<"$headers" || { echo "no Content-Security-Policy on $path" >&2; exit 1; }
    grep -qi '^x-content-type-options: nosniff' <<<"$headers" || { echo "no X-Content-Type-Options on $path" >&2; exit 1; }
    grep -qi '^referrer-policy: no-referrer' <<<"$headers" || { echo "no Referrer-Policy on $path" >&2; exit 1; }
    grep -qi '^permissions-policy:' <<<"$headers" || { echo "no Permissions-Policy on $path" >&2; exit 1; }
    grep -qi '^server: nginx$' <<<"$headers" || { echo "the server header names a version on $path" >&2; exit 1; }
done
svg="$(curl -s -D - -o /dev/null "$base/assets/mark.svg" | tr -d '\r')"
grep -qi '^content-type: image/svg+xml' <<<"$svg" || { echo "the mark is not served as SVG" >&2; exit 1; }
grep -qi "^content-security-policy: .*media-src 'self'" <<<"$svg" || { echo "the policy does not allow the demo video" >&2; exit 1; }

# The demo video is served as MP4 and answers range requests, which Safari needs to play it.
video="$(curl -s -D - -o /dev/null -H 'Range: bytes=0-1023' "$base/assets/demo/demo.mp4" | tr -d '\r')"
grep -q '^HTTP/[0-9.]* 206' <<<"$video" || { echo "the demo video does not answer a range request" >&2; exit 1; }
grep -qi '^content-type: video/mp4' <<<"$video" || { echo "the demo video is not served as MP4" >&2; exit 1; }

# The page links its stylesheet by a versioned URL, so a cached copy never outlives a change (#253).
page="$(curl -s "$base/")"
css="$({ grep -oE '<link [^>]*>' <<<"$page" | grep -E 'rel="stylesheet"' |
    grep -oE 'href="style\.css\?v=[0-9a-f]{12}"' || true; } | head -n 1 | sed 's/^href="//; s/"$//')"
[ -n "$css" ] || { echo "the page does not link a versioned stylesheet" >&2; exit 1; }
[ "$(status "/$css")" = 200 ] || { echo "the versioned stylesheet did not answer" >&2; exit 1; }

# Matched in the page already read: grep -q stops at its first match, and under pipefail a curl
# still writing into a closed pipe would fail the check at random (#347).
grep -q '<h1 id="hero-title">Agentic ops for your media.</h1>' <<<"$page" ||
    { echo "the page is not MCParr's" >&2; exit 1; }
echo "site smoke test passed"
