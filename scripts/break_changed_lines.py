"""List the breaks in changed lines that no test notices (#367). Run it by hand, never as a gate.

    uv run python scripts/break_changed_lines.py [--base REF] [--tests FILE...] [--limit N] [-j N]

It takes the Python lines under ``src/`` that the branch changes against ``--base`` (default
``origin/main``, the merge base of it and the working tree, so uncommitted lines count), breaks
each one in a small way, runs the tests that run that line, and prints each break that all of them
passed. A break is one of:

- a comparison (``==`` and ``!=``, ``<`` and ``<=``, ``in`` and ``not in``, ``is`` and
  ``is not``), ``and`` and ``or``, ``not x`` as ``x``, ``+`` and ``-``, ``True`` and ``False``, a
  number plus one;
- a ``return`` of something as ``return None``, and a call on a line of its own dropped;
- an ``if`` that is always or never taken, ``break`` and ``continue`` exchanged;
- a part of a regular expression, in a raw string or one that holds ``(?``: a quantifier dropped
  or exchanged (``+`` and ``*``), a bound of ``{m,n}``, a class negated (``[^``) or one range of
  it dropped, ``\\d`` ``\\s`` ``\\w`` ``\\b`` exchanged or dropped, a look-around turned round, an
  alternative dropped, an anchor dropped, ``(?i)`` dropped. Strings that a module holds at its
  top level (a compiled pattern) are broken too.

The tests run in a copy of the repository made for the run (the files git lists, uncommitted ones
included), never in yours: nothing of your working tree is written, and nothing is added to the
repository. The copy first runs the suite once under coverage, with a context for each test, to
learn which tests run each line (``--tests`` limits that run); a break is then judged by those
tests alone. A line that no test runs is listed as such. Each run of the tests has a bytecode
folder of its own and writes none, so a ``.pyc`` file of an earlier break (a change of the same
size in the same second) never stands for the new source. A break that makes the code fail to
import is counted as invalid, and one that hangs as noticed.

What the list means: a listed break is one that the tests named for it all passed. It may be a
test that is missing, or a break that changes nothing (``x + 0``, a bound that is never reached).
Only a person can tell; read each. An empty list means that these breaks, in these lines, were
noticed, not that the lines are right. A test that is flaky makes a break look noticed.
"""

from __future__ import annotations

import argparse
import ast
import io
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tokenize
from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

DEFAULT_BASE = "origin/main"
MAX_FILE_BYTES = 5_000_000
STATUSES = ("noticed", "not noticed", "not run", "invalid", "timeout")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Break:
    """One change of one place: bytes ``start:end`` of the file become ``after``."""

    path: str
    line: int
    end_line: int
    kind: str
    start: int
    end: int
    before: str
    after: str


# --- the changed lines -------------------------------------------------------------------------


def changed_lines(diff: str) -> dict[str, set[int]]:
    """The new line numbers of each file in the output of ``git diff -U0``."""
    found: dict[str, set[int]] = {}
    current: str | None = None
    for row in diff.splitlines():
        if row.startswith("+++ "):
            name = row[4:]
            current = name[2:] if name.startswith("b/") else None
            if current is not None:
                found.setdefault(current, set())
        elif current is not None and (hunk := HUNK.match(row)):
            start, count = int(hunk.group(1)), int(hunk.group(2) if hunk.group(2) else 1)
            found[current].update(range(start, start + count))
    return {path: lines for path, lines in found.items() if lines}


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", "-C", str(root), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    )
    if done.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def lines_changed_since(root: Path, base: str) -> dict[str, set[int]]:
    """The changed lines of ``src/**/*.py`` between the merge base of ``base`` and the working
    tree, new files included."""
    _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    merge_base = _git(root, "merge-base", base, "HEAD").strip()
    diff = _git(root, "diff", "-U0", "--no-color", "--no-ext-diff", merge_base, "--", "src")
    found = changed_lines(diff)
    for name in _git(root, "ls-files", "--others", "--exclude-standard", "--", "src").splitlines():
        count = len((root / name).read_text("utf-8").splitlines())
        found.setdefault(name, set()).update(range(1, count + 1))
    return {p: ls for p, ls in sorted(found.items()) if p.endswith(".py")}


# --- the breaks ---------------------------------------------------------------------------------

