"""A host after an update restarts most of its containers at once, and one of them may loop: only
the container's own detail tells a loop from a restart, so stack_timeline reads nearly all of
them (#612)."""

from __future__ import annotations

import time
from typing import Any

import anyio
import pytest
from test_kind_docker import summary
from test_stack_timeline import at, by, inspection, others, run

from mcparr.kinds import docker
from mcparr.kinds.docker import DOCKER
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
    real = docker.container

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await anyio.sleep(0.05)
        return await real(*args, **kwargs)

    monkeypatch.setattr(docker, "container", slow)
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
    assert "30 containers listed as restarted had no restart count read" in output.own_notes()[0]


@pytest.mark.parametrize("delay", [0.005, 0.05])
async def test_sixty_containers_are_read_well_inside_the_time(
    monkeypatch: pytest.MonkeyPatch, delay: float
) -> None:
    real = docker.container

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await anyio.sleep(delay)
        return await real(*args, **kwargs)

    monkeypatch.setattr(docker, "container", slow)
    started = time.monotonic()
    output, _ = await run({"since": "24h"}, world=after_an_update(60))
    took = time.monotonic() - started
    assert output.sources["host"].not_inspected == 0
    assert took < tl.INSPECT_SECONDS
