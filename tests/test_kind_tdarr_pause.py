"""Tdarr's Pause all nodes (#643): read from the one settings record, of which nothing else is
returned or logged; unknown is never "not paused"; and every node with workers paused by its own
switch."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from kind_harness import call, dumped
from test_kind_tdarr import CRUD, LIBRARIES, NODES, answers, node, post

from mcparr.kinds import tdarr as td
from mcparr.kinds.tdarr import REQUESTS, TDARR
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolError, ToolOutput, result_text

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
    try:
        output, _ = await run(name, record(pause), status)
        seen = shown(output) + dumped(output)
    except ToolError as error:  # pragma: no cover - the tool must not fail here
        pytest.fail(f"the tool failed: {type(error).__name__}")
    for text in (seen, caplog.text):
        for secret in SECRETS.values():
            assert secret not in text
        for key in SECRETS:
            assert key not in text


# --- every node with workers paused by its own switch ---------------------------------------------


def with_workers(paused: object, limit: object = 1) -> dict[str, Any]:
    return node(nodePaused=paused, workers={}, workerLimits={"transcodecpu": limit})


def without_workers(paused: object = False) -> dict[str, Any]:
    return node(nodePaused=paused, workers={}, workerLimits={"transcodecpu": 0, "transcodegpu": 0})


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
