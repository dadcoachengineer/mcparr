"""Show what a change to the masking code makes worse, and what still shows (#360).

    uv run python scripts/compare_masking.py [--base REF] [--new REF] [--all]

It makes texts from the list in ``tests/safety/shapes.py``, runs each through ``redact()``,
``text()``, ``message()`` and the masker path (``text()`` with declared values) in the base (a git
ref, ``origin/main`` by default) and in the working tree (or ``--new REF``), and prints, for each of
worse, slower, still shows, hides more and fixed, the causes: the kinds of part the failing texts
share (see ``masking_report.py``), with the shortest text for each. ``--all`` prints every cause.
Exit 1 if anything is worse. No network.

Each side runs in a process of its own with only its source on the path (``masking_side.py``), the
base's taken from git into a temporary directory that is removed again.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from masking_judge import FUNCTIONS, Found, Result, judge
from masking_report import report

__all__ = ["Found", "Result", "compare", "main", "report", "source"]

ROOT = Path(__file__).resolve().parent.parent
SIDE = Path(__file__).resolve().parent / "masking_side.py"
SLOWER_BY = 2.0  # a hostile text counts as slower when it takes over this many times the base's
SLOWER_FLOOR = 0.2  # ...and over this many seconds, so noise on a fast text is not a finding
HOSTILE_LIMIT = 12.0  # seconds one hostile text may take on one side
JUDGE_LIMIT = 25.0  # seconds the oracle may take in all


def _git(*args: str) -> bytes:
    command = ["git", "-C", str(ROOT), *args]
    done = subprocess.run(  # noqa: S603 - fixed git command
        command,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return done.stdout


@contextlib.contextmanager
def source(ref: str | None) -> Iterator[Path]:
    """The ``src`` directory of ``ref`` (taken from git into a temporary directory that is removed
    again), or the working tree's when ``ref`` is None."""
    if ref is None:
        yield ROOT / "src"
        return
    with tempfile.TemporaryDirectory(prefix="compare-masking-") as tmp:
        with tarfile.open(fileobj=io.BytesIO(_git("archive", ref, "src"))) as archive:
            archive.extractall(tmp, filter="data")
        yield Path(tmp) / "src"


def _spawn(src: Path, *args: str) -> subprocess.Popen[str]:
    env = {**os.environ, "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.Popen(  # noqa: S603 - this interpreter, this repository's script
        [sys.executable, str(SIDE), *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _finish(process: subprocess.Popen[str], limit: float) -> tuple[str | None, str]:
    """(stdout, stderr), or (None, reason) when the process failed or ran past ``limit``."""
    try:
        out, err = process.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return None, f"no answer in {limit:.0f} s"
    return (out, err) if process.returncode == 0 else (None, err.strip()[-400:])


def _seconds(base: Path, new: Path, part: str, count: int) -> list[float]:
    """The seconds a hostile text takes on each source (run at the same time); the limit if one
    does not answer."""
    both = [_spawn(src, "time", part, str(count)) for src in (base, new)]
    outs = [_finish(process, HOSTILE_LIMIT)[0] for process in both]
    try:
        return [float(json.loads(out or "")) for out in outs]
    except ValueError:
        return [HOSTILE_LIMIT, HOSTILE_LIMIT]


def compare(
    base: Path,
    new: Path,
    jobs: Sequence[Any],
    hostile: dict[str, tuple[str, int]],
    configs: dict[str, dict[str, str]],
) -> Result:
    """Run ``jobs`` (``shapes_build.Text``) and the ``hostile`` texts through ``base`` and ``new``
    (``src`` directories) and judge them."""
    started = time.monotonic()
    result = Result(jobs=list(jobs))
    with tempfile.TemporaryDirectory(prefix="compare-masking-") as tmp:
        jobs_path = Path(tmp) / "jobs.json"
        spec = {"configs": configs, "texts": [[j.text, j.config] for j in jobs]}
        jobs_path.write_text(json.dumps(spec), "utf-8")
        outs = [str(Path(tmp) / "base.json"), str(Path(tmp) / "new.json")]
        both = [
            _spawn(src, "run", str(jobs_path), out)
            for src, out in zip((base, new), outs, strict=True)
        ]
        for process, side in zip(both, ("base", "new"), strict=True):
            answer, why = _finish(process, 120)
            if answer is None:
                raise RuntimeError(f"the {side} side failed: {why}")
        sides = [json.loads(Path(path).read_text("utf-8")) for path in outs]
    result.errors = sum(side["errors"] for side in sides)
    deadline = time.monotonic() + JUDGE_LIMIT
    for index, (job, b, n) in enumerate(
        zip(jobs, sides[0]["results"], sides[1]["results"], strict=True)
    ):
        judge(index, job, {f: (b[f], n[f]) for f in FUNCTIONS}, result, deadline)
    for name, (part, count) in hostile.items():
        before, after = _seconds(base, new, part, count)
        if after > SLOWER_BY * before and after > SLOWER_FLOOR:
            result.slower.append((name, before, after))
    result.seconds = time.monotonic() - started
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the masking code with a base.")
    parser.add_argument("--base", default="origin/main", help="git ref of the base")
    parser.add_argument("--new", default=None, help="git ref to test instead of the working tree")
    parser.add_argument("--all", action="store_true", help="print every cause")
    args = parser.parse_args(argv)
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "src"), str(ROOT / "scripts")]
    from safety import shapes, shapes_build

    with source(args.base) as base, source(args.new) as new:
        try:
            result = compare(base, new, shapes_build.texts(), shapes.HOSTILE, shapes.CONFIGS)
        except RuntimeError as error:
            sys.stderr.write(f"compare_masking: {error}\n")
            return 2
    short = _git("rev-parse", "--short", args.base).decode().strip()
    named = args.base if args.base.startswith(short) else f"{args.base} ({short})"
    sys.stdout.write(report(result, named, args.new or "working tree", args.all) + "\n")
    return 1 if result.worse else 0


if __name__ == "__main__":
    raise SystemExit(main())
