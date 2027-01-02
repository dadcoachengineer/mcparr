"""``sonarr_set_monitored``: what it reads, what it sends back, and everything it refuses.

The fake Sonarr counts every request. The stand-in for the harness gives ``plan`` and ``apply``
the real reading client and the real write client."""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from mcparr.kinds import KINDS
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestList, RequestNotAllowed
from mcparr.safety.redact import HeldSecrets
from mcparr.service import build_action_registry
from mcparr.writes import shipped
from mcparr.writes.actions import arr
from mcparr.writes.actions import sonarr as action
from mcparr.writes.actions.sonarr import SET_MONITORED, SetMonitoredInput
from mcparr.writes.classes import ActionClass, Confirmer
from mcparr.writes.guard import check_arguments, check_request
from mcparr.writes.settings import Restarts, Tags
from mcparr.writes.spec import (
    ActionSpec,
    ApplyResult,
    Change,
    ExpectedRequest,
    MediaServer,
    Outcome,
    Plan,
    PlanRefused,
    Target,
    WriteSender,
)
from mcparr.writes.wclient import (
    ClientUsed,
    WriteClient,
    WriteNotSent,
    WriteRefused,
)
from mcparr.writes.wrules import WriteList, build_write_request
from writes.action_fixtures import register

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8989/sonarr"
INSTANCE = "sonarr-main"
CREDENTIALS = {"api_key": "fake-api-key-0000"}
SERIES_ID = 7
TVDB_ID = 900001
STATUS_PATH = "/sonarr/api/v3/system/status"
SERIES_PATH = f"/sonarr/api/v3/series/{SERIES_ID}"
READS = [("GET", STATUS_PATH), ("GET", SERIES_PATH)]
EDITOR_PATH = "/sonarr/api/v3/series/editor"
PUT = ("PUT", EDITOR_PATH)
READ_BACK = ("GET", SERIES_PATH)

STATUS: dict[str, Any] = {
    "appName": "Sonarr",
    "instanceName": "Fake Sonarr",
    "startTime": "2030-01-01T00:00:00Z",
    "version": "4.0.20.3014",
}

# A series as Sonarr gives it, with keys MCParr never reads and ones no Sonarr has yet.
SERIES: dict[str, Any] = {
    "title": "The Made-Up Lighthouse",
    "alternateTitles": [{"title": "Le phare inventé", "sceneSeasonNumber": -1}],
    "status": "continuing",
    "seasons": [
        {"seasonNumber": 0, "monitored": False},
        {"seasonNumber": 1, "monitored": True, "images": [{"coverType": "poster"}]},
    ],
    "year": 2019,
    "path": "/media/tv/The Made-Up Lighthouse",
    "qualityProfileId": 4,
    "monitored": True,
    "tvdbId": TVDB_ID,
    "rootFolderPath": "/media/tv/",
    "tags": [3, 1],
    "statistics": {"sizeOnDisk": 9223372036854775807, "percentOfEpisodes": 100.0},
    "aKeyOfALaterSonarr": {"deep": [[{"n": 123456789012345678901234567890, "gone": None}]]},
    "id": SERIES_ID,
}

Fault = Callable[[httpx.Request], Awaitable[httpx.Response]]


FAKES: list[FakeSonarr] = []
ALLOWED = {("GET", STATUS_PATH), ("GET", SERIES_PATH), PUT}


@pytest.fixture(autouse=True)
def _only_the_named_requests() -> Iterator[None]:
    """No test of this module may see another method or path reach a fake, nor any query."""
    FAKES.clear()
    yield
    for app in FAKES:
        assert set(app.log) <= app.allowed
        assert set(app.queries) <= {""}