_SWAPS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}
_ARITH: dict[type[ast.operator], type[ast.operator]] = {ast.Add: ast.Sub, ast.Sub: ast.Add}


class _Offsets:
    """Byte offsets of ``(line, utf-8 column)`` positions in a source."""

    def __init__(self, source: bytes) -> None:
        self.starts = [0]
        for at, byte in enumerate(source):
            if byte == 10:
                self.starts.append(at + 1)

    def at(self, line: int, column: int) -> int:
        return self.starts[line - 1] + column


def _span(node: ast.AST, offsets: _Offsets) -> tuple[int, int]:
    line, end_line = getattr(node, "lineno"), getattr(node, "end_lineno")  # noqa: B009
    col, end_col = getattr(node, "col_offset"), getattr(node, "end_col_offset")  # noqa: B009
    return offsets.at(line, col), offsets.at(end_line, end_col)


def _node_breaks(tree: ast.AST, source: bytes, lines: set[int], path: str) -> Iterator[Break]:
    offsets = _Offsets(source)

    def make(node: ast.AST, kind: str, replacement: ast.AST | str) -> Break | None:
        start, end = _span(node, offsets)
        after = replacement if isinstance(replacement, str) else ast.unparse(replacement)
        before = source[start:end].decode()
        if isinstance(replacement, (ast.Compare, ast.BoolOp, ast.BinOp, ast.UnaryOp)):
            after = f"({after})"
        if after == before:
            return None
        end_line = getattr(node, "end_lineno")  # noqa: B009
        return Break(path, getattr(node, "lineno"), end_line, kind, start, end, before, after)  # noqa: B009

    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if line is None or line not in lines:
            continue
        if isinstance(node, ast.Compare):
            for index, op in enumerate(node.ops):
                copy = _copy_of(node)
                if type(op) in _SWAPS and isinstance(copy, ast.Compare):
                    copy.ops[index] = _SWAPS[type(op)]()
                    yield from _found(make(node, f"compare {_name(op)}", copy))
        elif isinstance(node, ast.BoolOp):
            copy = _copy_of(node)
            if isinstance(copy, ast.BoolOp):
                copy.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
                word = "and to or" if isinstance(node.op, ast.And) else "or to and"
                yield from _found(make(node, word, copy))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            yield from _found(make(node, "not dropped", node.operand))
        elif isinstance(node, ast.BinOp) and type(node.op) in _ARITH:
            copy = _copy_of(node)
            if isinstance(copy, ast.BinOp):
                copy.op = _ARITH[type(node.op)]()
                yield from _found(make(node, "plus and minus", copy))
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            yield from _found(make(node, "boolean", repr(not node.value)))
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int)
            and not isinstance(node.value, bool)
        ):
            yield from _found(make(node, "number plus one", str(node.value + 1)))
        elif (
            isinstance(node, ast.Return)
            and node.value is not None
            and not (isinstance(node.value, ast.Constant) and node.value.value is None)
        ):
            yield from _found(make(node, "return None", "return None"))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            yield from _found(make(node, "call dropped", "pass"))
        elif isinstance(node, ast.If):
            test_start, test_end = _span(node.test, offsets)
            written = source[test_start:test_end].decode()
            for kind, value in (("if never", "False"), ("if always", "True")):
                if written != value:
                    end_line = node.test.end_lineno or node.lineno
                    yield Break(
                        path, node.lineno, end_line, kind, test_start, test_end, written, value
                    )
        elif isinstance(node, ast.Break):
            yield from _found(make(node, "break to continue", "continue"))
        elif isinstance(node, ast.Continue):
            yield from _found(make(node, "continue to break", "break"))


def _found(broken: Break | None) -> Iterator[Break]:
    if broken is not None:
        yield broken


def _copy_of(node: ast.expr) -> ast.expr:
    return ast.parse(ast.unparse(node), mode="eval").body


def _name(op: ast.cmpop) -> str:
    return type(op).__name__.lower()


# --- a part of a regular expression -------------------------------------------------------------

_ESCAPE_SWAPS = {"d": "D", "D": "d", "s": "S", "S": "s", "w": "W", "W": "w"}


