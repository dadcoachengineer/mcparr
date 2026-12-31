"""The owner's choice of who confirms a change: a person unless the owner gives an action that may
be delegated to the assistant, and what a change of that choice does to what is under way."""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import httpx2
import mcp_types as types
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from test_service import ARR

from mcparr.service import (
    ACTION_INSTRUCTIONS,
    CONFIRMED_BY_A_CODE,
    CONFIRMED_BY_A_PERSON,
    PERSON_INSTRUCTIONS,
)
from mcparr.tokens import set_token_tier
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import (
    PERSON_EFFECTS,
    ActionClass,
    Audience,
    Confirmer,
    Effect,
    Tier,
)
from mcparr.writes.confirm import FIRST_ANSWERED, LEVEL_CHANGED, NOW_A_PERSON, VOIDED
from mcparr.writes.elicit import NEEDS_PERSON, OWNER_MAY_DELEGATE, PAUSE_NOTE
from mcparr.writes.journal import HEAD_FILE, Journal
from mcparr.writes.limits import Caps, Limit, LimitSettings, Refusal
from mcparr.writes.preview import (
    NEXT_DRY_RUN,
    NEXT_DRY_RUN_UNASKED,
    NO_FORM_HERE,
)
from mcparr.writes.settings import WriteSettings, resolve
from mcparr.writes.spec import ActionSpec, ActionSpecError
from writes.action_fixtures import action, register
from writes.confirm_rig import SEND, at_read, confirmed, previewed
from writes.person_rig import CLIENT, PERSON, Person, make_rig, person_document, serving
from writes.person_rig import said as asked_said
from writes.preview_rig import ARGUMENTS, NAME, SWITCHES, Rig, code_of, document, said
from writes.test_person_2026 import altered, answer, legs
from writes.web_rig import Site

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


OPEN = action(name="fakearr_open", confirmer=Confirmer.PERSON, owner_may_delegate=True)
HELD = action(name="fakearr_held", confirmer=Confirmer.PERSON)
PLAIN = action(name="fakearr_plain")
ACTIONS = {a.name: a for a in (OPEN, HELD, PLAIN)}

# Who confirms is left to the action: no entry.
DEFAULT: dict[str, Any] = {k: v for k, v in SWITCHES.items() if k != "confirmers"}
DELEGATED: dict[str, Any] = {**DEFAULT, "confirmers": {NAME: "model"}}
SET_TO_PERSON: dict[str, Any] = {**DEFAULT, "confirmers": {NAME: "person"}}
ASKABLE: dict[str, Any] = {**DEFAULT, "person_clients": [CLIENT]}


def read(confirmers: object, actions: dict[str, ActionSpec] | None = ACTIONS) -> WriteSettings:
    return resolve({"confirmers": confirmers}, None, actions)


def who(settings: WriteSettings) -> list[Confirmer]:
    return [settings.confirmer(a) for a in ACTIONS.values()]


# --- the spec -------------------------------------------------------------------------------------


def test_an_action_is_not_delegable_unless_it_says_so() -> None:
    assert action().owner_may_delegate is False
    assert HELD.owner_may_delegate is False


@pytest.mark.parametrize(
    "changed",
    [
        {"confirmer": None},
        {"confirmer": Confirmer.MODEL},
        {"cls": ActionClass.DESTRUCTIVE, "confirmer": None},
        {"cls": ActionClass.DESTRUCTIVE},
        *({"effects": frozenset({effect})} for effect in sorted(PERSON_EFFECTS, key=str)),
        {"effects": frozenset({Effect.NOTIFY}), "audience": Audience.APP_CHANNELS},
        {"effects": frozenset({Effect.NOTIFY}), "audience": Audience.OTHERS},
        {"owner_may_delegate": "yes"},
        {"owner_may_delegate": 1},
    ],
    ids=str,
)
def test_the_spec_refuses_a_delegation_it_may_not_have(changed: dict[str, Any]) -> None:
    values: dict[str, Any] = {"confirmer": Confirmer.PERSON, "owner_may_delegate": True}
    with pytest.raises(ActionSpecError):
        action(**{**values, **changed})


# --- the settings ---------------------------------------------------------------------------------


def test_only_an_opted_in_action_can_be_given_to_the_assistant() -> None:
    settings = read({name: "model" for name in ACTIONS})
    assert who(settings) == [Confirmer.MODEL, Confirmer.PERSON, Confirmer.MODEL]
    assert settings.model_actions == {OPEN.name}
    assert settings.problems == (
        f"writes.confirmers.{HELD.name}: a person confirms this action, whatever is set",
    )
    assert settings.policy() == {f"writes.confirmers.{OPEN.name}": "model"}


