"""A restart through the whole server: the preview, the code or the question, the one request and
what the answer and the journal then say. The fake Docker never talks to a daemon."""

from __future__ import annotations

import contextlib
import dataclasses
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.writes.actions import docker as action
from mcparr.writes.actions.docker import RESTART_CONTAINER
from mcparr.writes.confirm import ANSWERED_WITH_ERROR
from mcparr.writes.own_container import OwnContainer
from mcparr.writes.spec import ApplyContext, ApplyResult, Outcome, Plan
from writes import preview_rig
from writes.confirm_rig import confirmed, ends, events, running
from writes.preview_rig import Rig, code_of, said
from writes.test_action_docker import (
    INSPECT,
    INSTANCE,
    NAME,
    NEW,
    RESTART,
    FakeDocker,
)

TOOL = "docker_restart_container"
ARGUMENTS: dict[str, Any] = {"container": NAME}
DOCKER: dict[str, Any] = {"kind": "docker", "name": INSTANCE, "url": "http://192.0.2.20:2375"}


pytestmark = pytest.mark.anyio


def writes(**docker: Any) -> dict[str, Any]:
    lists = docker if docker else {"restartable": [NAME], "safe_to_bounce": [NAME]}
    return {
        "enabled": True,
        "instances": {INSTANCE: {"local": True, "actions": {TOOL: True}}},
        "confirmers": {TOOL: "model"},
        "docker": {INSTANCE: lists},
    }


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    app = FakeDocker()
    monkeypatch.setattr(action, "read_own_container", lambda: OwnContainer(inside=False))
    monkeypatch.setattr(action, "LOOK_SECONDS", 0.0)
    monkeypatch.setattr(preview_rig, "FakeSonarr", lambda: app)
    return app


def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **docker: Any) -> Rig:
    config = preview_rig.document(writes(**docker), [DOCKER])
    return Rig(tmp_path, monkeypatch, config=config, action=RESTART_CONTAINER)


async def restart(rig: Rig) -> tuple[dict[str, Any], dict[str, Any]]:
    """The preview and the answer to its code."""
    async with running(rig) as c:
        first = await c.call(ARGUMENTS, name=TOOL)
        then = await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
    return first, then


async def test_a_restart_is_previewed_sent_once_and_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    rig = server(tmp_path, monkeypatch)
    first, result = await restart(rig)
    assert "Change:" not in said(first)
    assert "may contact trackers or indexers or scan its library" in said(first)
    assert result["isError"] is False, said(result)
    assert said(result).startswith("The change was made.\n")
    assert "Read back from Docker after the change: it shows a restart." in said(result)
    assert fake.writes == [RESTART]
    assert ends(rig) == [("applied", None)]
    for text in (said(first), said(result), str(rig.rows()), str(rig.db.recent_activity())):
        for secret in ("fake-password-0000", "fake-label-0000", "/srv/fake", "198.51.100.7"):
            assert secret not in text


def lose(fake: FakeDocker, *, restarts: bool, status: int | None = None) -> None:
    async def fault(request: httpx.Request) -> httpx.Response:
        if restarts:
            fake.found["State"]["StartedAt"] = NEW
        else:
            fake.found["State"].update({"Running": False, "Status": "exited"})
        if status is None:
            raise httpx.ReadTimeout("fake: cut", request=request)
        return httpx.Response(status, json={"message": "APPTEXT"})

    fake.faults[(*RESTART, 1)] = fault


@pytest.mark.parametrize("status", [None, 502])
async def test_a_lost_answer_with_a_newer_start_is_a_restart_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker, status: int | None
) -> None:
    rig = server(tmp_path, monkeypatch)
    lose(fake, restarts=True, status=status)
    _, result = await restart(rig)
    assert result["isError"] is False, said(result)
    assert said(result).startswith("The change was made.\n")
    assert fake.writes == [RESTART]
    assert ends(rig) == [("applied", None)]


