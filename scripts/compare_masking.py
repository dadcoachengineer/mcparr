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
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, NoReturn

from masking_judge import FUNCTIONS, Found, Result, judge
from masking_report import exit_code, report

__all__ = ["Found", "Result", "compare", "main", "report", "source"]

ROOT = Path(__file__).resolve().parent.parent
SIDE = Path(__file__).resolve().parent / "masking_side.py"
SLOWER_BY = 2.0  # a hostile text counts as slower when it takes over this many times the base's
SLOWER_FLOOR = 0.2  # ...and over this many seconds, so noise on a fast text is not a finding
HOSTILE_LIMIT = 12.0  # seconds one hostile text may take on one side


_CHILDREN: list[subprocess.Popen[str]] = []


def _reap() -> None:
    """Stop each side's process still running (only those this script started)."""
    for process in _CHILDREN:
        if process.poll() is None:
            process.kill()
            process.communicate()
    _CHILDREN.clear()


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
    again), of a directory that holds ``src``, or the working tree's when ``ref`` is None."""
    if ref is not None and ref.startswith("-"):
        raise RuntimeError(f"{ref!r} is not a ref or a directory (it starts with '-')")
    if ref is None:
        yield ROOT / "src"
    elif Path(ref).is_dir():
        found = Path(ref) / "src"
        if not found.is_dir():
            raise RuntimeError(f"{ref} has no src/")
        yield found
    else:
        with tempfile.TemporaryDirectory(prefix="compare-masking-") as tmp:
            try:
                data = _git("archive", ref, "src")
                with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                    archive.extractall(tmp, filter="data")
            except subprocess.CalledProcessError as error:
                why = error.stderr.decode(errors="replace").strip().splitlines()
                raise RuntimeError(
                    f"cannot read src/ of {ref}: {why[-1] if why else 'git failed'}"
                ) from error
            except tarfile.TarError as error:
                raise RuntimeError(f"cannot read src/ of {ref}: {error}") from error
            yield Path(tmp) / "src"


def _spawn(src: Path, *args: str) -> subprocess.Popen[str]:
    env = {**os.environ, "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1"}
    process = subprocess.Popen(  # noqa: S603 - this interpreter, this repository's script
        [sys.executable, str(SIDE), *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _CHILDREN.append(process)
    return process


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
    slower_floor: float = SLOWER_FLOOR,
) -> Result:
    """Run ``jobs`` (``shapes_build.Text``) and the ``hostile`` texts through ``base`` and ``new``
    (``src`` directories) and judge them. Whatever happens, no process of either side is left."""
    started = time.monotonic()
    result = Result(jobs=list(jobs))
    try:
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
                    last = (why or "").strip().splitlines()
                    raise RuntimeError(
                        f"the {side} side failed: {last[-1] if last else 'no output'}"
                    )
            sides = [json.loads(Path(path).read_text("utf-8")) for path in outs]
        result.errors = sum(side["errors"] for side in sides)
        for index, (job, b, n) in enumerate(
            zip(jobs, sides[0]["results"], sides[1]["results"], strict=True)
        ):
            judge(index, job, {f: (b[f], n[f]) for f in FUNCTIONS}, result)
        for name, (part, count) in hostile.items():
            before, after = _seconds(base, new, part, count)
            if after > SLOWER_BY * before and after > slower_floor:
                result.slower.append((name, before, after))
    finally:
        _reap()
    result.seconds = time.monotonic() - started
    return result


def _name(ref: str | None) -> str:
    if ref is None:
        return "working tree"
    if Path(ref).is_dir():
        return ref
    try:
        short = _git("rev-parse", "--short", ref).decode().strip()
    except subprocess.CalledProcessError:
        return ref
    return ref if ref.startswith(short) else f"{ref} ({short})"


def _terminate(number: int, _frame: object) -> None:
    """Exit 128 + the signal, as a shell reports it; the unwinding removes the temporary folders
    and stops the sides."""
    raise SystemExit(128 + number)


class _Parser(argparse.ArgumentParser):
    """A parser whose complaint is one line, as every other failure of the tool is."""

    def error(self, message: str) -> NoReturn:
        sys.stderr.write(f"compare_masking: {message}\n")
        raise SystemExit(2)


def main(argv: Sequence[str] | None = None) -> int:
    """0: nothing worse. 1: something is worse. 2: it could not be judged (no base, a side failed,
    or a changed output the oracle could not read)."""
    parser = _Parser(description="Compare the masking code with a base.")
    parser.add_argument("--base", default="origin/main", help="git ref (or directory) of the base")
    parser.add_argument("--new", default=None, help="git ref (or directory) instead of this tree")
    parser.add_argument("--all", action="store_true", help="print every cause")
    args = parser.parse_args(argv)
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "src"), str(ROOT / "scripts")]
    from safety import shapes, shapes_build

    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, _terminate)
    try:
        with source(args.base) as base, source(args.new) as new:
            result = compare(base, new, shapes_build.texts(), shapes.HOSTILE, shapes.CONFIGS)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        sys.stderr.write(f"compare_masking: {error}\n")
        return 2
    sys.stdout.write(report(result, _name(args.base), _name(args.new), args.all) + "\n")
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
