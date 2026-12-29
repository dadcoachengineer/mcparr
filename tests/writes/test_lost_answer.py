"""A send whose answer was lost: nothing is sent again, the action reads back once, and the
outcome stays unknown unless the read back proves that this change did it."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.writes.actions.sonarr import SET_MONITORED, expected_request
from mcparr.writes.spec import (
    ActionSpec,
    ActionSpecError,
    ApplyContext,
    ApplyResult,
    Change,
    ExpectedRequest,
    Outcome,
    Plan,
    PlanContext,
)
from mcparr.writes.wclient import WriteRefused, WriteUnknown
from writes.preview_rig import ARGUMENTS, Rig, code_of, said
from writes.test_action_sonarr import PUT, SERIES_ID, SERIES_PATH, answer, cut

pytestmark = pytest.mark.anyio

SEND = (*PUT, 1)
# The series is read for the preview, again at the confirmation, and then for the read back.
READ_BACK = ("GET", SERIES_PATH, 3)
UNKNOWN = "MCParr cannot tell whether Sonarr made the change"
DOUBT = "That does not show whether this change did it."


def lost(rig: Rig, *, done: bool) -> None:
    async def fault(request: httpx.Request) -> httpx.Response:
        if done:
            rig.sonarr.series["monitored"] = False
        raise httpx.ReadTimeout("fake: dropped", request=request)

    rig.sonarr.faults[SEND] = fault


async def sent(rig: Rig) -> dict[str, Any]:
    async with rig.running() as client:
        code = code_of(await client.call(dict(ARGUMENTS)))
        with anyio.fail_after(10):
            return await client.call({**ARGUMENTS, "confirm_token": code})


def reads_after_the_send(rig: Rig) -> int:
    after = rig.sonarr.log[rig.sonarr.log.index(PUT) + 1 :]
    return after.count(("GET", SERIES_PATH))


def ended(rig: Rig) -> object:
    return rig.rows()[-1]["outcome"]


@pytest.mark.parametrize(("done", "found"), [(True, "no"), (False, "yes")])
async def test_the_answer_says_what_the_read_back_found_and_stays_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, done: bool, found: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    lost(rig, done=done)
    result = await sent(rig)
    assert result["isError"]
    assert UNKNOWN in said(result)
    assert f"Read back from Sonarr: monitored is {found}.\n{DOUBT}" in said(result)
    assert "The change was made" not in said(result)
    assert ended(rig) == "unknown"
    assert rig.sonarr.writes == [PUT]
    assert reads_after_the_send(rig) == 1


async def test_a_server_error_is_read_back_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    rig.sonarr.faults[SEND] = answer(500)
    result = await sent(rig)
    assert "Read back from Sonarr: monitored is yes." in said(result)
    assert ended(rig) == "unknown"


async def test_a_read_back_that_fails_says_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    lost(rig, done=True)
    rig.sonarr.faults[READ_BACK] = cut(httpx.ReadTimeout)
    result = await sent(rig)
    assert UNKNOWN in said(result)
    assert "Read back" not in said(result)
    assert DOUBT not in said(result)
    assert ended(rig) == "unknown"


async def test_a_read_back_of_another_series_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)

    async def other(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**rig.sonarr.series, "id": 999})

    lost(rig, done=False)
    rig.sonarr.faults[READ_BACK] = other
    result = await sent(rig)
    assert "Read back from Sonarr: id is" in said(result)
    assert "monitored is yes." not in said(result).split(DOUBT)[0].split("Read back from")[-1]


async def test_a_stop_ends_the_read_back_of_a_lost_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)

    async def hangs(_: httpx.Request) -> httpx.Response:
        assert rig.service.harness is not None
        rig.service.harness.confirms.stopping()
        await anyio.sleep(30)
        raise AssertionError("the read back was not ended")

    lost(rig, done=True)
    rig.sonarr.faults[READ_BACK] = hangs
    result = await sent(rig)
    assert UNKNOWN in said(result)
    assert ended(rig) == "unknown"


def proving(outcome: Outcome, *, proven: bool, refused_too: bool = False) -> ActionSpec:
    """The Sonarr action with an apply that reads nothing and says what it is told to say."""

    async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
        request = expected_request(plan)
        (instance,) = context.instances("sonarr")
        caught = (WriteUnknown, WriteRefused) if refused_too else (WriteUnknown,)
        try:
            await context.writer(instance).send(request.rule, body=request.body)
        except caught:
            observed = (Change("monitored", False, True),)
            return ApplyResult(outcome, observed, proven=proven, notes=("A note.",))
        raise AssertionError("the send was answered")

    return replace(SET_MONITORED, apply=apply)


@pytest.mark.parametrize(
    ("outcome", "proven", "journaled", "first"),
    [
        (Outcome.APPLIED, True, "applied", "The change was made."),
        (Outcome.APPLIED, False, "unknown", UNKNOWN),
        (Outcome.DRIFT, True, "drift", "but Sonarr did not say that it did it, and reading"),
        (Outcome.DRIFT, False, "unknown", UNKNOWN),
        (Outcome.APPLIED_UNVERIFIED, True, "unknown", UNKNOWN),
    ],
)
async def test_only_a_proof_ends_a_lost_answer_as_anything_but_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Outcome,
    proven: bool,
    journaled: str,
    first: str,
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=proving(outcome, proven=proven))
    lost(rig, done=True)
    result = await sent(rig)
    assert first in said(result)
    assert "A note." in said(result)
    assert ended(rig) == journaled
    if journaled == "applied":
        assert "A note." in result["structuredContent"]["message"]


async def test_no_proof_outweighs_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = proving(Outcome.APPLIED, proven=True, refused_too=True)
    rig = Rig(tmp_path, monkeypatch, action=action)
    rig.sonarr.faults[SEND] = answer(400)
    result = await sent(rig)
    assert "Sonarr refused the change" in said(result)
    assert ended(rig) == "failed"


def unsure(outcome: Outcome, *, proven: bool = False) -> ActionSpec:
    """The Sonarr action that says 400 and 409 tell nothing of what the app did."""
    action = proving(outcome, proven=proven, refused_too=True)
    notes = {409: "A change was under way."}
    return replace(action, unknown_statuses=frozenset({400, 409}), refusal_notes=notes)


@pytest.mark.parametrize("status", [400, 409])
async def test_an_error_that_does_not_say_what_was_done_is_no_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=unsure(Outcome.UNKNOWN))
    rig.sonarr.faults[SEND] = answer(status)
    result = await sent(rig)
    assert UNKNOWN in said(result)
    assert f"(HTTP {status})" in said(result)
    assert "refused" not in said(result)
    assert "Read back from Sonarr: monitored is yes." in said(result)
    assert ("A change was under way." in said(result)) is (status == 409)
    end = rig.rows()[-1]
    assert (end["outcome"], end["status"]) == ("unknown", status)
    assert (
        end["detail"] == "the app answered with an error, which does not say what it did; A note."
    )
    assert rig.sonarr.writes == [PUT]


@pytest.mark.parametrize(
    ("outcome", "journaled", "first"),
    [
        (Outcome.APPLIED, "applied", "The change was made."),
        (Outcome.DRIFT, "drift", "but Sonarr did not say that it did it, and reading"),
    ],
)
async def test_a_proof_decides_after_such_an_error_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Outcome,
    journaled: str,
    first: str,
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=unsure(outcome, proven=True))
    rig.sonarr.faults[SEND] = answer(409)
    result = await sent(rig)
    assert first in said(result)
    # A note for the status belongs to an answer that is not simply the change made.
    assert ("A change was under way." in said(result)) is (outcome is Outcome.DRIFT)
    assert ended(rig) == journaled
    if outcome is Outcome.DRIFT:
        said_of_it = "the app answered with an error, and the read back differs"
        assert rig.rows()[-1]["detail"] == f"{said_of_it}; A note."
    assert "refused" not in str(rig.rows()[-1]["detail"])


async def test_a_refusal_of_another_status_stays_one_and_gets_its_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = replace(unsure(Outcome.APPLIED, proven=True), refusal_notes={403: "Not allowed here."})
    rig = Rig(tmp_path, monkeypatch, action=action)
    rig.sonarr.faults[SEND] = answer(403)
    result = await sent(rig)
    assert "Sonarr refused the change (HTTP 403)." in said(result)
    assert "Not allowed here." in said(result)
    assert ended(rig) == "failed"


async def test_a_stop_ends_the_read_back_after_such_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hangs(_: httpx.Request) -> httpx.Response:
        assert rig.service.harness is not None
        rig.service.harness.confirms.stopping()
        await anyio.sleep(30)
        raise AssertionError("the read back was not ended")

    async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
        request = expected_request(plan)
        (instance,) = context.instances("sonarr")
        with contextlib.suppress(WriteRefused):
            await context.writer(instance).send(request.rule, body=request.body)
        await context.client(instance).send("series", path={"id": SERIES_ID})
        return ApplyResult(Outcome.UNKNOWN)

    action = replace(SET_MONITORED, apply=apply, unknown_statuses=frozenset({409}))
    rig = Rig(tmp_path, monkeypatch, action=action)
    rig.sonarr.faults[SEND] = answer(409)
    rig.sonarr.faults[READ_BACK] = hangs
    result = await sent(rig)
    assert UNKNOWN in said(result)


@pytest.mark.parametrize("status", [401, 403, 405, 302, 500, "409"])
def test_which_statuses_may_say_nothing(status: Any) -> None:
    with pytest.raises(ActionSpecError):
        replace(SET_MONITORED, unknown_statuses=frozenset({status}))


@pytest.mark.parametrize("notes", [{500: "Note."}, {409: ""}, {"409": "Note."}])
def test_which_notes_an_action_may_give(notes: Any) -> None:
    with pytest.raises(ActionSpecError):
        replace(SET_MONITORED, refusal_notes=notes)


def test_a_note_may_be_given_for_any_refusal_status() -> None:
    notes = {400: "A.", 403: "B.", 499: "C."}
    assert replace(SET_MONITORED, refusal_notes=notes).refusal_notes == notes


def saving_more(outcome: Outcome) -> ActionSpec:
    """The Sonarr action whose apply says that the app changed something else in the same save."""

    async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
        request = expected_request(plan)
        (instance,) = context.instances("sonarr")
        with contextlib.suppress(WriteUnknown):
            await context.writer(instance).send(request.rule, body=request.body)
        wrong = (Change("monitored", False, True),) if outcome is Outcome.DRIFT else ()
        return ApplyResult(outcome, wrong, also=(Change("tags", (), ("kids",)),))

    return replace(SET_MONITORED, apply=apply)


@pytest.mark.parametrize("outcome", [Outcome.APPLIED, Outcome.DRIFT])
async def test_what_else_the_app_changed_is_told_also_on_a_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: Outcome
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=saving_more(outcome))
    async with rig.running() as client:
        code = code_of(await client.call(dict(ARGUMENTS)))
        sent_again = {**ARGUMENTS, "confirm_token": code}
        first = await client.call(sent_again)
        again = await client.call(sent_again)
    assert "Sonarr also changed: tags is <<untrusted:sonarr.value>>kids<</>>." in said(first)
    if outcome is Outcome.APPLIED:
        for result in (first, again):
            [change] = result["structuredContent"]["also_changed"]
            assert change["field"] == "tags"
            assert "kids" in change["new"][0]


async def test_what_else_changed_is_claimed_by_nobody_where_the_answer_was_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=saving_more(Outcome.UNKNOWN))
    lost(rig, done=False)
    result = await sent(rig)
    assert "also changed" not in said(result)
    assert "Read back from Sonarr: tags is <<untrusted:sonarr.value>>kids<</>>." in said(result)


def test_the_apps_name_as_a_person_writes_it() -> None:
    assert SET_MONITORED.app == "Sonarr"
    assert replace(SET_MONITORED, service="qbittorrent").app == "qBittorrent"


# --- what an answer states as read ---------------------------------------------------------------


def two_changes(observed: tuple[Change, ...]) -> ActionSpec:
    """The Sonarr action with a second planned change, whose read back says ``observed``."""

    async def plan(context: PlanContext, arguments: Mapping[str, Any]) -> Plan:
        found = await SET_MONITORED.plan(context, arguments)
        return replace(found, changes=(*found.changes, Change("tags", (), ("kids",))))

    async def apply(context: ApplyContext, planned: Plan) -> ApplyResult:
        one = replace(planned, changes=planned.changes[:1])
        result = await SET_MONITORED.apply(context, one)
        return replace(result, observed=observed)

    def expected(planned: Plan) -> ExpectedRequest:
        return expected_request(replace(planned, changes=planned.changes[:1]))

    return replace(SET_MONITORED, plan=plan, apply=apply, expected=expected)


@pytest.mark.parametrize(
    "observed",
    [
        (),
        (Change("monitored", False, False),),
        # Read, and not as planned in full: the app added a tag of its own.
        (Change("monitored", False, False), Change("tags", ("kids",), ("kids", "auto"))),
    ],
)
async def test_only_what_was_read_is_stated_as_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observed: tuple[Change, ...]
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=two_changes(observed))
    async with rig.running() as client:
        code = code_of(await client.call(dict(ARGUMENTS)))
        sent_again = {**ARGUMENTS, "confirm_token": code}
        first = await client.call(sent_again)
        again = await client.call(sent_again)
    read = [line for line in said(first).splitlines() if line.startswith("Read back")]
    if observed:
        assert len(read) == len(observed)
        assert "monitored is no." in read[0]
    else:
        assert read == ["Read back from Sonarr after the change: it was found as asked."]
    for result in (first, again):
        message = result["structuredContent"]["message"]
        assert "Asked for" in message
        assert "changed from" not in message


async def test_a_change_read_in_full_is_still_stated_as_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with rig.running() as client:
        code = code_of(await client.call(dict(ARGUMENTS)))
        sent_again = {**ARGUMENTS, "confirm_token": code}
        first = await client.call(sent_again)
        again = await client.call(sent_again)
    assert "Read back from Sonarr after the change: monitored is no." in said(first)
    for result in (first, again):
        assert "monitored changed from yes to no." in result["structuredContent"]["message"]
        assert "read_narrower" not in result["structuredContent"]


async def test_what_else_changed_may_be_a_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
        result = await SET_MONITORED.apply(context, plan)
        also = (Change("profile", 1, 4), Change("seasons", (), (2, 3)))
        return replace(result, also=also)

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, apply=apply))
    result = await sent(rig)
    assert "Sonarr also changed: profile is <<untrusted:sonarr.value>>4<</>>." in said(result)
    assert "seasons is <<untrusted:sonarr.value>>2<</>>, " in said(result)
    assert ">>3<</>>" in said(result)
    assert ended(rig) == "applied"
