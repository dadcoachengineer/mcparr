"""The settings of #333 step 4b through the MCP service: what a service's results and errors show,
the line that says so, Activity's column, the snapshot a call keeps, and what Activity, the log
and the export always hide (credentials, addresses, email addresses and user names). The rules of
the masking itself are in ``tests/safety/test_shown.py``.
"""

from __future__ import annotations

import dataclasses
import json
import threading
import time
from pathlib import Path
from typing import Any

import markers_service as ms
import mcp_types as types
import pytest
import yaml
from test_service_reads import KINDS as READ_KINDS
from test_service_reads import SEERR_KEY, SEERR_URL, SONARR_KEY, SONARR_URL
from test_service_reads import call as client_call

import mcparr.masking_policy as policy_module
from mcparr import service as service_module
from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.masking_policy import capabilities
from mcparr.runtime import Runtime, load_runtime
from mcparr.safety import shown as shown_module
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

ADDRESS = "192.0.2.5"
EMAIL = "amy@example.com"
TEXT = f"up on {ADDRESS} for {EMAIL}"
SECRET = "fake-key-0000-abcd"


@pytest.fixture(autouse=True)
def _fakenum_is_on_the_masker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        policy_module, "DECLARING", policy_module.DECLARING | frozenset({ms.KIND, "seerr"})
    )


def load(data_dir: Path, shown: dict[str, dict[str, str]] | None, key: str = SECRET) -> Runtime:
    document: dict[str, Any] = {"instances": [{"kind": ms.KIND, "name": "main"}]}
    document["instances"][0]["credential"] = {"api_key": {"env": "NUM_KEY"}}
    if shown is not None:
        document["masking"] = {"services": shown}
    (data_dir / "config.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return load_runtime(
        data_dir,
        kinds={k: v.schema for k, v in ms.KINDS.items()},
        tools=tool_names(ms.KINDS),
        env={"NUM_KEY": key},
        create_credentials=True,
        masking=capabilities(ms.KINDS),
    )


def make(data_dir: Path, shown: dict[str, dict[str, str]] | None = None) -> McpService:
    return McpService(
        runtime=load(data_dir, shown),
        kinds=ms.KINDS,
        db=Database(data_dir / "mcparr.db"),
        health=Health(),
    )


def fresh(base: Path, name: str) -> Path:
    (base / name).mkdir()
    return base / name


def everything() -> dict[str, dict[str, str]]:
    return {ms.KIND: {"address": "show", "email": "show", "user_name": "show"}}


def shown_text(result: types.CallToolResult) -> str:
    return json.dumps(result.structured_content) + ms.text_of(result)


# --- the default changes nothing --------------------------------------------------------------


@pytest.mark.parametrize("config", [None, {}, {ms.KIND: {}}, {ms.KIND: {"address": "mask"}}])
async def test_the_default_settings_give_a_result_with_no_line_and_no_address(
    tmp_path: Path, config: dict[str, Any] | None
) -> None:
    service = make(tmp_path, config)
    result = await ms.call(service, ms.Case(texts=[TEXT]), http=False)
    assert ms.text_of(result).startswith("main: 1 of 1")  # no line before the result
    assert "Kinds shown" not in shown_text(result)
    assert ADDRESS not in shown_text(result)
    assert EMAIL not in shown_text(result)
    [entry] = service._db.recent_activity()
    assert entry.masking_shown is None


# --- a kind shown ---------------------------------------------------------------------------------


async def test_a_shown_kind_is_in_the_result_with_the_line_and_in_activity(tmp_path: Path) -> None:
    service = make(tmp_path, {ms.KIND: {"address": "show"}})
    result = await ms.call(service, ms.Case(texts=[TEXT]), http=True)
    assert ms.text_of(result).startswith("Kinds shown: address\nmain: 1 of 1")
    assert result.structured_content is not None
    assert result.structured_content["items"] == [
        f"<<untrusted:fakenum.item>>up on {ADDRESS} for [REDACTED-EMAIL-1]<</>>"
    ]
    assert EMAIL not in shown_text(result)
    [entry] = service._db.recent_activity()
    assert entry.masking_shown == "address"


async def test_an_error_follows_the_setting_and_carries_the_line(tmp_path: Path) -> None:
    case = ms.Case(error=f"the host {ADDRESS} refused {EMAIL} with {SECRET}")
    plain = await ms.call(make(fresh(tmp_path, "a")), case)
    assert plain.is_error
    assert ADDRESS not in ms.text_of(plain)
    assert "Kinds shown" not in ms.text_of(plain)
    service = make(fresh(tmp_path, "b"), {ms.KIND: {"address": "show"}})
    result = await ms.call(service, case, http=False)
    text = ms.text_of(result)
    assert result.is_error
    assert text.startswith("Kinds shown: address\n")
    assert ADDRESS in text
    assert EMAIL not in text
    assert SECRET not in text


