"""What every app of the world has in common: an address, a credential and an answer function."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from scenarios.world import World

type Handler = Callable[[World, httpx.Request], httpx.Response]
# What a request gets: made once for a stack, so an app with a login can keep its state.
type Server = Callable[[httpx.Request], httpx.Response]
type Serve = Callable[[World], Server]
type Options = Callable[[Path, World], dict[str, Any]]

FAKE_KEY = "fake-api-key-0000"


def no_options(_: Path, __: World) -> dict[str, Any]:
    return {}


def stateless(handler: Handler) -> Serve:
    """An app that answers each request from the world alone."""
    return lambda world: partial(handler, world)


@dataclass(frozen=True)
class App:
    """One instance of one kind: where it lives in the made-up network and how it answers."""

    kind: str
    instance: str
    host: str  # RFC 5737 only
    port: int
    serve: Serve
    credential: Mapping[str, str] = field(default_factory=lambda: {"api_key": FAKE_KEY})
    options: Options = no_options
    has_url: bool = True
    container: str = (
        ""  # the container that runs it: the app does not answer when it is not running
    )
    friendly: str = ""  # the name the owner gave this instance in MCParr's settings (#529)

    @property
    def url(self) -> str | None:
        return f"http://{self.host}:{self.port}" if self.has_url else None


def ok(data: object) -> httpx.Response:
    return httpx.Response(200, json=data)


def missing() -> httpx.Response:
    return httpx.Response(404, json={"message": "NotFound"})


def route(
    request: httpx.Request, routes: Mapping[str, Callable[[], httpx.Response]]
) -> httpx.Response:
    """The answer of the route whose path is the request's, else 404."""
    found = routes.get(request.url.path)
    return missing() if found is None else found()


def page_of(request: httpx.Request, items: list[Any], *, key: str = "pageSize") -> list[Any]:
    """The part of ``items`` a ``page`` and a page size ask for, as the arr apps page."""
    params = request.url.params
    size = int(params.get(key, "10"))
    page = int(params.get("page", "1"))
    return items[(page - 1) * size : page * size]
