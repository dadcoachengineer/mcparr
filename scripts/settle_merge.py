"""Settle the merge conflicts that most pull requests here run into, and only those.

    git merge main              # stops with conflicts
    uv run python scripts/settle_merge.py [--dry-run] [FILE...]

Run it from any folder of the repository during a merge. It reads the files git lists as
conflicted (or the FILE arguments), settles each hunk it is certain about, and prints one line per
file: ``settled`` or ``left`` with the reason. A file is written only when every hunk in it is
settled, so a file it can't finish is not touched, and nothing is ever staged or committed:
read ``git diff`` and ``git add`` the files yourself.

What it settles, in Markdown files (``*.md``) only:

- both sides only added list items or table rows: both are kept, ours first, once each if they are
  the same;
- both sides changed lines of a table, each a different row: each row takes the side that
  changed it;
- ``CHANGELOG.md``: both sides added entries (the same rule), an entry that one side reworded and
  the other moved (the reworded text goes to the new place, only if the base and the side that
  moved it each hold that entry exactly once), and exactly one ``## Unreleased`` heading at the
  end;
- a count of apps or tools that both sides changed in a place ``sync_counts.py`` knows, when
  those counts are all that differs: it takes theirs and says to run ``sync_counts.py``, which
  sets them from the code.

Anything else is left: both sides changed the same row or entry, a hunk that is not a list or a
table, a file that is not Markdown, a conflict with no markers (a deleted or renamed file).

Markers: diff3 style (with a ``|||||||`` base section) is read as it is. Plain markers have no base,
so the base comes from git's index (``git show :1:FILE``), the conflict is rebuilt from the index
with ``git merge-file --diff3``, and the file is used only if that rebuild has the same hunks as
the file. If it doesn't (the file was edited, or another conflict style cut the hunks differently),
the file is left; ``git config merge.conflictStyle diff3`` and then
``git checkout --merge --conflict=diff3 -- FILE`` (which drops edits in that file) bring back the
full markers.

Limits: ours-then-theirs is the order of items both sides added at the same place, which is right
for lists without an order, and a list that was sorted before the merge is left if the result would
not be. Exit code 0 when every file was settled (or none was conflicted), 1 when one was left.
"""

from __future__ import annotations

import argparse
import difflib
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

try:  # the count places live with the script that sets the counts
    from sync_counts import PLACES
except ImportError:  # pragma: no cover - without the project installed, counts are left
    PLACES = ()

CHANGELOG = "CHANGELOG.md"
UNRELEASED = "## Unreleased"
MARKER_LENGTH = 7


class Left(Exception):
    """The file can't be settled with certainty; the message says why."""


@dataclass
class Hunk:
    """One conflict: the lines of each side, and of the base (None for plain markers)."""

    ours: list[str]
    base: list[str] | None
    theirs: list[str]
    line: int = 0
    before: list[str] = field(default_factory=list)  # the list lines just above the hunk
    after: list[str] = field(default_factory=list)  # and just below it
    sealed: bool = False  # the "=======" line was read, so what follows is theirs


@dataclass
class Resolution:
    lines: list[str]
    rule: str
    move: tuple[list[str], list[str], bool] | None = None  # old, reworded, other side is theirs


def _marker(line: str) -> str:
    """The marker a line is ('<', '|', '=', '>'), or ''."""
    bare = line.rstrip("\r\n")
    for char in "<|>":
        mark = char * MARKER_LENGTH
        if bare == mark or bare.startswith(mark + " "):
            return char
    return "=" if bare == "=" * MARKER_LENGTH else ""


