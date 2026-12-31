"""What an answer says of the question (issue #679): after a Run, wherever the change may have
left, that the question was answered with Run, never that a person did it. A change the assistant
confirmed with a code says nothing of a question. And what a tag change that was read back says."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from mcparr.writes import confirm, elicit
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.spec import ApplyContext, ApplyResult, Plan, PlanRefused
from writes.arr_rig import CLIENT_NAME, ArrRig, FakeArr, switches
from writes.confirm_rig import SEND
from writes.person_rig import Person, make_rig, serving
from writes.person_rig import said as person_said
from writes.preview_rig import ARGUMENTS, NAME, Rig, code_of, said
from writes.test_action_arr_after_send import OUTCOMES, _end
from writes.test_action_arr_whole import CASES
from writes.test_person_2026 import legs
from writes.test_person_ends import puts

pytestmark = pytest.mark.anyio

RAN = "The question was answered with Run."
TITLE = "<<untrusted:sonarr.title>>The Made-Up Lighthouse (2019)<</>>"
MONITORED = f"{TITLE}: monitored changed from yes to no."
BY_TOOL = {case.tool: case for case in CASES}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def first_line(text: str) -> str:
    return text.partition("\n")[0]


def test_the_sentence_names_the_forms_own_choice_and_no_person() -> None:
    assert elicit.ANSWERED_RUN == f"The question was answered with {elicit.RUN}." == RAN
    assert confirm.PERSON_UNCERTAIN.endswith(f" {RAN}")
    assert RAN not in confirm.UNCERTAIN


async def test_after_a_run_the_answer_and_its_repeat_say_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        done = await c.reply(state)
        again = await c.reply(state)
    assert puts(rig) == 1
    assert len(rig.rows()) == 3
    assert first_line(person_said(done)) == f"The change was made. {RAN}"
    assert done.structured_content is not None
    assert done.structured_content["message"] == f"The change was made. {RAN} {MONITORED}"
    # The repeat says first that this is the first answer's answer: no new question was.
    heading, line = person_said(again).split("\n")[:2]
    assert (heading, line) == (confirm.FIRST_ANSWERED, f"The change was made. {RAN}")
    assert again.structured_content is not None
    assert again.structured_content["message"] == (
        f"{confirm.FIRST_ANSWERED} The change was made. {RAN} {MONITORED}"
    )
    for text in (person_said(done), person_said(again)):
        assert "person" not in text


async def test_a_change_confirmed_with_a_code_says_nothing_of_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with rig.running() as c:
        preview = await c.call(ARGUMENTS, name=NAME)
        sent = {**ARGUMENTS, "confirm_token": code_of(preview)}
        done = await c.call(sent, name=NAME)
        again = await c.call(sent, name=NAME)
    assert first_line(said(done)) == "The change was made."
    assert done["structuredContent"]["message"] == f"The change was made. {MONITORED}"
    assert again["structuredContent"]["replayed"] is True
    for found in (preview, done, again):
        assert "question was answered" not in str(found), str(found)


async def test_nothing_sent_after_a_run_says_nothing_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)

    async def meanwhile() -> None:
        rig.sonarr.series["monitored"] = False

    async with serving(rig) as s, s.client(Person(meanwhile=meanwhile)) as c:
        result = await s.ask(c)
    assert "The target changed since the preview" in person_said(result), person_said(result)
    assert RAN not in person_said(result)
    assert puts(rig) == 0


@pytest.mark.parametrize("stopped", ["the last look", "the action", "the network"])
async def test_a_change_stopped_after_a_run_and_before_the_send_says_nothing_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped: str
) -> None:
    async def refuse(context: ApplyContext, plan: Plan) -> ApplyResult:
        raise PlanRefused("changed", "The series changed.")

    async def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("fake", request=request)

    action = replace(SET_MONITORED, apply=refuse) if stopped == "the action" else SET_MONITORED
    rig = make_rig(tmp_path, monkeypatch, action=action)
    if stopped == "the network":
        rig.sonarr.faults[SEND] = unreachable
    async with serving(rig) as s, legs(s) as c:
        if stopped == "the last look":
            monkeypatch.setattr(s.harness.confirms, "_why_not", lambda change: "MCParr is stopping")
        state = await c.ask()
        done = await c.reply(state)
        again = await c.reply(state)
    # The Run was taken and the change begun, and then nothing left.
    assert [row["event"] for row in rig.rows()][-2:] == ["sending", "settled"]
    assert str(rig.rows()[-1]["detail"]).startswith("not sent")
    for found in (done, again):
        assert "Nothing was sent" in person_said(found), person_said(found)
        assert "question was answered" not in str(found), str(found)


@pytest.mark.parametrize("confirmed_by", ["person", "code"])
@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_every_end_of_a_sent_change_says_who_was_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, confirmed_by: str
) -> None:
    """Made, drift, not verified, unknown and refused by the app: each may have been sent."""
    case = BY_TOOL["sonarr_change_tags"]
    person = confirmed_by == "person"
    writes = switches(confirmers=None) if person else None
    rig = ArrRig(tmp_path, monkeypatch, **({"writes": writes} if person else {}))
    app = rig.apps["sonarr"]
    if person:

        async def meanwhile() -> None:
            _end(app, case, outcome)

        who = Person(meanwhile=meanwhile)
        async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
            text = person_said(await c.call_tool(case.tool, case.arguments))
    else:
        async with rig.running() as client:
            preview = await client.call(case.arguments, name=case.tool)
            _end(app, case, outcome)
            sent = {**case.arguments, "confirm_token": code_of(preview)}
            text = said(await client.call(sent, name=case.tool))
    assert app.writes == [case.request]
    line = first_line(text)
    assert (RAN in line) is person, text
    assert text.count("question was answered") == person, text


async def tags(
    rig: ArrRig, case_arguments: dict[str, Any], tool: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The answer of a tag change the assistant confirmed, and of the same call again."""
    async with rig.running() as c:
        preview = await c.call(case_arguments, name=tool)
        sent = {**case_arguments, "confirm_token": code_of(preview)}
        done = await c.call(sent, name=tool)
        again = await c.call(sent, name=tool)
    return done, again