@pytest.mark.parametrize("value", ["Model", "MODEL", "model ", " model", True, None, ["model"]])
def test_only_the_exact_word_gives_an_action_to_the_assistant(value: object) -> None:
    settings = read({OPEN.name: value})
    assert settings.model_actions == frozenset()
    assert settings.confirmer(OPEN) is Confirmer.PERSON


def test_a_name_is_not_taken_on_trust_where_the_actions_are_not_given() -> None:
    settings = read({OPEN.name: "model"}, None)
    assert settings.model_actions == frozenset()
    assert settings.confirmer(OPEN) is Confirmer.PERSON


def test_without_a_setting_the_action_says_who() -> None:
    assert who(read({})) == [Confirmer.PERSON, Confirmer.PERSON, Confirmer.MODEL]
    assert read({OPEN.name: "person"}).confirmer(OPEN) is Confirmer.PERSON


@pytest.mark.parametrize(
    "settings",
    [
        WriteSettings(model_actions=frozenset({OPEN.name}), person_actions=frozenset({OPEN.name})),
        WriteSettings(model_actions=frozenset({OPEN.name}), all_person=True),
    ],
)
def test_a_setting_for_a_person_comes_first(settings: WriteSettings) -> None:
    assert settings.confirmer(OPEN) is Confirmer.PERSON


def test_a_list_of_names_never_loosens_an_action_that_did_not_opt_in() -> None:
    settings = WriteSettings(model_actions=frozenset({HELD.name}))
    assert settings.confirmer(HELD) is Confirmer.PERSON


@pytest.mark.parametrize("effect", sorted(PERSON_EFFECTS, key=str))
def test_a_person_effect_can_never_be_loosened(effect: Effect) -> None:
    spec = dataclasses.replace(OPEN)
    # Set past the spec's own checks, which refuse this.
    object.__setattr__(spec, "effects", frozenset({effect}))
    settings = read({OPEN.name: "model"}, {OPEN.name: spec})
    assert settings.confirmer(spec) is Confirmer.PERSON


@pytest.mark.parametrize("name", ["fakearr_opn", "Fakearr_Open", 7])
def test_an_unknown_name_still_asks_a_person_for_all(name: object) -> None:
    settings = read({OPEN.name: "model", name: "model"})
    assert who(settings) == [Confirmer.PERSON] * 3
    assert "so a person confirms every action" in settings.problems[0]
    assert settings.policy() == {"writes.confirmers": "person for every action"}


def test_loosening_is_journaled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(DEFAULT))

    def last() -> str:
        rows = [r for r in Journal(rig.db).rows() if r["event"] == "config"]
        return str(rows[-1]["plan"])

    rig.reload(document(DELEGATED))
    assert f"writes.confirmers.{NAME}: not set -> model" in last()
    rig.reload(document(DEFAULT))
    assert f"writes.confirmers.{NAME}: model -> not set" in last()
    rig.reload(document(DELEGATED))
    rig.reload(document(SET_TO_PERSON))
    assert f"writes.confirmers.{NAME}: model -> person" in last()


# --- what a call is answered ----------------------------------------------------------------------


@pytest.mark.parametrize("writes", [DEFAULT, SET_TO_PERSON], ids=["default", "person"])
async def test_a_preview_where_a_person_confirms_gives_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: dict[str, Any]
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(writes))
    async with rig.running() as c:
        handshake = await c.call()
        modern = await c.modern()
        dry = await c.call({**ARGUMENTS, "dry_run": True})
    assert said(handshake) == f"{NAME}: {NEEDS_PERSON} {OWNER_MAY_DELEGATE}"
    assert said(modern) == said(handshake)
    assert dry["isError"] is False
    assert "confirm_token" not in dry["structuredContent"]
    assert "person" in said(dry)
    assert rig.sonarr.writes == []


async def test_a_preview_of_a_delegated_change_gives_a_code_that_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(DELEGATED))
    async with rig.running() as c:
        modern = await c.modern()
        code = await previewed(c)
        result = await c.call(confirmed(code))
    assert modern["structuredContent"]["confirm_token"]
    assert said(result).startswith("The change was made.")
    assert len(rig.sonarr.writes) == 1


# --- the setting changes while something is under way ---------------------------------------------


