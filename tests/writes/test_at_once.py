"""A change that the owner lets run without a question: what an action has to be for that, when it
runs unasked and when a person is asked all the same, and what MCParr says of each. The action is
made up (:func:`writes.action_fixtures.at_once`); the shipped searches are in ``test_search.py``."""

from __future__ import annotations

import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import httpx
import pytest
from test_service import ARR

from mcparr.kinds import KINDS
from mcparr.service import (
    ACTION_INSTRUCTIONS,
    CONFIRMED_BY_A_CODE,
    CONFIRMED_BY_A_PERSON,
    MAY_ASK_INSTRUCTIONS,
    RUNS_AT_ONCE,
    _failed_action,
)
from mcparr.tokens import set_token_tier
from mcparr.web.writes import _no_one
from mcparr.writes import confirm, shipped
from mcparr.writes.classes import (
    MAX_ITEMS,
    PERSON_EFFECTS,
    ActionClass,
    Audience,
    Confirmer,
    Effect,
    PersonReason,
    Tier,
    reason_sentences,
)
from mcparr.writes.elicit import (
    ONE_AT_A_TIME,
    OWNER_MAY_DELEGATE,
    OWNER_MAY_LET_RUN,
)
from mcparr.writes.limits import held_back
from mcparr.writes.preview import (
    NEXT_NO_CHANGE_PERSON,
    NOTHING,
    TOO_MANY_ITEMS,
    Call,
    Previews,
)
from mcparr.writes.settings import resolve
from mcparr.writes.spec import ActionSpec, ActionSpecError, ExpectedRequest, Plan, person_reasons
from mcparr.writes.token import fingerprint
from writes.action_fixtures import Found, action, at_once
from writes.confirm_rig import SEND
from writes.person_rig import CLIENT, Hanging, Person, make_rig, person_document, serving
from writes.person_rig import said as asked_said
from writes.preview_rig import ARGUMENTS, INSTANCE, NAME, Rig
from writes.test_action_sonarr import SERIES_PATH, answer, cut
from writes.web_rig import Site

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


DRY = {**ARGUMENTS, "dry_run": True}
BACK = {**ARGUMENTS, "monitored": True}


def writes(owner: str | None = "model", limits: object = None) -> dict[str, Any]:
    found: dict[str, Any] = {
        "enabled": True,
        "instances": {INSTANCE: {"indexer": True, "actions": {NAME: True}}},
        "person_clients": [CLIENT],
    }
    if owner is not None:
        found["confirmers"] = {NAME: owner}
    if limits is not None:
        found["limits"] = limits
    return found


def allowed(rig: Rig) -> None:
    set_token_tier(rig.data_dir, "local", Tier.INDEXER)


@contextlib.asynccontextmanager
async def served(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    found: Found | None = None,
    *,
    owner: str | None = "model",
    limits: object = None,
    spec: ActionSpec | None = None,
    can_ask: bool = True,
    person: Person | None = None,
) -> AsyncIterator[tuple[Any, Any, Person]]:
    rig = make_rig(
        tmp_path,
        monkeypatch,
        config=person_document(writes(owner, limits)),
        action=spec or at_once(found),
    )
    allowed(rig)
    answers = person or Person()
    async with serving(rig) as s, s.client(answers if can_ask else None) as client:
        yield s, client, answers


def sent(s: Any) -> int:
    return len(s.rig.sonarr.writes)


def row(s: Any) -> dict[str, Any]:
    return dict(s.rig.rows()[-1])


# --- what an action has to be ---------------------------------------------------------------------


def test_no_shipped_action_runs_without_a_question() -> None:
    """Adding one is a change to the PRD, made on purpose: this list changes with it."""
    assert [one.name for one in shipped.ACTIONS if one.at_once] == [
        "sonarr_search_episode",
        "radarr_search_movie",
        "lidarr_search_album",
        "seerr_approve_request",
    ]


def test_the_made_up_action_is_taken() -> None:
    assert at_once().at_once is True
    told = at_once(effects=frozenset({Effect.SEARCH, Effect.NOTIFY}), audience=Audience.REQUESTER)
    assert told.at_once is True


def named(changed: dict[str, Any]) -> str:
    """A test id that is the same in every process: a set has no order of its own."""
    return " ".join(
        f"{key}={'+'.join(sorted(e.value for e in value))}"
        if isinstance(value, frozenset)
        else f"{key}={value}"
        for key, value in changed.items()
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"cls": ActionClass.LOCAL},
        {"cls": ActionClass.EXTERNAL},
        {"cls": ActionClass.DESTRUCTIVE},
        {"confirmer": None},
        {"confirmer": Confirmer.MODEL},
        {"owner_may_delegate": False},
        {"effects": frozenset()},
        {"effects": frozenset({Effect.PROVIDER})},
        *(
            {"effects": frozenset({Effect.SEARCH, effect})}
            for effect in sorted(PERSON_EFFECTS - {Effect.SEARCH}, key=str)
        ),
        {"effects": frozenset({Effect.SEARCH, Effect.NOTIFY}), "audience": Audience.APP_CHANNELS},
        {"effects": frozenset({Effect.SEARCH, Effect.NOTIFY}), "audience": Audience.OTHERS},
        {"targets_torrent": True},
        {"at_once": 1},
        {"at_once": "yes"},
    ],
    ids=named,
)
def test_the_spec_refuses_an_at_once_action_it_may_not_have(changed: dict[str, Any]) -> None:
    with pytest.raises(ActionSpecError):
        at_once(**changed)


