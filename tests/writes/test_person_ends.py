"""Questions to a person that end without an answer: the sweeper, a stop and the server's close.
Each ends with one row, and nothing is sent."""

from __future__ import annotations

import fcntl
import functools
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import mcp_types as types
import pytest

from mcparr.stop import ANSWERS_SECONDS
from mcparr.tokens import make_token, set_token_tier
from mcparr.writes import confirm, person, preview
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import Tier
from mcparr.writes.elicit import DECLINED, PAUSE_NOTE, TIMED_OUT
from mcparr.writes.harness import HEALTH_PENDING
from mcparr.writes.journal import Code, Refused
from mcparr.writes.preview import Call
from writes.confirm_rig import Held
from writes.person_rig import (
    Hanging,
    Person,
    Served,
    make_rig,
    of_a_person,
    person_document,
    said,
    serving,
)
from writes.preview_rig import ARGUMENTS, NAME, OTHER_KEY, SWITCHES, Rig, code_of

pytestmark = pytest.mark.anyio


def noted(text: str) -> str:
    """``text`` where a pause can follow what it tells of."""
    return f"{text} {PAUSE_NOTE}"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def events(rig: Rig) -> list[object]:
    return [r["event"] for r in rig.rows()]


def puts(rig: Rig) -> int:
    return sum(1 for request in rig.sonarr.log if request[0] != "GET")


async def until(found: Callable[[], bool]) -> None:
    with anyio.fail_after(10):
        while not found():
            await anyio.sleep(0.02)


def quick(rig: Rig) -> Rig:
    """What waits to be written is tried again at once."""
    assert rig.service.harness is not None
    rig.service.harness.settle_every = 0.05
    return rig


class Asking:
    """One call that asks, while the test does something else."""

    def __init__(self, served: Served, client: Any) -> None:
        self.served = served
        self.client = client
        self.results: list[types.CallToolResult] = []

    async def __call__(self) -> None:
        self.results.append(await self.served.ask(self.client))


def expire(served: Served) -> None:
    served.harness.store._wall = lambda: time.time() + 10_000


@pytest.mark.parametrize("late", ["a yes", "nothing"])
async def test_an_unanswered_question_gets_one_timed_out_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: str
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    who = Hanging()
    async with serving(rig) as s, s.client(who) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            await who.arrived.wait()
            expire(s)
            # The sweeper records it while the call still waits.
            await until(lambda: "timed_out" in events(rig))
            if late == "a yes":
                who.answer()
            else:
                group.cancel_scope.cancel()
    assert events(rig) == ["asked", "timed_out"]
    assert puts(rig) == 0
    if late == "a yes":
        assert said(asking.results[0]) == f"{NAME}: {noted(confirm.QUESTION_ENDED)}"


async def test_a_yes_after_the_preview_ran_out_is_recorded_timed_out_without_a_sweeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()
    async with serving(rig, tasks=False) as s, s.client(who) as c:
        rig.service.harness.lease.acquire()  # type: ignore[union-attr]

        async def meanwhile() -> None:
            expire(s)

        who.meanwhile = meanwhile
        result = await s.ask(c)
    assert said(result) == f"{NAME}: {TIMED_OUT}"
    assert events(rig) == ["asked", "timed_out"]
    assert puts(rig) == 0


@pytest.mark.parametrize("end", ["timed_out", "declined"])
async def test_an_end_that_cannot_be_written_is_written_later_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    real = rig.service.journal.record
    failures = [None, None, None]

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == end and failures:
            failures.pop()
            raise Refused(Code.UNWRITABLE, "no")
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    who = Hanging() if end == "timed_out" else Person("decline")
    async with serving(rig) as s, s.client(who) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            if isinstance(who, Hanging):
                await who.arrived.wait()
                expire(s)
            await until(lambda: end in events(rig))
            if isinstance(who, Hanging):
                who.answer()
        await anyio.sleep(0.3)
    if end == "declined":
        assert said(asking.results[0]) == f"{NAME}: {DECLINED}"
    assert failures == []
    assert events(rig) == ["asked", end]
    assert puts(rig) == 0


