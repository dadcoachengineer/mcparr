"""The confirm token and the store of previews. Every clock here is moved by the test."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hmac
import logging
import math
from collections.abc import Callable, Mapping
from enum import StrEnum
from random import Random
from types import MappingProxyType
from typing import Any

import anyio
import anyio.lowlevel
import pytest

from mcparr.safety.masker import Category, Literal
from mcparr.writes import token as tokens
from mcparr.writes.classes import ActionClass, Confirmer, Tier
from mcparr.writes.spec import Change, Plan, Raw, Target
from mcparr.writes.token import (
    Binding,
    Expired,
    Issued,
    PreviewError,
    PreviewInvalid,
    PreviewStore,
    PromptOpen,
    Replay,
    TooManyPreviews,
    Turn,
    Unencodable,
    canonical,
    fingerprint,
)

pytestmark = pytest.mark.anyio

SECRET_ARGUMENT = "argument-value-0000"


class Clock:
    def __init__(self, at: float = 1000.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


def binding(**changed: Any) -> Binding:
    values: dict[str, Any] = {
        "tool": "sonarr_set_monitored",
        "instance": "sonarr",
        "origin": "http://sonarr.example.com:8989",
        "action_class": ActionClass.LOCAL,
        "token_id": "t_one",
        "tier": Tier.LOCAL,
        "arguments": {"id": 1, "monitored": True, "note": SECRET_ARGUMENT},
        "session": "session-one",
    }
    return Binding(**(values | changed))


def plan(**changed: Any) -> Plan:
    values: dict[str, Any] = {
        "target": Target("tvdb:1", "A Show", "A Show"),
        "changes": (Change("monitored", False, True),),
        "facts": {"tvdb": 1, "monitored": False, "started": "2026-01-01T00:00:00Z"},
    }
    return Plan(**(values | changed))


def store(clock: Clock | None = None, **options: Any) -> PreviewStore:
    clock = clock or Clock()
    return PreviewStore(clock=clock, wall=lambda: 1.0e9, **options)


def issue(
    kept: PreviewStore, bound: Binding | None = None, confirmer: Confirmer = Confirmer.MODEL
) -> Issued:
    return kept.issue(bound or binding(), plan(), confirmer=confirmer)


async def refused(kept: PreviewStore, token: str, bound: Binding) -> None:
    with pytest.raises(PreviewInvalid) as raised:
        async with kept.confirming(token, bound):
            pytest.fail("the token was taken")
    assert str(raised.value) == tokens.INVALID


async def send(kept: PreviewStore, token: str, bound: Binding, sent: list[str]) -> str:
    """What a harness does with a model's confirmation; ``sent`` counts the requests."""
    async with kept.confirming(token, bound) as turn:
        if isinstance(turn, Replay):
            return turn.answer
        assert turn.check_state(plan())
        turn.sending()
        sent.append(turn.preview_id)
        turn.settle("applied")
        return "applied"


async def settled() -> None:
    """Let every task that can run do so."""
    await anyio.wait_all_tasks_blocked()


# The token and what it binds.


async def test_the_token_confirms_the_call_it_was_made_for() -> None:
    kept, sent = store(), list[str]()
    issued = issue(kept)
    assert await send(kept, issued.token, binding(), sent) == "applied"
    assert sent == [issued.preview_id]
    assert len(base64.urlsafe_b64decode(issued.token)) == 48
    assert issued.seconds == 300
    assert issued.fingerprint == fingerprint(plan())


@pytest.mark.parametrize(
    "changed",
    [
        {"tool": "sonarr_delete"},
        {"instance": "sonarr-4k"},
        {"origin": "http://other.example.com:8989"},
        {"arguments": {"id": 2, "monitored": True, "note": SECRET_ARGUMENT}},
        {"arguments": {"id": 1.0, "monitored": True, "note": SECRET_ARGUMENT}},
        {"arguments": {"id": True, "monitored": True, "note": SECRET_ARGUMENT}},
        {"arguments": {"id": "1", "monitored": True, "note": SECRET_ARGUMENT}},
        {"arguments": {"id": 1, "monitored": 1, "note": SECRET_ARGUMENT}},
        {"arguments": {"id": 1, "monitored": True}},
        {"arguments": {"id": 1, "monitored": True, "note": SECRET_ARGUMENT, "dry_run": True}},
        {"token_id": "t_two"},
        {"tier": Tier.EXTERNAL},
        {"tier": Tier.READ},
        {"action_class": ActionClass.EXTERNAL, "tier": Tier.LOCAL},
        {"action_class": ActionClass.DESTRUCTIVE},
        {"arguments": {"id": math.nan}},
    ],
)
async def test_a_changed_claim_is_refused_and_sends_nothing(changed: dict[str, Any]) -> None:
    kept, sent = store(), list[str]()
    issued = issue(kept)
    with pytest.raises(PreviewInvalid):
        await send(kept, issued.token, binding(**changed), sent)
    assert sent == []
    # And the preview is still there for the caller it was made for.
    await send(kept, issued.token, binding(), sent)
    assert len(sent) == 1


async def test_the_class_is_bound_where_the_tier_allows_both() -> None:
    kept = store()
    issued = issue(kept, binding(tier=Tier.INDEXER))
    await refused(kept, issued.token, binding(tier=Tier.INDEXER, action_class=ActionClass.EXTERNAL))


async def test_confirm_token_is_not_part_of_what_is_bound() -> None:
    kept, sent = store(), list[str]()
    issued = issue(kept)
    arguments = dict(binding().arguments) | {"confirm_token": issued.token}
    await send(kept, issued.token, binding(arguments=arguments), sent)
    assert len(sent) == 1


async def test_key_order_is_not_a_change() -> None:
    kept, sent = store(), list[str]()
    issued = issue(kept)
    backwards = dict(reversed(list(binding().arguments.items())))
    await send(kept, issued.token, binding(arguments=MappingProxyType(backwards)), sent)
    assert len(sent) == 1