def parse(text: str) -> list[str | Hunk] | None:
    """The text as clean runs and hunks, or None if the markers are not well formed."""
    parts: list[str | Hunk] = []
    clean: list[str] = []
    current: Hunk | None = None
    for number, line in enumerate(text.splitlines(keepends=True), start=1):
        mark = _marker(line)
        if current is None:
            if mark == "<":
                parts.append("".join(clean))
                clean = []
                current = Hunk([], None, [], number)
            elif mark:
                return None
            else:
                clean.append(line)
            continue
        if mark == "|" and current.base is None and not current.sealed:
            current.base = []
        elif mark == "=" and not current.sealed:
            current.sealed = True
        elif mark == ">" and current.sealed:
            parts.append(current)
            current = None
        elif mark:
            return None
        elif current.sealed:
            current.theirs.append(line)
        elif current.base is not None:
            current.base.append(line)
        else:
            current.ours.append(line)
    if current is not None:
        return None
    parts.append("".join(clean))
    return [part for part in parts if part != ""]


def _is_row(line: str) -> bool:
    return line.lstrip().startswith("|")


def _items(lines: list[str], changelog: bool) -> list[str] | None:
    """The list items (or table rows) of a side, each as its text, or None if it is not a list."""
    if lines and all(_is_row(line) for line in lines):
        return list(lines)
    found: list[list[str]] = []
    for line in lines:
        heading = changelog and line.rstrip() == UNRELEASED
        if line.startswith(("- ", "* ")) or heading:
            found.append([line])
        elif found and (not line.strip() or line[0] in " \t"):
            found[-1].append(line)
        else:
            return None
    return ["".join(item) for item in found]


def _inserts(base: list[str], new: list[str]) -> dict[int, list[str]] | None:
    """What ``new`` inserts into ``base``, by place; None if it changes or removes anything."""
    found: dict[int, list[str]] = {}
    matcher = difflib.SequenceMatcher(None, base, new, autojunk=False)
    for tag, i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "insert":
            found[i1] = new[j1:j2]
        elif tag != "equal":
            return None
    return found


def _run(text: str, *, last: bool) -> list[str]:
    """The list lines at the end (or the start) of a clean text, up to the first other line."""
    lines = text.splitlines(keepends=True)
    taken: list[str] = []
    for line in reversed(lines) if last else lines:
        if not line.strip() or not (_is_row(line) or line.startswith(("- ", "* ", " ", "\t"))):
            break
        taken.append(line)
    return taken[::-1] if last else taken


def _sorted(items: list[str]) -> bool:
    return items == sorted(items, key=str.casefold)


def _rule_trivial(hunk: Hunk, base: list[str], _name: str) -> Resolution | None:
    if hunk.ours == hunk.theirs:
        return Resolution(hunk.ours, "both sides the same")
    if hunk.ours == base:
        return Resolution(hunk.theirs, "only theirs changed")
    if hunk.theirs == base:
        return Resolution(hunk.ours, "only ours changed")
    return None


def _blank_counts(name: str, text: str) -> tuple[str, int]:
    """The text with each count a place of the file states blanked, and how many it blanked."""
    blanked = 0
    for place in PLACES:
        if place.path != name:
            continue
        pieces: list[str] = []
        end = 0
        for match in place.pattern.finditer(text):
            blanked += 1
            for lo, hi in sorted(match.span(group) for group in place.pattern.groupindex):
                pieces += [text[end:lo], "#"]
                end = hi
        text = "".join(pieces) + text[end:]
    return text, blanked


def _rule_counts(hunk: Hunk, base: list[str], name: str) -> Resolution | None:
    """Only the counts a place states differ: theirs is taken, and sync_counts.py sets them."""
    blanked = [_blank_counts(name, "".join(side)) for side in (hunk.ours, base, hunk.theirs)]
    if all(count for _, count in blanked) and len({text for text, _ in blanked}) == 1:
        return Resolution(hunk.theirs, "counts: took theirs, run sync_counts.py")
    return None