async def test_a_stop_ends_a_waiting_question_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Hanging()
    async with serving(rig) as s, s.client(who) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            await who.arrived.wait()
            with anyio.fail_after(5):
                rig.service.interrupt_calls()
                await until(lambda: bool(asking.results))
                await rig.service.close_actions()
            who.answer()
    assert said(asking.results[0]) == f"{NAME}: interrupted: MCParr is stopping. Nothing was sent."
    assert [(r["event"], r["detail"]) for r in rig.rows()] == [
        ("asked", None),
        ("cancelled", "the server stopped"),
    ]
    assert puts(rig) == 0


async def test_close_ends_a_question_still_open_and_a_later_yes_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Hanging()
    async with serving(rig) as s, s.client(who) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            await who.arrived.wait()
            with anyio.fail_after(5):
                await rig.service.close_actions()
            assert events(rig) == ["asked", "cancelled"]
            # The lease is given up, waiting or not; taken again, the yes still sends nothing.
            assert s.harness.lease.acquire()
            who.answer()
    assert said(asking.results[0]) == f"{NAME}: {noted(confirm.QUESTION_ENDED)}"
    assert events(rig) == ["asked", "cancelled"]
    assert rig.rows()[1]["detail"] == "the server stopped"
    assert puts(rig) == 0


async def test_close_while_the_question_is_recorded_asks_nobody_and_ends_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    real = rig.service.journal.record
    writing, go = threading.Event(), threading.Event()

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "asked":
            writing.set()
            assert go.wait(10)
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            await until(writing.is_set)
            s.harness.person.end_all()
            await s.harness.person.write_ends()
            go.set()
    assert who.asked == []
    assert said(asking.results[0]) == f"{NAME}: {noted(confirm.QUESTION_ENDED)}"
    assert events(rig) == ["asked", "cancelled"]
    assert puts(rig) == 0


async def test_a_call_the_client_gives_up_is_recorded_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    who = Hanging()
    async with serving(rig) as s, s.client(who) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            await who.arrived.wait()
            group.cancel_scope.cancel()
        await until(lambda: len(events(rig)) == 2)
        who.answer()
    assert events(rig) == ["asked", "cancelled"]
    assert rig.rows()[1]["detail"] == "the call was cut off"
    assert puts(rig) == 0


async def test_a_server_that_asks_nobody_sweeps_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(dict(SWITCHES)))
    assert rig.service.harness is not None
    swept: list[object] = []
    monkeypatch.setattr(rig.service.harness.store, "sweep", swept.append)
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        first = await s.ask(c)
        code = code_of(first.model_dump(by_alias=True))
        result = await c.call_tool(NAME, {**ARGUMENTS, "confirm_token": code})
        await anyio.sleep(0.2)
    assert result.is_error is False, said(result)
    assert (swept, who.asked) == ([], [])
    assert events(rig) == ["sending", "settled"]


async def test_a_stop_after_the_yes_and_before_the_row_uses_the_preview_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    real = rig.service.harness.limits.confirm  # type: ignore[union-attr]
    who = Person()
    async with serving(rig) as s, s.client(who) as c:

        async def meanwhile() -> None:
            # The limits are asked next in a worker thread; the stop comes from there.
            def stop(subject: Any) -> Any:
                anyio.from_thread.run_sync(rig.service.interrupt_calls)
                return real(subject)

            monkeypatch.setattr(s.harness.limits, "confirm", stop)

        who.meanwhile = meanwhile
        result = await s.ask(c)
    assert said(result) == f"{NAME}: interrupted: MCParr is stopping. Nothing was sent."
    assert [(r["event"], r["detail"]) for r in rig.rows()] == [
        ("asked", None),
        ("refused", "after_token"),
    ]
    assert puts(rig) == 0


async def test_an_error_after_the_send_is_answered_without_a_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)

    def broken(*args: Any) -> Any:
        raise RuntimeError("made up")

    monkeypatch.setattr(rig.service.harness.confirms, "_said", broken)  # type: ignore[union-attr]
    async with serving(rig) as s, s.client(Person()) as c:
        result = await s.ask(c)
    assert said(result) == f"{NAME}: {confirm.PERSON_UNCERTAIN.format(app='Sonarr')}"
    assert puts(rig) == 1
    assert events(rig) == ["asked", "sending", "settled"]


