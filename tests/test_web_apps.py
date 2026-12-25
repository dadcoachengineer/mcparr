"""The Tools and Masking API (#461): one view of every app's tools and kinds of value, and one
save for both that writes both or neither, with the log of masking changes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from test_web_instances import Site

from mcparr.cli import tool_names
from mcparr.config import CONFIG_FILE
from mcparr.kinds import KINDS
from mcparr.web import instances as inst
from mcparr.web.api import API_PREFIX

pytestmark = pytest.mark.anyio

URL = API_PREFIX + "/apps"


@pytest.fixture
def site(tmp_path: Path) -> Site:
    (tmp_path / CONFIG_FILE).write_text("", encoding="utf-8")
    made = Site(tmp_path, kinds=KINDS)
    made.state.tools = tool_names(KINDS)
    return made


def on_disk(site: Site) -> dict[str, Any]:
    loaded = yaml.safe_load((site.data_dir / CONFIG_FILE).read_text(encoding="utf-8")) or {}
    assert isinstance(loaded, dict)
    return loaded


async def view(c: httpx.AsyncClient) -> dict[str, Any]:
    body: dict[str, Any] = (await c.get(URL)).json()
    return body


async def put(c: httpx.AsyncClient, **parts: Any) -> httpx.Response:
    return await c.put(URL, json={"revision": (await view(c))["revision"], **parts})


def app(body: dict[str, Any], kind: str) -> dict[str, Any]:
    [found] = [a for a in body["apps"] if a["kind"] == kind]
    assert isinstance(found, dict)
    return found


def log_rows(site: Site) -> list[tuple[str, str, str, str]]:
    return [(c.service, c.kind, c.from_state, c.to_state) for c in site.db.masking_changes()]


# --- the view -----------------------------------------------------------------------------------


async def test_each_app_holds_its_tools_and_kinds_of_value(site: Site) -> None:
    async with site.client() as c:
        body = await view(c)
    qbit = app(body, "qbittorrent")
    assert qbit["title"] == "qBittorrent"
    assert {t["name"] for t in qbit["tools"]} >= {"qbittorrent_torrents", "qbittorrent_transfer"}
    assert {v["kind"] for v in qbit["values"]} >= {"address", "tracker_name"}
    assert all(v["kind"] != "credential" for a in body["apps"] for v in a["values"])
    assert body["default"] == "enabled"
    assert body["problems"] == []


async def test_every_tool_is_in_exactly_one_place(site: Site) -> None:
    async with site.client() as c:
        body = await view(c)
    placed = [t["name"] for a in body["apps"] for t in a["tools"]] + [
        t["name"] for t in body["shared"]
    ]
    assert sorted(placed) == sorted(set(placed))
    assert set(placed) == set(site.state.tools)
    assert {t["name"] for t in body["shared"]} == {"stack_find", "stack_health", "stack_timeline"}
    assert all(a["kind"] != "stack" for a in body["apps"])


async def test_a_tool_that_reads_a_file_says_so_and_one_with_requests_does_not(
    site: Site,
) -> None:
    async with site.client() as c:
        body = await view(c)
    tools = {t["name"]: t for a in body["apps"] for t in a["tools"]}
    assert tools["kometa_last_run"]["reads_file"] is True
    assert tools["kometa_last_run"]["requests"] == []
    assert tools["radarr_queue"]["reads_file"] is False
    assert tools["radarr_queue"]["requests"] != []


async def test_a_tool_with_requests_does_not_read_a_file_even_in_an_app_that_has_one(
    site: Site,
) -> None:
    async with site.client() as c:
        body = await view(c)
    tools = {t["name"]: t for a in body["apps"] for t in a["tools"]}
    # The app reads files for one tool (ingest) and calls the app for the others.
    assert tools["calibreweb_ingest"]["reads_file"] is True
    assert tools["calibreweb_find"]["requests"] != []
    assert tools["calibreweb_find"]["reads_file"] is False


async def test_apps_are_in_alphabetical_order_of_their_shown_names_whatever_the_case(
    site: Site,
) -> None:
    (site.data_dir / CONFIG_FILE).write_text(
        yaml.safe_dump(
            {"instances": [{"kind": "kuma", "name": "main", "url": "http://192.0.2.10:3001"}]}
        ),
        encoding="utf-8",
    )
    async with site.client() as c:
        body = await view(c)
    titles = [a["title"] for a in body["apps"]]
    assert titles == sorted(titles, key=str.casefold)
    assert "qBittorrent" in titles
    assert titles.index("qBittorrent") < titles.index("Radarr")
    assert titles.index("qbit_manage") < titles.index("qBittorrent")
    assert app(body, "kuma")["instances"] == 1


async def test_a_file_that_cannot_be_used_is_said_so_with_no_apps(site: Site) -> None:
    (site.data_dir / CONFIG_FILE).write_text("tools: [unclosed\n", encoding="utf-8")
    async with site.client() as c:
        body = await view(c)
        refused = await c.put(URL, json={"revision": "x", "tools": {}})
    assert body["revision"] is None
    assert body["apps"] == []
    assert "line" in body["error"]
    assert refused.status_code == 409


# --- one save for both --------------------------------------------------------------------------


async def test_one_save_writes_both_halves_and_logs_the_masking_change(site: Site) -> None:
    async with site.client() as c:
        response = await put(
            c,
            tools={"default": "disabled", "overrides": {"radarr_queue": "enabled"}},
            services={"qbittorrent": {"address": "show"}},
        )
    assert response.status_code == 200
    assert on_disk(site) == {
        "tools": {"default": "disabled", "overrides": {"radarr_queue": "enabled"}},
        "masking": {"services": {"qbittorrent": {"address": "show"}}},
    }
    assert log_rows(site) == [("qbittorrent", "address", "mask", "show")]
    body = response.json()
    assert body["default"] == "disabled"
    assert {v["kind"]: v["current"] for v in app(body, "qbittorrent")["values"]}[
        "address"
    ] == "show"
    radarr = {t["name"]: t for t in app(body, "radarr")["tools"]}
    assert radarr["radarr_queue"]["enabled"] is True
    assert radarr["radarr_status"]["enabled"] is False


async def test_tools_alone_and_masking_alone_are_still_saves(site: Site) -> None:
    async with site.client() as c:
        first = await put(
            c, tools={"default": "enabled", "overrides": {"radarr_queue": "disabled"}}
        )
        second = await put(c, services={"kuma": {"email": "show"}})
    assert first.status_code == second.status_code == 200
    assert on_disk(site)["tools"] == {"overrides": {"radarr_queue": "disabled"}}
    assert on_disk(site)["masking"] == {"services": {"kuma": {"email": "show"}}}
    assert log_rows(site) == [("kuma", "email", "mask", "show")]


async def test_a_bad_half_writes_neither_half_and_logs_nothing(site: Site) -> None:
    async with site.client() as c:
        wrong_masking = await put(
            c,
            tools={"default": "disabled", "overrides": {}},
            services={"qbittorrent": {"credential": "show"}},
        )
        wrong_tools = await put(
            c,
            tools={"default": "maybe", "overrides": {}},
            services={"qbittorrent": {"address": "show"}},
        )
    assert wrong_masking.status_code == wrong_tools.status_code == 400
    assert "credential" in wrong_masking.json()["error"]
    assert on_disk(site) == {}
    assert log_rows(site) == []


async def test_a_save_that_names_nothing_is_refused(site: Site) -> None:
    async with site.client() as c:
        response = await put(c)
    assert response.status_code == 400
    assert on_disk(site) == {}


async def test_a_hand_edit_since_the_page_loaded_refuses_both_halves(site: Site) -> None:
    async with site.client() as c:
        seen = await view(c)
        (site.data_dir / CONFIG_FILE).write_text(
            yaml.safe_dump({"masking": {"services": {"kuma": {"email": "show"}}}}),
            encoding="utf-8",
        )
        response = await c.put(
            URL,
            json={
                "revision": seen["revision"],
                "tools": {"default": "disabled", "overrides": {}},
                "services": {"qbittorrent": {"address": "show"}},
            },
        )
    assert response.status_code == 409
    assert on_disk(site) == {"masking": {"services": {"kuma": {"email": "show"}}}}
    assert log_rows(site) == []


async def test_a_failed_write_leaves_the_file_and_the_log_as_they_were(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> bytes:
        raise OSError(30, "Read-only file system")

    async with site.client() as c:
        monkeypatch.setattr(inst, "write_config", fail)
        response = await put(
            c,
            tools={"default": "disabled", "overrides": {}},
            services={"qbittorrent": {"address": "show"}},
        )
    assert response.status_code == 500
    assert "OSError" in response.json()["error"]
    assert on_disk(site) == {}
    assert log_rows(site) == []


async def test_the_old_routes_still_save_what_they_did(site: Site) -> None:
    async with site.client() as c:
        tools = (await c.get(API_PREFIX + "/tools")).json()
        saved_tools = await c.put(
            API_PREFIX + "/tools",
            json={
                "revision": tools["revision"],
                "tools": {"default": "enabled", "overrides": {"radarr_queue": "disabled"}},
            },
        )
        masking = (await c.get(API_PREFIX + "/settings/masking")).json()
        saved_masking = await c.put(
            API_PREFIX + "/settings/masking",
            json={"revision": masking["revision"], "services": {"kuma": {"email": "show"}}},
        )
    assert saved_tools.status_code == saved_masking.status_code == 200
    assert on_disk(site)["tools"]["overrides"] == {"radarr_queue": "disabled"}
    assert on_disk(site)["masking"] == {"services": {"kuma": {"email": "show"}}}


async def test_a_masking_entry_the_page_does_not_manage_is_kept_by_a_combined_save(
    site: Site,
) -> None:
    (site.data_dir / CONFIG_FILE).write_text(
        yaml.safe_dump({"masking": {"services": {"gone_app": {"address": "show"}}}}),
        encoding="utf-8",
    )
    async with site.client() as c:
        before = await view(c)
        response = await put(
            c,
            tools={"default": "disabled", "overrides": {}},
            services={"kuma": {"email": "show"}},
        )
    assert [p["code"] for p in before["problems"]] == ["unknown"]
    assert response.status_code == 200
    assert on_disk(site)["masking"]["services"] == {
        "gone_app": {"address": "show"},
        "kuma": {"email": "show"},
    }


async def test_a_save_that_cannot_be_applied_yet_says_so_for_both_halves(site: Site) -> None:
    async def refused(seconds: float) -> bool:
        return False

    site.state.apply = refused
    async with site.client() as c:
        response = await put(
            c,
            tools={"default": "disabled", "overrides": {}},
            services={"qbittorrent": {"address": "show"}},
        )
    body = response.json()
    assert response.status_code == 200
    assert body["applied"] is False
    assert body["default"] == "disabled"
    assert on_disk(site)["masking"] == {"services": {"qbittorrent": {"address": "show"}}}
