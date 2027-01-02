"""``qbittorrent_set_category`` and ``qbittorrent_change_tags``: what they read, the bytes they
send and everything they refuse.

The fake qBittorrent does what qBittorrent's own handlers do with a request, the dangerous parts
included: an unknown hash answers 200, and ``removeTags`` with no ``tags`` removes every tag. It
is built in the shapes of 4.6.7, 5.0, 5.1, 5.2 and 5.3, and it keeps every request."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import gc
import json
import re
import threading
import weakref
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import anyio
import httpx
import pytest
from pydantic import BaseModel, ValidationError

from mcparr import download_code
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds import KINDS
from mcparr.kinds import torrents as tq
from mcparr.kinds.common import text
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.login import LoginGate
from mcparr.outbound.rules import RequestList, RequestNotAllowed
from mcparr.safety import masker
from mcparr.safety.masker import call_declared, declare_for_call, declaring
from mcparr.safety.redact import HeldSecrets
from mcparr.safety.unfence import unfence_name
from mcparr.service import McpService, build_action_registry
from mcparr.token_watch import TokenWatch
from mcparr.tokens import make_token, set_token_tier
from mcparr.writes.actions import qbittorrent as action
from mcparr.writes.actions.qbittorrent import (
    CHANGE_TAGS,
    SET_CATEGORY,
    ChangeTagsInput,
    SetCategoryInput,
)
from mcparr.writes.classes import ActionClass, Confirmer, PersonReason, Privacy, Tier
from mcparr.writes.settings import Restarts, Tags, resolve
from mcparr.writes.spec import (
    ActionSpec,
    Change,
    MediaServer,
    Outcome,
    Plan,
    PlanRefused,
    Target,
    WriteSender,
)
from mcparr.writes.wclient import WriteClient, WriteNotSent, WriteRefused
from mcparr.writes.wrules import WriteList, build_write_request
from writes.action_fixtures import register
from writes.person_rig import CLIENT, Hanging, Person, serving
from writes.preview_rig import Rig, code_of, said
from writes.test_person_ends import expire, until

pytestmark = pytest.mark.anyio

SECRET = b"fake-install-secret-0000"
BASE = "http://192.0.2.20:8080/qbt"
INSTANCE = "qbit-main"
CREDENTIALS = {"username": "fake-user", "password": "fake-password-0000"}
HASH = "a1" * 20
V1 = "b2" * 20
V2 = "a1" * 32
OTHER = "c3" * 20

LOGIN = ("POST", "/qbt/api/v2/auth/login")
VERSION = ("GET", "/qbt/api/v2/app/version")
INFO = ("GET", "/qbt/api/v2/torrents/info")
CATEGORIES = ("GET", "/qbt/api/v2/torrents/categories")
COUNT = ("GET", "/qbt/api/v2/torrents/count")
TAGS = ("GET", "/qbt/api/v2/torrents/tags")
SET = ("POST", "/qbt/api/v2/torrents/setCategory")
ADD = ("POST", "/qbt/api/v2/torrents/addTags")
REMOVE = ("POST", "/qbt/api/v2/torrents/removeTags")
ALLOWED = {LOGIN, VERSION, INFO, CATEGORIES, TAGS, SET, ADD, REMOVE}
INFO_QUERY = "sort=added_on&reverse=true"

VERSIONS = ("v4.6.7", "v5.0.5", "v5.1.4", "v5.2.0", "v5.3.2")
OWNER_TAGS = frozenset({"reviewed", "keep", "two words", "old"})


def code(identifier: str = HASH) -> str:
    with download_code.deriving(SECRET):
        found = download_code.code(identifier)
    assert found is not None
    return found


def number(version: str) -> tuple[int, int]:
    major, minor = version.lstrip("v").split(".")[:2]
    return int(major), int(minor)


def torrent(version: str, **changed: Any) -> dict[str, Any]:
    """A torrent as ``torrents/info`` of ``version`` gives it: a hybrid one, manual, public."""
    found: dict[str, Any] = {
        "name": "Made.Up.Lighthouse.S01.1080p-EXAMPLE",
        "hash": HASH,
        "infohash_v1": V1,
        "infohash_v2": V2,
        "category": "tv",
        "tags": "keep, old",
        "auto_tmm": False,
        "tracker": "https://tracker.example.org/announce",
        "ratio_limit": -2,
        "seeding_time_limit": -2,
        "inactive_seeding_time_limit": -2,
        "save_path": "/downloads/tv",
    }
    if number(version) >= (5, 0):
        found.update(private=False, has_metadata=True)
    if number(version) >= (5, 2):
        found["share_limit_action"] = "Default"
    if number(version) >= (5, 3):
        found["share_limits_mode"] = "Default"
    return {**found, **changed}


def category(version: str, name: str, **limits: Any) -> dict[str, Any]:
    found: dict[str, Any] = {"name": name, "savePath": f"/downloads/{name}"}
    if number(version) >= (5, 2):
        found.update(
            download_path=None,
            ratio_limit=-2,
            seeding_time_limit=-2,
            inactive_seeding_time_limit=-2,
            share_limit_action="Default",
        )
    if number(version) >= (5, 3):
        found["share_limits_mode"] = "Default"
    return {**found, **limits}


Fault = Callable[[httpx.Request], Awaitable[httpx.Response]]


def answer(status: int, content: bytes = b"") -> Fault:
    async def fault(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=content)

    return fault


def cut(error: type[httpx.RequestError]) -> Fault:
    async def fault(request: httpx.Request) -> httpx.Response:
        raise error("fake: dropped", request=request)

    return fault


FAKES: list[FakeQbit] = []


@pytest.fixture(autouse=True)
def _only_the_named_requests() -> Iterator[None]:
    """No test of this module may see another method or path reach a fake, a query but the
    list's own, or a header that would make qBittorrent check where a POST comes from."""
    FAKES.clear()
    yield
    for app in FAKES:
        assert set(app.log) <= ALLOWED
        assert set(app.queries) <= {"", INFO_QUERY}
        for headers in app.headers:
            assert not {"origin", "referer", "sec-fetch-site"} & set(headers)


class FakeQbit:
    def __init__(self, version: str = "v5.3.2", **changed: Any) -> None:
        self.version = version
        self.torrents = [torrent(version, **changed), torrent(version, hash=OTHER, name="Other")]
        self.categories = {
            name: category(version, name) for name in ("tv", "movies", "tv/4k", "a b")
        }
        self.tags = ["keep", "old", "reviewed"]
        self.log: list[tuple[str, str]] = []
        self.queries: list[str] = []
        self.headers: list[list[str]] = []
        self.bodies: list[bytes] = []
        self.faults: dict[tuple[str, str, int], Fault] = {}
        self.stores = True
        FAKES.append(self)

    @property
    def torrent(self) -> dict[str, Any]:
        return self.torrents[0]

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.log if call in (SET, ADD, REMOVE)]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        call = (request.method, request.url.path)
        self.log.append(call)
        self.queries.append(request.url.query.decode())
        self.headers.append([name.lower() for name in request.headers])
        if call != LOGIN:
            assert request.headers["cookie"] == "SID=fake-session-0000"
        if call in (SET, ADD, REMOVE):
            self.bodies.append(request.content)
        fault = self.faults.get((*call, self.log.count(call)))
        if fault is not None:
            return await fault(request)
        if call == LOGIN:
            return httpx.Response(
                200, content=b"Ok.", headers={"set-cookie": "SID=fake-session-0000; path=/"}
            )
        if call == VERSION:
            return httpx.Response(200, content=self.version.encode())
        if call == INFO:
            return httpx.Response(200, content=json.dumps(self.torrents).encode())
        if call == COUNT:  # the torrent list's own, never an action's
            return httpx.Response(200, content=str(len(self.torrents)).encode())
        if call == CATEGORIES:
            return httpx.Response(200, content=json.dumps(self.categories).encode())
        if call == TAGS:
            return httpx.Response(200, content=json.dumps(self.tags).encode())
        return self._change(call, dict(parse_qsl(request.content.decode(), True)))

    def _change(self, call: tuple[str, str], form: dict[str, str]) -> httpx.Response:
        wanted = form["hashes"].split("|")
        found = [t for t in self.torrents if wanted == ["all"] or t["hash"] in wanted]
        for item in found:
            if call == SET:
                if form["category"] and form["category"] not in self.categories:
                    return httpx.Response(409, content=b"Incorrect category name")
                if self.stores:
                    item["category"] = form["category"]
                continue
            tags = action._split(item["tags"])
            named = action._split(form.get("tags", ""))
            if call == ADD:
                tags += [t for t in named if t not in tags]
                self.tags += [t for t in named if t not in self.tags]
            else:
                # As qBittorrent does it: no tags named removes every one.
                tags = [t for t in tags if t not in named] if named else []
            if self.stores:
                item["tags"] = ", ".join(tags)
        return httpx.Response(200)


class Context:
    """What the harness gives ``plan`` and ``apply``."""

    def __init__(
        self,
        app: FakeQbit,
        spec: ActionSpec,
        planned: Plan | None = None,
        *,
        names: tuple[str, ...] = (INSTANCE,),
        tags: Tags | None = None,
    ) -> None:
        self.app = app
        self.names = list(names)
        self.settings = Tags(allowed=OWNER_TAGS) if tags is None else tags
        self.sender: WriteClient | None = None
        kind = KINDS["qbittorrent"]
        assert kind.request_list is not None
        self.request_list = kind.request_list
        self.reads = RequestList(
            "qbittorrent",
            tuple(kind.request_list.rule(name) for name in ("login", *spec.plan_reads)),
        )
        if planned is not None:
            assert spec.expected is not None
            self.sender = WriteClient(
                INSTANCE,
                BASE,
                WriteList("qbittorrent", spec.write_rules),  # type: ignore[arg-type]
                check=lambda: None,
                expected=spec.expected(planned),
                request_list=kind.request_list,
                login=self._gate(),
                transport=httpx.MockTransport(app),
            )

    def _gate(self) -> LoginGate:
        form = KINDS["qbittorrent"].login
        assert form is not None
        return LoginGate(
            form, CREDENTIALS, is_rejected=lambda: False, record_rejection=lambda: None
        )

    def instances(self, kind: str) -> list[str]:
        return self.names if kind == "qbittorrent" else []

    def friendly_names(self, kind: str) -> dict[str, str]:
        return {}

    def client(self, instance: str) -> ServiceClient:
        assert instance in self.names
        return ServiceClient(
            instance,
            BASE,
            self.reads,
            login=self._gate(),
            transport=httpx.MockTransport(self.app),
        )

    def options(self, instance: str) -> BaseModel:
        return KINDS["qbittorrent"].schema.options()

    def tags(self, instance: str) -> Tags:
        return self.settings

    def restarts(self, instance: str) -> Restarts:
        return Restarts()

    def media_server(self, container: str) -> MediaServer:
        return MediaServer()

    def other_instances(self, kind: str) -> list[str]:
        return []

    def other_client(self, instance: str) -> ServiceClient:
        raise AssertionError("this action reads no other app")

    def writer(self, instance: str) -> WriteSender:
        assert instance == INSTANCE
        assert self.sender is not None
        return self.sender


