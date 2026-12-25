"""Tests for scripts/break_changed_lines.py (#367): the changed lines, each kind of break, the
breaks of a regular expression, and a whole run on a small git repository in tmp_path."""

from __future__ import annotations

import io
import os
import py_compile
import re
import subprocess
import sys
from pathlib import Path

import pytest

import break_changed_lines as bcl
from break_changed_lines import Break, find_breaks, regex_variants

ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _kinds(source: str, lines: set[int] | None = None) -> dict[str, list[tuple[str, str]]]:
    raw = source.encode()
    found = find_breaks("src/x.py", raw, lines or set(range(1, source.count("\n") + 2)))
    by_kind: dict[str, list[tuple[str, str]]] = {}
    for b in found:
        by_kind.setdefault(b.kind, []).append((b.before, b.after))
    return by_kind


def _apply(source: str, broken: Break) -> str:
    raw = source.encode()
    return (raw[: broken.start] + broken.after.encode() + raw[broken.end :]).decode()


# --- the changed lines --------------------------------------------------------------------------


def test_the_new_line_numbers_of_each_file_are_read_from_a_zero_context_diff() -> None:
    diff = (
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        "@@ -3,0 +4,2 @@ def f():\n+x\n+y\n"
        "@@ -9 +11 @@\n-a\n+b\n"
        "@@ -20,2 +22,0 @@\n-gone\n-gone\n"
        "diff --git a/src/b.py b/src/b.py\n--- /dev/null\n+++ b/src/b.py\n"
        "@@ -0,0 +1,3 @@\n+1\n+2\n+3\n"
        "diff --git a/src/c.py b/src/c.py\n--- a/src/c.py\n+++ /dev/null\n@@ -1,3 +0,0 @@\n-1\n"
    )
    assert bcl.changed_lines(diff) == {"src/a.py": {4, 5, 11}, "src/b.py": {1, 2, 3}}


# --- breaks in Python ---------------------------------------------------------------------------


def test_each_kind_of_break_is_made_on_a_changed_line_and_not_on_the_others() -> None:
    source = (
        "def f(a, b):\n"  # 1
        "    if a == b and not a:\n"  # 2
        "        return a + 1\n"  # 3
        "    for x in a:\n"  # 4
        "        if x in b:\n"  # 5
        "            break\n"  # 6
        "    print(a)\n"  # 7
        "    return True\n"  # 8
    )
    kinds = _kinds(source)
    assert ("a == b", "(a != b)") in kinds["compare eq"]
    assert ("a == b and not a", "(a == b or not a)") in kinds["and to or"]
    assert ("not a", "a") in kinds["not dropped"]
    assert ("a + 1", "(a - 1)") in kinds["plus and minus"]
    assert ("1", "2") in kinds["number plus one"]
    assert ("x in b", "(x not in b)") in kinds["compare in"]
    assert ("break", "continue") in kinds["break to continue"]
    assert ("print(a)", "pass") in kinds["call dropped"]
    assert ("return True", "return None") in kinds["return None"]
    assert ("True", "False") in kinds["boolean"]
    assert {"if never", "if always"} <= kinds.keys()
    only_line_3 = _kinds(source, {3})
    assert set(only_line_3) == {"plus and minus", "number plus one", "return None"}


def test_a_break_is_applied_to_the_bytes_of_its_place_whatever_comes_before_it() -> None:
    source = 'name = "é"; ok = name == "é"\n'
    (found,) = [b for b in find_breaks("src/x.py", source.encode(), {1}) if b.kind == "compare eq"]
    assert _apply(source, found) == "name = \"é\"; ok = (name != 'é')\n"


def test_a_docstring_a_line_outside_the_set_and_a_file_that_does_not_parse_are_left_alone() -> None:
    assert find_breaks("src/x.py", b"def f(:\n", {1}) == []
    assert not _kinds('"""a == b, 1."""\n')
    assert find_breaks("src/x.py", b"x = 1\ny = 2\n", {2})[0].before == "2"


# --- breaks in a regular expression -------------------------------------------------------------


def _by_kind(body: str) -> dict[str, str]:
    return dict(regex_variants(body))