def regex_variants(body: str) -> list[tuple[str, str]]:
    """The breaks of a regular expression's text: ``(kind, new body)``. It reads the text as
    written, with ``\\`` escapes, character classes and groups, and knows nothing of an f-string's
    ``{}``: a break that makes the pattern invalid is found out when the code is imported."""
    out: list[tuple[str, str]] = []
    n = len(body)
    i = 0
    in_class = False
    class_start = 0
    depth = 0
    bars: list[tuple[int, int]] = []  # (position of "|", depth)
    stack_open: list[int] = []
    while i < n:
        c = body[i]
        if c == "\\" and i + 1 < n:
            e = body[i + 1]
            if not in_class or e in "dDsSwW":
                if e in _ESCAPE_SWAPS:
                    out.append(
                        (
                            f"\\{e} to \\{_ESCAPE_SWAPS[e]}",
                            body[:i] + "\\" + _ESCAPE_SWAPS[e] + body[i + 2 :],
                        )
                    )
                elif e == "b" and not in_class:
                    out.append(("\\b dropped", body[:i] + body[i + 2 :]))
            i += 2
            continue
        if in_class:
            if c == "]" and i > class_start + 1:
                in_class = False
                out.extend(_class_variants(body, class_start, i))
            i += 1
            continue
        if c == "[":
            in_class, class_start = True, i
            if body[i + 1 : i + 2] == "^":
                out.append(("class not negated", body[: i + 1] + body[i + 2 :]))
            else:
                out.append(("class negated", body[: i + 1] + "^" + body[i + 1 :]))
            i += 1
            continue
        if c == "(":
            stack_open.append(i)
            depth += 1
            for before, after, kind in (
                ("(?=", "(?!", "lookahead turned"), ("(?!", "(?=", "lookahead turned"),
                ("(?<=", "(?<!", "lookbehind turned"), ("(?<!", "(?<=", "lookbehind turned"),
            ):  # fmt: skip
                if body.startswith(before, i):
                    out.append((kind, body[:i] + after + body[i + len(before) :]))
            if body.startswith("(?i)", i):
                out.append(("(?i) dropped", body[:i] + body[i + 4 :]))
            if body.startswith("(?i:", i):
                out.append(("(?i: dropped", body[:i] + "(?:" + body[i + 4 :]))
        elif c == ")":
            depth -= 1
            if stack_open:
                opened = stack_open.pop()
                if re.match(r"\(\?<?[=!]", body[opened:]):
                    out.append(("look-around removed", body[:opened] + body[i + 1 :]))
        elif c == "|":
            bars.append((i, depth))
        elif c in "+*?" and i > 0 and body[i - 1] != "(":
            # A quantifier and its suffix (``+``, ``++``, ``+?``, ``*+``, ``??``) are one thing.
            token = c + (body[i + 1] if body[i + 1 : i + 2] in ("+", "?") else "")
            out.extend(_quantifier_variants(body, i, token))
            i += len(token)
            continue
        elif c == "{":
            found = re.match(r"\{(\d+)(?:,(\d*))?\}", body[i:])
            if found:
                low = int(found.group(1))
                high = found.group(2)
                text = found.group(0)
                if high is None:
                    new = f"{{{low + 1}}}"
                elif high == "":
                    new = f"{{{low + 1},}}"
                elif int(high) > low:
                    new = f"{{{low},{int(high) - 1}}}"
                else:
                    new = f"{{{low + 1},{high}}}"
                out.append((f"bound {text} to {new}", body[:i] + new + body[i + len(text) :]))
                if low > 0:
                    out.append(
                        (
                            f"bound {text} to {{{low - 1}}}",
                            body[:i] + f"{{{low - 1}}}" + body[i + len(text) :],
                        )
                    )
                i += len(text)
                suffix = body[i : i + 1]
                if suffix in ("+", "?"):
                    kind = "possessive to greedy" if suffix == "+" else "lazy to greedy"
                    out.append((f"{text}{suffix}: {kind}", body[:i] + body[i + 1 :]))
                    i += 1
                continue
        elif c in "^$" and depth >= 0 and body[i - 1 : i] != "[":
            out.append((f"anchor {c} dropped", body[:i] + body[i + 1 :]))
        i += 1
    out.extend(_alternative_variants(body, bars))
    seen: set[str] = set()
    unique = []
    for kind, new in out:
        if new != body and new not in seen:
            seen.add(new)
            unique.append((kind, new))
    return unique