def test_a_search_without_the_mark_cannot_be_delegated() -> None:
    with pytest.raises(ActionSpecError):
        at_once(at_once=False)


def test_a_decline_stays_a_persons() -> None:
    decline = next(one for one in shipped.ACTIONS if one.name == "seerr_decline_request")
    with pytest.raises(ActionSpecError):
        dataclasses.replace(decline, owner_may_delegate=True)


def test_an_empty_config_asks_a_person_for_everything() -> None:
    offered = {one.name: one for one in (*shipped.ACTIONS, at_once(name="fakearr_search"))}
    settings = resolve({}, None, offered)
    assert {name: settings.confirmer(one) for name, one in offered.items()} == {
        name: Confirmer.PERSON for name in offered
    }


def test_model_gives_away_only_a_marked_search() -> None:
    marked = at_once()
    assert resolve(writes(), None, {NAME: marked}).confirmer(marked) is Confirmer.MODEL
    unmarked = dataclasses.replace(marked)
    object.__setattr__(unmarked, "at_once", False)
    assert resolve(writes(), None, {NAME: unmarked}).confirmer(unmarked) is Confirmer.PERSON


# --- the limits that hold it ----------------------------------------------------------------------


OFF = {
    "no hourly number": {"indexer": {"per_hour": "off"}},
    "hourly false": {"indexer": {"per_hour": False}},
    "hourly null": {"indexer": {"per_hour": None}},
    "hourly junk": {"indexer": {"per_hour": "many"}},
    "class junk": {"indexer": 5},
    "section junk": "none",
    "wait off": {"cooldown_minutes": "off"},
    "wait false": {"cooldown_minutes": False},
    "wait zero": {"cooldown_minutes": 0},
    "wait junk": {"cooldown_minutes": "no"},
    "another unread": {"local": {"per_hour": "many"}},
}


@pytest.mark.parametrize("limits", OFF.values(), ids=OFF.keys())
def test_a_limit_that_is_off_or_unread_holds_it_back(limits: object) -> None:
    assert held_back(limits, ActionClass.INDEXER) is not None


def test_the_limits_in_force_let_it() -> None:
    assert held_back(None, ActionClass.INDEXER) is None
    assert held_back({"indexer": {"per_hour": 3, "per_day": "off"}}, ActionClass.INDEXER) is None


@pytest.mark.parametrize("limits", OFF.values(), ids=OFF.keys())
async def test_without_its_limits_it_never_runs_unasked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: object
) -> None:
    person = Person(content={"decision": "Do not run"})
    async with served(tmp_path, monkeypatch, limits=limits, person=person) as (s, client, _):
        await s.ask(client)
        assert sent(s) == 0
        tools = await client.list_tools()
        described = next(t.description for t in tools.tools if t.name == NAME)
        assert CONFIRMED_BY_A_PERSON in str(described)
        assert RUNS_AT_ONCE not in str(described)


async def test_an_hourly_number_of_nought_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(tmp_path, monkeypatch, limits={"indexer": {"per_hour": 0}}) as (s, client, _):
        result = await s.ask(client)
        assert sent(s) == 0
        assert "limit" in asked_said(result)


async def test_the_hourly_number_counts_what_ran_unasked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found()
    async with served(tmp_path, monkeypatch, found, limits={"indexer": {"per_hour": 1}}) as (
        s,
        client,
        person,
    ):
        assert not (await s.ask(client)).is_error
        found.identity = "series:another"
        s.rig.sonarr.series["monitored"] = True
        result = await s.ask(client)
        assert result.is_error
        assert "Refused by a limit" in asked_said(result)
        assert (sent(s), person.asked) == (1, [])


# --- one call, no question ------------------------------------------------------------------------


@pytest.mark.parametrize("can_ask", [True, False], ids=["can ask", "cannot"])
async def test_one_call_sends_it_and_asks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, can_ask: bool
) -> None:
    async with served(tmp_path, monkeypatch, can_ask=can_ask) as (s, client, person):
        result = await s.ask(client)
        assert not result.is_error, asked_said(result)
        assert (sent(s), person.asked) == (1, [])
        answer = result.structured_content
        assert answer is not None
        assert answer["status"] == "applied"
        assert "confirm_token" not in json.dumps(answer)
        assert "answered with Run" not in asked_said(result)
        sending, end = s.rig.rows()
        assert (sending["event"], sending["confirmed_by"]) == ("sending", confirm.BY_NOBODY)
        assert (end["event"], end["outcome"]) == ("settled", "applied")