async def test_a_stop_during_the_send_says_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    held = Held(rig)
    async with serving(rig) as s, s.client(Person()) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            await held.arrived.wait()
            rig.service.interrupt_calls()
            held.release()
    told = said(asking.results[0])
    assert told.startswith("The change was made.")
    assert "code" not in told
    assert "Nothing was sent" not in told
    assert puts(rig) == 1
    assert events(rig) == ["asked", "sending", "settled"]


@pytest.mark.parametrize("sent", [False, True])
def test_a_person_call_that_is_cut_off_is_told_of_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    assert rig.service.harness is not None
    call = Call(
        ctx=None,  # type: ignore[arg-type]
        action=SET_MONITORED,
        arguments={},
        began=rig.service.held_now(),
        client="made-up",
        address=None,
        token_id="made-up",
        person=True,
        in_turn=True,
        may_have_sent=lambda: sent,
    )
    reply = rig.service.harness.confirms.cut_off(call, stopping=False)
    said_then = confirm.PERSON_UNCERTAIN.format(app="Sonarr") if sent else "Nothing was sent."
    assert reply.text == f"timed out. {said_then}"


def borrowed(served: Served) -> list[int]:
    harness = served.harness
    return [
        pool.borrowed_tokens
        for pool in (harness.confirms.pool, harness.ending, harness.previews.pool)
    ]


async def test_a_question_that_waits_holds_no_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Hanging()
    async with serving(rig) as s, s.client(who) as c, anyio.create_task_group() as group:
        group.start_soon(Asking(s, c))
        await who.arrived.wait()
        await until(lambda: borrowed(s) == [0, 0, 0])
        who.answer()
    assert events(rig) == ["asked", "sending", "settled"]


async def test_a_yes_that_waits_too_long_for_a_thread_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()
    holders = [object() for _ in range(confirm.THREADS)]
    async with serving(rig) as s, s.client(who) as c:
        s.harness.confirms.prepare_seconds = 0.3

        async def meanwhile() -> None:
            for holder in holders:
                await s.harness.confirms.pool.acquire_on_behalf_of(holder)

        who.meanwhile = meanwhile
        try:
            with anyio.fail_after(10):
                result = await s.ask(c)
        finally:
            for holder in holders:
                s.harness.confirms.pool.release_on_behalf_of(holder)
    assert said(result) == f"{NAME}: {of_a_person(confirm.BUSY)} Nothing was sent. {PAUSE_NOTE}"
    assert [(r["event"], r["detail"]) for r in rig.rows()] == [
        ("asked", None),
        ("refused", "after_token"),
    ]
    assert puts(rig) == 0


async def test_an_end_whose_write_hangs_does_not_hold_the_answer_and_is_stored_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    real = rig.service.journal.record
    go = threading.Event()

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "declined":
            assert go.wait(20)
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    monkeypatch.setattr(person, "ROW_SECONDS", 0.3)
    async with serving(rig) as s, s.client(Person("decline")) as c:
        with anyio.fail_after(5):
            result = await s.ask(c)
        assert events(rig) == ["asked"]
        # The settle loop tries the same end meanwhile.
        await anyio.sleep(0.2)
        go.set()
        await until(lambda: not s.harness.person._ends)
        await anyio.sleep(0.2)
    assert said(result) == f"{NAME}: {DECLINED}"
    assert events(rig) == ["asked", "declined"]


async def test_a_value_replaced_while_a_person_is_asked_is_in_no_column_of_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    rig.sonarr.series["title"] = f"A series {OTHER_KEY}"
    who = Person("decline")
    async with serving(rig) as s, s.client(who) as c:

        async def meanwhile() -> None:
            rig.env["OTHER_KEY"] = "fake-new-key-3333"
            rig.service.use(rig.load())
            rig.record()

        who.meanwhile = meanwhile
        await s.ask(c)
    assert OTHER_KEY not in who.asked[0]
    asked, declined = rig.rows()
    assert OTHER_KEY not in str(asked) + str(declined)
    assert declined["target"] == "[withheld]"
    assert "held_value_removed" in str(declined["detail"])


