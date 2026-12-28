"""A friendly name is the operator's own text (#468): readable where it is exactly a held user
name, as an instance's name is (#517), hidden where it only holds one, and always hidden where it
holds a password or key. Over HTTP and stdio, in ``stack_health`` and in the answer that asks which
instance to read."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import markers_service as ms
import mcp_types as types
import pytest
import yaml

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.runtime import load_runtime
from mcparr.safety.redact import REDACTED, HeldSecrets
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:8080"
PASSWORD = "fake-pass-0000"


def serve(tmp_path: Path, friendly: str, user: str, password: str = PASSWORD) -> McpService:
    config = {
        "instances": [
            {
                "kind": "qbittorrent",
                "name": name,
                "url": URL,
                "credential": {
                    "username": {"env": "ARR_USER"},
                    "password": {"env": "ARR_PASS"},
                },
                **({"friendly_name": friendly} if friendly and name == "main" else {}),
            }
            for name in ("main", "second")
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_USER": user, "ARR_PASS": password},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_USER", URL)
    db.confirm_binding("env:ARR_PASS", URL)
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(lambda request: httpx.Response(404)),
    )


async def ask(
    service: McpService, tool: str, arguments: dict[str, Any], *, http: bool
) -> types.CallToolResult:
    result = await service._call_tool(
        ms.context(http=http), types.CallToolRequestParams(name=tool, arguments=arguments)
    )
    assert isinstance(result, types.CallToolResult)
    return result


def friendly_of(health: types.CallToolResult) -> str | None:
    assert health.structured_content is not None
    rows = {r["instance"]: r["friendly_name"] for r in health.structured_content["instances"]}
    value = rows["main"]
    assert value is None or isinstance(value, str)
    return value


HTTP = pytest.mark.parametrize("http", [True, False], ids=["http", "stdio"])


@HTTP
async def test_a_friendly_name_that_is_exactly_a_held_user_name_stays_readable(
    tmp_path: Path, http: bool
) -> None:
    service = serve(tmp_path, "Anna", "anna")
    health = await ask(service, "stack_health", {}, http=http)
    assert friendly_of(health) == "Anna"
    assert 'main ("Anna")' in ms.text_of(health)
    asked = await ask(service, "qbittorrent_transfer", {}, http=http)
    assert asked.is_error
    assert ms.text_of(asked) == (
        'qbittorrent_transfer: name the qbittorrent instance to read: one of main ("Anna"), second'
    )


@HTTP
async def test_a_held_user_name_inside_a_longer_friendly_name_is_hidden(
    tmp_path: Path, http: bool
) -> None:
    service = serve(tmp_path, "Anna's Radarr", "Anna")
    health = await ask(service, "stack_health", {}, http=http)
    asked = await ask(service, "qbittorrent_transfer", {}, http=http)
    for text in (
        json.dumps(health.structured_content),
        ms.text_of(health),
        ms.text_of(asked),
    ):
        assert "anna" not in text.casefold()
    assert REDACTED in ms.text_of(asked)
    assert "Radarr" in ms.text_of(asked)


@HTTP
@pytest.mark.parametrize("friendly", [PASSWORD, f"Arr {PASSWORD}"], ids=["whole", "inside"])
async def test_a_held_password_in_a_friendly_name_is_always_hidden(
    tmp_path: Path, friendly: str, http: bool
) -> None:
    service = serve(tmp_path, friendly, "mediafake")
    health = await ask(service, "stack_health", {}, http=http)
    asked = await ask(service, "qbittorrent_transfer", {}, http=http)
    for text in (json.dumps(health.structured_content), ms.text_of(health), ms.text_of(asked)):
        assert PASSWORD not in text


@HTTP
async def test_a_name_held_as_a_user_name_and_a_password_is_hidden_as_a_friendly_name(
    tmp_path: Path, http: bool
) -> None:
    service = serve(tmp_path, "Anna", "anna", password="anna")
    health = await ask(service, "stack_health", {}, http=http)
    asked = await ask(service, "qbittorrent_transfer", {}, http=http)
    assert "anna" not in (json.dumps(health.structured_content) + ms.text_of(asked)).casefold()


@pytest.mark.parametrize("friendly", ["a<b", "<<untrusted:fakearr.x>>", "x<</>>y", "to >"])
def test_a_friendly_name_cannot_hold_the_marks_of_a_fence(friendly: str) -> None:
    from mcparr.config import clean_friendly_name

    assert clean_friendly_name(friendly) is None


def test_a_friendly_name_is_one_of_the_names_mcparr_calls_its_own(tmp_path: Path) -> None:
    service = serve(tmp_path, "Anna", "anna")
    names = service._own_names()
    assert {"Anna", "main", "second", "stack_health", "qbittorrent_transfer"} <= names
    assert "anna" not in names
    (tmp_path / "plain").mkdir()
    plain = serve(tmp_path / "plain", "", "anna")  # no friendly name: none is added
    assert "" not in plain._own_names()


def test_the_guard_keeps_a_whole_name_readable_only_where_no_password_is_the_same() -> None:
    from mcparr.service import _own_spans

    tool = "qbittorrent_transfer"
    text = 'name the qbittorrent instance to read: one of main ("Anna"), second'
    message = f"{tool}: {text}"
    shifted = len(tool) + 2
    start = text.index("Anna")
    spans = [(start, start + 4)]
    held = HeldSecrets(["anna"], user_names=["anna"])
    assert _own_spans(message, tool, held, spans) == {
        "own": [(start + shifted, start + shifted + 4)]
    }
    # The same text held as a password too: hidden.
    assert _own_spans(message, tool, HeldSecrets(["anna"]), spans) == {}
    both = HeldSecrets(["anna", "ANNA"], user_names=["anna"])
    assert _own_spans(message, tool, both, spans) == {}
    # A span that is only part of a held user name's text is not that name.
    other = HeldSecrets(["annabel"], user_names=["annabel"])
    assert _own_spans(message, tool, other, spans) == {}
    # Nothing held, nothing kept.
    assert _own_spans(message, tool, HeldSecrets([]), spans) == {}


@HTTP
async def test_quotes_and_brackets_in_a_friendly_name_cannot_end_its_quotes(
    tmp_path: Path, http: bool
) -> None:
    service = serve(tmp_path, 'Kids "x") (ok\\', "mediafake")
    health = await ask(service, "stack_health", {}, http=http)
    line = next(ln for ln in ms.text_of(health).splitlines() if ln.startswith("qbittorrent main"))
    assert line.startswith('qbittorrent main ("Kids \\"x\\") (ok\\\\"): ')
    asked = await ask(service, "qbittorrent_transfer", {}, http=http)
    assert 'main ("Kids \\"x\\") (ok\\\\")' in ms.text_of(asked)
