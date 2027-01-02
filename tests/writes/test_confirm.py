"""A call with a preview's code, against a hand-built Sonarr that answers as v4 does: the change
is sent once, recorded and answered. Each test builds a fresh server over its own data folder."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import threading
import time
import types
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr import service as service_module
from mcparr.db import DatabaseError
from mcparr.health import Severity
from mcparr.outbound.client import ServiceError
from mcparr.reasons import APP_ERROR, REFUSED, STOPPED
from mcparr.safety.fence import same_marks
from mcparr.safety.redact import holding
from mcparr.tokens import revoke_token, set_token_tier
from mcparr.writes import confirm as confirm_module
from mcparr.writes import journal as journal_module
from mcparr.writes import preview as preview_module
from mcparr.writes.actions import arr_search, sonarr
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import Tier
from mcparr.writes.confirm import LEFT_OUT, PENDING
from mcparr.writes.journal import (
    HEALTH_UNKNOWN,
    HELD_REMOVED,
    WITHHELD,
    Code,
    Journal,
    Refused,
)
from mcparr.writes.limits import Limit, Refusal
from mcparr.writes.preview import MAY_HAVE_SENT_BEFORE, Previews, Reply
from mcparr.writes.spec import ApplyResult, Change, ExpectedRequest, Outcome, Plan
from mcparr.writes.token import MAX_ANSWER_BYTES, Replay
from mcparr.writes.wclient import WriteClient
from writes.confirm_rig import (
    SEND,
    Held,
    at_read,
    confirmed,
    ends,
    events,
    previewed,
    running,
    stored,
)
from writes.preview_rig import (
    ARGUMENTS,
    INSTANCE,
    NAME,
    ORIGIN,
    OTHER_KEY,
    RADARR,
    SONARR,
    SWITCHES,
    Client,
    Rig,
    code_of,
    document,
    said,
)
from writes.test_action_sonarr import PUT, READ_BACK, READS, SERIES_ID, SERIES_PATH, answer, cut
from writes.test_preview import (
    ROUND_TRIP,
    disk_on_the_loop,
    plain_series,
    planning,
    round_trip,
)
from writes.test_tier_http import ask, message

pytestmark = pytest.mark.anyio

AGAIN = ("try again", "Try again", "retry")
NO_PAUSE = {**SWITCHES, "limits": {"cooldown_minutes": "off"}}
OFF = {**NO_PAUSE, "enabled": False}
PERSON = {**SWITCHES, "confirmers": {NAME: "person"}}
TITLE = "<<untrusted:sonarr.title>>The Made-Up Lighthouse (2019)<</>>"
TARGET_SHOWN = {
    "title": TITLE,
    "path_ending": "<<untrusted:sonarr.path>>The Made-Up Lighthouse<</>>",
}
CHANGED_SHOWN = [{"field": "monitored", "old": True, "new": False}]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def health(rig: Rig) -> set[str]:
    return {item.key for item in rig.health.messages()}


def activity(rig: Rig) -> list[tuple[str, str | None]]:
    return [(e.outcome, e.reason) for e in rig.db.recent_activity() if e.tool == NAME]


# --- the change -----------------------------------------------------------------------------------


@pytest.mark.parametrize("era", ["handshake", "modern"])
async def test_a_confirmed_change_is_sent_once_and_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, era: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        call = c.call if era == "handshake" else c.modern
        code = code_of(await call())
        result = await call(confirmed(code))
    assert result["isError"] is False
    assert said(result) == (
        "The change was made.\n"
        "Monitor or unmonitor a series (sonarr_set_monitored) on instance sonarr-main.\n"
        "Target: <<untrusted:sonarr.title>>The Made-Up Lighthouse (2019)<</>>, path ending "
        "<<untrusted:sonarr.path>>The Made-Up Lighthouse<</>>.\n"
        "Change: monitored from yes to no.\n"
        "Sonarr's automatic release checks will then skip this series; downloads already "
        "started continue.\n"
        "Read back from Sonarr after the change: monitored is no."
    )
    assert result["structuredContent"] == {
        "status": "applied",
        "tool": NAME,
        "instance": INSTANCE,
        "replayed": False,
        "already_applied": False,
        "message": f"The change was made. {TITLE}: monitored changed from yes to no.",
        "target": TARGET_SHOWN,
        "changes": CHANGED_SHOWN,
    }
    # The preview's reads, the confirmation's own, the one request and the read back.
    assert rig.sonarr.log == [*READS, *READS, PUT, READ_BACK]
    assert json.loads(rig.sonarr.bodies[0]) == {"seriesIds": [7], "monitored": False}
    assert rig.sonarr.series["monitored"] is False
    sending, settled = rig.rows()
    assert (sending["event"], sending["confirmed_by"], sending["plan"]) == (
        "sending",
        "model-token",
        "monitored: yes to no",
    )
    assert sending["target"] == "The Made-Up Lighthouse (2019)"
    assert (settled["event"], settled["outcome"], settled["status"]) == ("settled", "applied", 202)
    assert settled["attempt"] == sending["attempt"]
    assert activity(rig)[0] == ("ok", None)
    assert code not in rig.db.recent_activity()[0].arguments


async def test_the_row_is_in_the_journal_before_the_request_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    seen: list[tuple[object, object]] = []

    async def fault(request: httpx.Request) -> httpx.Response:
        # A new connection: only what is committed is seen.
        seen.extend(events(rig))
        return stored(rig, request)

    rig.sonarr.faults[SEND] = fault
    async with running(rig) as c:
        await c.call(confirmed(await previewed(c)))
    assert seen == [("sending", None)]


@pytest.mark.parametrize("how", ["refused", "failed", "head"])
async def test_nothing_is_sent_where_the_row_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        if how == "head":

            def unwritable(*args: Any, **kwargs: Any) -> Any:
                raise OSError("fake: no space")

            monkeypatch.setattr("mcparr.writes.journal._write_head", unwritable)
        else:

            def failing(*args: Any, **kwargs: Any) -> Any:
                if how == "refused":
                    raise Refused(Code.UNWRITABLE, "not sent: MCParr cannot write its journal")
                raise RuntimeError("fake-secret-value")

            monkeypatch.setattr(rig.service.journal, "append_sending", failing)
        result = await c.call(confirmed(code))
        again = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert result["isError"] is True
    assert said(result).endswith(" Nothing was sent.")
    assert "fake-secret-value" not in said(result)
    assert "Nothing was sent." in said(again)
    assert said(again).startswith(
        f"{NAME}: This is the answer kept from the first call with this code."
    )


async def test_a_row_stored_before_a_failure_is_ended_as_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    append = rig.service.journal.append_sending

    def stored_then_failing(*args: Any, **kwargs: Any) -> Any:
        append(*args, **kwargs)
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.service.journal, "append_sending", stored_then_failing)
    async with running(rig) as c:
        await c.call(confirmed(await previewed(c)))
    assert rig.sonarr.writes == []
    assert events(rig) == [("sending", None), ("settled", "failed")]


@pytest.mark.parametrize("stored", [True, False])
async def test_a_failed_append_whose_row_cannot_be_read_is_ended_as_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    append = rig.service.journal.append_sending

    def failing(*args: Any, **kwargs: Any) -> Any:
        if stored:
            append(*args, **kwargs)
        raise RuntimeError("boom")

    def unread(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("fake: disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(rig.service.journal, "append_sending", failing)
        patch.setattr(rig.service.journal, "rows", unread)
        async with running(rig) as c:
            await c.call(confirmed(await previewed(c)))
    assert rig.sonarr.writes == []
    # Where no row was stored there is nothing to end, and nothing waits or is told of.
    assert events(rig) == ([("sending", None), ("settled", "failed")] if stored else [])
    assert harness.settler.pending == 0
    assert "writes:pending" not in health(rig)


@pytest.mark.parametrize("fault", ["cut", "timeout", "server error"])
async def test_an_apply_that_swallows_the_sends_error_does_not_make_it_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def swallowing(context: Any, plan: Plan) -> ApplyResult:
        with contextlib.suppress(Exception):
            await SET_MONITORED.apply(context, plan)
        return ApplyResult(Outcome.APPLIED)

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, apply=swallowing))
    answering(rig, fault)
    async with running(rig) as c:
        code = await previewed(c)
        result = await c.call(confirmed(code))
    assert events(rig) == [("sending", None), ("settled", "unknown")]
    assert "MCParr cannot tell whether Sonarr made the change" in said(result)
    assert "The change was made." not in said(result)
    assert HEALTH_UNKNOWN in health(rig)


# --- at most once ---------------------------------------------------------------------------------


async def test_calls_at_the_same_moment_send_once_and_get_the_same_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    held = Held(rig)
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        code = await previewed(c)

        async def confirm() -> None:
            results.append(await c.modern(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await held.arrived.wait()
            # While the first is under way: these wait for its turn to end.
            for _ in range(5):
                group.start_soon(confirm)
            await anyio.wait_all_tasks_blocked()
            assert results == []
            held.release()
    assert rig.sonarr.writes == [PUT]
    assert len(results) == 6
    assert rig.service.harness is not None
    assert not rig.service.harness.confirms._locks
    first, *others = sorted(results, key=lambda r: said(r).startswith("This is the answer"))
    assert first["structuredContent"]["already_applied"] is False
    for other in others:
        assert other["structuredContent"] == {
            "status": "applied",
            "replayed": True,
            "already_applied": True,
            "message": (
                "This is the answer kept from the first call with this code. "
                f"{first['structuredContent']['message']}"
            ),
            "target": TARGET_SHOWN,
            "changes": CHANGED_SHOWN,
        }
        assert (
            said(other)
            == f"This is the answer kept from the first call with this code.\n{said(first)}"
        )
    assert events(rig) == [("sending", None), ("settled", "applied")]


async def test_two_previews_of_one_target_confirmed_together_send_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No pause for a target, so that the plan read again is what says no.
    rig = Rig(tmp_path, monkeypatch, config=document(NO_PAUSE))
    held = Held(rig)
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        codes = [await previewed(c), await previewed(c)]

        async def confirm(code: str) -> None:
            results.append(await c.modern(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm, codes[0])
            await held.arrived.wait()
            group.start_soon(confirm, codes[1])
            await anyio.wait_all_tasks_blocked()
            held.release()
    assert rig.sonarr.writes == [PUT]
    # The second reads the plan only after the first is done, and finds the change made.
    [late] = [r for r in results if r["isError"]]
    assert rig.service.harness is not None
    assert not rig.service.harness.confirms._locks
    assert "The target changed since the preview" in said(late)
    assert said(late).endswith("Nothing was sent.")


async def test_a_call_cut_off_while_it_sends_still_records_and_a_repeat_gets_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the deadline of a call, a stop and a client that gives up do: cancel the call."""
    rig = Rig(tmp_path, monkeypatch)
    held = Held(rig)

    async def slow_read(_: httpx.Request) -> httpx.Response:
        # A read back that waits, as one over a network does: a cancel would reach it here.
        await anyio.lowlevel.checkpoint()
        return httpx.Response(200, content=json.dumps(rig.sonarr.series).encode())

    rig.sonarr.faults[("GET", SERIES_PATH, 3)] = slow_read
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        code = await previewed(c)

        async def confirm() -> None:
            results.append(await c.modern(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await held.arrived.wait()
            [scope] = rig.service._in_flight
            scope.cancel()
            await anyio.wait_all_tasks_blocked()
            group.start_soon(confirm)
            await anyio.wait_all_tasks_blocked()
            held.release()
    assert rig.sonarr.writes == [PUT]
    assert rig.sonarr.log[-1] == READ_BACK
    assert events(rig) == [("sending", None), ("settled", "applied")]
    assert ["The change was made." in said(r) for r in results] == [True, True]


async def test_a_code_means_nothing_to_another_process_or_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        await c.call(confirmed(code))
    later = Rig(tmp_path, monkeypatch, lease=False)
    later.values = rig.values
    async with running(later) as c:
        result = await c.call(confirmed(code))
    assert later.sonarr.log == []
    assert result["isError"] is True
    assert MAY_HAVE_SENT_BEFORE in said(result)
    assert "Nothing was sent" not in said(result)


async def test_a_restored_database_brings_no_second_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path / "data", monkeypatch)
    backup = tmp_path / "backup.db"

    def copy(source: Path, target: Path) -> None:
        with sqlite3.connect(source) as a, sqlite3.connect(target) as b:
            a.backup(b)

    async with running(rig) as c:
        code = await previewed(c)
        copy(rig.data_dir / "mcparr.db", backup)
        await c.call(confirmed(code))
        copy(backup, rig.data_dir / "mcparr.db")
        result = await c.call(confirmed(code))
    assert rig.sonarr.writes == [PUT]
    assert "This is the answer kept from the first call with this code." in said(result)


# --- the plan read again --------------------------------------------------------------------------


@pytest.mark.parametrize("what", ["monitored", "title", "started"])
async def test_a_target_that_changed_since_the_preview_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        if what == "monitored":
            rig.sonarr.series["monitored"] = False
        elif what == "title":
            rig.sonarr.series["title"] = "Another Name"
        else:
            rig.sonarr.status["startTime"] = "2031-01-01T00:00:00Z"
        result = await c.call(confirmed(code))
        again = await c.call(confirmed(code))
        [preview_id] = rig.previews.kept
    assert rig.sonarr.writes == []
    assert said(result) == (
        f"{NAME}: The target changed since the preview; preview again. Nothing was sent."
    )
    assert "Nothing was sent." in said(again)
    [row] = rig.rows()
    # Under the preview's own id, as a send of it would be.
    assert row["attempt"] == preview_id
    assert (row["event"], row["detail"], row["confirmed_by"]) == (
        "refused",
        "after_token",
        "model-token",
    )


@pytest.mark.parametrize("fault", [answer(500), cut(httpx.ReadTimeout)])
async def test_a_plan_that_cannot_be_read_again_uses_the_code_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Any
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    rig.sonarr.faults[("GET", SERIES_PATH, 2)] = fault
    async with running(rig) as c:
        code = await previewed(c)
        result = await c.call(confirmed(code))
        again = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert said(result).endswith("Nothing was sent.")
    assert said(again).startswith(
        f"{NAME}: This is the answer kept from the first call with this code."
    )
    assert [(r["event"], r["detail"]) for r in rig.rows()] == [("refused", "after_token")]


# --- the last look --------------------------------------------------------------------------------


def lower(rig: Rig) -> None:
    set_token_tier(rig.data_dir, "local", Tier.READ)


def raise_level(rig: Rig) -> None:
    set_token_tier(rig.data_dir, "local", Tier.DESTRUCTIVE)


def revoke(rig: Rig) -> None:
    revoke_token(rig.data_dir, "local")


def switch_off(rig: Rig) -> None:
    rig.reload(document({**SWITCHES, "enabled": False}))


def reload_same(rig: Rig) -> None:
    rig.reload(document({**SWITCHES, "limits": {"preview_minutes": 6}}))


def stop(rig: Rig) -> None:
    rig.service._stopping = True


def lose_lease(rig: Rig) -> None:
    assert rig.service.harness is not None
    rig.service.harness.lease.release()


def reload_other(rig: Rig) -> None:
    """A reload that changes nothing of the settings of changes."""
    spare = {**SONARR, "name": "sonarr-spare", "enabled": False}
    rig.reload(document(SWITCHES, [SONARR, RADARR, spare]))


def unrecorded(rig: Rig) -> None:
    assert rig.service.change_log is not None
    rig.service.change_log.holds = lambda settings: False  # type: ignore[method-assign]


async def confirm_and_wait(rig: Rig, c: Client, code: str) -> dict[str, Any]:
    """The confirmation, once it is over. A revoked token closes its own response, which then has
    no result."""
    result: dict[str, Any] = {}
    with contextlib.suppress(json.JSONDecodeError):
        result = await c.call(confirmed(code))
    with anyio.fail_after(10):
        while rig.service.calls_in_flight():
            await anyio.sleep(0.01)
    return result


CHANGES = {
    "a lowered level": (lower, "this caller may no longer make this change"),
    "a raised level": (raise_level, "this caller's level changed, so preview again"),
    "a revoked token": (revoke, "this caller may no longer make this change"),
    "a switch off": (switch_off, "MCParr's settings changed"),
    "any reload": (reload_same, "MCParr's settings changed"),
    "a reload of something else": (reload_other, "MCParr's settings changed"),
    "settings not recorded": (unrecorded, "MCParr's settings changed"),
    "a stop": (stop, "MCParr is stopping"),
    "a lease given up": (lose_lease, "this server no longer holds the write lease"),
}


@pytest.mark.parametrize("change", CHANGES)
async def test_what_changed_a_moment_before_the_send_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The change happens after the gate, while the plan is read again: the row is written, and
    the look before the first byte refuses."""
    then, why = CHANGES[change]
    rig = Rig(tmp_path, monkeypatch)
    at_read(rig, 2, lambda: then(rig))
    async with running(rig) as c:
        result = await confirm_and_wait(rig, c, await previewed(c))
    assert rig.sonarr.writes == []
    if change != "a revoked token":
        assert result["isError"] is True
    if change == "a lease given up":
        # The row cannot be written without the lease.
        assert "does not hold the write lease" in said(result)
        assert events(rig) == []
        return
    if change != "a revoked token":
        assert said(result).startswith(f"{NAME}: Nothing was sent: {why}.")
    assert events(rig) == [("sending", None), ("settled", "failed")]
    assert ends(rig) == [("failed", f"not sent: {why}")]


@pytest.mark.parametrize("change", CHANGES)
async def test_what_changed_after_the_row_was_written_stops_the_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    then, why = CHANGES[change]
    apply = SET_MONITORED.apply

    async def later(context: Any, plan: Plan) -> ApplyResult:
        then(rig)
        return await apply(context, plan)

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, apply=later))
    async with running(rig) as c:
        result = await confirm_and_wait(rig, c, await previewed(c))
    assert rig.sonarr.writes == []
    if change != "a revoked token":
        assert said(result).startswith(f"{NAME}: Nothing was sent: {why}.")
    assert ends(rig) == [("failed", f"not sent: {why}")]
    if change == "a stop":
        assert activity(rig)[0] == ("error", STOPPED)


async def test_a_lease_another_server_took_stops_the_send_and_is_recorded_as_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    looks: list[str] = []
    end = Journal._end

    def ending(self: Journal, *args: Any, **kwargs: Any) -> Any:
        looks.append(threading.current_thread().name)
        return end(self, *args, **kwargs)

    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(harness.lease, "still_held", lambda epoch, **_: False)
        monkeypatch.setattr(Journal, "_end", ending)
        loop = threading.current_thread().name
        result = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert said(result).startswith(
        f"{NAME}: Nothing was sent: this server no longer holds the write lease."
    )
    reason = "not sent: this server no longer holds the write lease"
    assert ends(rig) == [("failed", reason)]
    assert events(rig) == [("sending", None), ("settled", "failed")]
    # The look on the loop writes nothing, and nothing says that a change was sent.
    assert looks
    assert loop not in looks
    assert "writes:unknown" not in health(rig)
    assert harness.settler.pending == 0


async def test_a_lease_that_cannot_be_read_stops_the_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)

    def unread(*args: Any, **kwargs: Any) -> Any:
        raise Refused(Code.UNREAD, "not sent: the write lease could not be read")

    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(rig.service.journal, "fence", unread)
        result = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert said(result).startswith(
        f"{NAME}: Nothing was sent: the journal was busy, so preview again."
    )
    assert ends(rig) == [("failed", "not sent: the journal was busy, so preview again")]


async def test_a_confirmer_set_to_a_person_meanwhile_refuses_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        rig.reload(document(PERSON))
        result = await c.call(confirmed(code))
        rig.reload(document())
        again = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert "now ask a person to confirm this change" in said(result)
    assert said(result).endswith("Nothing was sent.")
    assert "This is the answer kept from the first call with this code." in said(again)
    assert len(rig.sonarr.log) == 2


async def test_a_preview_time_shortened_meanwhile_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    now = [1_900_000_000.0]
    async with running(rig) as c:
        code = await previewed(c)
        [kept] = rig.previews.kept.values()
        rig.reload(document({**SWITCHES, "limits": {"preview_minutes": 1}}))
        now[0] = kept.issued + 61
        monkeypatch.setattr(time, "time", lambda: now[0])
        result = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert said(result) == f"{NAME}: This preview ended; preview again. Nothing was sent."


# --- what the send comes to -----------------------------------------------------------------------


def applied_then(rig: Rig, error: type[httpx.RequestError]) -> Any:
    async def fault(request: httpx.Request) -> httpx.Response:
        stored(rig, request)
        raise error("fake: dropped", request=request)

    return fault


def answering(rig: Rig, how: str) -> None:
    faults = rig.sonarr.faults
    match how:
        case "refused":
            faults[SEND] = answer(400)
        case "denied":
            faults[SEND] = answer(401)
        case "server error":
            faults[SEND] = answer(500)
        case "timeout":
            faults[SEND] = applied_then(rig, httpx.ReadTimeout)
        case "cut":
            faults[SEND] = applied_then(rig, httpx.RemoteProtocolError)
        case "unreachable":
            faults[SEND] = cut(httpx.ConnectError)
        case "drift":
            rig.sonarr.stores = False
        case "no read back":
            faults[("GET", SERIES_PATH, 3)] = answer(500)


HOWS = {
    "refused": ("failed", "Sonarr refused the change (HTTP 400). It was sent once", APP_ERROR),
    "denied": ("failed", "Sonarr refused the change (HTTP 401). It was sent once", REFUSED),
    "server error": ("unknown", "MCParr cannot tell whether Sonarr made the change", None),
    "timeout": ("unknown", "MCParr cannot tell whether Sonarr made the change", None),
    "cut": ("unknown", "MCParr cannot tell whether Sonarr made the change", None),
    "unreachable": ("failed", "Nothing was sent: unreachable.", None),
    "drift": ("drift", "reading it back shows something else", APP_ERROR),
    "no read back": ("applied_unverified", "could not read it back, so it is not verified", None),
}


@pytest.mark.parametrize("how", HOWS)
async def test_the_outcome_is_what_the_client_did(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    outcome, words, reason = HOWS[how]
    rig = Rig(tmp_path, monkeypatch)
    answering(rig, how)
    async with running(rig) as c:
        code = await previewed(c)
        result = await c.call(confirmed(code))
        again = await c.call(confirmed(code))
    assert words in said(result)
    assert events(rig) == [("sending", None), ("settled", outcome)]
    assert len(rig.sonarr.writes) <= 1
    assert (HEALTH_UNKNOWN in health(rig)) is (outcome == "unknown")
    for text in (said(result), said(again)):
        assert not any(phrase in text for phrase in AGAIN)
        assert ("Nothing was sent" in text) is (how == "unreachable")
    assert result["isError"] is (outcome != "applied_unverified")
    assert (
        said(again)
        == f"{said(result).replace(f'{NAME}: ', '')}".join(
            [f"{NAME}: This is the answer kept from the first call with this code.\n", ""]
        )
        or said(again)
        == f"This is the answer kept from the first call with this code.\n{said(result)}"
    )
    if reason is not None:
        assert activity(rig)[1][1] == reason
    if outcome == "drift":
        assert "Read back from Sonarr: monitored is yes, not no." in said(result)
    if outcome == "applied_unverified":
        assert result["structuredContent"]["status"] == "applied_unverified"
        # Accepted is not verified: nothing says that it was applied, or what that means.
        assert again["structuredContent"]["already_applied"] is False
        assert "release checks" not in said(result)
        sentence = said(result).partition("\n")[0]
        asked = f"Asked for {TITLE}: monitored from yes to no."
        assert result["structuredContent"]["message"] == f"{sentence} {asked}"
        for one in (result, again):
            told = one["structuredContent"]["message"]
            assert "not verified" in told
            assert "was made" not in told
            assert "changed" not in told
            assert one["structuredContent"]["changes"] == CHANGED_SHOWN


async def lying(context: Any, plan: Plan) -> ApplyResult:
    return ApplyResult(Outcome.APPLIED)


async def raising(context: Any, plan: Plan) -> ApplyResult:
    await SET_MONITORED.apply(context, plan)
    raise RuntimeError("fake-secret-value")


async def denying(context: Any, plan: Plan) -> ApplyResult:
    await SET_MONITORED.apply(context, plan)
    return ApplyResult(Outcome.FAILED)


async def doubting(context: Any, plan: Plan) -> ApplyResult:
    await SET_MONITORED.apply(context, plan)
    return ApplyResult(Outcome.UNKNOWN)


async def twice(context: Any, plan: Plan) -> ApplyResult:
    await SET_MONITORED.apply(context, plan)
    return await SET_MONITORED.apply(context, plan)


async def other_body(context: Any, plan: Plan) -> ApplyResult:
    (instance,) = context.instances("sonarr")
    await context.writer(instance).send(
        sonarr.SET_SERIES.name, body={"seriesIds": [8], "monitored": False}
    )
    return ApplyResult(Outcome.APPLIED)


async def other_instance(context: Any, plan: Plan) -> ApplyResult:
    await context.writer("sonarr-other").send(
        sonarr.SET_SERIES.name, body={"seriesIds": [7], "monitored": False}
    )
    return ApplyResult(Outcome.APPLIED)


async def silent(context: Any, plan: Plan) -> ApplyResult:
    raise RuntimeError("boom")


@pytest.mark.parametrize(
    ("apply", "outcome", "sends"),
    [
        (lying, "failed", 0),
        (silent, "failed", 0),
        (other_body, "failed", 0),
        (other_instance, "failed", 0),
        (raising, "applied_unverified", 1),
        (denying, "drift", 1),
        (doubting, "unknown", 1),
        (twice, "applied_unverified", 1),
    ],
)
async def test_what_the_action_says_does_not_decide_the_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    apply: Any,
    outcome: str,
    sends: int,
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, apply=apply))
    async with running(rig) as c:
        result = await c.call(confirmed(await previewed(c)))
    assert len(rig.sonarr.writes) == sends
    assert events(rig) == [("sending", None), ("settled", outcome)]
    assert "fake-secret-value" not in said(result) + caplog.text


async def test_the_read_back_is_cut_off_in_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def endless(context: Any, plan: Plan) -> ApplyResult:
        await SET_MONITORED.apply(context, plan)
        # Long, not forever: nothing outside can cut it, so without a deadline it must end.
        await anyio.sleep(5)
        return ApplyResult(Outcome.APPLIED)

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, apply=endless))
    assert rig.service.harness is not None
    rig.service.harness.confirms.apply_seconds = 0.2
    async with running(rig) as c:
        await c.call(confirmed(await previewed(c)))
    assert events(rig) == [("sending", None), ("settled", "applied_unverified")]


# --- a repeat -------------------------------------------------------------------------------------


async def test_a_repeat_is_answered_while_the_action_is_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        first = await c.call(confirmed(code))
        rig.reload(document({**SWITCHES, "enabled": False}))
        off = await c.call(confirmed(code))
        rig.reload(document())
        rig.service._stopping = True
        stopping = await c.call(confirmed(code))
    for result in (off, stopping):
        assert (
            said(result)
            == f"This is the answer kept from the first call with this code.\n{said(first)}"
        )
        assert result["structuredContent"]["already_applied"] is True
    assert rig.sonarr.writes == [PUT]
    assert len(rig.rows()) == 2


async def test_a_repeat_masks_its_structured_answer_by_what_is_held_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    later = "fake-later-key-3333"

    async def titled(context: Any, arguments: Any) -> Plan:
        found = await sonarr.plan(context, arguments)
        return replace(found, target=replace(found.target, title=f"Show {later}"))

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, plan=titled))
    async with running(rig) as c:
        code = await previewed(c)
        first = await c.call(confirmed(code))
        rig.env["OTHER_KEY"] = later
        rig.reload(document())
        again = await c.call(confirmed(code))
    assert later in first["structuredContent"]["target"]["title"]
    assert later in first["structuredContent"]["message"]
    assert again["structuredContent"]["replayed"] is True
    assert again["structuredContent"]["changes"] == CHANGED_SHOWN
    assert "monitored changed from yes to no." in again["structuredContent"]["message"]
    assert later not in json.dumps(again)


def kept(**more: object) -> Replay:
    answer = {
        "outcome": "ok",
        "reason": None,
        "word": "applied",
        "text": f"The change was made.\nTarget: {TITLE}.",
        **more,
    }
    return Replay(json.dumps(answer), sent=True)


@pytest.mark.parametrize(
    "shown",
    [
        None,
        # A value that the text does not hold as it is masked alone.
        {"target": {"title": "another", "path_ending": None}, "changes": []},
    ],
)
async def test_a_repeat_leaves_out_what_its_text_does_not_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: object
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    reply = harness.confirms.replay(kept() if shown is None else kept(shown=shown))
    assert reply.structured == {
        "status": "applied",
        "replayed": True,
        "already_applied": True,
        "message": "This is the answer kept from the first call with this code. "
        "The change was made.",
    }


def test_a_kept_answer_that_is_too_long_keeps_its_text_first() -> None:
    long = "x" * MAX_ANSWER_BYTES
    structured = {"target": {"title": long, "path_ending": None}, "changes": []}
    reply = Reply("ok", None, "The change was made.", structured)
    written = confirm_module._encoded(reply, "applied")
    assert len(written.encode()) <= MAX_ANSWER_BYTES
    assert json.loads(written)["text"] == "The change was made."
    assert "shown" not in json.loads(written)


FENCE_MARK = re.compile(r"<<untrusted:[^<>]*>>|<</>>")
# Titles whose fenced form the masker reads differently the second time: it takes the closing
# mark for part of the value.
SWALLOWING = ["Secret: Invasion", "Password: Swordfish", "token=abc", "Cookie: A Love Story"]
PLAIN = [
    "The Made-Up Lighthouse (2019)",
    "Tokyo Secrets",
    "Password",
    "Law & Order <UK>",
    "Cookie Monsters: The Return",
    "Am\u00e9lie \u2014 2001 [Director's Cut]",
]
TITLES = [
    *PLAIN,
    *SWALLOWING,
    "Secret: Invasion (2023)",
    "Authorization: Bearer fake-bearer-0000",
    "X-Api-Key: fake-api-key-0000",
    "Set-Cookie: session=fake-cookie-0000",
    "Show dXNlcjpmYWtlLXBhc3N3b3JkLTAwMDA=",
    "Basic ZmFrZTpmYWtlLXBhc3N3b3JkLTAwMDA=",
    "https://user:fake-password-0000@192.0.2.1/x?apikey=fake-api-key-0000",
    "Show http://example.com/?token=",
    "secret=<</>>",
    "<<untrusted:sonarr.title>>Secret: X<</>>",
    "password: a<</>>",
    "api_key=",
    f"Show {OTHER_KEY}",
    f"password={OTHER_KEY}",
]


def whole(value: object) -> None:
    """Every string of ``value`` has each fence opened and ended, with nothing in between."""
    if isinstance(value, dict):
        for item in value.values():
            whole(item)
    elif isinstance(value, list):
        for item in value:
            whole(item)
    elif isinstance(value, str):
        marks = FENCE_MARK.findall(value)
        assert len(marks) % 2 == 0, value
        assert all(mark != "<</>>" for mark in marks[::2]), value
        assert all(mark == "<</>>" for mark in marks[1::2]), value
        # No mark that was cut into, outside the whole ones.
        rest = FENCE_MARK.sub("", value)
        assert "<<" not in rest, value
        assert ">>" not in rest, value


def titled_with(title: str) -> Any:
    async def plan(context: Any, arguments: Any) -> Plan:
        found = await sonarr.plan(context, arguments)
        return replace(found, target=replace(found.target, title=title))

    return replace(SET_MONITORED, plan=plan)


async def both_answers(rig: Rig) -> tuple[dict[str, Any], dict[str, Any]]:
    async with running(rig) as c:
        code = await previewed(c)
        first = await c.call(confirmed(code))
        again = await c.call(confirmed(code))
    return first, again


@pytest.mark.parametrize("title", TITLES)
async def test_no_answer_of_a_success_has_a_broken_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=titled_with(title))
    first, again = await both_answers(rig)
    for result in (first, again):
        assert result["isError"] is False
        whole(said(result))
        whole(result["structuredContent"])
        for marks in (
            FENCE_MARK.findall(said(result)),
            FENCE_MARK.findall(result["structuredContent"]["message"]),
        ):
            assert set(marks) <= {
                "<<untrusted:sonarr.title>>",
                "<<untrusted:sonarr.path>>",
                "<</>>",
            }
    assert OTHER_KEY not in json.dumps([first, again])
    kept_whole = again["structuredContent"].get("target") is not None
    if title in PLAIN:
        assert kept_whole
        assert again["structuredContent"]["target"] == first["structuredContent"]["target"]
        assert said(again).endswith(said(first))
    if title in SWALLOWING:
        assert not kept_whole
        assert "changes" not in again["structuredContent"]
        assert said(again) == (
            "This is the answer kept from the first call with this code.\n"
            f"The change was made.\n{LEFT_OUT}"
        )
        assert again["structuredContent"]["message"] == (
            "This is the answer kept from the first call with this code. "
            f"The change was made. {LEFT_OUT}"
        )


@pytest.mark.parametrize(
    "shape",
    ["{}", "Show {}", "Secret: {}", "password={}", "http://192.0.2.1/{}", "Basic {}"],
)
async def test_a_value_held_since_the_first_call_is_in_no_part_of_a_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    later = "fake-later-key-3333"
    rig = Rig(tmp_path, monkeypatch, action=titled_with(shape.format(later)))
    async with running(rig) as c:
        code = await previewed(c)
        await c.call(confirmed(code))
        rig.env["OTHER_KEY"] = later
        rig.reload(document())
        again = await c.call(confirmed(code))
    assert later not in json.dumps(again)
    whole(said(again))
    whole(again["structuredContent"])


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # A label altered, a mark gone, a mark added, an end before its opening.
        ("<<untrusted:a.b>>x<</>>", "<<untrusted:a.[REDACTED]>>x<</>>"),
        ("<<untrusted:a.b>>x<</>>", "<<untrusted:a.b>>[REDACTED]"),
        ("x", "<<untrusted:a.b>>x<</>>"),
        ("<</>>x<<untrusted:a.b>>", "<</>>x<<untrusted:a.b>>"),
        ("<<untrusted:a.b>>x", "<<untrusted:a.b>>x"),
        ("<<untrusted:a.b>><<untrusted:a.b>>", "<<untrusted:a.b>><<untrusted:a.b>>"),
    ],
)
def test_fences_that_differ_or_have_no_end_are_not_the_same(before: str, after: str) -> None:
    assert not same_marks(before, after)


async def test_a_value_whose_fence_breaks_is_left_out_of_a_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    title = "<<untrusted:sonarr.title>>Secret: [REDACTED]<</>>"
    shown = {"target": {"title": title, "path_ending": None}, "changes": []}
    # The text stays whole and holds what the value alone is masked to, which lost its end.
    longer = "<<untrusted:sonarr.title>>Secret: [REDACTED] (2023)<</>>"
    text = f"The change was made.\nTarget: {longer}."
    reply = harness.confirms.replay(kept(text=text, shown=shown))
    assert reply.text.endswith(text)
    assert reply.structured is not None
    assert "target" not in reply.structured
    whole(reply.structured)


async def test_a_broken_text_gives_its_first_line_masked_and_no_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    # A value of the details that also stands in the first line is not shown from there.
    shown = {"target": {"title": "change", "path_ending": None}, "changes": []}
    text = f"The change by {OTHER_KEY} was made.\nTarget: <<untrusted:sonarr.title>>cut off"
    with holding(rig.service.held_now()):  # as a call holds them
        reply = harness.confirms.replay(kept(text=text, shown=shown))
    assert OTHER_KEY not in reply.text
    assert reply.text.endswith(f"was made.\n{LEFT_OUT}")
    assert reply.structured is not None
    assert "target" not in reply.structured
    assert OTHER_KEY not in reply.structured["message"]


async def test_an_answer_cut_inside_a_fence_is_not_shown_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    long = "x " * MAX_ANSWER_BYTES
    reply = Reply("ok", None, f"The change was made.\n<<untrusted:sonarr.title>>{long}<</>>")
    written = confirm_module._encoded(reply, "applied")
    found = harness.confirms.replay(Replay(written, sent=True))
    assert found.text.endswith(f"The change was made.\n{LEFT_OUT}")
    whole(found.text)


@pytest.mark.parametrize("field", ["reason", "text", "shown"])
def test_the_cut_of_a_kept_answer_always_ends(field: str) -> None:
    long = "x" * (2 * MAX_ANSWER_BYTES)
    structured = {"target": long if field == "shown" else "t", "changes": []}
    reply = Reply(
        "ok",
        long if field == "reason" else None,
        long if field == "text" else "",
        structured,
    )
    written = json.loads(confirm_module._encoded(reply, "applied"))
    assert written["outcome"] == "ok"
    if field != "reason":
        assert len(json.dumps(written)) <= MAX_ANSWER_BYTES


@pytest.mark.parametrize(
    ("how", "line"),
    [
        (
            "refused",
            "Sonarr refused the change (HTTP 400). It was sent once and will not be again.",
        ),
        ("unreachable", "Nothing was sent: unreachable."),
        (
            "server error",
            "MCParr cannot tell whether Sonarr made the change: the request may have reached it "
            "(HTTP 500). It will not be sent again. Look in Sonarr before doing anything else.",
        ),
        (
            "drift",
            "The change was sent and Sonarr accepted it, but reading it back shows something "
            "else. It will not be sent again. Look in Sonarr before doing anything else.",
        ),
        (
            "no read back",
            "The change was sent and Sonarr accepted it, but MCParr could not read it back, so it "
            "is not verified. It will not be sent again. Look in Sonarr before doing anything "
            "else.",
        ),
        ("applied", "The change was made."),
    ],
)
async def test_a_repeat_without_its_details_says_no_more_than_the_first_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, line: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=titled_with("Secret: Invasion"))
    answering(rig, how)
    first, again = await both_answers(rig)
    assert line in said(first).partition("\n")[0]
    header = "This is the answer kept from the first call with this code."
    left_out = "The details are left out here: they could not be shown safely."
    prefix = f"{NAME}: " if again["isError"] else ""
    assert said(again) == f"{prefix}{header}\n{line}\n{left_out}"
    assert again["isError"] is (how not in ("no read back", "applied"))
    if again["isError"]:
        assert "structuredContent" not in again
    else:
        structured = again["structuredContent"]
        assert structured["message"] == f"{header} {line} {left_out}"
        assert structured["already_applied"] is (how == "applied")
        assert "target" not in structured
        assert "changes" not in structured
    if how != "applied":
        for text in (said(again), json.dumps(again)):
            assert "was made" not in text
            assert "What was changed" not in text


@pytest.mark.parametrize("title", ["Show 192.0.2.44", "Show user@example.com"])
async def test_a_repeat_keeps_the_details_of_a_title_that_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=titled_with(title))
    first, again = await both_answers(rig)
    assert "[REDACTED" in first["structuredContent"]["target"]["title"]
    assert again["structuredContent"]["target"]["title"].startswith("<<untrusted:sonarr.title>>")
    assert again["structuredContent"]["changes"] == CHANGED_SHOWN
    assert title.split()[1] not in json.dumps([first, again])


@pytest.mark.parametrize(
    ("title", "written", "pending"),
    [
        ("Secret: Invasion", False, True),
        ("Secret: Invasion", True, False),
        # A title that holds the sentence cannot bring it in.
        (f"Secret: x\n{PENDING}\nSecret: Invasion", True, False),
        (PENDING, True, False),
    ],
)
async def test_a_repeat_without_its_details_keeps_what_the_journal_does_not_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str, written: bool, pending: bool
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=titled_with(title))
    harness = rig.service.harness
    assert harness is not None
    if not written:

        async def not_written(*args: Any, **kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(harness.settler, "settle", not_written)
    first, again = await both_answers(rig)
    assert (PENDING in said(first).split("\n")) is pending
    if title == PENDING:  # nothing in it is masked, so the whole answer is kept
        assert said(again).endswith(said(first))
        return
    end = f"\n{PENDING}" if pending else ""
    assert said(again).endswith(f"The change was made.\n{LEFT_OUT}{end}")
    assert again["structuredContent"]["message"].endswith(
        f"{LEFT_OUT} {PENDING}" if pending else LEFT_OUT
    )


@pytest.mark.parametrize(
    ("text", "said_so"),
    [
        (f"a\n{PENDING}", True),
        (f"a <<untrusted:a.b>>x<</>>\n{PENDING}\nb", True),
        (f"a <<untrusted:a.b>>x\n{PENDING}\ny<</>>", False),
        (f"a {PENDING}", False),
    ],
)
def test_only_a_whole_line_outside_a_fence_says_that_the_end_is_not_held(
    text: str, said_so: bool
) -> None:
    assert confirm_module._says_pending(text) is said_so


async def test_a_code_not_yet_used_is_kept_where_the_action_is_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        rig.reload(document({**SWITCHES, "enabled": False}))
        refused = await c.call(confirmed(code))
        rig.reload(document())
        made = await c.call(confirmed(code))
    assert MAY_HAVE_SENT_BEFORE in said(refused)
    assert "Nothing was sent" not in said(refused)
    assert "The change was made." in said(made)


async def test_a_repeat_is_masked_by_what_is_set_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    rig.sonarr.series["title"] = "Ask fake-late-secret-7777"
    async with running(rig) as c:
        code = await previewed(c)
        first = await c.call(confirmed(code))
        rig.env["SONARR_KEY"] = "fake-api-key-0000"
        rig.service.login_locks.sessions.hold("fake-late-secret-7777")
        again = await c.call(confirmed(code))
    assert "fake-late-secret-7777" in said(first)
    assert "fake-late-secret-7777" not in said(again)
    assert "<</>>" in said(again)


# --- the gate, and the limits ---------------------------------------------------------------------


@pytest.mark.parametrize("why", ["not on", "lease", "stopping"])
async def test_the_gate_keeps_the_code_it_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    # Offered whatever is set, so that it is the gate that says no.
    monkeypatch.setattr(
        rig.service, "_offered_actions", lambda request: list(rig.service.actions.actions.values())
    )
    async with running(rig) as c:
        code = await previewed(c)
        if why == "not on":
            rig.reload(document({**SWITCHES, "instances": {}}))
        elif why == "lease":
            harness.lease.release()
        else:
            rig.service._stopping = True
        refused = await c.call(confirmed(code))
        if why == "lease":
            assert harness.lease.acquire()
        rig.service._stopping = False
        rig.reload(document())
        made = await c.call(confirmed(code))
    assert said(refused).endswith("Nothing was sent.")
    assert "The change was made." in said(made)
    assert [r["detail"] for r in rig.rows() if r["event"] == "refused"] == ["gate"]


async def test_a_limit_reached_since_the_preview_uses_the_code_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        codes = [await previewed(c), await previewed(c)]
        await c.call(confirmed(codes[0]))
        rig.sonarr.series["monitored"] = True
        result = await c.call(confirmed(codes[1]))
        again = await c.call(confirmed(codes[1]))
    assert "Refused by a limit: a pause for this target. Nothing was sent." in said(result)
    assert "because a change to it was tried less than a minute ago." in said(result)
    assert "This is the answer kept from the first call with this code." in said(again)
    assert rig.sonarr.writes == [PUT]
    refused = [r for r in rig.rows() if r["event"] == "refused"]
    cooled = "limit; a pause for this target; a change to it was tried less than a minute ago"
    assert [(r["detail"], r["plan"]) for r in refused] == [(cooled, "monitored: yes to no")]


async def test_the_limits_are_asked_again_in_the_transaction_that_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    async with running(rig) as c:
        codes = [await previewed(c), await previewed(c)]
        await c.call(confirmed(codes[0]))
        rig.sonarr.series["monitored"] = True
        monkeypatch.setattr(harness.limits, "confirm", lambda subject: None)
        result = await c.call(confirmed(codes[1]))
    assert "Refused by a limit: a pause for this target. Nothing was sent." in said(result)
    assert rig.sonarr.writes == [PUT]
    assert [r["plan"] for r in rig.rows() if r["event"] == "refused"] == ["monitored: yes to no"]
    assert events(rig)[2:] == [("refused", None)]


async def test_after_each_outcome_the_limits_look_at_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    seen: list[list[tuple[object, object]]] = []
    observe = harness.limits.observe

    def observing() -> None:
        seen.append(events(rig))
        observe()

    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(harness.limits, "observe", observing)
        await c.call(confirmed(code))
    assert seen == [[("sending", None), ("settled", "applied")]]


# --- the record of the end ------------------------------------------------------------------------


async def test_an_end_that_cannot_be_written_waits_and_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    settle = Journal.settle

    def failing(*args: Any, **kwargs: Any) -> Any:
        raise Refused(Code.UNWRITABLE, "not sent: MCParr cannot write its journal")

    harness = rig.service.harness
    assert harness is not None
    async with running(rig) as c:
        monkeypatch.setattr(Journal, "settle", failing)
        result = await c.call(confirmed(await previewed(c)))
        assert "The change was made." in said(result)
        assert said(result).endswith("The journal does not hold the end of this change yet.")
        assert harness.settler.pending == 1
        assert "writes:pending" in health(rig)
        monkeypatch.setattr(Journal, "settle", settle)
    # The end of the server tries once more.
    with anyio.fail_after(10):
        await harness.close()
    assert events(rig) == [("sending", None), ("settled", "applied")]


async def test_the_end_waits_for_a_busy_journal_as_long_as_any_write_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of a change takes the journal's full wait: a lock held a moment does not lose it."""
    rig = Rig(tmp_path, monkeypatch)
    held, let_go = threading.Event(), threading.Event()
    harness = rig.service.harness
    assert harness is not None

    def hold() -> None:
        conn = sqlite3.connect(rig.data_dir / "mcparr.db", isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        held.set()
        let_go.wait(0.7)
        conn.execute("ROLLBACK")
        conn.close()

    holder = threading.Thread(target=hold)

    async def fault(request: httpx.Request) -> httpx.Response:
        holder.start()
        await anyio.to_thread.run_sync(held.wait)
        return stored(rig, request)

    rig.sonarr.faults[SEND] = fault
    async with running(rig) as c:
        result = await c.call(confirmed(await previewed(c)))
    holder.join()
    assert ends(rig) == [("applied", None)]
    assert "does not hold" not in said(result)
    assert harness.settler.pending == 0


async def test_a_close_waits_for_a_change_under_way_and_keeps_its_lease_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    held = Held(rig)
    harness = rig.service.harness
    assert harness is not None
    async with running(rig) as c:
        code = await previewed(c)
        async with anyio.create_task_group() as group:

            async def confirm() -> None:
                await c.call(confirmed(code))

            group.start_soon(confirm)
            await held.arrived.wait()
            assert harness.in_flight == 1
            harness.last_apply_seconds = 0.05
            await harness.close()
            assert harness.lease.held
            held.release()
    assert ends(rig) == [("applied", None)]


async def test_a_close_returns_once_the_change_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    held = Held(rig)
    harness = rig.service.harness
    assert harness is not None
    harness.last_apply_seconds = 20
    async with running(rig) as c:
        code = await previewed(c)
        async with anyio.create_task_group() as group:

            async def confirm() -> None:
                await c.call(confirmed(code))

            async def close() -> None:
                with anyio.fail_after(10):
                    await harness.close()
                assert ends(rig) == [("applied", None)]

            group.start_soon(confirm)
            await held.arrived.wait()
            group.start_soon(close)
            await anyio.wait_all_tasks_blocked()
            held.release()
    assert not harness.lease.held


# --- a stop before the send -----------------------------------------------------------------------


@pytest.mark.parametrize("stopping", [True, False])
async def test_a_call_cut_off_before_the_send_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopping: bool
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    reading = anyio.Event()

    async def fault(_: httpx.Request) -> httpx.Response:
        reading.set()
        await anyio.sleep_forever()
        raise AssertionError("not reached")

    rig.sonarr.faults[("GET", SERIES_PATH, 2)] = fault
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        code = await previewed(c)

        async def confirm() -> None:
            results.append(await c.call(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await reading.wait()
            if stopping:
                rig.service.interrupt_calls()
            else:
                [scope] = rig.service._in_flight
                scope.cancel()
        rig.service._stopping = False
        again = await c.call(confirmed(code))
    cause = "interrupted: MCParr is stopping" if stopping else "timed out"
    assert said(results[0]) == f"{NAME}: {cause}. Nothing was sent."
    assert "nothing was sent" in said(again)
    assert rig.sonarr.writes == []


@pytest.mark.parametrize("stopping", [True, False])
async def test_a_call_cut_off_while_it_waits_for_the_first_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopping: bool
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    held = Held(rig)
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        code = await previewed(c)

        async def confirm() -> None:
            results.append(await c.modern(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await held.arrived.wait()
            first = set(rig.service._in_flight)
            group.start_soon(confirm)
            await anyio.wait_all_tasks_blocked()
            [waiting] = set(rig.service._in_flight) - first
            if stopping:
                rig.service.interrupt_calls()
            else:
                waiting.cancel()
            await anyio.wait_all_tasks_blocked()
            held.release()
    cause = "interrupted: MCParr is stopping" if stopping else "timed out"
    assert said(results[0]) == f"{NAME}: {cause}. {MAY_HAVE_SENT_BEFORE}"
    assert "The change was made." in said(results[1])


# --- what goes wrong ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("where", "words"),
    [
        ("typed", f"internal error. {MAY_HAVE_SENT_BEFORE}"),
        ("limits", "internal error. Nothing was sent."),
        ("answer", "internal error. The change may have been made. Ask again"),
    ],
)
async def test_an_error_says_no_more_than_is_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, words: str
) -> None:
    def failing(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("fake-secret-value")

    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    async with running(rig) as c:
        code = await previewed(c)
        if where == "typed":
            monkeypatch.setattr(Previews, "typed", failing)
        elif where == "limits":
            monkeypatch.setattr(harness.limits, "confirm", failing)
        else:
            monkeypatch.setattr(harness.confirms, "_said", failing)
        result = await c.call(confirmed(code))
    assert "fake-secret-value" not in said(result)
    expected = words.replace("internal error. The change", "The change")
    assert said(result).startswith(f"{NAME}: {expected}"), said(result)


@pytest.mark.parametrize("why", ["a read token", "another tier"])
async def test_a_code_is_for_one_caller_at_one_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        if why == "a read token":
            result = await c.call(confirmed(code), who="read")
            assert said(result).endswith("is offered")
        else:
            result = await c.call(confirmed(code), who="second")
            assert MAY_HAVE_SENT_BEFORE in said(result)
    assert rig.sonarr.writes == []


async def test_another_call_with_the_code_is_not_the_previewed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        result = await c.call(confirmed(code, {**ARGUMENTS, "monitored": True}))
    assert "This preview is no longer valid." in said(result)
    assert rig.sonarr.writes == []


async def test_a_confirmation_reads_no_disk_on_the_event_loop_before_its_last_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    why_not = harness.confirms._why_not
    looks: list[int] = []
    async with running(rig) as c:
        code = await previewed(c)
        with disk_on_the_loop(monkeypatch, "writes/confirm.py") as found:

            def looking(change: Any) -> str | None:
                before = len(found)
                answer = why_not(change)
                looks.append(len(found) - before)
                del found[before:]
                return answer

            monkeypatch.setattr(harness.confirms, "_why_not", looking)
            assert (await c.call(confirmed(code)))["isError"] is False
            await c.call(confirmed(code))
    assert found == []
    assert looks
    assert looks[0] > 0


# --- what changed between the preview and the code, and what cannot be built ----------------------


@pytest.mark.parametrize("why", ["instance", "credential"])
async def test_a_code_needs_the_instance_it_was_previewed_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        if why == "instance":
            result = await c.call(confirmed(code, {**ARGUMENTS, "instance": "sonarr-none"}))
        else:
            rig.db.remove_bindings("env:SONARR_KEY")
            result = await c.call(confirmed(code))
            rig.db.confirm_binding("env:SONARR_KEY", ORIGIN)
        made = await c.call(confirmed(code))
    assert MAY_HAVE_SENT_BEFORE in said(result)
    assert "Nothing was sent" not in said(result)
    assert "The change was made." in said(made)


async def test_what_changed_while_the_target_was_waited_for_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second call waits for the first, which changes nothing: it is refused before a row of
    its own is written."""
    rig = Rig(tmp_path, monkeypatch, config=document(NO_PAUSE))
    arrived, go = anyio.Event(), anyio.Event()

    async def refusing(_: httpx.Request) -> httpx.Response:
        arrived.set()
        await go.wait()
        return httpx.Response(400, json={})

    rig.sonarr.faults[SEND] = refusing
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        codes = [await previewed(c), await previewed(c)]

        async def confirm(code: str) -> None:
            results.append(await c.modern(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm, codes[0])
            await arrived.wait()
            group.start_soon(confirm, codes[1])
            await anyio.wait_all_tasks_blocked()
            rig.reload(document({**NO_PAUSE, "limits": {"cooldown_minutes": 1}}))
            go.set()
    assert rig.sonarr.writes == [PUT]
    [late] = [r for r in results if "settings changed" in said(r)]
    assert said(late).endswith("Nothing was sent.")
    assert [r["event"] for r in rig.rows() if r["event"] != "settled"] == ["sending", "refused"]


async def test_the_guard_looks_again_at_the_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        rig.service.login_locks.sessions.hold("900001")
        result = await c.call(confirmed(code))
        again = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert said(result) == refusal("the argument tvdb_id")
    assert "This is the answer kept from the first call with this code." in said(again)


def refusal(where: str) -> str:
    return (
        f"{NAME}: Not allowed in {where}. The text there may contain a user name, password or "
        "key that MCParr stores, or characters or a size it does not accept. The owner's allowed "
        "lists may not be the cause. Nothing was sent."
    )


async def test_the_guard_looks_again_at_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = "900002"
    confirming: list[bool] = []

    def expected(plan: Plan) -> ExpectedRequest:
        if not confirming:
            return sonarr.expected_request(plan)
        body = {"seriesIds": [int(held)], "monitored": False}
        return ExpectedRequest(rule=sonarr.SET_SERIES.name, body=body)

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, expected=expected))
    async with running(rig) as c:
        code = await previewed(c)
        confirming.append(True)
        rig.service.login_locks.sessions.hold(held)
        result = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert said(result) == refusal("the request body")


@pytest.mark.parametrize("why", ["no expected", "no client"])
async def test_a_request_that_cannot_be_built_uses_the_code_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    built: list[int] = []

    def expected(plan: Plan) -> ExpectedRequest:
        built.append(1)
        if why == "no expected" and len(built) > 1:
            raise ValueError("fake-secret-value")
        return sonarr.expected_request(plan)

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, expected=expected))
    if why == "no client":

        def failing(*args: Any, **kwargs: Any) -> Any:
            raise ValueError("fake-secret-value")

        monkeypatch.setattr(confirm_module, "WriteClient", failing)
    async with running(rig) as c:
        result = await c.call(confirmed(await previewed(c)))
    assert rig.sonarr.writes == []
    assert "cannot be sent safely" in said(result)
    assert "fake-secret-value" not in said(result)
    assert [(r["event"], r["detail"]) for r in rig.rows()] == [("refused", "after_token")]


async def test_a_record_and_a_look_that_fail_after_the_send_do_not_lose_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("fake-secret-value")

    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(harness.settler, "settle", failing)
        monkeypatch.setattr(harness.limits, "observe", failing)
        result = await c.call(confirmed(code))
    assert "The change was made." in said(result)
    assert said(result).endswith("The journal does not hold the end of this change yet.")


async def test_a_limit_the_owner_must_hear_of_raises_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(harness.limits, "confirm", lambda subject: Refusal(Limit.UNREADABLE))
        await c.call(confirmed(code))
    assert "writes:limits" in health(rig)
    assert rig.sonarr.writes == []


def test_a_long_answer_is_cut_to_what_is_kept() -> None:
    text = '"' * 40_000
    written = confirm_module._encoded(Reply("ok", None, text), "applied")
    assert len(written.encode()) <= MAX_ANSWER_BYTES
    found = json.loads(written)
    assert found["text"].endswith("(cut)")


@pytest.mark.parametrize(
    ("value", "said_as"),
    [(None, "(nothing)"), (True, "yes"), ([1, False], "1, no"), ([], "(nothing)"), (3, "3")],
)
def test_a_value_read_back_is_said_in_words(value: object, said_as: str) -> None:
    assert confirm_module._shown(value) == said_as


async def test_an_instance_that_is_switched_off_is_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spare = {**SONARR, "name": "sonarr-spare", "enabled": False}
    rig = Rig(tmp_path, monkeypatch, config=document(SWITCHES, [SONARR, RADARR, spare]))
    async with running(rig) as c:
        result = await c.call(confirmed(await previewed(c)))
    assert "The change was made." in said(result)


@pytest.mark.parametrize("offered", [True, False])
async def test_an_instance_nobody_has_is_recorded_only_for_an_offered_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offered: bool
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        if not offered:
            rig.reload(document({**SWITCHES, "enabled": False}))
        result = await c.call(confirmed(code, {**ARGUMENTS, "instance": "sonarr-none"}))
    assert MAY_HAVE_SENT_BEFORE in said(result)
    assert [r["detail"] for r in rig.rows()] == (["gate"] if offered else [])


async def test_a_call_cut_off_in_its_first_gate_leaves_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    reached, go = threading.Event(), threading.Event()
    real = type(rig.service.runtime).credentials_for
    reads: list[str] = []

    def slow(runtime: Any, name: str, db: Any) -> Any:
        reads.append(name)
        # The first read says what the call confirms, the second is the first gate's.
        if len(reads) == 2:
            reached.set()
            go.wait(10)
        return real(runtime, name, db)

    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        code = await previewed(c)
        with monkeypatch.context() as patch:
            patch.setattr(type(rig.service.runtime), "credentials_for", slow)

            async def confirm() -> None:
                results.append(await c.call(confirmed(code)))

            async with anyio.create_task_group() as group:
                group.start_soon(confirm)
                await anyio.to_thread.run_sync(reached.wait)
                [scope] = rig.service._in_flight
                scope.cancel()
                await anyio.wait_all_tasks_blocked()
                go.set()
        made = await c.call(confirmed(code))
    assert said(results[0]) == f"{NAME}: timed out. Nothing was sent."
    assert "The change was made." in said(made)


async def test_a_credential_that_changes_during_the_call_is_refused_and_keeps_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    real = type(rig.service.runtime).credentials_for
    looks: list[int] = []

    def changing(runtime: Any, name: str, db: Any) -> Any:
        looks.append(1)
        found = real(runtime, name, db)
        assert found is not None
        return {**found, "api_key": "fake-new-key-2222"} if len(looks) > 1 else found

    async with running(rig) as c:
        code = await previewed(c)
        with monkeypatch.context() as patch:
            patch.setattr(type(rig.service.runtime), "credentials_for", changing)
            refused = await c.call(confirmed(code))
        made = await c.call(confirmed(code))
    assert "settings changed during this call" in said(refused)
    assert said(refused).endswith("Nothing was sent.")
    assert "The change was made." in said(made)


@pytest.mark.parametrize(
    ("monitored", "meaning"),
    [
        (
            False,
            "Sonarr's automatic release checks will then skip this series; downloads already "
            "started continue.",
        ),
        (
            True,
            "Sonarr's automatic release checks will then include this series again, "
            "and can download "
            "its monitored episodes.",
        ),
    ],
)
async def test_each_change_says_what_it_means(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, monitored: bool, meaning: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    rig.sonarr.series["monitored"] = not monitored
    arguments = {**ARGUMENTS, "monitored": monitored}
    async with running(rig) as c:
        shown = await c.call(arguments)
        made = await c.call(confirmed(code_of(shown), arguments))
    for result in (shown, made):
        assert meaning in said(result)


async def test_a_call_cut_off_in_the_action_before_it_sends_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached = anyio.Event()

    async def waiting(context: Any, plan: Plan) -> ApplyResult:
        reached.set()
        with anyio.move_on_after(5):
            await anyio.sleep_forever()
        return await SET_MONITORED.apply(context, plan)

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, apply=waiting))
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        code = await previewed(c)

        async def confirm() -> None:
            results.append(await c.call(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await reached.wait()
            [scope] = rig.service._in_flight
            scope.cancel()
    assert rig.sonarr.writes == []
    assert said(results[0]) == f"{NAME}: timed out. Nothing was sent."
    assert ends(rig) == [("failed", "not sent: the change ended before its request was sent")]


async def test_a_row_that_failed_is_tidied_up_though_the_call_was_cut_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    append = rig.service.journal.append_sending

    def cut_off() -> None:
        [scope] = rig.service._in_flight
        scope.cancel()

    def stored_then_failing(*args: Any, **kwargs: Any) -> Any:
        append(*args, **kwargs)
        anyio.from_thread.run_sync(cut_off)
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.service.journal, "append_sending", stored_then_failing)
    async with running(rig) as c:
        await c.call(confirmed(await previewed(c)))
    assert rig.sonarr.writes == []
    assert events(rig) == [("sending", None), ("settled", "failed")]


# --- what the journal is given --------------------------------------------------------------------


async def test_a_journal_locked_after_the_row_was_written_stops_the_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settings' look reads memory only once a newer one is in: the lock is looked at itself."""

    async def locking(context: Any, plan: Plan) -> ApplyResult:

        def locked(*, wait: float | None = None) -> Refused:
            waits.append(wait)
            return Refused(Code.LOCKED, "writes are locked")

        monkeypatch.setattr(rig.service.journal, "locked", locked)
        return await SET_MONITORED.apply(context, plan)

    waits: list[float | None] = []
    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, apply=locking))
    assert rig.service.change_log is not None
    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(rig.service.change_log, "holds", lambda settings: True)
        result = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert said(result).startswith(
        f"{NAME}: Nothing was sent: the journal takes no change, so preview again."
    )
    assert waits == [confirm_module.LOCK_LOOK_SECONDS]


async def test_a_key_replaced_during_the_call_is_not_written_into_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row of the change is written after the plan is read again: the key the call began with
    is no longer one the journal looks for."""
    rig = Rig(tmp_path, monkeypatch)
    rig.sonarr.series["title"] = f"The {OTHER_KEY} Story"

    def replacing() -> None:
        rig.env["OTHER_KEY"] = "fake-new-key-3333"
        rig.reload(document())

    async with running(rig) as c:
        code = await previewed(c)
        at_read(rig, 2, replacing)
        await c.call(confirmed(code))
    assert [r["event"] for r in rig.rows()] == ["sending", "settled"]
    assert OTHER_KEY not in str(rig.rows())


async def test_a_refusal_after_the_code_is_recorded_however_many_refusals_came_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap is for rows that cost a caller nothing."""
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(preview_module, "QUIET_ROWS_PER_HOUR", 0)
        rig.sonarr.series["title"] = "Another Name"
        await c.call(confirmed(code))
        await c.call(confirmed("x" * 64))
    assert [r["detail"] for r in rig.rows()] == ["after_token"]


async def test_a_code_that_no_preview_gave_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        result = await c.call(confirmed("x" * 64))
    assert result["isError"]
    assert "This preview is no longer valid" in said(result)
    assert rig.sonarr.writes == []


async def test_an_actions_sentence_is_masked_and_is_not_asked_about_what_was_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def meaning(plan: Plan) -> str:
        assert plan.facts, "only a plan's own change has a meaning"
        return f"It means {OTHER_KEY}."

    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, meaning=meaning))
    rig.sonarr.stores = False
    async with running(rig) as c:
        shown = await c.call()
        result = await c.call(confirmed(code_of(shown)))
    assert "It means [REDACTED]." in said(shown)
    assert "reading it back shows something else" in said(result)


async def test_a_change_that_goes_through_clears_the_limits_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = await previewed(c)
        rig.health.set("writes:limits", Severity.ERROR, "fake")
        await c.call(confirmed(code))
    assert "writes:limits" not in health(rig)


async def test_a_change_that_was_not_recorded_takes_no_place_under_the_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)

    def failing(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("fake: disk I/O error")

    async with running(rig) as c:
        first = await previewed(c)
        with monkeypatch.context() as patch:
            # After the limits allowed it, inside the transaction that would have stored it.
            patch.setattr(Journal, "_insert", failing)
            refused = await c.call(confirmed(first))
        second = await c.call(confirmed(await previewed(c)))
    assert said(refused).endswith("Nothing was sent.")
    assert "The change was made." in said(second)


async def test_the_rows_of_a_change_are_written_with_the_full_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record of the settings takes a short wait, for its own call alone."""
    rig = Rig(tmp_path, monkeypatch)
    journal = rig.service.journal
    assert journal is not None
    waits: list[tuple[str, float | None]] = []
    insert = Journal._insert

    def inserting(self: Journal, conn: Any, *args: Any, **kwargs: Any) -> Any:
        waits.append((threading.current_thread().name, self._wait_seconds()))
        return insert(self, conn, *args, **kwargs)

    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(Journal, "_insert", inserting)
        with journal._waiting(0.01):
            await c.call(confirmed(code))
    assert [wait for _, wait in waits] == [None, None]


@pytest.mark.parametrize("when", ["before the gate", "after the plan"])
async def test_a_held_folder_lock_costs_a_refused_confirmation_one_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """At the gate, one short wait to find the journal busy, and no row is waited for. Later,
    the one for the row of the change, and no row after it."""
    rig = Rig(tmp_path, monkeypatch)
    release, held = threading.Event(), threading.Event()
    waited: list[object] = []

    def holding_it() -> None:
        with journal_module._directory_lock(rig.data_dir):
            held.set()
            release.wait(30)

    holder = threading.Thread(target=holding_it)
    refusals: list[str] = []
    take = journal_module._directory_lock

    @contextlib.contextmanager
    def counting(*args: Any, **kwargs: Any) -> Any:
        try:
            with take(*args, **kwargs):
                yield
        except Refused:
            waited.append(kwargs.get("wait"))
            refusals.append(threading.current_thread().name)
            raise

    def lock() -> None:
        holder.start()
        assert held.wait(10)
        monkeypatch.setattr(journal_module, "LOCK_SECONDS", 0.05)
        monkeypatch.setattr(preview_module, "GATE_LOCK_SECONDS", 0.04)
        monkeypatch.setattr(journal_module, "_directory_lock", counting)

    try:
        async with running(rig) as c:
            code = await previewed(c)
            if when == "before the gate":
                lock()
            else:
                at_read(rig, 2, lock)
            result = await c.call(confirmed(code))
    finally:
        release.set()
        if holder.is_alive():
            holder.join()
    assert rig.sonarr.writes == []
    assert said(result).endswith("Nothing was sent.")
    assert len(refusals) == 1
    if when == "before the gate":
        assert waited == [0.04]


@pytest.mark.parametrize("pause", ["over before the look", "lasting"])
async def test_the_longer_wait_for_the_lease_is_in_a_thread_and_the_looks_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pause: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    still_held = harness.lease.still_held
    reads: list[tuple[bool, float | None]] = []

    def reading(epoch: int, *, busy: float | None = None) -> bool:
        on_loop = threading.current_thread() is loop
        reads.append((on_loop, busy))
        # A pause that is over once the thread has waited costs the look nothing. One that lasts
        # ends the look's short wait.
        if pause == "lasting":
            raise DatabaseError("database is locked")
        return still_held(epoch, busy=busy)

    loop = threading.current_thread()
    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(harness.lease, "still_held", reading)
        result = await c.call(confirmed(code))
    short = confirm_module.LEASE_LOOK_SECONDS
    # The bound of a wait on the event loop: a change of it is made on purpose.
    assert short == 0.5
    assert reads[0] == (False, None)
    assert set(reads[1:]) == {(True, short)}
    if pause == "lasting":
        assert rig.sonarr.writes == []
        assert "Nothing was sent: the journal was busy, so preview again." in said(result)
    else:
        assert len(reads) == 2
        assert "The change was made." in said(result)


async def test_an_instance_name_that_holds_a_key_replaced_during_the_call_is_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, other_key=INSTANCE)

    def replacing() -> None:
        rig.env["OTHER_KEY"] = "fake-new-key-3333"
        rig.reload(document())

    async with running(rig) as c:
        code = await previewed(c)
        at_read(rig, 2, replacing)
        await c.call(confirmed(code))
    sending, settled = rig.rows()
    for row in (sending, settled):
        assert row["instance"] == WITHHELD
        assert INSTANCE not in str(row["target"])
    assert sending["detail"] == HELD_REMOVED


@pytest.mark.parametrize(
    "where",
    ["target", "instance", "client", "old value", "new value", "end detail", "refused row"],
)
async def test_no_row_of_a_confirming_call_holds_a_key_replaced_during_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """The journal looks for the values held now. The key the call began with is not one of them
    once it is replaced, so each column that can hold it is looked at for it."""
    old = INSTANCE if where == "instance" else OTHER_KEY
    action = SET_MONITORED

    async def valued(context: Any, arguments: Any) -> Plan:
        found = await sonarr.plan(context, arguments)
        was, will = (f"was {old}", "new") if where == "old value" else ("old", f"is {old}")
        return replace(found, changes=(Change("monitored", was, will),))

    body = {"seriesIds": [7], "monitored": False}

    async def sending(context: Any, plan: Plan) -> ApplyResult:
        await context.writer("sonarr").send(sonarr.SET_SERIES.name, body=body)
        return ApplyResult(Outcome.APPLIED)

    # Sonarr's own request is made from a yes or no change: a text one needs its own.
    if where in ("old value", "new value"):
        action = replace(
            SET_MONITORED,
            plan=valued,
            expected=lambda _: ExpectedRequest(rule=sonarr.SET_SERIES.name, body=body),
            apply=sending,
            meaning=lambda _: "It means this.",
        )
    rig = Rig(tmp_path, monkeypatch, action=action, other_key=old)
    if where in ("target", "refused row"):
        rig.sonarr.series["title"] = f"The {old} Story"
    if where == "client":
        monkeypatch.setattr(service_module, "_client_name", lambda *_: f"client {old}")
    if where == "end detail":

        async def failing(*args: Any, **kwargs: Any) -> Any:
            raise ServiceError("sonarr", INSTANCE, f"the app said {old}")

        monkeypatch.setattr(WriteClient, "send", failing)

    def replacing() -> None:
        rig.env["OTHER_KEY"] = "fake-new-key-3333"
        rig.reload(document())
        if where == "refused row":
            rig.sonarr.series["title"] = "Another Name"

    async with running(rig) as c:
        code = await previewed(c)
        at_read(rig, 2, replacing)
        await c.call(confirmed(code))
    rows = rig.rows()
    wanted = ["refused"] if where == "refused row" else ["sending", "settled"]
    assert [r["event"] for r in rows] == wanted
    for row in rows:
        for name, value in row.items():
            assert old not in str(value) or name == "target_ref", name
    assert any(HELD_REMOVED in str(row["detail"]) for row in rows)


async def test_an_unknown_end_written_by_a_retry_is_told_as_the_wait_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    rig.sonarr.faults[SEND] = answer(500)
    harness = rig.service.harness
    assert harness is not None
    settle = Journal.settle
    tries: list[str] = []

    def once(self: Journal, *args: Any, **kwargs: Any) -> Any:
        tries.append(args[1])
        if len(tries) == 1:
            raise Refused(Code.UNWRITABLE, "not sent: MCParr cannot write its journal")
        return settle(self, *args, **kwargs)

    seen: list[list[str]] = []
    pending = harness.tell_pending

    def telling() -> None:
        pending()
        seen.append(list(health(rig)))

    async with running(rig) as c:
        monkeypatch.setattr(Journal, "settle", once)
        await c.call(confirmed(await previewed(c)))
        assert "writes:pending" in health(rig)
        assert "writes:unknown" not in health(rig)
        monkeypatch.setattr(harness, "tell_pending", telling)
        await harness._retry_ends()
    assert events(rig) == [("sending", None), ("settled", "unknown")]
    assert "writes:unknown" in health(rig)
    assert "writes:pending" not in health(rig)
    assert "writes:unknown" in seen[-1]


@pytest.mark.parametrize("stopping", [False, True])
async def test_a_call_cut_off_before_the_send_is_in_the_journal_as_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopping: bool
) -> None:
    """The code is used up, so the journal says how: once, and nothing was sent."""
    rig = Rig(tmp_path, monkeypatch)
    reached = anyio.Event()

    async def hanging(_: httpx.Request) -> httpx.Response:
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    async with running(rig) as c:
        code = await previewed(c)
        rig.sonarr.faults[("GET", SERIES_PATH, 2)] = hanging
        results: list[dict[str, Any]] = []

        async def confirm() -> None:
            results.append(await c.call(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await reached.wait()
            if stopping:
                rig.service.interrupt_calls()
            else:
                [scope] = rig.service._in_flight
                scope.cancel()
        again = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert said(results[0]).endswith("Nothing was sent.")
    [row] = rig.rows()
    title = "The Made-Up Lighthouse (2019)"
    assert (row["event"], row["detail"], row["target"]) == ("refused", "after_token", title)
    # The store's own words for it: the first call did not get them, so none are claimed.
    assert (
        said(again) == f"{NAME}: This confirmation ended early and nothing was sent; preview again."
    )


MARKER = "fake-marker-in-an-exception"
FREE_TEXT = "the caller's own words"


@pytest.mark.parametrize(
    "where",
    [
        "list",
        "offered in a call",
        "the call",
        "who may see",
        "a repeat",
        "preview",
        "confirm",
        "harness",
        "cut off",
    ],
)
async def test_no_unexpected_exception_of_an_action_reaches_the_client_the_journal_or_a_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    where: str,
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    service = rig.service
    harness = service.harness
    assert harness is not None
    raised: list[str] = []

    def failing(*args: Any, **kwargs: Any) -> Any:
        raised.append(where)
        raise DatabaseError(MARKER)

    async def failing_later(*args: Any, **kwargs: Any) -> Any:
        failing()

    async with running(rig) as c:
        code = await previewed(c)
        await c.call(confirmed(code))
        arguments: dict[str, Any] = confirmed(code)
        headers = await c.headers("local")
        credentials = type(service.runtime)
        match where:
            case "list" | "offered in a call":
                monkeypatch.setattr(service, "offered_instances", failing)
            case "the call":
                monkeypatch.setattr(service, "_action_call", failing)
            case "who may see":
                arguments["note"] = FREE_TEXT
                monkeypatch.setattr(service, "offered_instances", lambda action: [])
                monkeypatch.setattr(harness.confirms, "may_see", failing)
            case "a repeat":
                monkeypatch.setattr(service, "offered_instances", lambda action: [])
                monkeypatch.setattr(credentials, "credentials_for", failing)
            case "preview":
                arguments = dict(ARGUMENTS)
                monkeypatch.setattr(credentials, "credentials_for", failing)
            case "confirm":
                monkeypatch.setattr(credentials, "credentials_for", failing)
            case "harness":
                monkeypatch.setattr(harness, "answer", failing_later)
            case "cut off":

                async def never(*args: Any, **kwargs: Any) -> None:
                    service._stopping = True
                    return None

                monkeypatch.setattr(harness, "answer", never)
                monkeypatch.setattr(harness.confirms, "cut_off", failing)
        if where == "list":
            response = await ask(c.http, headers, "tools/list")
        else:
            response = await ask(c.http, headers, "tools/call", name=NAME, arguments=arguments)
    assert raised
    answer_ = message(response)
    # An answer of the tool, never an error of the protocol.
    assert "result" in answer_, answer_
    logged = "".join(logging.Formatter().format(record) for record in caplog.records)
    if where == "who may see":
        # The failed call is still an action's: what it was called with is not recorded.
        entry = rig.db.recent_activity()[0]
        assert (entry.arguments, entry.instance) == (WITHHELD, None)
        assert FREE_TEXT not in str(rig.db.recent_activity())
    for text in (response.text, logged, str(rig.rows()), str(rig.db.recent_activity())):
        assert MARKER not in text
        assert code not in text or text == logged
    assert code not in logged
    if where == "a repeat":
        assert "a repeat failed (DatabaseError at " in logged
    if where in ("the call", "who may see", "a repeat", "harness", "cut off"):
        assert "internal error." in said(answer_["result"])
        assert "may have changed the app" in said(answer_["result"])


@pytest.mark.parametrize("when", ["during the read back", "during the send"])
async def test_a_stop_cuts_the_read_back_and_never_the_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    rig = Rig(tmp_path, monkeypatch)

    async def stopped_in_the_send(request: httpx.Request) -> httpx.Response:
        rig.service.interrupt_calls()
        await anyio.sleep(0.05)
        return stored(rig, request)

    async def slow(_: httpx.Request) -> httpx.Response:
        if when == "during the read back":
            rig.service.interrupt_calls()
        # Longer than a stop has, and not forever: uncut, it ends and reads as applied.
        await anyio.sleep(5)
        return httpx.Response(200, content=json.dumps(rig.sonarr.series).encode())

    close = confirm_module._ApplyContext.close

    async def closing(context: Any) -> None:
        # A close that has to wait, as one with a connection to end does.
        await anyio.sleep(0.01)
        await close(context)

    monkeypatch.setattr(confirm_module._ApplyContext, "close", closing)
    async with running(rig) as c:
        code = await previewed(c)
        rig.sonarr.faults[("GET", SERIES_PATH, 3)] = slow
        if when == "during the send":
            rig.sonarr.faults[SEND] = stopped_in_the_send
        result = await c.call(confirmed(code))
    assert rig.sonarr.writes == [PUT]
    assert events(rig) == [("sending", None), ("settled", "applied_unverified")]
    # The call that was stopped is given its own answer.
    assert "could not read it back" in said(result)
    assert rig.service.harness is not None
    assert not rig.service.harness.confirms._reading


async def test_a_call_that_may_have_sent_is_never_told_that_nothing_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No path of today cancels a call whose request has left, which is shielded from there on.
    The answer for one is pinned all the same, and what the call says while it sends."""
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    calls: list[Any] = []
    seen: list[bool] = []
    send = harness.confirms._send

    async def keeping(change: Any, *args: Any) -> Any:
        calls.append(change.call)
        seen.append(change.call.may_have_sent())
        return await send(change, *args)

    async def dropping(request: httpx.Request) -> httpx.Response:
        seen.append(calls[0].may_have_sent())
        raise httpx.ReadTimeout("fake: dropped", request=request)

    monkeypatch.setattr(harness.confirms, "_send", keeping)
    rig.sonarr.faults[SEND] = dropping
    async with running(rig) as c:
        await c.call(confirmed(await previewed(c)))
    [call] = calls
    # Before the send, while it is sent, and after an end that nobody can tell.
    assert [*seen, call.may_have_sent()] == [False, True, True]
    for stopping, cause in ((True, "interrupted: MCParr is stopping"), (False, "timed out")):
        reply = harness.confirms.cut_off(call, stopping=stopping)
        assert reply.text == f"{cause}. {confirm_module.UNCERTAIN}"


async def test_a_round_trip_is_confirmed_with_the_object_that_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def sending(context: Any, plan: Plan) -> ApplyResult:
        assert plan.raw is not None
        series: Any = plan.raw.get()
        await context.writer(INSTANCE).send(
            ROUND_TRIP.name, path={"id": SERIES_ID}, body={**series, "monitored": False}
        )
        return ApplyResult(Outcome.APPLIED)

    spec = replace(
        SET_MONITORED,
        write_rules=(ROUND_TRIP,),
        plan=planning(plain_series),
        expected=round_trip,
        apply=sending,
    )
    rig = Rig(tmp_path, monkeypatch, action=spec)
    rig.sonarr.faults[("PUT", SERIES_PATH, 1)] = answer(202)
    async with running(rig) as c:
        result = await c.call(confirmed(await previewed(c)))
    assert "The change was made." in said(result)
    assert rig.sonarr.writes == [("PUT", SERIES_PATH)]
    assert json.loads(rig.sonarr.bodies[0])["monitored"] is False


async def test_the_client_and_the_actions_reads_are_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    closed: list[str] = []

    def counting(kind: type, name: str, method: str) -> None:
        real = getattr(kind, method)

        async def close(self: Any) -> None:
            closed.append(name)
            await real(self)

        monkeypatch.setattr(kind, method, close)

    async with running(rig) as c:
        code = await previewed(c)
        counting(WriteClient, "client", "aclose")
        counting(confirm_module._ApplyContext, "reads", "close")
        await c.call(confirmed(code))
    assert closed == ["reads", "client"]


async def test_a_repeat_that_waits_too_long_behind_a_send_is_never_told_nothing_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    held = Held(rig)
    harness = rig.service.harness
    assert harness is not None
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        code = await previewed(c)

        async def confirm() -> None:
            results.append(await c.modern(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await held.arrived.wait()
            # The first call has its row and waits no more: only the repeat is timed.
            harness.confirms.prepare_seconds = 0.2
            again = await c.modern(confirmed(code))
            held.release()
    assert said(again) == f"{NAME}: {confirm_module.BUSY} {MAY_HAVE_SENT_BEFORE}"
    assert "Nothing was sent." not in said(again)
    assert "The change was made." in said(results[0])
    assert rig.sonarr.writes == [PUT]


@pytest.mark.parametrize("asking", ["answers", "fails too"])
async def test_a_failure_after_a_send_that_may_have_arrived_never_says_nothing_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asking: str
) -> None:
    """The answer cannot be built. What it says instead asks the call whether it may have sent,
    and where even that fails, takes it that it may have."""
    rig = Rig(tmp_path, monkeypatch)
    rig.sonarr.faults[SEND] = applied_then(rig, httpx.ReadTimeout)
    harness = rig.service.harness
    assert harness is not None
    send = harness.confirms._send
    error_result = service_module._error_result
    failed: list[bool] = []

    def unanswered() -> bool:
        raise RuntimeError("fake: unknown")

    async def sending(change: Any, *args: Any) -> Any:
        reply = await send(change, *args)
        if asking == "fails too":
            change.call.may_have_sent = unanswered
        return reply

    def failing_once(*args: Any, **kwargs: Any) -> Any:
        if not failed:
            failed.append(True)
            raise RuntimeError("fake: not built")
        return error_result(*args, **kwargs)

    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(harness.confirms, "_send", sending)
        monkeypatch.setattr(service_module, "_error_result", failing_once)
        result = await c.call(confirmed(code))
    assert failed
    assert said(result) == f"{NAME}: internal error. {confirm_module.UNCERTAIN}"
    assert rig.sonarr.writes == [PUT]


async def test_only_a_missing_sending_row_makes_an_unread_end_count_as_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None

    def refusing(*args: Any, **kwargs: Any) -> Any:
        raise Refused(Code.UNWRITABLE, "not sent: MCParr cannot write its journal")

    monkeypatch.setattr(rig.service.journal, "settle", refusing)
    written = await harness.settler.settle("0" * 32, "failed", row_known=False)
    assert not written
    assert harness.settler.pending == 1


@pytest.mark.parametrize("ran_out", [True, False])
async def test_a_code_that_runs_out_while_its_call_waits_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran_out: bool
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    later = [0.0]
    clock = types.SimpleNamespace(time=lambda: time.time() + later[0], monotonic=time.monotonic)
    lifetime = rig.service.runtime.writes.preview_minutes * 60

    def wait() -> None:
        # After the look at the age that comes before the target's lock.
        later[0] = lifetime + 1 if ran_out else lifetime - 30

    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(confirm_module, "time", clock)
        at_read(rig, 2, wait)
        result = await c.call(confirmed(code))
    assert later[0], "the call did not reach its second read"
    if not ran_out:
        assert rig.sonarr.writes == [PUT]
        return
    assert "Nothing was sent: this preview ended, so preview again." in said(result)
    assert rig.sonarr.writes == []
    assert ends(rig) == [("failed", "not sent: this preview ended, so preview again")]


RENAMED = "sonarr-new"
# What is left of config.yaml without the instance, and with it under another name.
WITHOUT = document({**SWITCHES, "instances": {}}, [RADARR])
UNDER_ANOTHER_NAME = document(
    {**SWITCHES, "instances": {RENAMED: SWITCHES["instances"][INSTANCE]}},
    [{**SONARR, "name": RENAMED}, RADARR],
)
NOT_OFFERED = "no tool named 'sonarr_set_monitored' is offered. This call sent nothing."


@pytest.mark.parametrize(
    ("after", "named", "expected"),
    [
        (WITHOUT, True, NOT_OFFERED),
        (WITHOUT, False, NOT_OFFERED),
        (UNDER_ANOTHER_NAME, True, "no one enabled instance of that name for this action."),
        (UNDER_ANOTHER_NAME, False, "This preview is no longer valid. This call sent nothing."),
    ],
    ids=["removed", "removed, unnamed", "renamed", "renamed, unnamed"],
)
async def test_an_instance_gone_since_the_preview_is_sent_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    after: dict[str, Any],
    named: bool,
    expected: str,
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    arguments = {**ARGUMENTS, "instance": INSTANCE} if named else ARGUMENTS
    async with running(rig) as c:
        code = await previewed(c, arguments=arguments)
        rig.reload(after)
        result = await c.call(confirmed(code, arguments))
    assert result["isError"]
    assert expected in said(result)
    assert rig.sonarr.writes == []


@pytest.mark.parametrize("after", [WITHOUT, UNDER_ANOTHER_NAME], ids=["removed", "renamed"])
async def test_an_instance_gone_during_a_confirmation_is_sent_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: dict[str, Any]
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    reloaded: list[bool] = []

    def gone() -> None:
        rig.reload(after)
        reloaded.append(True)

    at_read(rig, 2, gone)
    async with running(rig) as c:
        result = await c.call(confirmed(await previewed(c)))
    assert reloaded == [True]
    assert said(result).startswith(
        "sonarr_set_monitored: Nothing was sent: MCParr's settings changed."
    )
    assert rig.sonarr.writes == []
    assert ends(rig) == [("failed", "not sent: MCParr's settings changed")]


@pytest.mark.parametrize("title", [*TITLES, "Secret: Example"])
async def test_no_answer_of_a_failed_change_has_a_broken_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=titled_with(title))
    answering(rig, "refused")
    first, again = await both_answers(rig)
    for result in (first, again):
        assert result["isError"] is True
        whole(said(result))
        assert OTHER_KEY not in said(result)
    marks = FENCE_MARK.findall(said(first))
    assert marks or said(first).endswith(LEFT_OUT), said(first)


async def test_a_failed_change_numbers_an_address_beside_a_kept_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=titled_with("192.0.2.44 token=abc"))
    answering(rig, "refused")
    first, _ = await both_answers(rig)
    whole(said(first))
    assert "[REDACTED-IP-1] token=[REDACTED]<</>>" in said(first)


@pytest.mark.parametrize(
    ("unclear", "detail"),
    [
        (None, confirm_module.UNTOLD),
        ("{app} answered, but not as expected{status}.", confirm_module.UNCLEAR),
    ],
    ids=["something was read again", "only the answer was looked at"],
)
async def test_the_journal_says_what_an_unclear_end_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unclear: str | None, detail: str
) -> None:
    words = replace(arr_search.outcome_words(), unclear=unclear)
    rig = Rig(
        tmp_path, monkeypatch, action=replace(SET_MONITORED, apply=doubting, outcome_words=words)
    )
    async with running(rig) as c:
        code = await previewed(c)
        await c.call(confirmed(code))
    (row,) = [row for row in rig.rows() if row["event"] == "settled"]
    assert (row["outcome"], row["detail"]) == ("unknown", detail)
