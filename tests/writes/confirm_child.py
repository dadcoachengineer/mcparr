"""A server process that previews and confirms one change and kills itself at a chosen point, for
:mod:`writes.test_confirm_kill`. Run as a script: ``confirm_child.py DATA PORT POINT``.

The app is a real socket on this machine. The point ``app`` is the app's own: the test kills this
process when the request arrives."""

from __future__ import annotations

import json
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.writes.confirm import Confirms, _Sender
from mcparr.writes.journal import Journal
from mcparr.writes.token import Turn
from writes.confirm_rig import confirmed, previewed, running
from writes.preview_rig import Rig


class Forward(httpx.AsyncBaseTransport):
    """What is sent to the configured address goes to the test's app, over a real connection."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(host="127.0.0.1", port=self.port)
        return await self.inner.handle_async_request(request)


def die() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def around(owner: Any, name: str, *, before: bool) -> None:
    """Die before or after ``owner.name`` runs."""
    original: Callable[..., Any] = getattr(owner, name)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if before:
            die()
        original(*args, **kwargs)
        die()

    setattr(owner, name, wrapped)


def arm(rig: Rig, point: str) -> None:
    match point:
        case "before the row":
            around(rig.service.journal, "append_sending", before=True)
        case "after the row":
            around(rig.service.journal, "append_sending", before=False)
        case "at the last look":
            around(Confirms, "_why_not", before=True)
        case "after the last look":
            around(Confirms, "_why_not", before=False)
        case "after the answer":
            original = _Sender.send

            async def send(self: _Sender, *args: Any, **kwargs: Any) -> Any:
                await original(self, *args, **kwargs)
                die()

            _Sender.send = send  # type: ignore[method-assign]
        case "before the end is written":
            around(Journal, "settle", before=True)
        case "after the end is written":
            around(Journal, "settle", before=False)
        case "before the answer is kept":
            around(Turn, "settle", before=True)
        case "before the answer is given":
            around(Turn, "settle", before=False)


async def main(data: Path, port: int, point: str) -> None:
    rig = Rig(data, pytest.MonkeyPatch())
    rig.service._transport = Forward(port)
    async with running(rig) as c:
        code = await previewed(c)
        (data / "call.json").write_text(json.dumps({"code": code, "values": rig.values}))
        arm(rig, point)
        await c.call(confirmed(code))


if __name__ == "__main__":
    anyio.run(main, Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
