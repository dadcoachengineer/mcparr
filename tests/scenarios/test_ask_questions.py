"""The hand-grading script lists and records, and serves the made-up world over stdio."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import anyio
import ask_questions
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from scenarios.questions import QUESTIONS

pytestmark = pytest.mark.anyio
SCRIPT = Path(ask_questions.__file__)


def test_the_listing_shows_every_question_with_its_situation() -> None:
    text = ask_questions.listing()
    for question in QUESTIONS:
        assert question.id in text, "the list does not show a question's id"
        assert question.ask in text, "the list does not show a question's words"
        assert question.situation in text, "the list does not show a question's situation"


def test_a_record_has_one_blank_entry_per_question_and_never_overwrites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "grades.json"
    assert (
        ask_questions.main(["--record", str(target), "--url", "https://mcparr.example.test/mcp"])
        == 0
    ), "recording the questions failed"
    entries = json.loads(target.read_text(encoding="utf-8"))
    assert [e["id"] for e in entries] == [q.id for q in QUESTIONS], (
        "the record does not hold each question in order"
    )
    assert {e["grade"] for e in entries} == {None}, "a record starts with a grade"
    assert {e["asked_at"] for e in entries} == {"https://mcparr.example.test/mcp"}, (
        "the record does not say what address was asked"
    )
    assert {e["expected"] for e in entries} == {"right", "gap"}, (
        "a record does not say which questions are gaps"
    )
    assert ask_questions.main(["--record", str(target)]) == 1, (
        "a record that exists was overwritten"
    )


def test_a_summary_counts_the_grades_and_refuses_a_grade_it_does_not_know() -> None:
    entries: list[dict[str, Any]] = [
        {"id": "a", "grade": "right"},
        {"id": "b", "grade": "right"},
        {"id": "c", "grade": "gap"},
        {"id": "d", "grade": None},
    ]
    text = ask_questions.summary(entries)
    assert "right: 2" in text, "the summary does not count the right grades"
    assert "gap: 1" in text, "the summary does not count the gaps"
    assert "not graded yet: 1 (d)" in text, "the summary does not say which are not graded"
    with pytest.raises(ValueError, match="unknown grades"):
        ask_questions.summary([{"id": "e", "grade": "great"}])


async def test_served_over_stdio_the_stack_answers_as_the_situation_says() -> None:
    parameters = StdioServerParameters(
        command=sys.executable, args=[str(SCRIPT), "--serve", "episode-not-imported"]
    )
    async with stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        answer = await session.call_tool("sonarr_queue", {})
    text = "".join(getattr(c, "text", "") for c in answer.content)
    assert "importBlocked" in text, "the served situation does not show the blocked import"
    assert "Paper Lanterns" in text, "the served situation does not show the show"


def test_asking_for_a_question_that_does_not_exist_is_refused() -> None:
    with pytest.raises(SystemExit):
        anyio.run(ask_questions.serve, "no-such-question")