@pytest.mark.parametrize(
    "alter",
    [
        lambda t: t[:-1] + ("A" if t[-1] != "A" else "B"),  # the tag
        lambda t: ("A" if t[0] != "A" else "B") + t[1:],  # the preview id
        lambda t: t[:-4],
        lambda t: t + "AAAA",
        lambda t: t + "\n",
        lambda t: t + "!!!!",  # base64 would drop these and read the same bytes
        lambda t: " " + t,
        lambda t: t[:10] + "=" + t[10:],
        lambda t: "é" * 64,
        lambda t: "",
    ],
)
async def test_an_altered_token_is_refused(alter: Callable[[str], str]) -> None:
    kept = store()
    await refused(kept, alter(issue(kept).token), binding())


@pytest.mark.parametrize("value", [None, b"x" * 64, 5])
async def test_a_token_that_is_not_text_is_refused(value: Any) -> None:
    kept = store()
    issue(kept)
    await refused(kept, value, binding())


async def test_a_token_of_another_process_is_refused() -> None:
    one, two = store(), store()
    await refused(two, issue(one).token, binding())


async def test_a_forged_tag_is_refused_before_the_store_is_read() -> None:
    class Unread(dict[str, Any]):
        def get(self, *_: object) -> None:
            raise AssertionError("the store was read")

        def items(self) -> Any:
            raise AssertionError("the store was read")

        def values(self) -> Any:
            raise AssertionError("the store was read")

    kept = store()
    issued = issue(kept)
    kept._entries = Unread()
    await refused(kept, issued.token, binding(tool="another"))
    other = store()
    await refused(kept, issue(other).token, binding())


async def test_the_tag_is_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[int] = []
    real = hmac.compare_digest

    def watched(a: bytes, b: bytes) -> bool:
        compared.append(len(a))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", watched)
    kept = store()
    await send(kept, issue(kept).token, binding(), [])
    assert compared == [32, 32]  # the call's tag, then the seal with the state in it


@pytest.mark.parametrize(
    ("tier", "action_class"),
    [(Tier.READ, ActionClass.LOCAL), (Tier.LOCAL, ActionClass.DESTRUCTIVE), ("local", None)],
)
def test_no_preview_for_a_tier_that_does_not_allow_the_class(tier: Any, action_class: Any) -> None:
    kept = store()
    with pytest.raises(PreviewInvalid):
        issue(kept, binding(tier=tier, action_class=action_class or ActionClass.LOCAL))
    assert len(kept) == 0


@pytest.mark.parametrize("name", ["tool", "instance", "origin", "token_id"])
def test_no_preview_with_a_claim_missing(name: str) -> None:
    with pytest.raises(PreviewInvalid):
        issue(store(), binding(**{name: ""}))


# The one spelling.


def test_values_that_differ_give_different_bytes() -> None:
    values: list[object] = [
        None,
        False,
        True,
        0,
        1,
        -1,
        0.0,
        -0.0,
        1.0,
        "",
        "0",
        "1",
        "1.0",
        "true",
        "null",
        [],
        {},
        [1],
        [[1]],
        [1, 2],
        [2, 1],
        ["1,2"],
        {"a": 1},
        {"a": "1"},
        {"1": "a"},
        {"a": 1, "b": 2},
        {"a": '1,"b":2'},
        {'a":1,"b': 2},
        {"a": {"b": 1}},
        "\u00e9",  # one character
        "e\u0301",  # the same letter as two: text is not normalized
        "\\u00e9",
        "𝄞",
        "\\ud834\\udd1e",
        10**30,
        1e30,
        str(10**30),
        float(2**53),
        2**53 + 1,
    ]
    written = [canonical(value) for value in values]
    assert len(set(written)) == len(values)
    assert canonical({"b": 1, "a": (2, 3)}) == canonical({"a": [2, 3], "b": 1})


class Word(StrEnum):
    ONE = "one"


class Number(int):
    pass


class Doubled(Mapping[str, int]):
    """A mapping that gives one key twice."""

    def __getitem__(self, key: str) -> int:
        return 1

    def __iter__(self) -> Any:
        return iter(["a", "a"])

    def __len__(self) -> int:
        return 2


def _nested(depth: int) -> object:
    value: object = 1
    for _ in range(depth):
        value = [value]
    return value


def _cycle() -> list[object]:
    value: list[object] = []
    value.append(value)
    return value


@pytest.mark.parametrize(
    "value",
    [
        math.nan,
        math.inf,
        "\ud834\udd1e",  # two halves, which ASCII escapes would write as the one character
        "a\udcff",
        {"\udcff": 1},
        {1: "a"},
        {True: "a"},
        {None: "a"},
        {Word.ONE: 1},
        Word.ONE,
        Number(1),
        b"bytes",
        {1, 2},
        frozenset[int](),
        object(),
        Raw(1),
        Doubled(),
        _nested(40),
        _cycle(),
        10**5000,
    ],
    ids=lambda value: type(value).__name__,
)
def test_a_value_with_no_one_spelling_is_refused(value: object) -> None:
    with pytest.raises(Unencodable) as raised:
        canonical({"value": value})
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ or raised.value.__context__ is None


@pytest.mark.parametrize(
    ("bound", "planned"),
    [
        (binding(arguments={"x": "a" * tokens.MAX_ARGUMENT_BYTES}), plan()),
        (binding(), plan(facts={"x": "a" * tokens.MAX_PLAN_BYTES})),
        (binding(), plan(facts={"x": Word.ONE})),
    ],
)
def test_too_much_or_unwritable_makes_no_preview(bound: Binding, planned: Plan) -> None:
    kept = store()
    with pytest.raises(Unencodable):
        kept.issue(bound, planned, confirmer=Confirmer.MODEL)
    assert len(kept) == 0


# The state.


@pytest.mark.parametrize(
    "changed",
    [
        {"facts": {"tvdb": 1, "monitored": True, "started": "2026-01-01T00:00:00Z"}},
        {"facts": {"tvdb": 1, "monitored": 0, "started": "2026-01-01T00:00:00Z"}},
        {"facts": {"tvdb": 1, "monitored": False, "started": "2026-01-02T00:00:00Z"}},
        {"facts": {"tvdb": 1, "monitored": False}},
        {"target": Target("tvdb:2", "A Show", "A Show")},
        {"target": Target("tvdb:1", "Another", "A Show")},
        {"target": Target("tvdb:1", "A Show", "elsewhere")},
        {"changes": (Change("monitored", False, False),)},
        {"changes": (Change("tags", False, True),)},
        {"changes": (), "no_change": True},
    ],
)
async def test_a_changed_state_sends_nothing(changed: dict[str, Any]) -> None:
    kept = store()
    issued = issue(kept)
    assert fingerprint(plan(**changed)) != issued.fingerprint
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert not turn.check_state(plan(**changed))
        with pytest.raises(PreviewInvalid):
            turn.sending()