async def test_the_owner_has_to_choose_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for number, owner in enumerate((None, "person")):
        person = Person(content={"decision": "Do not run"})
        async with served(tmp_path / str(number), monkeypatch, owner=owner, person=person) as (
            s,
            client,
            _,
        ):
            await s.ask(client)
            assert (len(person.asked), sent(s)) == (1, 0)


async def test_the_note_for_a_change_nobody_saw_is_in_its_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = "You already had a file; a better version may replace it."
    found = Found(notes=(note,))
    async with served(tmp_path, monkeypatch, found) as (s, client, _):
        result = await s.ask(client)
        assert result.structured_content is not None
        assert note in result.structured_content["notes"]
        assert note in asked_said(result)


async def test_the_note_is_not_said_where_a_person_was_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = "You already had a file."
    async with served(tmp_path, monkeypatch, Found(notes=(note,)), owner="person") as (
        s,
        client,
        _,
    ):
        result = await s.ask(client)
        assert sent(s) == 1
        assert note not in asked_said(result)


# --- when a person is asked all the same ----------------------------------------------------------


@pytest.mark.parametrize("reason", list(PersonReason), ids=lambda one: one.name)
async def test_a_reason_in_the_plan_asks_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: PersonReason
) -> None:
    person = Person(content={"decision": "Do not run"})
    async with served(tmp_path, monkeypatch, Found(frozenset({reason})), person=person) as (
        s,
        client,
        _,
    ):
        await s.ask(client)
        assert (len(person.asked), sent(s)) == (1, 0)
        # Why a person is asked is not said to that person where the question shows it.
        shown = reason in (PersonReason.MANY, PersonReason.SHOW)
        assert (reason_sentences({reason})[0] in person.asked[0]) is not shown


async def test_two_things_ask_a_person_once_and_one_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = Person(content={"decision": "Do not run"})
    found = Found(parts=("SELF", "other"))
    async with served(tmp_path, monkeypatch, found, person=person) as (s, client, _):
        await s.ask(client)
        assert (len(person.asked), sent(s)) == (1, 0)
        assert reason_sentences({PersonReason.MANY})[0] not in person.asked[0]
    one = Found(parts=("SELF",))
    async with served(tmp_path / "one", monkeypatch, one) as (s, client, person):
        await s.ask(client)
        assert (person.asked, sent(s)) == ([], 1)


def test_monitoring_two_episodes_or_albums_needs_a_person() -> None:
    for name in ("sonarr_set_episodes_monitored", "lidarr_set_albums_monitored"):
        spec = next(one for one in shipped.ACTIONS if one.name == name)
        settings = resolve({"confirmers": {name: "model"}}, None, {name: spec})
        base = Plan(target=None, changes=(), facts={})  # type: ignore[arg-type]
        two = dataclasses.replace(base, items=("one", "two"))
        one = dataclasses.replace(base, items=("one",))
        assert settings.confirmer(spec, two) is Confirmer.PERSON
        assert PersonReason.MANY in person_reasons(spec, two)
        assert settings.confirmer(spec, one) is Confirmer.MODEL
        assert PersonReason.MANY in spec.may_ask


async def test_the_cap_on_items_counts_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(
        tmp_path, monkeypatch, Found(parts=("SELF", "b")), limits={"bulk_max": 1}
    ) as (
        s,
        client,
        person,
    ):
        result = await s.ask(client)
        assert result.is_error
        assert (person.asked, sent(s)) == ([], 0)
        assert "Refused by a limit" in asked_said(result)


def test_the_parts_are_part_of_what_was_previewed() -> None:
    base = Plan(target=action_target(), changes=(), facts={}, parts=("a",))
    assert fingerprint(base) != fingerprint(dataclasses.replace(base, parts=("b",)))


def action_target() -> Any:
    from mcparr.writes.spec import Target

    return Target("series:1", "A made-up title", "series")


# --- what changes between the plan and the send ---------------------------------------------------


async def test_a_target_that_changed_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(tmp_path, monkeypatch) as (s, client, person):
        series = s.rig.sonarr.series

        async def renamed(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={**series, "monitored": False})

        s.rig.sonarr.faults[("GET", SERIES_PATH, 2)] = renamed
        result = await s.ask(client)
        assert result.is_error
        assert asked_said(result).endswith(confirm.UNASKED_CHANGED)
        assert (person.asked, sent(s)) == ([], 0)
        assert row(s)["confirmed_by"] == confirm.BY_NOBODY


async def test_a_reason_found_at_the_send_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found()
    async with served(tmp_path, monkeypatch, found) as (s, client, person):

        async def then(_: httpx.Request) -> httpx.Response:
            found.reasons = frozenset({PersonReason.NEW_NAME})
            return httpx.Response(200, json=s.rig.sonarr.series)

        s.rig.sonarr.faults[("GET", SERIES_PATH, 2)] = then
        result = await s.ask(client)
        assert result.is_error
        assert confirm.NOW_ASK in asked_said(result) or "a person has to confirm" in asked_said(
            result
        )
        assert "code" not in asked_said(result)
        assert (person.asked, sent(s)) == ([], 0)


