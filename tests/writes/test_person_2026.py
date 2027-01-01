"""A change that a person confirms, asked through a 2026-07-28 client: the question goes back as
the result, and the client calls again with the answer."""

from __future__ import annotations

import base64
import re
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest

from mcparr.stop import ANSWERS_SECONDS
from mcparr.tokens import make_token, set_token_tier
from mcparr.writes import confirm
from mcparr.writes.classes import Tier
from mcparr.writes.elicit import (
    BAD_ANSWER,
    CANCELLED,
    CLOSED,
    DECLINED,
    NEEDS_PERSON,
    NO_CHOICE,
    NO_FIT,
    NOT_RUN,
    OWNER_MAY_DELEGATE,
    PAUSE_NOTE,
    TOO_FAST,
    PersonAsker,
)
from mcparr.writes.journal import Code, Refused
from mcparr.writes.limits import Limit, Refusal
from writes.confirm_rig import SEND, Held
from writes.person_rig import (
    PERSON,
    Hanging,
    Person,
    Served,
    make_rig,
    of_a_person,
    person_document,
    said,
    serving,
)
from writes.preview_rig import ARGUMENTS, KEY, NAME, Rig
from writes.test_action_sonarr import answer as answer_of
from writes.test_action_sonarr import cut
from writes.test_person_ends import expire, puts, quick, until
from writes.waiting import says_a_question_waits

pytestmark = pytest.mark.anyio


def noted(text: str) -> str:
    """``text`` where a pause can follow what it tells of."""
    return f"{text} {PAUSE_NOTE}"


MADE = "The change was made."
COOLED = "limit; a pause for this target; the last question about it ended in a no"
YES: dict[str, Any] = {"action": "accept", "content": {"decision": "Run"}}
# What a call that carried an answer says where its question is over.
ENDED = confirm.ANSWER_ENDED


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def answer(found: dict[str, Any] = YES) -> types.InputResponses:
    return {"confirm": types.ElicitResult.model_validate(found, by_name=False)}


