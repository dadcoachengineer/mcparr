"""Home and the instance Test word a probe's causes plainly by its detail (``ui/src/problem.ts``).

``ui/e2e/probe-details.json`` holds what :func:`run_probe` really gives for each cause, against a
made-up app, and ``ui/e2e/problem-words.spec.ts`` reads it, so the page is tested on the server's
own words. After a change of those words: ``MCPARR_WRITE_FIXTURES=1 uv run pytest`` this file."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.kinds import KINDS
from mcparr.logins import LoginLocks, login_gate
from mcparr.outbound import down
from mcparr.outbound.client import ServiceClient
from mcparr.tools import stack
from mcparr.web.states import _word

pytestmark = pytest.mark.anyio

FIXTURE = Path(__file__).parent.parent / "ui" / "e2e" / "probe-details.json"
Handler = Callable[[httpx.Request], Any]


def answers(status: int, **kwargs: Any) -> Handler:
    return lambda request: httpx.Response(status, **kwargs)


def raises(error: Exception) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return handler


class _Cut(httpx.AsyncByteStream):
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{"
        raise self.error


def cut(error: Exception) -> Handler:
    return lambda request: httpx.Response(200, stream=_Cut(error))


async def never(request: httpx.Request) -> httpx.Response:
    await anyio.sleep_forever()
    raise AssertionError


# Each cause: the kind asked, and what its app does.
CAUSES: dict[str, tuple[str, Handler]] = {
    "connection refused": ("sonarr", raises(httpx.ConnectError("x"))),
    "no answer": ("sonarr", raises(httpx.ReadTimeout("x"))),
    "no answer by the deadline": ("sonarr", never),
    "dropped partway": ("sonarr", cut(httpx.ReadError("x"))),
    "stopped partway": ("sonarr", cut(httpx.ReadTimeout("x"))),
    "body that cannot be decoded": ("sonarr", cut(httpx.DecodingError("x"))),
    "answer too large": ("sonarr", answers(200, content=b" " * 2_000)),
    "key refused": ("sonarr", answers(401)),
    "request refused": ("sonarr", answers(403)),
    "proxy refuses docker": ("docker", answers(403)),
    "not found": ("sonarr", answers(404)),
    "app error": ("sonarr", answers(500)),
    "redirect": ("sonarr", answers(302, headers={"location": "http://192.0.2.20/login"})),
    "a web page": ("sonarr", answers(200, text="<html>Sign in</html>")),
    "our own fault": ("sonarr", raises(RuntimeError("x"))),
    "login rejected, answered 200": ("qbittorrent", answers(200, text="Fails.")),
    "login rejected, answered 401": ("qbittorrent", answers(401)),
    "login refused with 403": ("qbittorrent", answers(403)),
    "login answer not the app's": ("qbittorrent", answers(200, text="<html>")),
}


async def probed(cause: str, tmp_path: Path) -> dict[str, Any]:
    name, handler = CAUSES[cause]
    kind = KINDS[name]
    assert kind.request_list is not None
    parts = kind.schema.alternative_parts
    chosen = max(parts, key=len) if parts else kind.schema.credential_parts
    credentials = {part: "fake-value-0000" for part in chosen}
    db = Database(tmp_path / "mcparr.db")
    client = ServiceClient(
        "main",
        "http://192.0.2.10:8080",
        kind.narrowed(kind.probe_requests),
        headers=kind.headers(credentials),
        transport=httpx.MockTransport(handler),
        max_response_bytes=1_000,
        login=login_gate(
            kind,
            "main",
            credentials,
            db,
            open_credential_file(tmp_path, create=True),
            LoginLocks(),
            testing=True,
        )
        if kind.login is not None
        else None,
    )
    result = await stack.run_probe(kind, client, "main")
    return {"cause": cause, "kind": name, "state": _word(result), "detail": result.detail}


async def test_the_fixture_holds_what_a_probe_says_of_each_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stack, "PROBE_DEADLINE_SECONDS", 1.0)
    found = []
    for at, cause in enumerate(CAUSES):
        folder = tmp_path / str(at)
        folder.mkdir()
        down.line._last.clear()
        found.append(await probed(cause, folder))
    written = json.dumps(found, indent=2) + "\n"
    if os.environ.get("MCPARR_WRITE_FIXTURES"):
        FIXTURE.write_text(written, encoding="utf-8")
    assert FIXTURE.read_text(encoding="utf-8") == written