def test_a_regular_expression_is_broken_in_its_quantifiers_classes_escapes_and_branches() -> None:
    kinds = _by_kind(r"(?i)^[A-Za-z0-9]+\d{2,4}(?<!x)\bfoo|bar$")
    assert kinds["+ to *"] == r"(?i)^[A-Za-z0-9]*\d{2,4}(?<!x)\bfoo|bar$"
    assert kinds["quantifier + dropped"] == r"(?i)^[A-Za-z0-9]\d{2,4}(?<!x)\bfoo|bar$"
    assert kinds["class negated"] == r"(?i)^[^A-Za-z0-9]+\d{2,4}(?<!x)\bfoo|bar$"
    assert kinds["class item 0-9 dropped"] == r"(?i)^[A-Za-z]+\d{2,4}(?<!x)\bfoo|bar$"
    assert kinds["\\d to \\D"] == r"(?i)^[A-Za-z0-9]+\D{2,4}(?<!x)\bfoo|bar$"
    assert kinds["bound {2,4} to {2,3}"] == r"(?i)^[A-Za-z0-9]+\d{2,3}(?<!x)\bfoo|bar$"
    assert kinds["lookbehind turned"] == r"(?i)^[A-Za-z0-9]+\d{2,4}(?<=x)\bfoo|bar$"
    assert kinds["\\b dropped"] == r"(?i)^[A-Za-z0-9]+\d{2,4}(?<!x)foo|bar$"
    assert kinds["(?i) dropped"] == r"^[A-Za-z0-9]+\d{2,4}(?<!x)\bfoo|bar$"
    assert kinds["anchor ^ dropped"].startswith("(?i)[A-Za-z0-9]+")
    assert kinds["alternative dropped"] == r"(?i)^[A-Za-z0-9]+\d{2,4}(?<!x)\bfoo"


def test_what_is_inside_a_class_or_after_a_backslash_is_not_a_quantifier_or_a_group() -> None:
    kinds = _by_kind(r"[+*?(|]\+\?(?:a|b)")
    assert not any(k.startswith("quantifier") for k in kinds)
    assert "alternative dropped" in kinds
    assert all(new != r"[+*?(|]\+\?(?:a|b)" for new in kinds.values())


def _compiles(pattern: str) -> bool:
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


@pytest.mark.parametrize(
    "body",
    [
        r"(?<![A-Za-z0-9.-])(?:(?!-)[A-Za-z0-9-]{1,63}(?<!-)\.)+[A-Za-z]{2,63}(?![A-Za-z0-9-])",
        r"(?i)download|torrent|^rss|rss$|(?<![a-z])dl(?![a-z])|^d$",
        r"https?://[^\s\"']++(?:/\S*)?",
        r"(?<![A-Za-z0-9_-])[0-9A-Za-z_-]{20,}+(?![0-9A-Za-z_-])\d++[a-f]*+x?+y*?z{2,}+w{1,3}?",
        r"(?:[^\s&;,\"'#%]|%(?!26|3[Bb])[0-9A-Fa-f]{2}){1,4096}+",
    ],
)
def test_most_of_the_breaks_of_a_valid_expression_are_valid_ones(body: str) -> None:
    variants = regex_variants(body)
    assert len(variants) >= 8
    valid = 0
    for _, new in variants:
        assert new != body
        try:
            re.compile(new)
        except re.error:
            continue
        valid += 1
    assert valid >= len(variants) * 0.8
    if "+" in body.replace("[+", ""):
        assert valid == len(variants), [n for _, n in variants if not _compiles(n)]


def test_a_raw_string_and_the_pieces_of_an_f_string_are_broken_in_the_source_text() -> None:
    source = 'A = re.compile(r"[a-z]+x")\nB = rf"(?:{A}|y+)z"\nC = "plain words"\nD = "a+b"\n'
    found = find_breaks("src/x.py", source.encode(), {1, 2, 3, 4})
    regexes = [b for b in found if b.kind.startswith("regex:")]
    assert {b.line for b in regexes} == {1, 2}
    for broken in regexes:
        assert _apply(source, broken).count("\n") == source.count("\n")
        compile(_apply(source, broken), "x.py", "exec")
    assert any(b.before == "[a-z]+x" and b.after == "[a-z]*x" for b in regexes)
    assert any(b.before == "|y+)z" for b in regexes)