class Legs:
    """One 2026-07-28 client that sends each leg itself, and a clock it moves before an
    answer."""

    def __init__(self, client: Any, who: Person) -> None:
        self.client = client
        self.who = who

    async def send(
        self,
        state: str | None = None,
        responses: types.InputResponses | None = None,
        *,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        return await self.client.session.call_tool(
            NAME,
            dict(ARGUMENTS) if arguments is None else arguments,
            input_responses=responses,
            request_state=state,
            allow_input_required=True,
        )

    async def ask(self) -> str:
        result = await self.send()
        assert isinstance(result, types.InputRequiredResult)
        assert result.request_state is not None
        return str(result.request_state)

    async def reply(
        self,
        state: str,
        found: dict[str, Any] = YES,
        *,
        after: float = 3.0,
        arguments: dict[str, Any] | None = None,
    ) -> types.CallToolResult:
        self.who.clock.now += after
        result = await self.send(state, answer(found), arguments=arguments)
        assert isinstance(result, types.CallToolResult)
        return result


@asynccontextmanager
async def legs(s: Served, *, who: str = "local") -> AsyncIterator[Legs]:
    """A client of the rig. The legs are sent by hand, so its person is never asked."""
    # One clock for a server: opening a client installs an asker, which holds when each question
    # went out, so the first one is put back.
    before = getattr(s, "person", None)
    asked = Person(clock=before.clock) if before is not None else Person()
    asker = s.harness.person.asker
    async with s.client(asked, who=who, mode="auto") as client:
        assert client.protocol_version == "2026-07-28"
        if before is not None:
            s.harness.person.asker = asker
        else:
            s.person = asked  # type: ignore[attr-defined]
        yield Legs(client, asked)
    assert asked.asked == []


def rows(rig: Rig) -> list[tuple[object, object]]:
    return [(r["event"], r["detail"]) for r in rig.rows()]


def names(rig: Rig) -> list[object]:
    return [r["event"] for r in rig.rows()]


def the_end(result: types.CallToolResult) -> str:
    return said(result).removeprefix(f"{NAME}: ")


# --- a yes ----------------------------------------------------------------------------------------


async def test_a_yes_in_a_second_call_sends_once_through_the_same_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        previews: list[object] = []
        real = s.harness.limits.preview

        def counted(subject: Any) -> Any:
            previews.append(subject)
            return real(subject)

        s.harness.limits.preview = counted
        first = await c.send()
        assert isinstance(first, types.InputRequiredResult)
        assert first.input_requests is not None
        asked = first.input_requests["confirm"]
        assert isinstance(asked, types.ElicitRequest)
        assert isinstance(asked.params, types.ElicitRequestFormParams)
        assert asked.params.message.startswith("Stop monitoring <<")
        assert (rows(rig), puts(rig)) == ([("asked", None)], 0)
        reads = len(rig.sonarr.log)
        result = await c.reply(str(first.request_state))
        assert said(result).startswith(MADE)
        # One preview was counted, and the answer read what a code's confirmation reads.
        assert len(previews) == 1
        assert [r for r in rig.sonarr.log[reads:] if r[0] != "GET"] == [rig.sonarr.log[-2]]
        assert len(s.harness.store) == 1
    assert puts(rig) == 1
    assert names(rig) == ["asked", "sending", "settled"]
    assert rig.rows()[1]["confirmed_by"] == "person-elicitation"
    assert rig.rows()[1]["latency_ms"] == 3000


async def test_the_clients_own_driver_gets_the_change_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()
    async with serving(rig) as s, s.client(who, mode="auto") as c:
        result = await s.ask(c)
    assert said(result).startswith(MADE)
    assert len(who.asked) == 1
    assert puts(rig) == 1


@pytest.mark.parametrize("found", [YES, {"action": "decline"}])
async def test_an_answer_over_a_new_connection_counts_and_a_repeat_gets_it_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: dict[str, Any]
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s:
        async with legs(s) as c:
            state = await c.ask()
        async with legs(s) as d:
            first = await d.reply(state, found)
        async with legs(s) as e:
            again = await e.reply(state, YES)
    assert puts(rig) == (1 if found == YES else 0)
    assert confirm.FIRST_ANSWERED in said(again)
    assert said(first).removeprefix(f"{NAME}: ") in said(again)
    assert "with this code" not in said(again)
    if found == YES:
        assert again.structured_content is not None
        assert again.structured_content["replayed"] is True


async def test_two_answers_at_once_send_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a client does after a proxy gave up on its first answer."""
    rig = make_rig(tmp_path, monkeypatch)
    held = Held(rig)
    results: list[types.CallToolResult] = []
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()

        async def one() -> None:
            results.append(await c.reply(state))

        async with anyio.create_task_group() as group:
            group.start_soon(one)
            await held.arrived.wait()
            group.start_soon(one)
            await anyio.sleep(0.2)
            held.release()
    assert rig.sonarr.faults[SEND] is held
    assert puts(rig) == 1
    assert [MADE in said(r) for r in results] == [True, True]
    assert names(rig) == ["asked", "sending", "settled"]


async def test_a_repeat_is_answered_while_the_server_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        await c.reply(state)
        rig.service.interrupt_calls()
        again = await c.reply(state)
    assert MADE in said(again)
    assert puts(rig) == 1


# --- every other answer ---------------------------------------------------------------------------

NO: dict[str, tuple[dict[str, Any], str, tuple[str, object]]] = {
    "declined": ({"action": "decline"}, DECLINED, ("declined", None)),
    "cancelled": ({"action": "cancel"}, CANCELLED, ("cancelled", None)),
    "do not run": (
        {"action": "accept", "content": {"decision": "Do not run"}},
        NOT_RUN,
        ("declined", None),
    ),
    "nothing chosen": ({"action": "accept", "content": {}}, NO_CHOICE, ("declined", None)),
    "another field": (
        {"action": "accept", "content": {"decision": "Run", "extra": "x"}},
        BAD_ANSWER,
        ("refused", "bad_answer"),
    ),
    "too fast": (YES, TOO_FAST, ("refused", "too_fast")),
}


@pytest.mark.parametrize("case", NO)
async def test_every_other_answer_sends_nothing_and_is_recorded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    found, text, end = NO[case]
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        result = await c.reply(state, found, after=0.0 if case == "too fast" else 3.0)
        # Any answer is used once: a yes after it gets the first answer.
        again = await c.reply(state)
    assert result.is_error
    assert the_end(result) == text
    assert the_end(again) == f"{confirm.FIRST_ANSWERED}\n{text}"
    assert rows(rig) == [("asked", None), end]
    assert rig.rows()[1]["confirmed_by"] == "person-elicitation"
    assert puts(rig) == 0


async def test_an_answer_to_something_else_than_the_question_is_refused_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        c.who.clock.now += 3
        result = await c.send(state, {"other": answer()["confirm"]})
    assert the_end(result) == BAD_ANSWER
    assert rows(rig) == [("asked", None), ("refused", "bad_answer")]
    assert puts(rig) == 0


async def test_a_call_with_the_state_and_no_answer_is_asked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        first = await c.send()
        again = await c.send(first.request_state)
        assert isinstance(again, types.InputRequiredResult)
        assert again.input_requests == first.input_requests
        assert rows(rig) == [("asked", None)]
        result = await c.reply(str(again.request_state))
    assert MADE in said(result)


async def test_a_client_without_a_form_on_the_second_call_leaves_the_question_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        async with s.client(None, mode="auto") as plain:
            refused = await plain.session.call_tool(
                NAME,
                dict(ARGUMENTS),
                input_responses=answer(),
                request_state=state,
                allow_input_required=True,
            )
        assert isinstance(refused, types.CallToolResult)
        assert the_end(refused) == f"{NEEDS_PERSON} {OWNER_MAY_DELEGATE}"
        assert (rows(rig), puts(rig)) == ([("asked", None)], 0)
        result = await c.reply(state)
    assert MADE in said(result)


async def test_answers_without_a_state_ask_a_new_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        result = await c.send(None, answer())
        assert isinstance(result, types.InputRequiredResult)
        assert (rows(rig), puts(rig)) == ([("asked", None)], 0)


async def test_one_question_is_open_and_a_dry_run_asks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        dry = await c.send(arguments={**ARGUMENTS, "dry_run": True})
        assert isinstance(dry, types.CallToolResult)
        assert rows(rig) == []
        await c.ask()
        second = await c.send()
        assert says_a_question_waits(the_end(second))
        assert rows(rig) == [("asked", None)]


async def test_a_question_does_not_give_the_call_more_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first call returns with the question: nothing waits inside it."""
    rig = make_rig(tmp_path, monkeypatch)
    deadlines: list[tuple[float, float]] = []
    async with serving(rig) as s, legs(s) as c:
        real = s.harness.person._record_asked

        async def record(call: Any, question: Any, preview_id: str) -> Any:
            before = call.deadline.deadline
            found = await real(call, question, preview_id)
            deadlines.append((before, call.deadline.deadline))
            return found

        s.harness.person._record_asked = record
        await c.ask()
    assert [after - before for before, after in deadlines] == [0]


# --- the state ------------------------------------------------------------------------------------


def altered(state: str) -> str:
    return state[:-4] + ("AAAA" if state[-4:] != "AAAA" else "BBBB")


async def test_the_state_holds_nothing_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        preview_id = next(iter(s.harness.person._legs))
    raw = base64.urlsafe_b64decode(state.removeprefix("v1.") + "===")
    for word in (preview_id, "Lighthouse", "sonarr", "monitored", "confirm"):
        assert word not in state
        assert word.encode() not in raw


@pytest.mark.parametrize("case", ["altered", "cut", "another token", "other arguments", "late"])
async def test_a_state_that_does_not_pass_sends_nothing_and_says_only_that_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    arguments = None
    who = "local"
    async with serving(rig) as s:
        async with legs(s) as c:
            state = await c.ask()
        if case == "altered":
            state = altered(state)
        if case == "cut":
            state = state[:-7]
        if case == "another token":
            who = "second"
        if case == "other arguments":
            arguments = {**ARGUMENTS, "dry_run": False, "instance": "sonarr-main"}
        if case == "late":
            real = time.time
            monkeypatch.setattr(time, "time", lambda: real() + 3600)
        async with legs(s, who=who) as d:
            result = await d.reply(state, arguments=arguments)
        assert result.is_error
        assert the_end(result).endswith(f"{NO_FIT} {confirm.LOOK_IF_ANSWERED}")
        assert puts(rig) == 0
        assert [r["event"] for r in rig.rows()][:1] == ["asked"]
        assert "sending" not in [r["event"] for r in rig.rows()]


async def test_a_state_from_before_a_restart_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
    later = make_rig(tmp_path, monkeypatch, lease=False)
    later.values = rig.values
    async with serving(later) as s, legs(s) as c:
        await until(lambda: s.harness.lease.held)
        result = await c.reply(state)
    assert the_end(result) == f"{NO_FIT} {confirm.LOOK_IF_ANSWERED}"
    assert later.sonarr.log == []
    assert puts(rig) == 0


# --- what was shown -------------------------------------------------------------------------------


def _reload(s: Served) -> None:
    s.rig.reload(person_document())


def _retitle(s: Served) -> None:
    s.rig.sonarr.series["title"] = "Another made-up series"


def _rechange(s: Served) -> None:
    s.rig.sonarr.series["monitored"] = False


def _lose_lease(s: Served) -> None:
    s.harness.lease.release()


def _switch_off(s: Served) -> None:
    s.rig.reload(person_document({**PERSON, "enabled": False}))


def _lower(s: Served) -> None:
    set_token_tier(s.rig.data_dir, "local", Tier.READ)


NOT_OFFERED = f"no tool named '{NAME}' is offered. {confirm.PERSON_SENT_BEFORE}"
MOVED = f"{NAME}: {of_a_person(confirm.TARGET_CHANGED)}"
CHANGED: dict[str, tuple[Callable[[Served], None], str, list[str]]] = {
    "a reload": (_reload, f"{NAME}: {confirm.VOIDED}", ["asked", "refused"]),
    "another title": (
        _retitle,
        f"{NAME}: {of_a_person(confirm.TARGET_CHANGED)} {PAUSE_NOTE}",
        ["asked", "refused"],
    ),
    "another value": (
        _rechange,
        f"{NAME}: {of_a_person(confirm.TARGET_CHANGED)} {PAUSE_NOTE}",
        ["asked", "refused"],
    ),
    # Not offered now: nothing is judged, and the question waits until it runs out.
    "a lost lease": (_lose_lease, NOT_OFFERED, ["asked"]),
    "switched off": (_switch_off, NOT_OFFERED, ["asked"]),
    "a lowered level": (_lower, f"no tool named '{NAME}' is offered", ["asked"]),
}


@pytest.mark.parametrize("change", CHANGED)
async def test_a_yes_after_something_changed_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    do, text, found = CHANGED[change]
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        do(s)
        result = await c.reply(state)
        assert result.is_error
        assert said(result) == text
        assert names(rig) == found
        assert puts(rig) == 0


async def test_a_repeat_of_a_made_change_is_answered_after_the_action_is_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        await c.reply(state)
        _switch_off(s)
        again = await c.reply(state)
    assert confirm.FIRST_ANSWERED in said(again)
    assert MADE in said(again)
    assert puts(rig) == 1


# --- the ends -------------------------------------------------------------------------------------


@pytest.mark.parametrize("late", [True, False])
async def test_an_unanswered_question_gets_one_timed_out_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        expire(s)
        await until(lambda: "timed_out" in names(rig))
        if late:
            result = await c.reply(state)
            assert the_end(result).startswith(f"{CLOSED} A pause for this target ends in about ")
    assert names(rig) == ["asked", "timed_out", *(["refused"] if late else [])]
    assert puts(rig) == 0


async def test_an_answer_after_the_preview_ran_out_is_recorded_timed_out_without_a_sweeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig, tasks=False) as s, legs(s) as c:
        s.harness.lease.acquire()
        state = await c.ask()
        expire(s)
        result = await c.reply(state)
        assert the_end(result).startswith(f"{CLOSED} A pause for this target ends in about ")
    assert names(rig) == ["asked", "timed_out", "refused"]
    assert puts(rig) == 0


