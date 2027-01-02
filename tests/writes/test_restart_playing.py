"""A restart of a container that the owner tied to a media server, through the whole server: no
restart while that server plays, or where MCParr cannot tell. Every app is made up."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest

from mcparr.kinds import KINDS
from mcparr.kinds.common import get_json
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.service import build_action_registry
from mcparr.tools.registry import RegistryError
from mcparr.writes import shipped
from mcparr.writes.actions import docker as action
from mcparr.writes.actions.docker import RESTART_CONTAINER, RestartInput
from mcparr.writes.own_container import OwnContainer
from writes import preview_rig
from writes.confirm_rig import confirmed, ends, running
from writes.person_rig import Person, serving
from writes.person_rig import said as heard
from writes.preview_rig import Rig, code_of, said
from writes.test_action_docker import NAME, RESTART, FakeDocker

pytestmark = pytest.mark.anyio

TOOL = "docker_restart_container"
ARGUMENTS: dict[str, Any] = {"container": NAME}
BOX = "box"
DOCKER: dict[str, Any] = {"kind": "docker", "name": BOX, "url": "http://192.0.2.20:2375"}
TIED_HOST, OTHER_HOST = "192.0.2.11", "192.0.2.10"
TIED_KEY, OTHER_KEY = "fake-other-key-1111", "fake-api-key-0000"
KINDS_TIED = ("plex", "jellyfin", "emby")
# Texts of a session that no answer may hold.
TITLE, USER, DEVICE = "Zebra Harbour", "marigold", "Quartz Tablet"
PLAYING_ONE = (
    "Its media server is playing 1 stream (paused ones count). Restarting would cut it off. "
    "Try again when nothing is playing."
)
CANNOT_TELL = (
    "MCParr can't tell whether anything is playing on the media server tied to this "
    "container, so it does not restart it. Check that instance in MCParr."
)
MISSING = "is tied to a media server instance that MCParr does not have"
DISABLED = "is tied to a media server instance that is disabled"


def media(kind: str, name: str = "tv", **changed: Any) -> dict[str, Any]:
    part = "token" if kind == "plex" else "api_key"
    return {
        "kind": kind,
        "name": name,
        "url": f"http://{TIED_HOST}:8989",
        "credential": {part: {"env": "OTHER_KEY"}},
        **changed,
    }


def spare(kind: str = "plex") -> dict[str, Any]:
    """A second media server, which nothing is tied to."""
    return media(
        kind,
        "spare",
        url=f"http://{OTHER_HOST}:8989/sonarr",
        credential={"token" if kind == "plex" else "api_key": {"env": "SONARR_KEY"}},
    )


def session(kind: str, *, paused: bool = False, item: str = "movie") -> dict[str, Any]:
    if kind == "plex":
        return {
            "type": item,
            "title": TITLE,
            "User": {"title": USER},
            "Player": {"title": DEVICE, "state": "paused" if paused else "playing"},
        }
    return {
        "Id": "s1",
        "UserName": USER,
        "DeviceName": DEVICE,
        "PlayState": {"IsPaused": paused},
        "NowPlayingItem": {"Name": TITLE, "Type": item},
    }


def answer_of(kind: str, sessions: list[dict[str, Any]]) -> Any:
    if kind == "plex":
        held: dict[str, Any] = {"size": len(sessions)}
        if sessions:
            held["Metadata"] = sessions
        return {"MediaContainer": held}
    # A client that only sits there is listed without an item.
    return [{"Id": "idle", "UserName": USER, "Client": "web"}, *sessions]


class World(FakeDocker):
    """The fake Docker and a media server behind one transport."""

    def __init__(self, kind: str = "plex") -> None:
        super().__init__()
        self.kind = kind
        # What is played from each read of the sessions on, by the number of the read.
        self.playing: Callable[[int], list[dict[str, Any]]] = lambda number: []
        self.media: list[httpx.Request] = []
        self.says: Callable[[httpx.Request], Any] | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host not in (TIED_HOST, OTHER_HOST):
            return await super().__call__(request)
        self.media.append(request)
        if self.says is not None:
            found = self.says(request)
            if not isinstance(found, httpx.Response):
                found = await found
            answered: httpx.Response = found
            return answered
        return httpx.Response(200, json=answer_of(self.kind, self.playing(len(self.media))))


def from_read(first: int, sessions: list[dict[str, Any]]) -> Callable[[int], Any]:
    return lambda number: sessions if number >= first else []


def writes(ties: Any = None, **docker: Any) -> dict[str, Any]:
    lists: dict[str, Any] = {"restartable": [NAME], "safe_to_bounce": [NAME], **docker}
    if ties is not None:
        lists["media_servers"] = ties
    return {
        "enabled": True,
        "instances": {BOX: {"local": True, "actions": {TOOL: True}}},
        "confirmers": {TOOL: "model"},
        "docker": {BOX: lists},
    }


def config(
    ties: Any, instances: list[dict[str, Any]], person: bool = False, **docker: Any
) -> dict[str, Any]:
    section = writes(ties, **docker)
    if person:
        section["confirmers"] = {TOOL: "person"}
        section["person_clients"] = ["scripted"]
    found = preview_rig.document(section, [DOCKER, *instances])
    if person:
        found["server"]["allowed_hosts"] = ["127.0.0.1"]
    return found


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    app = World()
    monkeypatch.setattr(action, "read_own_container", lambda: OwnContainer(inside=False))
    monkeypatch.setattr(action, "LOOK_SECONDS", 0.0)
    monkeypatch.setattr(preview_rig, "FakeSonarr", lambda: app)
    return app


def server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ties: Any = None,
    instances: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> Rig:
    found = [media("plex")] if instances is None else instances
    return Rig(
        tmp_path,
        monkeypatch,
        config=config({NAME: "tv"} if ties is None else ties, found, **kwargs),
        action=RESTART_CONTAINER,
    )


def details(rig: Rig) -> list[object]:
    return [row["detail"] for row in rig.rows() if row["event"] == "refused"]


def everything(rig: Rig) -> str:
    return f"{rig.rows()} {rig.db.recent_activity()}"


# --- what is read and what counts ----------------------------------------------------------------


def test_the_reads_of_a_tied_server_are_gets_of_its_sessions() -> None:
    assert dict(RESTART_CONTAINER.media_reads) == {kind: ("sessions",) for kind in KINDS_TIED}
    for kind, names in RESTART_CONTAINER.media_reads.items():
        listed = KINDS[kind].request_list
        assert listed is not None
        assert [listed.rule(name).method for name in names] == ["GET"]
    assert RESTART_CONTAINER in shipped.ACTIONS


async def test_what_a_plan_reads_a_media_server_with_sends_only_the_sessions_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    rig = server(tmp_path, monkeypatch)
    context = rig.service.plan_context(rig.service.runtime, RESTART_CONTAINER, BOX, {})
    client = context.client("tv")
    try:
        await get_json(client, "sessions")
        assert len(world.media) == 1
        with pytest.raises(RequestNotAllowed):
            await get_json(client, "sections")
    finally:
        await client.aclose()
    assert len(world.media) == 1


@pytest.mark.parametrize("names", [(), ("nothing",)])
def test_a_media_read_that_is_on_no_r1_list_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]
) -> None:
    changed = replace(RESTART_CONTAINER, media_reads={"plex": names})
    monkeypatch.setattr(shipped, "ACTIONS", (changed,))
    with pytest.raises(RegistryError, match="through no rule on an R1 list"):
        build_action_registry(KINDS, (), writes_enabled=True)


def test_a_media_read_that_is_not_a_get_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    posts = [
        (name, rule.name)
        for name, kind in KINDS.items()
        if kind.request_list is not None
        for rule in (kind.request_list.rule(one) for one in sorted(kind.rule_names))
        if rule.method != "GET"
    ]
    kind, rule = posts[0]
    changed = replace(RESTART_CONTAINER, media_reads={kind: (rule,)})
    monkeypatch.setattr(shipped, "ACTIONS", (changed,))
    with pytest.raises(RegistryError, match="by more than GET"):
        build_action_registry(KINDS, (), writes_enabled=True)


def test_no_argument_names_a_media_server() -> None:
    assert set(RestartInput.model_fields) == {"instance", "container", "dry_run", "confirm_token"}


@pytest.mark.parametrize("kind", KINDS_TIED)
async def test_an_idle_server_lets_the_restart_through_after_two_looks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World, kind: str
) -> None:
    world.kind = kind
    rig = server(tmp_path, monkeypatch, instances=[media(kind)])
    async with running(rig) as c:
        first = await c.call(ARGUMENTS, name=TOOL)
        assert len(world.media) == 1, said(first)
        done = await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
    assert first["structuredContent"]["before_send"] == [
        "Nothing was playing on its media server when MCParr looked. A stream that starts "
        "before the restart is cut off."
    ]
    assert done["isError"] is False, said(done)
    assert "Nothing was playing" not in said(done) + everything(rig)
    assert world.writes == [RESTART]
    assert len(world.media) == 2
    assert {(r.method, r.url.path.removeprefix("/emby")) for r in world.media} == {
        ("GET", "/status/sessions" if kind == "plex" else "/Sessions")
    }


@pytest.mark.parametrize("kind", KINDS_TIED)
@pytest.mark.parametrize(
    ("paused", "item"),
    [(False, "movie"), (True, "movie"), (False, "track"), (True, "photo"), (False, "clip")],
)
async def test_whatever_plays_refuses_the_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: World,
    kind: str,
    paused: bool,
    item: str,
) -> None:
    world.kind = kind
    world.playing = lambda _: [session(kind, paused=paused, item=item)]
    rig = server(tmp_path, monkeypatch, instances=[media(kind)])
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert answer["isError"] is True
    assert PLAYING_ONE in said(answer)
    assert "confirm_token" not in str(answer)
    assert world.writes == []
    for private in (TITLE, USER, DEVICE):
        assert private not in f"{answer} {everything(rig)}"


async def test_several_streams_are_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    world.playing = lambda _: [session("plex")] * 3
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert (
        "Its media server is playing 3 streams (paused ones count). Restarting would cut them "
        "off." in said(answer)
    )


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
async def test_an_item_with_nothing_said_of_it_still_counts_as_playing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World, kind: str
) -> None:
    world.kind = kind
    world.playing = lambda _: [{"Id": "s1", "NowPlayingItem": {}}]
    rig = server(tmp_path, monkeypatch, instances=[media(kind)])
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert PLAYING_ONE in said(answer), said(answer)
    assert world.writes == []


def closed_media_clients(monkeypatch: pytest.MonkeyPatch) -> list[ServiceClient]:
    """Each close of a client of the tied server, as it happens."""
    closed: list[ServiceClient] = []
    real = ServiceClient.aclose

    async def aclose(client: ServiceClient) -> None:
        if TIED_HOST in client._base_url:
            closed.append(client)
        await real(client)

    monkeypatch.setattr(ServiceClient, "aclose", aclose)
    return closed


async def test_each_look_at_the_tied_server_closes_its_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    closed = closed_media_clients(monkeypatch)
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        first = await c.call(ARGUMENTS, name=TOOL)
        assert len(closed) == 1
        done = await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
    assert done["isError"] is False, said(done)
    assert len(closed) == 2
    assert closed[0] is not closed[1]


async def test_a_look_that_fails_closes_its_client_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    closed = closed_media_clients(monkeypatch)
    world.says = down
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert CANNOT_TELL in said(answer), said(answer)
    assert len(closed) == 1


async def test_a_dry_run_says_so_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    world.playing = lambda _: [session("plex")]
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        answer = await c.call({**ARGUMENTS, "dry_run": True}, name=TOOL)
    assert PLAYING_ONE in said(answer)
    assert world.writes == []


# --- can't tell ----------------------------------------------------------------------------------


def status(number: int) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(number, json={"message": "APPTEXT"})


def body(value: object) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(200, json=value)


def down(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("fake: refused", request=request)


def html(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="<html>APPTEXT</html>")


@pytest.mark.parametrize(
    ("kind", "says"),
    [
        ("plex", down),
        ("plex", status(401)),
        ("plex", status(500)),
        ("plex", html),
        ("plex", body({})),
        ("plex", body([])),
        ("plex", body({"MediaContainer": {}})),
        ("plex", body({"MediaContainer": {"size": 1}})),
        ("plex", body({"MediaContainer": {"size": 0, "Metadata": None}})),
        ("plex", body({"MediaContainer": {"size": 0, "Metadata": {}}})),
        ("plex", body({"MediaContainer": {"size": "0"}})),
        ("plex", body({"MediaContainer": {"size": False}})),
        ("plex", body({"MediaContainer": {"size": 2, "Metadata": [{}]}})),
        ("plex", body({"MediaContainer": {"size": 0, "Metadata": [{}]}})),
        ("plex", body({"MediaContainer": {"size": 1, "Metadata": ["x"]}})),
        ("jellyfin", down),
        ("jellyfin", status(401)),
        ("jellyfin", html),
        ("jellyfin", body({})),
        ("jellyfin", body({"Items": None})),
        ("jellyfin", body({"Items": []})),
        ("jellyfin", body({"Items": [], "TotalRecordCount": 3})),
        ("emby", body({"Items": []})),
        ("jellyfin", body(None)),
        ("jellyfin", body(["x"])),
        ("jellyfin", body([{}])),
        ("jellyfin", body([{"Id": "s", "NowPlayingItem": "x"}])),
        ("jellyfin", body([{"Id": "s", "NowPlayingItem": []}])),
        ("emby", status(403)),
        ("emby", body([{"Id": "s", "NowPlayingItem": False}])),
    ],
)
async def test_where_mcparr_cannot_tell_it_does_not_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: World,
    kind: str,
    says: Callable[[httpx.Request], httpx.Response],
) -> None:
    world.kind, world.says = kind, says
    rig = server(tmp_path, monkeypatch, instances=[media(kind)])
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert CANNOT_TELL in said(answer), said(answer)
    assert "confirm_token" not in str(answer)
    assert "APPTEXT" not in f"{answer} {everything(rig)}"
    assert world.writes == []


async def test_a_server_that_does_not_answer_in_time_is_one_mcparr_cannot_tell_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    async def never(_: httpx.Request) -> httpx.Response:
        await anyio.sleep(60)
        raise AssertionError

    assert action.MEDIA_SECONDS == 10.0
    monkeypatch.setattr(action, "MEDIA_SECONDS", 0.05)
    world.says = never
    rig = server(tmp_path, monkeypatch)
    async with running(rig, within=20) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert CANNOT_TELL in said(answer)
    assert world.writes == []


async def test_an_address_the_credential_is_not_confirmed_for_gets_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    moved = media("plex", url=f"http://{TIED_HOST}:9999")
    rig = server(tmp_path, monkeypatch, instances=[moved])
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert CANNOT_TELL in said(answer)
    assert world.media == []
    assert world.writes == []


@pytest.mark.parametrize(
    ("ties", "instances", "why"),
    [
        ({NAME: None}, [media("plex")], MISSING),
        ({NAME: "gone"}, [media("plex")], MISSING),
        ({NAME: ""}, [media("plex")], MISSING),
        ({NAME: "TV"}, [media("plex")], MISSING),
        ({NAME: BOX}, [media("plex")], MISSING),
        ({NAME: "tv"}, [], MISSING),
        ({NAME: "tv"}, [media("plex", enabled=False)], DISABLED),
    ],
)
async def test_a_tie_to_no_server_that_can_be_read_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: World,
    ties: dict[str, Any],
    instances: list[dict[str, Any]],
    why: str,
) -> None:
    rig = server(tmp_path, monkeypatch, ties, instances)
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert why in said(answer), said(answer)
    assert "confirm_token" not in str(answer)
    assert world.media == []
    assert world.writes == []


@pytest.mark.parametrize("ties", ["tv", [NAME], {NAME: 3}, {NAME: ["tv"]}, {"a b": "tv"}])
async def test_ties_that_cannot_be_read_restart_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World, ties: Any
) -> None:
    found = config({}, [media("plex")])
    found["writes"]["docker"][BOX]["media_servers"] = ties
    rig = Rig(tmp_path, monkeypatch, config=found, action=RESTART_CONTAINER)
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert "MCParr cannot read writes.docker.box.media_servers" in said(answer), said(answer)
    assert world.log == []


# --- who is read ---------------------------------------------------------------------------------


async def test_a_container_with_no_tie_restarts_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    world.playing = lambda _: [session("plex")]
    rig = server(tmp_path, monkeypatch, {"other": "tv"})
    async with running(rig) as c:
        first = await c.call(ARGUMENTS, name=TOOL)
        done = await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
    assert "before_send" not in first["structuredContent"]
    assert done["isError"] is False, said(done)
    assert world.writes == [RESTART]
    assert world.media == []


@pytest.mark.parametrize(
    "lists",
    [{"restartable": ["other"], "safe_to_bounce": []}, {"essential": [NAME]}],
)
async def test_a_container_that_is_refused_anyway_reads_no_media_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World, lists: dict[str, Any]
) -> None:
    rig = server(tmp_path, monkeypatch, **lists)
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert answer["isError"] is True
    assert world.media == []


async def test_a_database_is_refused_before_its_media_server_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    world.found["Config"]["Image"] = "example/postgres:1"
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert "known database" in said(answer)
    assert world.media == []


async def test_only_the_tied_server_is_read_and_its_key_is_shown_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = server(tmp_path, monkeypatch, instances=[media("plex"), spare()])
    async with running(rig) as c:
        first = await c.call(ARGUMENTS, name=TOOL)
        done = await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
        world.says = status(401)
        again = await c.call(ARGUMENTS, name=TOOL)
    assert {r.url.host for r in world.media} == {TIED_HOST}
    for request in world.media:
        assert request.headers["x-plex-token"] == TIED_KEY
        assert OTHER_KEY not in str(request.headers)
    shown = f"{first} {done} {again} {everything(rig)} {caplog.text}"
    assert TIED_KEY not in shown
    assert OTHER_KEY not in shown


async def test_the_tie_is_read_with_the_sessions_tool_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    found = config({NAME: "tv"}, [media("plex")])
    found["tools"] = {"default": "disabled"}
    world.playing = lambda _: [session("plex")]
    rig = Rig(tmp_path, monkeypatch, config=found, action=RESTART_CONTAINER)
    async with running(rig) as c:
        answer = await c.call(ARGUMENTS, name=TOOL)
    assert PLAYING_ONE in said(answer)


# --- the second look -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("then", "why"),
    [(from_read(2, [session("plex", paused=True)]), PLAYING_ONE), (None, CANNOT_TELL)],
)
async def test_a_code_does_not_restart_what_plays_since_the_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: World,
    then: Callable[[int], Any] | None,
    why: str,
) -> None:
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        first = await c.call(ARGUMENTS, name=TOOL)
        if then is None:
            world.says = down
        else:
            world.playing = then
        answer = await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
    assert answer["isError"] is True
    assert why in said(answer)
    assert "A pause may apply" not in said(answer)
    assert world.writes == []


async def after_three(rig: Rig, world: World, spoil: Callable[[], None]) -> dict[str, Any]:
    """Three restarts that are refused after their code, then the next preview."""
    async with running(rig) as c:
        for _ in range(3):
            world.says, world.playing = None, lambda number: []
            first = await c.call(ARGUMENTS, name=TOOL)
            assert "confirm_token" in str(first), said(first)
            spoil()
            await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
        world.says, world.playing = None, lambda number: []
        return await c.call(ARGUMENTS, name=TOOL)


async def test_refused_because_it_plays_pauses_no_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    rig = server(tmp_path, monkeypatch)

    def spoil() -> None:
        world.playing = lambda _: [session("plex")]

    last = await after_three(rig, world, spoil)
    assert "confirm_token" in str(last), said(last)
    assert details(rig) == ["voided; playing"] * 3


async def test_cannot_tell_after_a_yes_still_counts_as_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    rig = server(tmp_path, monkeypatch)

    def spoil() -> None:
        world.says = down

    last = await after_three(rig, world, spoil)
    assert "a pause for this tool" in said(last), said(last)
    assert details(rig)[:3] == ["after_token"] * 3


# --- a person ------------------------------------------------------------------------------------


def text(result: types.CallToolResult) -> str:
    return heard(result)


async def test_a_person_is_not_asked_while_something_plays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    world.playing = lambda _: [session("plex")]
    rig = server(tmp_path, monkeypatch, person=True)
    person = Person()
    async with serving(rig) as served, served.client(person) as client:
        answer = await client.call_tool(TOOL, dict(ARGUMENTS))
    assert PLAYING_ONE in text(answer)
    assert person.asked == []
    assert world.writes == []


async def test_a_yes_does_not_restart_what_plays_since_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    rig = server(tmp_path, monkeypatch, person=True)

    async def starts() -> None:
        world.playing = lambda _: [session("plex")]

    person = Person(meanwhile=starts)
    async with serving(rig) as served, served.client(person) as client:
        answer = await client.call_tool(TOOL, dict(ARGUMENTS))
    assert "Nothing was playing on its media server" in person.asked[0]
    assert PLAYING_ONE in text(answer), text(answer)
    assert "A pause may apply" not in text(answer)
    assert world.writes == []
    assert details(rig) == ["voided; playing"]
    assert ends(rig) == []


# --- what no tool says ---------------------------------------------------------------------------


async def test_no_tool_says_what_is_tied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    rig = server(tmp_path, monkeypatch, {"ghost-box": "elsewhere"})
    async with running(rig) as c:
        health = await c.call({}, name="stack_health")
    assert "ghost-box" not in str(health)
    assert "elsewhere" not in str(health)