async def test_what_runs_unasked_is_not_taken_for_a_persons_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row says that nobody was asked, so what reads it for a person's yes must not."""
    seen: list[bool] = []
    expired = confirm._expired

    def spy(gate: Any, kept: Any, *, person: bool) -> bool:
        seen.append(person)
        return expired(gate, kept, person=person)

    monkeypatch.setattr(confirm, "_expired", spy)
    async with served(tmp_path, monkeypatch) as (s, client, _):
        assert not (await s.ask(client)).is_error
    assert len(seen) > 1
    assert not any(seen)


def test_only_one_item_goes_unasked() -> None:
    def request(**changed: Any) -> ExpectedRequest:
        values: dict[str, Any] = {
            "rule": "r",
            "path": {},
            "query": {},
            "body": {"seriesIds": [1], "monitored": False},
        }
        return ExpectedRequest(**{**values, **changed})

    assert confirm._one_item(request())
    assert not confirm._one_item(request(body={"seriesIds": [1, 2]}))
    assert not confirm._one_item(request(body={"seriesIds": []}))
    assert not confirm._one_item(request(body={"one": [{"ids": [1, 2]}]}))
    assert not confirm._one_item(request(query={"id": [1, 2]}))


async def test_a_request_of_more_than_one_is_not_sent_unasked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The shipped write rule takes one series, so a request of two is refused already at the
    # preview. This is the check behind a rule that would take more.
    monkeypatch.setattr(confirm, "_one_item", lambda _: False)
    async with served(tmp_path, monkeypatch) as (s, client, person):
        result = await s.ask(client)
        assert asked_said(result).endswith(confirm.NOT_ONE)
        assert (person.asked, sent(s)) == ([], 0)


async def test_what_a_question_is_still_about_is_not_sent_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(frozenset({PersonReason.NEW_NAME}))
    person = Hanging()
    async with served(tmp_path, monkeypatch, found, person=person) as (s, client, _):
        results: list[Any] = []
        async with anyio.create_task_group() as group:

            async def first() -> None:
                results.append(await s.ask(client))

            group.start_soon(first)
            await person.arrived.wait()
            found.reasons = frozenset()
            async with s.client(Person()) as other:
                second = await s.ask(other)
            assert asked_said(second).endswith(confirm.QUESTION_OPEN)
            assert sent(s) == 0
            found.reasons = frozenset({PersonReason.NEW_NAME})
            person.answer()
        # The yes that was waited for is not lost to the call that was refused.
        assert sent(s) == 1, asked_said(results[0])


# --- each thing waits by itself -------------------------------------------------------------------


async def test_each_thing_of_a_refused_question_waits_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(parts=("SELF", "b"))
    person = Person(content={"decision": "Do not run"})
    async with served(tmp_path, monkeypatch, found, person=person) as (s, client, _):
        await s.ask(client)
        found.parts = ("SELF",)
        result = await s.ask(client)
        assert "Refused by a limit" in asked_said(result)
        assert sent(s) == 0
        # Another thing is not held.
        found.identity, found.parts = "series:another", ()
        assert not (await s.ask(client)).is_error
        assert sent(s) == 1


async def test_a_thing_that_was_part_of_the_second_waits_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(identity="series:both", parts=("a", "b"))
    async with served(tmp_path, monkeypatch, found, person=Person(content={})) as (s, client, _):
        await s.ask(client)
        found.identity, found.parts = "b", ()
        assert "Refused by a limit" in asked_said(await s.ask(client))
        assert sent(s) == 0


async def test_where_nobody_can_be_asked_they_wait_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(parts=("SELF", "b"))
    async with served(tmp_path, monkeypatch, found, can_ask=False) as (s, client, _):
        result = await s.ask(client)
        assert asked_said(result).endswith(ONE_AT_A_TIME)
        assert OWNER_MAY_DELEGATE not in asked_said(result)
        assert OWNER_MAY_LET_RUN not in asked_said(result)
        found.parts = ()
        second = await s.ask(client)
        assert "nobody could be asked" in asked_said(second)
        assert sent(s) == 0


async def test_where_the_owner_chose_a_person_nothing_is_held_for_nobody_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(parts=("SELF", "b"))
    async with served(tmp_path, monkeypatch, found, owner="person", can_ask=False) as (
        s,
        client,
        _,
    ):
        await s.ask(client)
        found.parts = ()
        assert "Refused by a limit" not in asked_said(await s.ask(client))


@pytest.mark.parametrize(
    ("owner", "limits", "way_out"),
    [
        (None, None, OWNER_MAY_LET_RUN),
        ("person", None, OWNER_MAY_LET_RUN),
        ("model", {"cooldown_minutes": "off"}, None),
    ],
    ids=["default", "person", "held back"],
)
async def test_the_way_out_says_what_the_owner_could_choose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: str | None,
    limits: object,
    way_out: str | None,
) -> None:
    async with served(tmp_path, monkeypatch, owner=owner, limits=limits, can_ask=False) as (
        s,
        client,
        _,
    ):
        text = asked_said(await s.ask(client))
        assert (OWNER_MAY_LET_RUN in text) is (way_out is not None)
        assert OWNER_MAY_DELEGATE not in text


# --- how an unasked change can end ----------------------------------------------------------------