async def test_close_ends_a_parked_question_and_a_later_yes_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        s.harness.person.end_all()
        await s.harness.person.write_ends()
        result = await c.reply(state)
    assert the_end(result) == noted(ENDED)
    assert rows(rig) == [("asked", None), ("cancelled", "the server stopped")]
    assert puts(rig) == 0


async def test_a_stop_of_the_server_ends_a_parked_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        await c.ask()
    assert rows(rig) == [("asked", None), ("cancelled", "the server stopped")]


async def test_an_unexpected_failure_of_an_answer_names_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()

        async def broken(call: Any) -> Any:
            raise RuntimeError("made-up text of an exception")

        s.harness.person._resume = broken
        result = await c.reply(state)
    assert the_end(result) == f"internal error. {confirm.PERSON_SENT_BEFORE}"
    assert puts(rig) == 0


async def test_a_call_that_the_stop_cuts_off_before_its_turn_says_where_to_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    arrived = anyio.Event()
    results: list[types.CallToolResult] = []
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()

        async def waits(call: Any) -> Any:
            arrived.set()
            await anyio.sleep_forever()

        s.harness.person._resume = waits

        async def one() -> None:
            results.append(await c.reply(state))

        async with anyio.create_task_group() as group:
            group.start_soon(one)
            await arrived.wait()
            rig.service.interrupt_calls()
    assert the_end(results[0]) == f"interrupted: MCParr is stopping. {confirm.PERSON_SENT_BEFORE}"


async def test_the_questions_of_ended_previews_are_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        await c.ask()
        expire(s)
        await until(lambda: len(s.harness.store) == 0)
        s.harness.store._wall = time.time
        await c.ask()
        assert len(s.harness.person._legs) == 1


# --- what both eras share, on this one ------------------------------------------------------------