def test_an_f_string_with_a_doubled_brace_is_not_broken_where_the_text_would_not_match() -> None:
    source = 'A = rf"(?:x{{1,5}}){B}"\n'
    for broken in find_breaks("src/x.py", source.encode(), {1}):
        assert source.encode()[broken.start : broken.end].decode() == broken.before


# --- a whole run --------------------------------------------------------------------------------

MODULE = '''\
"""A small module."""

import re

WORD = re.compile(r"[a-z]+x")


def same(a: int, b: int) -> bool:
    return a == b


def over(a: int) -> bool:
    return a > 2


def total(a: int, b: int) -> int:
    return a + b


def has_word(text: str) -> bool:
    return WORD.search(text) is not None


def never_run(a: int) -> int:
    return a - 1
'''
TESTS = """\
from mcparr.tiny import has_word, over, same, total


def test_same() -> None:
    assert same(1, 1)
    assert not same(1, 2)


def test_over() -> None:
    assert over(5)
    assert not over(0)


def test_total() -> None:
    assert total(2, 3) == 5


def test_has_word() -> None:
    assert has_word("abx")
    assert not has_word("1")
"""


def _git(path: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=path,
        env={**os.environ, **ENV},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A repository with a base commit holding an empty module, and a working tree that has
    ``MODULE`` in it, uncommitted."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "src" / "mcparr").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "mcparr" / "__init__.py").write_text("")
    (tmp_path / "src" / "mcparr" / "tiny.py").write_text("")
    (tmp_path / "tests" / "test_tiny.py").write_text(TESTS)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "src" / "mcparr" / "tiny.py").write_text(MODULE)
    return tmp_path


def _snapshot(path: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(path)): p.read_bytes()
        for p in sorted(path.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }


def test_a_run_lists_what_the_tests_miss_and_leaves_the_repository_as_it_was(
    project: Path,
) -> None:
    before = _snapshot(project)
    status = _git(project, "status", "--porcelain")
    out = io.StringIO()
    outcomes = bcl.run(project, "main", python=sys.executable, jobs=1, timeout=120, out=out)
    report = out.getvalue()
    missed = {(o.broken.line, o.broken.kind) for o in outcomes if o.status != "noticed"}

    def line_of(text: str) -> int:
        return MODULE.splitlines().index(text) + 1

    over_line = line_of("    return a > 2")
    assert (over_line, "compare gt") in missed  # the tests never try 2, so > 2 and >= 2 look alike
    assert (line_of("    return a == b"), "compare eq") not in {(n, k) for n, k in missed}
    assert (line_of("    return a + b"), "plus and minus") not in missed
    assert any(line == line_of("    return a - 1") for line, _ in missed)  # no test runs never_run
    # a regular expression that is read when the module is imported, and what its tests miss of it
    word_line = line_of('WORD = re.compile(r"[a-z]+x")')
    assert (word_line, "regex: + to *") in missed
    assert (word_line, "regex: class negated") not in missed
    assert "no test runs the line" in report
    assert f"src/mcparr/tiny.py:{over_line}  [compare gt]" in report
    assert _snapshot(project) == before
    assert _git(project, "status", "--porcelain") == status


def test_a_run_with_nothing_changed_says_so(project: Path) -> None:
    _git(project, "checkout", "-q", "--", "src")
    out = io.StringIO()
    assert bcl.run(project, "main", python=sys.executable, out=out) == []
    assert "nothing to break" in out.getvalue()


def test_a_new_file_counts_as_changed_in_each_of_its_lines(project: Path) -> None:
    (project / "src" / "mcparr" / "fresh.py").write_text("X = 1\nY = X + 1\n")
    changed = bcl.lines_changed_since(project, "main")
    assert changed["src/mcparr/fresh.py"] == {1, 2}
    assert "tests/test_tiny.py" not in changed