@pytest.mark.parametrize("status", [None, 500])
async def test_a_lost_answer_with_no_newer_start_says_what_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker, status: int | None
) -> None:
    rig = server(tmp_path, monkeypatch)
    lose(fake, restarts=False, status=status)
    _, result = await restart(rig)
    assert result["isError"] is True
    assert said(result).startswith(
        f"{TOOL}: " + "MCParr cannot tell whether Docker made the change"
    )
    assert action._STOPPED in said(result)
    assert "APPTEXT" not in said(result)
    assert fake.writes == [RESTART]
    assert [outcome for outcome, _ in ends(rig)] == ["unknown"]


@pytest.mark.parametrize("status", [400, 409])
@pytest.mark.parametrize(
    ("then", "note"),
    [
        ({"Running": False, "Status": "exited"}, action._STOPPED),
        ({"StartedAt": NEW}, "Read back from Docker: it shows a restart."),
        ({}, action._SAME_START),
        ({"StartedAt": NEW, "Running": False, "Status": "exited"}, action._STOPPED),
    ],
    ids=["stopped", "newer-start", "unchanged", "started-and-stopped"],
)
async def test_an_error_that_can_follow_the_stop_is_unknown_and_never_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeDocker,
    status: int,
    then: dict[str, Any],
    note: str,
) -> None:
    rig = server(tmp_path, monkeypatch)

    async def fault(_: httpx.Request) -> httpx.Response:
        fake.found["State"].update(then)
        return httpx.Response(status, json={"message": "APPTEXT"})

    fake.faults[(*RESTART, 1)] = fault
    _, result = await restart(rig)
    text = said(result)
    assert result["isError"] is True
    assert text.startswith(
        f"{TOOL}: MCParr cannot tell whether Docker made the change: the request may have "
        f"reached it (HTTP {status})."
    )
    assert note in text
    assert ("Read back from Docker: it shows no restart." in text) is ("StartedAt" not in then)
    assert "That does not show whether this change did it." in text or "StartedAt" not in then
    assert "The change was made" not in text
    assert "refused" not in text
    assert "APPTEXT" not in text
    assert fake.writes == [RESTART]
    assert ends(rig) == [("unknown", ANSWERED_WITH_ERROR)]
    assert [row["status"] for row in rig.rows() if row["event"] == "settled"] == [status]


@pytest.mark.parametrize("status", [403, 404, 405])
async def test_a_refusal_is_never_overruled_by_a_newer_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker, status: int
) -> None:
    rig = server(tmp_path, monkeypatch)
    lose(fake, restarts=True, status=status)
    _, result = await restart(rig)
    text = said(result)
    assert text.startswith(f"{TOOL}: Docker refused the change (HTTP {status}).")
    assert "Read back" not in text
    assert fake.log[fake.log.index(RESTART) + 1 :] == []
    assert ("docs/restart-proxy.md" in text) is (status in (403, 405))
    assert ends(rig) == [("failed", "the app refused the change")]


async def test_what_was_read_is_in_the_structured_message_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    rig = server(tmp_path, monkeypatch)
    fake.found["State"]["Health"] = {"Status": "unhealthy"}
    _, result = await restart(rig)
    assert result["isError"] is False, said(result)
    assert action._UNHEALTHY in result["structuredContent"]["message"]


async def test_no_note_of_a_read_back_where_nothing_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    async def nothing_sent(_: ApplyContext, __: Plan) -> ApplyResult:
        return ApplyResult(Outcome.UNKNOWN, notes=("A NOTE OF A READ BACK.",))

    unsent = dataclasses.replace(RESTART_CONTAINER, apply=nothing_sent)
    config = preview_rig.document(writes(), [DOCKER])
    rig = Rig(tmp_path, monkeypatch, config=config, action=unsent)
    _, result = await restart(rig)
    assert "Nothing was sent" in said(result)
    assert "A NOTE OF A READ BACK." not in said(result)
    assert fake.writes == []