@pytest.mark.parametrize(
    ("kind", "made", "read"),
    [
        ("sonarr", "tags added: {anime}", "asked tags on it are {anime}"),
        ("radarr", "tags removed: {keep}", "asked tags no longer on it are {keep}"),
        ("lidarr", "tags added: {anime}", "asked tags on it are {anime}"),
    ],
)
async def test_a_tag_change_read_back_as_asked_says_what_was_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, made: str, read: str
) -> None:
    case = BY_TOOL[f"{kind}_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    done, again = await tags(rig, case.arguments, case.tool)
    named = {one: f"<<untrusted:{kind}.value>>{one}<</>>" for one in ("anime", "keep")}
    made, read = made.format(**named), read.format(**named)
    title = done["structuredContent"]["target"]["title"]
    assert "read_narrower" not in done["structuredContent"]
    assert done["structuredContent"]["message"] == f"The change was made. {title}: {made}."
    assert f"Read back from {kind.capitalize()} after the change: {read}." in said(done)
    assert "read_narrower" not in again["structuredContent"]
    assert again["structuredContent"]["message"] == (
        f"{confirm.FIRST_ANSWER} The change was made. {title}: {made}."
    )


async def test_a_tag_change_a_person_said_run_to_says_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = BY_TOOL["sonarr_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(confirmers=None))
    async with serving(rig) as s, s.client(Person(), name=CLIENT_NAME) as c:  # type: ignore[arg-type]
        done = await c.call_tool(case.tool, case.arguments)
    assert done.structured_content is not None
    title = done.structured_content["target"]["title"]
    anime = "<<untrusted:sonarr.value>>anime<</>>"
    assert done.structured_content["message"] == (
        f"The change was made. {RAN} {title}: tags added: {anime}."
    )
    assert "read_narrower" not in done.structured_content


async def test_a_read_back_that_shows_another_name_stays_narrower(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tag is on the series, under a label that was renamed after the send: not all that was
    asked for was read as it was asked."""
    case = BY_TOOL["sonarr_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    app: FakeArr = rig.apps["sonarr"]

    async def renamed(request: httpx.Request) -> httpx.Response:
        response = app.serve(request)
        for tag in app.tags:
            if tag["label"] == "anime":
                tag["label"] = "animation"
        return response

    app.faults[case.request] = renamed
    done, again = await tags(rig, case.arguments, case.tool)
    assert app.writes == [case.request]
    for found in (done, again):
        structured = found["structuredContent"]
        assert structured["status"] == "applied", said(found)
        assert structured["read_narrower"] is True
        assert " Asked for " in structured["message"]
        assert "tags to add: " in structured["message"]
        assert "tags added" not in structured["message"]
    assert "asked tags on it are <<untrusted:sonarr.value>>animation<</>>." in said(done)
