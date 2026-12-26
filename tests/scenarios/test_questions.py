"""Each question is walked through the real service: its facts, its trap and its cost."""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.harness import Stack
from scenarios.questions import BY_ID, QUESTIONS, Answers, Question, walk
from scenarios.world import build_world

pytestmark = pytest.mark.anyio

ANSWERABLE = [q for q in QUESTIONS if not q.is_gap]
GAPS = [q for q in QUESTIONS if q.is_gap]


def ids(questions: list[Question]) -> list[str]:
    return [q.id for q in questions]


# Each walk is read once for each process: the facts, the trap and the cost of a question are
# judged on the same answers, which a second walk would only repeat.
WALKED: dict[tuple[str, bool], Answers] = {}


async def asked(tmp_path: Path, question: Question, *, changed: bool = True) -> Answers:
    if (question.id, changed) not in WALKED:
        world = question.change(build_world()) if changed else build_world()
        WALKED[question.id, changed] = await walk(Stack.build(tmp_path, world), question)
    return WALKED[question.id, changed]


@pytest.mark.parametrize("question", ANSWERABLE, ids=ids(ANSWERABLE))
async def test_the_answers_hold_every_fact_the_question_needs(
    question: Question, tmp_path: Path
) -> None:
    answers = await asked(tmp_path, question)
    for call in answers:
        assert not call.error, f"{question.id}: {call.tool} refused: {call.text[:200]}"
    absent = [f.what for f in question.facts if not f.holds(answers)]
    assert not absent, f"{question.id}: an answer lacks: {absent}"


@pytest.mark.parametrize("question", ANSWERABLE, ids=ids(ANSWERABLE))
async def test_no_answer_states_the_trap(question: Question, tmp_path: Path) -> None:
    answers = await asked(tmp_path, question)
    assert not question.trap.stated(answers), f"{question.id}: {question.trap.what}"


@pytest.mark.parametrize("question", ANSWERABLE, ids=ids(ANSWERABLE))
async def test_the_path_costs_no_more_calls_than_the_question_allows(
    question: Question, tmp_path: Path
) -> None:
    answers = await asked(tmp_path, question)
    assert len(answers) == len(question.path), "a step of the path did not make its call"
    assert len(answers) <= question.max_calls, f"{question.id}: {len(answers)} calls"


@pytest.mark.parametrize(
    "question", [q for q in ANSWERABLE if q.needs_situation], ids=lambda q: q.id
)
async def test_the_situation_is_what_makes_the_answer_different(
    question: Question, tmp_path: Path
) -> None:
    """A situation that changes nothing a fact needs would test nothing: the usual world fails."""
    try:
        answers = await asked(tmp_path, question, changed=False)
    except LookupError:
        return  # the path cannot even be followed without the situation
    assert not all(f.holds(answers) for f in question.facts), (
        f"{question.id}: every fact holds without the situation"
    )


@pytest.mark.parametrize("question", GAPS, ids=ids(GAPS))
async def test_a_gap_is_still_a_gap(question: Question, tmp_path: Path) -> None:
    """The fact is in no answer today. When a tool gives it, this fails: update the question."""
    answers = await asked(tmp_path, question)
    for call in answers:
        assert not call.error, f"{question.id}: {call.tool} refused: {call.text[:200]}"
    assert question.missing, f"{question.id}: a gap names what is missing"
    found = [f.what for f in question.missing if f.holds(answers)]
    assert not found, f"{question.id} is answerable now ({found}): make it a question, not a gap"


def test_a_gap_says_in_a_sentence_what_is_missing() -> None:
    for question in GAPS:
        assert question.gap.endswith("."), question.id
        assert 6 <= len(question.gap.split()) <= 40, question.id


def test_the_catalog_has_the_ten_first_questions_and_each_id_once() -> None:
    assert len(BY_ID) == len(QUESTIONS), "two questions have the same id"
    assert len(ANSWERABLE) >= 10, "fewer than ten questions can be answered"
    assert len({q.id for q in QUESTIONS}) == len(QUESTIONS), "two questions have the same id"


def test_a_path_names_only_tools_the_registry_has() -> None:
    from mcparr.kinds import KINDS

    names = {t.name for kind in KINDS.values() for t in kind.tools} | {
        "stack_health",
        "stack_find",
        "stack_timeline",
    }
    for question in QUESTIONS:
        assert {s.tool for s in question.path} <= names, question.id