@pytest.mark.parametrize("now", [DEFAULT, SET_TO_PERSON], ids=["entry removed", "person"])
async def test_a_code_is_refused_once_the_assistant_no_longer_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: dict[str, Any]
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(DELEGATED))
    async with rig.running() as c:
        code = await previewed(c)
        rig.reload(document(now))
        result = await c.call(confirmed(code))
    assert "now ask a person to confirm this change" in said(result)
    assert rig.sonarr.writes == []


async def test_a_setting_tightened_while_the_code_is_being_confirmed_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(DELEGATED))
    async with rig.running() as c:
        code = await previewed(c)
        # After the look at who confirms, and before the send.
        at_read(rig, 2, lambda: rig.reload(document(DEFAULT)))
        result = await c.call(confirmed(code))
    assert result["isError"] is True
    assert "settings changed" in said(result)
    assert rig.sonarr.writes == []


@pytest.mark.parametrize("back", [False, True], ids=["loosened", "loosened and back"])
async def test_a_yes_is_refused_when_the_setting_changed_while_the_question_was_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, back: bool
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(ASKABLE))

    async def change() -> None:
        loose = person_document({**ASKABLE, "confirmers": {NAME: "model"}})
        await anyio.to_thread.run_sync(rig.reload, loose)
        if back:
            await anyio.to_thread.run_sync(rig.reload, person_document(ASKABLE))

    person = Person(meanwhile=change)
    async with serving(rig) as s, s.client(person) as c:
        result: types.CallToolResult = await s.ask(c)
    assert len(person.asked) == 1
    assert result.is_error
    assert asked_said(result).endswith(VOIDED)
    assert rig.sonarr.writes == []


@pytest.mark.parametrize("era", ["handshake", "2026"])
async def test_a_question_the_owners_choice_voided_counts_as_no_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, era: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(ASKABLE))
    loose = person_document({**ASKABLE, "confirmers": {NAME: "model"}})
    strict = person_document(ASKABLE)

    async def change() -> None:
        await anyio.to_thread.run_sync(rig.reload, loose)
        await anyio.to_thread.run_sync(rig.reload, strict)

    # More than the failures that pause the tool, and each next one on the same target.
    times = 4
    told: list[str] = []
    async with serving(rig) as s:
        if era == "handshake":
            person = Person(meanwhile=change)
            async with s.client(person) as c:
                for _ in range(times):
                    told.append(asked_said(await s.ask(c)))
            assert len(person.asked) == times
        else:
            async with legs(s) as later:
                for _ in range(times):
                    state = await later.ask()
                    await change()
                    told.append(asked_said(await later.reply(state)))
                    # Nor does the same answer, given again.
                    told.append(asked_said(await later.reply(state)))
    # An end that counts for no limit promises no pause.
    assert all(VOIDED in text and PAUSE_NOTE not in text for text in told)
    ends = [(row["event"], row["detail"]) for row in rig.rows() if row["event"] != "asked"]
    assert [end for end in ends if end[0] != "config"] == [("refused", "voided")] * times
    assert rig.sonarr.writes == []


@pytest.mark.parametrize("what", ["a raised level", "another title"])
async def test_an_older_programs_yes_says_a_pause_may_apply_only_where_the_end_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(ASKABLE))

    async def change() -> None:
        if what == "a raised level":
            set_token_tier(rig.data_dir, "local", Tier.DESTRUCTIVE)
        else:
            rig.sonarr.series["title"] = "Another Made-Up Title"

    person = Person(meanwhile=change)
    async with serving(rig) as s, s.client(person) as c:
        told = asked_said(await s.ask(c))
    end = [(row["event"], row["detail"]) for row in rig.rows()][-1]
    if what == "a raised level":
        assert told == f"{NAME}: {LEVEL_CHANGED}"
        assert end == ("refused", "voided")
    else:
        assert told.endswith(PAUSE_NOTE)
        assert end == ("refused", "after_token")
    assert rig.sonarr.writes == []


async def test_a_yes_is_taken_where_nothing_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(ASKABLE))
    async with serving(rig) as s, s.client(Person()) as c:
        result = await s.ask(c)
    assert not result.is_error, asked_said(result)
    assert len(rig.sonarr.writes) == 1


# --- the way out is named only where there is one ----------------------------------------------


