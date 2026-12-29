"""The kept state of each instance, shared by Home and Instances (#460, #462)."""

from __future__ import annotations

import re
import time
from pathlib import Path

import anyio
import httpx
import pytest
from test_service_login import KINDS, LOGIN, Net, Stack, ok

from mcparr.cli import web_state
from mcparr.db import ActivityEntry
from mcparr.health import Health
from mcparr.web import auth
from mcparr.web.api import build_api
from mcparr.web.states import StateBoard

pytestmark = pytest.mark.anyio

VERSION = "/api/v2/app/version"
PASSWORD = "fake-password-0000"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class SlowNet(Net):
    def __init__(self, seconds: float) -> None:
        super().__init__()
        self.seconds = seconds

    async def __call__(self, request: httpx.Request) -> httpx.Response:  # type: ignore[override]
        await anyio.sleep(self.seconds)
        return super().__call__(request)


def board(stack: Stack, clock: Clock, wait: float = 60.0) -> StateBoard:
    """An answer comes when its run ends: ``wait`` is only how long a test would hang."""
    return StateBoard(
        lambda: stack.runtime.config.instances,
        KINDS,
        stack.service.state_context,
        clock=clock,
        wait_seconds=wait,
    )


async def test_an_answer_is_kept_for_a_minute_and_refresh_asks_anew(tmp_path: Path) -> None:
    stack, clock = Stack(tmp_path, Net()), Clock()
    states = board(stack, clock)
    first = await states.read()
    assert [(i["instance"], i["state"], i["version"]) for i in first["instances"]] == [
        ("qbt", "ok", "v5.1.0")
    ]
    assert first["complete"] is True
    assert isinstance(first["instances"][0]["ms"], int)
    clock.now += 59
    await states.read()
    await states.read()
    assert stack.net.paths.count(VERSION) == 1
    clock.now += 2
    await states.read()
    assert stack.net.paths.count(VERSION) == 2
    await states.read(refresh=True)
    assert stack.net.paths.count(VERSION) == 3


async def test_nothing_is_sent_until_someone_asks(tmp_path: Path) -> None:
    stack, clock = Stack(tmp_path, Net()), Clock()
    board(stack, clock)
    clock.now += 600
    await anyio.sleep(0.05)
    assert stack.net.requests == []


async def test_askers_at_once_share_one_run(tmp_path: Path) -> None:
    stack, clock = Stack(tmp_path, SlowNet(0.05)), Clock()
    states = board(stack, clock)
    answers: list[dict[str, object]] = []

    async def ask(refresh: bool) -> None:
        answers.append(await states.read(refresh=refresh))

    async with anyio.create_task_group() as group:
        for refresh in (False, False, True, False):
            group.start_soon(ask, refresh)
    assert stack.net.paths.count(VERSION) == 1
    assert all(a["complete"] is True for a in answers)


async def test_a_slow_app_does_not_hold_the_answer(tmp_path: Path) -> None:
    stack, clock = Stack(tmp_path, SlowNet(0.3)), Clock()
    states = board(stack, clock, wait=0.05)
    first = await states.read()
    assert first["complete"] is False
    assert [i["state"] for i in first["instances"]] == ["checking"]
    # The run goes on without the request that began it, and the next ask joins it.
    # Asked again until it is done: how long a busy machine takes does not matter, only that the
    # run ends and was not started a second time.
    with anyio.fail_after(60):
        while not (second := await states.read())["complete"]:
            await anyio.sleep(0.01)
    assert [i["state"] for i in second["instances"]] == ["ok"]
    assert stack.net.paths.count(VERSION) == 1


async def test_a_rejected_login_is_not_sent_again_by_a_refresh(tmp_path: Path) -> None:
    stack, clock = Stack(tmp_path, Net(lambda _: httpx.Response(401))), Clock()
    states = board(stack, clock)
    first = await states.read()
    assert first["instances"][0]["state"] == "refused"
    clock.now += 100
    for refresh in (False, True, True):
        clock.now += 10
        again = await states.read(refresh=refresh)
        assert again["instances"][0]["state"] == "refused"
    assert stack.net.paths == [LOGIN]


async def test_a_changed_list_of_instances_starts_a_run(tmp_path: Path) -> None:
    stack, clock = Stack(tmp_path, Net()), Clock()
    states = board(stack, clock)
    await states.read()
    kept = list(stack.runtime.config.instances)
    states._instances = lambda: [kept[0].model_copy(update={"enabled": False})]
    clock.now += 6
    answer = await states.read()
    assert answer["instances"][0]["state"] == "disabled"
    assert answer["instances"][0]["ms"] is None