async def test_the_prompt_limit_asks_nobody_and_a_no_cools_the_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = person_document({**PERSON, "limits": {"prompt_per_hour": 0}})
    rig = make_rig(tmp_path / "limit", monkeypatch, config=config)
    async with serving(rig) as s, legs(s) as c:
        result = await c.send()
    assert "questions to a person per hour" in said(result)
    assert rows(rig) == [("refused", "limit; questions to a person per hour")]

    rig = make_rig(tmp_path / "no", monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        await c.reply(await c.ask(), {"action": "decline"})
        result = await c.send()
    assert "a pause for this target" in said(result)
    assert rows(rig) == [("asked", None), ("declined", None), ("refused", COOLED)]


async def test_the_question_hides_held_values_and_has_no_numbered_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    rig.sonarr.series["title"] = f"{KEY} 192.0.2.7 [REDACTED-IP-7]"
    async with serving(rig) as s, legs(s) as c:
        first = await c.send()
    asked = first.input_requests["confirm"].params.message
    assert "[REDACTED" in asked
    for hidden in (KEY, "192.0.2.7", "[REDACTED-IP-7]", "~"):
        assert hidden not in asked, hidden


@pytest.mark.parametrize("why", ["the journal", "a cap"])
async def test_a_yes_that_is_then_refused_sends_nothing_and_ends_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)

    def refuse(*args: Any, **kwargs: Any) -> int:
        raise Refused(Code.LEASE, "not sent: this server does not hold the write lease")

    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        if why == "the journal":
            monkeypatch.setattr(rig.service.journal, "append_sending", refuse)
        else:
            monkeypatch.setattr(s.harness.limits, "confirm", lambda _: Refusal(Limit.HOURLY))
        result = await c.reply(state)
        again = await c.reply(state)
    assert result.is_error
    assert said(result).removeprefix(f"{NAME}: ") in said(again)
    assert rows(rig) == [
        ("asked", None),
        (
            "refused",
            "after_token" if why == "the journal" else "limit; changes per hour for this class",
        ),
    ]
    assert puts(rig) == 0


async def test_a_short_preview_time_leaves_a_person_four_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = person_document({**PERSON, "limits": {"preview_minutes": 1}})
    rig = make_rig(tmp_path, monkeypatch, config=config)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 200)
        result = await c.reply(state)
    assert said(result).startswith(MADE)


async def test_a_failure_that_escapes_an_answer_says_where_to_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()

        async def broken(call: Any) -> Any:
            raise RuntimeError("made-up text of an exception")

        s.harness.person.resume = broken
        result = await c.reply(state)
    assert the_end(result) == f"internal error. {confirm.PERSON_SENT_BEFORE}"


async def test_a_question_whose_action_was_away_for_a_while_can_still_be_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer while the action is not offered judges nothing and uses nothing up."""
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig, tasks=False) as s, legs(s) as c:
        s.harness.lease.acquire()
        state = await c.ask()
        s.harness.lease.release()
        away = await c.reply(state)
        assert said(away) == NOT_OFFERED
        s.harness.lease.acquire()
        result = await c.reply(state)
    assert said(result).startswith(MADE)
    assert puts(rig) == 1


async def test_a_handshake_call_cannot_answer_a_2026_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a call sends back with an answer counts on 2026-07-28 only."""
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s:
        async with legs(s) as c:
            state = await c.ask()
        async with s.client(Person(), mode="legacy") as old:
            result = await old.session.call_tool(
                NAME, dict(ARGUMENTS), input_responses=answer(), request_state=state
            )
    assert says_a_question_waits(the_end(result))
    assert puts(rig) == 0
    assert "sending" not in names(rig)


@pytest.mark.parametrize("ended_by", ["the sweeper", "close"])
@pytest.mark.parametrize("answered", ["decline", "cancel"])
async def test_a_no_after_the_question_was_ended_says_that_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answered: str, ended_by: str
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        if ended_by == "close":
            s.harness.person.end_all()
            await s.harness.person.write_ends()
        else:
            expire(s)
            await until(lambda: "timed_out" in names(rig))
        result = await c.reply(state, {"action": answered})
    if ended_by == "close":
        assert the_end(result) == noted(ENDED)
        assert names(rig) == ["asked", "cancelled"]
    else:
        assert the_end(result).startswith(f"{CLOSED} A pause for this target ends in about ")
        assert names(rig) == ["asked", "timed_out", "refused"]


async def test_questions_that_a_stop_ended_pause_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    rig.values["third"] = make_token(rig.data_dir, "third")
    set_token_tier(rig.data_dir, "third", Tier.LOCAL)
    rig.watch.refresh()
    async with serving(rig) as s:
        for who in ("local", "second", "third"):
            async with legs(s, who=who) as c:
                await c.ask()
    assert names(rig).count("cancelled") == 3
    later = make_rig(tmp_path, monkeypatch, lease=False)
    later.values = rig.values
    async with serving(later) as s, legs(s) as c:
        await until(lambda: s.harness.lease.held)
        await c.ask()
    assert names(later)[-1] == "cancelled"
    assert names(later).count("asked") == 4


async def test_a_yes_that_arrives_while_the_server_stops_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        rig.service.interrupt_calls()
        result = await c.reply(state)
    assert result.is_error
    assert the_end(result).endswith(noted("Nothing was sent."))
    assert rows(rig) == [("asked", None), ("refused", "after_token")]
    assert puts(rig) == 0


@pytest.mark.parametrize("stop", ["before the answer", "while the end is written"])
async def test_a_stop_does_not_wait_for_a_journal_that_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    real = rig.service.journal.record
    writing = threading.Event()
    go = threading.Event()

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "declined":
            writing.set()
            assert go.wait(20)
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    results: list[types.CallToolResult] = []
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()

        async def one() -> None:
            results.append(await c.reply(state, {"action": "decline"}))

        async with anyio.create_task_group() as group:
            if stop == "before the answer":
                rig.service.interrupt_calls()
            group.start_soon(one)
            if stop == "while the end is written":
                await until(writing.is_set)
                rig.service.interrupt_calls()
            try:
                with anyio.fail_after(ANSWERS_SECONDS):
                    await until(lambda: bool(results))
            finally:
                go.set()
    assert "Nothing was sent." in the_end(results[0])
    assert rows(rig) == [("asked", None), ("declined", None)]