@contextlib.contextmanager
def in_a_call() -> Iterator[None]:
    """A call, as the harness makes one, for what a plan declares: the test's own where it made
    one."""
    if masker._CALL_VALUES.get() is None:
        with declaring():
            yield
    else:
        yield


async def plan_category(app: FakeQbit, to: str = "movies", **more: Any) -> Plan:
    arguments = SetCategoryInput(**{"download": code(), "category": to, **more})
    # A call, as the harness makes one: the plan declares what it read for it.
    with download_code.deriving(SECRET), in_a_call():
        return await action.plan_category(Context(app, SET_CATEGORY), arguments)


async def plan_tags(
    app: FakeQbit,
    tags: list[str],
    change: str = "add",
    *,
    settings: Tags | None = None,
    **more: Any,
) -> Plan:
    values = {"download": code(), "change": change, "tags": tags, **more}
    context = Context(app, CHANGE_TAGS, tags=settings)
    with download_code.deriving(SECRET), in_a_call():
        return await action.plan_tags(context, ChangeTagsInput(**values))


async def apply(app: FakeQbit, plan: Plan) -> Any:
    spec = SET_CATEGORY if plan.changes[0].field == "category" else CHANGE_TAGS
    with download_code.deriving(SECRET), in_a_call():
        return await spec.apply(Context(app, spec, plan), plan)


async def refusal(planning: Awaitable[Plan], app: FakeQbit) -> str:
    with pytest.raises(PlanRefused) as caught:
        await planning
    assert app.writes == []
    assert HASH not in caught.value.message
    return caught.value.code


# --- what the actions are -----------------------------------------------------------------------


@pytest.mark.parametrize("spec", [SET_CATEGORY, CHANGE_TAGS], ids=lambda s: s.name)
def test_what_the_spec_says(spec: ActionSpec) -> None:
    assert spec.cls is ActionClass.LOCAL
    assert spec.effects == frozenset()
    assert spec.targets_torrent
    assert spec.confirmed_by is Confirmer.PERSON
    assert spec.owner_may_delegate
    assert spec.input_schema["additionalProperties"] is False
    assert "hash" not in spec.input_schema["properties"]
    assert PersonReason.PRIVATE_TRACKER in spec.may_ask
    assert PersonReason.UNKNOWN_TRACKER in spec.may_ask
    assert "app/preferences" not in str(spec.plan_reads)


def test_the_registry_takes_them(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, SET_CATEGORY, CHANGE_TAGS)
    registry = build_action_registry(KINDS, frozenset(), writes_enabled=True)
    assert registry.names == {"qbittorrent_set_category", "qbittorrent_change_tags"}
    assert CHANGE_TAGS.plan_reasons == {PersonReason.NEW_NAME}


@pytest.mark.parametrize(
    ("model", "changed"),
    [
        (SetCategoryInput, {"download": HASH}),
        (SetCategoryInput, {"download": "all"}),
        (SetCategoryInput, {"download": "x" + code()}),
        (SetCategoryInput, {"category": ""}),
        (SetCategoryInput, {"category": "c" * 101}),
        (SetCategoryInput, {"hash": HASH}),
        (ChangeTagsInput, {"tags": []}),
        (ChangeTagsInput, {"tags": [""]}),
        (ChangeTagsInput, {"tags": [f"t{i}" for i in range(11)]}),
        (ChangeTagsInput, {"tags": ["t" * 65]}),
        (ChangeTagsInput, {"tags": "keep"}),
        (ChangeTagsInput, {"change": "set"}),
    ],
    ids=repr,
)
def test_arguments_they_do_not_take(model: type, changed: dict[str, Any]) -> None:
    good: dict[str, Any] = {"download": code(), "category": "tv"}
    if model is ChangeTagsInput:
        good = {"download": code(), "change": "add", "tags": ["keep"]}
    with pytest.raises(ValidationError):
        model(**{**good, **changed})


# --- the request list and the write rules -------------------------------------------------------


def test_the_read_list_gained_the_tag_names_alone() -> None:
    listed = KINDS["qbittorrent"].request_list
    assert listed is not None
    assert listed.rule("tags").path == "/api/v2/torrents/tags"
    for _, path in (SET, ADD, REMOVE):
        with pytest.raises(RequestNotAllowed):
            listed.match(httpx.Request("POST", f"{BASE}{path.removeprefix('/qbt')}"), "/qbt")


BAD_HASHES = ["all", f"{HASH}|{OTHER}", "a1" * 32, HASH.upper(), "*", "", "a1" * 19]


@pytest.mark.parametrize(
    "body",
    [
        *({"hashes": h, "category": "tv"} for h in BAD_HASHES),
        {"hashes": HASH, "category": ""},
        {"hashes": HASH, "category": "all"},
        {"hashes": HASH},
        {"category": "tv"},
        {"hashes": HASH, "category": "tv", "deleteFiles": "true"},
    ],
    ids=repr,
)
def test_the_category_rule_takes_nothing_else(body: dict[str, Any]) -> None:
    writes = WriteList("qbittorrent", (action.SET_CATEGORY_RULE,))
    with pytest.raises(RequestNotAllowed):
        build_write_request(writes, action.SET_CATEGORY_RULE.name, BASE, body=body)


@pytest.mark.parametrize("rule", [action.ADD_TAGS_RULE, action.REMOVE_TAGS_RULE], ids=str)
@pytest.mark.parametrize(
    "body",
    [
        *({"hashes": h, "tags": ["keep"]} for h in BAD_HASHES),
        {"hashes": HASH},
        {"hashes": HASH, "tags": []},
        {"hashes": HASH, "tags": ""},
        {"hashes": HASH, "tags": [""]},
        {"hashes": HASH, "tags": [" "]},
        {"hashes": HASH, "tags": [","]},
        {"hashes": HASH, "tags": ["a,b"]},
        {"hashes": HASH, "tags": [" keep"]},
        {"hashes": HASH, "tags": ["all"]},
        {"hashes": HASH, "tags": ["keep", "\u200b"]},
        {"hashes": HASH, "tags": [f"t{i}" for i in range(11)]},
        {"hashes": HASH, "tags": "keep"},
        {"tags": ["keep"]},
    ],
    ids=repr,
)
def test_no_tag_request_can_be_built_without_tags(rule: Any, body: dict[str, Any]) -> None:
    """An empty ``tags`` removes every tag of the torrent."""
    with pytest.raises(RequestNotAllowed):
        build_write_request(WriteList("qbittorrent", (rule,)), rule.name, BASE, body=body)


# --- the bytes ----------------------------------------------------------------------------------


@pytest.mark.parametrize("version", VERSIONS)
async def test_the_category_bytes(version: str) -> None:
    app = FakeQbit(version)
    plan = await plan_category(app, "a b")
    assert plan.changes == (Change("category", "tv", "a b"),)
    result = await apply(app, plan)
    assert result.outcome is Outcome.APPLIED
    assert app.bodies == [f"hashes={HASH}&category=a+b".encode()]
    reads = [LOGIN, VERSION, INFO, CATEGORIES]
    assert app.log == [*reads, LOGIN, SET, LOGIN, INFO]
    assert app.torrent["category"] == "a b"
    assert app.torrents[1]["category"] == "tv"


@pytest.mark.parametrize("version", VERSIONS)
async def test_the_tag_bytes(version: str) -> None:
    app = FakeQbit(version)
    plan = await plan_tags(app, ["two words", "keep", "reviewed"])
    assert plan.changes == (
        Change("tags", ("keep", "old"), ("keep", "old", "two words", "reviewed")),
    )
    assert (await apply(app, plan)).outcome is Outcome.APPLIED
    # Only the ones the torrent lacked.
    assert app.bodies == [f"hashes={HASH}&tags=two+words%2Creviewed".encode()]
    assert app.log == [LOGIN, VERSION, INFO, TAGS, LOGIN, ADD, LOGIN, INFO]

    plan = await plan_tags(
        app, ["old", "not-there"], "remove", settings=Tags(allowed=frozenset({"old", "not-there"}))
    )
    assert (await apply(app, plan)).outcome is Outcome.APPLIED
    assert app.bodies[-1] == f"hashes={HASH}&tags=old".encode()
    assert app.torrent["tags"] == "keep, two words, reviewed"
    assert app.torrents[1]["tags"] == "keep, old"


async def test_removing_the_last_tag_names_it() -> None:
    app = FakeQbit(tags="old")
    plan = await plan_tags(app, ["old"], "remove")
    assert (await apply(app, plan)).outcome is Outcome.APPLIED
    assert app.bodies == [f"hashes={HASH}&tags=old".encode()]
    assert app.torrent["tags"] == ""


# --- which torrent ------------------------------------------------------------------------------


async def test_a_hybrid_torrent_is_sent_under_its_hash_and_not_its_v1_hash() -> None:
    app = FakeQbit()
    assert (await apply(app, await plan_category(app))).outcome is Outcome.APPLIED
    assert app.bodies == [f"hashes={HASH}&category=movies".encode()]
    # The code of the v1 info-hash names no torrent: qBittorrent would answer 200 and do nothing.
    assert await refusal(plan_category(app := FakeQbit(), download=code(V1)), app) == "not_found"


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ({"hash": "a1" * 32}, "unexpected_answer"),
        ({"hash": HASH.upper()}, "unexpected_answer"),
        ({"name": None}, "unexpected_answer"),
        ({"category": None}, "unexpected_answer"),
        ({"tags": None}, "unexpected_answer"),
    ],
    ids=repr,
)
async def test_a_torrent_that_is_not_as_expected(changed: dict[str, Any], expected: str) -> None:
    app = FakeQbit(**changed)
    wanted = changed.get("hash", HASH)
    assert await refusal(plan_category(app, download=code(wanted)), app) == expected


