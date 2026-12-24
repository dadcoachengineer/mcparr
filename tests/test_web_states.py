"""The kept state of each instance, shared by Home and Instances (#460, #462)."""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from test_service_login import KINDS, LOGIN, Net, Stack, ok

from mcparr.cli import web_state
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


def board(stack: Stack, clock: Clock, wait: float = 3.0) -> StateBoard:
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
    await anyio.sleep(1.0)
    second = await states.read()
    assert second["complete"] is True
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
