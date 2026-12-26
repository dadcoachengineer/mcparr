"""A host after an update restarts most of its containers at once, and one of them may loop: only
the container's own detail tells a loop from a restart, so stack_timeline reads nearly all of
them (#612)."""

from __future__ import annotations

import time
from typing import Any

import anyio
import pytest
from kind_harness import FakeContext
from test_kind_docker import summary
from test_stack_timeline import at, by, full_id, inspection, others, run

from mcparr.kinds import docker
from mcparr.kinds.docker import DOCKER
from mcparr.outbound.client import ServiceClient
from mcparr.tools import timeline as tl

pytestmark = pytest.mark.anyio

LOOP = "loopy"


def after_an_update(count: int = 40) -> dict[str, Any]:
    """``count`` containers restarted minutes ago (their restart count 0), and one of them, made
    in the window, that Docker has restarted 36 times: the oldest uptime, so it sorts last."""
    listing: list[dict[str, Any]] = []
    answers: dict[str, Any] = {}
    for n in range(count - 1):
        name = f"app{n:02d}"
        listing.append(
            summary(name, "running", Created=1_760_000_000, Status=f"Up {1 + n % 4} minutes")
        )
        answers[f"/containers/{name}/json"] = inspection(
            name, restarts=0, StartedAt="2026-12-25T07:57:00Z", FinishedAt="2026-12-25T07:56:00Z"
        )
    listing.append(
        summary(LOOP, "running", Created=int(at(4, 0).timestamp()), Status="Up 9 minutes")
    )
    answers[f"/containers/{LOOP}/json"] = inspection(
        LOOP, restarts=36, StartedAt="2026-12-25T07:51:00Z", FinishedAt="2026-12-25T07:50:00Z"
    )
    return others(host=(DOCKER, {"/containers/json": listing, **answers}))


async def test_a_loop_among_forty_restarted_containers_is_found() -> None:
    output, _ = await run({"since": "24h"}, world=after_an_update())
    groups = by(output)
    loop = groups[("docker", "host", "container_restarted_by_docker")]
    assert loop.tier == "trouble"
    assert [m.restarts for m in loop.members] == [36]
    assert "created 04:00Z, then restarted by Docker 36 times" in output.text()
    assert not loop.began_before
    # The other 39 are restarts by hand, an everyday change, and every one was read.
    assert groups[("docker", "host", "container_restarted")].count == 39
    assert output.sources["host"].not_inspected == 0
    assert "had no restart count read" not in output.text()


async def test_what_was_not_read_in_time_is_said_first(monkeypatch: pytest.MonkeyPatch) -> None:
    real = docker._inspect

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await anyio.sleep(0.05)
        return await real(*args, **kwargs)

    monkeypatch.setattr(docker, "_inspect", slow)
    monkeypatch.setattr(tl, "INSPECT_SECONDS", 0.2)
    output, _ = await run({"since": "24h"}, world=after_an_update())
    assert output.sources["host"].not_inspected > 0
    assert "had no restart count read" in output.own_notes()[0]
    assert "had no restart count read" in output.text()


async def test_past_the_limit_the_rest_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tl, "MAX_INSPECTED", 10)
    output, _ = await run({"since": "24h"}, world=after_an_update())
    assert ("docker", "host", "container_restarted_by_docker") not in by(output)
    assert output.sources["host"].not_inspected == 30
    assert (
        "30 containers listed as restarted or new had no restart count read"
        in output.own_notes()[0]
    )


@pytest.mark.parametrize("delay", [0.005, 0.05])
async def test_sixty_containers_are_read_well_inside_the_time(
    monkeypatch: pytest.MonkeyPatch, delay: float
) -> None:
    real = docker._inspect

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await anyio.sleep(delay)
        return await real(*args, **kwargs)

    monkeypatch.setattr(docker, "_inspect", slow)
    started = time.monotonic()
    output, _ = await run({"since": "24h"}, world=after_an_update(60))
    took = time.monotonic() - started
    assert output.sources["host"].not_inspected == 0
    assert took < tl.INSPECT_SECONDS