@pytest.mark.parametrize("may", [True, False], ids=["may be delegated", "may not"])
async def test_a_refusal_names_the_owners_way_out_only_where_the_action_has_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, may: bool
) -> None:
    spec = dataclasses.replace(SET_MONITORED, owner_may_delegate=may)
    rig = make_rig(tmp_path, monkeypatch, config=person_document(DEFAULT), action=spec)
    dry = {**ARGUMENTS, "dry_run": True}
    told: list[str] = []
    async with serving(rig) as s:
        # No form, on either era, and a dry run that says why nobody could be asked.
        for mode in ("legacy", "auto"):
            async with s.client(None, mode=mode) as c:
                told.append(asked_said(await s.ask(c)))
                told.append(asked_said(await s.ask(c, dry)))
        # A form, from an older program that is not on the list.
        async with s.client(Person()) as c:
            told.append(asked_said(await s.ask(c)))
            told.append(asked_said(await s.ask(c, dry)))
        # A question of 2026-07-28 answered by a call that declares no form.
        async with s.client(Person(), mode="auto") as c:
            question = await c.session.call_tool(NAME, dict(ARGUMENTS), allow_input_required=True)
            assert isinstance(question, types.InputRequiredResult)
        async with s.client(None, mode="auto") as c:
            answered = await c.session.call_tool(
                NAME,
                dict(ARGUMENTS),
                input_responses=answer(),
                request_state=question.request_state,
                allow_input_required=True,
            )
            assert isinstance(answered, types.CallToolResult)
            told.append(asked_said(answered))
    assert len(told) == 7
    assert [OWNER_MAY_DELEGATE in text for text in told] == [may] * 7
    assert rig.sonarr.writes == []


@pytest.mark.parametrize("may", [True, False], ids=["may be delegated", "may not"])
async def test_a_code_taken_over_by_a_person_names_the_way_out_only_where_there_is_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, may: bool
) -> None:
    # One that may not be delegated gives a code only where the assistant confirms it by itself.
    spec = (
        SET_MONITORED
        if may
        else dataclasses.replace(SET_MONITORED, confirmer=None, owner_may_delegate=False)
    )
    rig = make_rig(tmp_path, monkeypatch, config=person_document(DELEGATED), action=spec)
    async with serving(rig) as s, s.client(None) as c:
        code = code_of((await s.ask(c)).model_dump(by_alias=True))
        rig.reload(person_document(SET_TO_PERSON))
        refused = asked_said(await s.ask(c, confirmed(code)))
    assert "so this code can no longer be used" in refused
    assert NO_FORM_HERE in refused
    assert (OWNER_MAY_DELEGATE in refused) is may
    assert refused.endswith("Nothing was sent.")
    assert rig.sonarr.writes == []


# --- the note that a pause may apply -------------------------------------------------------------


def kept(result: types.CallToolResult) -> str:
    """A repeat's answer without the line that says it was kept."""
    heading, _, answer = asked_said(result).removeprefix(f"{NAME}: ").partition("\n")
    assert heading == FIRST_ANSWERED
    return answer


async def test_an_altered_state_is_answered_with_the_note_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        result = await c.reply(altered(state))
    assert asked_said(result) == (
        f"{NAME}: This answer doesn't fit a question that is still open. This call sent nothing. "
        "If a "
        "question is still waiting, answer that one. Otherwise call again. A pause may apply; the "
        "next call then says so. If this question was answered before, look in the journal before "
        "doing anything else."
    )


async def test_a_change_that_was_made_speaks_of_no_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        first = await c.reply(state)
        again = await c.reply(state)
    assert not first.is_error
    assert not again.is_error
    assert asked_said(again).startswith(FIRST_ANSWERED)
    assert PAUSE_NOTE not in asked_said(first) + asked_said(again)


async def test_a_repeat_for_an_action_no_longer_offered_keeps_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        rig.sonarr.series["title"] = "Another made-up series"
        first = await c.reply(state)
        rig.reload(person_document({**PERSON, "enabled": False}))
        again = await c.reply(state)
    assert asked_said(first).count(PAUSE_NOTE) == 1
    assert kept(again).count(PAUSE_NOTE) == 1


async def test_a_repeated_refusal_by_a_limit_names_its_own_time_and_no_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        # A limit that only the yes finds.
        refusal = Refusal(Limit.COOLDOWN, 60.0)
        monkeypatch.setattr(s.harness.limits, "confirm", lambda subject: refusal)
        first = await c.reply(state)
        again = await c.reply(state)
    assert asked_said(first) == f"{NAME}: {refusal.message}"
    assert kept(again) == refusal.message