async def test_the_route_needs_a_login_and_names_the_places_for_warnings(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(ok))
    web = web_state(stack.service, stack.db, tmp_path, Health(), KINDS, stack.env)
    auth.create_admin(stack.db, tmp_path, "admin", PASSWORD)
    app = build_api(web)
    origin = "http://localhost:9797"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=origin, headers={"origin": origin}
    ) as client:
        assert (await client.get("/api/v1/states")).status_code == 401
        login = await client.post("/api/v1/login", json={"username": "admin", "password": PASSWORD})
        assert login.status_code == 200
        body = (await client.get("/api/v1/states")).json()
    assert body["warnings"] == []
    assert body["complete"] is True
    [row] = body["instances"]
    assert (row["instance"], row["app"], row["state"]) == ("qbt", "qBittorrent", "ok")


async def test_home_counts_the_last_day_and_names_the_failures(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(ok))
    web = web_state(stack.service, stack.db, tmp_path, Health(), KINDS, stack.env)
    auth.create_admin(stack.db, tmp_path, "admin", PASSWORD)
    now = time.time()

    def call(age: float, outcome: str, client: str, reason: str | None = None) -> None:
        stack.db.add_activity(
            ActivityEntry(
                time=now - age,
                client=client,
                tool="qbittorrent_transfer",
                instance="qbt",
                arguments="{}",
                outcome=outcome,
                duration_ms=5,
                result_bytes=1,
                reason=reason,
            )
        )

    call(60, "ok", "assistant-a")
    call(120, "error", "assistant-b", "unreachable")
    call(300, "cancelled", "assistant-a")
    call(3 * 86400, "error", "assistant-c", "refused")
    origin = "http://localhost:9797"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_api(web)),
        base_url=origin,
        headers={"origin": origin},
    ) as client:
        assert (await client.get("/api/v1/home")).status_code == 401
        await client.post("/api/v1/login", json={"username": "admin", "password": PASSWORD})
        body = (await client.get("/api/v1/home")).json()
    assert body["activity"]["calls_24h"] == 3
    assert body["activity"]["failed_24h"] == 1
    assert [c["client"] for c in body["activity"]["clients"]][:2] == ["assistant-a", "assistant-b"]
    assert [(f["reason"], f["client"]) for f in body["activity"]["failures"]] == [
        ("unreachable", "assistant-b"),
        ("refused", "assistant-c"),
    ]
    assert body["mcp"] == {
        "path": "/mcp",
        "enabled": False,
        "token_set": False,
        "token_tag": None,
        "tokens": {"count": 0, "expiring": 0, "expired": 0},
    }
    assert body["tools"]["on"] >= 1
    assert body["masking"] == []


def test_every_app_has_an_icon_the_interface_can_draw() -> None:
    from mcparr.web.instances import KIND_LABELS

    source = (Path(__file__).parent.parent / "ui/src/components/AppIcon.tsx").read_text()
    drawn = set(re.findall(r'^\s+"?([a-z-]+)"?: [A-Z]\w+,$', source, re.MULTILINE))
    assert {label.icon for label in KIND_LABELS.values()} <= drawn
    assert all(label.icon == label.icon.lower() for label in KIND_LABELS.values())


def test_the_recommended_instructions_are_true_for_a_token_that_may_change_something() -> None:
    """The page cannot tell which token the text is for, so it holds for each."""
    from mcparr.web.assistant import RECOMMENDED_INSTRUCTIONS

    assert "read-only" not in RECOMMENDED_INSTRUCTIONS
    assert "use one only when I ask for that change" in RECOMMENDED_INSTRUCTIONS


def test_the_recommended_instructions_name_only_tools_that_exist() -> None:
    from mcparr.web.assistant import RECOMMENDED_INSTRUCTIONS
    from mcparr.web.tools import all_specs

    names = {spec.name for spec in all_specs(KINDS)}
    mentioned = set(re.findall(r"`([a-z0-9_]+)`", RECOMMENDED_INSTRUCTIONS))
    assert mentioned, "the text names a tool to start with"
    assert mentioned <= names


async def test_the_route_asks_anew_for_refresh_and_not_without_it(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(ok))
    web = web_state(stack.service, stack.db, tmp_path, Health(), KINDS, stack.env)
    auth.create_admin(stack.db, tmp_path, "admin", PASSWORD)
    origin = "http://localhost:9797"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_api(web)),
        base_url=origin,
        headers={"origin": origin},
    ) as client:
        await client.post("/api/v1/login", json={"username": "admin", "password": PASSWORD})
        await client.get("/api/v1/states")
        await client.get("/api/v1/states")
        assert stack.net.paths.count(VERSION) == 1
        await client.get("/api/v1/states?refresh=1")
        assert stack.net.paths.count(VERSION) == 2
        await client.get("/api/v1/states?refresh=0")
        assert stack.net.paths.count(VERSION) == 2