def _quantifier_variants(body: str, at: int, token: str) -> list[tuple[str, str]]:
    """The breaks of the quantifier ``token`` at ``body[at]`` that still compile: it dropped, its
    count changed (``+`` and ``*``), and its suffix taken off (possessive or lazy to greedy)."""
    end = at + len(token)
    out = [(f"quantifier {token} dropped", body[:at] + body[end:])]
    base, suffix = token[0], token[1:]
    other = {"+": "*", "*": "+"}.get(base)
    if other:
        out.append((f"{base} to {other}", body[:at] + other + suffix + body[end:]))
    if suffix:
        kind = "possessive to greedy" if suffix == "+" else "lazy to greedy"
        out.append((f"{token}: {kind}", body[:at] + base + body[end:]))
    return out


def _class_variants(body: str, start: int, end: int) -> list[tuple[str, str]]:
    """Each range or character of the class ``body[start:end+1]`` dropped, while 2 are left."""
    inner_start = start + 1 + (1 if body[start + 1 : start + 2] == "^" else 0)
    items = re.findall(r"\\.|.-.|.", body[inner_start:end], flags=re.S)
    if len(items) < 3:
        return []
    out = []
    at = inner_start
    for item in items:
        if ("-" in item and len(item) == 3) or len(item) >= 2:
            out.append((f"class item {item} dropped", body[:at] + body[at + len(item) :]))
        at += len(item)
    return out[:6]


def _alternative_variants(body: str, bars: list[tuple[int, int]]) -> list[tuple[str, str]]:
    out = []
    for at, depth in bars:
        j, level, in_class = at + 1, depth, False
        while j < len(body):
            ch = body[j]
            if ch == "\\":
                j += 2
                continue
            if in_class:
                in_class = ch != "]"
            elif ch == "[":
                in_class = True
            elif ch == "(":
                level += 1
            elif ch == ")":
                if level == depth:
                    break
                level -= 1
            elif ch == "|" and level == depth:
                break
            j += 1
        out.append(("alternative dropped", body[:at] + body[j:]))
    return out[:6]


def _regex_breaks(source: bytes, lines: set[int], path: str) -> Iterator[Break]:
    """Breaks in the strings of changed lines that read as a regular expression: a raw string, or
    one that holds ``(?``. An f-string is read piece by piece, between its ``{}``."""
    offsets = _Offsets(source)
    text = source.decode()
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError):
        return
    line_bytes = [ln.encode() for ln in text.splitlines(keepends=True)]
    raw_prefix: list[bool] = []
    for tok in tokens:
        if tok.type == tokenize.FSTRING_START:
            raw_prefix.append("r" in tok.string.lower())
        elif tok.type == tokenize.FSTRING_END and raw_prefix:
            raw_prefix.pop()
        elif tok.type == tokenize.FSTRING_MIDDLE:
            body, raw = tok.string, bool(raw_prefix and raw_prefix[-1])
            # An f-string middle holds ``{{`` for ``{`` as written: leave those alone.
            if (
                tok.start[0] in lines
                and tok.start[0] == tok.end[0]
                and _looks_like_regex(body, raw)
            ):
                yield from _regex_token(tok, body, line_bytes, offsets, path)
        elif tok.type == tokenize.STRING:
            prefix = re.match(r"[A-Za-z]*", tok.string)
            letters = prefix.group() if prefix else ""
            raw = "r" in letters.lower()
            quote = tok.string[len(letters) :]
            width = 3 if quote[:3] in ('"""', "'''") else 1
            body = quote[width:-width]
            if (
                tok.start[0] in lines
                and tok.start[0] == tok.end[0]
                and _looks_like_regex(body, raw)
            ):
                shifted = tokenize.TokenInfo(
                    tok.type, body, (tok.start[0], tok.start[1] + len(letters) + width),
                    tok.end, tok.line,
                )  # fmt: skip
                yield from _regex_token(shifted, body, line_bytes, offsets, path)


def _compiles(pattern: str) -> bool:
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


def _looks_like_regex(body: str, raw: bool) -> bool:
    if "(?" in body:
        return True
    return raw and re.search(r"\\[dswbDSWB]|\[\^?[^\]]|[+*?]|\{\d", body) is not None


