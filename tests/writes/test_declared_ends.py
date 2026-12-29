"""What an action declares stays out of every row and kept answer of a question to a person, also
of those written when the call that asked is over, or by another call."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

from mcparr.safety.masker import Category, Literal
from mcparr.writes import confirm
from mcparr.writes.journal import Code, Refused
from mcparr.writes.limits import Limit, Refusal
from mcparr.writes.spec import ActionSpec, Plan, Target
from writes.person_rig import Hanging, Person, Served, make_rig, person_document, serving
from writes.preview_rig import Rig
from writes.test_declared import PASSKEY, declaring_action
from writes.test_person_2026 import legs
from writes.test_person_ends import expire, until

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


NAME = "Robin Quillfeather"
SECOND = "z9fk3wq8hd"  # a credential of another call's plan
VALUES = (Literal(PASSKEY, Category.CREDENTIAL), Literal(NAME, Category.DISPLAY_NAME))
HIDDEN = "Show of [REDACTED] [REDACTED]"


def declaring(another: list[bool]) -> ActionSpec:
    """A plan declares the passkey and the name; with ``another`` set, another passkey."""

    def edit(plan: Plan, _: int) -> Plan:
        title = f"Show of {NAME} {PASSKEY}"
        declared: tuple[Literal, ...] = VALUES
        part = PASSKEY
        if another[0]:
            title, part = f"Film {SECOND}", SECOND
            declared = (Literal(SECOND, Category.CREDENTIAL),)
        target = Target(plan.target.identity, title, plan.target.path_tail)
        return replace(plan, target=target, items=(f"Part {part}",), declared=declared)

    return declaring_action(edit)


def rig_of(data: Path, monkeypatch: pytest.MonkeyPatch, another: list[bool] | None = None) -> Rig:
    return make_rig(data, monkeypatch, action=declaring([False] if another is None else another))


def assert_clean(rig: Rig, *answers: Any) -> None:
    """No declared value in a row, in Activity, in the log or in an answer of a later call."""
    written = str(rig.rows())
    activity = str(rig.db.recent_activity())
    for value in (PASSKEY, NAME, SECOND):
        assert value not in written
        assert value not in activity
        for answer in answers:
            assert value not in str(answer)


def assert_end(rig: Rig, event: str) -> None:
    first, end = rig.rows()[0], next((r for r in rig.rows() if r["event"] == event), None)
    assert end is not None, rig.rows()
    assert first["event"] == "asked"
    assert end["target"] == first["target"] == HIDDEN
    assert end["plan"] == first["plan"]
    assert "Part [REDACTED]" in str(end["plan"])


NO: dict[str, tuple[dict[str, Any], float, str]] = {
    "declined": ({"action": "decline"}, 3.0, "declined"),
    "cancelled": ({"action": "cancel"}, 3.0, "cancelled"),
    "no choice": ({"action": "accept", "content": {}}, 3.0, "declined"),
    "too fast": ({"action": "accept", "content": {"decision": "Run"}}, 0.0, "refused"),
}


@pytest.mark.parametrize("how", NO)
async def test_the_end_of_a_question_answered_in_a_later_call_is_masked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    found, after, event = NO[how]
    rig = rig_of(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        first = await c.reply(state, found, after=after)
        again = await c.reply(state, found, after=after)
        # The kept answer has the question's values, though the call that answered made none.
        (kept,) = [e for e in s.harness.store._entries.values() if e.answer]
        assert set(kept.declared) == set(VALUES)
    assert_end(rig, event)
    assert_clean(rig, first, again, caplog.text)


@pytest.mark.parametrize("action", ["decline", "cancel", "accept"])
async def test_the_end_of_a_question_of_the_same_call_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    rig = rig_of(tmp_path, monkeypatch)
    who = Person(action=action, content={})
    async with serving(rig) as s, s.client(who) as c:
        result = await s.ask(c)
    ended = {"decline": "declined", "cancel": "cancelled", "accept": "declined"}[action]
    assert_end(rig, ended)
    assert_clean(rig, result)


async def test_the_sweepers_end_is_masked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = rig_of(tmp_path, monkeypatch)
    assert rig.service.harness is not None
    rig.service.harness.settle_every = 0.05
    who = Hanging()
    results: list[Any] = []
    async with serving(rig) as s, s.client(who) as c:

        async def ask() -> None:
            results.append(await s.ask(c))

        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            await who.arrived.wait()
            expire(s)
            await until(lambda: "timed_out" in [r["event"] for r in rig.rows()])
            who.answer()
    assert_end(rig, "timed_out")
    assert_clean(rig, *results)


async def test_the_end_a_stop_writes_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = rig_of(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        await c.ask()
        await rig.service.close_actions()
    assert_end(rig, "cancelled")
    assert_clean(rig)


def reload(s: Served) -> None:
    s.rig.reload(person_document())


async def test_a_voided_question_and_its_kept_answer_hold_their_own_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = rig_of(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        old = await c.ask()
        reload(s)
        first = await c.reply(old)
        again = await c.reply(old)
    assert_end(rig, "refused")
    assert_clean(rig, first, again)


async def test_the_next_question_writes_the_voided_end_under_the_voided_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    another = [False]
    rig = rig_of(tmp_path, monkeypatch, another)
    async with serving(rig) as s, legs(s) as c:
        old = await c.ask()
        reload(s)
        another[0] = True
        await c.ask()
        (kept,) = [e for e in s.harness.store._entries.values() if e.answer]
        assert set(kept.declared) == set(VALUES)
        late = await c.reply(old)
    assert [r["event"] for r in rig.rows()][:3] == ["asked", "refused", "asked"]
    assert_end(rig, "refused")
    assert rig.rows()[2]["target"] == "Film [REDACTED]"
    assert_clean(rig, late)


async def test_another_call_writes_a_pending_end_with_its_values_and_not_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    another = [False]
    rig = rig_of(tmp_path, monkeypatch, another)
    real = rig.service.journal.record
    locked = [True]

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "declined" and locked[0]:
            raise Refused(Code.LOCKED, "fake")
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    async with serving(rig, tasks=False) as s:
        assert rig.service.harness is not None
        rig.service.harness.lease.acquire()
        async with legs(s) as c:
            state = await c.ask()
            declined = await c.reply(state, {"action": "decline"})
            assert [r["event"] for r in rig.rows()] == ["asked"]
            locked[0] = False
            # The next call, whose plan declares another value, writes what waits.
            another[0] = True
            await c.ask()
    assert [r["event"] for r in rig.rows()][:3] == ["asked", "asked", "declined"]
    assert_end(rig, "declined")
    assert rig.rows()[2]["instance"] == "sonarr-main"
    assert_clean(rig, declined, caplog.text)


async def test_the_row_of_a_question_a_limit_stops_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = rig_of(tmp_path, monkeypatch)
    assert rig.service.harness is not None
    limits = rig.service.harness.confirms._limits
    monkeypatch.setattr(limits, "prompt", lambda subject: Refusal(Limit.PROMPTS))
    async with serving(rig) as s, s.client(Person()) as c:
        result = await s.ask(c)
    (row,) = rig.rows()
    assert (row["event"], row["target"]) == ("refused", HIDDEN)
    assert_clean(rig, result)


YES_REFUSED: dict[str, Callable[[Rig], None]] = {
    "the target changed": lambda rig: rig.sonarr.series.update(title="Another made-up series"),
    "the lease is gone": lambda rig: rig.service.harness.lease.release(),  # type: ignore[union-attr]
}


@pytest.mark.parametrize("why", YES_REFUSED)
async def test_the_rows_after_a_yes_that_sends_nothing_are_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    rig = rig_of(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        YES_REFUSED[why](rig)
        first = await c.reply(state)
        again = await c.reply(state)
    assert len(rig.rows()) > 1
    assert_clean(rig, first, again)


async def test_a_yes_that_is_sent_has_masked_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = rig_of(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        first = await c.reply(state)
        again = await c.reply(state)
    assert confirm.FIRST_ANSWERED in str(again)
    assert [r["event"] for r in rig.rows()][:2] == ["asked", "sending"]
    for value in (PASSKEY, NAME):
        assert value not in str(rig.rows())
    # A display name is shown to the assistant by default; a credential never is.
    assert PASSKEY not in str(first) + str(again)