def _rule_rows(hunk: Hunk, base: list[str], _name: str) -> Resolution | None:
    sides = (hunk.ours, base, hunk.theirs)
    if not (len(hunk.ours) == len(base) == len(hunk.theirs) and base):
        return None
    if not all(_is_row(line) for side in sides for line in side):
        return None
    lines: list[str] = []
    for ours, old, theirs in zip(hunk.ours, base, hunk.theirs, strict=True):
        if ours in (old, theirs):
            lines.append(theirs)
        elif theirs == old:
            lines.append(ours)
        else:
            return None
    return Resolution(lines, "table rows: each row from the side that changed it")


def _rule_added_items(hunk: Hunk, base: list[str], name: str) -> Resolution | None:
    changelog = name == CHANGELOG
    old, ours, theirs = (_items(side, changelog) for side in (base, hunk.ours, hunk.theirs))
    if old is None or ours is None or theirs is None:
        return None
    if any(side and not side[-1].endswith("\n") for side in (ours, theirs)):
        return None
    gained = [_inserts(old, side) for side in (ours, theirs)]
    if gained[0] is None or gained[1] is None:
        return None
    merged: list[str] = []
    added: set[int] = set()
    for place in range(len(old) + 1):
        first = gained[0].get(place, [])
        for item in first + [i for i in gained[1].get(place, []) if i not in first]:
            added.add(len(merged))
            merged.append(item)
        if place < len(old):
            merged.append(old[place])
    if changelog:
        # Entries stand one after another here, so an entry that was last in its side's block
        # loses its blank line when another entry follows it.
        for index in added:
            if index + 1 < len(merged) and merged[index].startswith("- "):
                ending = "\r\n" if merged[index].endswith("\r\n") else "\n"
                merged[index] = merged[index].rstrip("\r\n") + ending
    else:
        around_old = _items(hunk.before, False) or []
        below = _items(hunk.after, False) or []
        before = around_old + old + below
        after = around_old + merged + below
        if len(before) >= 3 and _sorted(before) and not _sorted(after):
            return None
    kind = "table rows" if merged and _is_row(merged[0]) else "list items"
    lines = [line for item in merged for line in item.splitlines(keepends=True)]
    return Resolution(lines, f"both added {kind}")


def _rule_moved_entry(hunk: Hunk, base: list[str], name: str) -> Resolution | None:
    if name != CHANGELOG or not "".join(base).strip():
        return None
    if not base[0].startswith("- ") or _items(base, True) is None:
        return None
    for kept, gone, theirs_moved in (
        (hunk.ours, hunk.theirs, True),
        (hunk.theirs, hunk.ours, False),
    ):
        if not "".join(gone).strip() and "".join(kept).strip() and kept != base:
            if _items(kept, True) is None:
                return None
            move = (base, kept, theirs_moved)
            return Resolution([], "reworded entry that the other side moved", move)
    return None


RULES = (_rule_trivial, _rule_counts, _rule_rows, _rule_added_items, _rule_moved_entry)


def _find(lines: list[str], part: list[str]) -> list[int]:
    size = len(part)
    return [i for i in range(len(lines) - size + 1) if lines[i : i + size] == part]