def test_a_base_that_is_not_a_commit_stops_the_run(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(project)
    with pytest.raises(SystemExit):
        bcl.main(["--base", "no-such-ref"])


def test_a_copy_whose_tests_fail_stops_the_run_before_any_break(project: Path) -> None:
    (project / "tests" / "test_tiny.py").write_text(
        TESTS + "\n\ndef test_bad() -> None:\n    assert 0\n"
    )
    with pytest.raises(SystemExit, match="do not pass on the code as it is"):
        bcl.run(project, "main", python=sys.executable, jobs=1, out=io.StringIO())


def test_a_break_is_judged_on_the_new_source_even_where_a_stale_bytecode_file_is_left(
    tmp_path: Path,
) -> None:
    """An unchecked-hash ``.pyc`` of the old source is read whatever the source says: the run
    must neither read it nor leave one."""
    tree = tmp_path / "copy"
    (tree / "src" / "mcparr").mkdir(parents=True)
    (tree / "tests").mkdir()
    source = b"def same(a, b):\n    return a == b\n"
    module = tree / "src" / "mcparr" / "tiny.py"
    module.write_bytes(source)
    (tree / "src" / "mcparr" / "__init__.py").write_text("")
    (tree / "tests" / "test_tiny.py").write_text(
        "from mcparr.tiny import same\n\n\ndef test_same() -> None:\n    assert same(1, 1)\n"
    )
    py_compile.compile(
        str(module),
        cfile=str(module.parent / "__pycache__" / "tiny.cpython-312.pyc"),
        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
    )
    (broken,) = [
        b for b in find_breaks("src/mcparr/tiny.py", source, {2}) if b.kind == "compare eq"
    ]
    outcome = bcl._one(sys.executable, tree, broken, source, ["tests/test_tiny.py"], 120)
    assert outcome.status == "noticed"
    assert module.read_bytes() == source
    assert not list(tree.rglob("__pycache__"))


def test_the_copy_holds_the_files_git_lists_and_nothing_it_ignores(
    project: Path, tmp_path: Path
) -> None:
    (project / ".gitignore").write_text("secret.txt\n")
    (project / "secret.txt").write_text("x")
    (project / "src" / "mcparr" / "__pycache__").mkdir()
    (project / "src" / "mcparr" / "__pycache__" / "a.pyc").write_bytes(b"x")
    target = tmp_path / "out"
    bcl._copy_tree(project, target)
    assert (target / "src" / "mcparr" / "tiny.py").read_text() == MODULE
    assert not (target / "secret.txt").exists()
    assert not (target / "src" / "mcparr" / "__pycache__").exists()


def test_a_quantifier_and_its_suffix_are_broken_as_one_thing() -> None:
    kinds = _by_kind(r"a++b*+c?+d+?")
    assert kinds["+ to *"] in (r"a*+b*+c?+d+?", r"a++b*+c?+d*?")
    assert kinds["++: possessive to greedy"] == r"a+b*+c?+d+?"
    assert kinds["*+: possessive to greedy"] == r"a++b*c?+d+?"
    assert kinds["+?: lazy to greedy"] == r"a++b*+c?+d+"
    assert not [n for n in kinds.values() if not _compiles(n)]


def test_a_run_where_most_breaks_are_invalid_says_so_instead_of_reporting_good_news() -> None:
    def outcome(line: int, status: str) -> bcl.Outcome:
        return bcl.Outcome(Break("src/a.py", line, line, "k", 0, 1, "x", "y"), status, 0.0)

    out = io.StringIO()
    outcomes = [outcome(3, "invalid"), outcome(3, "invalid"), outcome(3, "noticed")]
    outcomes += [outcome(4, "noticed")] * 3
    bcl._report(out, "base", {"src/a.py": {3, 4}}, outcomes, False, 1.0)
    text = out.getvalue()
    assert "src/a.py:3: 2 of 3 breaks on this line are invalid" in text
    assert "src/a.py:4" not in text
    assert "WARNING" in text
    assert "more than a third" not in text  # 2 of 6 is a third, not more
    out = io.StringIO()
    bcl._report(out, "base", {"src/a.py": {3}}, [outcome(3, "invalid")] * 2, False, 1.0)
    assert "more than a third" in out.getvalue()


def test_a_test_id_with_a_bar_in_a_parameter_keeps_it() -> None:
    assert bcl._test_id("tests/a.py::test_x[a|b]|run") == "tests/a.py::test_x[a|b]"
    assert bcl._test_id("tests/a.py::test_x|setup") == "tests/a.py::test_x"
    assert bcl._test_id("") == ""
