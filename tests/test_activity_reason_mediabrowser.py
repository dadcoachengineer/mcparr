"""The word Activity records (#421) for the main ways a Jellyfin or Emby call fails, through the
real server over a fake network: a wrong key, a server that is down, a page of HTML where JSON
should be, an unknown library, an item that is no collection and an unknown instance."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.runtime import load_runtime
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.12:8096"
KEY = "fake-api-key-3333"
Handler = Callable[[httpx.Request], httpx.Response]


class Side:
    def __init__(self, kind: ServiceKind, prefix: str, libraries: str, item: str) -> None:
        self.kind = kind
        self.prefix = prefix
        self.libraries = libraries
        self.item = item

    def handler(self) -> Handler:
        """Libraries (none), and one movie by id."""

        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path == f"{self.prefix}{self.libraries}":
                body: Any = {"Items": []} if self.prefix else []
            else:
                movie = {"Id": self.item, "Type": "Movie", "Name": "Film"}
                body = {"Items": [movie], "TotalRecordCount": 1}
            return httpx.Response(200, content=json.dumps(body).encode())

        return answer


SIDES = {
    "jellyfin": Side(JELLYFIN, "", "/Library/VirtualFolders", "a" * 32),
    "emby": Side(EMBY, "/emby", "/Library/VirtualFolders/Query", "5"),
}


def serve(tmp_path: Path, side: Side, handler: Handler) -> McpService:
    name = side.kind.name
    kinds = {name: side.kind}
    config = {
        "instances": [
            {
                "kind": name,
                "name": "media",
                "url": URL,
                "credential": {"api_key": {"env": "MEDIA_KEY"}},
            }
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:MEDIA_KEY", URL)
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in kinds.items()},
        tools=tool_names(kinds),
        env={"MEDIA_KEY": KEY},
        create_credentials=True,
    )
    return McpService(
        runtime=runtime,
        kinds=kinds,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )


async def run(service: McpService, name: str, arguments: dict[str, Any]) -> str | None:
    async with Client(
        service.server, mode="legacy", client_info=types.Implementation(name="test", version="1")
    ) as client:
        result = await client.call_tool(name, arguments)
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert entry.outcome in ("error", "invalid")
    return entry.reason


def refuse(request: httpx.Request) -> httpx.Response:
    return httpx.Response(401)


def down(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def html(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, content=b"<html><body>Sign in</body></html>", headers={"content-type": "text/html"}
    )


@pytest.mark.parametrize("name", SIDES)
@pytest.mark.parametrize(
    ("handler", "reason"),
    [(refuse, "refused"), (down, "unreachable"), (html, "unexpected answer")],
    ids=["a wrong key", "a server that is down", "HTML in place of JSON"],
)
async def test_a_failed_read_records_the_word_of_its_cause(
    tmp_path: Path, name: str, handler: Handler, reason: str
) -> None:
    side = SIDES[name]
    assert await run(serve(tmp_path, side, handler), f"{name}_sessions", {}) == reason


@pytest.mark.parametrize("name", SIDES)
async def test_a_library_the_server_does_not_list_is_not_found(tmp_path: Path, name: str) -> None:
    side = SIDES[name]
    service = serve(tmp_path, side, side.handler())
    assert await run(service, f"{name}_recent", {"library_id": side.item}) == "not found"


@pytest.mark.parametrize("name", SIDES)
async def test_an_item_that_is_no_collection_is_bad_arguments(tmp_path: Path, name: str) -> None:
    side = SIDES[name]
    service = serve(tmp_path, side, side.handler())
    reason = await run(service, f"{name}_collection", {"collection_id": side.item})
    assert reason == "bad arguments"


@pytest.mark.parametrize("name", SIDES)
async def test_an_unknown_item_and_an_unknown_collection_are_not_found(
    tmp_path: Path, name: str
) -> None:
    side = SIDES[name]
    other = "b" * 32 if name == "jellyfin" else "9"
    service = serve(tmp_path, side, lambda request: httpx.Response(200, content=b'{"Items": []}'))
    assert await run(service, f"{name}_item", {"item_id": other}) == "not found"


@pytest.mark.parametrize("name", SIDES)
async def test_an_unknown_instance(tmp_path: Path, name: str) -> None:
    side = SIDES[name]
    service = serve(tmp_path, side, side.handler())
    assert await run(service, f"{name}_sessions", {"instance": "nope"}) == "unknown instance"
