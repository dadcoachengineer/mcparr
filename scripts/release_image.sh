#!/usr/bin/env bash
# Build MCParr's release image for linux/amd64 and linux/arm64 with docker buildx. The image for
# this machine is built first and must pass scripts/smoke_container.sh and report VERSION; then
# both platforms are built. Only with IMAGE given are they pushed, as IMAGE:VERSION,
# IMAGE:MAJOR.MINOR and IMAGE:latest; the pushed index is then pulled by its digest and
# smoke-tested the same way, and the digest is written as `digest=...` to $GITHUB_OUTPUT (or to
# standard output). VERSION must be the version in pyproject.toml.
# The pushed image is smoke-tested for the runner's platform only. If that test fails, the tags are
# already pushed: the run stops before the attestation, PyPI and the GitHub Release. To recover,
# point :latest and :MAJOR.MINOR back at the previous release's digest (:VERSION stays on the
# failed image):
#   docker buildx imagetools create -t IMAGE:latest IMAGE@sha256:PREVIOUS
#   docker buildx imagetools create -t IMAGE:MAJOR.MINOR IMAGE@sha256:PREVIOUS
# Usage: scripts/release_image.sh VERSION [IMAGE]
set -euo pipefail

version="${1:?usage: release_image.sh VERSION [IMAGE]}"
image="${2:-}"
platforms="linux/amd64,linux/arm64"
source_url="https://github.com/dadcoachengineer/mcparr"
description="An MCP server for a self-hosted media stack, with changes off by default"

[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "'$version' is not MAJOR.MINOR.PATCH" >&2; exit 1; }
declared="$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml)"
[ "$declared" = "$version" ] || { echo "pyproject.toml says '$declared', not '$version'" >&2; exit 1; }

revision="$(git rev-parse HEAD)"
args=(
    --provenance=false
    --label "org.opencontainers.image.title=MCParr"
    --label "org.opencontainers.image.description=$description"
    --label "org.opencontainers.image.source=$source_url"
    --label "org.opencontainers.image.licenses=MIT"
    --label "org.opencontainers.image.version=$version"
    --label "org.opencontainers.image.revision=$revision"
    # The name the image is listed under in the MCP Registry, which checks it.
    --label "io.modelcontextprotocol.server.name=io.github.dadcoachengineer/mcparr"
)

docker buildx build "${args[@]}" --load -t mcparr:release .
scripts/smoke_container.sh mcparr:release
reported="$(docker run --rm mcparr:release --version)"
[ "$reported" = "mcparr $version" ] || { echo "the image reports '$reported'" >&2; exit 1; }

args+=(
    --platform "$platforms"
    --annotation "index:org.opencontainers.image.description=$description"
    --annotation "index:org.opencontainers.image.source=$source_url"
    --annotation "index:org.opencontainers.image.licenses=MIT"
)
if [ -z "$image" ]; then
    docker buildx build "${args[@]}" --output type=cacheonly .
    echo "built $platforms; nothing pushed"
    exit 0
fi

metadata="$(mktemp)"
trap 'rm -f "$metadata"' EXIT
docker buildx build "${args[@]}" --push --metadata-file "$metadata" \
    -t "$image:$version" -t "$image:${version%.*}" -t "$image:latest" .
digest="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["containerimage.digest"])' "$metadata")"
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "no image digest in the build's metadata" >&2; exit 1; }
docker pull -q "$image@$digest" >/dev/null
scripts/smoke_container.sh "$image@$digest"
reported="$(docker run --rm "$image@$digest" --version)"
[ "$reported" = "mcparr $version" ] || { echo "the pushed image reports '$reported'" >&2; exit 1; }
echo "digest=$digest" >> "${GITHUB_OUTPUT:-/dev/stdout}"