def _regex_token(
    tok: tokenize.TokenInfo,
    body: str,
    line_bytes: list[bytes],
    offsets: _Offsets,
    path: str,
) -> Iterator[Break]:
    row, col = tok.start
    byte_col = len(tok.line[:col].encode()) if tok.type == tokenize.FSTRING_MIDDLE else None
    if byte_col is None:
        byte_col = len(line_bytes[row - 1].decode()[:col].encode())
    start = offsets.at(row, byte_col)
    end = start + len(body.encode())
    for kind, new in regex_variants(body):
        if not new or (tok.type == tokenize.STRING and not _compiles(new)):
            continue
        yield Break(path, row, row, f"regex: {kind}", start, end, body, new)


def find_breaks(path: str, source: bytes, lines: set[int]) -> list[Break]:
    """Every break of ``source`` in ``lines``, as :func:`_node_breaks` and :func:`_regex_breaks`
    find them, in the order of the file."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found = [*_node_breaks(tree, source, lines, path), *_regex_breaks(source, lines, path)]
    unique = {(b.start, b.end, b.after, b.kind): b for b in found}
    return sorted(unique.values(), key=lambda b: (b.line, b.start, b.kind, b.after))


# --- the run ------------------------------------------------------------------------------------


def _copy_tree(root: Path, target: Path) -> None:
    """The files git lists (tracked, and untracked but not ignored) into ``target``."""
    listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for name in listed.split("\0"):
        if not name:
            continue
        source = root / name
        if "__pycache__" in source.parts or source.suffix in (".pyc", ".pyo"):
            continue
        if not source.is_file() or source.stat().st_size > MAX_FILE_BYTES:
            continue
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def _clear_caches(tree: Path) -> None:
    for folder in tree.rglob("__pycache__"):
        shutil.rmtree(folder, ignore_errors=True)


@dataclass
class Outcome:
    broken: Break
    status: str  # "noticed", "not noticed", "not run", "invalid", "timeout"
    seconds: float


def _environment(tree: Path, cache: Path) -> dict[str, str]:
    """The environment of a run of the tests: the copy's ``src`` first, no bytecode written, and
    the bytecode that Python would read from a folder of this run alone."""
    return {
        **os.environ,
        "PYTHONPATH": str(tree / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPYCACHEPREFIX": str(cache),
        "PYTHONHASHSEED": "0",
    }


def _pytest(
    python: str, tree: Path, args: Sequence[str], cache: Path, timeout: int
) -> tuple[str, int]:
    """``(status, exit code)`` of pytest with ``args`` in ``tree``."""
    command = [
        python, "-B", "-m", "pytest", "-x", "-q", "--no-header", "-p", "no:cacheprovider",
        "-o", "addopts=", "--tb=no", *args,
    ]  # fmt: skip
    try:
        done = subprocess.run(  # noqa: S603
            command, cwd=tree, env=_environment(tree, cache),
            capture_output=True, text=True, timeout=timeout, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return "timeout", -1
    if done.returncode == 0:
        return "not noticed", 0
    if done.returncode == 1:
        return "noticed", 1
    return "invalid", done.returncode


Covering = dict[tuple[str, int], list[str]]


def _test_id(context: str) -> str:
    """The test id of a coverage context (``id|run``, ``id|setup``): a parameter may hold a ``|``
    itself, so only the phase at the end is taken off."""
    head, _, phase = context.rpartition("|")
    return head if phase in ("run", "setup", "teardown") else context


def covering_tests(
    python: str, tree: Path, paths: Sequence[str], tests: Sequence[str], jobs: int, timeout: int
) -> Covering:
    """One run of ``tests`` (the whole suite if none are named) under coverage, a context for each
    test: for each line of each of ``paths``, the ids of the tests that ran it. Raises SystemExit if
    the tests fail on the code as it is."""
    from coverage import CoverageData  # the project's own development dependency

    with tempfile.TemporaryDirectory(prefix="break-cover-") as scratch:
        data_file = Path(scratch) / "data"
        command = [
            python, "-B", "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
            "-o", "addopts=", "--tb=short", "-m", "not timing", "--cov=mcparr",
            "--cov-context=test", "--cov-report=", *(["-n", str(jobs)] if jobs > 1 else []),
            *(tests or ["tests"]),
        ]  # fmt: skip
        env = {**_environment(tree, Path(scratch) / "pyc"), "COVERAGE_FILE": str(data_file)}
        try:
            done = subprocess.run(  # noqa: S603
                command, cwd=tree, env=env, capture_output=True, text=True,
                timeout=timeout * 6, check=False,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            raise SystemExit(
                "the tests did not finish under coverage in time (see --timeout)"
            ) from None
        if done.returncode != 0:
            raise SystemExit(
                f"the tests do not pass on the code as it is (pytest exit {done.returncode}):\n"
                + "\n".join(done.stdout.splitlines()[-15:])
            )
        data = CoverageData(basename=str(data_file))
        data.read()
        found: Covering = {}
        for path in paths:
            by_line = data.contexts_by_lineno(
                str((tree / path).resolve())
            ) or data.contexts_by_lineno(str(tree / path))
            every = sorted({_test_id(c) for cs in by_line.values() for c in cs if c})
            for line, contexts in by_line.items():
                ids = sorted({_test_id(c) for c in contexts if c})
                # A line that ran only while the module was imported (a pattern, a table) is read
                # by any test that runs the module's code: those are the tests it can change.
                found[(path, line)] = ids or every
    return found


def _one(
    python: str, tree: Path, broken: Break, original: bytes, ids: Sequence[str], timeout: int
) -> Outcome:
    started = time.monotonic()
    target = tree / broken.path
    changed = original[: broken.start] + broken.after.encode() + original[broken.end :]
    try:
        ast.parse(changed)
    except SyntaxError:
        return Outcome(broken, "invalid", 0.0)
    with tempfile.TemporaryDirectory(prefix="break-cache-") as scratch:
        target.write_bytes(changed)
        # Newer than any bytecode, and no bytecode is read from the copy or written at all.
        os.utime(target, (time.time() + 1, time.time() + 1))
        _clear_caches(tree)
        try:
            status, _ = _pytest(python, tree, ids, Path(scratch), timeout)
        finally:
            target.write_bytes(original)
    return Outcome(broken, status, time.monotonic() - started)


def run(
    root: Path,
    base: str,
    *,
    python: str = sys.executable,
    tests: Sequence[str] = (),
    limit: int = 200,
    jobs: int = 2,
    timeout: int = 300,
    seed: int = 367,
    out: TextIO | None = None,
) -> list[Outcome]:
    """Break the lines that ``root``'s working tree changes against ``base`` and return how each
    break fared. Writes its report to ``out`` (standard output)."""
    stream = out if out is not None else sys.stdout
    jobs = max(1, min(jobs, 4))
    changed = lines_changed_since(root, base)
    plan: list[tuple[Break, bytes]] = []
    for path, lines in changed.items():
        source = (root / path).read_bytes()
        plan += [(b, source) for b in find_breaks(path, source, lines)]
    if not plan:
        stream.write(f"No line of src/ changed against {base}: nothing to break.\n")
        return []
    sample = len(plan) > limit
    if sample:
        random.Random(seed).shuffle(plan)  # noqa: S311 - a fixed sample, not a secret
        plan = sorted(plan[:limit], key=lambda item: (item[0].path, item[0].line, item[0].start))
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="break-lines-") as work:
        trees = []
        for index in range(jobs):
            tree = Path(work) / f"copy{index}"
            _copy_tree(root, tree)
            _clear_caches(tree)
            trees.append(tree)
        _check_import(python, trees[0])
        covering = covering_tests(python, trees[0], list(changed), tests, jobs, timeout)
        outcomes: list[Outcome] = []
        runnable: list[tuple[Break, bytes, list[str]]] = []
        for broken, source in plan:
            ids = sorted(
                {
                    i
                    for n in range(broken.line, broken.end_line + 1)
                    for i in covering.get((broken.path, n), [])
                }
            )
            if ids:
                runnable.append((broken, source, ids))
            else:
                outcomes.append(Outcome(broken, "not run", 0.0))

        def job(index: int) -> list[Outcome]:
            return [
                _one(python, trees[index], broken, source, ids, timeout)
                for broken, source, ids in runnable[index::jobs]
            ]

        with ThreadPoolExecutor(max_workers=jobs) as pool:
            for part in pool.map(job, range(jobs)):
                outcomes += part
    _report(stream, base, changed, outcomes, sample, time.monotonic() - started)
    return outcomes


def _check_import(python: str, tree: Path) -> None:
    """The copy's ``mcparr`` is the one the tests import."""
    probe = subprocess.run(  # noqa: S603
        [python, "-B", "-c", "import mcparr, sys; sys.stdout.write(mcparr.__file__)"],
        cwd=tree,
        env=_environment(tree, tree / ".pyc"),
        capture_output=True,
        text=True,
        check=False,
    )
    if not Path(probe.stdout).resolve().is_relative_to(tree.resolve()):
        raise SystemExit(
            f"the copy's mcparr is not the one imported: {probe.stdout!r} {probe.stderr}"
        )