async def test_a_container_that_stops_again_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    rig = server(tmp_path, monkeypatch)

    async def fault(_: httpx.Request) -> httpx.Response:
        fake.found["State"].update({"StartedAt": NEW, "Running": False, "Status": "exited"})
        return httpx.Response(204)

    fake.faults[(*RESTART, 1)] = fault
    _, result = await restart(rig)
    text = said(result)
    assert text.startswith(
        f"{TOOL}: The change was sent and Docker accepted it, but reading it back"
    )
    assert "Read back from Docker: the container is not running." in text
    assert action._STOPPED in text


async def test_a_lost_answer_and_a_container_that_stopped_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    rig = server(tmp_path, monkeypatch)

    async def fault(request: httpx.Request) -> httpx.Response:
        fake.found["State"].update({"StartedAt": NEW, "Running": False, "Status": "exited"})
        raise httpx.ReadTimeout("fake: cut", request=request)

    fake.faults[(*RESTART, 1)] = fault
    _, result = await restart(rig)
    assert said(result).startswith(
        f"{TOOL}: "
        + "The change was sent but Docker did not say that it did it, and reading it back"
    )


@pytest.mark.parametrize("what", ["restarted", "recreated", "unlisted"])
async def test_a_change_between_preview_and_code_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker, what: str
) -> None:
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        code = code_of(await c.call(ARGUMENTS, name=TOOL))
        if what == "restarted":
            fake.found["State"]["StartedAt"] = NEW
        elif what == "recreated":
            fake.found["Id"] = "9" * 64
        else:
            gone = writes(restartable=[], safe_to_bounce=[])
            rig.reload(preview_rig.document(gone, [DOCKER]))
        result = await c.call(confirmed(code, ARGUMENTS), name=TOOL)
    assert result["isError"] is True
    assert fake.writes == []


async def test_a_code_cannot_confirm_a_container_not_marked_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    """The assistant was given this action, and the container is not in safe_to_bounce."""
    rig = server(tmp_path, monkeypatch, restartable=[NAME])
    async with running(rig) as c:
        result = await c.call(ARGUMENTS, name=TOOL)
    assert result["isError"] is True
    assert "has not marked this container as safe to restart" in said(result)
    assert "owner can" not in said(result)
    assert fake.writes == []
    assert not any(event == "sending" for event, _ in events(rig))


async def test_its_own_unknown_id_refuses_through_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    monkeypatch.setattr(action, "read_own_container", lambda: OwnContainer(inside=True))
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        result = await c.call(ARGUMENTS, name=TOOL)
    assert "cannot tell which one, so it restarts none" in said(result)
    assert fake.log == []


async def test_the_apply_time_holds_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    """The action's own time would end before a slow container is read back."""
    rig = server(tmp_path, monkeypatch)
    assert rig.service.harness is not None
    rig.service.harness.confirms.apply_seconds = 0.2

    async def slow(_: httpx.Request) -> httpx.Response:
        await anyio.sleep(0.5)
        fake.found["State"]["StartedAt"] = NEW
        return httpx.Response(204)

    async def read_back(_: httpx.Request) -> httpx.Response:
        # A read that waits, so that a time that ran out during the send would cut it.
        await anyio.sleep(0.01)
        return httpx.Response(200, json=fake.found)

    fake.faults[(*RESTART, 1)] = slow
    fake.faults[(*INSPECT, 3)] = read_back
    _, result = await restart(rig)
    assert said(result).startswith("The change was made."), said(result)


async def test_a_container_that_is_not_restartable_is_told_the_ones_that_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    config = {"restartable": ["radarr", "lidarr", "mcparr"], "essential": ["MCPARR"]}
    rig = server(tmp_path, monkeypatch, **config)
    async with running(rig) as c:
        result = await c.call(ARGUMENTS, name=TOOL)
    text = said(result)
    assert "has not listed this container" in text
    assert "lidarr" in text
    assert "radarr" in text
    assert "mcparr" not in text.split("Names:")[1]
    assert "radarr" not in str(rig.rows())
    assert fake.log == []