@pytest.mark.parametrize("sent", [False, True])
async def test_an_unexpected_failure_of_a_person_call_names_no_code_and_no_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    rig = make_rig(tmp_path, monkeypatch)

    async def broken(call: Call, ask: Any) -> Any:
        call.person = True
        call.may_have_sent = lambda: sent
        raise RuntimeError("made-up text of an exception")

    async with serving(rig) as s, s.client(Person()) as c:
        monkeypatch.setattr(s.harness.person, "answer", broken)
        result = await s.ask(c)
    then = confirm.PERSON_UNCERTAIN.format(app="Sonarr") if sent else "Nothing was sent."
    assert said(result) == f"{NAME}: internal error. {then}"


async def test_the_question_is_recorded_in_a_confirmation_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    real = rig.service.journal.record
    used: list[int] = []
    async with serving(rig) as s, s.client(Person("decline")) as c:

        def record(event: str, *args: Any, **kwargs: Any) -> None:
            if event == "asked":
                used.append(s.harness.confirms.pool.borrowed_tokens)
            real(event, *args, **kwargs)

        monkeypatch.setattr(rig.service.journal, "record", record)
        await s.ask(c)
    assert used == [1]


def three_tokens(rig: Rig) -> Rig:
    """``rig`` with a third token that may change things: one question is open per token."""
    rig.values["third"] = make_token(rig.data_dir, "third")
    set_token_tier(rig.data_dir, "third", Tier.LOCAL)
    rig.watch.refresh()
    return rig


async def open_questions(served: Served, group: Any, people: list[Hanging]) -> list[str]:
    """One question per person, each on a token of its own. Returns where the answers come."""
    results: list[str] = []

    async def ask(who: str, person_: Hanging) -> None:
        async with served.client(person_, who=who) as c:
            results.append(said(await served.ask(c)))

    # One after another: each client that opens puts its own asker in place.
    for who, person_ in zip(("local", "second", "third"), people, strict=False):
        group.start_soon(ask, who, person_)
        with anyio.fail_after(10):
            await person_.arrived.wait()
    return results


def ends_by_attempt(rig: Rig) -> list[list[object]]:
    found: dict[object, list[object]] = {}
    for row in rig.rows():
        found.setdefault(row["attempt"], []).append(row["event"])
    return list(found.values())


@pytest.mark.parametrize("open_at_stop", [1, 3])
async def test_a_stop_with_a_journal_that_hangs_still_answers_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_at_stop: int
) -> None:
    rig = three_tokens(make_rig(tmp_path, monkeypatch))
    real = rig.service.journal.record
    go = threading.Event()

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "cancelled":
            assert go.wait(20)
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    people = [Hanging() for _ in range(open_at_stop)]
    async with serving(rig) as s, anyio.create_task_group() as group:
        results = await open_questions(s, group, people)
        rig.service.interrupt_calls()
        try:
            with anyio.fail_after(ANSWERS_SECONDS):
                await until(lambda: len(results) == open_at_stop)
        finally:
            go.set()
        for person_ in people:
            person_.answer()
    assert all("Nothing was sent." in text for text in results)
    assert ends_by_attempt(rig) == [["asked", "cancelled"]] * open_at_stop