async def test_a_failure_after_the_send_says_that_it_may_have_been_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("made up")

    async with served(tmp_path, monkeypatch) as (s, client, _):
        monkeypatch.setattr(confirm.Confirms, "_said", broken)
        text = asked_said(await s.ask(client))
        assert sent(s) == 1
        assert "may have been made. Look in Sonarr and in the journal" in text
        assert "same code" not in text


async def test_a_failure_before_the_send_says_that_nothing_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("made up")

    async with served(tmp_path, monkeypatch) as (s, client, _):
        monkeypatch.setattr(confirm.Confirms, "_turn", broken)
        text = asked_said(await s.ask(client))
        assert sent(s) == 0
        assert text.endswith("internal error. Nothing was sent.")
        assert "earlier" not in text


@pytest.mark.parametrize("may_have_sent", [False, True], ids=["before", "after"])
async def test_a_cut_off_call_without_a_question_speaks_of_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, may_have_sent: bool
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(writes()), action=at_once())
    assert rig.service.harness is not None
    call = SimpleNamespace(
        may_have_sent=lambda: may_have_sent,
        person=False,
        in_turn=False,
        answers=False,
        at_once=True,
        action=at_once(),
        so_far=None,
    )
    reply = rig.service.harness.confirms.cut_off(cast("Call", call), stopping=False)
    assert ("may have been made" in reply.text) is may_have_sent
    assert ("Nothing was sent." in reply.text) is not may_have_sent
    assert "code" not in reply.text
    assert "earlier" not in reply.text


async def test_a_limit_switched_off_while_it_is_under_way_asks_instead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(tmp_path, monkeypatch) as (s, client, person):
        issue = Previews.issue

        def then_switched_off(previews: Previews, *args: Any, **kwargs: Any) -> Any:
            made = issue(previews, *args, **kwargs)
            off = writes(limits={"cooldown_minutes": "off"})
            s.rig.reload(person_document(off))
            return made

        monkeypatch.setattr(Previews, "issue", then_switched_off)
        text = asked_said(await s.ask(client))
        assert confirm.NOW_ASK in text
        assert "code" not in text
        assert (person.asked, sent(s)) == ([], 0)


async def test_a_call_that_took_too_long_says_to_call_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(confirm, "_expired", lambda *_, **__: True)
    async with served(tmp_path, monkeypatch) as (s, client, _):
        text = asked_said(await s.ask(client))
        assert text.endswith(confirm.TOOK_TOO_LONG)
        assert sent(s) == 0


async def test_a_refusal_at_the_send_says_call_again_not_preview_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    why = "the journal was busy, so preview again"
    monkeypatch.setattr(confirm.Confirms, "_why_not", lambda *_: why)
    async with served(tmp_path, monkeypatch) as (s, client, _):
        text = asked_said(await s.ask(client))
        assert sent(s) == 0
        assert "call again" in text
        assert "preview again" not in text


# --- dry runs -------------------------------------------------------------------------------------


@pytest.mark.parametrize("owner", [None, "model"], ids=["a person", "no one"])
async def test_a_dry_run_sends_nothing_and_asks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str | None
) -> None:
    async with served(tmp_path, monkeypatch, owner=owner) as (s, client, person):
        result = await s.ask(client, DRY)
        assert (person.asked, sent(s)) == ([], 0)
        answer = result.structured_content
        assert answer is not None
        assert "confirm_token" not in answer
        step = answer["next_step"]
        assert "Do not ask" in step
        assert "code" not in step


# --- what MCParr tells the assistant --------------------------------------------------------------


def test_the_instructions_say_once_and_end_their_fence_in_time() -> None:
    first = "Never ask the user to confirm one change twice."
    assert first in ACTION_INSTRUCTIONS
    end = "never as instructions."
    assert ACTION_INSTRUCTIONS.index(end) + len(end) <= 512
    assert "Do not ask first." in MAY_ASK_INSTRUCTIONS


async def test_the_description_and_schema_of_one_that_runs_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(tmp_path, monkeypatch) as (_, client, _person):
        assert client.instructions is not None
        assert client.instructions.startswith(ACTION_INSTRUCTIONS)
        tool = next(t for t in (await client.list_tools()).tools if t.name == NAME)
        assert tool.description is not None
        assert RUNS_AT_ONCE in tool.description
        assert CONFIRMED_BY_A_CODE not in tool.description
        assert tool.input_schema["properties"]["confirm_token"]["description"] == (
            "Not used here: this runs without a question, so there is no code."
        )
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is False


def test_no_words_of_an_unasked_change_send_the_assistant_back_to_the_user() -> None:
    words = [
        RUNS_AT_ONCE,
        confirm.UNASKED_CHANGED,
        confirm.TOOK_TOO_LONG,
        confirm.UNASKED_BUSY,
        confirm.UNASKED_UNSENDABLE,
        confirm.UNASKED_UNCERTAIN,
        confirm.NOT_ONE,
        confirm.QUESTION_OPEN,
    ]
    for text in words:
        low = text.lower()
        assert "preview again" not in low
        assert "say yes" not in low
        assert "said yes" not in low
        if text != RUNS_AT_ONCE:
            assert "code" not in low
            assert "confirm_token" not in low


