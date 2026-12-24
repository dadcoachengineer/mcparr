"""Say whether a branch changes the same lines before and after another base was merged in.

    uv run python scripts/compare_changes.py OLD_BASE OLD_HEAD NEW_BASE NEW_HEAD

A reviewer approved ``OLD_HEAD`` against ``OLD_BASE``. The author then merged a newer base into
the branch. This compares what the branch itself changes in each state: the diff from the common
ancestor of base and head (``BASE...HEAD``) to the head. It compares, file by file, the lines the
diff adds and removes, in order, and not the line numbers or the unchanged lines around them.

The answer is ``SAME`` (exit 0), or ``DIFFERENT`` with the lines that are in only one of the two
diffs (exit 1). Run it in the repository; it reads git and changes nothing.

Limits: a file that is binary in either diff is named and counts as different, since its lines
can't be compared. A renamed file shows as removed and added, in both diffs alike. A change that is
the same text in another place of the file is the same here; look at the full diff for that.
"""

from __future__ import annotations

import argparse
import difflib
import subprocess
import sys
from collections.abc import Sequence

BINARY = "(binary file)"


def _git(*args: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["git", "-c", "core.quotepath=off", *args],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"git {' '.join(args)}: {result.stderr.decode('utf-8', 'replace').strip()}"
        )
    return result.stdout.decode("utf-8", "replace")


def changed_lines(base: str, head: str) -> dict[str, list[str]]:
    """File name to the lines the branch adds (``+text``) and removes (``-text``), in order."""
    span = f"{base}...{head}"
    names = _git("diff", "--no-renames", "--name-only", "-z", span).split("\0")
    lines: dict[str, list[str]] = {}
    for name in filter(None, names):
        text = _git("diff", "--no-renames", "--no-color", "--no-ext-diff", "-U0", span, "--", name)
        if "\n@@" not in text:
            lines[name] = [BINARY]
            continue
        body = text[text.index("\n@@") + 1 :].split("\n")
        lines[name] = [line for line in body if line[:1] in "+-" and line]
    return lines


def compare(
    before: dict[str, list[str]], after: dict[str, list[str]]
) -> dict[str, tuple[list[str], list[str]]]:
    """For each file that differs, the lines only in ``before`` and only in ``after``."""
    differing: dict[str, tuple[list[str], list[str]]] = {}
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name, []), after.get(name, [])
        if old == [BINARY] or new == [BINARY]:
            if old != new or old == [BINARY]:
                differing[name] = (old, new)
            continue
        only_old: list[str] = []
        only_new: list[str] = []
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, old, new, autojunk=False
        ).get_opcodes():
            if tag != "equal":
                only_old += old[i1:i2]
                only_new += new[j1:j2]
        if only_old or only_new:
            differing[name] = (only_old, only_new)
    return differing


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    for name in ("old_base", "old_head", "new_base", "new_head"):
        parser.add_argument(name)
    args = parser.parse_args(argv)
    before = changed_lines(args.old_base, args.old_head)
    after = changed_lines(args.new_base, args.new_head)
    differing = compare(before, after)
    if not differing:
        total = sum(len(lines) for lines in after.values())
        sys.stdout.write(f"SAME: {len(after)} files, {total} changed lines\n")
        return 0
    sys.stdout.write("DIFFERENT\n")
    for name, (only_old, only_new) in differing.items():
        sys.stdout.write(f"\n{name}\n")
        for line in only_old:
            sys.stdout.write(f"  before only: {line}\n")
        for line in only_new:
            sys.stdout.write(f"  after only:  {line}\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
