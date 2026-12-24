"""SABnzbd through the real service: the key in the body, two news servers told apart by number
over HTTP, and the Test button."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import markers_service as ms
import mcp_types as types
import pytest
import yaml
from sabnzbd_fixtures import KEY, LINK_KEY, FakeSab, failed, recent

from mcparr.cli import tool_names
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.sabnzbd import SABNZBD
from mcparr.masking_policy import capabilities
from mcparr.runtime import load_runtime
from mcparr.service import McpService
from mcparr.web import instances as inst

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:8080"
KINDS = {"sabnzbd": SABNZBD}


def serve(
    tmp_path: Path, fake: FakeSab, key: str = KEY, shown: dict[str, str] | None = None
) -> McpService:
    config: dict[str, Any] = {
        "instances": [
            {
                "kind": "sabnzbd",
                "name": "main",
                "url": URL,
                "credential": {"api_key": {"env": "SAB_KEY"}},
            }
        ]
    }
    if shown is not None:
        config["masking"] = {"services": {"sabnzbd": shown}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"SAB_KEY": key},
        create_credentials=True,
        masking=capabilities(KINDS),
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:SAB_KEY", URL)
    return McpService(
        runtime=runtime, kinds=KINDS, db=db, health=Health(), transport=httpx.MockTransport(fake)
    )


async def tool(service: McpService, name: str, arguments: dict[str, Any] | None = None) -> Any:
    return await service._call_tool(
        ms.context(http=True),
        types.CallToolRequestParams(name=name, arguments=arguments or {"instance": "main"}),
    )


async def test_two_news_servers_get_two_numbers_over_http_and_no_name(tmp_path: Path) -> None:
    service = serve(tmp_path, FakeSab())
    result = await tool(service, "sabnzbd_transfer")
    assert not result.is_error
    assert [s["number"] for s in result.structured_content["servers"]] == [1, 2, 3]
    shown = json.dumps(result.structured_content) + ms.text_of(result)
    for name in ("provideone", "providetwo", "backupnews"):
        assert name not in shown
    status = await tool(service, "sabnzbd_status")
    shown = json.dumps(status.structured_content) + ms.text_of(status)
    for name in ("Provider One", "Provider Two", "provideone", "provider-one"):
        assert name not in shown
    assert [s["number"] for s in status.structured_content["servers"]] == [1, 2]


async def test_a_failed_jobs_link_and_key_are_in_no_part_of_the_result(tmp_path: Path) -> None:
    service = serve(tmp_path, FakeSab(history=[failed(1), failed(2)]))
    result = await tool(service, "sabnzbd_history", {"instance": "main", "failed_only": True})
    shown = json.dumps(result.structured_content) + ms.text_of(result)
    assert LINK_KEY not in shown
    assert "indexer.example.net" not in shown
    assert "4471" not in shown
    assert "Show.S02E01.720p" in shown


async def test_the_service_sends_the_key_in_the_body_of_each_call(tmp_path: Path) -> None:
    fake = FakeSab()
    service = serve(tmp_path, fake)
    for name in (
        "sabnzbd_queue",
        "sabnzbd_history",
        "sabnzbd_transfer",
        "sabnzbd_status",
        "sabnzbd_warnings",
        "sabnzbd_categories",
    ):
        assert not (await tool(service, name)).is_error
    for request, fields in zip(fake.requests, fake.seen, strict=True):
        assert fields["apikey"] == KEY
        assert KEY not in str(request.url)
        assert request.url.query == b""


async def test_a_wrong_key_is_one_clear_error_and_never_shows_either_key(tmp_path: Path) -> None:
    service = serve(tmp_path, FakeSab(), key="fake-wrong-key-0000")
    result = await tool(service, "sabnzbd_queue")
    assert result.is_error
    text = ms.text_of(result)
    assert "key was refused" in text
    assert "fake-wrong-key-0000" not in text
    assert KEY not in text


async def test_the_test_button_reads_the_version_and_refuses_a_wrong_key(tmp_path: Path) -> None:
    for key, state in ((KEY, "ok"), ("fake-wrong-key-0000", "error")):
        fake = FakeSab()
        service = serve(tmp_path, fake, key=key)
        plan = inst.TestPlan(service.runtime.config.instances[0], SABNZBD, {})
        result = await inst.run_test(
            plan,
            {"api_key": key},
            httpx.MockTransport(fake),
            service._db,
            open_credential_file(tmp_path, create=False),
            service.login_locks,
        )
        assert result.state == state, result
        assert [f["mode"] for f in fake.seen] == ["version", "queue"]
        assert "apikey" not in fake.seen[0]


async def test_a_path_in_a_warning_is_hidden_where_the_operator_masks_paths_and_a_traceback_is_cut(
    tmp_path: Path,
) -> None:
    entries = [
        recent("Cannot write to /srv/private-downloads/incomplete/job1 now"),
        recent('Fatal error\nTraceback (most recent call last):\n  File "/srv/private/x.py"'),
    ]
    # Paths are shown unless the operator masks them, as for Sonarr (the default of the kinds).
    plain = await tool(serve(_sub(tmp_path, "a"), FakeSab(warnings=entries)), "sabnzbd_warnings")
    assert "private-downloads" in json.dumps(plain.structured_content)
    service = serve(tmp_path, FakeSab(warnings=entries), shown={"file_path": "mask"})
    result = await tool(service, "sabnzbd_warnings")
    shown = json.dumps(result.structured_content) + ms.text_of(result)
    assert "private-downloads" not in shown
    assert "/srv/private" not in shown
    assert "Traceback" not in shown
    assert "Fatal error" in shown


def _sub(parent: Path, name: str) -> Path:
    made = parent / name
    made.mkdir()
    return made


async def test_where_the_owner_shows_addresses_a_host_form_word_of_a_message_is_not_masked(
    tmp_path: Path,
) -> None:
    entries = [recent("Verbindung zu news.realhost.example abgebrochen")]
    hidden = await tool(serve(_sub(tmp_path, "a"), FakeSab(warnings=entries)), "sabnzbd_warnings")
    assert "realhost" not in json.dumps(hidden.structured_content)
    service = serve(_sub(tmp_path, "b"), FakeSab(warnings=entries), shown={"address": "show"})
    shown = await tool(service, "sabnzbd_warnings")
    assert "news.realhost.example" in json.dumps(shown.structured_content)