async def test_two_entries_with_one_hash_are_refused() -> None:
    app = FakeQbit()
    app.torrents.append(copy.deepcopy(app.torrent))
    assert await refusal(plan_category(app), app) == "unexpected_answer"


async def test_a_list_of_something_else_is_not_an_empty_list() -> None:
    app = FakeQbit()
    app.faults[(*INFO, 1)] = answer(200, b'[1, "two"]')
    assert await refusal(plan_category(app), app) == "unexpected_answer"


@pytest.mark.parametrize(
    ("version", "changed", "privacy"),
    [
        ("v5.3.2", {}, Privacy.PUBLIC),
        ("v5.0.5", {"private": True}, Privacy.PRIVATE),
        ("v5.3.2", {"private": None}, Privacy.UNKNOWN),
        ("v5.3.2", {"private": None, "has_metadata": False}, Privacy.UNKNOWN),
        ("v5.3.2", {"has_metadata": False}, Privacy.UNKNOWN),
        ("v5.3.2", {"private": 0}, Privacy.UNKNOWN),
        ("v4.6.7", {}, Privacy.UNKNOWN),
        ("v4.6.7", {"is_private": False}, Privacy.UNKNOWN),
    ],
    ids=repr,
)
async def test_privacy(version: str, changed: dict[str, Any], privacy: Privacy) -> None:
    app = FakeQbit(version, **changed)
    assert (await plan_category(app)).privacy is privacy
    assert (await plan_tags(app, ["reviewed"])).privacy is privacy


@pytest.mark.parametrize("version", ["v4.5.5", "v4.6.6", "v5.4.0", "v6.0.0", "v5.3.0rc1", "", "x"])
async def test_a_version_that_was_not_read_is_refused(version: str) -> None:
    app = FakeQbit()
    app.version = version
    assert await refusal(plan_category(app), app) == "unknown_version"
    assert await refusal(plan_tags(app, ["reviewed"]), app) == "unknown_version"


# --- the category -------------------------------------------------------------------------------


@pytest.mark.parametrize("auto", [True, None, 0, "false"], ids=repr)
@pytest.mark.parametrize("version", VERSIONS)
async def test_a_torrent_that_could_move_is_refused(version: str, auto: object) -> None:
    app = FakeQbit(version, auto_tmm=auto)
    assert await refusal(plan_category(app), app) == "auto_tmm"
    del app.torrent["auto_tmm"]
    assert await refusal(plan_category(app), app) == "auto_tmm"


@pytest.mark.parametrize("name", ["nothing", "TV", "tv ", " movies", "tv/4K"])
async def test_only_an_existing_category_by_its_exact_name(name: str) -> None:
    app = FakeQbit()
    assert await refusal(plan_category(app, name), app) == "no_category"


@pytest.mark.parametrize("name", ["all", "ALL", "new*"])
async def test_a_category_mcparr_never_sends(name: str) -> None:
    app = FakeQbit()
    app.categories[name] = category(app.version, name)
    assert await refusal(plan_category(app, name), app) == "category_name"


async def test_the_category_it_has_is_no_change() -> None:
    app = FakeQbit(auto_tmm=True)
    plan = await plan_category(app, "tv")
    assert plan.no_change
    assert plan.changes == ()


async def test_a_torrent_without_a_category() -> None:
    app = FakeQbit(category="")
    plan = await plan_category(app)
    assert plan.changes == (Change("category", None, "movies"),)
    assert (await apply(app, plan)).outcome is Outcome.APPLIED


LIMITS = [
    {"ratio_limit": 1.5},
    {"ratio_limit": -1},
    {"seeding_time_limit": 60},
    {"inactive_seeding_time_limit": 0},
    {"share_limit_action": "RemoveWithContent"},
    {"share_limit_action": "Stop"},
]


@pytest.mark.parametrize("limits", [*LIMITS, {"share_limits_mode": "MatchAll"}], ids=repr)
@pytest.mark.parametrize("where", ["movies", "tv", "parent"])
async def test_other_share_limits_are_refused(limits: dict[str, Any], where: str) -> None:
    """In the new category, in the one it leaves, or in a parent of the new one."""
    app = FakeQbit("v5.3.2")
    to = "movies"
    if where == "parent":
        app.categories["movies/old"] = category(app.version, "movies/old")
        to = "movies/old"
        app.categories["movies"].update(limits)
    else:
        app.categories[where].update(limits)
    assert await refusal(plan_category(app, to), app) == "share_limits"


@pytest.mark.parametrize("limits", LIMITS, ids=repr)
async def test_other_share_limits_are_refused_on_5_2(limits: dict[str, Any]) -> None:
    app = FakeQbit("v5.2.0")
    app.categories["movies"].update(limits)
    assert await refusal(plan_category(app), app) == "share_limits"


@pytest.mark.parametrize("version", ["v5.2.0", "v5.3.2"])
async def test_the_same_limits_in_both_are_no_other_limits(version: str) -> None:
    app = FakeQbit(version)
    same = {"ratio_limit": 2.0, "share_limit_action": "RemoveWithContent"}
    app.categories["tv"].update(same)
    app.categories["movies"].update({**same, "ratio_limit": 2})
    assert (await apply(app, await plan_category(app))).outcome is Outcome.APPLIED


async def test_a_category_takes_its_parents_limits() -> None:
    app = FakeQbit()
    app.categories["tv"].update(share_limit_action="Remove")
    # tv/4k has none of its own, so it takes tv's: nothing changes for the torrent.
    assert (await plan_category(app, "tv/4k")).changes


@pytest.mark.parametrize(
    "own",
    [
        {"ratio_limit": 2.0},
        {"seeding_time_limit": -1},
        {"share_limit_action": "Stop"},
    ],
    ids=repr,
)
async def test_a_limit_the_torrent_sets_itself_does_not_come_from_the_category(
    own: dict[str, Any],
) -> None:
    app = FakeQbit("v5.3.2", **own)
    app.categories["movies"].update({key: v for key, v in own.items()} | {})
    other = {"ratio_limit": 9.0, "seeding_time_limit": 5, "share_limit_action": "Remove"}
    app.categories["movies"].update({key: other[key] for key in own})
    assert (await plan_category(app)).changes


@pytest.mark.parametrize(
    "spoil",
    [
        lambda app: app.categories["movies"].update(upload_limit_of_a_later_release=5),
        lambda app: app.categories["tv"].update(another=None),
        lambda app: app.categories["movies"].pop("ratio_limit"),
        lambda app: app.categories["movies"].pop("share_limit_action"),
        lambda app: app.categories["movies"].pop("share_limits_mode"),
        lambda app: app.categories["movies"].update(ratio_limit="2"),
        lambda app: app.categories["movies"].update(ratio_limit=True),
        lambda app: app.categories["movies"].update(seeding_time_limit=1.5),
        lambda app: app.categories["movies"].update(share_limit_action="Explode"),
        lambda app: app.categories["movies"].update(share_limits_mode=1),
        lambda app: app.torrent.pop("ratio_limit"),
        lambda app: app.torrent.pop("share_limit_action"),
        lambda app: app.torrent.pop("share_limits_mode"),
        lambda app: app.torrent.update(inactive_seeding_time_limit=None),
        lambda app: app.categories.pop("tv"),
    ],
)
async def test_what_cannot_be_told_is_refused(spoil: Callable[[FakeQbit], object]) -> None:
    app = FakeQbit("v5.3.2")
    spoil(app)
    assert await refusal(plan_category(app), app) == "share_limits_unknown"


@pytest.mark.parametrize(
    "spoil",
    [
        lambda app: app.categories["movies"].update(ratio_limit=-2),
        lambda app: app.categories["tv"].update(share_limit_action="Default"),
        lambda app: app.torrent.update(share_limit_action="Default"),
        lambda app: app.torrent.update(share_limits_mode="Default"),
    ],
)
async def test_an_old_version_that_reports_limits_is_refused(
    spoil: Callable[[FakeQbit], object],
) -> None:
    app = FakeQbit("v5.1.4")
    spoil(app)
    assert await refusal(plan_category(app), app) == "share_limits_unknown"


async def test_a_5_2_with_a_mode_must_have_it_everywhere() -> None:
    app = FakeQbit("v5.2.0", share_limits_mode="Default")
    assert await refusal(plan_category(app), app) == "share_limits_unknown"


@pytest.mark.parametrize("content", [b"[]", b"not json", b'{"movies": 1}', b'{"a":1,"a":1}'])
async def test_categories_that_are_not_as_expected(content: bytes) -> None:
    app = FakeQbit()
    app.faults[(*CATEGORIES, 1)] = answer(200, content)
    with pytest.raises(PlanRefused):
        await plan_category(app)
    assert app.writes == []


# --- the tags -----------------------------------------------------------------------------------


async def test_a_new_tag_needs_a_person_and_a_known_one_does_not() -> None:
    app = FakeQbit()
    assert (await plan_tags(app, ["reviewed"])).person_reasons == frozenset()
    made = await plan_tags(app, ["reviewed", "two words"])
    assert made.person_reasons == {PersonReason.NEW_NAME}
    assert (await plan_tags(app, ["old"], "remove")).person_reasons == frozenset()
    # Another letter case is another tag to qBittorrent.
    settings = Tags(allowed=frozenset({"Reviewed"}))
    other = await plan_tags(app, ["Reviewed"], settings=settings)
    assert other.person_reasons == {PersonReason.NEW_NAME}


@pytest.mark.parametrize(("tags", "change"), [(["keep", "old"], "add"), (["reviewed"], "remove")])
async def test_nothing_to_change(tags: list[str], change: str) -> None:
    app = FakeQbit()
    plan = await plan_tags(app, tags, change)
    assert plan.no_change
    assert plan.changes == ()


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (Tags(), "tag_not_allowed"),
        (Tags(allowed=frozenset({"Reviewed"})), "tag_not_allowed"),
        (Tags(allowed=OWNER_TAGS, protected=None), "tags_unread"),
        (Tags(allowed=OWNER_TAGS, protected=frozenset({"reviewed"})), "tag_protected"),
        (Tags(allowed=OWNER_TAGS, protected=frozenset({"REVIEWED"})), "tag_protected"),
    ],
    ids=["none allowed", "other case", "protected unread", "protected", "protected, other case"],
)
@pytest.mark.parametrize("change", ["add", "remove"])
async def test_the_owners_tag_settings_hold_both_ways(
    settings: Tags, expected: str, change: str
) -> None:
    app = FakeQbit(tags="reviewed")
    assert await refusal(plan_tags(app, ["reviewed"], change, settings=settings), app) == expected
    assert app.log == []