async def test_a_validation_error_and_an_unknown_tool_are_masked_as_before(tmp_path: Path) -> None:
    service = make(tmp_path, everything())
    unknown = await service._call_tool(
        ms.context(http=False), types.CallToolRequestParams(name=f"x{ADDRESS}", arguments={})
    )
    assert "Kinds shown" not in ms.text_of(unknown)
    assert ADDRESS not in ms.text_of(unknown)
    invalid = await service._call_tool(
        ms.context(http=False),
        types.CallToolRequestParams(name="fakenum_read", arguments={"limit": ADDRESS}),
    )
    assert invalid.is_error
    assert ms.text_of(invalid).startswith("Kinds shown: address, email, user_name\n")


async def test_no_setting_shows_a_credential_in_a_result_or_an_error(tmp_path: Path) -> None:
    service = make(tmp_path, everything())
    held_text = f"{SECRET} then {SECRET.upper()} and %66ake-key-0000-abcd and {ADDRESS}"
    ok = await ms.call(service, ms.Case(texts=[held_text], note=held_text), http=True)
    bad = await ms.call(service, ms.Case(error=held_text), http=True)
    for result in (ok, bad):
        shown = shown_text(result)
        assert SECRET not in shown
        assert SECRET.upper() not in shown
        assert "%66ake-key-0000-abcd" not in shown
        assert ADDRESS in shown


# --- what MCParr writes down never follows a setting ----------------------------------------------


async def test_activity_the_log_and_labels_mask_every_kind_under_the_widest_setting(
    tmp_path: Path,
) -> None:
    service = make(tmp_path, everything())
    held = service._held
    arguments = {"instance": f"{EMAIL} {ADDRESS}", "x": 1}
    with shown_module.calling(service.runtime.policy, ms.KIND):
        assert service_module._activity_arguments(held, arguments).count("[REDACTED") == 2
        assert ADDRESS in service_module._for_assistant(TEXT)
        for masked in (service_module._for_record(TEXT), service_module._held_label(held, TEXT)):
            assert ADDRESS not in masked
            assert EMAIL not in masked
        with holding(HeldSecrets((SECRET,))):
            assert ADDRESS in service_module._error_label(held, TEXT)
    result = await ms.call(service, ms.Case(texts=[TEXT]), http=False)
    assert ADDRESS in shown_text(result)
    # the call's entry holds no address, only the kinds shown
    [entry] = service._db.recent_activity()
    assert (ADDRESS not in entry.arguments, entry.masking_shown) == (
        True,
        "address,email,user_name",
    )
    rows = json.dumps([vars(e) for e in service._db.recent_activity()])
    assert ADDRESS not in rows
    assert EMAIL not in rows


async def test_the_error_text_is_not_what_the_log_gets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = make(tmp_path, everything())
    case = ms.Case(texts=[], error=f"refused {ADDRESS}")
    with caplog.at_level("DEBUG"):
        result = await ms.call(service, case, http=False)
    assert ADDRESS in ms.text_of(result)
    assert ADDRESS not in caplog.text


# --- one snapshot for a call ----------------------------------------------------------------------


async def test_a_save_in_the_middle_of_a_call_is_for_the_next_call(tmp_path: Path) -> None:
    service = make(fresh(tmp_path, "a"))
    widened = load(fresh(tmp_path, "b"), {ms.KIND: {"address": "show"}})
    texts = [f"{n} {ADDRESS}" for n in range(6)]
    # Two worker threads, 0.15 s a text: the swap at 0.2 s comes while the later texts wait.
    case = ms.Case(texts=texts, delays=[0.15])
    timer = threading.Timer(0.2, service.use, args=(widened,))
    timer.start()
    started = time.monotonic()
    first = await ms.call(service, case, http=False)
    timer.join()
    assert time.monotonic() - started > 0.3  # the swap came inside the call
    shown = shown_text(first)
    assert ADDRESS not in shown
    assert "Kinds shown" not in shown
    second = await ms.call(service, case, http=False)
    assert ms.text_of(second).startswith("Kinds shown: address\n")
    assert shown_text(second).count(ADDRESS) >= 6  # all by the new, with no restart


# --- the service that was called decides, not the name in the fence -------------------------------


