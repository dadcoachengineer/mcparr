"""Say whether the merges since a reviewed head changed anything beyond what git itself merged.

    uv run python scripts/compare_changes.py OLD_HEAD NEW_HEAD [NEW_BASE]

A reviewer approved ``OLD_HEAD``. The author then merged a newer base into the branch, which gave
``NEW_HEAD``. ``NEW_BASE`` is that base, ``origin/main`` unless you name another. This walks the
first-parent line from ``NEW_HEAD`` back to ``OLD_HEAD``. For each merge on it:

- ``git show --remerge-diff`` merges the two parents again and shows how the commit differs from
  that result. Anything shown is what the reviewer must read: a hand-made conflict resolution, or
  an edit made in the merge. Git's own result includes what a merge driver in ``.gitattributes``
  does, even if it drops a side.
- Everything the merge brings in must be in ``NEW_BASE`` (``git rev-list M^2 ^M^1 ^NEW_BASE`` is
  empty), or an unreviewed side branch would pass. Commits that are not are listed.

``SAME`` (exit 0): every commit since ``OLD_HEAD`` is a merge with nothing beyond git's own and
nothing outside ``NEW_BASE``, or there is none. It is only as good as ``NEW_BASE``: for a base other
than ``origin/main`` the answer says which commit it measured against. ``DIFFERENT`` (exit 1): the
remerge diffs, the commits outside the base, and the commits that are not merges. ``CANNOT JUDGE``
(exit 1): ``OLD_HEAD`` is not on the first-parent line of ``NEW_HEAD`` (a rebase, or a merge the
other way round), ``NEW_BASE`` is missing, is not in ``NEW_HEAD``, is ``NEW_HEAD`` or a commit of
the branch since ``OLD_HEAD``, or holds ``OLD_HEAD`` (each would let a side branch pass as the
base), or git is older than 2.36, which added ``--remerge-diff``.

Git runs without the user's and the system's configuration files, with ``--no-textconv`` and
``--ignore-submodules=none``, so a setting can't hide a change. (``--remerge-diff`` ignores
``diff.external``; the tests show it.) A merge
that changes what code means while its lines stay as they were is not seen; the tests and the
review are for that. It changes nothing.
"""

from __future__ import annotations

import argparse
import os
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
    """One commit on the line: what it shows beyond git's own merge, and what it brought in."""

    commit: str
    subject: str
    is_merge: bool
    shown: str
    outside: str  # commits a merge brought in that are not in the new base


DEFAULT_BASE = "origin/main"


def _run(*args: str) -> subprocess.CompletedProcess[bytes]:
    """Git, run without the user's or the system's configuration files."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        check=False,
        env=env,
    )


def _git(*args: str) -> bytes:
    result = _run(*args)
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise CannotJudge(f"git {' '.join(args)}: {message}")
    return result.stdout


def check_git_version() -> None:
    found = re.search(r"(\d+)\.(\d+)", _git("--version").decode("utf-8", "replace"))
    if found is None or (int(found[1]), int(found[2])) < MINIMUM_GIT:
        needed = ".".join(map(str, MINIMUM_GIT))
        raise CannotJudge(f"git {needed} or later is needed for --remerge-diff")


def steps_since(old_head: str, new_head: str, new_base: str) -> tuple[list[Step], str]:
    """The first-parent commits after ``old_head`` to ``new_head``, oldest first, and the base."""
    old, new, base = (
        _git("rev-parse", "--verify", f"{name}^{{commit}}").decode().strip()
        for name in (old_head, new_head, new_base)
    )
    if _run("merge-base", "--is-ancestor", base, new).returncode != 0:
        raise CannotJudge("NEW_BASE is not part of NEW_HEAD")
    line = _git("rev-list", "--first-parent", "--reverse", new).decode().split()
    if old not in line:
        raise CannotJudge("OLD_HEAD is not on the first-parent line of NEW_HEAD (a rebase?)")
    since = line[line.index(old) + 1 :]
    if base in since:
        raise CannotJudge("NEW_BASE is NEW_HEAD, or a commit of the branch since OLD_HEAD")
    if _run("merge-base", "--is-ancestor", old, base).returncode == 0:
        raise CannotJudge("NEW_BASE holds OLD_HEAD, so it is the branch, not a base")
    found: list[Step] = []
    for commit in since:
        parents = _git("rev-list", "--parents", "-n", "1", commit).decode().split()[1:]
        subject = _git("show", "-s", "--format=%s", commit).decode("utf-8", "replace").strip()
        shown = b""
        outside = b""
        if len(parents) > 1:
            shown = _git(
                "show", "--remerge-diff", "--format=", "--no-textconv",
                "--ignore-submodules=none", commit,
            )  # fmt: skip
            outside = _git(
                "rev-list", "--format=%h %s", "--no-commit-header",
                *parents[1:], f"^{parents[0]}", f"^{base}",
            )  # fmt: skip
        found.append(
            Step(
                commit,
                subject,
                len(parents) > 1,
                shown.decode("utf-8", "replace"),
                outside.decode("utf-8", "replace"),
            )
        )
    return found, base


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("old_head", help="the head that was reviewed")
    parser.add_argument("new_head", help="the head after a newer base was merged in")
    parser.add_argument(
        "new_base", nargs="?", default=DEFAULT_BASE, help=f"the base (default {DEFAULT_BASE})"
    )
    args = parser.parse_args(argv)
    try:
        check_git_version()
        steps, base = steps_since(args.old_head, args.new_head, args.new_base)
        default = _run("rev-parse", "--verify", f"{DEFAULT_BASE}^{{commit}}")
        usual = default.stdout.decode().strip() if default.returncode == 0 else ""
    except CannotJudge as reason:
        sys.stdout.write(f"CANNOT JUDGE: {reason}\n")
        return 1
    merges = [step for step in steps if step.is_merge]
    odd = [
        step for step in steps if not step.is_merge or step.shown.strip() or step.outside.strip()
    ]
    if not odd:
        which = ""
        if base != usual:
            which = f", measured against {base[:10]}, which isn't {DEFAULT_BASE}"
        count = f"{len(merges)} merge(s) since OLD_HEAD, none beyond git's own"
        sys.stdout.write(f"SAME{which}: {count}\n")
        return 0
    sys.stdout.write("DIFFERENT\n")
    for step in odd:
        kind = "merge with changes of its own" if step.is_merge else "a commit that is not a merge"
        sys.stdout.write(f"\n{step.commit[:10]} {step.subject}: {kind}\n")
        if step.outside.strip():
            sys.stdout.write("brought in, and not in NEW_BASE (nobody reviewed these):\n")
            sys.stdout.write("".join(f"  {line}\n" for line in step.outside.splitlines()))
        sys.stdout.write(step.shown)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