@pytest.mark.parametrize(
    ("lists", "place", "names"),
    [
        (
            {"allowed": ["reviewed"], "protected": ["kept", "\u2764\ufe0f"]},
            "writes.tags.protected",
            ("\u2764\\uFE0F",),
        ),
        (
            {"allowed": ["reviewed", "pinned "], "protected": []},
            "writes.tags.allowed",
            ("pinned ",),
        ),
        ({"allowed": ["reviewed"], "protected": "kept"}, "writes.tags.protected", ()),
        ({"allowed": ["reviewed"], "later": []}, "writes.tags", ()),
    ],
    ids=["a protected name", "an allowed name", "not a list", "an unknown key"],
)
async def test_a_refusal_for_an_unread_list_says_which_list_and_which_name(
    lists: dict[str, Any], place: str, names: tuple[str, ...]
) -> None:
    app = FakeQbit()
    settings = resolve({"tags": lists}).tags
    with pytest.raises(PlanRefused) as caught:
        await plan_tags(app, ["other"], settings=settings)
    assert caught.value.code == "tags_unread"
    assert f"cannot read {place}, so no tag is changed" in caught.value.message
    assert "Settings, Changes, or in config.yaml" in caught.value.message
    assert caught.value.names == names
    assert app.log == []


@pytest.mark.parametrize("tag", ["a,b", " a", "a ", "all", "a*", "a\u200bb", "a\tb"])
async def test_a_tag_that_is_never_sent(tag: str) -> None:
    app = FakeQbit()
    settings = Tags(allowed=frozenset({tag}))
    assert await refusal(plan_tags(app, [tag], settings=settings), app) == "tag_name"
    assert app.log == []


@pytest.mark.parametrize("content", [b"{}", b"[1]", b"nope"])
async def test_tag_names_that_are_not_as_expected(content: bytes) -> None:
    app = FakeQbit()
    app.faults[(*TAGS, 1)] = answer(200, content)
    assert await refusal(plan_tags(app, ["reviewed"]), app) == "unexpected_answer"


# --- what is shown ------------------------------------------------------------------------------

# Too short for the masker's own shapes: only the tracker address tells what it is.
PASSKEY = "k3y9qz7m"
PRIVATE_URL = f"https://tracker.example.org/{PASSKEY}/announce"


async def test_the_target_is_the_name_and_the_code() -> None:
    plan = await plan_category(FakeQbit())
    assert plan.target == Target(f"torrent:{code()}", "Made.Up.Lighthouse.S01.1080p-EXAMPLE")


@pytest.mark.parametrize("name", [HASH, f"meta {V1}", V2.upper()])
async def test_a_hash_in_a_name_reads_as_its_code(name: str) -> None:
    plan = await plan_category(FakeQbit(name=name))
    assert all(found not in plan.target.title.lower() for found in (HASH, V1, V2))
    assert "dl-" in plan.target.title


async def test_a_passkey_in_a_name_hides_the_name() -> None:
    app = FakeQbit(tracker=PRIVATE_URL, name=f"Made Up {PASSKEY}")
    assert PASSKEY in str(text("qbittorrent", "torrent.name", app.torrent["name"]))
    plan = await plan_category(app)
    assert PASSKEY not in plan.target.title
    assert PASSKEY not in str(plan.changes)


@pytest.mark.parametrize("where", ["tag", "category", "new category"])
async def test_a_passkey_in_a_tag_or_category_refuses(where: str) -> None:
    app = FakeQbit(tracker=PRIVATE_URL)
    value = f"x {PASSKEY}"
    app.categories[value] = category(app.version, value)
    if where == "tag":
        app.torrent["tags"] = value
        assert await refusal(plan_tags(app, ["reviewed"]), app) == "tracker_value"
        return
    if where == "category":
        app.torrent["category"] = value
    to = value if where == "new category" else "movies"
    assert await refusal(plan_category(app, to), app) == "tracker_value"


@pytest.mark.parametrize("found", [HASH, V1])
async def test_a_hash_in_a_tag_or_category_refuses(found: str) -> None:
    app = FakeQbit(tags=f"seen {found}")
    assert await refusal(plan_tags(app, ["reviewed"]), app) == "tracker_value"
    app = FakeQbit()
    app.categories[found] = category(app.version, found)
    assert await refusal(plan_category(app, found), app) == "tracker_value"


async def test_text_is_not_shown_where_the_tracker_values_cannot_be_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    app = FakeQbit(tracker=PRIVATE_URL)
    # As the torrent list, which then hides every name: no name, no list of names, no change.
    for planning in (plan_category(app), plan_category(app, "nothing"), plan_tags(app, ["keep"])):
        with pytest.raises(PlanRefused) as caught:
            await planning
        assert (caught.value.code, caught.value.names) == ("too_much", ())
    assert app.writes == []


async def test_a_protected_tag_in_another_case_of_the_allowed_one() -> None:
    app = FakeQbit()
    settings = Tags(allowed=frozenset({"Reviewed"}), protected=frozenset({"reviewed"}))
    assert await refusal(plan_tags(app, ["Reviewed"], settings=settings), app) == "tag_protected"


async def test_a_5_3_that_reports_no_limit_mode_at_all_is_refused() -> None:
    app = FakeQbit("v5.3.2")
    for found in (app.torrent, *app.categories.values()):
        del found["share_limits_mode"]
    assert await refusal(plan_category(app), app) == "share_limits_unknown"


async def test_removing_a_tag_leaves_the_one_of_another_case() -> None:
    app = FakeQbit(tags="TV, tv")
    settings = Tags(allowed=frozenset({"TV", "tv", "Tv"}))
    plan = await plan_tags(app, ["TV"], "remove", settings=settings)
    assert plan.changes == (Change("tags", ("TV", "tv"), ("tv",)),)
    assert (await apply(app, plan)).outcome is Outcome.APPLIED
    assert app.bodies == [f"hashes={HASH}&tags=TV".encode()]
    assert app.torrent["tags"] == "tv"
    # A tag the torrent has in another case alone is not one it has.
    assert (await plan_tags(app, ["Tv"], "remove", settings=settings)).no_change
    assert (await plan_tags(app, ["TV"], "add", settings=settings)).changes


async def test_two_cases_of_a_tag_in_one_call_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeQbit()
    rig = QbitRig(tmp_path, monkeypatch, app)
    async with rig.running() as c:
        result = await c.call(tags_call(rig, "keep", "Keep"), name=TAGS_NAME)
    assert result["isError"]
    assert "items that differ only in letter case count as one here" in said(result)
    assert app.log == []


LONG = [280, 300, 320, 500, 520, 990, 1001, 8000]


def buried(length: int) -> str:
    """A value with the passkey at its end, ``length`` characters or a little more before it."""
    return "x " * (length // 2) + PASSKEY


@pytest.mark.parametrize("length", LONG)
async def test_a_passkey_far_into_a_long_value(length: int) -> None:
    long = len(buried(length)) > tq.MAX_NAME
    app = FakeQbit(tracker=PRIVATE_URL, name=buried(length))
    if long:
        assert await refusal(plan_category(app), app) == "too_much"
    else:
        assert PASSKEY not in (await plan_category(app)).target.title
    app = FakeQbit(tracker=PRIVATE_URL, tags=buried(length))
    found = "tag_too_long" if long else "tracker_value"
    assert await refusal(plan_tags(app, ["reviewed"]), app) == found
    app = FakeQbit(tracker=PRIVATE_URL, category=buried(length))
    app.categories[buried(length)] = category(app.version, buried(length))
    found = "too_much" if long else "tracker_value"
    assert await refusal(plan_category(app), app) == found


async def test_a_long_name_that_holds_nothing_is_shown() -> None:
    plan = await plan_category(FakeQbit(tracker=PRIVATE_URL, name="x " * 400))
    assert plan.target.title == "x " * 400


@pytest.mark.parametrize("length", [320, 500, 8000])
@pytest.mark.parametrize("where", ["name", "tag", "category"])
async def test_a_long_value_with_a_passkey_reaches_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    where: str,
    length: int,
) -> None:
    caplog.set_level("DEBUG")
    value = buried(length)
    url = f"https://tracker.example.org/announce?passkey={PASSKEY}"
    # A long tag beside the value, so that the person's question has text to cut.
    app = FakeQbit(tracker=url, tags="old, " + "y " * 200)
    name = SET_NAME
    if where == "name":
        app.torrent["name"] = value
    elif where == "tag":
        app.torrent["tags"] = f"old, {value}"
        name = TAGS_NAME
    else:
        app.torrent["category"] = value
        app.categories[value] = category(app.version, value)
    rig = QbitRig(tmp_path, monkeypatch, app, confirmers={}, hosts=SOCKET)
    arguments = category_call(rig) if name == SET_NAME else tags_call(rig)
    person = Person()
    async with serving(rig) as s, s.client(person) as client:
        result = await client.call_tool(name, arguments)
    kept = [said_result(result), rig.recorded(), caplog.text, *person.asked]
    for found in kept:
        assert PASSKEY not in found
    # A name with the passkey is hidden and the change made. One too long to mask, as a long
    # category, refuses the list, and a tag is refused by itself: with no question.
    long = len(value) > tq.MAX_NAME
    if where == "name" and not long:
        assert rig.rows()
        assert person.asked
        assert app.writes == [SET]
    else:
        said = "tracker address" if not long else "too long"
        assert said in said_result(result)
        assert app.writes == []
        assert person.asked == []


async def test_a_name_too_long_to_mask_changes_nothing() -> None:
    app = FakeQbit(name="x " * 600)
    assert await refusal(plan_category(app), app) == "too_much"


async def test_a_long_tag_says_that_it_is_too_long() -> None:
    app = FakeQbit(tags="x " * 600)
    with pytest.raises(PlanRefused, match="too long for MCParr") as caught:
        await plan_tags(app, ["reviewed"])
    assert caught.value.code == "tag_too_long"


@pytest.mark.parametrize("name", ["renamefiles", "MissingMoviesSearch", "All"])
async def test_a_category_that_no_rule_sends_is_refused_before_a_preview(name: str) -> None:
    app = FakeQbit()
    app.categories[name] = category(app.version, name)
    assert await refusal(plan_category(app, name), app) == "category_name"


