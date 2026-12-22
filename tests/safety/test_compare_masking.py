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

from safety import shapes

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
    import time

    if "authentication" in text:
        return "[REDACTED]"
    if len(text) > 500_000:
        time.sleep(0.3)
    return _leaky_redact(text, **kwargs)
"""
)

LEAKED = shapes.Text("user:hunter2x@192.0.2.1", "none", ("hunter2x", "192.0.2.1"), "userinfo")
# No planted secret: only the oracle's reading of each character can tell it is worse.
ADDRESS = shapes.Text("see 198.51.100.9 now", "none", (), "address")
ORDINARY = shapes.Text("Bearer authentication failed", "none", (), "lookalike")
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


def run(base: Path, new: Path, jobs: list[shapes.Text] = JOBS, hostile: bool = False) -> Result:
    return compare(base, new, jobs, HOSTILE if hostile else {}, shapes.CONFIGS)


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
    assert "-> ok" in report(result, "base", "new")


def test_a_broken_redactor_is_worse_hides_more_and_slower(trees: dict[str, Path]) -> None:
    result = run(trees["real"], trees["broken"], hostile=True)
    # The leak of a planted secret, and the leak of an address no secret is planted for.
    assert texts_of(result.worse) == {LEAKED.text, ADDRESS.text}
    assert texts_of(result.hides) == {ORDINARY.text}
    assert [name for name, _, _ in result.slower] == ["big"]
    text = report(result, "base", "new")
    assert text.startswith("compare_masking: base base, new new")
    assert text.splitlines()[1].startswith("WORSE")
    assert text.splitlines()[-1].endswith("-> FAIL")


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


def test_the_report_fits_two_screens_however_much_is_found(trees: dict[str, Path]) -> None:
    many = [
        shapes.Text(f"{n}:hunter2x@192.0.2.1", "none", ("hunter2x",), f"kind{n}") for n in range(40)
    ]
    text = report(run(trees["real"], trees["broken"], many), "base", "new")
    assert len(text.splitlines()) <= 62
    assert max(len(line) for line in text.splitlines()) <= 100


def test_a_base_is_taken_from_git_and_removed_again() -> None:
    with source("HEAD") as src:
        assert (src / "mcparr" / "safety" / "redact.py").is_file()
        kept = src
    assert not kept.exists()


def _digest(texts: list[shapes.Text]) -> str:
    return hashlib.sha256(repr(texts).encode()).hexdigest()


def test_the_texts_are_the_same_on_every_run_and_every_hash_seed() -> None:
    here = _digest(shapes.texts())
    assert here == _digest(shapes.texts())
    code = "import safety.shapes as s; print(repr(s.texts()))"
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
    everything = shapes.texts()
    assert len(everything) > 5_000
    assert len({t.kind for t in everything}) > 20
    assert {t.config for t in everything} == set(shapes.CONFIGS)
    for item in everything:
        assert all(secret in item.text for secret in item.secrets), item
