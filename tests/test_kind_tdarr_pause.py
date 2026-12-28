"""Tdarr's Pause all nodes (#643): read from the one settings record, of which nothing else is
returned or logged; unknown is never "not paused"; and every node with workers paused by its own
switch."""

from __future__ import annotations

import json
import logging
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import call, dumped
from test_kind_tdarr import CRUD, LIBRARIES, NODES, answers, node, post

from mcparr.kinds import tdarr as td
from mcparr.kinds.common import get_json as get_json_as_it_is
from mcparr.kinds.tdarr import REQUESTS, TDARR
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolOutput, result_text

pytestmark = pytest.mark.anyio

TOOLS = ["tdarr_nodes", "tdarr_queue"]
SECRETS = {
    "apiKey": "fake-api-key-1111",
    "password": "fake-password-2222",
    "adminEmail": "user@example.com",
    "serverUrl": "http://user:fake-password-3333@192.0.2.55/",
    "extraSetting": "fake-setting-4444",
}


def settings(answer: object, status: int = 200) -> Any:
    """A cruddb that answers the settings record with ``answer`` and lists the libraries."""

    def crud(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["data"]["collection"] != "SettingsGlobalJSONDB":
            return httpx.Response(200, json=LIBRARIES)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, bytes):
            return httpx.Response(status, content=answer)
        return httpx.Response(status, json=answer)

    return crud


def record(pause: object) -> dict[str, object]:
    return {"_id": "globalsettings", "pauseAllNodes": pause, **SECRETS}


def shown(output: ToolOutput) -> str:
    return result_text(output, output.model_dump(mode="json"))


async def run(
    name: str, answer: object, status: int = 200, overrides: dict[str, object] | None = None
) -> Any:
    output, context = await call(
        TDARR, name, answers(**{CRUD: settings(answer, status), **(overrides or {})})
    )
    return output, context


# --- the request ---------------------------------------------------------------------------------


def test_the_settings_read_is_pinned_to_one_record() -> None:
    good = {"collection": "SettingsGlobalJSONDB", "mode": "getById", "docID": "globalsettings"}
    REQUESTS.match(post(CRUD, {"data": good}))
    for data in (
        {**good, "docID": "other"},
        {**good, "mode": "getAll"},
        {**good, "mode": "update", "obj": {"pauseAllNodes": True}},
        {**good, "obj": {"pauseAllNodes": True}},
        {"collection": "SettingsGlobalJSONDB", "mode": "getById"},
        {**good, "collection": "UsersJSONDB"},
    ):
        with pytest.raises(RequestNotAllowed):
            REQUESTS.match(post(CRUD, {"data": data}))


@pytest.mark.parametrize("name", TOOLS)
async def test_the_tool_sends_exactly_that_request(name: str) -> None:
    _, context = await run(name, record(False))
    sent = [json.loads(r.content)["data"] for r in context.sent if r.url.path == CRUD]
    assert {
        "collection": "SettingsGlobalJSONDB",
        "mode": "getById",
        "docID": "globalsettings",
    } in sent


# --- what the value means ------------------------------------------------------------------------


@pytest.mark.parametrize("name", TOOLS)
@pytest.mark.parametrize("pause", [True, "manual", "cache"])
async def test_all_nodes_paused_is_said(name: str, pause: object) -> None:
    output, _ = await run(name, record(pause))
    assert output.all_nodes_paused is True
    assert td.ALL_PAUSED in output.text()
    assert td.ALL_PAUSED in output.own_notes()


@pytest.mark.parametrize("name", TOOLS)
async def test_a_record_of_many_keys_is_read(name: str) -> None:
    many = {f"setting{n}": "x" * 200 for n in range(200)}
    output, _ = await run(name, {**record("manual"), **many})
    assert output.all_nodes_paused is True


