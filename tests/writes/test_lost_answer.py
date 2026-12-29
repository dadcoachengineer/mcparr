"""A send whose answer was lost: nothing is sent again, the action reads back once, and the
outcome stays unknown unless the read back proves that this change did it."""

from __future__ import annotations

import contextlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.writes.actions.sonarr import SET_MONITORED, expected_request
from mcparr.writes.spec import ActionSpec, ApplyContext, ApplyResult, Change, Outcome, Plan
from mcparr.writes.wclient import WriteRefused, WriteUnknown
from writes.preview_rig import ARGUMENTS, Rig, code_of, said
from writes.test_action_sonarr import PUT, SERIES_PATH, answer, cut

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
