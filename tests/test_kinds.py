"""ServiceKind's own checks, the tool context's refusals and version cleaning."""

from __future__ import annotations

from pathlib import Path

import pytest
from fake_kinds import FAKE_KINDS, FAKE_SERVICE_KINDS, FAKEARR, FAKEARR_REQUESTS, probe
from test_service import ARR, make_setup

from mcparr.kinds.base import ServiceKind, clean_version, no_headers
from mcparr.logins import LoginLocks
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.service import _Context
from mcparr.tools.registry import ToolError


@pytest.mark.parametrize(
    ("value", "expected"),
    [("4.0.20.3014", "4.0.20.3014"), ("v1.2.3-beta+5", "v1.2.3-beta+5"), ("", None),
     ("1.0 <b>", None), (4, None), (None, None), ("x" * 41, None)],
)  # fmt: skip
def test_clean_version(value: object, expected: str | None) -> None:
    assert clean_version(value) == expected


def test_no_headers() -> None:
    assert no_headers({"api_key": "x"}) == {}


def test_a_request_list_must_be_for_its_kind() -> None:
    other = RequestList(kind="other", rules=(RequestRule("s", "GET", "/s"),))
    with pytest.raises(ValueError, match="request list is for other"):
        ServiceKind(schema=FAKE_KINDS["fakearr"], request_list=other, probe=probe)


def test_a_url_kind_needs_a_request_list_and_a_file_kind_has_none() -> None:
    with pytest.raises(ValueError, match="has a request list"):
        ServiceKind(schema=FAKE_KINDS["fakearr"], request_list=None, probe=None)
    with pytest.raises(ValueError, match="has a request list"):
        ServiceKind(
            schema=FAKE_KINDS["fakefile"],
            request_list=RequestList(kind="fakefile", rules=()),
            probe=None,
        )


def test_a_kind_owns_only_its_own_tools() -> None:
    with pytest.raises(ValueError, match="belongs to fakearr"):
        ServiceKind(
            schema=FAKE_KINDS["fakefile"], request_list=None, probe=None, tools=FAKEARR.tools
        )


def test_rule_names() -> None:
    assert FAKEARR.rule_names == {r.name for r in FAKEARR_REQUESTS.rules}
    assert FAKE_SERVICE_KINDS["fakefile"].rule_names == frozenset()
    assert FAKEARR.name == "fakearr"


def test_the_context_refuses_disabled_missing_and_file_instances(tmp_path: Path) -> None:
    setup = make_setup(
        tmp_path,
        {"instances": [{**ARR, "enabled": False}, {"kind": "fakefile", "name": "logs"}]},
    )
    allowed = {"fakearr": frozenset({"status"})}
    context = _Context(
        setup.service.runtime, setup.db, FAKE_SERVICE_KINDS, None, allowed, LoginLocks()
    )
    assert context.instances("fakearr") == []
    with pytest.raises(ToolError, match="no enabled instance"):
        context.client("main")
    with pytest.raises(ToolError, match="no enabled instance"):
        context.client("missing")
    with pytest.raises(ToolError, match="read from files"):
        context.client("logs")


def test_the_context_gives_a_file_tool_only_its_instance_paths(tmp_path: Path) -> None:
    setup = make_setup(
        tmp_path,
        {
            "instances": [
                ARR,
                {"kind": "fakefile", "name": "logs", "options": {"folder": "/mnt/logs"}},
                {"kind": "fakefile", "name": "off", "enabled": False, "options": {"folder": "/x"}},
            ]
        },
    )
    context = _Context(
        setup.service.runtime,
        setup.db,
        FAKE_SERVICE_KINDS,
        None,
        {"fakefile": frozenset()},
        LoginLocks(),
    )
    assert context.files("logs") == [Path("/mnt/logs")]
    for instance in ("off", "missing"):
        with pytest.raises(ToolError, match="no enabled instance"):
            context.files(instance)
    with pytest.raises(ToolError, match="not read from files"):
        context.files("main")
    # A tool of another kind cannot read this kind's files.
    other = _Context(
        setup.service.runtime,
        setup.db,
        FAKE_SERVICE_KINDS,
        None,
        {"fakearr": frozenset()},
        LoginLocks(),
    )
    with pytest.raises(ToolError, match="does not read fakefile"):
        other.files("logs")
    with pytest.raises(ToolError, match="does not read fakefile"):
        other.options("logs")
    # Options are a fresh copy each call: a tool that changes one changes no configuration (R7).
    first = context.options("logs")
    assert first.model_dump()["folder"] == "/mnt/logs"
    object.__setattr__(first, "folder", "/elsewhere")
    assert context.options("logs").model_dump()["folder"] == "/mnt/logs"
    assert context.files("logs") == [Path("/mnt/logs")]
    with pytest.raises(ToolError, match="no enabled instance"):
        context.options("off")


def test_the_context_refuses_a_client_of_a_kind_the_tool_does_not_read(tmp_path: Path) -> None:
    setup = make_setup(tmp_path, {"instances": [ARR]})
    choices: tuple[dict[str, frozenset[str]], ...] = (
        {"seerr": frozenset({"requests"})},
        {"fakearr": frozenset()},
    )
    for allowed in choices:
        context = _Context(
            setup.service.runtime, setup.db, FAKE_SERVICE_KINDS, None, allowed, LoginLocks()
        )
        assert context.instances("fakearr") == ["main"]
        with pytest.raises(ToolError, match="does not read fakearr"):
            context.client("main")


@pytest.mark.anyio
async def test_the_context_gives_a_tool_the_memory_of_its_own_instance_only(
    tmp_path: Path,
) -> None:
    setup = make_setup(tmp_path, {"instances": [ARR, {**ARR, "name": "off", "enabled": False}]})
    used: set[tuple[str, str]] = set()
    context = _Context(
        setup.service.runtime,
        setup.db,
        FAKE_SERVICE_KINDS,
        None,
        {"fakearr": frozenset({"status"})},
        LoginLocks(),
        used,
    )
    memory = context.memory("main")
    # The call is recorded against the instance whose memory it reached.
    assert used == {("fakearr", "main")}
    await memory.write({"file:a": {"frames": 1}})
    assert await memory.read("file:") == {"file:a": {"frames": 1}}
    assert setup.db.memory_read("fakearr", "main", "") == {"file:a": '{"frames":1}'}
    for instance in ("off", "missing"):
        with pytest.raises(ToolError, match="no enabled instance"):
            context.memory(instance)
    other = _Context(
        setup.service.runtime,
        setup.db,
        FAKE_SERVICE_KINDS,
        None,
        {"seerr": frozenset({"requests"})},
        LoginLocks(),
    )
    with pytest.raises(ToolError, match="does not read fakearr"):
        other.memory("main")


def test_a_disabled_instance_is_called_disabled_by_every_way_in_and_an_unknown_one_is_not(
    tmp_path: Path,
) -> None:
    setup = make_setup(
        tmp_path,
        {
            "instances": [
                {"kind": "fakefile", "name": "off", "enabled": False, "options": {"folder": "/x"}},
            ]
        },
    )
    context = _Context(
        setup.service.runtime,
        setup.db,
        FAKE_SERVICE_KINDS,
        None,
        {"fakefile": frozenset()},
        LoginLocks(),
    )
    for way in (context.files, context.options, context.memory, context.client):
        with pytest.raises(ToolError, match="no enabled instance named 'off': it is disabled"):
            way("off")
        with pytest.raises(ToolError, match="no enabled instance named 'gone'") as unknown:
            way("gone")
        assert "disabled" not in str(unknown.value)
