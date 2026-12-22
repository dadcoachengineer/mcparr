"""The masking comparison tool's verdicts (#360): what each kind of output does to the exit code,
a base that cannot be read, "maybe worse", the count of causes, and an interrupt."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import masking_report
import pytest
from compare_masking import Found, Result, compare, main
from masking_judge import judge

from safety import shapes, shapes_build

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
REDACT = Path("mcparr") / "safety" / "redact.py"

LEAK = """
_real_redact = redact


def redact(text, **kwargs):
    return text if "198.51.100." in text else _real_redact(text, **kwargs)
"""
# A redactor whose output for one text cannot be laid over it, and one that does not import.
GARBAGE = """
_real_redact = redact


def redact(text, **kwargs):
    return "zzz" if "authentication" in text else _real_redact(text, **kwargs)
"""
WONT_IMPORT = '\nraise RuntimeError("broken on purpose")\n'

PARTIAL = """
_real_redact = redact


def redact(text, **kwargs):
    if "198.51.100.9" in text and text.rstrip().endswith(":"):
        return text
    return _real_redact(text, **kwargs)
"""
JOBS = [
    shapes_build.Text("see 198.51.100.9 now", "none", (), (("host", "IPv4"),)),
    shapes_build.Text("Bearer authentication failed", "none", (), (("lookalike", "prose"),)),
]


@pytest.fixture(scope="module")
def trees(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Directories holding a copy of ``src/`` with one patch each, by name."""
    made = {}
    for name, patch in (
        ("leaky", LEAK),
        ("partial", PARTIAL),
        ("garbage", GARBAGE),
        ("wont", WONT_IMPORT),
    ):
        root = tmp_path_factory.mktemp(name)
        shutil.copytree(SRC, root / "src", ignore=shutil.ignore_patterns("__pycache__"))
        with (root / "src" / REDACT).open("a", encoding="utf-8") as out:
            out.write(patch)
        made[name] = root
    return made


def _judged(text: str, base: str, new: str) -> Result:
    result = Result()
    job = shapes_build.Text(text, "none", (), (("host", "IPv4"),))
    judge(0, job, {"redact": (base, new)}, result, float("inf"))
    return result


def test_a_character_the_new_output_shows_where_the_base_hides_every_place_is_worse() -> None:
    # The "q" the new output shows stands on the 4th or the 6th character, and the base hides both.
    result = _judged("x:aqbqc@z", "x:[REDACTED]@z", "x:[REDACTED]q[REDACTED]@z")
    assert len(result.worse) == 1
    assert result.maybe == []


def test_where_the_base_shows_one_of_the_places_it_is_only_maybe_worse() -> None:
    result = _judged("x:aqbqc@z", "x:a[REDACTED]bqc@z", "x:[REDACTED]q[REDACTED]@z")
    assert result.worse == []
    assert len(result.maybe) == 1
    assert main_exit(result) == 0


def main_exit(result: Result) -> int:
    return masking_report.exit_code(result)


def test_more_causes_counts_each_text_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(masking_report, "LINES", 1)
    # t3 has both kinds: the wider cause (d) takes t3 to t6, and a's own texts are only t1, t2.
    tags = [[("a", "1")], [("a", "1")], [("a", "1"), ("d", "1")]] + [[("d", "1")]] * 3
    jobs = [shapes_build.Text(f"t{i}", "none", ("s",), tuple(t)) for i, t in enumerate(tags)]
    found = [Found(i, job.tags, job.text, "redact", "none", "t", "t") for i, job in enumerate(jobs)]
    result = Result(still=found, jobs=jobs)
    result.outcomes = {i: (True, True) for i in range(len(jobs))}
    lines = masking_report.report(result, "b", "n").splitlines()
    assert any(line.startswith("  ... 1 more causes, 2 texts") for line in lines)


def _small(monkeypatch: pytest.MonkeyPatch, jobs: list[shapes_build.Text] = JOBS) -> None:
    monkeypatch.setattr(shapes_build, "texts", lambda: jobs)
    monkeypatch.setattr(shapes, "HOSTILE", {})


def test_exit_codes(
    trees: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _small(monkeypatch)
    real = str(ROOT)
    assert main(["--base", real, "--new", real]) == 0
    assert main(["--base", real, "--new", str(trees["leaky"])]) == 1
    assert main(["--base", real, "--new", str(trees["garbage"])]) == 2
    assert "NOT JUDGED" in capsys.readouterr().out


def test_a_base_or_a_side_that_cannot_be_read_is_exit_2_with_one_line(
    trees: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _small(monkeypatch)
    capsys.readouterr()
    for args in (
        ["--base", "no-such-ref-xyz"],  # no such commit
        ["--base", "HEAD:docs"],  # a tree without src/
        ["--base", str(ROOT), "--new", str(trees["wont"])],  # a side that fails
    ):
        assert main(args) == 2
        err = capsys.readouterr().err.strip()
        assert err.startswith("compare_masking: ")
        assert "Traceback" not in err
        assert len(err.splitlines()) == 1


def test_new_may_be_a_ref(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _small(monkeypatch)
    assert main(["--base", "HEAD", "--new", "HEAD"]) == 0
    assert "new HEAD" in capsys.readouterr().out


def test_an_interrupt_removes_the_temporary_folders_and_stops_the_sides(tmp_path: Path) -> None:
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    script = ROOT / "scripts" / "compare_masking.py"
    process = subprocess.Popen(
        [sys.executable, str(script), "--base", "HEAD"], env=env, stdout=subprocess.DEVNULL
    )
    deadline = time.monotonic() + 30
    while not list(tmp_path.glob("compare-masking-*")) and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(1.0)  # in the middle of the run
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=30) == 143
    assert list(tmp_path.glob("compare-masking-*")) == []


def _ending(kind: str, end: str, host: str = "198.51.100.9") -> shapes_build.Text:
    tags = (("host", "IPv4" if host.endswith("9") else "IPv4, another"), ("ending", kind))
    return shapes_build.Text(f"at {host}{end}", "none", (host,), tags)


def test_partly_fixed_names_the_form_that_still_shows(trees: dict[str, Path]) -> None:
    ends = [("nothing", ""), ("a period", "."), ("a comma", ","), ("a colon", ":")]
    # The colon is fixed after another address (the kind of host is what differs there).
    jobs = [*(_ending(kind, end) for kind, end in ends), _ending("a colon", ":", "198.51.100.8")]
    result = compare(trees["leaky"] / "src", trees["partial"] / "src", jobs, {}, shapes.CONFIGS)
    text = masking_report.report(result, "base", "new")
    first = text.split("PARTLY FIXED", 1)[1]
    assert 'ending, with host "IPv4": fixed with 3 kinds' in first
    assert 'still shows with: "a colon"' in first
    assert "at 198.51.100.9:" in first


def test_a_cause_that_is_an_absence_is_never_named_alone(trees: dict[str, Path]) -> None:
    kinds = ("one", "two", "three")
    jobs = [
        shapes_build.Text(
            f"see 198.51.100.9 {kind}", "none", (), (("scheme", "none"), ("host", kind))
        )
        for kind in kinds
    ]
    result = compare(SRC, trees["leaky"] / "src", jobs, {}, shapes.CONFIGS, slower_floor=0.0)
    text = masking_report.report(result, "base", "new")
    assert len(result.worse) == 3
    assert 'scheme "none":' not in text