def seerr_service(tmp_path: Path, shown: dict[str, dict[str, str]]) -> McpService:
    config = {
        "instances": [
            {
                "kind": "seerr",
                "name": "s",
                "url": SEERR_URL,
                "credential": {"api_key": {"env": "SEERR_KEY"}},
            },
            {
                "kind": "sonarr",
                "name": "tv",
                "url": SONARR_URL,
                "credential": {"api_key": {"env": "SONARR_KEY"}},
            },
        ],
        "masking": {"services": shown},
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:SEERR_KEY", SEERR_URL)
    db.confirm_binding("env:SONARR_KEY", SONARR_URL)
    import httpx

    answers: dict[tuple[str, str], object] = {
        ("192.0.2.10", "/api/v1/request"): {
            "pageInfo": {"results": 1},
            "results": [
                {
                    "id": 11,
                    "status": 2,
                    "type": "tv",
                    "is4k": False,
                    "media": {"tmdbId": 1399, "tvdbId": 81189, "status": 3},
                    "seasons": [{"seasonNumber": 1}],
                    "requestedBy": {"displayName": "Example Viewer"},
                }
            ],
        },
        ("192.0.2.11", "/api/v3/series"): [{"title": f"Show at {ADDRESS}", "tvdbId": 81189}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        found = answers.get((request.url.host, request.url.path))
        return httpx.Response(404) if found is None else httpx.Response(200, json=found)

    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in READ_KINDS.items()},
        tools=tool_names(READ_KINDS),
        env={"SEERR_KEY": SEERR_KEY, "SONARR_KEY": SONARR_KEY},
        create_credentials=True,
        masking=capabilities(READ_KINDS),
    )
    return McpService(
        runtime=runtime,
        kinds=READ_KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize(
    ("shown", "visible", "line"),
    [
        ({"seerr": {"address": "show"}}, True, "Kinds shown: address"),
        ({"sonarr": {"address": "show"}}, False, None),
        ({}, False, None),
    ],
)
async def test_a_title_from_sonarrs_library_follows_the_setting_of_seerr(
    tmp_path: Path, shown: dict[str, dict[str, str]], visible: bool, line: str | None
) -> None:
    service = seerr_service(tmp_path, shown)
    result = await client_call(service, "seerr_requests", {"instance": "s"})
    assert not result.is_error
    assert result.structured_content is not None
    title = result.structured_content["requests"][0]["title"]
    assert title.startswith("<<untrusted:sonarr.title>>")  # the fence keeps the name it had
    assert (ADDRESS in title) is visible
    first = result.content[0]
    assert isinstance(first, types.TextContent)
    assert (first.text.split("\n")[0] == line) if line else ("Kinds shown" not in first.text)


# --- a user name MCParr holds, through a real call ---------------------------------------------

USER = "jsmith-fake"


def named(data_dir: Path, shown: dict[str, dict[str, str]] | None) -> McpService:
    """The fake service with a credential that has a user name, which MCParr holds as one."""
    schema = dataclasses.replace(
        ms.FAKENUM.schema, credential_parts=frozenset({"api_key", "username"})
    )
    kind = dataclasses.replace(ms.FAKENUM, schema=schema)
    kinds = {ms.KIND: kind}
    credential = {"api_key": {"env": "NUM_KEY"}, "username": {"env": "NUM_USER"}}
    document: dict[str, Any] = {"instances": [{"kind": ms.KIND, "name": "main"}]}
    document["instances"][0]["credential"] = credential
    if shown is not None:
        document["masking"] = {"services": shown}
    (data_dir / "config.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    runtime = load_runtime(
        data_dir,
        kinds={k: v.schema for k, v in kinds.items()},
        tools=tool_names(kinds),
        env={"NUM_KEY": SECRET, "NUM_USER": USER},
        create_credentials=True,
        masking=capabilities(kinds),
    )
    return McpService(
        runtime=runtime, kinds=kinds, db=Database(data_dir / "mcparr.db"), health=Health()
    )


async def test_a_held_user_name_is_in_a_result_only_where_user_names_are_shown(
    tmp_path: Path,
) -> None:
    case = ms.Case(texts=[f"owner {USER} key {SECRET} at {ADDRESS}"])
    hidden = shown_text(await ms.call(named(fresh(tmp_path, "a"), None), case, http=False))
    assert USER not in hidden
    service = named(fresh(tmp_path, "b"), {ms.KIND: {"user_name": "show"}})
    result = await ms.call(service, case, http=False)
    shown_here = shown_text(result)
    assert USER in shown_here
    assert SECRET not in shown_here
    assert ADDRESS not in shown_here
    assert ms.text_of(result).startswith("Kinds shown: user_name\n")


async def test_a_user_name_is_not_shown_in_an_error_unless_the_setting_shows_it(
    tmp_path: Path,
) -> None:
    case = ms.Case(error=f"login {USER} with {SECRET} refused")
    plain = ms.text_of(await ms.call(named(fresh(tmp_path, "a"), None), case, http=False))
    assert USER not in plain
    service = named(fresh(tmp_path, "b"), {ms.KIND: {"user_name": "show"}})
    text = ms.text_of(await ms.call(service, case, http=False))
    assert USER in text
    assert SECRET not in text