async def test_adding_a_tag_that_holds_a_passkey_is_refused() -> None:
    value = f"x {PASSKEY}"
    app = FakeQbit(tracker=PRIVATE_URL)
    settings = Tags(allowed=frozenset({value}))
    assert await refusal(plan_tags(app, [value], settings=settings), app) == "tracker_value"


async def test_removing_a_tag_that_holds_a_passkey_is_refused() -> None:
    value = f"x {PASSKEY}"
    app = FakeQbit(tracker=PRIVATE_URL, tags=f"old, {value}")
    settings = Tags(allowed=frozenset({value}))
    planning = plan_tags(app, [value], "remove", settings=settings)
    assert await refusal(planning, app) == "tracker_value"


@pytest.mark.parametrize("tags", [False, True])
async def test_what_came_meanwhile_and_holds_a_passkey_is_not_told(tags: bool) -> None:
    app = FakeQbit(tracker=PRIVATE_URL)
    app.stores = False
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    app.torrent["tags" if tags else "category"] = f"x {PASSKEY}"
    result = await apply(app, plan)
    assert result.outcome is Outcome.DRIFT
    assert PASSKEY not in str(result.observed)
    assert "(not shown)" in str(result.observed)
    assert PASSKEY in [one.value for one in result.declared]


@pytest.mark.parametrize("tags", [False, True])
async def test_a_torrent_gone_at_the_read_back_is_not_a_success(tags: bool) -> None:
    app = FakeQbit()
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    app.faults[(*INFO, 2)] = answer(200, b"[]")
    result = await apply(app, plan)
    assert result.outcome is Outcome.DRIFT
    assert result.observed == (Change("torrent", "there", "gone"),)


async def test_a_category_of_a_form_that_is_never_sent() -> None:
    app = FakeQbit()
    app.categories["a\tb"] = category(app.version, "a\tb")
    assert await refusal(plan_category(app, "a\tb"), app) == "category_name"


# --- what goes wrong ----------------------------------------------------------------------------


async def test_a_torrent_removed_before_the_send_answers_200_and_is_drift() -> None:
    app = FakeQbit()
    plan = await plan_category(app)
    app.torrents.pop(0)
    result = await apply(app, plan)
    assert result.outcome is Outcome.DRIFT
    assert result.observed == (Change("torrent", "there", "gone"),)


@pytest.mark.parametrize("tags", [False, True])
async def test_a_value_that_did_not_change_is_drift(tags: bool) -> None:
    app = FakeQbit()
    app.stores = False
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    result = await apply(app, plan)
    assert result.outcome is Outcome.DRIFT
    assert len(app.writes) == 1


async def test_a_tag_that_came_meanwhile_is_told() -> None:
    app = FakeQbit()
    plan = await plan_tags(app, ["reviewed"])
    app.torrent["tags"] += ", another"
    result = await apply(app, plan)
    assert result.outcome is Outcome.DRIFT
    assert result.observed == (
        Change("tags", ("keep", "old", "reviewed"), ("keep", "old", "another", "reviewed")),
    )


@pytest.mark.parametrize(
    "fault",
    [answer(500), answer(403), answer(200, b"not json"), cut(httpx.ReadError)],
    ids=["500", "403", "not json", "cut"],
)
@pytest.mark.parametrize("tags", [False, True])
async def test_a_read_back_that_fails_is_unverified(fault: Fault, tags: bool) -> None:
    app = FakeQbit()
    app.faults[(*INFO, 2)] = fault
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    assert (await apply(app, plan)).outcome is Outcome.APPLIED_UNVERIFIED
    assert len(app.writes) == 1


async def test_a_204_is_a_success() -> None:
    app = FakeQbit()

    async def done(_: httpx.Request) -> httpx.Response:
        app.torrent["category"] = "movies"
        return httpx.Response(204)

    app.faults[(*SET, 1)] = done
    assert (await apply(app, await plan_category(app))).outcome is Outcome.APPLIED


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        (cut(httpx.ConnectError), WriteNotSent),
        (answer(400), WriteRefused),
        (answer(401), WriteRefused),
        (answer(403), WriteRefused),
        (answer(409, b"Incorrect category name"), WriteRefused),
    ],
    ids=["unreachable", "400", "401", "403", "409"],
)
@pytest.mark.parametrize("tags", [False, True])
async def test_a_send_that_fails_is_not_sent_again(
    fault: Fault, error: type[ServiceError], tags: bool
) -> None:
    app = FakeQbit()
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    app.faults[(*(ADD if tags else SET), 1)] = fault
    with pytest.raises(error):
        await apply(app, plan)
    assert len(app.writes) == 1
    assert app.log[-1] in (ADD, SET)


LOST = [cut(httpx.ReadError), cut(httpx.ReadTimeout), answer(500)]


@pytest.mark.parametrize("fault", LOST, ids=["cut", "timeout", "500"])
@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize("tags", [False, True])
async def test_a_lost_answer_is_unknown_with_what_was_read(
    fault: Fault, done: bool, tags: bool
) -> None:
    app = FakeQbit()
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    if done:
        app.torrent.update({"tags": "reviewed, keep, old"} if tags else {"category": "movies"})
    app.faults[(*(ADD if tags else SET), 1)] = fault
    result = await apply(app, plan)
    assert result.outcome is Outcome.UNKNOWN
    assert not result.proven
    if tags:
        new = ("keep", "old", "reviewed")
        assert result.observed == (Change("tags", new, new if done else ("keep", "old")),)
    else:
        assert result.observed == (Change("category", "movies", "movies" if done else "tv"),)
    # One send and one read back.
    assert len(app.writes) == 1
    assert app.log[-2:] == [LOGIN, INFO]


@pytest.mark.parametrize(
    ("read", "observed"),
    [
        (answer(200, b"[]"), (Change("torrent", "there", "gone"),)),
        (answer(500), ()),
    ],
    ids=["gone", "unread"],
)
async def test_a_lost_answer_and_no_torrent_to_tell_of(
    read: Fault, observed: tuple[Change, ...]
) -> None:
    app = FakeQbit()
    plan = await plan_category(app)
    app.faults[(*SET, 1)] = cut(httpx.ReadError)
    app.faults[(*INFO, 2)] = read
    result = await apply(app, plan)
    assert (result.outcome, result.observed) == (Outcome.UNKNOWN, observed)


def test_a_plan_with_nothing_clear_to_send_sends_nothing() -> None:
    target = Target("torrent:x", "x")
    facts = {"hash": HASH, "category": "tv", "tags": ["keep"], "change": "add"}
    for changes in (
        (),
        (Change("category", "tv", "tv"),),
        (Change("category", "movies", "a b"),),
        (Change("category", "tv", ""),),
        (Change("auto_tmm", "tv", "movies"),),
    ):
        with pytest.raises(ValueError, match="this plan"):
            action.expected_category(Plan(target, changes, facts))
    for changes in (
        (),
        (Change("tags", ("keep",), ("keep",)),),
        # An add that takes a tag away.
        (Change("tags", ("keep",), ("new",)),),
        (Change("tags", ("keep",), ()),),
        (Change("tags", ("other",), ("other", "new")),),
        (Change("tags", "keep", "new"),),
    ):
        with pytest.raises(ValueError, match="this plan"):
            action.expected_tags(Plan(target, changes, facts))


# --- the whole path -----------------------------------------------------------------------------

SET_NAME, TAGS_NAME = "qbittorrent_set_category", "qbittorrent_change_tags"
URL = "http://192.0.2.20:8080/qbt"
MODEL = {SET_NAME: "model", TAGS_NAME: "model"}
SOCKET = ("127.0.0.1",)


def qbit_document(
    confirmers: dict[str, str], hosts: list[str], allowed: list[str]
) -> dict[str, Any]:
    return {
        "instances": [
            {
                "kind": "qbittorrent",
                "name": INSTANCE,
                "url": URL,
                "credential": {
                    "username": {"env": "QBIT_USER"},
                    "password": {"env": "QBIT_PASSWORD"},
                },
            }
        ],
        "server": {
            "http_transport": {"enabled": True},
            **({"allowed_hosts": hosts} if hosts else {}),
        },
        "writes": {
            "enabled": True,
            "instances": {INSTANCE: {"local": True, "actions": {SET_NAME: True, TAGS_NAME: True}}},
            "confirmers": confirmers,
            "person_clients": [CLIENT],
            "tags": {"allowed": sorted(allowed)},
            "limits": {"cooldown_minutes": 0},
        },
    }


class QbitRig(Rig):
    """The server of :class:`~writes.preview_rig.Rig` over a fake qBittorrent."""

    def __init__(
        self,
        data_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        app: FakeQbit,
        confirmers: dict[str, str] | None = None,
        *,
        hosts: tuple[str, ...] = (),
        allowed: list[str] | None = None,
    ) -> None:
        data_dir.mkdir(exist_ok=True)
        self.data_dir = data_dir
        self.env = {
            "QBIT_USER": CREDENTIALS["username"],
            "QBIT_PASSWORD": CREDENTIALS["password"],
        }
        register(monkeypatch, SET_CATEGORY, CHANGE_TAGS)
        self.write(
            qbit_document(
                MODEL if confirmers is None else confirmers,
                list(hosts),
                sorted(OWNER_TAGS) if allowed is None else allowed,
            )
        )
        self.db = Database(data_dir / "mcparr.db")
        for name in self.env:
            self.db.confirm_binding(f"env:{name}", "http://192.0.2.20:8080")
        self.health = Health()
        self.qbit = app
        self.service = McpService(
            runtime=self.load(create=True),
            kinds=KINDS,
            db=self.db,
            health=self.health,
            transport=httpx.MockTransport(app),
            writes_enabled=True,
        )
        self.values = {"local": make_token(data_dir, "local")}
        set_token_tier(data_dir, "local", Tier.LOCAL)
        self.record()
        assert self.service.harness is not None
        assert self.service.harness.lease.acquire()
        self.watch = TokenWatch(data_dir)
        self.app = HttpApp(
            self.service.server, lambda: self.service.runtime, tokens=lambda: self.watch.current
        )

    def code(self, identifier: str = HASH) -> str:
        with download_code.deriving(self.service.runtime.credentials.install_secret):
            found = download_code.code(identifier)
        assert found is not None
        return found

    def recorded(self) -> str:
        return json.dumps(self.rows(), default=str)


