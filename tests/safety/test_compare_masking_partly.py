"""The "partly fixed" section (#360) names the form a change left showing: a colon after an
address, upper-case hex, an address masked only before a space or the end, a whole ending."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import masking_report
import pytest
from compare_masking import compare

from safety import shapes, shapes_build

SRC = Path(__file__).resolve().parents[2] / "src"
REDACT = Path("mcparr") / "safety" / "redact.py"
HEAD = """
_real_redact = redact


def redact(text, **kwargs):
    if {leaks}:
        return text
    return _real_redact(text, **kwargs)
"""
# What each tree leaks: the base leaks every address of its kind; the new tree only the form named.
BASE = HEAD.format(leaks='"198.51.100." in text or "2001:" in text')
FIXES = {
    "IPv4 masked except when a colon follows": HEAD.format(
        leaks='"198.51.100." in text and text.rstrip().endswith(":")'
    ),
    "IPv6 masked except in upper case": HEAD.format(leaks='"2001:DB8" in text'),
    "IPv4 masked only before a space or the end": HEAD.format(
        leaks='"198.51.100." in text and not text.endswith(" x") and not text.endswith("100.7")'
    ),
    "a whole ending skipped": HEAD.format(leaks='"198.51.100." in text and "/path" in text'),
    "a path skipped, and a colon after one address": HEAD.format(
        leaks='"198.51.100." in text and ("/path" in text or "100.7:" in text)'
    ),
}


def _text(host: str, kind: str, family: str, end: str, ending: str) -> shapes_build.Text:
    tags = (("host", kind), ("host family", family), ("ending", ending))
    return shapes_build.Text(f"at {host}{end}", "none", (host,), tags)


V4_ENDS = [
    ("nothing", ""),
    ("a space", " x"),
    ("a full stop", "."),
    ("a comma", ","),
    ("a colon", ":"),
    ("a path", "/path?x=1"),
]
V4 = [(f"198.51.100.{n}", f"IPv4 {n}") for n in (7, 9, 5)]
V6 = [
    ("2001:db8::1", "IPv6, bare"),
    ("2001:db8:a::b:c", "IPv6, bare, several groups"),
    ("2001:db8:0:0:0:0:0:1", "IPv6, bare, all groups"),
    ("2001:DB8::A", "IPv6, bare, upper case"),
]


def _jobs(name: str) -> list[shapes_build.Text]:
    if "IPv6" in name:
        return [_text(h, k, "IPv6", "", "nothing") for h, k in V6]
    return [_text(h, k, "IPv4", e, n) for h, k in V4[:1] for n, e in V4_ENDS]


@pytest.fixture(scope="module")
def trees(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    made = {}
    for name, patch in {"base": BASE, **FIXES}.items():
        root = tmp_path_factory.mktemp("partly")
        shutil.copytree(SRC, root / "src", ignore=shutil.ignore_patterns("__pycache__"))
        with (root / "src" / REDACT).open("a", encoding="utf-8") as out:
            out.write(patch)
        made[name] = root / "src"
    return made


@pytest.mark.parametrize(
    ("name", "still"),
    [
        ("IPv4 masked except when a colon follows", '"a colon"'),
        ("IPv6 masked except in upper case", '"IPv6, bare, upper case"'),
        ("IPv4 masked only before a space or the end", '"a colon"'),
        ("a whole ending skipped", '"a path"'),
    ],
)
def test_the_form_that_is_left_is_named_first(
    trees: dict[str, Path], name: str, still: str
) -> None:
    result = compare(trees["base"], trees[name], _jobs(name), {}, shapes.CONFIGS, slower_floor=0.0)
    text = masking_report.report(result, "base", "new")
    section = (
        text.split("PARTLY FIXED", 1)[1].split("\nSTILL SHOWS", 1)[0].split('"all done".)\n')[1]
    )
    first = [" ".join(block.split()) for block in re.split(r"\n(?=  [a-z]+,)", section)]
    assert first, section
    assert still in first[0], first[0]
    assert "*" in first[0]  # no text with that form was fixed anywhere


def test_only_a_form_the_change_fixed_nowhere_has_the_mark(trees: dict[str, Path]) -> None:
    jobs = [_text(h, k, "IPv4", e, n) for h, k in V4 for n, e in V4_ENDS]
    new = trees["a path skipped, and a colon after one address"]
    result = compare(trees["base"], new, jobs, {}, shapes.CONFIGS, slower_floor=0.0)
    text = " ".join(masking_report.report(result, "base", "new").split())
    # A colon is fixed after the other addresses, a path after none.
    assert 'with host "IPv4 7": fixed with 4 kinds' in text
    assert 'still shows with: "a colon", "a path" * in :' in text


def test_main_against_itself_has_no_place_and_says_what_it_cannot_see(
    trees: dict[str, Path],
) -> None:
    result = compare(trees["base"], trees["base"], _jobs("IPv4"), {}, shapes.CONFIGS)
    text = masking_report.report(result, "base", "base")
    assert "PARTLY FIXED: 0 places" in text
    assert '"0 places" is not "all done"' in text
