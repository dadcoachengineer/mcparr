"""The Tools and Activity APIs (PRD section 7): tool switches, the R1 list and the call log."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS
from test_web_instances import Site, arr, create

from mcparr.config import CONFIG_FILE
from mcparr.db import ActivityEntry, Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.outbound.rules import BodyKind, RequestRule
from mcparr.service import McpService
from mcparr.web.instances import BACKUP_FILE
from mcparr.web.tools import all_specs, requests_of, rule_view

pytestmark = pytest.mark.anyio


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


async def tools_revision(c: httpx.AsyncClient) -> str:
    value: str = (await c.get("/api/v1/tools")).json()["revision"]
    return value


async def put_tools(c: httpx.AsyncClient, tools: Any, **extra: Any) -> httpx.Response:
    return await c.put(
        "/api/v1/tools", json={"revision": await tools_revision(c), "tools": tools, **extra}
    )


# --- Tools --------------------------------------------------------------------------------------


async def test_every_tool_is_listed_with_the_requests_it_may_send(site: Site) -> None:
    async with site.client() as c:
        body = (await c.get("/api/v1/tools")).json()
    tools = {t["name"]: t for t in body["tools"]}
    assert sorted(tools) == ["fakearr_queue", "fakearr_status", "stack_health"]
    assert body["default"] == "enabled"
    queue = tools["fakearr_queue"]
    assert queue["service"] == "fakearr"
    assert queue["enabled"] is True
    assert queue["override"] is None
    # The request list shown is the tool's own rules, and nothing else.
    rule = FAKE_SERVICE_KINDS["fakearr"].request_list.rules  # type: ignore[union-attr]
    item = next(r for r in rule if r.name == "item")
    assert queue["requests"] == [
        {
            "kind": "fakearr",
            "name": "item",
            "method": item.method,
            "path": item.path,
            "fixed_query": dict(item.fixed_query),
            "free_query": sorted(item.free_query),
            "auth_query": [],
            "body": "none",
            "fixed_body": dict(item.fixed_body),
            "free_body": sorted(item.free_body),
            "empty_arrays": [],
            "fixed_arrays": {},
            "json_body": None,
            "auth_body": [],
        }
    ]
    # stack_health sends each kind's status request only.
    assert [(r["kind"], r["name"]) for r in tools["stack_health"]["requests"]] == [
        ("fakearr", "status")
    ]


async def test_a_tool_shows_whether_an_enabled_instance_serves_it(site: Site) -> None:
    async with site.client() as c:
        before = {
            t["name"]: t["has_instance"] for t in (await c.get("/api/v1/tools")).json()["tools"]
        }
        await create(c, arr())
        after = {
            t["name"]: t["has_instance"] for t in (await c.get("/api/v1/tools")).json()["tools"]
        }
    assert before == {"fakearr_queue": False, "fakearr_status": False, "stack_health": True}
    assert after == {"fakearr_queue": True, "fakearr_status": True, "stack_health": True}


async def test_a_switch_is_written_to_config_and_offered_tools_follow(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        response = await put_tools(
            c, {"default": "enabled", "overrides": {"fakearr_queue": "disabled"}}
        )
    assert response.status_code == 200
    body = response.json()
    assert {t["name"]: t["enabled"] for t in body["tools"]}["fakearr_queue"] is False
    assert body["revision"] != ""
    assert site.config()["tools"] == {"overrides": {"fakearr_queue": "disabled"}}
    assert (site.data_dir / BACKUP_FILE).exists()
    runtime = site.runtime()
    service = McpService(runtime=runtime, kinds=FAKE_SERVICE_KINDS, db=site.db, health=Health())
    assert sorted(s.name for s in service.offered()) == ["fakearr_status", "stack_health"]


async def test_the_default_can_switch_every_tool_off(site: Site) -> None:
    async with site.client() as c:
        response = await put_tools(
            c, {"default": "disabled", "overrides": {"stack_health": "enabled"}}
        )
    assert response.status_code == 200
    assert {t["name"]: t["enabled"] for t in response.json()["tools"]} == {
        "fakearr_queue": False,
        "fakearr_status": False,
        "stack_health": True,
    }
    assert site.runtime().config.tools.is_enabled("fakearr_status") is False


@pytest.mark.parametrize(
    ("tools", "message"),
    [
        ({"default": "enabled", "overrides": {"nosuch_tool": "enabled"}}, "unknown tools"),
        ({"default": "enabled", "overrides": {"stack_health": "on"}}, "enabled or disabled"),
        ({"default": True, "overrides": {}}, "enabled or disabled"),
        ({"default": "enabled", "overrides": []}, "must be an object"),
        (
            {"default": "enabled", "overrides": {f"t{i}": "enabled" for i in range(1001)}},
            "at most 1000",
        ),
        ({"default": "enabled", "overrides": {}, "extra": 1}, "default and overrides"),
        # A missing field is refused, not filled in: either would switch tools on (#23).
        ({"overrides": {}}, "both required"),
        ({"default": "disabled"}, "both required"),
        ({}, "both required"),
        ("all", "default and overrides"),
    ],
)
async def test_an_invalid_switch_is_refused_and_nothing_is_written(
    site: Site, tools: Any, message: str
) -> None:
    async with site.client() as c:
        response = await put_tools(c, tools)
    assert response.status_code == 400
    assert message in response.json()["error"]
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_a_tools_put_missing_a_field_leaves_every_switch_as_it_was(site: Site) -> None:
    # #23: a PUT without default (or without overrides) used to widen the allowlist.
    async with site.client() as c:
        await put_tools(c, {"default": "disabled", "overrides": {"stack_health": "enabled"}})
        before = site.config()
        partials: list[dict[str, Any]] = [{"overrides": {}}, {"default": "disabled"}]
        for partial in partials:
            assert (await put_tools(c, partial)).status_code == 400
    assert site.config() == before
    assert site.runtime().config.tools.is_enabled("fakearr_status") is False


async def test_a_tools_put_changes_only_the_tools_section(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        before = site.config()
        response = await put_tools(c, {"default": "disabled", "overrides": {}})
    assert response.status_code == 200
    after = site.config()
    assert after.pop("tools") == {"default": "disabled"}
    before.pop("tools", None)
    assert after == before


async def test_a_stale_tools_revision_is_refused(site: Site) -> None:
    async with site.client() as c:
        stale = await tools_revision(c)
        await put_tools(c, {"default": "disabled", "overrides": {}})
        response = await c.put(
            "/api/v1/tools",
            json={"revision": stale, "tools": {"default": "enabled", "overrides": {}}},
        )
    assert response.status_code == 409
    assert site.runtime().config.tools.is_enabled("stack_health") is False


async def test_a_broken_config_is_reported_and_not_overwritten(site: Site) -> None:
    (site.data_dir / CONFIG_FILE).write_text("tools: [unclosed\n")
    async with site.client() as c:
        listed = (await c.get("/api/v1/tools")).json()
        response = await c.put(
            "/api/v1/tools", json={"revision": "x", "tools": {"default": "disabled"}}
        )
    assert listed["revision"] is None
    assert "line" in listed["error"]
    assert response.status_code == 409
    assert (site.data_dir / CONFIG_FILE).read_text() == "tools: [unclosed\n"


async def test_a_failed_write_is_a_plain_error(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcparr.web import instances as inst

    def fail(*args: Any, **kwargs: Any) -> bytes:
        raise OSError(30, "Read-only file system")

    async with site.client() as c:
        monkeypatch.setattr(inst, "write_config", fail)
        response = await put_tools(c, {"default": "disabled", "overrides": {}})
    assert response.status_code == 500
    assert "OSError" in response.json()["error"]


def write_yaml(site: Site, document: dict[str, Any]) -> bytes:
    raw = yaml.safe_dump(document, sort_keys=False).encode()
    (site.data_dir / CONFIG_FILE).write_bytes(raw)
    return raw


STALE = {"fakearr_queue": "disabled", "old_tool": "enabled", "gone_tool": "disabled"}


async def drop(c: httpx.AsyncClient, revision: Any, names: Any) -> httpx.Response:
    return await c.post("/api/v1/tools/drop-unknown", json={"revision": revision, "names": names})


async def test_switches_of_unknown_tools_can_be_removed_from_the_page(site: Site) -> None:
    # #23: an override naming a tool this MCParr does not have refused the whole config, and the
    # page could not fix it.
    async with site.client() as c:
        await create(c, arr())
        document = site.config()
        raw = write_yaml(site, {**document, "tools": {"default": "enabled", "overrides": STALE}})
        listed = (await c.get("/api/v1/tools")).json()
        assert listed["revision"] is None
        assert "unknown tools" in listed["error"]
        assert listed["unknown_overrides"] == ["gone_tool", "old_tool"]
        response = await drop(c, listed["config_revision"], ["gone_tool", "old_tool"])
    assert response.status_code == 200
    assert response.json()["revision"] is not None
    after = site.config()
    assert after.pop("tools") == {"overrides": {"fakearr_queue": "disabled"}}
    assert after == document
    assert (site.data_dir / BACKUP_FILE).read_bytes() == raw
    assert site.runtime().config.tools.is_enabled("fakearr_queue") is False


@pytest.mark.parametrize(
    ("revision", "names"),
    [
        ("stale", ["gone_tool", "old_tool"]),
        (None, ["gone_tool"]),
        (None, ["gone_tool", "old_tool", "fakearr_queue"]),
        (None, "gone_tool"),
    ],
)
async def test_only_the_names_shown_at_the_revision_shown_are_removed(
    site: Site, revision: str | None, names: Any
) -> None:
    raw = write_yaml(site, {"tools": {"overrides": STALE}})
    async with site.client() as c:
        shown = (await c.get("/api/v1/tools")).json()["config_revision"]
        response = await drop(c, revision or shown, names)
    assert response.status_code == 409
    assert (site.data_dir / CONFIG_FILE).read_bytes() == raw


@pytest.mark.parametrize(
    "document",
    [
        # Another problem too: the page cannot fix that one, so it offers nothing.
        {"tools": {"overrides": STALE}, "unknown_key": 1},
        {"tools": {"overrides": {"fakearr_queue": "sometimes", "gone_tool": "enabled"}}},
        {"tools": {"overrides": {1: "enabled"}}},
        # Nothing unknown.
        {"tools": {"overrides": {"fakearr_queue": "disabled"}}},
    ],
)
async def test_nothing_is_offered_or_removed_unless_unknown_tools_are_the_only_problem(
    site: Site, document: dict[str, Any]
) -> None:
    raw = write_yaml(site, document)
    async with site.client() as c:
        listed = (await c.get("/api/v1/tools")).json()
        response = await drop(c, listed.get("config_revision", "x"), ["gone_tool"])
    assert "unknown_overrides" not in listed
    assert response.status_code == 409
    assert (site.data_dir / CONFIG_FILE).read_bytes() == raw


async def test_tools_and_activity_need_a_session_and_csrf(site: Site) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=site.app),
        base_url="http://localhost:9797",
        headers={"origin": "http://localhost:9797"},
    ) as anonymous:
        for path in ("/api/v1/tools", "/api/v1/activity"):
            assert (await anonymous.get(path)).status_code == 401
    async with site.client() as c:
        del c.headers["x-csrf-token"]
        response = await c.put("/api/v1/tools", json={"revision": "x", "tools": {}})
        dropped = await drop(c, "x", [])
    assert response.status_code == 403
    assert dropped.status_code == 403


# --- Activity -----------------------------------------------------------------------------------


def record(db: Database, n: int, **fields: Any) -> None:
    for i in range(n):
        values: dict[str, Any] = {
            "time": 1_700_000_000.0 + i,
            "client": "fake-client",
            "tool": "fakearr_status",
            "instance": "main",
            "arguments": '{"instance": "main"}',
            "outcome": "ok",
            "duration_ms": 12,
            "result_bytes": 340,
        }
        values.update(fields)
        db.add_activity(ActivityEntry(**values))


async def test_activity_lists_calls_newest_first(site: Site) -> None:
    record(site.db, 2)
    record(
        site.db,
        1,
        tool="stack_health",
        instance=None,
        arguments="{}",
        outcome="error",
        transport="http",
        address="192.0.2.40",
        reason="timed out",
    )
    async with site.client() as c:
        body = (await c.get("/api/v1/activity")).json()
    entries = body["entries"]
    assert [e["tool"] for e in entries] == ["stack_health", "fakearr_status", "fakearr_status"]
    assert entries[0] == {
        "id": entries[0]["id"],
        "time": 1_700_000_000.0,
        "client": "fake-client",
        "tool": "stack_health",
        "instance": None,
        "arguments": "{}",
        "outcome": "error",
        "duration_ms": 12,
        "result_bytes": 340,
        "transport": "http",
        "address": "192.0.2.40",
        "masking_shown": None,
        "reason": "timed out",
        # #464: a call recorded with no token (stdio, or before they were kept) has none.
        "token": None,
        "token_name": None,
    }
    # #421: a call that did not fail, and one from before, have none.
    assert [e["reason"] for e in entries[1:]] == [None, None]
    # #324: a call recorded before the transport was kept reads as unknown.
    assert (entries[1]["transport"], entries[1]["address"]) == (None, None)
    assert body["next_before"] is None
    assert body["values"] == {
        "tool": ["fakearr_status", "stack_health"],
        "instance": ["main"],
        "outcome": ["error", "ok"],
        "reason": ["timed out"],
        "token": [],
    }


async def test_activity_filters_by_tool_instance_and_outcome(site: Site) -> None:
    record(site.db, 2)
    record(site.db, 3, instance="second")
    record(site.db, 1, instance="second", outcome="refused")
    record(site.db, 1, tool="stack_health", instance=None)
    record(site.db, 2, outcome="error", reason="timed out")
    record(site.db, 1, outcome="error", reason="unreachable")
    async with site.client() as c:

        async def count(**params: str) -> int:
            return len((await c.get("/api/v1/activity", params=params)).json()["entries"])

        assert await count() == 10
        assert await count(tool="stack_health") == 1
        assert await count(instance="second") == 4
        assert await count(instance="second", outcome="refused") == 1
        assert await count(tool="fakearr_status", outcome="ok") == 5
        assert await count(tool="' OR 1=1 --") == 0
        # #421: by the reason a call failed.
        assert await count(reason="timed out") == 2
        assert await count(reason="unreachable", outcome="error") == 1
        assert await count(reason="unreachable", outcome="ok") == 0


async def test_activity_pages_with_before(site: Site) -> None:
    record(site.db, 5)
    async with site.client() as c:
        first = (await c.get("/api/v1/activity", params={"limit": "2"})).json()
        second = (
            await c.get("/api/v1/activity", params={"limit": "2", "before": first["next_before"]})
        ).json()
        third = (
            await c.get("/api/v1/activity", params={"limit": "2", "before": second["next_before"]})
        ).json()
    ids = [e["id"] for page in (first, second, third) for e in page["entries"]]
    assert ids == sorted(ids, reverse=True)
    assert len(set(ids)) == 5
    assert third["next_before"] is None


@pytest.mark.parametrize(
    "params", [{"limit": "0"}, {"limit": "501"}, {"before": "x"}, {"tool": "t" * 201}]
)
async def test_bad_activity_parameters_are_refused(site: Site, params: dict[str, str]) -> None:
    async with site.client() as c:
        response = await c.get("/api/v1/activity", params=params)
    assert response.status_code == 400


def test_the_activity_query_takes_only_known_filters(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    with pytest.raises(ValueError, match="no activity filter"):
        db.activity_page(filters={"client": "x"})


def test_a_request_view_shows_every_part_of_the_rule() -> None:
    # #23: the page cannot show less than MCParr enforces, so a rule field the view leaves out
    # fails here, and the list's credential parameters are shown with each request.
    rule = RequestRule(
        name="table",
        method="POST",
        path="/api/v2/table",
        body=BodyKind.JSON,
        fixed_body={"data.mode": "getAll"},
        free_body=frozenset({"data.start"}),
        empty_arrays=frozenset({"data.filters"}),
        fixed_arrays={"data.sorts": ({"id": "date", "desc": True},)},
    )
    view = rule_view("fakearr", rule, frozenset({"apikey"}))
    shown = set(view) - {"kind", "auth_query"}
    assert shown == {f.name for f in dataclasses.fields(RequestRule)}
    assert view["auth_query"] == ["apikey"]
    assert view["body"] == "json"
    assert view["empty_arrays"] == ["data.filters"]
    assert view["fixed_arrays"] == {"data.sorts": [{"id": "date", "desc": True}]}


def test_tdarr_s_pinned_sort_and_empty_filters_are_on_its_page() -> None:
    [spec] = [s for s in all_specs(KINDS) if s.name == "tdarr_missing_video"]
    [table] = [r for r in requests_of(spec, KINDS) if r["empty_arrays"]]
    assert table["body"] == "json"
    assert table["fixed_arrays"] == {"data.sorts": [{"id": "lastHealthCheckDate", "desc": True}]}
    assert "data.filters" in table["empty_arrays"]


async def test_a_tool_switch_asks_the_reloader_to_apply_it_and_says_whether_it_did(
    site: Site,
) -> None:
    outcomes = iter([True, False])

    async def apply(seconds: float) -> bool:
        return next(outcomes)

    site.state.apply = apply
    async with site.client() as c:
        first = await put_tools(
            c, {"default": "enabled", "overrides": {"stack_health": "disabled"}}
        )
        second = await put_tools(c, {"default": "enabled", "overrides": {}})
    assert first.status_code == second.status_code == 200
    assert (first.json()["applied"], second.json()["applied"]) == (True, False)