# --- a no counts at any time ----------------------------------------------------------------------


def _restore_level(s: Served) -> None:
    set_token_tier(s.rig.data_dir, "local", Tier.LOCAL)


def _switch_on(s: Served) -> None:
    s.rig.reload(person_document())


AWAY: dict[str, tuple[Callable[[Served], None], Callable[[Served], None]]] = {
    "a reload": (_reload, lambda s: None),
    "a lost lease": (_lose_lease, lambda s: None),
    "switched off": (_switch_off, _switch_on),
    "a lowered level": (_lower, _restore_level),
}
NOES: dict[str, tuple[dict[str, Any], str]] = {
    "decline": ({"action": "decline"}, "declined"),
    "cancel": ({"action": "cancel"}, "cancelled"),
    "do not run": ({"action": "accept", "content": {"decision": "Do not run"}}, "declined"),
}


@pytest.mark.parametrize("no", NOES)
@pytest.mark.parametrize("change", AWAY)
async def test_a_no_ends_the_question_whatever_is_offered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, no: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    away, back = AWAY[change]
    found, event = NOES[no]
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        away(s)
        first = await c.reply(state, found, after=0.0)
        assert names(rig) == ["asked", event]
        again = await c.reply(state, found)
        back(s)
        later = await c.reply(state)
    assert "Nothing was sent" in said(first)
    # A level that no longer reaches the action is told nothing of a question that is over.
    if change != "a lowered level":
        assert said(first).split(": ", 1)[1] in said(again)
    assert "Nothing was sent" in said(later)
    assert (names(rig), puts(rig)) == (["asked", event], 0)


@pytest.mark.parametrize("wrong", ["token", "arguments", "client"])
async def test_a_no_that_is_not_the_questions_leaves_it_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        _lose_lease(s)
        if wrong == "arguments":
            await c.reply(state, {"action": "decline"}, arguments={**ARGUMENTS, "monitored": True})
        else:
            who, name = ("second", "scripted") if wrong == "token" else ("local", "another")
            async with s.client(None, who=who, name=name, mode="auto") as other:
                await other.session.call_tool(
                    NAME,
                    dict(ARGUMENTS),
                    input_responses=answer({"action": "decline"}),
                    request_state=state,
                    allow_input_required=True,
                )
        assert names(rig) == ["asked"]
        assert puts(rig) == 0


async def test_an_answer_from_another_client_of_the_token_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        async with s.client(Person(clock=c.who.clock), name="another", mode="auto") as other:
            c.who.clock.now += 3
            result = await other.session.call_tool(
                NAME,
                dict(ARGUMENTS),
                input_responses=answer(),
                request_state=state,
                allow_input_required=True,
            )
        assert isinstance(result, types.CallToolResult)
        assert the_end(result) == f"{NO_FIT} {confirm.LOOK_IF_ANSWERED}"
        assert (names(rig), puts(rig)) == (["asked"], 0)


# --- a question that cannot succeed ---------------------------------------------------------------


async def test_a_voided_question_gives_its_answer_again_on_a_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        _reload(s)
        first = await c.reply(state)
        again = await c.reply(state)
    assert said(first) == f"{NAME}: {confirm.VOIDED}"
    assert confirm.VOIDED in said(again)
    assert confirm.FIRST_ANSWERED in said(again)
    assert (names(rig), puts(rig)) == (["asked", "refused"], 0)


async def test_the_next_question_ends_a_voided_one_and_is_asked_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        old = await c.ask()
        _reload(s)
        new = await c.ask()
        assert names(rig) == ["asked", "refused", "asked"]
        late = await c.reply(old)
        assert confirm.VOIDED in said(late)
        made = await c.reply(new)
    assert MADE in said(made)
    assert puts(rig) == 1


async def test_a_second_question_is_told_how_long_the_first_still_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document({**PERSON, "limits": {}}))
    async with serving(rig) as s, legs(s) as c:
        store = s.harness.store
        offset = [0.0]
        wall, mono = store._wall, store._clock
        store._wall = lambda: wall() + offset[0]
        store._clock = lambda: mono() + offset[0]
        await c.ask()
        refused = await c.send()
        found = re.search(r"in up to (\d+) minutes?\.$", the_end(refused))
        assert found is not None
        minutes = int(found.group(1))
        # Not sooner than a minute before, and by the time it names.
        offset[0] = (minutes - 1) * 60 - 5
        assert says_a_question_waits(the_end(await c.send()))
        offset[0] = minutes * 60
        assert isinstance(await c.send(), types.InputRequiredResult)


# --- ends that are nobody's failure ---------------------------------------------------------------


def _raise_level(s: Served) -> None:
    set_token_tier(s.rig.data_dir, "local", Tier.DESTRUCTIVE)


async def test_a_yes_after_the_level_was_raised_says_so_and_ends_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        _raise_level(s)
        first = await c.reply(state)
        again = await c.reply(state)
        assert (names(rig), puts(rig)) == (["asked", "refused"], 0)
        new = await c.ask()
        made = await c.reply(new)
    assert said(first) == (
        f"{NAME}: The level of this token changed after this question was asked; call again. "
        "Nothing was sent."
    )
    assert confirm.LEVEL_CHANGED in said(again)
    assert MADE in said(made)
    assert puts(rig) == 1


async def test_the_next_question_after_a_raised_level_is_asked_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        old = await c.ask()
        _raise_level(s)
        await c.ask()
        assert rows(rig)[1] == ("refused", "voided")
        assert names(rig) == ["asked", "refused", "asked"]
        late = await c.reply(old)
    assert confirm.LEVEL_CHANGED in said(late)
    assert puts(rig) == 0


