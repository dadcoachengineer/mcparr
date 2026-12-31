"""What the tests of a confirmation share: calls with a code, what the journal holds and faults of
the send, against the hand-built Sonarr."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio
import httpx

from writes.preview_rig import ARGUMENTS, Client, Rig, code_of
from writes.test_action_sonarr import PUT, SERIES_PATH

SEND = (*PUT, 1)


def confirmed(code: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return {**(ARGUMENTS if arguments is None else arguments), "confirm_token": code}


async def previewed(c: Client, **kwargs: Any) -> str:
    return code_of(await c.call(**kwargs))


def events(rig: Rig) -> list[tuple[object, object]]:
    return [(r["event"], r["outcome"]) for r in rig.rows()]


def ends(rig: Rig) -> list[tuple[object, object]]:
    """The outcome and detail of each ``settled`` row."""
    return [(r["outcome"], r["detail"]) for r in rig.rows() if r["event"] == "settled"]


def stored(rig: Rig, request: httpx.Request) -> httpx.Response:
    """What the hand-built Sonarr does with the send, for a fault that lets it happen."""
    rig.sonarr.series["monitored"] = json.loads(request.content)["monitored"]
    return httpx.Response(202, json=[rig.sonarr.series])


class Held:
    """A send that the app holds until :meth:`release`."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.arrived = anyio.Event()
        self._go = anyio.Event()
        rig.sonarr.faults[SEND] = self

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.arrived.set()
        await self._go.wait()
        return stored(self.rig, request)

    def release(self) -> None:
        self._go.set()


def at_read(rig: Rig, number: int, then: Callable[[], None]) -> None:
    """Run ``then`` when the app gets its ``number``th read of the series: the second is the one
    of the confirmation, after the gate and before the send."""

    async def fault(_: httpx.Request) -> httpx.Response:
        then()
        return httpx.Response(200, content=json.dumps(rig.sonarr.series).encode())

    rig.sonarr.faults[("GET", SERIES_PATH, number)] = fault


@contextlib.asynccontextmanager
async def running(rig: Rig, *, within: float = 30) -> AsyncIterator[Client]:
    """``within`` seconds in all: a hang fails, and a slow machine should not."""
    with anyio.fail_after(within):
        async with rig.running() as c:
            await c.headers("local")
            yield c