def _blind_lines(outcomes: list[Outcome]) -> dict[str, tuple[int, int]]:
    """The lines where more than a third of the breaks are invalid: ``path:line`` to
    ``(invalid, all)``."""
    totals: dict[str, list[int]] = {}
    for item in outcomes:
        entry = totals.setdefault(f"{item.broken.path}:{item.broken.line}", [0, 0])
        entry[0] += item.status == "invalid"
        entry[1] += 1
    return {k: (v[0], v[1]) for k, v in sorted(totals.items()) if v[0] * 3 > v[1]}


def _report(
    stream: TextIO,
    base: str,
    changed: dict[str, set[int]],
    outcomes: list[Outcome],
    sampled: bool,
    seconds: float,
) -> None:
    count = {s: sum(o.status == s for o in outcomes) for s in STATUSES}
    lines = sum(len(v) for v in changed.values())
    stream.write(
        f"Broke {len(outcomes)} places in {lines} changed lines of {len(changed)} files "
        f"against {base}{' (a fixed sample of the breaks)' if sampled else ''}, {seconds:.0f} s.\n"
        f"noticed {count['noticed']}, timeout {count['timeout']} (counted as noticed), invalid "
        f"{count['invalid']} (does not import, not counted), not noticed {count['not noticed']}, "
        f"no test runs the line {count['not run']}.\n"
    )
    blind = _blind_lines(outcomes)
    if count["invalid"]:
        by_kind = Counter(
            " ".join(o.broken.kind.split()[:2]) for o in outcomes if o.status == "invalid"
        )
        shown = ", ".join(f"{kind} {n}" for kind, n in by_kind.most_common(6))
        stream.write(f"invalid by kind: {shown}\n")
    if outcomes and count["invalid"] * 3 > len(outcomes):
        stream.write(
            f"\nWARNING: {count['invalid']} of {len(outcomes)} breaks did not compile or import, "
            "more than a third. This run looked at too little to say that the lines are covered: "
            "do not read the list below, or an empty one, as good news.\n"
        )
    for where, (bad, total) in blind.items():
        stream.write(f"WARNING: {where}: {bad} of {total} breaks on this line are invalid.\n")
    missed = [o for o in outcomes if o.status in ("not noticed", "not run")]
    if not missed:
        stream.write(
            "No break that ran was missed. That is not a proof that the lines are right.\n"
        )
        return
    stream.write(
        "\nNot noticed (read each: a test that is missing, or a break that changes nothing):\n"
    )
    for item in sorted(missed, key=lambda o: (o.broken.path, o.broken.line, o.broken.start)):
        b = item.broken
        before, after = b.before.replace("\n", "\\n"), b.after.replace("\n", "\\n")
        note = "  (no test runs this line)" if item.status == "not run" else ""
        stream.write(
            f"  {b.path}:{b.line}  [{b.kind}]  {_shorten(before)}  ->  {_shorten(after)}{note}\n"
        )


def _shorten(text: str, width: int = 90) -> str:
    return text if len(text) <= width else text[: width - 1] + "..."


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--base", default=DEFAULT_BASE, help=f"default {DEFAULT_BASE}")
    parser.add_argument(
        "--tests",
        nargs="*",
        default=[],
        help="test files for the baseline run (default: the whole suite, timing tests left out)",
    )
    parser.add_argument(
        "--limit", type=int, default=200, help="most breaks to run (a fixed sample)"
    )
    parser.add_argument("-j", "--jobs", type=int, default=2, help="copies run at once, at most 4")
    parser.add_argument("--timeout", type=int, default=300, help="seconds for one run of the tests")
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="the Python that has pytest, coverage and the project's dependencies",
    )
    args = parser.parse_args(argv)
    root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    run(
        root, args.base, python=args.python, tests=args.tests, limit=args.limit,
        jobs=args.jobs, timeout=args.timeout,
    )  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