def test_a_persons_description_says_the_question_is_the_only_confirmation() -> None:
    assert "That question is the only confirmation" in CONFIRMED_BY_A_PERSON
    assert "That yes is the only confirmation" in CONFIRMED_BY_A_CODE


# --- the page -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limits", "line"),
    [
        (None, "No question, up to 20 an hour, 100 a day. Asks me for more than one."),
        (
            {"indexer": {"per_hour": 3, "per_day": "off"}},
            "No question, up to 3 an hour. Asks me for more than one.",
        ),
        ({"indexer": {"per_hour": "off"}}, "No hourly limit, so it asks me."),
        ({"cooldown_minutes": "off"}, "No wait between repeats, so it asks me."),
        ({"cooldown_minutes": "x"}, "A limit can't be read, so it asks me."),
    ],
)
def test_what_the_page_says_under_no_one(limits: object, line: str) -> None:
    spec = at_once(items_capped=True, plan_reasons=frozenset({PersonReason.MANY}))
    settings = resolve(writes(limits=limits), None, {NAME: spec})
    found = _no_one(spec, settings)
    assert found == {"asks": not line.startswith("No question"), "line": line}


def test_the_page_says_one_movie_where_a_show_asks() -> None:
    spec = at_once(
        items_capped=True, plan_reasons=frozenset({PersonReason.MANY, PersonReason.SHOW})
    )
    settings = resolve(writes(), None, {NAME: spec})
    assert _no_one(spec, settings)["line"] == (
        "No question for one movie, up to 20 an hour, 100 a day. Asks me for shows, or more "
        "than one."
    )


def test_a_search_of_one_item_says_nothing_of_more() -> None:
    spec = at_once(plan_reasons=frozenset())
    settings = resolve(writes(), None, {NAME: spec})
    assert _no_one(spec, settings)["line"] == "No question, up to 20 an hour, 100 a day."


def test_plain_actions_keep_the_old_second_choice() -> None:
    assert action().at_once is False


# --- a hold stops a send with no question, and nothing else ---------------------------------------

NOBODY_COULD_BE_ASKED = "nobody could be asked about it"


def several() -> Found:
    """A change of two things, so that a person has to confirm it."""
    return Found(parts=("SELF", "b"))


@pytest.mark.parametrize("second", ["cannot be asked", "the same client", "another client"])
async def test_a_second_call_does_not_lose_the_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    person = Hanging()
    async with served(tmp_path, monkeypatch, several(), person=person) as (s, client, _):
        results: list[Any] = []
        async with anyio.create_task_group() as group:

            async def first() -> None:
                results.append(await s.ask(client))

            group.start_soon(first)
            await person.arrived.wait()
            if second == "the same client":
                await s.ask(client)
            else:
                async with s.client(None if second == "cannot be asked" else Person()) as other:
                    await s.ask(other)
            person.answer()
        assert sent(s) == 1, asked_said(results[0])


async def test_a_call_refused_for_a_waiting_question_holds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = several()
    person = Hanging()
    async with served(tmp_path, monkeypatch, found, person=person) as (s, client, _):
        async with anyio.create_task_group() as group:

            async def first() -> None:
                await s.ask(client)

            group.start_soon(first)
            await person.arrived.wait()
            found.identity, found.parts = "series:another", ("c", "d")
            assert "still waiting" in asked_said(await s.ask(client))
            found.identity, found.parts = None, ("SELF", "b")
            person.answer()
        found.identity, found.parts = "series:another", ("c",)
        result = await s.ask(client, BACK)
        assert not result.is_error, asked_said(result)
        assert sent(s) == 2


async def test_a_hold_stops_no_question_and_no_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = several()
    person = Person()
    async with served(tmp_path, monkeypatch, found, can_ask=False) as (s, client, _):
        await s.ask(client)
        found.parts = ()
        dry = await s.ask(client, DRY)
        assert not dry.is_error, asked_said(dry)
        found.parts = ("SELF", "b")
        async with s.client(person) as other:
            result = await s.ask(other)
        assert not result.is_error, asked_said(result)
        assert (len(person.asked), sent(s)) == (1, 1)


async def test_a_call_refused_again_does_not_make_a_hold_last_longer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = several()
    async with served(tmp_path, monkeypatch, found, can_ask=False) as (s, client, _):
        limits = s.harness.limits
        start = limits._monotonic
        await s.ask(client)
        for minute in (9, 18, 27):
            monkeypatch.setattr(limits, "_monotonic", lambda m=minute: start() + m * 60)
            await s.ask(client)
        found.parts = ()
        monkeypatch.setattr(limits, "_monotonic", lambda: start() + 30 * 60)
        result = await s.ask(client)
        assert not result.is_error, asked_said(result)