async def test_the_note_ends_the_first_line_of_a_long_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)

    async def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400)

    rig.sonarr.faults[SEND] = refuse
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        first = await c.reply(state)
        again = await c.reply(state)
    for answer_ in (asked_said(first), kept(again)):
        lines = answer_.split("\n")
        assert len(lines) > 1
        assert lines[0].endswith(
            f"sent once and will not be again. The question was answered with Run. {PAUSE_NOTE}"
        )
        assert answer_.count(PAUSE_NOTE) == 1


# --- what is said follows the owner's choice, and a reload ----------------------------------------


async def test_the_tool_list_the_instructions_and_the_refusal_follow_a_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=person_document(DEFAULT))
    told = anyio.Event()

    async def on_message(message: object) -> None:
        if isinstance(message, types.ToolListChangedNotification):
            told.set()

    async def seen(url: str) -> tuple[str, types.Tool, dict[str, Any], str]:
        """What a program that connects now is told, and what one call of it answers."""
        async with connected(rig, url) as c:
            assert c.instructions is not None
            [tool] = [t for t in (await c.list_tools()).tools if t.name == NAME]
            dry = await c.call_tool(NAME, {**ARGUMENTS, "dry_run": True})
            assert dry.structured_content is not None
            refused = asked_said(await c.call_tool(NAME, dict(ARGUMENTS)))
            return c.instructions, tool, dry.structured_content, refused

    async with serving(rig) as s:
        instructions, tool, dry, refused = await seen(s.url)
        assert instructions == PERSON_INSTRUCTIONS
        assert tool.description is not None
        assert tool.description.endswith(CONFIRMED_BY_A_PERSON)
        assert dry["next_step"].startswith(NEXT_DRY_RUN_UNASKED)
        assert NEEDS_PERSON in refused
        hint = destructive(tool)

        async with connected(rig, s.url, message_handler=on_message) as open_client:
            await open_client.list_tools()
            rig.reload(person_document(DELEGATED))
            await rig.service.notify_tools_changed()
            with anyio.fail_after(10):
                await told.wait()
            [now] = [t for t in (await open_client.list_tools()).tools if t.name == NAME]
            assert now.description is not None
            assert now.description.endswith(CONFIRMED_BY_A_CODE)

        instructions, tool, dry, previewed_text = await seen(s.url)
        assert instructions == ACTION_INSTRUCTIONS
        assert dry["next_step"] == NEXT_DRY_RUN
        assert "confirm_token" in previewed_text
        # What the action does to things is the same whoever confirms it.
        assert (hint, destructive(tool)) == (False, False)


def destructive(tool: types.Tool) -> bool | None:
    assert tool.annotations is not None
    return tool.annotations.destructive_hint


@contextlib.asynccontextmanager
async def connected(rig: Rig, url: str, **kwargs: Any) -> AsyncIterator[Client]:
    """A handshake-era program that says it can show no question."""
    http = httpx2.AsyncClient(headers={"authorization": f"Bearer {rig.values['local']}"})
    async with (
        http,
        Client(streamable_http_client(url, http_client=http), mode="legacy", **kwargs) as client,
    ):
        yield client


# --- a question of 2026-07-28 that waits while the setting changes --------------------------------


@pytest.mark.parametrize("back", [False, True], ids=["loosened", "loosened and back"])
async def test_a_parked_question_takes_no_yes_after_the_setting_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, back: bool
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(DEFAULT))
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        rig.reload(person_document(DELEGATED))
        if back:
            rig.reload(person_document(DEFAULT))
        result = await c.reply(state)
        again = await c.reply(state)
    assert asked_said(result).endswith(VOIDED)
    assert asked_said(again).endswith(VOIDED)
    assert rig.sonarr.writes == []


async def test_a_2026_code_is_refused_once_a_person_confirms_and_the_next_call_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(DELEGATED))
    async with serving(rig) as s, legs(s) as c:
        preview = await c.send()
        assert isinstance(preview, types.CallToolResult)
        assert preview.structured_content is not None
        code = preview.structured_content["confirm_token"]
        rig.reload(person_document(DEFAULT))
        refused = await c.send(arguments=confirmed(code))
        assert isinstance(refused, types.CallToolResult)
        assert asked_said(refused) == f"{NAME}: {NOW_A_PERSON}"
        await c.ask()
    assert rig.sonarr.writes == []


# --- the pause after a restored backup ------------------------------------------------------------