def _one_heading(text: str) -> tuple[str, bool]:
    """The changelog with one Unreleased heading, all entries under it; and whether it changed."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.startswith("## ")]
    unreleased = [s for s in starts if lines[s].rstrip() == UNRELEASED]
    if len(unreleased) < 2:
        return text, False
    ends = {s: next((t for t in starts if t > s), len(lines)) for s in unreleased}
    if any(ends[a] != b for a, b in pairwise(unreleased)):
        raise Left("the '## Unreleased' headings are not next to each other")
    eol = "\r\n" if "\r\n" in text else "\n"
    bodies = ["".join(lines[s + 1 : ends[s]]).strip("\r\n") for s in unreleased]
    body = eol.join(part for part in bodies if part)
    tail = lines[ends[unreleased[-1]] :]
    head = lines[: unreleased[0]]
    block = [UNRELEASED + eol, eol] + ([body + eol, eol] if body else [])
    return "".join(head + block + tail), True


def settle_text(
    name: str, text: str, sides: tuple[str, str, str] | None = None
) -> tuple[str, list[str]]:
    """The settled text and what was done; raises ``Left`` if any part is uncertain.

    ``sides`` are the whole file as ours, base and theirs (git's index stages). A reworded entry
    that the other side moved is settled only with them: that side must hold the entry exactly
    once now, and the base exactly once, so a same-named entry of an old release can't be taken
    for the moved one.
    """
    parts = parse(text)
    if parts is None:
        raise Left("its conflict markers are not well formed")
    for index, part in enumerate(parts):
        if isinstance(part, Hunk):
            if index > 0 and isinstance(parts[index - 1], str):
                part.before = _run(str(parts[index - 1]), last=True)
            if index + 1 < len(parts) and isinstance(parts[index + 1], str):
                part.after = _run(str(parts[index + 1]), last=False)
    notes: list[str] = []
    out: list[str] = []
    moves: list[tuple[list[str], list[str], bool]] = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
            continue
        if part.base is None:
            raise Left("plain markers and no base to read")
        resolution = next(
            (r for rule in RULES if (r := rule(part, part.base, name)) is not None), None
        )
        if resolution is None:
            raise Left(f"the hunk at line {part.line} is not one it can settle")
        out.append("".join(resolution.lines))
        notes.append(resolution.rule)
        if resolution.move:
            moves.append(resolution.move)
    lines = "".join(out).splitlines(keepends=True)
    for old, new, theirs_moved in moves:
        if sides is None:
            raise Left("a moved entry can't be checked without the versions in git's index")
        other = sides[2] if theirs_moved else sides[0]
        holds = [len(_find(side.splitlines(keepends=True), old)) for side in (sides[1], other)]
        if holds != [1, 1]:
            raise Left("a reworded entry: the other side's copy is not the one moved from here")
        places = _find(lines, old)
        if len(places) != 1:
            raise Left("a reworded entry that the other side moved is not found once, as it was")
        lines[places[0] : places[0] + len(old)] = new
    result = "".join(lines)
    if name == CHANGELOG:
        result, merged = _one_heading(result)
        if merged:
            notes.append("one '## Unreleased' heading")
    if not notes:
        raise Left("no conflict markers")
    return result, notes


def _plain(parts: list[str | Hunk]) -> str:
    """The text with plain markers, each hunk cut to where ours and theirs differ.

    Git cuts a plain hunk to that, and keeps a diff3 hunk whole, so two renderings of the same
    conflict compare equal only after this.
    """
    out: list[str] = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
            continue
        ours, theirs = list(part.ours), list(part.theirs)
        head: list[str] = []
        while ours and theirs and ours[0] == theirs[0]:
            head.append(ours.pop(0))
            theirs.pop(0)
        tail: list[str] = []
        while ours and theirs and ours[-1] == theirs[-1]:
            tail.insert(0, ours.pop())
            theirs.pop()
        marked = ["<<<<<<<\n", *ours, "=======\n", *theirs, ">>>>>>>\n"] if ours or theirs else []
        out.extend([*head, *marked, *tail])
    return "".join(out)


class Repo:
    """Git, run in the repository's top folder."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=self.root,
            input=stdin,
            capture_output=True,
            check=False,
        )

    def conflicted(self) -> list[str]:
        done = self.git("diff", "--name-only", "--diff-filter=U", "-z")
        return [name for name in done.stdout.decode("utf-8", "replace").split("\0") if name]

    def stage(self, number: int, name: str) -> bytes | None:
        done = self.git("show", f":{number}:{name}")
        return done.stdout if done.returncode == 0 else None

    def with_base(self, name: str, text: str) -> str:
        """The file's text in diff3 style, rebuilt from the index if its markers are plain."""
        parts = parse(text)
        if parts is None:
            raise Left("its conflict markers are not well formed")
        hunks = [part for part in parts if isinstance(part, Hunk)]
        if all(hunk.base is not None for hunk in hunks):
            return text
        if any(hunk.base is not None for hunk in hunks):
            raise Left("its markers are partly plain, partly diff3")
        ours, theirs = self.stage(2, name), self.stage(3, name)
        if ours is None or theirs is None:
            raise Left("the index has no ours and theirs for it (a deleted or renamed file?)")
        base = self.stage(1, name) or b""
        with tempfile.TemporaryDirectory() as folder:
            files = []
            for label, content in (("ours", ours), ("base", base), ("theirs", theirs)):
                path = Path(folder) / label
                path.write_bytes(content)
                files.append(str(path))
            merged = self.git(
                "merge-file", "-p", "--diff3", "-L", "ours", "-L", "base", "-L", "theirs", *files
            )
        try:
            rebuilt = merged.stdout.decode("utf-8")
        except UnicodeDecodeError as error:
            raise Left("it can't be read as UTF-8 text") from error
        again = parse(rebuilt)
        if merged.returncode < 0 or merged.returncode == 255 or again is None:
            raise Left("git could not rebuild the conflict from the index")
        if _plain(again) != _plain(parts):
            raise Left(
                "its plain markers differ from the conflict git rebuilds from the index "
                "(edited, or another conflict style); see `merge.conflictStyle diff3`"
            )
        return rebuilt

    def sides(self, name: str) -> tuple[str, str, str] | None:
        """The file as ours, base and theirs from the index, or None if one is missing."""
        stages = [self.stage(number, name) for number in (2, 1, 3)]
        if any(stage is None for stage in stages):
            return None
        try:
            ours, base, theirs = (stage.decode("utf-8") for stage in stages if stage is not None)
        except UnicodeDecodeError:
            return None
        return ours, base, theirs