@pytest.mark.parametrize("change", [_reload, _raise_level])
async def test_voided_questions_pause_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Served], None]
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document({**PERSON, "limits": {}}))
    async with serving(rig) as s, legs(s) as c:
        # Three failures within an hour would pause the tool, and one would cool the series.
        for turn in range(4):
            state = await c.ask()
            if change is _reload:
                _reload(s)
            else:
                level = Tier.DESTRUCTIVE if turn % 2 == 0 else Tier.LOCAL
                set_token_tier(rig.data_dir, "local", level)
            await c.reply(state)
        state = await c.ask()
        made = await c.reply(state)
    assert MADE in said(made)
    assert [detail for event, detail in rows(rig) if event == "refused"] == ["voided"] * 4


async def test_a_voided_question_still_counts_as_a_question_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = person_document({**PERSON, "limits": {"prompt_per_hour": 2}})
    rig = make_rig(tmp_path, monkeypatch, config=document)
    async with serving(rig) as s, legs(s) as c:
        for _ in range(2):
            await c.ask()
            s.rig.reload(document)
        refused = await c.send()
    assert isinstance(refused, types.CallToolResult)
    assert "questions to a person per hour" in said(refused)
    assert names(rig).count("asked") == 2


# --- an end that a pause can follow says so -------------------------------------------------------

# With the default limits, and with one question an hour, so that any end is followed by a refusal.
LIMITS: dict[str, dict[str, object]] = {
    "default": {},
    "one question an hour": {"prompt_per_hour": 1},
}
ENDS = ["declined", "cancelled", "too fast", "bad answer", "nobody answered", "asking failed"]


class _Broken(Person):
    async def __call__(self, context: Any, params: types.ElicitRequestParams) -> Any:
        return types.ErrorData(code=-32000, message="no dialog")


async def _end_on_handshake(s: Served, end: str) -> str:
    people: dict[str, Callable[[], Person]] = {
        "declined": lambda: Person("decline"),
        "cancelled": lambda: Person("cancel"),
        "too fast": lambda: Person(seconds=0.1),
        "bad answer": lambda: Person(content={"decision": "yes"}),
        "nobody answered": Hanging,
        "asking failed": _Broken,
    }
    who = people[end]()
    async with s.client(who) as c:
        if end == "nobody answered":
            s.harness.person.asker = PersonAsker(wait=lambda _: anyio.move_on_after(0.2))
        result = await s.ask(c)
        if isinstance(who, Hanging):
            who.answer()
    return said(result)


async def _end_on_2026(c: Legs, s: Served, end: str) -> str:
    state = await c.ask()
    if end == "nobody answered":
        expire(s)
        told = said(await c.reply(state))
        s.harness.store._wall = time.time
        return told
    found = {
        "declined": {"action": "decline"},
        "cancelled": {"action": "cancel"},
        "too fast": YES,
        "bad answer": {"action": "accept", "content": {"decision": "yes"}},
    }[end]
    return said(await c.reply(state, found, after=0.0 if end == "too fast" else 3.0))


@pytest.mark.parametrize("limits", LIMITS)
@pytest.mark.parametrize(
    ("version", "end"),
    # On 2026-07-28 a question that cannot be asked is never recorded.
    [("handshake", end) for end in ENDS]
    + [("2026", end) for end in ENDS if end != "asking failed"],
)
async def test_an_end_says_that_a_pause_may_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, end: str, limits: str
) -> None:
    config = person_document({**PERSON, "limits": LIMITS[limits]})
    rig = make_rig(tmp_path, monkeypatch, config=config)
    async with serving(rig) as s:
        if version == "2026":
            async with legs(s) as c:
                told = await _end_on_2026(c, s, end)
        else:
            told = await _end_on_handshake(s, end)
        async with legs(s) as c:
            after = await c.send()
    if (version, end) == ("2026", "nobody answered"):
        # The journal shows that the question closed, so the caller's own pause is told.
        assert told.endswith("A pause for this target ends in about 10 minutes."), told
    else:
        assert told.count(PAUSE_NOTE) == 1, told
        assert not re.search(r"\d+ minutes?", told)
    assert isinstance(after, types.CallToolResult)
    assert said(after).startswith(f"{NAME}: Refused by a limit:")
    assert re.search(r"It ends in about \d+ minutes?\.", said(after))
    assert puts(rig) == 0


ONE_AN_HOUR: dict[str, Any] = {**PERSON, "limits": {"prompt_per_hour": 1}}
AFTER_YES = ["target changed", "not recorded"]


