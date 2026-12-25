"""autobrr: pins for the text form, the projected fields and the limits (#43)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from kind_harness import call, tool
from pydantic import ValidationError
from test_kind_autobrr import FILTER, FILTERS, RELEASES

from mcparr.kinds.autobrr import AUTOBRR

pytestmark = pytest.mark.anyio

ANNOUNCE = "2026-12-16T09:00:00Z"


def fenced(field: str, value: str) -> str:
    return f"<<untrusted:autobrr.{field}>>{value}<</>>"


async def test_irc_text_states_each_network_and_channel() -> None:
    networks: list[dict[str, Any]] = [
        {
            "name": "Up",
            "enabled": True,
            "connected": True,
            "healthy": True,
            "channels": [
                {"name": "#a", "state": "Monitoring", "last_announce": ANNOUNCE},
                {"name": "#b", "last_announce": "0001-01-01T00:00:00Z"},
            ],
        },
        {"name": "Down", "enabled": True, "connected": False, "healthy": False},
        {"name": "Off", "enabled": False, "connected": True, "healthy": True},
    ]
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": networks})
    assert output.text().splitlines() == [
        "autobrr main: 3 of 3 IRC networks, 1 of these unhealthy",
        f"{fenced('network.name', 'Up')}: connected, healthy True",
        f"  {fenced('channel.name', '#a')}: Monitoring, last announce {ANNOUNCE}",
        f"  {fenced('channel.name', '#b')}: , last announce None",
        f"{fenced('network.name', 'Down')}: not connected, healthy False",
        f"{fenced('network.name', 'Off')}: disabled, healthy True",
    ]


async def test_a_release_shows_its_indexer_filter_time_and_protocol() -> None:
    output, _ = await call(AUTOBRR, "autobrr_releases", {"/api/release": RELEASES})
    [release] = output.model_dump()["items"]
    assert release["id"] == 77
    assert release["indexer"] == fenced("indexer.name", "Example Indexer")
    assert release["filter"] == fenced("filter.name", "TV 1080p")
    assert release["time"] == ANNOUNCE
    assert release["protocol"] == "torrent"
    [push] = release["pushes"]
    assert push["action"] == fenced("action.name", "Send to qBittorrent")
    assert push["time"] == "2026-12-16T09:00:01Z"


async def test_a_channel_shows_whether_and_since_when_it_is_monitored() -> None:
    networks = [
        {
            "name": "N",
            "channels": [
                {"name": "#on", "monitoring": True, "monitoring_since": "2026-12-16T07:01:00Z"},
                {"name": "#off", "monitoring": False, "monitoring_since": "0001-01-01T00:00:00Z"},
                {"name": "#unknown", "monitoring": "yes"},
            ],
        }
    ]
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": networks})
    [network] = output.model_dump()["networks"]
    on, off, unknown = network["channels"]
    assert (on["monitoring"], on["monitoring_since"]) == (True, "2026-12-16T07:01:00Z")
    assert (off["monitoring"], off["monitoring_since"]) == (False, None)
    assert (unknown["monitoring"], unknown["monitoring_since"]) == (None, None)


async def test_a_filter_shows_how_many_of_its_actions_are_enabled() -> None:
    listed, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters": FILTERS})
    first, second = listed.model_dump()["items"]
    assert (first["actions_count"], first["actions_enabled_count"]) == (2, 1)
    assert (second["actions_count"], second["actions_enabled_count"]) == (None, None)
    one, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters/5": FILTER}, {"id": 5})
    [item] = one.model_dump()["items"]
    assert (item["actions_count"], item["actions_enabled_count"]) == (2, 1)


async def test_one_filter_is_one_whole_page() -> None:
    output, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters/5": FILTER}, {"id": 5})
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (1, 1, False)
    assert output.text().splitlines()[0] == "autobrr main: 1 of 1 filters"


async def test_releases_are_cut_at_the_limit_whatever_autobrr_sends() -> None:
    data = [{"id": i, "name": f"r{i}"} for i in range(5)]
    output, context = await call(
        AUTOBRR, "autobrr_releases", {"/api/release": {"data": data}}, {"limit": 2}
    )
    assert context.sent[0].url.params["limit"] == "2"
    result = output.model_dump()
    assert [r["id"] for r in result["items"]] == [0, 1]
    # No count came with it: the total is not known, and the page was full.
    assert (result["total"], result["returned"], result["truncated"]) == (None, 2, True)


@pytest.mark.parametrize("value", [[], [7, None, "", True, {"a": 1}], [""]])
async def test_an_empty_or_all_invalid_match_list_is_not_shown(value: list[Any]) -> None:
    leaky = {**FILTER, "resolutions": value}
    output, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters/5": leaky}, {"id": 5})
    [item] = output.model_dump()["items"]
    assert "resolutions" not in item["match"]
    assert "sources" in item["match"]


async def test_a_match_list_keeps_only_its_valid_entries() -> None:
    mixed = {**FILTER, "resolutions": [7, "720p", None, "", "1080p"]}
    output, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters/5": mixed}, {"id": 5})
    [item] = output.model_dump()["items"]
    assert item["match"]["resolutions"] == [
        fenced("filter.resolutions", "720p"),
        fenced("filter.resolutions", "1080p"),
    ]


async def test_a_number_that_is_not_finite_is_not_shown() -> None:
    body = json.dumps({**FILTER, "min_size": 1}).replace('"min_size": 1', '"min_size": NaN')
    body = body.replace('"delay": 5', '"delay": Infinity').replace(
        '"min_seeders": 0', '"min_seeders": 2.5'
    )
    assert "NaN" in body
    assert "Infinity" in body
    assert "2.5" in body
    output, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters/5": body.encode()}, {"id": 5})
    [item] = output.model_dump()["items"]
    assert "min_size" not in item["match"]
    assert "delay" not in item["match"]
    assert item["match"]["min_seeders"] == 2.5
    assert item["match"]["freeleech"] is True


async def test_max_leechers_is_a_match_field() -> None:
    output, _ = await call(
        AUTOBRR,
        "autobrr_filters",
        {"/api/filters/5": {**FILTER, "max_leechers": 12, "min_leechers": 3}},
        {"id": 5},
    )
    [item] = output.model_dump()["items"]
    assert (item["match"]["min_leechers"], item["match"]["max_leechers"]) == (3, 12)


@pytest.mark.parametrize(("filter_id", "valid"), [(2_000_000_000, True), (2_000_000_001, False)])
async def test_the_filter_id_has_an_upper_bound(filter_id: int, valid: bool) -> None:
    model = tool(AUTOBRR, "autobrr_filters").input_model
    payload = json.dumps({"id": filter_id})
    if valid:
        assert model.model_validate_json(payload).id == filter_id  # type: ignore[attr-defined]
    else:
        with pytest.raises(ValidationError):
            model.model_validate_json(payload)


async def test_networks_and_channels_that_are_not_objects_are_skipped() -> None:
    networks = [
        7,
        "text",
        None,
        {"id": 1, "name": "N", "channels": ["x", 3, {"name": "#a"}, None]},
        ["list"],
    ]
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": networks})
    result = output.model_dump()
    assert (result["total"], result["returned"], result["truncated"]) == (1, 1, False)
    [network] = result["networks"]
    assert (network["id"], network["channels_total"]) == (1, 1)
    assert len(network["channels"]) == 1


async def test_a_filters_indexers_that_are_not_objects_are_skipped() -> None:
    indexers = ["x", 4, None, {"name": "real"}]
    output, _ = await call(
        AUTOBRR,
        "autobrr_filters",
        {"/api/filters": [{"id": 1, "indexers": indexers}, "text", 5]},
    )
    result = output.model_dump()
    assert result["total"] == 1
    [item] = result["items"]
    assert item["indexers"] == [fenced("indexer.name", "real")]
    assert (item["indexers_total"], item["indexers_truncated"]) == (1, False)