def made_and_restarted(restarts: int, *, oom: bool = False) -> dict[str, Any]:
    """One container made 7 minutes ago and up 6: its uptime is its age, so the list can't tell."""
    listing = [
        summary("fresh", "running", Created=int(at(7, 53).timestamp()), Status="Up 6 minutes")
    ]
    detail = inspection(
        "fresh",
        restarts=restarts,
        OOMKilled=oom,
        StartedAt="2026-12-25T07:54:00Z",
        FinishedAt="2026-12-25T07:53:30Z",
    )
    return others(host=(DOCKER, {"/containers/json": listing, "/containers/fresh/json": detail}))


async def test_a_container_made_and_restarted_within_minutes_is_read_and_said() -> None:
    output, _ = await run(world=made_and_restarted(1, oom=True))
    group = by(output)[("docker", "host", "container_restarted_by_docker")]
    assert group.tier == "trouble"
    assert "created 07:53Z, then restarted by Docker 1 time" in output.text()
    assert ("docker", "host", "container_created") not in by(output)


async def test_a_container_that_was_only_made_is_only_made() -> None:
    output, context = await run(world=made_and_restarted(0))
    kinds = {what for service, _, what in by(output) if service == "docker"}
    assert kinds == {"container_created"}
    assert any(r.url.path == f"/containers/{full_id('fresh')}/json" for _, r in context.read_from)


async def test_a_made_container_that_was_not_read_is_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tl, "MAX_INSPECTED", 0)
    output, _ = await run(world=made_and_restarted(1))
    assert output.sources["host"].not_inspected == 1
    assert "restarted or new had no restart count read" in output.own_notes()[0]


@pytest.mark.parametrize("cut", [False, True])
async def test_the_details_of_one_instance_share_one_client_that_is_closed(
    monkeypatch: pytest.MonkeyPatch, cut: bool
) -> None:
    made: list[ServiceClient] = []
    closed: list[ServiceClient] = []
    real_client = FakeContext.client
    real_close = ServiceClient.aclose

    def client(self: FakeContext, instance: str) -> ServiceClient:
        found = real_client(self, instance)
        if instance == "host":
            made.append(found)
        return found

    async def aclose(self: ServiceClient) -> None:
        closed.append(self)
        await real_close(self)

    monkeypatch.setattr(FakeContext, "client", client)
    monkeypatch.setattr(ServiceClient, "aclose", aclose)
    if cut:
        real = docker._inspect

        async def slow(*args: Any, **kwargs: Any) -> Any:
            await anyio.sleep(0.05)
            return await real(*args, **kwargs)

        monkeypatch.setattr(docker, "_inspect", slow)
        monkeypatch.setattr(tl, "INSPECT_SECONDS", 0.2)
    output, _ = await run({"since": "24h"}, world=after_an_update(100))
    assert (output.sources["host"].not_inspected > 0) is cut
    assert len(made) == 2  # the list, and one for all the details
    assert all(one in closed for one in made)


async def test_the_loop_keeps_ticking_while_100_details_are_asked_with_real_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real client sets up SSL on the event loop (about 10 ms); the fakes' clients don't. One
    for each detail held the loop for a second at 100 containers."""
    real_client = FakeContext.client

    def client(self: FakeContext, instance: str) -> ServiceClient:
        found = real_client(self, instance)
        if instance == "host":
            # A real one beside it, for what it costs to make (nothing is sent with it), and
            # more, so that a client for each detail would show on any machine.
            ServiceClient(instance, "http://192.0.2.9:2375", DOCKER.narrowed(["inspect"]))
            time.sleep(0.2)
        return found

    monkeypatch.setattr(FakeContext, "client", client)
    longest = 0.0

    async def tick() -> None:
        nonlocal longest
        last = time.monotonic()
        while True:
            await anyio.sleep(0.01)
            longest = max(longest, time.monotonic() - last)
            last = time.monotonic()

    async with anyio.create_task_group() as group:
        group.start_soon(tick)
        await run({"since": "24h"}, world=after_an_update(100))
        group.cancel_scope.cancel()
    # One client for each detail holds the loop for seconds. The limit is well below that, and
    # far above the pause a busy machine adds (0.5 was passed by a hair in CI, #622).
    assert longest < 2.0