def _change(s: Served, what: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Something that keeps a yes from being sent, and that only the yes finds."""
    if what == "target changed":
        s.rig.sonarr.series["title"] += " again"
    else:

        def refuse(*args: Any, **kwargs: Any) -> int:
            raise Refused(Code.LEASE, "not sent: this server does not hold the write lease")

        monkeypatch.setattr(s.rig.service.journal, "append_sending", refuse)


async def _yes_on_handshake(s: Served, what: str, monkeypatch: pytest.MonkeyPatch) -> str:
    async def meanwhile() -> None:
        _change(s, what, monkeypatch)

    async with s.client(Person(meanwhile=meanwhile)) as c:
        return said(await s.ask(c))


@pytest.mark.parametrize(
    ("version", "what"),
    # A reload or a level change before the answer voids the question instead: no end that counts.
    [(version, what) for version in ("handshake", "2026") for what in AFTER_YES],
)
async def test_a_refused_yes_says_that_a_pause_may_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, what: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(ONE_AN_HOUR))
    async with serving(rig) as s:
        if version == "2026":
            async with legs(s) as c:
                state = await c.ask()
                _change(s, what, monkeypatch)
                told = said(await c.reply(state))
                again = said(await c.reply(state))
                assert again.count(PAUSE_NOTE) == 1, again
        else:
            told = await _yes_on_handshake(s, what, monkeypatch)
        async with legs(s) as c:
            after = await c.send()
    assert told.count(PAUSE_NOTE) == 1, told
    assert isinstance(after, types.CallToolResult)
    assert re.search(r"Refused by a limit: .* It ends in about \d+ minutes?\.", said(after))
    assert puts(rig) == 0


async def test_a_third_refused_yes_pauses_the_tool_and_each_said_that_it_may(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s:
        for _ in range(3):
            told = await _yes_on_handshake(s, "target changed", monkeypatch)
            assert told.count(PAUSE_NOTE) == 1, told
        async with legs(s) as c:
            after = await c.send()
    assert isinstance(after, types.CallToolResult)
    assert "a pause for this tool" in said(after)


@pytest.mark.parametrize("change", [_reload, _raise_level])
async def test_a_voided_question_speaks_of_no_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Served], None]
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        change(s)
        first = said(await c.reply(state))
        again = said(await c.reply(state))
    assert PAUSE_NOTE not in first + again


# --- a preview that runs out while the end is written ---------------------------------------------


@pytest.mark.parametrize("offered", [True, False])
@pytest.mark.parametrize("no", ["declined", "cancelled"])
async def test_a_no_is_answered_as_one_though_the_preview_runs_out_while_it_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no: str, offered: bool
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    real = rig.service.journal.record
    async with serving(rig) as s, legs(s) as c:

        def record(event: str, *args: Any, **kwargs: Any) -> None:
            if event == no:
                expire(s)
                time.sleep(0.2)
            real(event, *args, **kwargs)

        monkeypatch.setattr(rig.service.journal, "record", record)
        state = await c.ask()
        if not offered:
            _lose_lease(s)
        told = the_end(
            await c.reply(state, {"action": {"declined": "decline", "cancelled": "cancel"}[no]})
        )
    assert told == {"declined": DECLINED, "cancelled": CANCELLED}[no]
    assert names(rig) == ["asked", no]


# --- a series whose title reads like MCParr's own words -------------------------------------------

TITLES = ["Never call again.", "Do not preview again", PAUSE_NOTE, MADE]


def _fate(rig: Rig, fate: str) -> None:
    """What the app does with the one send."""
    if fate == "refused":
        rig.sonarr.faults[SEND] = answer_of(400)
    elif fate == "unknown":
        rig.sonarr.faults[SEND] = cut(httpx.ReadTimeout)


def _first_lines(text: str) -> tuple[str, str]:
    """The answer's own first line, under the heading of a repeat where there is one, and
    everything."""
    return text.removeprefix(f"{NAME}: ").removeprefix(f"{confirm.FIRST_ANSWERED}\n").split("\n")[
        0
    ], text


def _speaks_of_a_pause(text: str, expected: bool) -> None:
    first, _ = _first_lines(text)
    assert first.count(PAUSE_NOTE) == int(expected), text
    assert first.endswith(PAUSE_NOTE) is expected, text


@pytest.mark.parametrize("title", TITLES)
@pytest.mark.parametrize("fate", ["made", "refused", "unknown"])
@pytest.mark.parametrize("version", ["handshake", "2026"])
async def test_a_title_neither_brings_nor_keeps_away_the_word_of_a_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, fate: str, title: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    rig.sonarr.series["title"] = title
    _fate(rig, fate)
    expected = fate != "made"
    repeats: list[str] = []
    async with serving(rig) as s:
        if version == "2026":
            async with legs(s) as c:
                state = await c.ask()
                told = said(await c.reply(state))
                repeats.append(said(await c.reply(state)))
                # Kept for a repeat also once the action is no longer offered.
                rig.reload(person_document({**PERSON, "enabled": False}))
                repeats.append(said(await c.reply(state)))
        else:
            async with s.client(Person()) as c:
                told = said(await s.ask(c))
    assert title in told
    _speaks_of_a_pause(told, expected)
    for again in repeats:
        assert confirm.FIRST_ANSWERED in again, again
        _speaks_of_a_pause(again, expected)
    assert puts(rig) == 1


# --- an answer after its question closed ----------------------------------------------------------

LATE = "gate; late answer"


def later(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + seconds)


async def closed_by_time(s: Served, monkeypatch: pytest.MonkeyPatch, seconds: float = 360) -> str:
    """A question that nobody answered, ``seconds`` ago by the time of day: the seal of its state
    has run out too."""
    async with legs(s) as c:
        state = await c.ask()
    expire(s)
    await until(lambda: "timed_out" in names(s.rig))
    later(monkeypatch, seconds)
    return state


async def test_a_late_answer_says_that_the_question_closed_and_is_recorded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s:
        state = await closed_by_time(s, monkeypatch)
        async with legs(s) as c:
            first = await c.reply(state)
            again = await c.reply(state)
    assert first.is_error
    assert again.is_error
    assert the_end(first).startswith(f"{CLOSED} A pause for this target ends in about ")
    assert the_end(again) == the_end(first)
    assert rows(rig) == [("asked", None), ("timed_out", None), ("refused", LATE)]
    asked, _, late = rig.rows()
    for column in ("attempt", "token_id", "tool", "instance", "target", "target_ref"):
        assert late[column] == asked[column]
    assert puts(rig) == 0


async def test_a_late_answers_row_starts_no_pause_and_counts_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Past the ten minutes of the target's pause, which the row of the answer starts no anew.
    config = person_document({**PERSON, "limits": {"cooldown_minutes": 10}})
    rig = quick(make_rig(tmp_path, monkeypatch, config=config))
    async with serving(rig) as s:
        state = await closed_by_time(s, monkeypatch)
        real = s.harness.limits._monotonic
        s.harness.limits._monotonic = lambda: real() + 700
        wall = s.harness.limits._wall
        s.harness.limits._wall = lambda: wall() + 700
        later(monkeypatch, 700)
        async with legs(s) as c:
            told = await c.reply(state)
            assert the_end(told) == f"{CLOSED} Call again."
            next_one = await c.send()
    assert isinstance(next_one, types.InputRequiredResult)
    # The next question was still open when the server closed.
    assert names(rig) == ["asked", "timed_out", "refused", "asked", "cancelled"]


@pytest.mark.parametrize("case", ["altered", "another token", "other arguments"])
async def test_an_old_state_that_is_not_this_calls_stays_vague(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    arguments, who = None, "local"
    async with serving(rig) as s:
        state = await closed_by_time(s, monkeypatch)
        if case == "altered":
            state = altered(state)
        if case == "another token":
            who = "second"
        if case == "other arguments":
            arguments = {**ARGUMENTS, "dry_run": False, "instance": "sonarr-main"}
        async with legs(s, who=who) as d:
            result = await d.reply(state, arguments=arguments)
    assert the_end(result).endswith(f"{NO_FIT} {confirm.LOOK_IF_ANSWERED}")
    assert names(rig)[:2] == ["asked", "timed_out"]
    assert LATE not in [r["detail"] for r in rig.rows()]


async def test_an_old_state_of_an_answered_question_does_not_say_nothing_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        assert MADE in said(await c.reply(state))
        later(monkeypatch, 360)
        result = await c.reply(state)
    assert the_end(result) == f"{NO_FIT} {confirm.LOOK_IF_ANSWERED}"
    assert LATE not in [r["detail"] for r in rig.rows()]
    assert puts(rig) == 1


async def test_a_late_answer_that_comes_before_the_sweeper_finds_the_question_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig, tasks=False) as s, legs(s) as c:
        s.harness.lease.acquire()
        state = await c.ask()
        expire(s)
        later(monkeypatch, 360)
        result = await c.reply(state)
    assert the_end(result).startswith(f"{CLOSED} A pause for this target ends in about ")
    assert names(rig) == ["asked", "timed_out", "refused"]


def ran_out_of(rig: Rig, questions: int) -> bool:
    return names(rig).count("timed_out") == questions


@pytest.mark.parametrize(
    ("limits", "told"),
    [
        ({"cooldown_minutes": "off"}, "Call again."),
        # The third question in a row that nobody answered pauses the tool.
        ({"cooldown_minutes": "off"}, "A pause for this tool ends in about 60 minutes."),
    ],
    ids=["no pause", "the tool's"],
)
async def test_a_late_answer_tells_the_pause_that_the_next_call_meets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: dict[str, Any], told: str
) -> None:
    config = person_document({**PERSON, "limits": limits})
    rig = quick(make_rig(tmp_path, monkeypatch, config=config))
    questions = 3 if "tool" in told else 1
    async with serving(rig) as s:
        for asked in range(1, questions + 1):
            s.harness.store._wall = time.time
            async with legs(s) as c:
                state = await c.ask()
            expire(s)
            await until(partial(ran_out_of, rig, asked))
        later(monkeypatch, 360)
        async with legs(s) as c:
            result = await c.reply(state)
    assert the_end(result) == f"{CLOSED} {told}"


async def test_a_late_answer_stays_vague_where_the_journal_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s:
        state = await closed_by_time(s, monkeypatch)

        def broken(attempt: str | None = None) -> list[dict[str, object]]:
            raise Refused(Code.UNREAD, "the journal cannot be read")

        monkeypatch.setattr(s.rig.service.journal, "rows", broken)
        async with legs(s) as c:
            result = await c.reply(state)
    assert the_end(result).endswith(f"{NO_FIT} {confirm.LOOK_IF_ANSWERED}")


async def test_an_answer_to_a_question_that_ran_out_stays_vague_where_no_row_can_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also on the path where the state still passes, with the preview gone."""
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        expire(s)
        await until(lambda: "timed_out" in names(rig))

        def broken(attempt: str | None = None) -> list[dict[str, object]]:
            raise Refused(Code.UNREAD, "the journal cannot be read")

        with monkeypatch.context() as patched:
            patched.setattr(s.rig.service.journal, "rows", broken)
            result = await c.reply(state)
    assert the_end(result) == noted(ENDED)


async def test_an_old_state_without_an_answer_says_closed_and_adds_no_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s:
        state = await closed_by_time(s, monkeypatch)
        async with legs(s) as c:
            result = await c.send(state)
    assert isinstance(result, types.CallToolResult)
    assert the_end(result).startswith(CLOSED)
    assert names(rig) == ["asked", "timed_out"]


async def test_a_late_answer_tells_no_minutes_of_another_callers_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = person_document({**PERSON, "limits": {"cooldown_minutes": 10}})
    rig = quick(make_rig(tmp_path, monkeypatch, config=config))
    async with serving(rig) as s:
        state = await closed_by_time(s, monkeypatch)
        # Past the first question's pause, so that another token can be asked.
        mono, wall = s.harness.limits._monotonic, s.harness.limits._wall
        s.harness.limits._monotonic = lambda: mono() + 700
        s.harness.limits._wall = lambda: wall() + 700
        written = s.rig.service.journal._wall
        s.rig.service.journal._wall = lambda: written() + 700
        later(monkeypatch, 700)
        s.harness.store._wall = time.time
        async with legs(s, who="second") as d:
            await d.reply(await d.ask(), {"action": "decline"})
        assert names(rig) == ["asked", "timed_out", "asked", "declined"]
        async with legs(s) as c:
            result = await c.reply(state)
    assert the_end(result) == f"{CLOSED} {PAUSE_NOTE}"


async def test_late_answers_at_once_are_recorded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s:
        state = await closed_by_time(s, monkeypatch)
        journal = s.rig.service.journal
        real = journal.rows
        results: list[types.CallToolResult] = []

        def slow(attempt: str | None = None) -> list[dict[str, object]]:
            found = real(attempt)
            time.sleep(0.2)
            return found

        async with legs(s) as c:

            async def reply() -> None:
                results.append(await c.send(state, answer()))

            with monkeypatch.context() as patched:
                patched.setattr(journal, "rows", slow)
                async with anyio.create_task_group() as group:
                    for _ in range(4):
                        group.start_soon(reply)
    assert len(results) == 4
    assert all(the_end(result).startswith(CLOSED) for result in results)
    assert rows(rig) == [("asked", None), ("timed_out", None), ("refused", LATE)]


async def test_a_late_answer_that_cannot_be_recorded_still_says_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    async with serving(rig) as s:
        state = await closed_by_time(s, monkeypatch)
        tried: list[str] = []

        def full(event: str, *args: object, **kwargs: object) -> None:
            tried.append(event)
            raise Refused(Code.UNWRITABLE, "the journal cannot be written")

        with monkeypatch.context() as patched:
            patched.setattr(s.rig.service.journal, "record", full)
            async with legs(s) as c:
                result = await c.reply(state)
    assert tried == ["refused"]
    assert the_end(result).startswith(CLOSED)
    assert names(rig) == ["asked", "timed_out"]