MISSING = object()


@pytest.mark.parametrize("status", [None, 500, 502], ids=["timeout", "500", "502"])
@pytest.mark.parametrize(
    "count", [0, 3, MISSING, "0", False], ids=["0", "3", "none", "text", "bool"]
)
@pytest.mark.parametrize("up", [True, False], ids=["running", "stopped"])
async def test_a_newer_start_after_a_lost_answer_counts_only_with_no_policy_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeDocker,
    status: int | None,
    count: object,
    up: bool,
) -> None:
    rig = server(tmp_path, monkeypatch)

    async def fault(request: httpx.Request) -> httpx.Response:
        fake.found["State"]["StartedAt"] = NEW
        if not up:
            fake.found["State"].update({"Running": False, "Status": "exited"})
        if count is MISSING:
            del fake.found["RestartCount"]
        else:
            fake.found["RestartCount"] = count
        if status is None:
            raise httpx.ReadTimeout("fake: cut", request=request)
        return httpx.Response(status, json={"message": "APPTEXT"})

    fake.faults[(*RESTART, 1)] = fault
    _, result = await restart(rig)
    text = said(result)
    assert fake.writes == [RESTART]
    assert "APPTEXT" not in text
    proven = status != 500 and type(count) is int and count == 0
    if proven and up:
        assert text.startswith("The change was made.\n")
        assert ends(rig) == [("applied", None)]
        return
    assert "The change was made" not in text
    if proven:
        assert "reading it back shows something else" in text
        assert [outcome for outcome, _ in ends(rig)] == ["drift"]
        return
    assert text.startswith(f"{TOOL}: MCParr cannot tell whether Docker made the change")
    assert "Read back from Docker: it shows a restart." in text
    assert ("Read back from Docker: the container is not running." in text) is not up
    assert (action._STOPPED in text) is not up
    if status != 500:
        note = action._AGAIN if count == 3 else action._NO_COUNT
        assert note in text
    assert [outcome for outcome, _ in ends(rig)] == ["unknown"]


async def test_a_count_that_the_restart_resets_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    """The policy had restarted it before; the restart that is still on its way sets 0."""
    rig = server(tmp_path, monkeypatch)
    fake.found["RestartCount"] = 3
    lose(fake, restarts=True)

    async def done(_: httpx.Request) -> httpx.Response:
        fake.found["RestartCount"] = 0
        return httpx.Response(200, json=fake.found)

    # The preview, the confirmation and the first look come before it.
    fake.faults[(*INSPECT, 4)] = done
    _, result = await restart(rig)
    assert said(result).startswith("The change was made."), said(result)
    assert ends(rig) == [("applied", None)]


async def test_a_stop_during_the_wait_reads_nothing_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    """Docker answers within the time a stop has: the send is not cut off, and the container is
    not read again."""
    rig = server(tmp_path, monkeypatch)

    async def stopped(_: httpx.Request) -> httpx.Response:
        # Nothing is written down yet: a process that ended here would leave the row as sent.
        assert ends(rig) == []
        rig.service.interrupt_calls()
        await anyio.sleep(0.05)
        fake.restart()
        return httpx.Response(204)

    finished: list[bool] = []

    async def read_back(_: httpx.Request) -> httpx.Response:
        # A read that waits, as one over a network does: here the cancel reaches it.
        await anyio.sleep(0.05)
        finished.append(True)
        return httpx.Response(200, json=fake.found)

    fake.faults[(*RESTART, 1)] = stopped
    fake.faults[(*INSPECT, 3)] = read_back
    async with running(rig) as c:
        first = await c.call(ARGUMENTS, name=TOOL)
        with contextlib.suppress(Exception):
            await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
    assert [outcome for outcome, _ in ends(rig)] == ["applied_unverified"]
    assert fake.writes == [RESTART]
    assert finished == []
