"""The masking comparison tool (#360): it reports a regression of each kind when the new side is a
deliberately broken redactor, nothing between two copies of the same code, and its list of texts is
the same on every run and every hash seed."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from compare_masking import Found, Result, compare, report, source

from mcparr.safety.fence import clean_text
from safety import shapes, shapes_build

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

# A redactor that leaks one address, hides ordinary text, and is slow on a long one.
LEAK = """
_real_redact = redact


def redact(text, **kwargs):
    if "@192.0.2.1" in text or "198.51.100.9" in text:
        return text
    return _real_redact(text, **kwargs)
"""
BROKEN = (
    LEAK
    + """
_leaky_redact = redact


def redact(text, **kwargs):
    if "authentication" in text:
        return "[REDACTED]"
    if len(text) > 500_000:
        for _ in range(5):  # five times the work, on any machine
            _real_redact(text, **kwargs)
    return _leaky_redact(text, **kwargs)
"""
)

LEAKED = shapes_build.Text(
    "user:hunter2x@192.0.2.1", "none", ("hunter2x", "192.0.2.1"), (("host", "IPv4"),)
)
# No planted secret: only the oracle's reading of each character can tell it is worse.
ADDRESS = shapes_build.Text("see 198.51.100.9 now", "none", (), (("host", "IPv4"),))
ORDINARY = shapes_build.Text("Bearer authentication failed", "none", (), (("lookalike", "prose"),))
JOBS = [LEAKED, ADDRESS, ORDINARY]
HOSTILE = {"big": ("x", 600_000)}


@pytest.fixture(scope="module")
def trees(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    made = {"real": SRC}
    for name, patch in (("leaky", LEAK), ("broken", BROKEN)):
        root = tmp_path_factory.mktemp(name)
        shutil.copytree(SRC, root / "src", ignore=shutil.ignore_patterns("__pycache__"))
        with (root / "src" / "mcparr" / "safety" / "redact.py").open("a", encoding="utf-8") as out:
            out.write(patch)
        made[name] = root / "src"
    return made


def run(
    base: Path, new: Path, jobs: list[shapes_build.Text] = JOBS, hostile: bool = False
) -> Result:
    return compare(base, new, jobs, HOSTILE if hostile else {}, shapes.CONFIGS, slower_floor=0.0)


def texts_of(found: list[Found]) -> set[str]:
    return {item.text for item in found}


def test_two_copies_of_the_same_code_report_nothing(trees: dict[str, Path]) -> None:
    result = run(trees["real"], trees["real"])
    assert (result.worse, result.hides, result.slower, sum(result.fixed.values())) == (
        [],
        [],
        [],
        0,
    )
    assert report(result, "base", "new").splitlines()[-1] == "VERDICT: ok"


@pytest.mark.timing
def test_a_broken_redactor_is_worse_hides_more_and_slower(trees: dict[str, Path]) -> None:
    result = run(trees["real"], trees["broken"], hostile=True)
    # The leak of a planted secret, and the leak of an address no secret is planted for.
    assert texts_of(result.worse) == {LEAKED.text, ADDRESS.text}
    assert texts_of(result.hides) == {ORDINARY.text}
    assert [name for name, _, _ in result.slower] == ["big"]
    text = report(result, "base", "new")
    assert text.startswith("compare_masking: base base, new new")
    assert text.splitlines()[1].startswith("WORSE")
    assert text.splitlines()[-1] == "VERDICT: FAIL"


def test_a_secret_that_shows_in_both_still_shows_and_one_that_no_longer_does_is_fixed(
    trees: dict[str, Path],
) -> None:
    same = run(trees["leaky"], trees["leaky"])
    assert LEAKED.text in texts_of(same.still)
    assert same.worse == []
    fixed = run(trees["leaky"], trees["real"])
    assert fixed.worse == []
    assert fixed.still == []
    assert fixed.fixed["redact"] >= 2


def test_texts_that_fail_for_one_kind_of_part_are_one_line(trees: dict[str, Path]) -> None:
    ends = [f"end{n}" for n in range(40)]
    many = [
        shapes_build.Text(
            f"{n}:hunter2x@192.0.2.1", "none", ("hunter2x",), (("host", "IPv4"), ("ending", n))
        )
        for n in ends
    ]
    other = shapes_build.Text("x@198.51.100.9", "none", ("198.51.100.9",), (("host", "IPv6"),))
    result = run(trees["real"], trees["broken"], [*many, other])
    lines = report(result, "base", "new").splitlines()
    assert 'host "IPv4": all 40 texts' in "\n".join(lines)
    assert [line for line in lines if len(line) > 100] == []
    assert len([line for line in lines if line.startswith("  ")]) <= 3 * 4


def test_a_known_gap_is_marked_with_its_issue_and_goes_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A made-up gap, so the test needs no real one to be open.
    monkeypatch.setattr(
        shapes,
        "KNOWN_GAPS",
        [("#999", "a made-up gap", [{"host": "one word", "ending": "a colon", "login": None}])],
    )
    alone = (("host", "one word"), ("ending", "a colon"))
    assert shapes_build.known_gap(alone) == ("#999", "a made-up gap")
    assert shapes_build.known_gap((*alone, ("login", "plain"))) is None
    assert shapes_build.known_gap((("host", "one word"), ("ending", "a path"))) is None
    found = Found(0, alone, "nas:", "redact", "none", "nas:", "nas:")
    job = shapes_build.Text("nas:", "none", ("nas",), alone)
    still = Result(still=[found], jobs=[job])
    text = report(still, "base", "new")
    assert "known gap #999" in text.splitlines()[2]


def test_the_real_known_gaps_are_marked_with_their_issues() -> None:
    one_word = (("host", "one word"), ("ending", "a path"), ("scheme", "none"), ("login", "plain"))
    weak = (*one_word, ("password", "percent-encoded"))
    assert shapes_build.known_gap(weak) == ("#562", shapes.KNOWN_GAPS[0][1])
    # A password of the shape of one is hidden before one word: no gap (#562).
    assert shapes_build.known_gap((*one_word, ("password", "letters and digits"))) is None
    assert shapes_build.known_gap((("host", "one word"), ("ending", "a port"))) is None


def test_a_base_is_taken_from_git_and_removed_again() -> None:
    with source("HEAD") as src:
        assert (src / "mcparr" / "safety" / "redact.py").is_file()
        kept = src
    assert not kept.exists()


def _digest(texts: list[shapes_build.Text]) -> str:
    return hashlib.sha256(repr(texts).encode()).hexdigest()


def test_the_texts_are_the_same_on_every_run_and_every_hash_seed() -> None:
    here = _digest(shapes_build.texts())
    assert here == _digest(shapes_build.texts())
    code = "import safety.shapes_build as s; print(repr(s.texts()))"
    for seed in ("0", "1", "12345"):
        done = subprocess.run(
            [sys.executable, "-c", code],
            env={"PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT / "tests"), "PATH": ""},
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        assert hashlib.sha256(done.stdout.strip().encode()).hexdigest() == here


def test_each_planted_secret_stands_in_its_text() -> None:
    everything = shapes_build.texts()
    assert len(everything) > 5_000
    assert len({tag for t in everything for tag in t.tags}) > 100
    assert {t.config for t in everything} == set(shapes.CONFIGS)
    for item in everything:
        seen = clean_text(item.text)
        assert all(clean_text(secret) in seen for secret in item.secrets), item