def category_call(rig: QbitRig, **more: Any) -> dict[str, Any]:
    return {"download": rig.code(), "category": "movies", **more}


def tags_call(rig: QbitRig, *tags: str, change: str = "add") -> dict[str, Any]:
    return {"download": rig.code(), "change": change, "tags": list(tags or ("reviewed",))}


def said_result(result: Any) -> str:
    return "\n".join(block.text for block in result.content if block.type == "text")


def no_hash(*answers: str) -> None:
    for said_or_kept in answers:
        for found in (HASH, V1, V2):
            assert found not in said_or_kept.lower()


@pytest.mark.parametrize(("name", "path"), [(SET_NAME, SET), (TAGS_NAME, ADD)])
async def test_a_delegated_yes_on_a_public_torrent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    path: tuple[str, str],
) -> None:
    caplog.set_level("DEBUG")
    app = FakeQbit()
    rig = QbitRig(tmp_path, monkeypatch, app)
    arguments = category_call(rig) if name == SET_NAME else tags_call(rig)
    async with rig.running() as c:
        preview = await c.call(arguments, name=name)
        assert app.writes == []
        confirmed = {**arguments, "confirm_token": code_of(preview)}
        done = await c.call(confirmed, name=name)
        again = await c.call(confirmed, name=name)
    assert preview["structuredContent"]["status"] == "preview"
    assert done["structuredContent"]["status"] == "applied", said(done)
    assert again["structuredContent"]["replayed"] is True
    assert app.writes == [path]
    no_hash(said(preview), said(done), said(again), rig.recorded(), caplog.text)
    no_hash(json.dumps([preview, done, again]))


@pytest.mark.parametrize("name", [SET_NAME, TAGS_NAME])
@pytest.mark.parametrize(
    ("version", "changed", "reason"),
    [
        ("v5.3.2", {}, None),
        ("v5.3.2", {"private": True}, "private tracker"),
        ("v5.3.2", {"private": None, "has_metadata": False}, "can't tell"),
        ("v4.6.7", {}, "can't tell"),
    ],
    ids=["public", "private", "no metadata", "4.6.7"],
)
async def test_a_persons_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version: str,
    changed: dict[str, Any],
    reason: str | None,
) -> None:
    """A public torrent by the action's default; any other also where the owner delegated."""
    app = FakeQbit(version, **changed)
    confirmers = {} if reason is None else MODEL
    rig = QbitRig(tmp_path, monkeypatch, app, confirmers, hosts=SOCKET)
    arguments = category_call(rig) if name == SET_NAME else tags_call(rig)
    person = Person()
    async with serving(rig) as s, s.client(person) as client:
        result = await client.call_tool(name, arguments)
    assert result.structured_content is not None
    assert result.structured_content["status"] == "applied"
    assert len(person.asked) == 1
    assert reason is None or reason in person.asked[0]
    assert len(app.writes) == 1
    no_hash(person.asked[0], rig.recorded())


@pytest.mark.parametrize("name", [SET_NAME, TAGS_NAME])
async def test_a_private_torrent_without_a_person_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    app = FakeQbit(private=True)
    rig = QbitRig(tmp_path, monkeypatch, app)
    arguments = category_call(rig) if name == SET_NAME else tags_call(rig)
    async with rig.running() as c:
        result = await c.call(arguments, name=name)
    assert result["isError"]
    assert "private tracker" in said(result)
    assert app.writes == []


async def test_a_new_tag_is_asked_although_delegated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeQbit()
    rig = QbitRig(tmp_path, monkeypatch, app, hosts=SOCKET)
    person = Person()
    async with serving(rig) as s, s.client(person) as client:
        result = await client.call_tool(TAGS_NAME, tags_call(rig, "two words"))
    assert result.structured_content is not None
    assert result.structured_content["status"] == "applied"
    assert "new name" in person.asked[0]
    assert app.bodies == [f"hashes={HASH}&tags=two+words".encode()]


async def test_a_no_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = FakeQbit(private=True)
    rig = QbitRig(tmp_path, monkeypatch, app, hosts=SOCKET)
    async with serving(rig) as s, s.client(Person(content={"decision": "Do not run"})) as client:
        result = await client.call_tool(SET_NAME, category_call(rig))
    assert result.is_error
    assert app.writes == []


MEANWHILE: list[tuple[str, str, Callable[[FakeQbit], object]]] = [
    (SET_NAME, "name", lambda app: app.torrent.update(name="Another.Name")),
    (TAGS_NAME, "name", lambda app: app.torrent.update(name="Another.Name")),
    (SET_NAME, "torrent gone", lambda app: app.torrents.pop(0)),
    (SET_NAME, "category gone", lambda app: app.categories.pop("movies")),
    (SET_NAME, "category of the torrent", lambda app: app.torrent.update(category="a b")),
    (SET_NAME, "auto tmm", lambda app: app.torrent.update(auto_tmm=True)),
    (SET_NAME, "limits", lambda app: app.categories["movies"].update(ratio_limit=0)),
    (SET_NAME, "private", lambda app: app.torrent.update(private=True)),
    (
        SET_NAME,
        "both limits",
        lambda app: [app.categories[n].update(ratio_limit=0) for n in ("tv", "movies")],
    ),
    (TAGS_NAME, "torrent gone", lambda app: app.torrents.pop(0)),
    (TAGS_NAME, "tags", lambda app: app.torrent.update(tags="keep")),
    (TAGS_NAME, "tag name gone", lambda app: app.tags.remove("reviewed")),
    (TAGS_NAME, "private", lambda app: app.torrent.update(private=True)),
]


@pytest.mark.parametrize(
    ("name", "what", "change"), MEANWHILE, ids=[f"{n}-{w}" for n, w, _ in MEANWHILE]
)
async def test_what_changed_between_the_preview_and_the_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    what: str,
    change: Callable[[FakeQbit], object],
) -> None:
    app = FakeQbit()
    rig = QbitRig(tmp_path, monkeypatch, app)
    arguments = category_call(rig) if name == SET_NAME else tags_call(rig)
    async with rig.running() as c:
        preview = await c.call(arguments, name=name)
        change(app)
        result = await c.call({**arguments, "confirm_token": code_of(preview)}, name=name)
    assert result["isError"], what
    assert app.writes == []


@pytest.mark.parametrize(
    ("fault", "words"),
    [
        (answer(403), "qBittorrent refused the change (HTTP 403)"),
        (answer(409), "refused the change (HTTP 409)"),
        (cut(httpx.ReadError), "cannot tell whether"),
    ],
    ids=["session ended", "409", "cut"],
)
async def test_the_answer_of_a_send_that_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Fault, words: str
) -> None:
    app = FakeQbit()
    app.faults[(*SET, 1)] = fault
    rig = QbitRig(tmp_path, monkeypatch, app)
    arguments = category_call(rig)
    async with rig.running() as c:
        preview = await c.call(arguments, name=SET_NAME)
        logins = app.log.count(LOGIN)
        result = await c.call({**arguments, "confirm_token": code_of(preview)}, name=SET_NAME)
    assert words in said(result), said(result)
    assert app.writes == [SET]
    # The plan read again and the send, each with its login. After a refusal nothing follows;
    # after a lost answer, one read.
    lost = words == "cannot tell whether"
    assert app.log.count(LOGIN) == logins + 2 + lost
    assert app.log[-1] == (INFO if lost else SET)


async def test_the_journal_holds_the_tags_in_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeQbit(tags="")
    rig = QbitRig(tmp_path, monkeypatch, app)
    arguments = tags_call(rig, "keep", "reviewed")
    async with rig.running() as c:
        preview = await c.call(arguments, name=TAGS_NAME)
        await c.call({**arguments, "confirm_token": code_of(preview)}, name=TAGS_NAME)
    assert "Change: tags from (nothing) to " in said(preview)
    assert "tags: (nothing) to keep, reviewed" in [row["plan"] for row in rig.rows()]


@pytest.mark.parametrize("name", [SET_NAME, TAGS_NAME])
async def test_a_rename_of_a_torrent_whose_name_is_hidden_ends_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    app = FakeQbit(tracker=PRIVATE_URL, name=f"One {PASSKEY}")
    rig = QbitRig(tmp_path, monkeypatch, app)
    arguments = category_call(rig) if name == SET_NAME else tags_call(rig)
    async with rig.running() as c:
        preview = await c.call(arguments, name=name)
        app.torrent["name"] = f"Two {PASSKEY}"
        result = await c.call({**arguments, "confirm_token": code_of(preview)}, name=name)
    assert result["isError"]
    assert app.writes == []


@pytest.mark.parametrize(("name", "named"), [(SET_NAME, "movies"), (TAGS_NAME, "reviewed")])
async def test_the_answer_names_what_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, named: str
) -> None:
    app = FakeQbit()
    rig = QbitRig(tmp_path, monkeypatch, app)
    arguments = category_call(rig) if name == SET_NAME else tags_call(rig)
    async with rig.running() as c:
        preview = await c.call(arguments, name=name)
        done = await c.call({**arguments, "confirm_token": code_of(preview)}, name=name)
    (read,) = [line for line in said(done).splitlines() if line.startswith("Read back from")]
    assert named in read
    assert "it was found as asked" not in read
    assert "read_narrower" not in done["structuredContent"]


async def test_a_lost_answer_tells_what_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeQbit()
    app.faults[(*SET, 1)] = cut(httpx.ReadError)
    rig = QbitRig(tmp_path, monkeypatch, app)
    arguments = category_call(rig)
    async with rig.running() as c:
        preview = await c.call(arguments, name=SET_NAME)
        result = await c.call({**arguments, "confirm_token": code_of(preview)}, name=SET_NAME)
    assert "cannot tell whether qBittorrent made the change" in said(result)
    assert "Read back from qBittorrent: category is " in said(result)
    assert "does not show whether this change did it" in said(result)
    assert app.writes == [SET]


async def test_refusals_list_the_names_there_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeQbit(tracker=PRIVATE_URL)
    app.categories[f"x {PASSKEY}"] = category(app.version, f"x {PASSKEY}")
    app.categories[f"c {HASH}"] = category(app.version, f"c {HASH}")
    rig = QbitRig(tmp_path, monkeypatch, app)
    async with rig.running() as c:
        missing = await c.call(category_call(rig, category="nothing"), name=SET_NAME)
        tag = await c.call(tags_call(rig, "unlisted"), name=TAGS_NAME)
    for found in ("movies", "tv/4k", "dl-"):
        assert found in said(missing)
    assert PASSKEY not in said(missing)
    no_hash(said(missing))
    for found in OWNER_TAGS:
        assert found in said(tag)
    assert app.writes == []
    assert PASSKEY not in rig.recorded() + said(tag)
    assert "movies" not in rig.recorded()