async def test_close_that_gives_up_on_a_journal_still_leaves_one_end_for_each_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal answers again after close() has stopped waiting for it, inside the time the
    process still has: every question gets its end, not only the first."""
    rig = three_tokens(make_rig(tmp_path, monkeypatch))
    real = rig.service.journal.record
    go = threading.Event()

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "cancelled":
            assert go.wait(20)
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    people = [Hanging(), Hanging(), Hanging()]
    async with serving(rig) as s, anyio.create_task_group() as group:
        await open_questions(s, group, people)
        s.harness.last_retry_seconds = 0.05
        rig.service.interrupt_calls()
        try:
            with anyio.fail_after(5):
                await rig.service.close_actions()
            assert events(rig) == ["asked", "asked", "asked"]
        finally:
            go.set()
        await until(lambda: len(events(rig)) == 6)
        for person_ in people:
            person_.answer()
    assert ends_by_attempt(rig) == [["asked", "cancelled"]] * 3


@pytest.mark.parametrize("questions", [1, 3])
async def test_a_change_end_that_hangs_holds_no_question_end_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, questions: int
) -> None:
    """A real change's end that waits, with the periodic retry in its thread, and a second whose
    call still waits for it: the two hold every thread the changes' ends have."""
    rig = quick(three_tokens(make_rig(tmp_path, monkeypatch)))
    go = threading.Event()
    tries: list[str] = []

    def hangs(attempt: str, *args: Any, **kwargs: Any) -> bool:
        tries.append(attempt)
        assert go.wait(20)
        return True

    monkeypatch.setattr(rig.service.journal, "settle", hangs)
    people = [Hanging() for _ in range(questions)]
    async with serving(rig) as s, anyio.create_task_group() as group:
        s.harness.settler.patience = 0.05
        assert not await s.harness.settler.settle("0" * 32, "applied", row_known=False)
        # The first try left its thread; the second is the periodic one, which keeps its turn.
        await until(lambda: len(tries) == 2)
        await open_questions(s, group, people)
        s.harness.settler.patience = 30
        group.start_soon(
            functools.partial(s.harness.settler.settle, "1" * 32, "applied", row_known=False)
        )
        await until(lambda: "1" * 32 in tries)
        assert s.harness.ending.available_tokens == 0
        s.harness.last_retry_seconds = 0.05
        rig.service.interrupt_calls()
        async with anyio.create_task_group() as closing:
            closing.start_soon(rig.service.close_actions)
            try:
                await until(lambda: events(rig).count("cancelled") == questions)
            finally:
                go.set()
        for person_ in people:
            person_.answer()
    assert ends_by_attempt(rig) == [["asked", "cancelled"]] * questions


