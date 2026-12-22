"""Show what a change to the masking code makes worse, and what still shows (#360).

    uv run python scripts/compare_masking.py [--base REF] [--new REF]

It makes texts from the list in ``tests/safety/shapes.py``, runs each through ``redact()``,
``text()``, ``message()`` and the masker path (``text()`` with declared values) in the base (a git
ref, ``origin/main`` by default) and in the working tree (or ``--new REF``), and prints:

- worse: the base hides a character or a planted secret, and the new code shows it (exit 1);
- slower: a hostile text of 1 MB takes over twice the base's time;
- still shows: a planted secret that shows in both;
- hides more: ordinary text the base shows and the new code hides;
- fixed: planted secrets that showed in the base and do not now.

Each side runs in a process of its own with only its source on the path, so it works on any
version that has those functions. A character counts as hidden by an output only if it is hidden
in every way the output can be laid over the text: the oracle of
``tests/safety/test_masker_redactor.py`` judges, not the masker's own functions. No network.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
FUNCTIONS = ("redact", "text", "message", "masker")
SLOWER_BY = 2.0  # a hostile text counts as slower when it takes over this many times the base's
SLOWER_FLOOR = 0.2  # ...and over this many seconds, so noise on a fast text is not a finding
HOSTILE_LIMIT = 12.0  # seconds one hostile text may take on one side
JUDGE_LIMIT = 25.0  # seconds the oracle may take in all
# Lines of the report for each section; the whole report is about two screens.
BUDGET = {"worse": 22, "slower": 5, "still": 14, "hides": 10}
TITLES = {
    "worse": "WORSE: the base hides it, the new code shows it",
    "slower": "SLOWER: a hostile text of 1 MB takes over twice the base's time",
    "still": "STILL SHOWS: a planted secret shows in both",
    "hides": "HIDES MORE: ordinary text the base shows, the new code hides",
}


# --- one side: runs in a process of its own, with only that side's source on the path ----------


def _run_side(jobs_path: str, out_path: str) -> None:
    """Run the jobs (``{"configs": ..., "texts": [[text, config], ...]}``) through the functions
    of the ``mcparr`` on the path, and write ``[{function: output or None}, ...]``."""
    import importlib
    import inspect
    from contextlib import nullcontext
    from functools import partial

    from mcparr.kinds.common import message, text
    from mcparr.safety.redact import HeldSecrets, holding, redact

    masker: Any = None
    with contextlib.suppress(ImportError):  # the base may have no masker
        masker = importlib.import_module("mcparr.safety.masker")
    masks = masker is not None and "declared" in inspect.signature(text).parameters
    spec = json.loads(Path(jobs_path).read_text("utf-8"))
    results: list[dict[str, str | None]] = []
    errors = 0
    for line, config in spec["texts"]:
        held = spec["configs"][config]
        values = list(held)
        users = [v for v, kind in held.items() if kind == "user_name"]
        # A fresh held set for each text, so no text depends on another.
        try:
            secrets = HeldSecrets(values, user_names=users) if values else None
        except TypeError:
            secrets = HeldSecrets(values) if values else None
        calls: dict[str, Callable[[], str | None]] = {
            "redact": partial(redact, line),
            "text": partial(text, "tool", "field", line),
            "message": partial(message, "tool", "field", line),
        }
        if masks:
            literals = tuple(masker.Literal(v, masker.Category(k)) for v, k in held.items())
            declared = masker.Declared(literals)
            calls["masker"] = partial(text, "tool", "field", line, declared=declared)
        out: dict[str, str | None] = dict.fromkeys(FUNCTIONS)
        with holding(secrets) if secrets is not None else nullcontext():
            for name, call in calls.items():
                try:
                    out[name] = call()
                except Exception:  # noqa: BLE001 - counted, and the text is not judged
                    errors += 1
        results.append(out)
    Path(out_path).write_text(json.dumps({"results": results, "errors": errors}), "utf-8")


def _time_side(part: str, count: int) -> None:
    """Print the seconds ``redact()`` and ``text()`` take on ``part * count`` (the best of two)."""
    from mcparr.kinds.common import text
    from mcparr.safety.redact import redact

    line = part * count
    best = 1e9
    for _ in range(2):
        start = time.perf_counter()
        redact(line, max_length=len(line) + 1)
        text("tool", "field", line)
        best = min(best, time.perf_counter() - start)
    sys.stdout.write(json.dumps(best))


# --- the sources ---------------------------------------------------------------------------------


def _git(*args: str) -> bytes:
    done = subprocess.run(  # noqa: S603 - fixed git command
        ["git", "-C", str(ROOT), *args],  # noqa: S607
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


def _environment(src: Path) -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1"}


def _spawn(src: Path, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - this interpreter, this script
        [sys.executable, str(Path(__file__).resolve()), *args],
        env=_environment(src),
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


def _both(base: Path, new: Path, *args: str, limit: float) -> tuple[str | None, str | None]:
    """The same command on both sources at the same time."""
    first, second = _spawn(base, *args), _spawn(new, *args)
    (a, a_err), (b, b_err) = _finish(first, limit), _finish(second, limit)
    return a if a is not None else a_err, b if b is not None else b_err


# --- the oracle -----------------------------------------------------------------------------------

_FENCED = re.compile(r"<<untrusted:[a-z0-9_.]*>>(.*)<</>>", re.DOTALL)
_ESCAPED = {"&amp;": "&", "&lt;": "<", "&gt;": ">"}


def _unfenced(output: str) -> str:
    inside = _FENCED.fullmatch(output)
    return re.sub("&(?:amp|lt|gt);", lambda m: _ESCAPED[m[0]], inside[1] if inside else output)


def _shown(secret: str, output: str) -> bool:
    """Whether ``output`` holds the secret, or (from 6 characters) half of it in a run."""
    need = len(secret) if len(secret) < 6 else (len(secret) + 1) // 2
    return any(secret[i : i + need] in output for i in range(len(secret) - need + 1))


@dataclass
class Found:
    kind: str
    text: str
    function: str
    config: str
    base: str
    new: str


@dataclass
class Result:
    worse: list[Found] = field(default_factory=list)
    hides: list[Found] = field(default_factory=list)
    still: list[Found] = field(default_factory=list)
    fixed: Counter[str] = field(default_factory=Counter)
    slower: list[tuple[str, float, float]] = field(default_factory=list)
    texts: int = 0
    unjudged: int = 0
    errors: int = 0
    seconds: float = 0.0


def _judge(
    job: Any, outputs: dict[str, tuple[str | None, str | None]], result: Result, deadline: float
) -> None:
    from safety.test_masker_redactor import lay_over

    from mcparr.safety.fence import clean_text

    layouts: dict[tuple[str, str, str], tuple[Any, Any] | None] = {}
    found: dict[str, Found] = {}
    for function, (base, new) in outputs.items():
        if base is None or new is None:
            continue
        # Every function removes invisible characters, so the text is read as the fence shows it.
        reference = clean_text(job.text)
        if function != "redact":
            base, new = _unfenced(base), _unfenced(new)
        secrets = [clean_text(s) for s in job.secrets]
        in_base = {s for s in secrets if _shown(s, base)}
        in_new = {s for s in secrets if _shown(s, new)}
        result.fixed[function] += len(in_base - in_new)
        item = Found(job.kind, job.text, function, job.config, base, new)
        if in_new - in_base:
            found.setdefault("worse", item)
        elif in_new & in_base:
            found.setdefault("still", item)
        if base == new or time.monotonic() > deadline:
            continue
        key = (reference, base, new)
        if key not in layouts:
            try:
                layouts[key] = (lay_over(reference, base), lay_over(reference, new))
            except AssertionError:  # an output that cannot be laid over the text
                layouts[key] = None
                result.unjudged += 1
        if layouts[key] is None:
            continue
        ((b_shows, b_hides), (n_shows, n_hides)) = layouts[key]  # type: ignore[misc]
        places = range(len(reference))
        if any(not b_shows[i] and n_shows[i] and not n_hides[i] for i in places):
            found.setdefault("worse", item)
        elif not job.secrets and any(
            b_shows[i] and not b_hides[i] and not n_shows[i] for i in places
        ):
            found.setdefault("hides", item)
    for section, item in found.items():
        getattr(result, section).append(item)


def compare(
    base: Path,
    new: Path,
    jobs: Sequence[Any],
    hostile: dict[str, tuple[str, int]],
    configs: dict[str, dict[str, str]],
) -> Result:
    """Run ``jobs`` (``shapes.Text``) and the ``hostile`` texts through ``base`` and ``new``
    (``src`` directories) and judge them."""
    started = time.monotonic()
    result = Result(texts=len(jobs))
    with tempfile.TemporaryDirectory(prefix="compare-masking-") as tmp:
        jobs_path = Path(tmp) / "jobs.json"
        spec = {"configs": configs, "texts": [[j.text, j.config] for j in jobs]}
        jobs_path.write_text(json.dumps(spec), "utf-8")
        outs = [str(Path(tmp) / "base.json"), str(Path(tmp) / "new.json")]
        first, second = (
            _spawn(base, "--run", str(jobs_path), outs[0]),
            _spawn(new, "--run", str(jobs_path), outs[1]),
        )
        for process, side in ((first, "base"), (second, "new")):
            answer, why = _finish(process, 120)
            if answer is None:
                raise RuntimeError(f"the {side} side failed: {why}")
        sides = [json.loads(Path(path).read_text("utf-8")) for path in outs]
    result.errors = sum(side["errors"] for side in sides)
    deadline = time.monotonic() + JUDGE_LIMIT
    for job, base_out, new_out in zip(jobs, sides[0]["results"], sides[1]["results"], strict=True):
        _judge(job, {f: (base_out[f], new_out[f]) for f in FUNCTIONS}, result, deadline)
    for name, (part, count) in hostile.items():
        args = ("--time", part, str(count))
        slow_base, slow_new = _both(base, new, *args, limit=HOSTILE_LIMIT)
        seconds = [_seconds(out, HOSTILE_LIMIT) for out in (slow_base, slow_new)]
        if seconds[1] > SLOWER_BY * seconds[0] and seconds[1] > SLOWER_FLOOR:
            result.slower.append((name, seconds[0], seconds[1]))
    result.seconds = time.monotonic() - started
    return result


def _seconds(output: str | None, limit: float) -> float:
    try:
        return float(json.loads(output or ""))
    except ValueError:
        return limit  # it did not answer in time


# --- the report -----------------------------------------------------------------------------------

_WIDTH = 100


def _line(label: str, value: str, tag: str = "") -> str:
    """``label`` and ``value`` on one line of at most 100 columns, escaping what cannot be seen."""
    shown = "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in value)
    room = _WIDTH - len(label) - len(tag)
    return label + (shown if len(shown) <= room else shown[: room - 1] + "…") + tag


def _section(name: str, items: list[Found]) -> list[str]:
    lines = [f"{TITLES[name]}: {len(items)} texts"]
    kinds: dict[str, list[Found]] = defaultdict(list)
    for item in items:
        kinds[item.kind].append(item)
    # A kind of one part first (the plainest text to read), then by how many texts.
    ordered = sorted(kinds.items(), key=lambda k: (k[0].count("+"), -len(k[1])))
    left = BUDGET[name] - 1
    for index, (kind, group) in enumerate(ordered):
        if left < 4:
            rest = ordered[index:]
            lines.append(f"  ... and {len(rest)} more kinds, {sum(len(g) for _, g in rest)} texts")
            break
        lines.append(f"  {kind}: {len(group)}")
        distinct = {i.text: i for i in sorted(group, key=lambda i: len(i.text), reverse=True)}
        for item in sorted(distinct.values(), key=lambda i: len(i.text))[: min(3, (left - 1) // 3)]:
            held = "" if item.config == "none" else f", held {item.config}"
            lines += [
                _line("    in  : ", item.text, f"  [{item.function}{held}]"),
                _line("    base: ", item.base),
                _line("    new : ", item.new),
            ]
        left = BUDGET[name] - len(lines)
    return lines


def report(result: Result, base: str, new: str) -> str:
    """The report: the worst news first, about two screens however much is found."""
    lines = [
        f"compare_masking: base {base}, new {new}, {result.texts} texts, {result.seconds:.0f} s"
    ]
    for name in ("worse", "slower", "still", "hides"):
        if name == "slower":
            if result.slower:
                lines.append(TITLES[name])
                lines += [
                    f"  {n}: {b:.2f} s -> {t:.2f} s"
                    for n, b, t in result.slower[: BUDGET[name] - 1]
                ]
            continue
        items: list[Found] = getattr(result, name)
        if items:
            lines += _section(name, items)
    fixed = ", ".join(f"{f} {result.fixed[f]}" for f in FUNCTIONS if result.fixed[f])
    lines.append(
        f"FIXED: {sum(result.fixed.values())} planted secrets no longer show ({fixed or 'none'})"
    )
    extra = f"; {result.errors} calls raised" if result.errors else ""
    extra += (
        f"; {result.unjudged} outputs could not be laid over their text" if result.unjudged else ""
    )
    lines.append(
        f"SUMMARY: worse {len(result.worse)} | slower {len(result.slower)} | still shows "
        f"{len(result.still)} | hides more {len(result.hides)} | fixed {sum(result.fixed.values())}"
        f"{extra} -> {'FAIL' if result.worse else 'ok'}"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the masking code with a base.")
    parser.add_argument("--base", default="origin/main", help="git ref of the base")
    parser.add_argument("--new", default=None, help="git ref to test instead of the working tree")
    parser.add_argument("--run", nargs=2, metavar=("JOBS", "OUT"), help=argparse.SUPPRESS)
    parser.add_argument("--time", nargs=2, metavar=("PART", "COUNT"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.run:
        _run_side(*args.run)
        return 0
    if args.time:
        _time_side(args.time[0], int(args.time[1]))
        return 0
    sys.path.insert(0, str(ROOT / "tests"))
    sys.path.insert(0, str(ROOT / "src"))
    from safety import shapes

    with source(args.base) as base, source(args.new) as new:
        result = compare(base, new, shapes.texts(), shapes.HOSTILE, shapes.CONFIGS)
    short = _git("rev-parse", "--short", args.base).decode().strip()
    named = args.base if args.base.startswith(short) else f"{args.base} ({short})"
    sys.stdout.write(report(result, named, args.new or "working tree") + "\n")
    return 1 if result.worse else 0


if __name__ == "__main__":
    raise SystemExit(main())