async def test_no_allowed_tag_is_said(tmp_path: Path) -> None:
    app = FakeQbit()
    with pytest.raises(PlanRefused) as caught:
        await plan_tags(app, ["reviewed"], settings=Tags())
    assert "No tag is listed there." in caught.value.message
    assert caught.value.names == ()


@pytest.mark.parametrize(
    ("protected", "names", "none"),
    [(["KEEP"], ("reviewed",), False), (["keep", "reviewed"], (), True)],
    ids=["one of the allowed", "every allowed"],
)
async def test_a_protected_tag_is_not_named_as_allowed(
    protected: list[str], names: tuple[str, ...], none: bool
) -> None:
    app = FakeQbit()
    settings = Tags(allowed=frozenset({"Keep", "reviewed"}), protected=frozenset(protected))
    with pytest.raises(PlanRefused) as caught:
        await plan_tags(app, ["unlisted"], settings=settings)
    assert caught.value.code == "tag_not_allowed"
    assert caught.value.names == names
    assert ("None can be changed." in caught.value.message) is none
    assert "No tag is listed there." not in caught.value.message
    assert app.log == []


ODD_CATEGORY = "Films & <Series>"
ODD_TAG = "rock & roll <live>"


async def test_the_names_as_the_reads_give_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fenced and escaped, as ``qbittorrent_categories`` and ``qbittorrent_torrents`` show a
    category, and sent to qBittorrent as it holds it. No read gives a torrent's tags, so the tag
    is taken from the list that a refusal gives."""
    other = "Shows & <Films>"
    app = FakeQbit(tags=ODD_TAG, category=other)
    for name in (ODD_CATEGORY, other):
        app.categories[name] = category(app.version, name)
    app.torrents[1]["category"] = other
    rig = QbitRig(tmp_path, monkeypatch, app, allowed=[ODD_TAG])
    async with rig.running() as c:
        listed = await c.call({}, name="qbittorrent_categories")
        torrents = await c.call({"category": other}, name="qbittorrent_torrents")
        refused = await c.call(tags_call(rig, "unlisted", change="remove"), name=TAGS_NAME)
        (given,) = [n for n in listed["structuredContent"]["categories"] if "Films &amp; " in n]
        row = next(
            item
            for item in torrents["structuredContent"]["items"]
            if item["download"] == rig.code()
        )
        tag = said(refused).split("Names: ")[1].split("<</>>")[0] + "<</>>"
        for found in (given, row["category"], tag):
            assert found.startswith("<<untrusted:")
            assert "&amp;" in found
        # The reads are not what this module's check of requests is about.
        app.log.clear()
        app.queries.clear()
        app.headers.clear()
        calls = (
            (TAGS_NAME, {"download": row["download"], "change": "remove", "tags": [tag]}),
            # Another torrent: a second change of one torrent has to wait.
            (SET_NAME, {"download": rig.code(OTHER), "category": given}),
        )
        for name, arguments in calls:
            preview = await c.call(arguments, name=name)
            done = await c.call({**arguments, "confirm_token": code_of(preview)}, name=name)
            assert done["structuredContent"]["status"] == "applied", said(done)
    assert [dict(parse_qsl(body.decode())) for body in app.bodies] == [
        {"hashes": HASH, "tags": ODD_TAG},
        {"hashes": OTHER, "category": ODD_CATEGORY},
    ]
    # And back to the category the torrent had, by the string its row gave.
    app.torrent["category"] = ODD_CATEGORY
    plan = await plan_category(app, unfence_name(row["category"]))
    assert plan.changes[0].new == other


async def test_what_the_call_declared_does_not_make_a_value_plain() -> None:
    """The plan is made again after a yes, in a call that holds the first one's values."""
    app = FakeQbit(tracker=PRIVATE_URL, name=f"Made Up {PASSKEY}", tags=f"x {PASSKEY}")
    with declaring():
        first = await plan_category(app)
        assert first.declared
        declare_for_call(first.declared)
        assert (await plan_category(app)).target == first.target
        assert await refusal(plan_tags(app, ["reviewed"]), app) == "tracker_value"


REFUSALS: dict[str, tuple[dict[str, Any], str, str]] = {
    "no_category": ({}, "category", "nothing"),
    "category_name": ({}, "category", "new*"),
    "auto_tmm": ({"auto_tmm": True}, "category", "movies"),
    "share_limits_unknown": ({"ratio_limit": None}, "category", "movies"),
    "tracker_value": ({"tags": f"x {PASSKEY}"}, "tags", "reviewed"),
}


@pytest.mark.parametrize("refused", [*REFUSALS, "not_found"])
async def test_a_refusal_declares_the_torrents_tracker_values(refused: str) -> None:
    changed, what, wanted = REFUSALS.get(refused, ({}, "category", "movies"))
    app = FakeQbit(tracker=PRIVATE_URL, **changed)
    app.categories["new*"] = category(app.version, "new*")
    download = code("9" * 40 if refused == "not_found" else HASH)
    with declaring():
        planning = (
            plan_tags(app, [wanted], download=download)
            if what == "tags"
            else plan_category(app, wanted, download=download)
        )
        with pytest.raises(PlanRefused) as caught:
            await planning
        assert caught.value.code == refused
        declared = call_declared()
        assert declared is not None
        assert PASSKEY in [one.value for one in declared.literals]


async def test_a_later_read_that_fails_keeps_what_the_list_declared() -> None:
    app = FakeQbit(tracker=PRIVATE_URL)
    app.faults[(*CATEGORIES, 1)] = answer(500, b"")
    with declaring():
        with pytest.raises(ServiceError):
            await plan_category(app)
        assert call_declared() is not None


@pytest.mark.parametrize("tags", [False, True])
async def test_the_plan_and_the_read_back_declare_them(tags: bool) -> None:
    app = FakeQbit(tracker=PRIVATE_URL)
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    result = await apply(app, plan)
    assert result.outcome is Outcome.APPLIED
    for declared in (plan.declared, result.declared):
        assert PASSKEY in [one.value for one in declared]


async def test_a_name_in_a_refusals_list_reads_its_hash_as_the_code() -> None:
    app = FakeQbit()
    app.categories[f"c {V1}"] = category(app.version, f"c {V1}")
    with pytest.raises(PlanRefused) as caught:
        await plan_category(app, "nothing")
    assert f"c {code(V1)}" in caught.value.names


async def test_a_value_the_masker_would_hide_whole_is_not_plain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(action, "mask", lambda value, declared: None)
    monkeypatch.setattr(action, "mask_text", lambda value: None)
    app = FakeQbit()
    assert await refusal(plan_category(app), app) == "tracker_value"


@pytest.mark.parametrize("tags", [False, True])
async def test_what_came_meanwhile_and_is_plain_is_told(tags: bool) -> None:
    app = FakeQbit()
    app.stores = False
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    app.torrent["tags" if tags else "category"] = "a b"
    result = await apply(app, plan)
    assert result.outcome is Outcome.DRIFT
    found = result.observed[0].new
    assert found == (("a b",) if tags else "a b")


async def test_a_category_that_was_cleared_meanwhile() -> None:
    app = FakeQbit()
    app.stores = False
    plan = await plan_category(app)
    app.torrent["category"] = ""
    assert (await apply(app, plan)).observed == (Change("category", "movies", None),)


@pytest.mark.parametrize("answered", [True, False])
async def test_a_read_back_that_cannot_be_read(answered: bool) -> None:
    app = FakeQbit()
    plan = await plan_category(app)
    if not answered:
        app.faults[(*SET, 1)] = cut(httpx.ReadError)
    app.faults[(*INFO, 2)] = answer(200, b'[{"hash": "' + HASH.encode() + b'"}]')
    result = await apply(app, plan)
    expected = Outcome.APPLIED_UNVERIFIED if answered else Outcome.UNKNOWN
    assert (result.outcome, result.observed) == (expected, ())


ENDS = ["declined", "cancelled", "timed_out", "stopped"]


@pytest.mark.parametrize("hiding", [True, False], ids=["name hidden", "declared alone"])
@pytest.mark.parametrize("name", [SET_NAME, TAGS_NAME])
@pytest.mark.parametrize("how", ENDS)
async def test_a_question_that_ends_without_a_yes_keeps_the_passkey_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
    name: str,
    hiding: bool,
) -> None:
    """The name holds the passkey. With ``hiding`` off, this module shows it in the plan as it
    is, and what the plan declares alone has to keep it out."""
    caplog.set_level("DEBUG")
    if not hiding:
        monkeypatch.setattr(action._Shown, "title", lambda self, given: given)
    app = FakeQbit(tracker=PRIVATE_URL, name=f"Made Up {PASSKEY}")
    rig = QbitRig(tmp_path, monkeypatch, app, confirmers={}, hosts=SOCKET)
    arguments = category_call(rig) if name == SET_NAME else tags_call(rig)
    waits = how in ("timed_out", "stopped")
    answered = "decline" if how == "declined" else "cancel"
    person = Hanging() if waits else Person(action=answered, content={})
    assert rig.service.harness is not None
    rig.service.harness.settle_every = 0.05
    results: list[Any] = []

    def events() -> list[object]:
        return [row["event"] for row in rig.rows()]

    async with serving(rig) as s, s.client(person) as client:

        async def ask() -> None:
            results.append(await client.call_tool(name, arguments))

        if isinstance(person, Hanging):
            async with anyio.create_task_group() as group:
                group.start_soon(ask)
                await person.arrived.wait()
                if how == "timed_out":
                    expire(s)
                    await until(lambda: "timed_out" in events())
                else:
                    await rig.service.close_actions()
                person.answer()
        else:
            await ask()
    assert events()[0] == "asked"
    assert {"stopped": "cancelled"}.get(how, how) in events()
    assert app.writes == []
    assert person.asked
    for found in (rig.recorded(), str(rig.db.recent_activity()), caplog.text, *person.asked):
        assert PASSKEY not in found
    for result in results:
        assert PASSKEY not in said_result(result)


# --- the values of the whole list ---------------------------------------------------------------