async def test_the_app_object_is_not_part_of_the_state_and_is_not_kept() -> None:
    kept = store()
    issued = kept.issue(
        binding(), plan(raw=Raw({"apiKey": "fake-api-key-0000"})), confirmer=Confirmer.MODEL
    )
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.plan.raw is None
        assert turn.check_state(plan(raw=Raw("another")))


async def test_the_preview_does_not_follow_the_caller_s_facts() -> None:
    kept = store()
    facts = {"tags": ["a"]}
    issued = kept.issue(binding(), plan(facts=facts), confirmer=Confirmer.MODEL)
    facts["tags"].append("b")
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.plan.facts == {"tags": ("a",)}
        assert not turn.check_state(plan(facts=facts))


async def test_nothing_is_sent_without_reading_the_state_again_or_twice() -> None:
    kept = store()
    async with kept.confirming(issue(kept).token, binding()) as turn:
        assert isinstance(turn, Turn)
        with pytest.raises(PreviewInvalid):
            turn.sending()
        assert turn.check_state(plan())
        turn.sending()
        with pytest.raises(PreviewInvalid):
            turn.sending()
        with pytest.raises(PreviewInvalid):
            turn.check_state(plan())
        turn.settle("applied")
        with pytest.raises(PreviewInvalid):
            turn.settle("again")


# Single use, and whoever comes second.


async def test_a_call_sent_again_gets_the_first_answer_and_sends_nothing() -> None:
    clock, sent = Clock(), list[str]()
    kept = store(clock)
    issued = issue(kept)
    await send(kept, issued.token, binding(), sent)
    clock.at += tokens.KEEP_SECONDS - 1  # long after the preview's own life
    async with kept.confirming(issued.token, binding()) as again:
        assert again == Replay("applied", True)
    assert len(sent) == 1
    clock.at += 1
    with pytest.raises(PreviewInvalid):
        await send(kept, issued.token, binding(), sent)
    assert len(sent) == 1
    assert len(kept) == 0


async def test_a_kept_answer_is_only_for_the_call_that_was_confirmed() -> None:
    kept = store()
    issued = issue(kept)
    await send(kept, issued.token, binding(), [])
    await refused(kept, issued.token, binding(token_id="t_two"))
    await refused(kept, issued.token, binding(arguments={"id": 2}))


async def test_two_confirmations_at_once_send_one_request() -> None:
    kept, sent, answers = store(), list[str](), list[str]()
    issued = issue(kept)
    go = anyio.Event()

    async def first() -> None:
        async with kept.confirming(issued.token, binding()) as turn:
            assert isinstance(turn, Turn)
            assert turn.check_state(plan())
            turn.sending()
            sent.append("first")
            await go.wait()
            turn.settle("applied")

    async def second() -> None:
        answers.append(await send(kept, issued.token, binding(), sent))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(first)
        await settled()
        tasks.start_soon(second)
        tasks.start_soon(second)
        await settled()
        assert answers == []
        go.set()
    assert sent == ["first"]
    assert answers == ["applied", "applied"]


@pytest.mark.parametrize("way", ["cancel", "raise", "return"])
@pytest.mark.parametrize("after_sending", [False, True])
async def test_whoever_waits_on_a_call_that_ends_badly_is_answered_and_sends_nothing(
    way: str, after_sending: bool
) -> None:
    kept, sent = store(), list[str]()
    issued = issue(kept)
    answers: list[Replay] = []
    go = anyio.Event()
    scope = anyio.CancelScope()

    async def first() -> None:
        with contextlib.suppress(RuntimeError), scope:
            async with kept.confirming(issued.token, binding()) as turn:
                assert isinstance(turn, Turn)
                assert turn.check_state(plan())
                if after_sending:
                    turn.sending()
                await go.wait()
                if way == "raise":
                    raise RuntimeError("boom")

    async def second() -> None:
        async with kept.confirming(issued.token, binding()) as turn:
            assert isinstance(turn, Replay), "a second call was given the turn"
            answers.append(turn)

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(first)
            await settled()
            tasks.start_soon(second)
            await settled()
            if way == "cancel":
                scope.cancel()
            else:
                go.set()
    expected = tokens.MAY_HAVE_SENT if after_sending else tokens.NOTHING_SENT
    assert answers == [Replay(expected, after_sending)]
    async with kept.confirming(issued.token, binding()) as again:
        assert again == Replay(expected, after_sending)
    assert sent == []


async def test_a_waiter_that_is_cancelled_takes_nothing_with_it() -> None:
    kept, sent = store(), list[str]()
    issued = issue(kept)
    go = anyio.Event()
    scope = anyio.CancelScope()

    async def first() -> None:
        async with kept.confirming(issued.token, binding()) as turn:
            assert isinstance(turn, Turn)
            await go.wait()
            assert turn.check_state(plan())
            turn.sending()
            sent.append("first")
            turn.settle("applied")

    async def second() -> None:
        with scope:
            await send(kept, issued.token, binding(), sent)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(first)
        await settled()
        tasks.start_soon(second)
        await settled()
        scope.cancel()
        await settled()
        go.set()
    assert sent == ["first"]