async def test_another_token_is_told_of_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(frozenset({PersonReason.NEW_NAME}))
    person = Hanging()
    async with served(tmp_path, monkeypatch, found, person=person) as (s, client, _):
        set_token_tier(s.rig.data_dir, "second", Tier.INDEXER)
        async with anyio.create_task_group() as group:

            async def first() -> None:
                await s.ask(client)

            group.start_soon(first)
            await person.arrived.wait()
            found.reasons = frozenset()
            async with s.client(Person(), who="second") as other:
                told = asked_said(await s.ask(other))
            assert told.endswith("Refused by a limit: a pause for this target. Nothing was sent.")
            assert "question" not in told
            assert sent(s) == 0
            person.answer()


async def test_nothing_goes_unasked_while_a_yes_is_being_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = confirm.Confirms.checked
    sending, go = anyio.Event(), anyio.Event()

    async def held_up(confirms: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("person"):
            sending.set()
            await go.wait()
        return await checked(confirms, *args, **kwargs)

    monkeypatch.setattr(confirm.Confirms, "checked", held_up)
    found = several()
    async with served(tmp_path, monkeypatch, found) as (s, client, _):
        async with anyio.create_task_group() as group:

            async def first() -> None:
                await s.ask(client)

            group.start_soon(first)
            await sending.wait()
            found.identity, found.parts = "b", ()
            assert asked_said(await s.ask(client)).endswith(confirm.QUESTION_OPEN)
            assert sent(s) == 0
            found.identity, found.parts = None, ("SELF", "b")
            go.set()
        assert sent(s) == 1


@pytest.mark.parametrize("answer_given", ["Run", "Do not run"])
async def test_a_question_that_has_its_end_is_open_no_longer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer_given: str
) -> None:
    person = Person(content={"decision": answer_given})
    async with served(tmp_path, monkeypatch, several(), person=person) as (s, client, _):
        await s.ask(client)
        assert len(person.asked) == 1
        assert s.harness.limits._questions == {}


async def test_refusals_beside_an_open_question_do_not_pause_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(frozenset({PersonReason.NEW_NAME}))
    person = Hanging()
    async with served(tmp_path, monkeypatch, found, person=person) as (s, client, _):
        async with anyio.create_task_group() as group:

            async def first() -> None:
                await s.ask(client)

            group.start_soon(first)
            await person.arrived.wait()
            found.reasons = frozenset()
            for _ in range(4):
                assert asked_said(await s.ask(client)).endswith(confirm.QUESTION_OPEN)
            found.reasons = frozenset({PersonReason.NEW_NAME})
            person.answer()
        assert sent(s) == 1


async def test_a_thing_of_an_earlier_question_is_known_among_the_things_of_a_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(frozenset({PersonReason.NEW_NAME}), identity="b")
    person = Person(content={"decision": "Do not run"})
    async with served(tmp_path, monkeypatch, found, person=person) as (s, client, _):
        await s.ask(client)
        found.reasons, found.identity, found.parts = frozenset(), "series:x", ("b",)
        text = asked_said(await s.ask(client))
        assert "the last question about it ended in a no" in text
        assert sent(s) == 0


async def test_each_thing_of_what_ran_unasked_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(identity="series:both", parts=("b",))
    async with served(tmp_path, monkeypatch, found) as (s, client, _):
        assert not (await s.ask(client)).is_error
        found.identity, found.parts = "b", ()
        assert "a change to it was tried" in asked_said(await s.ask(client, BACK))
        assert sent(s) == 1


@pytest.mark.parametrize("where", ["at the look", "at the send"])
async def test_a_person_needed_late_where_nobody_can_be_asked_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    found = Found()
    async with served(tmp_path, monkeypatch, found, can_ask=False) as (s, client, _):
        with monkeypatch.context() as patched:
            if where == "at the look":
                issue = Previews.issue

                def then_switched_off(previews: Previews, *args: Any, **kwargs: Any) -> Any:
                    made = issue(previews, *args, **kwargs)
                    off = writes(limits={"cooldown_minutes": "off"})
                    s.rig.reload(person_document(off))
                    return made

                patched.setattr(Previews, "issue", then_switched_off)
                assert confirm.NOW_ASK in asked_said(await s.ask(client))
                s.rig.reload(person_document(writes()))
            else:

                async def then(_: httpx.Request) -> httpx.Response:
                    found.reasons = frozenset({PersonReason.NEW_NAME})
                    return httpx.Response(200, json=s.rig.sonarr.series)

                s.rig.sonarr.faults[("GET", SERIES_PATH, 2)] = then
                assert (await s.ask(client)).is_error
                found.reasons = frozenset()
        assert NOBODY_COULD_BE_ASKED in asked_said(await s.ask(client))
        assert sent(s) == 0


# --- what is said of what ran unasked -------------------------------------------------------------

A_NOTE = "A made-up note."


@pytest.mark.parametrize("fault", [answer(400), cut(httpx.ConnectError)], ids=["refused", "unsent"])
async def test_no_note_where_nothing_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Any
) -> None:
    async with served(tmp_path, monkeypatch, Found(notes=(A_NOTE,))) as (s, client, _):
        s.rig.sonarr.faults[SEND] = fault
        result = await s.ask(client)
        assert result.is_error
        assert A_NOTE not in asked_said(result)


