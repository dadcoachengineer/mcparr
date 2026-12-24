"""Say whether the merges since a reviewed head changed anything beyond what git itself merged.

    uv run python scripts/compare_changes.py OLD_HEAD NEW_HEAD

A reviewer approved ``OLD_HEAD``. The author then merged a newer base into the branch, which gave
``NEW_HEAD``. This walks the first-parent line from ``NEW_HEAD`` back to ``OLD_HEAD`` and, for each
merge on it, runs ``git show --remerge-diff``: git merges the two parents again by itself and
shows how the commit differs from that result. Nothing to show means the merge is git's own, so
the branch's change on the new base is the change that was reviewed. Anything shown is what the
reviewer must read: a hand-made conflict resolution, or an edit made in the merge.

``SAME`` (exit 0) means every commit since ``OLD_HEAD`` is a merge with an empty remerge diff, or
there is none. ``DIFFERENT`` (exit 1) lists the remerge diffs and the commits that are not merges,
which add their own changes. ``CANNOT JUDGE`` (exit 1) means ``OLD_HEAD`` is not on the first-parent
line of ``NEW_HEAD`` (a rebase, or a merge the other way round), or git is older than 2.36, which
added ``--remerge-diff``. Whether the merged code works is for the tests and the review. It reads
git and changes nothing.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass

MINIMUM_GIT = (2, 36)


class CannotJudge(Exception):
    """The question has no answer from the first-parent line."""


@dataclass(frozen=True)
class Step:
    """One commit on the line: its id, its subject, and what it shows beyond git's own merge."""

    commit: str
    subject: str
    is_merge: bool
    shown: str


def _git(*args: str) -> bytes:
    result = subprocess.run(  # noqa: S603
        ["git", "-c", "core.quotepath=off", *args],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise CannotJudge(f"git {' '.join(args)}: {message}")
    return result.stdout


def check_git_version() -> None:
    found = re.search(r"(\d+)\.(\d+)", _git("--version").decode("utf-8", "replace"))
    if found is None or (int(found[1]), int(found[2])) < MINIMUM_GIT:
        needed = ".".join(map(str, MINIMUM_GIT))
        raise CannotJudge(f"git {needed} or later is needed for --remerge-diff")


def steps_since(old_head: str, new_head: str) -> list[Step]:
    """The first-parent commits after ``old_head`` up to ``new_head``, oldest first."""
    old = _git("rev-parse", "--verify", f"{old_head}^{{commit}}").decode().strip()
    new = _git("rev-parse", "--verify", f"{new_head}^{{commit}}").decode().strip()
    line = _git("rev-list", "--first-parent", "--reverse", f"{new}").decode().split()
    if old not in line:
        raise CannotJudge("OLD_HEAD is not on the first-parent line of NEW_HEAD (a rebase?)")
    found: list[Step] = []
    for commit in line[line.index(old) + 1 :]:
        parents = _git("rev-list", "--parents", "-n", "1", commit).decode().split()[1:]
        subject = _git("show", "-s", "--format=%s", commit).decode("utf-8", "replace").strip()
        shown = b""
        if len(parents) > 1:
            shown = _git("show", "--remerge-diff", "--format=", "--no-ext-diff", commit)
        found.append(Step(commit, subject, len(parents) > 1, shown.decode("utf-8", "replace")))
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("old_head", help="the head that was reviewed")
    parser.add_argument("new_head", help="the head after a newer base was merged in")
    args = parser.parse_args(argv)
    try:
        check_git_version()
        steps = steps_since(args.old_head, args.new_head)
    except CannotJudge as reason:
        sys.stdout.write(f"CANNOT JUDGE: {reason}\n")
        return 1
    merges = [step for step in steps if step.is_merge]
    odd = [step for step in steps if not step.is_merge or step.shown.strip()]
    if not odd:
        sys.stdout.write(f"SAME: {len(merges)} merge(s) since OLD_HEAD, none beyond git's own\n")
        return 0
    sys.stdout.write("DIFFERENT\n")
    for step in odd:
        kind = "merge with changes of its own" if step.is_merge else "a commit that is not a merge"
        sys.stdout.write(f"\n{step.commit[:10]} {step.subject}: {kind}\n")
        sys.stdout.write(step.shown)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