async def test_a_turn_that_ended_can_do_nothing_more() -> None:
    kept = store()
    async with kept.confirming(issue(kept).token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.check_state(plan())
    for late in (turn.sending, lambda: turn.settle("late"), lambda: turn.check_state(plan())):
        with pytest.raises(PreviewInvalid):
            late()
    with pytest.raises(PreviewInvalid):
        _ = turn.plan


async def test_an_answer_too_long_to_keep_is_not_kept_and_is_not_sent_again() -> None:
    kept = store()
    issued = issue(kept)
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.check_state(plan())
        turn.sending()
        turn.settle("a" * (tokens.MAX_ANSWER_BYTES + 1))
    async with kept.confirming(issued.token, binding()) as again:
        assert again == Replay(tokens.ANSWER_NOT_KEPT, True)


# Time.


async def test_a_preview_ends_at_its_deadline() -> None:
    clock, sent = Clock(), list[str]()
    kept = store(clock)
    early, late = issue(kept), issue(kept)
    clock.at += 299.9
    await send(kept, early.token, binding(), sent)
    clock.at += 0.1
    with pytest.raises(PreviewInvalid):
        await send(kept, late.token, binding(), sent)
    assert sent == [early.preview_id]


async def test_a_wall_clock_set_back_makes_no_preview_longer() -> None:
    clock, wall, sent = Clock(), Clock(), list[str]()
    kept = PreviewStore(clock=clock, wall=wall)
    issued = issue(kept)
    wall.at -= 10**6
    clock.at += 301
    with pytest.raises(PreviewInvalid):
        await send(kept, issued.token, binding(), sent)
    assert sent == []


@pytest.mark.parametrize("slept", [300, 10**6])
async def test_a_preview_ends_by_the_wall_clock_where_the_other_stood_still(slept: int) -> None:
    clock, wall, sent = Clock(), Clock(), list[str]()
    kept = PreviewStore(clock=clock, wall=wall)
    early, late = issue(kept), issue(kept)
    wall.at += 299
    await send(kept, early.token, binding(), sent)
    wall.at += slept - 299
    with pytest.raises(PreviewInvalid):
        await send(kept, late.token, binding(), sent)
    assert sent == [early.preview_id]


async def test_a_question_runs_out_by_the_wall_clock_too() -> None:
    clock, wall = Clock(), Clock()
    kept = PreviewStore(clock=clock, wall=wall)
    issued = issue_person(kept)
    seen: list[Expired] = []
    async with kept.confirming(issued.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        wall.at += 100
        assert turn.seconds_left == 200
        turn.ask("Run?")
        wall.at += 200
        assert turn.seconds_left == 0
        with pytest.raises(PreviewInvalid):
            turn.accept()
    kept.sweep(seen.append)
    assert [e.preview_id for e in seen] == [issued.preview_id]


async def test_a_call_that_is_confirming_is_not_expired_under_it() -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue(kept)
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        clock.at += 10_000
        kept.sweep(lambda _: pytest.fail("no person was asked"))
        assert turn.check_state(plan())
        turn.sending()
        turn.settle("applied")
    async with kept.confirming(issued.token, binding()) as again:
        assert again == Replay("applied", True)


@pytest.mark.parametrize(
    ("set_to", "model", "person"), [(60, 60, 240), (300, 300, 300), (1800, 1800, 1800)]
)
def test_how_long_a_preview_lives(set_to: int, model: int, person: int) -> None:
    kept = store(preview_seconds=set_to)
    assert issue(kept).seconds == model
    assert issue(kept, confirmer=Confirmer.PERSON).seconds == person
    assert kept.person_seconds == person


@pytest.mark.parametrize("set_to", [59, 1801, 0, -1, 300.0, True, None])
def test_a_life_outside_the_range_is_refused(set_to: Any) -> None:
    with pytest.raises(ValueError, match="1 to 30 minutes"):
        PreviewStore(preview_seconds=set_to)


# Asking a person.

DESTROY: dict[str, Any] = {"action_class": ActionClass.DESTRUCTIVE, "tier": Tier.DESTRUCTIVE}


def destroy(**changed: Any) -> Binding:
    return binding(**(DESTROY | changed))


def issue_person(kept: PreviewStore, **changed: Any) -> Issued:
    return issue(kept, destroy(**changed), Confirmer.PERSON)


async def ask(kept: PreviewStore, issued: Issued, prompt: str = "Run?", **changed: Any) -> None:
    async with kept.confirming(issued.token, destroy(**changed)) as turn:
        assert isinstance(turn, Turn)
        turn.ask(prompt)
        turn.park()


async def test_a_person_s_preview_is_not_sent_without_the_person() -> None:
    kept = store()
    async with kept.confirming(issue_person(kept).token, destroy()) as turn:
        assert isinstance(turn, Turn)
        assert turn.needs_person
        assert turn.check_state(plan())
        with pytest.raises(PreviewInvalid):
            turn.sending()
        with pytest.raises(PreviewInvalid):
            turn.accept()  # nobody was asked
        turn.ask("Run?")
        with pytest.raises(PreviewInvalid):
            turn.sending()
        with pytest.raises(PreviewInvalid):
            turn.check_state(plan())
        turn.accept()
        with pytest.raises(PreviewInvalid):
            turn.ask("Run again?")
        with pytest.raises(PreviewInvalid):
            turn.sending()  # the state was read before the person answered
        assert turn.check_state(plan())
        turn.sending()
        turn.settle("applied")


async def test_a_state_read_before_a_long_wait_does_not_count() -> None:
    clock = Clock()
    kept = store(clock)
    async with kept.confirming(issue(kept).token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.check_state(plan())
        turn.ask("Run?")
        clock.at += 299
        turn.accept()
        with pytest.raises(PreviewInvalid):
            turn.sending()
        assert not turn.check_state(plan(facts={"tvdb": 1, "monitored": True}))
        with pytest.raises(PreviewInvalid):
            turn.sending()


async def test_the_answer_comes_with_a_later_call() -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue_person(kept)
    await ask(kept, issued, "Run this?")
    # A call sent again is shown the same question, which is not a new one.
    async with kept.confirming(issued.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        assert turn.prompt == "Run this?"
        assert turn.seconds_left == 300
        turn.park()
    clock.at += 200
    async with kept.confirming(issued.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        turn.accept()
        assert turn.prompt is None
        assert turn.check_state(plan())
        turn.sending()
        turn.settle("applied")
    async with kept.confirming(issued.token, destroy()) as again:
        assert again == Replay("applied", True)


@pytest.mark.parametrize("answer", ["declined", None])
async def test_a_question_that_is_not_accepted_uses_the_token_up(answer: str | None) -> None:
    kept = store()
    issued = issue_person(kept)
    await ask(kept, issued)
    async with kept.confirming(issued.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        if answer:
            turn.settle(answer)
    async with kept.confirming(issued.token, destroy()) as again:
        assert again == Replay(answer or tokens.NOTHING_SENT, False)


async def test_one_question_is_open_for_a_caller() -> None:
    kept = store()
    first, second = issue_person(kept), issue_person(kept)
    other = issue_person(kept, token_id="t_two")
    await ask(kept, first)
    with pytest.raises(PromptOpen):
        await ask(kept, second)
    await ask(kept, other, token_id="t_two")  # another caller's is its own
    async with kept.confirming(first.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        turn.settle("declined")
    await ask(kept, second)  # the second preview was not used up


async def test_a_question_is_open_while_it_is_being_asked_in_the_call() -> None:
    kept = store()
    first, second = issue_person(kept), issue_person(kept)
    async with kept.confirming(first.token, destroy()) as one:
        assert isinstance(one, Turn)
        one.ask("Run?")
        async with kept.confirming(second.token, destroy()) as two:
            assert isinstance(two, Turn)
            with pytest.raises(PromptOpen):
                two.ask("Run?")


async def test_a_confirmation_can_ask_for_a_person_where_the_preview_did_not() -> None:
    kept = store()
    async with kept.confirming(issue(kept).token, binding()) as turn:
        assert isinstance(turn, Turn)
        turn.ask("Run?")
        assert turn.needs_person
        with pytest.raises(PreviewInvalid):
            turn.sending()


async def test_a_question_too_long_is_not_asked() -> None:
    kept = store()
    async with kept.confirming(issue_person(kept).token, destroy()) as turn:
        assert isinstance(turn, Turn)
        with pytest.raises(PreviewInvalid):
            turn.ask("a" * (tokens.MAX_PROMPT_CHARS + 1))


async def test_another_session_cannot_confirm_a_person_s_preview() -> None:
    kept = store()
    issued = issue_person(kept)
    await refused(kept, issued.token, destroy(session="session-two"))
    await refused(kept, issued.token, destroy(session=""))
    await ask(kept, issued)
    await refused(kept, issued.token, destroy(session="session-two"))
    async with kept.confirming(issued.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        turn.settle("declined")
    await refused(kept, issued.token, destroy(session="session-two"))


async def test_a_model_s_preview_is_not_bound_to_a_session() -> None:
    kept, sent = store(), list[str]()
    await send(kept, issue(kept).token, binding(session="session-two"), sent)
    assert len(sent) == 1


def test_a_destructive_action_is_a_person_s_whatever_is_said() -> None:
    kept = store()
    issue(kept, destroy(), Confirmer.MODEL)
    assert next(iter(kept._entries.values())).needs_person


def test_no_person_s_preview_without_a_session() -> None:
    with pytest.raises(PreviewInvalid):
        issue_person(store(), session="")


@pytest.mark.parametrize("confirmer", ["model", None])
def test_an_unknown_confirmer_is_a_person(confirmer: Any) -> None:
    kept = store()
    assert issue(kept, confirmer=confirmer).seconds == 300
    assert next(iter(kept._entries.values())).needs_person


async def test_an_unanswered_question_is_handed_over_once_at_the_deadline() -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue_person(kept)
    await ask(kept, issued)
    issue(kept)  # nobody was asked about this one: it goes without a word
    seen: list[Expired] = []
    clock.at += 299.9
    kept.sweep(seen.append)
    assert seen == []
    clock.at += 0.1
    kept.sweep(seen.append)
    kept.sweep(seen.append)
    assert seen == [
        Expired(
            issued.preview_id,
            "t_one",
            "sonarr_set_monitored",
            "sonarr",
            ActionClass.DESTRUCTIVE,
            "tvdb:1",
        )
    ]
    assert len(kept) == 0
    await refused(kept, issued.token, destroy())


async def test_a_late_answer_is_refused_and_still_handed_over() -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue_person(kept)
    await ask(kept, issued)
    clock.at += 300
    await refused(kept, issued.token, destroy())  # before any sweep
    seen: list[Expired] = []
    kept.sweep(seen.append)
    assert [e.preview_id for e in seen] == [issued.preview_id]


@pytest.mark.parametrize("swept", [True, False])
async def test_a_yes_after_the_deadline_sends_nothing(swept: bool) -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue_person(kept)
    seen: list[Expired] = []
    async with kept.confirming(issued.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        turn.ask("Run?")
        clock.at += 300
        if swept:
            kept.sweep(seen.append)
        for late in (turn.accept, turn.park, turn.sending, lambda: turn.settle("x")):
            with pytest.raises(PreviewInvalid):
                late()
    kept.sweep(seen.append)
    assert len(seen) == 1
    assert len(kept) == 0


async def test_whoever_waits_on_a_question_that_runs_out_is_refused() -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue_person(kept)
    refusals: list[str] = []
    go = anyio.Event()

    async def first() -> None:
        async with kept.confirming(issued.token, destroy()) as turn:
            assert isinstance(turn, Turn)
            turn.ask("Run?")
            await go.wait()

    async def second() -> None:
        await refused(kept, issued.token, destroy())
        refusals.append("refused")

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(first)
            await settled()
            tasks.start_soon(second)
            await settled()
            clock.at += 300
            kept.sweep(lambda _: None)
            await settled()
            assert refusals == ["refused"]  # without waiting for the first to end
            go.set()


@pytest.mark.parametrize("after", ["prompt_open", "parked"])
async def test_whoever_waits_gets_the_turn_when_nothing_was_done(after: str) -> None:
    kept = store()
    issued = issue_person(kept)
    if after == "prompt_open":
        await ask(kept, issue_person(kept))
    got: list[str | None] = []
    go = anyio.Event()

    async def first() -> None:
        with contextlib.suppress(PromptOpen):
            async with kept.confirming(issued.token, destroy()) as turn:
                assert isinstance(turn, Turn)
                await go.wait()
                turn.ask("Run?")
                turn.park()

    async def second() -> None:
        async with kept.confirming(issued.token, destroy()) as turn:
            assert isinstance(turn, Turn)
            got.append(turn.prompt)
            if turn.prompt is not None:
                turn.park()
            else:
                turn.settle("nothing")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(first)
        await settled()
        tasks.start_soon(second)
        await settled()
        go.set()
    assert got == (["Run?"] if after == "parked" else [None])


async def test_a_sweep_hands_over_again_what_could_not_be_recorded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    kept = store(clock)
    one, two = issue_person(kept), issue_person(kept, token_id="t_two")
    await ask(kept, one)
    await ask(kept, two, token_id="t_two")
    clock.at += 300
    seen: list[str] = []

    def failing(expired: Expired) -> None:
        if expired.preview_id == one.preview_id:
            raise OSError(SECRET_ARGUMENT)
        seen.append(expired.preview_id)

    with caplog.at_level(logging.DEBUG):
        kept.sweep(failing)
    assert seen == [two.preview_id]
    assert "OSError" in caplog.text
    assert SECRET_ARGUMENT not in caplog.text
    kept.sweep(lambda e: seen.append(e.preview_id))
    assert seen == [two.preview_id, one.preview_id]


async def test_a_sweep_from_inside_a_sweep_hands_each_over_once() -> None:
    clock = Clock()
    kept = store(clock)
    await ask(kept, issue_person(kept))
    await ask(kept, issue_person(kept, token_id="t_two"), token_id="t_two")
    clock.at += 300
    seen: list[str] = []

    def again(expired: Expired) -> None:
        seen.append(expired.preview_id)
        kept.sweep(again)

    kept.sweep(again)
    assert len(seen) == len(set(seen)) == 2


# Bounds.


async def test_a_caller_past_the_limit_is_refused_and_nothing_is_dropped() -> None:
    kept, sent = store(), list[str]()
    mine = [issue(kept) for _ in range(tokens.MAX_LIVE_PER_CALLER)]
    with pytest.raises(TooManyPreviews, match="Nothing was sent"):
        issue(kept)
    assert len(kept) == tokens.MAX_LIVE_PER_CALLER
    issue(kept, binding(token_id="t_two"))  # another caller is not held back
    await send(kept, mine[0].token, binding(), sent)  # the oldest is still good
    issue(kept)  # and an answered preview is no longer a live one
    assert len(sent) == 1


async def test_kept_answers_are_bounded_and_not_dropped_for_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tokens, "MAX_HELD_PER_CALLER", 3)
    clock, sent = Clock(), list[str]()
    kept = store(clock)
    used = [issue(kept) for _ in range(3)]
    for one in used:
        await send(kept, one.token, binding(), sent)
    with pytest.raises(TooManyPreviews):
        issue(kept)
    for one in used:
        async with kept.confirming(one.token, binding()) as again:
            assert isinstance(again, Replay)
    clock.at += tokens.KEEP_SECONDS
    issue(kept)


async def test_all_callers_together_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tokens, "MAX_HELD", 3)
    kept, sent = store(), list[str]()
    first = issue(kept, binding(token_id="t_0"))
    for n in (1, 2):
        issue(kept, binding(token_id=f"t_{n}"))
    with pytest.raises(TooManyPreviews):
        issue(kept, binding(token_id="t_3"))
    assert len(kept) == 3
    await send(kept, first.token, binding(token_id="t_0"), sent)
    assert len(sent) == 1


def test_expired_previews_make_room() -> None:
    clock = Clock()
    kept = store(clock)
    for _ in range(tokens.MAX_LIVE_PER_CALLER):
        issue(kept)
    clock.at += 300
    issue(kept)
    assert len(kept) == 1


# Nothing secret shows.


async def test_no_secret_is_in_a_repr_or_an_error(caplog: pytest.LogCaptureFixture) -> None:
    kept = store()
    bound = binding(origin="http://origin-0000.example.com", session="session-secret-0000")
    with caplog.at_level(logging.DEBUG):
        issued = issue(kept, bound)
        shown = [repr(bound), repr(issued), repr(kept), repr(dict(kept._entries))]
        async with kept.confirming(issued.token, bound) as turn:
            assert isinstance(turn, Turn)
            shown.append(repr(turn))
            assert turn.check_state(plan())
            turn.sending()
            turn.settle("answer-0000")
        async with kept.confirming(issued.token, bound) as again:
            shown.append(repr(again))
        for wrong in (binding(), dataclasses.replace(bound, arguments={"x": "\udcff"})):
            with pytest.raises(PreviewError) as raised:
                async with kept.confirming(issued.token, wrong):
                    pass
            shown.append(f"{raised.value!r} {raised.value.__cause__!r}")
            assert raised.value.__suppress_context__ or raised.value.__context__ is None
    text = " ".join([*shown, caplog.text])
    for secret in (
        issued.token,
        SECRET_ARGUMENT,
        "origin-0000",
        "session-secret-0000",
        "answer-0000",
        repr(kept._key),
        kept._key.hex(),
    ):
        assert secret not in text
    assert kept._entries[issued.preview_id].binding.arguments == {}


async def test_nobody_is_asked_after_the_deadline() -> None:
    clock = Clock()
    kept = store(clock)
    async with kept.confirming(issue_person(kept).token, destroy()) as turn:
        assert isinstance(turn, Turn)
        clock.at += 300
        with pytest.raises(PreviewInvalid):
            turn.ask("Run?")


async def test_no_change_is_part_of_the_state() -> None:
    kept = store()
    issued = kept.issue(binding(), plan(changes=()), confirmer=Confirmer.MODEL)
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert not turn.check_state(plan(changes=(), no_change=True))


async def test_nobody_is_asked_where_the_session_is_not_known() -> None:
    kept = store()
    async with kept.confirming(issue(kept, binding(session="")).token, binding(session="")) as turn:
        assert isinstance(turn, Turn)
        with pytest.raises(PreviewInvalid):
            turn.ask("Run?")


@pytest.mark.parametrize("name", ["tool", "instance", "origin", "token_id", "session"])
def test_no_preview_with_a_name_too_long_to_keep(name: str) -> None:
    kept = store()
    with pytest.raises(PreviewInvalid):
        issue(kept, binding(**{name: "a" * (tokens.MAX_NAME_CHARS + 1)}))
    assert len(kept) == 0


# A model's preview that turns into a person's.


@pytest.mark.parametrize("other", ["session-two", ""])
@pytest.mark.parametrize("form", ["in the call", "parked"])
async def test_only_the_previewing_session_can_be_asked(form: str, other: str) -> None:
    kept = store()
    issued = issue(kept)
    async with kept.confirming(issued.token, binding(session=other)) as turn:
        assert isinstance(turn, Turn)
        with pytest.raises(PreviewInvalid):
            turn.ask("Run?")
        late = turn.accept if form == "in the call" else turn.park
        with pytest.raises(PreviewInvalid):
            late()
        assert turn.check_state(plan())
    async with kept.confirming(issued.token, binding()) as again:
        assert again == Replay(tokens.NOTHING_SENT, False)


async def test_an_upgraded_preview_belongs_to_the_session_that_made_it() -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue(kept)
    clock.at += 100
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.seconds_left == 200  # no longer for being a person's
        turn.ask("Run?")
        assert turn.seconds_left == 200
        turn.park()
    await refused(kept, issued.token, binding(session="session-two"))
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.prompt == "Run?"
        turn.accept()
        assert turn.check_state(plan())
        turn.sending()
        turn.settle("applied")


async def test_nothing_waits_without_a_question() -> None:
    kept = store()
    issued = issue(kept)
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        with pytest.raises(PreviewInvalid):
            turn.park()
    with anyio.fail_after(5):
        async with kept.confirming(issued.token, binding()) as again:
            assert again == Replay(tokens.NOTHING_SENT, False)


@pytest.mark.parametrize("swept", [True, False])
@pytest.mark.parametrize("way", ["decline", "cancel", "raise", "leave"])
async def test_a_late_end_of_a_question_is_one_expiry(way: str, swept: bool) -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue_person(kept)
    seen: list[Expired] = []
    with contextlib.suppress(RuntimeError), anyio.CancelScope() as scope:
        async with kept.confirming(issued.token, destroy()) as turn:
            assert isinstance(turn, Turn)
            turn.ask("Run?")
            clock.at += 300
            if swept:
                kept.sweep(seen.append)
            if way == "decline":
                with pytest.raises(PreviewInvalid):
                    turn.settle("declined")
            elif way == "cancel":
                scope.cancel()
                await anyio.sleep_forever()
            elif way == "raise":
                raise RuntimeError("boom")
    kept.sweep(seen.append)
    kept.sweep(seen.append)
    assert [e.preview_id for e in seen] == [issued.preview_id]
    assert len(kept) == 0
    await refused(kept, issued.token, destroy())


def test_no_preview_of_a_plan_with_no_change() -> None:
    kept = store()
    with pytest.raises(PreviewInvalid):
        kept.issue(binding(), plan(changes=(), no_change=True), confirmer=Confirmer.MODEL)
    assert len(kept) == 0


@pytest.mark.parametrize("depth", [14, 15, 16])
async def test_arguments_too_deep_once_wrapped_are_refused_as_any_other(depth: int) -> None:
    kept = store()
    deep = binding(arguments={"x": _nested(depth)})
    with pytest.raises(Unencodable):
        issue(kept, deep)
    assert len(kept) == 0
    await refused(kept, issue(kept).token, deep)


# A turn given back.


async def test_a_token_given_back_can_be_confirmed_again_and_sends_once() -> None:
    kept, sent = store(), list[str]()
    issued = issue(kept)
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        turn.give_back()
    assert len(kept) == 1
    assert await send(kept, issued.token, binding(), sent) == "applied"
    assert await send(kept, issued.token, binding(), sent) == "applied"
    assert len(sent) == 1


@pytest.mark.parametrize("ends", ["return", "raise"])
async def test_leaving_the_block_after_giving_back_does_nothing(ends: str) -> None:
    kept = store()
    issued = issue(kept)
    with contextlib.suppress(RuntimeError):
        async with kept.confirming(issued.token, binding()) as turn:
            assert isinstance(turn, Turn)
            turn.give_back()
            if ends == "raise":
                raise RuntimeError("the journal cannot be written")
    async with kept.confirming(issued.token, binding()) as again:
        assert isinstance(again, Turn)


async def test_a_turn_given_back_can_do_nothing_more() -> None:
    kept = store()
    issued = issue(kept)
    async with kept.confirming(issued.token, binding()) as old:
        assert isinstance(old, Turn)
        assert old.check_state(plan())
        old.give_back()
        async with kept.confirming(issued.token, binding()) as new:
            assert isinstance(new, Turn)
            assert new.check_state(plan())
            for late in (
                old.give_back,
                lambda: old.ask("Run?"),
                old.accept,
                old.park,
                lambda: old.check_state(plan()),
                old.sending,
                lambda: old.settle("late"),
                lambda: old.plan,
            ):
                with pytest.raises(PreviewInvalid):
                    late()
            new.sending()
            new.settle("applied")


async def test_a_state_checked_before_giving_back_does_not_count() -> None:
    kept = store()
    issued = issue(kept)
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.check_state(plan())
        turn.give_back()
        assert not turn._matched
    async with kept.confirming(issued.token, binding()) as again:
        assert isinstance(again, Turn)
        with pytest.raises(PreviewInvalid):
            again.sending()


@pytest.mark.parametrize("confirmer", [Confirmer.MODEL, Confirmer.PERSON])
async def test_giving_back_makes_no_preview_longer(confirmer: Confirmer) -> None:
    clock = Clock()
    kept = store(clock)
    issued = issue(kept, confirmer=confirmer)
    clock.at += 200
    async with kept.confirming(issued.token, binding()) as turn:
        assert isinstance(turn, Turn)
        turn.give_back()
    async with kept.confirming(issued.token, binding()) as again:
        assert isinstance(again, Turn)
        assert again.seconds_left == 100
        clock.at += 100
        again.give_back()  # late: given back all the same, and over for whoever comes next
    await refused(kept, issued.token, binding())
    assert len(kept) == 0


async def test_giving_back_keeps_the_session() -> None:
    kept = store()
    issued = issue_person(kept)
    async with kept.confirming(issued.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        turn.give_back()
    await refused(kept, issued.token, destroy(session="session-two"))
    await ask(kept, issued)


async def test_a_given_back_person_s_preview_still_needs_the_person() -> None:
    kept = store()
    issued = issue_person(kept)
    async with kept.confirming(issued.token, destroy()) as turn:
        assert isinstance(turn, Turn)
        turn.give_back()
    async with kept.confirming(issued.token, destroy()) as again:
        assert isinstance(again, Turn)
        assert again.needs_person
        assert again.check_state(plan())
        with pytest.raises(PreviewInvalid):
            again.sending()


@pytest.mark.parametrize("after", ["ask", "accept", "sending", "settle", "taken up again"])
async def test_no_giving_back_once_something_was_done(after: str) -> None:
    kept = store()
    issued = issue_person(kept) if after != "sending" else issue(kept)
    bound = destroy() if after != "sending" else binding()
    if after == "taken up again":
        await ask(kept, issued)
    async with kept.confirming(issued.token, bound) as turn:
        assert isinstance(turn, Turn)
        if after in ("ask", "accept"):
            turn.ask("Run?")
        if after == "accept":
            turn.accept()
        if after == "sending":
            assert turn.check_state(plan())
            turn.sending()
        if after == "settle":
            turn.settle("declined")
        with pytest.raises(PreviewInvalid):
            turn.give_back()
        if after in ("ask", "taken up again"):
            turn.park()  # the way to keep a question open
    if after == "taken up again":
        async with kept.confirming(issued.token, bound) as again:
            assert isinstance(again, Turn)
            assert again.prompt == "Run?"


@pytest.mark.parametrize("late", [False, True])
async def test_whoever_waits_on_a_turn_given_back_is_woken(late: bool) -> None:
    clock, sent, outcomes = Clock(), list[str](), list[str]()
    kept = store(clock)
    issued = issue(kept)
    go, done = anyio.Event(), anyio.Event()

    async def first() -> None:
        async with kept.confirming(issued.token, binding()) as turn:
            assert isinstance(turn, Turn)
            await go.wait()
            turn.give_back()
            await done.wait()  # still inside its block: the waiter does not need it to leave

    async def second() -> None:
        try:
            outcomes.append(await send(kept, issued.token, binding(), sent))
        except PreviewInvalid as error:
            outcomes.append(str(error))
        done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(first)
            await settled()
            tasks.start_soon(second)
            await settled()
            assert outcomes == []
            if late:
                clock.at += 300
            go.set()
    assert outcomes == [tokens.INVALID if late else "applied"]
    assert len(sent) == (0 if late else 1)


async def interleaved(random: Random) -> tuple[int, int]:
    """Eight calls on two previews, each taking random steps with the others between them. Returns
    how often a turn was given back and how many requests would have gone."""
    clock = Clock()
    kept = store(clock)
    issued = [issue(kept, confirmer=random.choice(list(Confirmer))) for _ in range(2)]
    sends = {one.preview_id: 0 for one in issued}
    given_back = 0

    def step(turn: Turn, preview_id: str, what: str) -> None:
        nonlocal given_back
        if what == "check":
            turn.check_state(plan())
        elif what == "send":
            turn.check_state(plan())
            turn.sending()
            sends[preview_id] += 1
        elif what == "give back":
            turn.give_back()
            given_back += 1
        elif what == "ask":
            turn.ask("Run?")
        elif what == "accept":
            turn.accept()
        elif what == "park":
            turn.park()
        elif what == "settle":
            turn.settle("answer")
        elif what == "wait":
            clock.at += random.choice([1, 100, 300])
            kept.sweep(lambda _: None)

    steps = ["check", "send", "send", "send", "give back", "give back", "ask", "accept", "park"]
    steps += ["settle", "wait", "raise", "cancel", "leave"]

    async def call(token: str, preview_id: str) -> None:
        for _ in range(random.randrange(3)):
            await anyio.lowlevel.checkpoint()
        with anyio.CancelScope() as scope, contextlib.suppress(PreviewError, RuntimeError):
            async with kept.confirming(token, binding()) as turn:
                if isinstance(turn, Replay):
                    assert turn.sent == bool(sends[preview_id])
                    return
                for _ in range(random.randrange(1, 10)):
                    what = random.choice(steps)
                    if what == "leave":
                        return
                    if what == "raise":
                        raise RuntimeError
                    if what == "cancel":
                        scope.cancel()
                    with contextlib.suppress(PreviewError):
                        step(turn, preview_id, what)
                    await anyio.lowlevel.checkpoint()

    with anyio.fail_after(5):  # every call that waits is woken and ends
        async with anyio.create_task_group() as tasks:
            for _ in range(8):
                one = random.choice(issued)
                tasks.start_soon(call, one.token, one.preview_id)
    assert max(sends.values()) <= 1
    assert all(e.holder is None and e.released is None for e in kept._entries.values())
    clock.at += tokens.KEEP_SECONDS + 1800
    kept.sweep(lambda _: None)
    assert len(kept) == 0
    return given_back, sum(sends.values())


async def test_random_interleavings_send_once_and_leave_nothing_held() -> None:
    random = Random(20261226)  # noqa: S311 - a fixed seed, so that a failure comes again
    given_back = sent = 0
    for _ in range(1000):
        back, out = await interleaved(random)
        given_back += back
        sent += out
    assert given_back > 500
    assert sent > 200


async def test_previews_and_answers_of_one_list_hold_its_declared_values_once() -> None:
    """A qBittorrent list can declare thousands of values, and each preview and kept answer
    would hold them once more."""
    kept = store()

    def values() -> tuple[Literal, ...]:
        return tuple(Literal(f"madeup-value-{i}", Category.CREDENTIAL) for i in range(50))

    first = kept.issue(binding(), plan(declared=values()), confirmer=Confirmer.MODEL)
    second = kept.issue(binding(), plan(declared=values()), confirmer=Confirmer.MODEL)
    async with kept.confirming(first.token, binding()) as turn:
        assert isinstance(turn, Turn)
        held = turn.plan.declared
        turn.settle("done", values())
    async with kept.confirming(second.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.plan.declared is held
    async with kept.confirming(first.token, binding()) as again:
        assert isinstance(again, Replay)
        assert again.declared is held
    # Other values are kept as they are.
    other = (Literal("madeup-other-0000", Category.CREDENTIAL),)
    third = kept.issue(binding(), plan(declared=other), confirmer=Confirmer.MODEL)
    async with kept.confirming(third.token, binding()) as turn:
        assert isinstance(turn, Turn)
        assert turn.plan.declared == other
