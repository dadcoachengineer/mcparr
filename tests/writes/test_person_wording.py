"""What a person's question calls the instance, what another client of the token is told while
it waits, and what a change that changes nothing says, in both protocol versions."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import mcp_types as types
import pytest

from mcparr.writes import confirm
from mcparr.writes.elicit import NEEDS_PERSON, NO_FIT, OWNER_MAY_DELEGATE
from mcparr.writes.preview import NEXT_NO_CHANGE, NEXT_NO_CHANGE_PERSON
from writes.person_rig import PERSON, Person, Served, person_document, said, serving
from writes.preview_rig import ARGUMENTS, NAME, RADARR, SONARR, Rig
from writes.test_person_2026 import MADE, altered, answer, legs

pytestmark = pytest.mark.anyio
MODES = ("legacy", "auto")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def config(*names: str) -> dict[str, Any]:
    switched = {"local": True, "actions": {NAME: True}}
    found = person_document({**PERSON, "instances": {name: switched for name in names}})
    found["instances"] = [*({**SONARR, "name": name} for name in names), RADARR]
    return found


def puts(rig: Rig) -> int:
    return sum(request[0] != "GET" for request in rig.sonarr.log)


@asynccontextmanager
async def asking(s: Served, mode: str, who: Person) -> AsyncIterator[Any]:
    """A client of one protocol version, as a function that makes the call."""
    async with s.client(who, mode=mode) as client:
        assert (client.protocol_version == "2026-07-28") == (mode == "auto")

        async def call(arguments: dict[str, Any] | None = None) -> types.CallToolResult:
            return await s.ask(client, arguments)

        yield call


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("names", "shown"),
    [
        (("sonarr",), "in Sonarr? "),
        (("sonarr-main",), "in Sonarr (sonarr-main)? "),
        (("sonarr", "sonarr-4k"), "in Sonarr (sonarr)? "),
    ],
)
async def test_the_question_names_the_instance_only_where_that_tells_something(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    names: tuple[str, ...],
    shown: str,
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=config(*names))
    who = Person("decline")
    arguments = dict(ARGUMENTS)
    if len(names) > 1:
        arguments["instance"] = names[0]
    async with serving(rig) as s, asking(s, mode, who) as call:
        await call(arguments)
    assert len(who.asked) == 1
    assert shown in who.asked[0]


async def test_a_second_instance_added_while_a_question_is_open_voids_it_in_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=config("sonarr"))

    async def add() -> None:
        rig.reload(config("sonarr", "sonarr-4k"))

    who = Person(meanwhile=add)
    async with serving(rig) as s, s.client(who) as client:
        result = await s.ask(client)
    assert "in Sonarr? " in who.asked[0]
    assert result.is_error
    assert said(result) == f"{NAME}: {confirm.VOIDED}"
    assert puts(rig) == 0


async def test_a_second_instance_added_while_a_question_is_open_voids_it_between_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=config("sonarr"))
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        rig.reload(config("sonarr", "sonarr-4k"))
        result = await c.reply(state)
    assert result.is_error
    assert said(result) == f"{NAME}: {confirm.VOIDED}"
    assert puts(rig) == 0


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("confirmer", "code"), [("person", ""), ("model", " There is no code.")])
async def test_a_call_that_changes_nothing_speaks_of_a_code_only_to_an_assistant_that_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, confirmer: str, code: str
) -> None:
    found = person_document({**PERSON, "confirmers": {NAME: confirmer}})
    rig = Rig(tmp_path, monkeypatch, config=found)
    who = Person()
    async with serving(rig) as s, asking(s, mode, who) as call:
        result = await call({**ARGUMENTS, "monitored": True})
    assert said(result).split("\n")[0] == f"No change: it is already as asked.{code}"
    assert result.structured_content is not None
    assert result.structured_content["next_step"] == (
        NEXT_NO_CHANGE if code else NEXT_NO_CHANGE_PERSON
    )
    assert who.asked == []
    assert puts(rig) == 0


@pytest.mark.parametrize("mode", MODES)
async def test_another_client_of_the_token_is_told_where_the_question_may_be(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=person_document())
    async with serving(rig) as s, legs(s) as first:
        await first.ask()
        async with asking(s, mode, Person(clock=s.person.clock)) as call:  # type: ignore[attr-defined]
            result = await call()
    assert result.is_error
    head, _, minutes = said(result).partition(", in up to ")
    assert head == (
        f"{NAME}: Nothing was sent. A question with this token is still waiting, here or in "
        "another conversation: answer it there, or call again when it has run out"
    )
    assert minutes.endswith(("minute.", "minutes."))
    assert puts(rig) == 0


def test_a_person_hears_of_a_question_and_a_code_of_a_preview() -> None:
    for text in (confirm.ANSWER_ENDED, confirm.QUESTION_ENDED):
        assert text.startswith("This question has ended; call again. ")
    assert confirm.ANSWER_ENDED.endswith(confirm.LOOK_IF_ANSWERED)
    assert confirm.ENDED == "This preview ended; preview again. Nothing was sent."


async def the_right_answer_still_works(rig: Rig, c: Any, state: str) -> None:
    assert puts(rig) == 0
    assert MADE in said(await c.reply(state))
    assert puts(rig) == 1


WRONG = (
    "a changed state",
    "a cut state",
    "an empty state",
    "another token's state",
    "other arguments",
    "another token answering",
    "another server's state",
    "another client",
)


@pytest.mark.parametrize("case", WRONG)
async def test_an_answer_that_does_not_fit_leaves_the_question_open_and_is_not_told_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    listed = person_document({**PERSON, "person_clients": ["scripted", "other"]})
    rig = Rig(tmp_path / "here", monkeypatch, config=listed)
    there = Rig(tmp_path / "there", monkeypatch, config=person_document())
    async with serving(there) as t, legs(t) as other_server:
        elsewhere = await other_server.ask()
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        async with legs(s, who="second") as second:
            theirs = await second.ask()
            if case == "another token answering":
                wrong = await second.reply(state)
        if case == "a changed state":
            wrong = await c.reply(altered(state))
        elif case == "a cut state":
            wrong = await c.reply(state[:-7])
        elif case == "an empty state":
            wrong = await c.reply("")
        elif case == "another token's state":
            wrong = await c.reply(theirs)
        elif case == "other arguments":
            wrong = await c.reply(state, arguments={**ARGUMENTS, "monitored": True})
        elif case == "another server's state":
            wrong = await c.reply(elsewhere)
        elif case == "another client":
            asker = s.harness.person.asker  # opening a client installs its own
            async with s.client(Person(), name="other", mode="auto") as another:
                got = await another.session.call_tool(
                    NAME,
                    dict(ARGUMENTS),
                    input_responses=answer(),
                    request_state=state,
                    allow_input_required=True,
                )
            s.harness.person.asker = asker
            assert isinstance(got, types.CallToolResult)
            wrong = got
        assert wrong.is_error
        assert said(wrong) == f"{NAME}: {NO_FIT} {confirm.LOOK_IF_ANSWERED}"
        await the_right_answer_still_works(rig, c, state)


async def test_no_question_and_another_tokens_question_read_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=person_document())
    async with serving(rig) as s, legs(s, who="second") as second:
        theirs = await second.ask()
        async with legs(s) as c:
            none = await c.reply("made-up")
            another = await c.reply(theirs)
    assert none.model_dump_json() == another.model_dump_json()
    assert puts(rig) == 0


@pytest.mark.parametrize(("mode", "name"), [("legacy", "scripted"), ("auto", "")])
async def test_a_program_that_cannot_be_asked_is_told_what_it_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, name: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=person_document())
    # Without a form in a session; with a form and without a name between calls.
    who = Person() if mode == "auto" else None
    async with serving(rig) as s, s.client(who, name=name, mode=mode) as client:
        result = await client.call_tool(NAME, dict(ARGUMENTS))
    assert result.is_error
    assert said(result) == f"{NAME}: {NEEDS_PERSON} {OWNER_MAY_DELEGATE}"
    assert "gives its name. This one does not. " in said(result)
    assert rig.sonarr.log == []


async def test_without_an_answer_both_places_say_the_same_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = person_document({**PERSON, "person_clients": ["scripted", "other"]})
    rig = Rig(tmp_path, monkeypatch, config=listed)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        at_the_seal = await c.send(altered(state))
        asker = s.harness.person.asker  # opening a client installs its own
        async with s.client(Person(), name="other", mode="auto") as another:
            further_in = await another.session.call_tool(
                NAME, dict(ARGUMENTS), request_state=state, allow_input_required=True
            )
        s.harness.person.asker = asker
        await the_right_answer_still_works(rig, c, state)
    assert isinstance(further_in, types.CallToolResult)
    assert said(at_the_seal) == said(further_in) == f"{NAME}: {NO_FIT}"


@pytest.mark.parametrize("mode", MODES)
async def test_a_second_sonarr_that_is_switched_off_keeps_the_name_in_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # The owner may switch it on again, so the name stays.
    found = config("sonarr", "sonarr-4k")
    found["instances"][1]["enabled"] = False
    rig = Rig(tmp_path, monkeypatch, config=found)
    who = Person("decline")
    async with serving(rig) as s, asking(s, mode, who) as call:
        await call()
    assert len(who.asked) == 1
    assert "in Sonarr (sonarr)? " in who.asked[0]


@pytest.mark.parametrize("mode", MODES)
async def test_a_yes_for_a_preview_that_ran_out_while_the_person_thought_ends_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=person_document())
    later = [0.0]
    real = time.time
    # Only the check of the preview's age sees the later time: the store has not noticed.
    monkeypatch.setattr(
        confirm, "time", SimpleNamespace(time=lambda: real() + later[0], monotonic=time.monotonic)
    )

    async def run_out() -> None:
        later[0] = 3600.0

    who = Person(meanwhile=run_out)
    async with serving(rig) as s, asking(s, mode, who) as call:
        result = await call()
    assert len(who.asked) == 1
    assert result.is_error
    assert said(result).startswith(f"{NAME}: {confirm.QUESTION_ENDED}")
    assert puts(rig) == 0