async def test_a_lock_that_is_never_given_holds_a_stop_once_not_once_per_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = three_tokens(make_rig(tmp_path, monkeypatch))
    monkeypatch.setattr(person, "LAST_WRITES_SECONDS", 1.0)
    real = rig.service.journal.record
    tried: list[float] = []

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event != "cancelled":
            real(event, *args, **kwargs)
            return
        try:
            real(event, *args, **kwargs)
        finally:
            tried.append(time.monotonic())

    monkeypatch.setattr(rig.service.journal, "record", record)
    people = [Hanging(), Hanging(), Hanging()]
    async with serving(rig) as s, anyio.create_task_group() as group:
        await open_questions(s, group, people)
        s.harness.last_retry_seconds = 0.05
        fd = os.open(rig.data_dir, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            began = time.monotonic()
            rig.service.interrupt_calls()
            await rig.service.close_actions()
            await until(lambda: len(tried) >= 3)
            assert events(rig) == ["asked", "asked", "asked"]
        finally:
            os.close(fd)
        for person_ in people:
            person_.answer()
    # Each waiting its own would be 15 seconds.
    assert 0.9 < tried[2] - began < 4.0


async def test_a_change_that_ends_during_a_stop_is_written_between_the_questions_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow disk, and a yes on its way when the stop comes: its end is not behind all the
    questions' ends, and it is not ended as a question."""
    rig = three_tokens(make_rig(tmp_path, monkeypatch))
    rig.values["fourth"] = make_token(rig.data_dir, "fourth")
    set_token_tier(rig.data_dir, "fourth", Tier.LOCAL)
    rig.watch.refresh()
    journal = rig.service.journal
    real = journal._insert

    def insert(*args: Any) -> Any:
        time.sleep(0.2)
        return real(*args)

    held = Held(rig)
    people = [Hanging(), Hanging(), Hanging()]
    async with serving(rig) as s, anyio.create_task_group() as group:
        await open_questions(s, group, people)
        async with s.client(Person(), who="fourth") as c:
            sending = Asking(s, c)
            async with anyio.create_task_group() as yes:
                yes.start_soon(sending)
                await until(lambda: puts(rig) == 1)
                monkeypatch.setattr(journal, "_insert", insert)
                rig.service.interrupt_calls()
                async with anyio.create_task_group() as closing:
                    closing.start_soon(rig.service.close_actions)
                    await until(lambda: "cancelled" in events(rig))
                    held.release()
        for person_ in people:
            person_.answer()
    found = events(rig)
    assert found.count("cancelled") == 3
    assert found.index("settled") < len(found) - 1 - found[::-1].index("cancelled")
    assert ["asked", "sending", "settled"] in ends_by_attempt(rig)


async def test_a_change_that_does_not_end_holds_no_question_end_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = three_tokens(make_rig(tmp_path, monkeypatch))
    rig.values["fourth"] = make_token(rig.data_dir, "fourth")
    set_token_tier(rig.data_dir, "fourth", Tier.LOCAL)
    rig.watch.refresh()
    held = Held(rig)
    people = [Hanging(), Hanging(), Hanging()]
    async with serving(rig) as s, anyio.create_task_group() as group:
        await open_questions(s, group, people)
        async with s.client(Person(), who="fourth") as c:
            sending = Asking(s, c)
            async with anyio.create_task_group() as yes:
                yes.start_soon(sending)
                await until(lambda: puts(rig) == 1)
                s.harness.last_apply_seconds = 30
                rig.service.interrupt_calls()
                async with anyio.create_task_group() as closing:
                    closing.start_soon(rig.service.close_actions)
                    try:
                        # The close still waits for the change.
                        await until(lambda: events(rig).count("cancelled") == 3)
                        assert "settled" not in events(rig)
                    finally:
                        held.release()
        for person_ in people:
            person_.answer()
    assert events(rig).count("settled") == 1
    assert events(rig).count("cancelled") == 3


async def test_a_slow_journal_costs_no_question_its_end_where_another_writes_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writes that take longer together than the time a stop gives a lock that is not given: each
    one written gives the next that time again."""
    rig = three_tokens(make_rig(tmp_path, monkeypatch))
    monkeypatch.setattr(person, "LAST_WRITES_SECONDS", 0.5)
    real = rig.service.journal.record
    others: list[threading.Timer] = []

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event != "cancelled":
            real(event, *args, **kwargs)
            return
        real(event, *args, **kwargs)
        time.sleep(0.4)
        # Another process writes for a moment, right after each end.
        fd = os.open(rig.data_dir, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        others.append(threading.Timer(0.2, os.close, [fd]))
        others[-1].start()

    monkeypatch.setattr(rig.service.journal, "record", record)
    people = [Hanging(), Hanging(), Hanging()]
    async with serving(rig) as s, anyio.create_task_group() as group:
        await open_questions(s, group, people)
        s.harness.last_retry_seconds = 0.05
        rig.service.interrupt_calls()
        await rig.service.close_actions()
        await until(lambda: events(rig).count("cancelled") == 3)
        for person_ in people:
            person_.answer()
    for other in others:
        other.join()


async def test_close_ends_a_question_whose_row_was_still_being_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    real = rig.service.journal.record
    storing = threading.Event()
    go = threading.Event()

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "asked":
            storing.set()
            assert go.wait(20)
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    who = Hanging()
    async with serving(rig) as s, s.client(who) as c, anyio.create_task_group() as group:
        group.start_soon(Asking(s, c))
        await until(storing.is_set)
        # The row is stored during the close, after its first look at what waits.
        s.harness.last_retry_seconds = 60
        # As in a stop, the call that asked waits for no end of its own.
        monkeypatch.setattr(rig.service, "_stopping", True)
        person = s.harness.person
        looked = anyio.Event()
        write_ends = person.write_ends

        async def look() -> None:
            await write_ends()
            looked.set()

        async def stored_late() -> None:
            await looked.wait()
            go.set()

        async def changes() -> None:
            # What the close does between its two looks lasts until the row is stored.
            await until(lambda: not person._storing)

        monkeypatch.setattr(person, "write_ends", look)
        monkeypatch.setattr(s.harness.settler, "retry", changes)
        group.start_soon(stored_late)
        await rig.service.close_actions()
        # Before the server is closed a second time.
        assert events(rig) == ["asked", "cancelled"]
        group.cancel_scope.cancel()


async def test_a_person_call_cut_off_before_its_turn_says_that_nothing_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No code and no earlier answer exists for such a call, so nothing can have been sent."""
    rig = make_rig(tmp_path, monkeypatch)
    assert rig.service.harness is not None
    call = SimpleNamespace(
        may_have_sent=lambda: False,
        person=True,
        in_turn=False,
        answers=False,
        at_once=False,
        so_far=None,
    )
    reply = rig.service.harness.confirms.cut_off(cast("Call", call), stopping=True)
    assert reply.text == f"{preview.STOPPING}. {preview.NOTHING}"


async def test_a_stop_while_an_end_is_written_does_not_wait_for_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    async with serving(rig) as s, s.client(Person("decline")) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            await until(writing.is_set)
            rig.service.interrupt_calls()
            try:
                with anyio.fail_after(ANSWERS_SECONDS):
                    await until(lambda: bool(asking.results))
            finally:
                go.set()
    assert "Nothing was sent." in said(asking.results[0])
    assert events(rig) == ["asked", "declined"]


async def test_ends_made_by_a_stop_pause_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three questions open at a stop: nobody did anything, so neither the pause for unanswered
    questions nor a target's cooldown begins."""
    rig = three_tokens(make_rig(tmp_path, monkeypatch))
    people = [Hanging(), Hanging(), Hanging()]
    async with serving(rig) as s, anyio.create_task_group() as group:
        await open_questions(s, group, people)
        rig.service.interrupt_calls()
        await rig.service.close_actions()
        for person_ in people:
            person_.answer()
    assert events(rig).count("cancelled") == 3
    later = make_rig(tmp_path, monkeypatch, lease=False)
    later.values = rig.values
    asked = Person("decline")
    async with serving(later) as s, s.client(asked) as c:
        await until(lambda: s.harness.lease.held)
        result = await s.ask(c)
    assert said(result) == f"{NAME}: {DECLINED}"
    assert len(asked.asked) == 1


@pytest.mark.parametrize("ended_by", ["the sweeper", "close"])
@pytest.mark.parametrize("answered", ["decline", "cancel"])
async def test_a_no_after_the_question_was_ended_says_that_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answered: str, ended_by: str
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    who = Hanging(action=answered)
    async with serving(rig) as s, s.client(who) as c:
        asking = Asking(s, c)
        async with anyio.create_task_group() as group:
            group.start_soon(asking)
            await who.arrived.wait()
            if ended_by == "close":
                s.harness.person.end_all()
                await s.harness.person.write_ends()
            else:
                expire(s)
                await until(lambda: "timed_out" in events(rig))
            who.answer()
    assert said(asking.results[0]) == f"{NAME}: {noted(confirm.QUESTION_ENDED)}"
    assert events(rig) == ["asked", "cancelled" if ended_by == "close" else "timed_out"]


async def test_an_asker_that_fails_in_an_unexpected_way_leaves_the_question_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, s.client(Person()) as c:

        async def ask(*args: Any) -> Any:
            await args[-1]()  # the question is recorded, then the asker breaks
            raise RuntimeError("made-up text of an exception")

        monkeypatch.setattr(s.harness.person.asker, "ask", ask)
        result = await s.ask(c)
    assert said(result) == f"{NAME}: internal error. Nothing was sent."
    assert [(r["event"], r["detail"], r["confirmed_by"]) for r in rig.rows()] == [
        ("asked", None, None),
        ("refused", "elicit_error", None),
    ]
    assert rig.rows()[0]["attempt"] == rig.rows()[1]["attempt"]


async def test_an_end_that_waits_to_be_written_is_on_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = quick(make_rig(tmp_path, monkeypatch))
    real = rig.service.journal.record
    broken = threading.Event()
    broken.set()

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "declined" and broken.is_set():
            raise Refused(Code.UNWRITABLE, "no")
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)

    def pending() -> bool:
        return HEALTH_PENDING in {item.key for item in rig.health.messages()}

    async with serving(rig) as s, s.client(Person("decline")) as c:
        await s.ask(c)
        assert pending()
        broken.clear()
        await until(lambda: not pending())
    assert events(rig) == ["asked", "declined"]


async def test_what_a_person_path_is_told_never_asks_for_a_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s:

        async def meanwhile() -> None:
            rig.sonarr.series["title"] = "Another made-up series"

        who = Person(meanwhile=meanwhile)
        async with s.client(who) as d:
            changed = await s.ask(d)
    assert said(changed) == (
        noted(f"{NAME}: The target changed since the preview; call again. Nothing was sent.")
    )