@pytest.mark.parametrize(
    ("pause", "lines"),
    [
        ("manual", ["(paused by Pause all nodes)", "(paused by Pause all nodes and by its own"]),
        (False, ["(paused)"]),
    ],
)
async def test_a_node_line_does_not_read_as_running_while_all_are_paused(
    pause: object, lines: list[str]
) -> None:
    output, _ = await run("tdarr_nodes", record(pause))
    for line in lines:
        assert line in output.text()
    assert [n.paused for n in output.nodes] == [False, True]  # each node's own switch


async def test_no_unknown_line_for_the_workers_while_all_are_paused() -> None:
    nodes = {"n": limited(None, {"transcodecpu": 1})}
    paused, _ = await run("tdarr_queue", record("manual"), overrides={NODES: nodes})
    assert paused.worker_nodes_paused is None
    assert td.ALL_PAUSED in paused.text()
    assert td.WORKER_NODES_UNKNOWN not in paused.text()


async def test_both_unknown_lines_are_said_when_neither_can_be_told() -> None:
    nodes = {"n": limited(None, {"transcodecpu": 1})}
    output, _ = await run("tdarr_queue", b"", overrides={NODES: nodes})
    assert (output.all_nodes_paused, output.worker_nodes_paused) == (None, None)
    assert td.ALL_PAUSED_UNKNOWN in output.text()
    assert td.WORKER_NODES_UNKNOWN in output.text()


@pytest.mark.parametrize("name", TOOLS)
async def test_not_paused(name: str) -> None:
    output, _ = await run(name, record(False))
    assert output.all_nodes_paused is False
    assert "Pause all nodes" not in output.text()


VALUES: tuple[object, ...] = (
    None,
    0,
    1,
    "false",
    "true",
    "Manual",
    "schedule",
    "",
    [],
    {},
)
UNREAD: list[tuple[object, int]] = [
    *((record(value), 200) for value in VALUES),
    ({"_id": "globalsettings", **SECRETS}, 200),
    ({"_id": "globalsettings", "softPauseAllNodes": True}, 200),
    (b"", 200),  # how Tdarr 3.11.00 answers for a record it does not have
    ({}, 200),
    ([record(False)], 200),
    (b"null", 200),
    (b"not json fake-password-2222", 200),
    (record(False), 400),
    (record(False), 401),
    (record(False), 500),
    (httpx.ConnectError("fake-password-2222"), 200),
    (httpx.ReadTimeout("slow"), 200),
]


@pytest.mark.parametrize("name", TOOLS)
@pytest.mark.parametrize(("answer", "status"), UNREAD)
async def test_what_cannot_be_read_is_unknown_and_the_tool_still_answers(
    name: str, answer: object, status: int
) -> None:
    output, _ = await run(name, answer, status)
    assert output.all_nodes_paused is None
    assert td.ALL_PAUSED_UNKNOWN in output.text()
    assert output.total == 2
    assert "fake-password" not in shown(output)


# --- nothing else of the record ------------------------------------------------------------------


@pytest.mark.parametrize("name", TOOLS)
@pytest.mark.parametrize(
    ("pause", "status"), [(True, 200), (False, 200), (SECRETS["extraSetting"], 200), (True, 500)]
)
async def test_nothing_else_of_the_settings_record_is_returned_or_logged(
    name: str, pause: object, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    output, _ = await run(name, record(pause), status)
    read = output.all_nodes_paused is not None
    assert len(pause_lines(caplog)) == (0 if read else 1)
    for text in (shown(output) + dumped(output), caplog.text):
        for secret in SECRETS.values():
            assert secret not in text
        for key in SECRETS:
            assert key not in text


# --- the log line, and a read that hangs ----------------------------------------------------------


def pause_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == td.__name__]