# Of the other torrent: a passkey in its tracker's address, one in its magnet link, and the user
# name of an address.
OTHERS = {"tracker": "0therK3yq8v2n5", "magnet": "m4gnetK3yw7x1c", "user": "madeupuser77"}


def forget_reads(app: FakeQbit) -> None:
    """Drop what the read tools sent: the module's rule is for the actions' requests."""
    app.log.clear()
    app.queries.clear()
    app.headers.clear()


def other_torrent(app: FakeQbit, secret: str) -> None:
    """Give the second torrent the address that holds ``secret``."""
    other = app.torrents[1]
    if secret == "tracker":
        other["tracker"] = f"https://tracker.example.org/announce?passkey={OTHERS[secret]}"
    elif secret == "magnet":
        link = f"https%3A%2F%2Ftracker.example.org%2F{OTHERS[secret]}%2Fannounce"
        other["magnet_uri"] = f"magnet:?xt=urn:btih:{OTHER}&tr={link}"
    else:
        other["tracker"] = f"udp://{OTHERS[secret]}@tracker.example.org:6969/announce"


ENCODINGS: dict[str, Callable[[str], str]] = {
    "written": lambda s: s,
    "upper": str.upper,
    "percent": lambda s: "".join(f"%{ord(c):02X}" for c in s),
    "json": lambda s: "".join(f"\\u{ord(c):04x}" for c in s),
    "decimal": lambda s: "".join(f"&#{ord(c)};" for c in s),
    "hex": lambda s: "".join(f"&#x{ord(c):04x};" for c in s),
    "split": lambda s: s[:5] + "\u200b" + s[5:],
}
PLACES = ["name", "category", "tag", "other category", "asked for"]


def shows(text_of: str, value: str) -> bool:
    """Whether ``text_of`` holds ``value``, as it is or as JSON writes it."""
    return any(one in text_of for one in (value, json.dumps(value)[1:-1]))


@pytest.mark.parametrize("secret", OTHERS)
@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("place", PLACES)
async def test_an_action_hides_what_the_reads_hide(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    place: str,
    encoding: str,
    secret: str,
) -> None:
    """A value of one torrent's address stands in a name, a category or a tag of another, or in
    what the model asks for."""
    caplog.set_level("DEBUG")
    written = ENCODINGS[encoding](OTHERS[secret])
    value = f"x {written}"
    app = FakeQbit()
    other_torrent(app, secret)
    if place == "name":
        app.torrent["name"] = value
    elif place == "category":
        app.torrent["category"] = value
        app.categories[value] = category(app.version, value)
    elif place == "tag":
        app.torrent["tags"] = f"old, {value}"
    elif place == "other category":
        app.categories[value] = category(app.version, value)
    rig = QbitRig(tmp_path, monkeypatch, app, confirmers={}, hosts=SOCKET)
    person = Person()
    said_by_actions: list[str] = []
    async with serving(rig) as s, s.client(person) as client:
        listed = await client.call_tool("qbittorrent_torrents", {})
        await client.call_tool("qbittorrent_categories", {})
        read = said_result(listed) + json.dumps(listed.structured_content, ensure_ascii=False)
        forget_reads(app)
        caplog.clear()
        calls = [
            (SET_NAME, category_call(rig)),
            (SET_NAME, category_call(rig, category="nothing")),
            (TAGS_NAME, tags_call(rig)),
        ]
        if place == "asked for":
            calls = [(SET_NAME, category_call(rig, category=value))]
        for name, arguments in calls:
            result = await client.call_tool(name, arguments)
            said_by_actions.append(
                said_result(result) + json.dumps(result.structured_content, ensure_ascii=False)
            )
    # What the torrent list hides, an action may not show. (The category list declares nothing,
    # so an action hides more than it does.)
    if place in ("name", "category"):
        assert not shows(read, written)
    logged = caplog.text
    if place == "asked for":  # the test's own client logs what it sends
        logged = "\n".join(
            r.getMessage() for r in caplog.records if r.name.split(".")[0] == "mcparr"
        )
    kept = [
        *said_by_actions,
        rig.recorded(),
        str(rig.db.recent_activity()),
        logged,
        *person.asked,
    ]
    for found in kept:
        assert not shows(found, written)
        assert OTHERS[secret] not in found.replace("\u200b", "").replace("\\u200b", "")


@pytest.mark.parametrize("secret", OTHERS)
async def test_the_actions_declare_what_the_torrent_list_declares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    app = FakeQbit(tracker=PRIVATE_URL)
    other_torrent(app, secret)
    # An entry that is a torrent to the read, though no action could find it.
    app.torrents.append({"name": "No hash", "tracker": f"https://t.example.org/{'z9' * 8}"})
    declared: list[set[str]] = []
    real = tq.list_values

    def seen(*given: Any) -> Any:
        found = real(*given)
        assert found is not None
        declared.append({one.value for one in found.literals})
        return found

    monkeypatch.setattr(tq, "list_values", seen)
    rig = QbitRig(tmp_path, monkeypatch, app)
    async with rig.running() as c:
        await c.call({}, name="qbittorrent_torrents")
    forget_reads(app)
    plan = await plan_category(app)
    result = await apply(app, plan)
    read, planned, back = declared
    assert read == planned == back
    assert {PASSKEY, OTHERS[secret], "z9" * 8} <= read
    assert {one.value for one in plan.declared} == {one.value for one in result.declared} == read


@pytest.mark.parametrize("tags", [False, True])
async def test_what_another_torrent_brought_meanwhile_is_not_told(tags: bool) -> None:
    app = FakeQbit()
    app.stores = False
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    other_torrent(app, "tracker")
    app.torrent["tags" if tags else "category"] = f"x {OTHERS['tracker']}"
    result = await apply(app, plan)
    assert result.outcome is Outcome.DRIFT
    assert OTHERS["tracker"] not in str(result.observed)
    assert OTHERS["tracker"] in [one.value for one in result.declared]


@pytest.mark.parametrize("answered", [True, False])
@pytest.mark.parametrize("tags", [False, True])
async def test_a_list_too_large_at_the_read_back_tells_no_text(answered: bool, tags: bool) -> None:
    app = FakeQbit()
    plan = await (plan_tags(app, ["reviewed"]) if tags else plan_category(app))
    if not answered:
        app.faults[(*(ADD if tags else SET), 1)] = cut(httpx.ReadError)
    app.torrent["name"] = "x " * 600
    result = await apply(app, plan)
    expected = Outcome.APPLIED_UNVERIFIED if answered else Outcome.UNKNOWN
    assert (result.outcome, result.observed, result.declared) == (expected, (), ())


async def test_no_name_where_the_time_to_mask_is_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tq, "DEADLINE", -1.0)
    app = FakeQbit(tracker=PRIVATE_URL)
    assert await refusal(plan_category(app), app) == "too_much"


async def test_no_name_where_building_the_masker_used_the_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[bool] = []
    real = masker.Declared.masker

    def build(self: Any, *given: Any) -> Any:
        built.append(True)
        return real(self, *given)

    monkeypatch.setattr(masker.Declared, "masker", build)
    monkeypatch.setattr(tq, "_now", lambda: 1e12 if built else 0.0)
    app = FakeQbit(tracker=PRIVATE_URL)
    assert await refusal(plan_category(app), app) == "too_much"


@pytest.mark.parametrize("by", ["person", "model"])
async def test_no_masker_of_the_whole_lists_values_is_built_on_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    """With thousands of tracker values one takes a second or more to build, and no other request
    is answered meanwhile."""
    many = 600
    loop = threading.get_ident()
    built: list[tuple[bool, int]] = []
    real = masker.Masker.__init__

    def noted(self: masker.Masker, declared: masker.Declared, **kwargs: Any) -> None:
        built.append((threading.get_ident() == loop, len(declared.literals)))
        real(self, declared, **kwargs)

    monkeypatch.setattr(masker.Masker, "__init__", noted)
    app = FakeQbit()
    for i in range(many):
        address = f"https://tracker.example.org/{i:08d}abcdefgh1234/announce"
        app.torrents.append(torrent(app.version, hash=f"{i:040x}", name=f"T{i}", tracker=address))
    rig = QbitRig(tmp_path, monkeypatch, app, confirmers={SET_NAME: by}, hosts=SOCKET)
    person = Person() if by == "person" else None
    async with serving(rig) as s, s.client(person) as client:
        arguments = category_call(rig)
        answers = [said_result(await client.call_tool(SET_NAME, arguments))]
        if by == "model":
            token = re.search(r'confirm_token set to "([^"]+)"', answers[0])
            assert token is not None
            confirmed = {**arguments, "confirm_token": token[1]}
            answers.append(said_result(await client.call_tool(SET_NAME, confirmed)))
            # The kept answer, masked again with what its call declared.
            answers.append(said_result(await client.call_tool(SET_NAME, confirmed)))
            assert "answer kept from the first call" in answers[-1], answers
    assert app.writes == [SET], answers
    large = [on_loop for on_loop, size in built if size >= many]
    assert large
    assert not any(large)


def test_the_values_held_since_a_call_began_are_one_set_for_as_long_as_they_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A masker is kept by the set it was made for: a new union each time would make every
    masker of a call again, on the event loop, once a login has given a session."""
    rig = QbitRig(tmp_path, monkeypatch, FakeQbit())
    before = HeldSecrets(["fake-replaced-key-0000"])
    union = rig.service.held_since(before)
    assert union is not before
    assert rig.service.held_since(before) is union
    assert "fake-replaced-key-0000" in union.values


def test_the_values_held_since_a_call_began_take_in_one_held_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login may give a session, or a save a new key, between two answers of one call."""
    rig = QbitRig(tmp_path, monkeypatch, FakeQbit())
    before = HeldSecrets(["fake-replaced-key-0000"])
    assert "fake-later-key-0000" not in rig.service.held_since(before).values
    runtime = rig.service.runtime
    rig.service.runtime = dataclasses.replace(
        runtime, also_held=(*runtime.also_held, "fake-later-key-0000")
    )
    assert "fake-later-key-0000" in rig.service.held_since(before).values


def test_a_union_that_is_the_first_set_itself_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kept, the set would be held by its own entry for as long as the process runs."""
    rig = QbitRig(tmp_path, monkeypatch, FakeQbit())
    before = HeldSecrets([*rig.service.held_now().values, "fake-replaced-key-0000"])
    assert rig.service.held_since(before) is before
    gone = weakref.ref(before)
    del before
    gc.collect()
    assert gone() is None
