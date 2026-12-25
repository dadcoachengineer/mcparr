"""Every save the page reports as saved is in force when its request returns (#530), not at the
reloader's next poll, up to 2 seconds later. Through a real server process, one test for each kind
of save: a transport switched off and on, an allowed host added and removed, an instance switched
off and on. A token made is in ``test_token_in_force``. And one that looks over every route of the
interface for a save that does not wait."""

from __future__ import annotations

from typing import Any, cast

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from test_apply_at_save import Lab, lab, web
from test_token_in_force import INITIALIZE_BODY
from test_web_lookup import Session

from mcparr.web import api

pytestmark = pytest.mark.anyio

# The fixtures of the apply-at-save tests, used here by name.
_FIXTURES = (lab, web)
ALIAS = "alias.example"


async def post_mcp(lab: Lab, host: str | None = None) -> int:
    headers = {
        "authorization": f"Bearer {lab.token}",
        "accept": "application/json, text/event-stream",
    }
    if host is not None:
        headers["host"] = host
    async with httpx.AsyncClient(base_url=lab.base, timeout=30) as client:
        answer = await client.post("/mcp", json=INITIALIZE_BODY, headers=headers)
    return answer.status_code


async def general(web: httpx.AsyncClient) -> tuple[str, dict[str, Any]]:
    view = (await web.get("/api/v1/settings/general")).json()
    return view["revision"], view["server"]


async def put_general(web: httpx.AsyncClient, change: Any) -> httpx.Response:
    revision, server = await general(web)
    change(server)
    return await web.put("/api/v1/settings/general", json={"revision": revision, "server": server})


async def test_the_transport_switched_off_and_on_is_in_force_at_once(
    lab: Lab, web: httpx.AsyncClient
) -> None:
    assert await post_mcp(lab) == 200
    for n in range(5):
        off = await put_general(web, lambda s: s["http_transport"].update(enabled=False))
        assert off.status_code == 200, off.text
        assert off.json()["applied"] is True
        assert await post_mcp(lab) == 404, n
        on = await put_general(web, lambda s: s["http_transport"].update(enabled=True))
        assert on.status_code == 200, on.text
        assert await post_mcp(lab) == 200, n


async def test_an_allowed_host_added_and_removed_is_in_force_at_once(
    lab: Lab, web: httpx.AsyncClient
) -> None:
    assert await post_mcp(lab, ALIAS) == 403
    for n in range(5):
        added = await put_general(web, lambda s: s["allowed_hosts"].append(ALIAS))
        assert added.status_code == 200, added.text
        assert await post_mcp(lab, ALIAS) == 200, n
        removed = await put_general(web, lambda s: s["allowed_hosts"].remove(ALIAS))
        assert removed.status_code == 200, removed.text
        assert await post_mcp(lab, ALIAS) == 403, n


async def test_an_instance_switched_off_and_on_is_in_force_at_once(
    lab: Lab, web: httpx.AsyncClient
) -> None:
    mcp = Session(lab.base, lab.token)
    async with mcp.client:
        await mcp.open()
        assert "is offered" not in await mcp.read()
        for n in range(5):
            for enabled in (False, True):
                listed = (await web.get("/api/v1/instances")).json()
                current = listed["instances"][0]
                saved = await web.put(
                    "/api/v1/instances/main",
                    json={
                        "revision": listed["revision"],
                        "instance": {
                            "kind": current["kind"],
                            "name": current["name"],
                            "url": current["url"],
                            "enabled": enabled,
                            "credential": {},
                            "options": current["options"],
                        },
                    },
                )
                assert saved.status_code == 200, saved.text
                assert saved.json()["applied"] is True
                text = await mcp.read()
                assert ("is offered" not in text) is enabled, (n, enabled)


def test_every_route_that_saves_waits_for_it_to_be_in_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A route that changes something is a save, and waits, unless it is named as no save: a
    route added later waits by default. Looks at the routes the application is built with."""
    import tempfile
    from pathlib import Path

    from test_web_instances import Site

    monkeypatch.setattr(api, "_with_headers", lambda app: app)  # the routes, not the wrapper
    with tempfile.TemporaryDirectory() as directory:
        site = Site(Path(directory))
        routes = [
            r
            for r in cast(Starlette, api.build_api(site.state)).routes
            if isinstance(r, Route) and r.path.startswith("/api/v1/") and "{rest" not in r.path
        ]
        assert routes
        seen = 0
        for route in routes:
            suffix = route.path.removeprefix("/api/v1")
            for method in sorted(route.methods or ()):
                if method in {"GET", "HEAD"}:
                    continue
                seen += 1
                waits = route.endpoint.saves  # type: ignore[attr-defined]
                assert waits is ((method, suffix) not in api.NOT_SAVES), (method, suffix)
        assert seen >= 15
    # What is named as no save is a route that exists, so a rename cannot leave a stale name.
    present = {(m, r.path.removeprefix("/api/v1")) for r in routes for m in (r.methods or ())}
    assert present >= api.NOT_SAVES