def _heading_files(repo: Repo) -> list[str]:
    file = repo.root / CHANGELOG
    if not file.is_file():
        return []
    count = sum(
        line.rstrip() == UNRELEASED
        for line in file.read_bytes().decode("utf-8", "replace").splitlines()
    )
    return [CHANGELOG] if count > 1 else []


def settle_file(repo: Repo, name: str, *, write: bool) -> list[str]:
    """Settle one file. Returns what was done; raises ``Left`` and leaves the file as it was."""
    if not name.endswith(".md"):
        raise Left("not a file type it knows (only Markdown)")
    path = repo.root / name
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Left(f"it can't be read as text ({type(error).__name__})") from error
    if "<<<<<<<" in text:
        text = repo.with_base(name, text)
    result, notes = settle_text(name, text, repo.sides(name))
    if write:
        path.write_bytes(result.encode("utf-8"))
    return notes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("files", nargs="*", help="files to settle (default: the conflicted ones)")
    parser.add_argument("-n", "--dry-run", action="store_true", help="say what would happen")
    args = parser.parse_args(argv)
    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if top.returncode != 0:
        sys.stderr.write("not inside a git repository\n")
        return 1
    repo = Repo(Path(top.stdout.strip()))
    if args.files:
        try:
            names = [
                str((Path.cwd() / name).resolve().relative_to(repo.root.resolve()))
                for name in args.files
            ]
        except ValueError:
            sys.stderr.write("a file is outside the repository\n")
            return 1
    else:
        names = repo.conflicted()
        names += [name for name in _heading_files(repo) if name not in names]
    if not names:
        sys.stdout.write("no conflicted files\n")
        return 0
    left = 0
    for name in names:
        try:
            notes = settle_file(repo, name, write=not args.dry_run)
        except Left as reason:
            left += 1
            sys.stdout.write(f"left    {name}: {reason}\n")
        else:
            verb = "would settle" if args.dry_run else "settled"
            sys.stdout.write(f"{verb} {name}: {'; '.join(notes)}\n")
    if not args.dry_run and left < len(names):
        sys.stdout.write("Nothing was staged or committed. Read `git diff`, then `git add` them.\n")
    return 1 if left else 0


if __name__ == "__main__":
    raise SystemExit(main())
