#!/usr/bin/env bash
# Print VERSION's section of CHANGELOG.md, without its heading: the notes of its GitHub Release. Fails
# if the section is missing or empty. Usage: scripts/release_notes.sh VERSION
set -euo pipefail

version="${1:?usage: release_notes.sh VERSION}"
notes="$(awk -v heading="## $version" '
    $0 == heading { inside = 1; next }
    inside && /^## / { exit }
    inside { print }
' CHANGELOG.md | sed -e '/./,$!d')"
[ -n "${notes//[[:space:]]/}" ] || { echo "CHANGELOG.md has no notes for $version" >&2; exit 1; }
printf '%s\n' "$notes"