class FakeSonarr:
    """Holds one series and does what Sonarr's editor does with it: it sets ``monitored`` on the
    stored series, and answers 500 for an id it has no series for. Every request is kept."""

    def __init__(self, series: dict[str, Any] | None = None) -> None:
        self.series = copy.deepcopy(SERIES if series is None else series)
        self.status = dict(STATUS)
        self.key = "fake-api-key-0000"
        self.log: list[tuple[str, str]] = []
        self.queries: list[str] = []
        self.bodies: list[bytes] = []
        self.faults: dict[tuple[str, str, int], Fault] = {}
        self.stores = True
        self.allowed = set(ALLOWED)
        FAKES.append(self)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == self.key
        call = (request.method, request.url.path)
        self.log.append(call)
        self.queries.append(request.url.query.decode())
        if request.method == "PUT":
            self.bodies.append(request.content)
        fault = self.faults.get((*call, self.log.count(call)))
        if fault is not None:
            return await fault(request)
        if call == ("GET", STATUS_PATH):
            return httpx.Response(200, json=self.status)
        if call == ("GET", SERIES_PATH):
            return httpx.Response(200, content=json.dumps(self.series).encode())
        if call == PUT:
            body = json.loads(request.content)
            if body["seriesIds"] != [self.series.get("id")]:
                return httpx.Response(500, json={"message": "Expected query to return 1 rows"})
            if self.stores:
                self.series["monitored"] = body["monitored"]
            return httpx.Response(202, json=[self.series])
        return httpx.Response(404, json={"message": "NotFound"})

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.log if call[0] != "GET"]


def cut(error: type[httpx.RequestError]) -> Fault:
    async def fault(request: httpx.Request) -> httpx.Response:
        raise error("fake: dropped", request=request)

    return fault


def answer(status: int, content: bytes = b"{}") -> Fault:
    async def fault(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=content)

    return fault


class Context:
    """What the harness gives ``plan`` and ``apply``: the reads of ``plan_reads`` alone, and for
    ``apply`` one write client, built before the action sees the plan."""

    def __init__(
        self,
        app: FakeSonarr,
        planned: Plan | None = None,
        names: tuple[str, ...] = (INSTANCE,),
    ) -> None:
        self.app = app
        self.names = list(names)
        self.sender: WriteClient | None = None
        kind = KINDS["sonarr"]
        assert kind.request_list is not None
        self.reads = RequestList(
            "sonarr",
            tuple(kind.request_list.rule(name) for name in SET_MONITORED.plan_reads),
        )
        if planned is not None:
            self.sender = WriteClient(
                INSTANCE,
                BASE,
                WriteList("sonarr", (action.SET_SERIES,)),
                check=lambda: None,
                expected=action.expected_request(planned),
                headers=kind.headers(CREDENTIALS),
                transport=httpx.MockTransport(app),
            )

    def instances(self, kind: str) -> list[str]:
        return self.names if kind == "sonarr" else []

    def friendly_names(self, kind: str) -> dict[str, str]:
        return {}

    def client(self, instance: str) -> ServiceClient:
        assert instance in self.names
        return ServiceClient(
            instance,
            BASE,
            self.reads,
            headers=KINDS["sonarr"].headers(CREDENTIALS),
            transport=httpx.MockTransport(self.app),
        )

    def options(self, instance: str) -> BaseModel:
        return KINDS["sonarr"].schema.options()

    def tags(self, instance: str) -> Tags:
        return Tags()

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


def arguments(**changed: Any) -> SetMonitoredInput:
    values: dict[str, Any] = {"series_id": SERIES_ID, "tvdb_id": TVDB_ID, "monitored": False}
    return SetMonitoredInput(**{**values, **changed})


async def planned(app: FakeSonarr, **changed: Any) -> Plan:
    return await action.plan(Context(app), arguments(**changed))


async def applied(app: FakeSonarr, plan: Plan) -> Outcome:
    return (await action.apply(Context(app, plan), plan)).outcome


# --- what the action is -------------------------------------------------------------------------


def test_the_real_registry_takes_the_action(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, SET_MONITORED)
    registry = build_action_registry(KINDS, frozenset(), writes_enabled=True)
    assert registry.names == {"sonarr_set_monitored"}
    assert type(SET_MONITORED) is ActionSpec


def test_the_shipped_list_has_this_action_alone_for_sonarr() -> None:
    """Everything MCParr can change in an app (R2). Adding an action changes this test."""
    assert [spec.name for spec in shipped.ACTIONS if spec.service == "sonarr"] == [
        "sonarr_set_monitored",
        "sonarr_set_episodes_monitored",
        "sonarr_set_quality_profile",
        "sonarr_change_tags",
        "sonarr_create_tag",
        "sonarr_search_episode",
    ]
    assert shipped.ACTIONS[0] is SET_MONITORED