@pytest.mark.parametrize(
    ("answer", "status", "reason"),
    [
        (record(SECRETS["extraSetting"]), 200, "no known value"),
        (b"", 200, "UnexpectedAnswer"),
        (record(False), 500, "ServiceError"),
        (httpx.ConnectError("fake-password-2222"), 200, "ServiceError"),
    ],
)
async def test_an_unread_setting_is_one_log_line_with_the_reasons_type_alone(
    answer: object, status: int, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    await run("tdarr_nodes", answer, status)
    assert pause_lines(caplog) == [
        f"tdarr instance main: Pause all nodes could not be read ({reason})"
    ]
    assert [r.levelno for r in caplog.records if r.name == td.__name__] == [logging.WARNING]


def hang(monkeypatch: pytest.MonkeyPatch, before: Any = lambda: None) -> None:
    """Make the settings read never answer; ``before`` runs as it starts."""

    async def get_json(client: Any, rule: str, **kwargs: Any) -> Any:
        if rule != "pause_all":
            return await get_json_as_it_is(client, rule, **kwargs)
        before()
        await anyio.sleep_forever()

    monkeypatch.setattr(td, "get_json", get_json)


def test_the_settings_read_has_a_short_limit_of_its_own() -> None:
    assert td.PAUSE_SECONDS == 10.0


@pytest.mark.parametrize("name", TOOLS)
async def test_a_hanging_read_is_given_up_and_unknown(
    name: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(td, "PAUSE_SECONDS", 0.01)
    hang(monkeypatch)
    with anyio.fail_after(5):
        output, _ = await run(name, record(False))
    assert output.all_nodes_paused is None
    assert output.total == 2
    assert pause_lines(caplog) == [
        "tdarr instance main: Pause all nodes could not be read (TimeoutError)"
    ]


@pytest.mark.parametrize("name", TOOLS)
async def test_a_cancel_from_outside_is_not_swallowed(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = anyio.CancelScope()
    hang(monkeypatch, outer.cancel)
    answered = False
    with anyio.fail_after(5), outer:
        await run(name, record(False))
        answered = True
    assert outer.cancelled_caught
    assert not answered


# --- every node with workers paused by its own switch ---------------------------------------------


def with_workers(paused: object, limit: object = 1) -> dict[str, Any]:
    return node(nodePaused=paused, workers={}, workerLimits={"transcodecpu": limit})


def without_workers(paused: object = False) -> dict[str, Any]:
    return node(nodePaused=paused, workers={}, workerLimits=dict.fromkeys(td.WORKER_TYPES, 0))


def limited(paused: object, limits: object) -> dict[str, Any]:
    return node(nodePaused=paused, workers={}, workerLimits=limits)


ODD_LIMITS = {"transcodecpu": 0, "transcodegpu": "2", "healthcheckcpu": "x"}


@pytest.mark.parametrize(
    ("nodes", "expected"),
    [
        ([with_workers(True)], True),
        ([with_workers(True), without_workers()], True),
        ([with_workers(True), with_workers(True)], True),
        ([with_workers(True), with_workers(False)], False),
        ([with_workers(False), with_workers(None)], False),
        ([without_workers()], False),
        ([without_workers(True)], False),
        ([], False),
        ([with_workers(None)], None),
        ([with_workers(True), with_workers(None)], None),
        ([with_workers(True), node(nodePaused=False, workers={}, workerLimits=None)], None),
        ([with_workers(True), node(nodePaused=True, workers={}, workerLimits=None)], True),
        ([without_workers(None)], False),
        ([limited(True, None)], None),
        ([without_workers(), limited(True, None)], None),
        ([with_workers(True), limited(False, ODD_LIMITS)], None),
        ([limited(False, None)], None),
        ([limited(False, {"transcodecpu": 0})], None),
        ([limited(True, ODD_LIMITS), with_workers(False)], False),
    ],
)
async def test_every_node_with_workers_paused(
    nodes: list[dict[str, Any]], expected: bool | None
) -> None:
    found = {f"node-{n}": {**entry, "_id": f"node-{n}"} for n, entry in enumerate(nodes)}
    output, _ = await run("tdarr_queue", record(False), overrides={NODES: found})
    assert output.worker_nodes_paused is expected
    assert (td.WORKER_NODES_PAUSED in output.text()) is (expected is True)
    assert (td.WORKER_NODES_UNKNOWN in output.text()) is (expected is None)
