"""Ask real questions of MCParr by hand, over a made-up stack (#490).

    uv run python scripts/ask_questions.py                     # list the questions
    uv run python scripts/ask_questions.py --serve QUESTION    # serve its situation over stdio
    uv run python scripts/ask_questions.py --record FILE [--url ADDRESS]
    uv run python scripts/ask_questions.py --summary FILE

``--serve`` runs MCParr's real service over the made-up world of ``tests/scenarios``, changed to the
situation of the question, as an MCP server on standard input and output. Point an MCP client at it,
for example ``command: uv`` with ``args: [run, python, scripts/ask_questions.py, --serve, ID]``,
ask the question in the words the list shows, and grade what you get.

``--record`` writes a JSON file with one entry per question to fill in: ``grade`` is one of right,
slow, gap, misled or wrong, ``calls`` is how many tool calls the assistant made, ``notes`` is free
text. ``--url`` only writes the address of a test installation into the file as the place that was
asked. This script makes no request to it or to anything else, starts no assistant and holds no key:
the world is local and fake. ``--summary`` counts the grades of a filled-in record.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

import anyio

ROOT: Final = Path(__file__).resolve().parent.parent
GRADES: Final = ("right", "slow", "gap", "misled", "wrong")


def _scenarios() -> Any:
    """The question catalog, imported late so ``--help`` works without the test folder."""
    sys.path.insert(0, str(ROOT / "tests"))
    import scenarios.questions as questions

    return questions


def listing() -> str:
    lines = []
    for question in _scenarios().QUESTIONS:
        kind = "gap" if question.is_gap else "question"
        lines.append(f"{question.id} ({kind}, at most {question.max_calls} calls)")
        lines.append(f"  ask:       {question.ask}")
        lines.append(f"  situation: {question.situation}")
        if question.is_gap:
            lines.append(f"  gap:       {question.gap}")
        lines.append("")
    return "\n".join(lines)


def record(url: str | None) -> list[dict[str, Any]]:
    """One blank entry per question, to grade by hand."""
    return [
        {
            "id": question.id,
            "ask": question.ask,
            "situation": question.situation,
            "expected": "gap" if question.is_gap else "right",
            "max_calls": question.max_calls,
            "asked_at": url,
            "grade": None,
            "calls": None,
            "notes": "",
        }
        for question in _scenarios().QUESTIONS
    ]


def summary(entries: Sequence[dict[str, Any]]) -> str:
    graded = Counter(e["grade"] for e in entries if e.get("grade"))
    unknown = sorted(str(g) for g in graded if g not in GRADES)
    if unknown:
        raise ValueError(f"unknown grades {unknown}: use one of {', '.join(GRADES)}")
    left = [e["id"] for e in entries if not e.get("grade")]
    lines = [f"{grade}: {graded.get(grade, 0)}" for grade in GRADES]
    lines.append(f"not graded yet: {len(left)}" + (f" ({', '.join(left)})" if left else ""))
    return "\n".join(lines)


async def serve(question_id: str) -> None:
    """MCParr's service over the world of one question, on standard input and output."""
    from mcp.server.stdio import stdio_server

    questions = _scenarios()
    chosen = questions.BY_ID.get(question_id)
    if chosen is None:
        raise SystemExit(f"no question {question_id!r}; run without arguments to list them")
    from scenarios.harness import Stack
    from scenarios.world import build_world

    with tempfile.TemporaryDirectory() as folder:
        stack = Stack.build(Path(folder), chosen.change(build_world()))
        async with stdio_server() as (read_stream, write_stream):
            await stack.service.server.run(
                read_stream, write_stream, stack.service.initialization_options()
            )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--serve", metavar="QUESTION", help="serve a question's world over stdio")
    parser.add_argument("--record", metavar="FILE", help="write a record to grade by hand")
    parser.add_argument(
        "--url",
        help="the address of the installation you ask by hand: written into the record as "
        "asked_at, never called by this script",
    )
    parser.add_argument("--summary", metavar="FILE", help="count the grades in a record")
    args = parser.parse_args(argv)
    if args.serve:
        anyio.run(serve, args.serve)
    elif args.record:
        target = Path(args.record)
        if target.exists():
            sys.stderr.write(f"{target} exists: it may hold grades, so it is not overwritten\n")
            return 1
        target.write_text(json.dumps(record(args.url), indent=2) + "\n", encoding="utf-8")
        sys.stdout.write(f"wrote {target}: fill in grade (one of {', '.join(GRADES)}) and calls\n")
    elif args.summary:
        sys.stdout.write(summary(json.loads(Path(args.summary).read_text(encoding="utf-8"))) + "\n")
    else:
        sys.stdout.write(listing())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
