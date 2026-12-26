"""A new bearer token is in force when the request that makes it returns, and the one it replaces
is out of force then (#530). Through a real server process: the reloader polls every 2 seconds, and
the HTTP transport checks the token of the runtime it serves, so a call made at once after the
answer was refused with the new token and let in with the old one."""

from __future__ import annotations

import httpx
import pytest
from test_apply_at_save import Lab, lab, web

pytestmark = pytest.mark.anyio

# The fixtures of the apply-at-save tests, used here by name.
_FIXTURES = (lab, web)

INITIALIZE_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "probe", "version": "1"},
    },
}


async def status_with(lab: Lab, token: str) -> int:
    async with httpx.AsyncClient(base_url=lab.base, timeout=30) as client:
        answer = await client.post(
            "/mcp",
            json=INITIALIZE_BODY,
            headers={
                "authorization": f"Bearer {token}",
                "accept": "application/json, text/event-stream",
            },
        )
    return answer.status_code


async def test_a_made_token_works_and_a_revoked_one_is_refused_at_once_in_20_rounds(
    lab: Lab,
    web: httpx.AsyncClient,
) -> None:
    # The request that makes or revokes a token returns when the change is in force (#530, #464).
    old: tuple[str, str] | None = None
    assert await status_with(lab, lab.token) == 200
    for n in range(20):
        revision = (await web.get("/api/v1/settings/tokens")).json()["revision"]
        made = await web.post(
            "/api/v1/settings/tokens", json={"name": f"round-{n}", "revision": revision}
        )
        assert made.status_code == 200, made.text
        assert made.json()["applied"] is True
        new = (made.json()["name"], made.json()["token"])
        # Both directions, with no wait: the new token is let in, and the default is not touched.
        assert await status_with(lab, new[1]) == 200, n
        assert await status_with(lab, lab.token) == 200, n
        if old is not None:
            revoked = await web.request(
                "DELETE",
                f"/api/v1/settings/tokens/{old[0]}",
                json={"revision": made.json()["revision"]},
            )
            assert revoked.status_code == 200, revoked.text
            assert revoked.json()["applied"] is True
            assert await status_with(lab, old[1]) == 401, n
            assert await status_with(lab, new[1]) == 200, n
        old = new