def test_what_the_spec_says_of_it() -> None:
    assert SET_MONITORED.cls is ActionClass.LOCAL
    assert SET_MONITORED.effects == frozenset()
    # A person confirms it, unless its owner gives it to the assistant.
    assert SET_MONITORED.confirmed_by is Confirmer.PERSON
    assert SET_MONITORED.owner_may_delegate is True
    assert SET_MONITORED.plan_reads == ("status", "series")
    assert not SET_MONITORED.targets_torrent
    assert SET_MONITORED.idempotent is True
    assert [rule.name for rule in SET_MONITORED.write_rules] == ["sonarr_edit_series_monitored"]
    schema = SET_MONITORED.input_schema
    assert set(schema["properties"]) == {
        "instance",
        "series_id",
        "tvdb_id",
        "monitored",
        "dry_run",
        "confirm_token",
    }
    assert set(schema["required"]) == {"series_id", "tvdb_id", "monitored"}
    assert schema["additionalProperties"] is False


def test_defaults() -> None:
    given = arguments()
    assert (given.instance, given.dry_run, given.confirm_token) == (None, False, None)


@pytest.mark.parametrize(
    "changed",
    [
        {"series_id": 0},
        {"series_id": -1},
        {"series_id": 2**31},
        {"series_id": "7"},
        {"series_id": True},
        {"tvdb_id": 0},
        {"monitored": "false"},
        {"monitored": 0},
        {"monitored": None},
        {"dry_run": "no"},
        {"confirm_token": "a b"},
        {"confirm_token": "a" * 129},
        {"instance": "../x"},
        {"reason": "why"},
        {"moveFiles": True},
    ],
)
def test_arguments_it_does_not_take(changed: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        arguments(**changed)


@pytest.mark.parametrize("missing", ["series_id", "tvdb_id", "monitored"])
def test_arguments_it_needs(missing: str) -> None:
    values: dict[str, Any] = {"series_id": SERIES_ID, "tvdb_id": TVDB_ID, "monitored": False}
    del values[missing]
    with pytest.raises(ValidationError):
        SetMonitoredInput(**values)


async def test_the_guard_takes_its_arguments_and_its_change() -> None:
    held = HeldSecrets(("fake-api-key-0000",))
    token = "Bearer fake-token-0000"
    await check_arguments(arguments(instance=INSTANCE), held=held, authorization=token)
    await check_request(
        path=EDITOR_PATH,
        query=None,
        body={"seriesIds": [SERIES_ID], "monitored": False},
        held=held,
        authorization=token,
    )


# --- the plan -----------------------------------------------------------------------------------


async def test_the_plan_reads_twice_and_says_what_would_change() -> None:
    app = FakeSonarr()
    plan = await planned(app)
    assert app.log == READS
    assert app.queries == ["", ""]
    assert plan.target.identity == f"series:{SERIES_ID}:tvdb:{TVDB_ID}"
    assert plan.target.title == "The Made-Up Lighthouse (2019)"
    assert plan.target.path_tail == "The Made-Up Lighthouse"
    assert plan.changes == (Change("monitored", True, False),)
    assert not plan.no_change
    assert plan.facts == {
        "series_id": SERIES_ID,
        "tvdb_id": TVDB_ID,
        "title": "The Made-Up Lighthouse",
        "year": 2019,
        "monitored": True,
        "app_started": "2030-01-01T00:00:00Z",
        "app_name": "Fake Sonarr",
    }
    json.dumps(plan.facts)


async def test_a_series_that_is_so_already_has_no_change() -> None:
    app = FakeSonarr()
    plan = await planned(app, monitored=True)
    assert plan.no_change
    assert plan.changes == ()
    assert app.writes == []


@pytest.mark.parametrize(
    ("title", "year", "shown"),
    [
        ("Made Up", 0, "Made Up"),
        ("Made Up (2019)", 2019, "Made Up (2019)"),
        ("Made Up (US)", 2019, "Made Up (US) (2019)"),
        ("Made (2019) Up", 2019, "Made (2019) Up (2019)"),
        ("Made Up (2019) ", 2019, "Made Up (2019) "),
    ],
)
async def test_the_year_in_the_title(title: str, year: int, shown: str) -> None:
    app = FakeSonarr({**SERIES, "title": title, "year": year})
    assert (await planned(app)).target.title == shown


@pytest.mark.parametrize(
    ("path", "tail"),
    [
        ("D:\\tv\\Made Up\\", "Made Up"),
        ("/media/tv/Made Up/", "Made Up"),
        (None, ""),
        (5, ""),
    ],
)
async def test_only_the_last_folder_is_kept(path: object, tail: str) -> None:
    assert (await planned(FakeSonarr({**SERIES, "path": path}))).target.path_tail == tail


async def refused(app: FakeSonarr, **changed: Any) -> PlanRefused:
    with pytest.raises(PlanRefused) as caught:
        await planned(app, **changed)
    assert app.writes == []
    return caught.value


@pytest.mark.parametrize(
    ("changed", "code"),
    [
        ({"id": SERIES_ID + 1}, "unexpected_answer"),
        ({"id": str(SERIES_ID)}, "unexpected_answer"),
        ({"id": 7.0}, "unexpected_answer"),
        ({"tvdbId": TVDB_ID + 1}, "target_mismatch"),
        ({"tvdbId": None}, "unexpected_answer"),
        ({"tvdbId": str(TVDB_ID)}, "unexpected_answer"),
        ({"monitored": None}, "unexpected_answer"),
        ({"monitored": "true"}, "unexpected_answer"),
        ({"monitored": 1}, "unexpected_answer"),
        ({"title": None}, "unexpected_answer"),
        ({"title": ""}, "unexpected_answer"),
        ({"title": 5}, "unexpected_answer"),
        ({"year": "2019"}, "unexpected_answer"),
        ({"Monitored": False}, "unexpected_answer"),
    ],
)
async def test_a_series_that_is_not_as_expected_is_refused(
    changed: dict[str, Any], code: str
) -> None:
    error = await refused(FakeSonarr({**SERIES, "title": "APPTEXT", **changed}))
    assert error.code == code
    assert "APPTEXT" not in str(error)
    assert str(error) == error.message


@pytest.mark.parametrize("key", ["id", "tvdbId"])
async def test_true_is_not_the_id_one(key: str) -> None:
    """``True == 1``, so only the type tells them apart."""
    app = FakeSonarr({**SERIES, "id": 1, "tvdbId": 1, key: True})
    one = ("GET", "/sonarr/api/v3/series/1")
    app.allowed.add(one)
    app.faults[(*one, 1)] = answer(200, json.dumps(app.series).encode())
    error = await refused(app, series_id=1, tvdb_id=1)
    assert error.code == "unexpected_answer"
    assert app.log == [("GET", STATUS_PATH), one]


@pytest.mark.parametrize("key", ["id", "tvdbId", "monitored", "title", "year"])
async def test_a_series_that_lacks_a_key_is_refused(key: str) -> None:
    series = {k: v for k, v in SERIES.items() if k != key}
    assert (await refused(FakeSonarr(series))).code == "unexpected_answer"


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json",
        b"[]",
        b"null",
        b'"series"',
        b'{"id": 7, "id": 7}',
        b'{"a": {"b": 1, "b": 2}}',
        b'{"ratings": NaN}',
        b'{"ratings": 1e999}',
        b"\xff\xfe",
        b"[" * 100_000 + b"]" * 100_000,
    ],
    ids=lambda value: repr(value[:20]),
)
async def test_an_answer_that_is_not_plain_json_is_refused(content: bytes) -> None:
    app = FakeSonarr()
    if content.startswith(b'{"ratings"'):
        content = json.dumps(SERIES).encode()[:-1] + b"," + content[1:]
    app.faults[("GET", SERIES_PATH, 1)] = answer(200, content)
    assert (await refused(app)).code == "unexpected_answer"


