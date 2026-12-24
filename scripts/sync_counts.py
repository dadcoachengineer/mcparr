"""Set the number of apps and tools that the README and the site state, from the registry.

    uv run python scripts/sync_counts.py [--check] [--root DIR]

Without an option it rewrites each stated count that is wrong and prints the files it changed.
``--check`` changes nothing and exits 1 when a count is wrong, or when a place no longer states its
count (its sentence was reworded: change ``PLACES`` below, and the tests follow). No network.

``PLACES`` is the one list of where the documents state a count. ``tests/test_docs_counts.py`` reads
it too, so the script and the test can't disagree about where to look.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from mcparr.kinds import KINDS
from mcparr.service import build_registry
from mcparr.tools.stack import StackSources

ROOT = Path(__file__).resolve().parent.parent

# The site's sentence names Sonarr, Radarr, qBittorrent and Plex, then counts the rest.
NAMED_ON_THE_SITE = 4


@dataclass(frozen=True)
class Place:
    """One sentence that states a count. Each named group of the pattern holds one number."""

    path: str
    pattern: re.Pattern[str]


def _place(path: str, pattern: str) -> Place:
    return Place(path, re.compile(pattern.replace(" ", r"\s+")))


# A space in a pattern matches any white space, so a sentence wrapped across lines still counts.
PLACES: tuple[Place, ...] = (
    _place("README.md", r"MCP server for (?P<apps>\d+) apps"),
    _place("README.md", r"MCParr has (?P<tools>\d+) tools across these (?P<apps>\d+) apps"),
    _place("site/index.html", r"(?P<apps>\d+) services, (?P<tools>\d+) tools"),
    _place("site/index.html", r"and (?P<others>\d+) other self-hosted"),
)


def expected_counts() -> dict[str, int]:
    """The counts the code gives: apps, tools, and the apps the site does not name."""
    registry = build_registry(KINDS, StackSources(instances=tuple, kinds=KINDS, messages=list))
    return {
        "apps": len(KINDS),
        "tools": len(registry.tools),
        "others": len(KINDS) - NAMED_ON_THE_SITE,
    }


@dataclass(frozen=True)
class Stated:
    """One number a document states: where, which count it is, and its value."""

    path: str
    name: str
    value: int
    span: tuple[int, int]


def find_stated(root: Path, place: Place) -> list[Stated]:
    """Every number the place states in its file (a sentence may occur more than once)."""
    text = (root / place.path).read_bytes().decode("utf-8")
    return [
        Stated(place.path, name, int(match[name]), match.span(name))
        for match in place.pattern.finditer(text)
        for name in place.pattern.groupindex
    ]


def problems(root: Path, counts: Mapping[str, int]) -> list[str]:
    """What is wrong in the documents: a place that states nothing, or a wrong number."""
    found: list[str] = []
    for place in PLACES:
        stated = find_stated(root, place)
        if not stated:
            found.append(f"{place.path}: no longer states {sorted(place.pattern.groupindex)}")
        found.extend(
            f"{item.path}: states {item.value} {item.name}, the code has {counts[item.name]}"
            for item in stated
            if item.value != counts[item.name]
        )
    return found


def sync(root: Path, counts: Mapping[str, int]) -> list[str]:
    """Write the right numbers. Returns the files changed; changes nothing if a place is missing."""
    missing = [p for p in problems(root, counts) if "no longer states" in p]
    if missing:
        raise LookupError("; ".join(missing))
    changed: list[str] = []
    for path in dict.fromkeys(place.path for place in PLACES):
        file = root / path
        text = file.read_bytes().decode("utf-8")
        edits = sorted(
            (item for place in PLACES if place.path == path for item in find_stated(root, place)),
            key=lambda item: item.span,
            reverse=True,
        )
        for item in edits:
            start, end = item.span
            text = text[:start] + str(counts[item.name]) + text[end:]
        if text != file.read_bytes().decode("utf-8"):
            file.write_bytes(text.encode("utf-8"))
            changed.append(path)
    return changed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    parser.add_argument("--check", action="store_true", help="change nothing; exit 1 if wrong")
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to read")
    args = parser.parse_args(argv)
    counts = expected_counts()
    wrong = problems(args.root, counts)
    if args.check:
        for line in wrong:
            sys.stderr.write(f"{line}\n")
        if not wrong:
            sys.stdout.write(f"counts are right: {counts['apps']} apps, {counts['tools']} tools\n")
        return 1 if wrong else 0
    try:
        changed = sync(args.root, counts)
    except LookupError as error:
        sys.stderr.write(f"nothing changed: {error}\n")
        return 1
    for path in changed:
        sys.stdout.write(f"updated {path}\n")
    sys.stdout.write(f"{counts['apps']} apps, {counts['tools']} tools\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