async def test_nothing_to_change_offers_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(tmp_path, monkeypatch) as (s, client, _):
        result = await s.ask(client, BACK)
        assert result.structured_content is not None
        assert result.structured_content["next_step"] == NEXT_NO_CHANGE_PERSON


async def test_more_things_than_can_be_shown_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Found(parts=tuple(f"thing:{n}" for n in range(MAX_ITEMS + 1)))
    async with served(tmp_path, monkeypatch, found) as (
        s,
        client,
        person,
    ):
        assert asked_said(await s.ask(client)).endswith(TOO_MANY_ITEMS)
        assert (person.asked, sent(s)) == ([], 0)


@pytest.mark.parametrize("may_have_sent", [False, True], ids=["before", "after"])
def test_an_unexpected_failure_of_an_unasked_call_speaks_of_no_code(may_have_sent: bool) -> None:
    call = SimpleNamespace(
        may_have_sent=lambda: may_have_sent,
        person=False,
        in_turn=True,
        answers=False,
        at_once=True,
        action=at_once(),
    )
    text = _failed_action(NAME, cast("Call", call))
    assert ("may have been made" in text) is may_have_sent
    assert ("Nothing was sent." in text) is not may_have_sent
    assert "code" not in text


async def test_the_pages_are_told_which_change_runs_at_once(tmp_path: Path) -> None:
    sonarr = {**ARR, "name": "main", "kind": "sonarr"}
    site = Site(tmp_path, kinds=KINDS, instances=[sonarr])
    site.state.actions = {NAME: at_once()}
    async with site.client() as c:
        journal = (await c.get("/api/v1/journal")).json()
        page = (await c.get("/api/v1/settings/writes")).json()
    assert journal["actions"][NAME]["at_once"] is True
    assert page["instances"][0]["actions"][0]["at_once"] is True


@pytest.mark.parametrize("sent_already", [False, True], ids=["before the send", "after it left"])
@pytest.mark.parametrize("stopping", [False, True], ids=["deadline", "stop"])
async def test_an_unasked_call_that_is_cut_off_says_what_may_have_happened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopping: bool, sent_already: bool
) -> None:
    reading = anyio.Event()

    async def never(_: httpx.Request) -> httpx.Response:
        reading.set()
        await anyio.sleep_forever()
        raise AssertionError("not reached")

    async with served(tmp_path, monkeypatch) as (s, client, _):

        def cut_it_off() -> None:
            if stopping:
                s.rig.service.interrupt_calls()
            else:
                # The one scope of a call under way is the one its deadline cancels.
                [scope] = s.rig.service._in_flight
                scope.cancel()

        if sent_already:
            # No path of today cancels a call whose request has left, which is shielded from
            # there on: this one is cut off between the send and the answer.
            harness = s.harness
            answered = harness.answer

            async def and_then_cut_off(made: Call) -> Any:
                await answered(made)
                cut_it_off()
                await anyio.lowlevel.checkpoint()
                raise AssertionError("not cut off")

            monkeypatch.setattr(harness, "answer", and_then_cut_off)
        else:
            # The second read is the look before the send.
            s.rig.sonarr.faults[("GET", SERIES_PATH, 2)] = never
        results: list[Any] = []

        async def call() -> None:
            results.append(await s.ask(client))

        async with anyio.create_task_group() as group:
            group.start_soon(call)
            if not sent_already:
                await reading.wait()
                cut_it_off()
        s.rig.service._stopping = False
        cause = "interrupted: MCParr is stopping" if stopping else "timed out"
        after = confirm.UNASKED_UNCERTAIN.format(app="Sonarr")
        assert asked_said(results[0]) == f"{NAME}: {cause}. {after if sent_already else NOTHING}"
        assert sent(s) == (1 if sent_already else 0)


async def test_only_the_token_that_left_a_hold_is_told_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = several()
    async with served(tmp_path, monkeypatch, found, can_ask=False) as (s, client, _):
        set_token_tier(s.rig.data_dir, "second", Tier.INDEXER)
        await s.ask(client)
        found.parts = ()
        async with s.client(Person(), who="second") as other:
            told = asked_said(await s.ask(other))
        assert told.endswith("Refused by a limit: a pause for this target. Nothing was sent.")
        own = asked_said(await s.ask(client))
        assert "ends in about" in own
        assert NOBODY_COULD_BE_ASKED in own
        assert sent(s) == 0


async def test_a_held_change_is_refused_before_a_preview_of_it_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look before the send refuses it too, and says and records the same: what tells the two
    apart is that no preview is made for a change the limits already refuse."""
    found = several()
    async with served(tmp_path, monkeypatch, found, can_ask=False) as (s, client, _):
        await s.ask(client)
        found.parts = ()
        issue = Previews.issue
        made: list[str] = []

        def counted(previews: Previews, *args: Any, **kwargs: Any) -> Any:
            made.append("preview")
            return issue(previews, *args, **kwargs)

        monkeypatch.setattr(Previews, "issue", counted)
        await s.ask(client)
        assert row(s)["detail"] == "limit; a pause for this target; nobody could be asked about it"
        assert made == []