@pytest.mark.parametrize(
    ("writes", "asks"),
    [(DEFAULT, True), (SET_TO_PERSON, True), (DELEGATED, False)],
    ids=["default", "person", "assistant"],
)
def test_the_pause_covers_the_questions_only_where_the_owner_keeps_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: dict[str, Any], asks: bool
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(writes))
    (tmp_path / HEAD_FILE).unlink()
    rig.service.journal.acknowledge_restore("owner")
    harness = rig.service.harness
    assert harness is not None
    # Nothing but the questions to a person is counted.
    only_questions = LimitSettings(
        caps=dict.fromkeys(ActionClass, Caps(None, None)),
        cooldown_minutes=None,
        pause_minutes=None,
    )
    monkeypatch.setattr(harness.limits, "_settings", lambda: only_questions)
    assert (harness.restore_left() is not None) is asks


# --- the page -------------------------------------------------------------------------------------

URL = "/api/v1/settings/writes"
BOTH = {"main": {"classes": {"local": True}, "actions": {OPEN.name: True}}}


def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **config: Any) -> Site:
    register(monkeypatch, OPEN, HELD, PLAIN)
    return Site(tmp_path, kinds=FAKE_SERVICE_KINDS, instances=[ARR], **config)


async def put(found: Site, changes: object) -> tuple[int, Any]:
    async with found.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        answer = await c.put(URL, json={"revision": revision, "changes": changes})
        return answer.status_code, answer.json()


async def test_the_page_lists_only_what_can_be_delegated_and_saves_the_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = site(tmp_path, monkeypatch)
    async with found.client() as c:
        before = (await c.get(URL)).json()
    assert [(c["name"], c["confirmer"]) for c in before["confirmers"]] == [(OPEN.name, "person")]
    assert before["all_person"] is False
    status, saved = await put(found, {"confirmers": {OPEN.name: "model"}})
    assert status == 200, saved
    assert saved["confirmers"][0]["confirmer"] == "model"
    assert found.config()["writes"] == {"confirmers": {OPEN.name: "model"}}
    assert f"writes.confirmers.{OPEN.name}: not set -> model" in str(found.rows())
    status, saved = await put(found, {"confirmers": {OPEN.name: "person"}})
    assert status == 200, saved
    assert saved["confirmers"][0]["confirmer"] == "person"
    assert found.config()["writes"] == {"confirmers": {OPEN.name: "person"}}
    assert f"writes.confirmers.{OPEN.name}: model -> person" in str(found.rows())


async def test_choosing_a_person_where_nothing_is_set_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = site(tmp_path, monkeypatch)
    status, saved = await put(found, {"confirmers": {OPEN.name: "person"}})
    assert status == 200, saved
    assert "writes" not in found.config()


@pytest.mark.parametrize(
    "confirmers",
    [
        {HELD.name: "model"},
        {PLAIN.name: "model"},
        {PLAIN.name: "person"},
        {"fakearr_none": "model"},
        {OPEN.name: "nobody"},
        {OPEN.name: True},
        {OPEN.name: None},
        "model",
        [OPEN.name],
    ],
    ids=str,
)
async def test_the_page_refuses_any_other_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmers: object
) -> None:
    found = site(tmp_path, monkeypatch)
    before = (tmp_path / "config.yaml").read_bytes()
    status, _ = await put(found, {"confirmers": confirmers})
    assert status == 400
    assert (tmp_path / "config.yaml").read_bytes() == before


@pytest.mark.parametrize(
    "written", [{"fakearr_mistyped": "person"}, "person"], ids=["a name", "not a set of names"]
)
async def test_the_page_gives_nothing_to_the_assistant_while_a_person_confirms_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: object
) -> None:
    found = site(tmp_path, monkeypatch, writes={"confirmers": written})
    before = (tmp_path / "config.yaml").read_bytes()
    async with found.client() as c:
        assert (await c.get(URL)).json()["all_person"] is True
    status, refused = await put(found, {"confirmers": {OPEN.name: "model"}})
    assert status == 400, refused
    assert (tmp_path / "config.yaml").read_bytes() == before


def test_the_real_action_asks_a_person_and_may_be_delegated() -> None:
    actions = {SET_MONITORED.name: SET_MONITORED}
    assert resolve(None, None, actions).confirmer(SET_MONITORED) is Confirmer.PERSON
    loose = read({SET_MONITORED.name: "model"}, actions)
    assert loose.confirmer(SET_MONITORED) is Confirmer.MODEL
