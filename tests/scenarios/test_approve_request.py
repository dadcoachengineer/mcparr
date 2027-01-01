"""The made-up world has a request waiting: it is found with ``seerr_requests`` and its approval
previewed, with the ids that answer gave. Nothing is sent to any app but reads."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest
from writes import preview_rig
from writes.confirm_rig import running
from writes.preview_rig import OTHER_URL, Rig, said

from mcparr.tokens import set_token_tier
from mcparr.writes.actions.seerr_approve import APPROVE_REQUEST
from mcparr.writes.classes import Tier
from scenarios.harness import Stack
from scenarios.world import build_world

pytestmark = pytest.mark.anyio

# The rig's confirmed address for the second credential.
MOVED = "192.0.2.11"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_the_waiting_requests_are_found_and_their_approval_previewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "world").mkdir()
    world = build_world()
    # The world's requests have all been answered: two are waiting again.
    kinds = {r.id: world.title(r.title).kind for r in world.requests}
    waiting = {next(i for i, k in kinds.items() if k == kind) for kind in ("movie", "show")}
    requests = tuple(replace(r, status="pending") if r.id in waiting else r for r in world.requests)
    stack = Stack.build(tmp_path / "world", replace(world, requests=requests))
    app = next(a for a in stack.apps.values() if a.kind == "seerr")
    stack.apps["moved"] = replace(app, instance="moved", host=MOVED)
    stack.servers[MOVED] = stack.servers[app.host]
    monkeypatch.setattr(preview_rig, "FakeSonarr", lambda: stack._route)
    instance = {
        "kind": "seerr",
        "name": "seerr",
        "url": OTHER_URL,
        "credential": {"api_key": {"env": "OTHER_KEY"}},
    }
    switched = {
        "enabled": True,
        "instances": {
            "seerr": {"local": True, "indexer": True, "actions": {APPROVE_REQUEST.name: True}}
        },
    }
    rig = Rig(
        tmp_path / "server",
        monkeypatch,
        config=preview_rig.document(switched, [instance]),
        action=APPROVE_REQUEST,
    )
    set_token_tier(rig.data_dir, "local", Tier.INDEXER)
    async with running(rig) as c:
        listed = await c.call({"filter": "pending"}, name="seerr_requests")
        rows = listed["structuredContent"]["requests"]
        assert {row["request_id"] for row in rows} >= waiting
        wanted = [
            {
                "request_id": row["request_id"],
                "tmdb_id": row["tmdb_id"],
                "media_type": re.sub(r"<<[^>]*>>", "", row["type"]),
            }
            for row in rows[:25]
        ]
        answer = await c.call({"requests": wanted, "dry_run": True}, name=APPROVE_REQUEST.name)
    assert not answer["isError"], said(answer)
    assert "Preview: nothing has been changed." in said(answer)
    assert {r.method for r in stack.sent} == {"GET"}