async def test_an_answer_too_deep_to_write_out_again_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python 3.14 reads JSON nested deeper than it can write. The stand-in does the same on
    every version."""

    def too_deep(*_: object, **__: object) -> str:
        raise RecursionError

    app = FakeSonarr()
    series = json.dumps(SERIES).encode()
    status = json.dumps(STATUS).encode()
    app.faults[("GET", STATUS_PATH, 1)] = answer(200, status)
    app.faults[("GET", SERIES_PATH, 1)] = answer(200, series)
    monkeypatch.setattr(arr, "json", SimpleNamespace(dumps=too_deep))
    assert (await refused(app)).code == "unexpected_answer"


async def test_a_missing_series_is_refused() -> None:
    app = FakeSonarr()
    app.faults[("GET", SERIES_PATH, 1)] = answer(404, b'{"message": "APPTEXT"}')
    error = await refused(app)
    assert error.code == "not_found"
    assert "APPTEXT" not in str(error)


@pytest.mark.parametrize("path", [STATUS_PATH, SERIES_PATH])
@pytest.mark.parametrize(
    "fault",
    [answer(500), answer(401), answer(302), cut(httpx.ConnectError), cut(httpx.ReadError)],
    ids=["500", "401", "302", "unreachable", "dropped"],
)
async def test_a_read_that_fails_is_the_clients_error(path: str, fault: Fault) -> None:
    app = FakeSonarr()
    app.faults[("GET", path, 1)] = fault
    with pytest.raises(ServiceError):
        await planned(app)
    assert app.writes == []


async def test_a_404_of_the_status_is_not_a_missing_series() -> None:
    app = FakeSonarr()
    app.faults[("GET", STATUS_PATH, 1)] = answer(404)
    with pytest.raises(ServiceError):
        await planned(app)
    assert app.log == [("GET", STATUS_PATH)]


@pytest.mark.parametrize(
    ("changed", "code"),
    [
        ({"appName": "Radarr"}, "not_sonarr"),
        ({"appName": None}, "not_sonarr"),
        ({"startTime": None}, "unexpected_answer"),
        ({"startTime": ""}, "unexpected_answer"),
        ({"startTime": 5}, "unexpected_answer"),
        ({"instanceName": 3}, "unexpected_answer"),
    ],
)
async def test_a_status_that_is_not_sonarrs_is_refused(changed: dict[str, Any], code: str) -> None:
    app = FakeSonarr()
    app.status.update(changed)
    assert (await refused(app)).code == code
    assert app.log == [("GET", STATUS_PATH)]


@pytest.mark.parametrize(
    ("names", "wanted"),
    [((), None), (("sonarr-main", "sonarr-4k"), None), (("sonarr-main",), "sonarr-4k")],
)
async def test_an_instance_that_is_not_plain_is_refused(
    names: tuple[str, ...], wanted: str | None
) -> None:
    app = FakeSonarr()
    with pytest.raises(PlanRefused) as caught:
        await action.plan(Context(app, names=names), arguments(instance=wanted))
    assert caught.value.code == "no_instance"
    assert app.log == []


async def test_a_named_instance_of_two_is_taken() -> None:
    app = FakeSonarr()
    context = Context(app, names=("sonarr-4k", INSTANCE))
    assert not (await action.plan(context, arguments(instance=INSTANCE))).no_change


# --- what is sent -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("was", "body"),
    [
        (True, b'{"seriesIds":[7],"monitored":false}'),
        (False, b'{"seriesIds":[7],"monitored":true}'),
    ],
)
async def test_the_bytes_that_are_sent(was: bool, body: bytes) -> None:
    app = FakeSonarr({**SERIES, "monitored": was})
    plan = await planned(app, monitored=not was)
    assert await applied(app, plan) is Outcome.APPLIED
    assert app.bodies == [body]
    assert app.log == [*READS, PUT, READ_BACK]
    assert app.series == {**SERIES, "monitored": not was}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("seasons", [{"seasonNumber": 1, "monitored": False}]),
        ("path", "/media/other/Made Up"),
        ("qualityProfileId", 9),
        ("tags", [5]),
    ],
)
async def test_what_someone_changes_before_the_send_stays(key: str, value: object) -> None:
    app = FakeSonarr()
    plan = await planned(app)
    app.series[key] = value
    assert await applied(app, plan) is Outcome.APPLIED
    assert app.series == {**SERIES, key: value, "monitored": False}
    assert app.bodies == [b'{"seriesIds":[7],"monitored":false}']


GOOD: dict[str, Any] = {"seriesIds": [SERIES_ID], "monitored": False}


@pytest.mark.parametrize(
    "body",
    [
        *(
            {**GOOD, key: value}
            for key, value in {
                "monitorNewItems": "all",
                "qualityProfileId": 4,
                "seriesType": "daily",
                "seasonFolder": False,
                "rootFolderPath": "/media/other",
                "tags": [1],
                "applyTags": "replace",
                "moveFiles": False,
                "deleteFiles": False,
                "addImportListExclusion": False,
                "Monitored": True,
            }.items()
        ),
        {**GOOD, "seriesIds": [SERIES_ID, SERIES_ID + 1]},
        {**GOOD, "seriesIds": [SERIES_ID, SERIES_ID]},
        {**GOOD, "seriesIds": []},
        {**GOOD, "seriesIds": SERIES_ID},
        {**GOOD, "seriesIds": [str(SERIES_ID)]},
        {**GOOD, "seriesIds": [True]},
        {**GOOD, "seriesIds": [0]},
        {**GOOD, "seriesIds": [7.0]},
        {**GOOD, "monitored": "false"},
        {**GOOD, "monitored": 0},
        {**GOOD, "monitored": None},
        {"seriesIds": [SERIES_ID]},
        {"monitored": False},
        {},
    ],
    ids=repr,
)
def test_the_write_rule_takes_nothing_else(body: dict[str, Any]) -> None:
    """Asked of the rule itself, with no expected request in the way."""
    with pytest.raises(RequestNotAllowed):
        build_write_request(
            WriteList("sonarr", (action.SET_SERIES,)), action.SET_SERIES.name, BASE, body=body
        )


@pytest.mark.parametrize(
    "extra",
    [{"query": {"moveFiles": "false"}}, {"path": {"id": SERIES_ID}}],
    ids=["query", "path"],
)
def test_the_write_rule_takes_no_query_or_path(extra: dict[str, Any]) -> None:
    with pytest.raises(RequestNotAllowed):
        build_write_request(
            WriteList("sonarr", (action.SET_SERIES,)),
            action.SET_SERIES.name,
            BASE,
            body=GOOD,
            **extra,
        )


def forged(**changed: Any) -> Plan:
    good = {
        "target": Target("series:7:tvdb:900001", "Made Up"),
        "changes": (Change("monitored", True, False),),
        "facts": {"series_id": SERIES_ID, "tvdb_id": TVDB_ID, "monitored": True},
    }
    return Plan(**{**good, **changed})


FACTS: dict[str, Any] = {"series_id": SERIES_ID, "tvdb_id": TVDB_ID, "monitored": True}
UNCLEAR = {
    "no change listed": forged(changes=()),
    "no change": forged(changes=(), no_change=True),
    "other field": forged(changes=(Change("seasonFolder", True, False),)),
    "other old": forged(changes=(Change("monitored", False, True),)),
    "same value": forged(changes=(Change("monitored", True, True),)),
    "text": forged(changes=(Change("monitored", True, "false"),)),
    "two": forged(changes=(Change("monitored", True, False),) * 2),
    "no series id": forged(facts={k: v for k, v in FACTS.items() if k != "series_id"}),
    "a text id": forged(facts={**FACTS, "series_id": "7"}),
    "no tvdb id": forged(facts={**FACTS, "tvdb_id": None}),
    "no monitored fact": forged(facts={k: v for k, v in FACTS.items() if k != "monitored"}),
}


@pytest.mark.parametrize("plan", UNCLEAR.values(), ids=UNCLEAR.keys())
async def test_a_plan_with_nothing_clear_to_send_sends_nothing(plan: Plan) -> None:
    with pytest.raises(ValueError, match="this plan"):
        action.expected_request(plan)
    app = FakeSonarr()
    context = Context(app, forged())
    with pytest.raises(ValueError, match="this plan"):
        await action.apply(context, plan)
    assert app.log == []


async def test_apply_with_two_instances_sends_nothing() -> None:
    app = FakeSonarr()
    plan = await planned(app)
    context = Context(app, plan, names=(INSTANCE, "sonarr-4k"))
    with pytest.raises(ValueError, match="too many values"):
        await action.apply(context, plan)
    assert app.writes == []


# --- the one request a plan may send -------------------------------------------------------------


async def test_the_expected_request_comes_from_the_plan_alone() -> None:
    plan = await planned(FakeSonarr())
    assert SET_MONITORED.expected is action.expected_request
    assert action.expected_request(plan) == ExpectedRequest(
        rule="sonarr_edit_series_monitored",
        body={"seriesIds": [SERIES_ID], "monitored": False},
    )


@pytest.mark.parametrize(
    "body",
    [
        {"seriesIds": [SERIES_ID + 1], "monitored": False},
        {"seriesIds": [SERIES_ID], "monitored": True},
    ],
    ids=["another id", "another value"],
)
async def test_an_apply_that_sends_another_than_the_plan_is_stopped(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]
) -> None:
    app = FakeSonarr()
    plan = await planned(app)
    context = Context(app, plan)
    monkeypatch.setattr(
        action,
        "expected_request",
        lambda _: ExpectedRequest(rule=action.SET_SERIES.name, body=body),
    )
    with pytest.raises(RequestNotAllowed):
        await action.apply(context, plan)
    assert app.writes == []


@pytest.mark.parametrize(
    "changed",
    [
        {"facts": {**FACTS, "series_id": SERIES_ID + 1}},
        {"facts": {**FACTS, "monitored": False}, "changes": (Change("monitored", False, True),)},
    ],
    ids=["another series", "another value"],
)
async def test_an_apply_of_another_plan_than_the_senders_is_stopped(
    changed: dict[str, Any],
) -> None:
    app = FakeSonarr()
    plan = await planned(app)
    context = Context(app, plan)
    with pytest.raises(RequestNotAllowed):
        await action.apply(context, replace(plan, **changed))
    assert app.writes == []


# --- the read back ------------------------------------------------------------------------------


async def test_a_value_that_did_not_change_is_drift() -> None:
    app = FakeSonarr()
    app.stores = False
    plan = await planned(app)
    result = await action.apply(Context(app, plan), plan)
    assert result.outcome is Outcome.DRIFT
    assert result.observed == (Change("monitored", False, True),)
    assert app.writes == [PUT]


@pytest.mark.parametrize(
    ("changed", "observed"),
    [
        ({"tvdbId": TVDB_ID + 1}, (Change("tvdbId", TVDB_ID, TVDB_ID + 1),)),
        ({"id": SERIES_ID + 1}, (Change("id", SERIES_ID, SERIES_ID + 1),)),
        (
            {"id": SERIES_ID + 1, "tvdbId": TVDB_ID + 1},
            (
                Change("id", SERIES_ID, SERIES_ID + 1),
                Change("tvdbId", TVDB_ID, TVDB_ID + 1),
            ),
        ),
    ],
    ids=["tvdb id", "id", "both"],
)
async def test_another_series_under_the_id_is_drift(
    changed: dict[str, Any], observed: tuple[Change, ...]
) -> None:
    app = FakeSonarr()
    other = json.dumps({**SERIES, "monitored": False, **changed}).encode()
    app.faults[("GET", SERIES_PATH, 2)] = answer(200, other)
    plan = await planned(app)
    result = await action.apply(Context(app, plan), plan)
    assert result.outcome is Outcome.DRIFT
    assert result.observed == observed


@pytest.mark.parametrize(
    "fault",
    [
        answer(404),
        answer(500),
        answer(200, b"not json"),
        answer(200, b'{"id": 7}'),
        cut(httpx.ReadError),
        cut(httpx.ConnectError),
        cut(httpx.ReadTimeout),
    ],
    ids=["gone", "500", "not json", "no monitored", "dropped", "unreachable", "timeout"],
)
async def test_a_read_back_that_fails_is_unverified(fault: Fault) -> None:
    app = FakeSonarr()
    app.faults[("GET", SERIES_PATH, 2)] = fault
    plan = await planned(app)
    assert await applied(app, plan) is Outcome.APPLIED_UNVERIFIED
    assert app.log == [*READS, PUT, READ_BACK]


# --- the send: once; its errors pass, but for a lost answer ---------------------------------------


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        (cut(httpx.ConnectError), WriteNotSent),
        (answer(400), WriteRefused),
        (answer(401), WriteRefused),
        (answer(404), WriteRefused),
    ],
    ids=["unreachable", "400", "401", "404"],
)
async def test_a_send_that_fails_is_not_sent_again(fault: Fault, error: type[Exception]) -> None:
    app = FakeSonarr()
    app.faults[(*PUT, 1)] = fault
    plan = await planned(app)
    with pytest.raises(error):
        await action.apply(Context(app, plan), plan)
    # One try, and no read back: the write client's error is the whole answer.
    assert app.log == [*READS, PUT]


@pytest.mark.parametrize(
    "fault",
    [
        cut(httpx.ReadError),
        cut(httpx.RemoteProtocolError),
        cut(httpx.ReadTimeout),
        answer(500),
        answer(307),
    ],
    ids=["read", "cut", "timeout", "500", "307"],
)
async def test_a_lost_answer_is_read_back_once_and_never_sent_again(fault: Fault) -> None:
    app = FakeSonarr()
    app.faults[(*PUT, 1)] = fault
    plan = await planned(app)
    result = await action.apply(Context(app, plan), plan)
    assert result == ApplyResult(Outcome.UNKNOWN, (Change("monitored", False, True),))
    assert app.log == [*READS, PUT, READ_BACK]


async def test_a_series_deleted_before_the_send_is_not_known_to_be_done() -> None:
    """Sonarr answers 500 for an id it has no series for. The plan read right before the send
    finds a series that is gone; only one deleted after that read gets this far."""
    app = FakeSonarr()
    plan = await planned(app)
    app.series["id"] = SERIES_ID + 1
    result = await action.apply(Context(app, plan), plan)
    assert result.outcome is Outcome.UNKNOWN
    assert not result.proven
    assert app.log == [*READS, PUT, READ_BACK]


async def test_the_same_call_twice_sends_once() -> None:
    app = FakeSonarr()
    assert await applied(app, await planned(app)) is Outcome.APPLIED
    again = await planned(app)
    assert again.no_change
    assert app.writes == [PUT]


async def test_the_same_plan_applied_twice_with_one_sender_sends_once() -> None:
    app = FakeSonarr()
    plan = await planned(app)
    context = Context(app, plan)
    await action.apply(context, plan)
    with pytest.raises(ClientUsed):
        await action.apply(context, plan)
    assert app.writes == [PUT]


# --- between two plans --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        lambda app: app.series.update(monitored=False),
        lambda app: app.series.update(title="Another Title"),
        lambda app: app.series.update(year=2020),
        lambda app: app.status.update(startTime="2030-01-02T00:00:00Z"),
        lambda app: app.status.update(instanceName="Other"),
    ],
    ids=["monitored", "title", "year", "restarted", "renamed"],
)
async def test_a_second_plan_finds_what_changed(change: Callable[[FakeSonarr], None]) -> None:
    app = FakeSonarr()
    first = await planned(app)
    change(app)
    second = await planned(app)
    assert second.facts != first.facts
    assert app.writes == []


async def test_another_series_under_the_id_refuses_the_second_plan() -> None:
    app = FakeSonarr()
    await planned(app)
    app.series["tvdbId"] = TVDB_ID + 1
    assert (await refused(app)).code == "target_mismatch"


async def test_a_second_plan_is_the_same_where_only_other_fields_changed() -> None:
    app = FakeSonarr()
    first = await planned(app)
    app.series["qualityProfileId"] = 9
    app.series["tags"] = [5]
    assert (await planned(app)).facts == first.facts
