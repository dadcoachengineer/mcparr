"""The names an option can be chosen from (#503): the Docker instance's containers, read with the
request ``docker_containers`` already sends, offered by the Instances page as checkboxes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from test_web_instances import Site

from mcparr.config import CONFIG_FILE
from mcparr.kinds import KINDS
from mcparr.kinds.docker import container_choices
from mcparr.web import instances as inst

pytestmark = pytest.mark.anyio

DOCKER = {"kind": "docker", "name": "box", "url": "http://192.0.2.20:2375"}
LISTED = [
    {"Names": ["/sonarr"]},
    {"Names": ["/Radarr"]},
    {"Names": ["/web", "/proxy/web"]},
    {"Names": ["/sonarr"]},
    {"Names": ["/-not-a-name"]},
    {"Names": []},
    "not a container",
]


def made(tmp_path: Path, *instances: dict[str, Any]) -> Site:
    """A site over every real kind, with these instances already in its configuration."""
    (tmp_path / CONFIG_FILE).write_text(
        yaml.safe_dump({"instances": list(instances)}), encoding="utf-8"
    )
    return Site(tmp_path, kinds=KINDS)


def answer(site: Site, body: Any, status: int = 200) -> None:
    site.net.reply = lambda request: httpx.Response(status, json=body)


def test_the_names_are_those_a_log_entry_can_be_once_each_and_in_order() -> None:
    assert [c.name for c in container_choices(LISTED)] == ["Radarr", "sonarr", "web"]
    assert container_choices("nope") == []


def test_a_name_of_a_link_is_not_taken_for_the_containers_own() -> None:
    assert [c.name for c in container_choices([{"Names": ["/parent/alias", "/own"]}])] == ["own"]


def test_the_kinds_say_which_options_have_choices() -> None:
    views = {v["name"]: v for v in inst.kind_views(KINDS)}
    assert views["docker"]["choices"] == ["log_containers"]
    assert all(v["choices"] == [] for n, v in views.items() if n != "docker")


async def test_the_route_lists_the_names_with_the_one_request_the_tool_sends(
    tmp_path: Path,
) -> None:
    site = made(tmp_path, DOCKER)
    answer(site, LISTED)
    async with site.client() as c:
        found = await c.get("/api/v1/instances/box/choices/log_containers")
    assert found.status_code == 200
    body = found.json()
    assert body["names"] == ["Radarr", "sonarr", "web"]
    assert [(i["name"], i["media"], i["stopped"]) for i in body["items"]] == [
        ("Radarr", True, False),
        ("sonarr", True, False),
        ("web", False, False),
    ]
    assert [(r.method, r.url.path, r.url.query.decode()) for r in site.net.requests] == [
        ("GET", "/containers/json", "all=true")
    ]


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/api/v1/instances/nope/choices/log_containers", 404),
        ("/api/v1/instances/box/choices/other", 404),
        ("/api/v1/instances/plain/choices/log_containers", 404),
    ],
)
async def test_an_unknown_instance_option_or_a_kind_without_choices_is_not_found(
    tmp_path: Path, path: str, status: int
) -> None:
    site = made(
        tmp_path, DOCKER, {"kind": "flaresolverr", "name": "plain", "url": "http://192.0.2.21:8191"}
    )
    async with site.client() as c:
        assert (await c.get(path)).status_code == status
    assert site.net.requests == []


async def test_an_app_that_does_not_answer_gives_no_names_and_says_why(tmp_path: Path) -> None:
    site = made(tmp_path, DOCKER)
    answer(site, {}, status=502)
    async with site.client() as c:
        found = await c.get("/api/v1/instances/box/choices/log_containers")
    body = found.json()
    assert found.status_code == 200
    assert body["names"] is None
    assert body["reason"]
    assert body["error"]


async def test_a_switched_off_instance_gives_no_names(tmp_path: Path) -> None:
    site = made(tmp_path, {**DOCKER, "enabled": False})
    async with site.client() as c:
        body = (await c.get("/api/v1/instances/box/choices/log_containers")).json()
    assert body["names"] is None
    assert site.net.requests == []


async def test_the_route_needs_a_session(tmp_path: Path) -> None:
    site = made(tmp_path, DOCKER)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=site.app), base_url="http://localhost:9797"
    ) as c:
        assert (await c.get("/api/v1/instances/box/choices/log_containers")).status_code == 401


def test_the_saved_list_is_what_the_tool_reads() -> None:
    from mcparr.kinds.docker import Options

    assert Options.model_validate({"log_containers": ["Radarr"]}).log_containers == ["Radarr"]
    assert json.dumps(["a"]) == '["a"]'


# --- the limit, the slot, the masked error and the closed client ----------------------------------


def _free_slots(site: Site) -> int:
    """How many Test slots are free now: those that can be taken (and given back)."""
    slots = site.state.test_slots
    taken = 0
    while slots.take():
        taken += 1
    for _ in range(taken):
        slots.release()
    return taken


async def test_reading_the_names_counts_with_the_tests_and_is_refused_when_none_is_free(
    tmp_path: Path,
) -> None:
    site = made(tmp_path, DOCKER)
    answer(site, LISTED)
    free = _free_slots(site)
    for _ in range(free):
        assert site.state.test_slots.take()
    async with site.client() as c:
        busy = await c.get("/api/v1/instances/box/choices/log_containers")
    assert busy.status_code == 429
    assert site.net.requests == []
    for _ in range(free):
        site.state.test_slots.release()


async def test_a_client_over_its_limit_is_refused_and_gives_its_slot_back(tmp_path: Path) -> None:
    site = made(tmp_path, DOCKER)
    answer(site, LISTED)
    free = _free_slots(site)
    site.state.tests.reserve = lambda client, now=None: 30  # type: ignore[method-assign]
    async with site.client() as c:
        refused = await c.get("/api/v1/instances/box/choices/log_containers")
    assert refused.status_code == 429
    assert site.net.requests == []
    assert _free_slots(site) == free


async def test_the_slot_is_given_back_after_success_and_after_an_error(tmp_path: Path) -> None:
    site = made(tmp_path, DOCKER)
    free = _free_slots(site)
    answer(site, LISTED)
    async with site.client() as c:
        assert (await c.get("/api/v1/instances/box/choices/log_containers")).status_code == 200
        assert _free_slots(site) == free
        answer(site, {}, status=502)
        failed = await c.get("/api/v1/instances/box/choices/log_containers")
        assert failed.json()["names"] is None
    assert _free_slots(site) == free
    assert len(site.net.requests) == 2


async def test_the_text_of_an_error_is_masked_of_what_is_held(tmp_path: Path) -> None:
    from mcparr.safety import redact

    held = "held-box-value"
    site = made(tmp_path, {**DOCKER, "name": held, "enabled": False})
    redact.hold_for_process(redact.HeldSecrets([held]))
    async with site.client() as c:
        body = (await c.get(f"/api/v1/instances/{held}/choices/log_containers")).json()
    assert body["names"] is None
    assert body["error"]
    assert held not in json.dumps(body)


class _Client:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class _Context:
    def __init__(self, client: _Client) -> None:
        self._client = client

    def client(self, instance: str) -> _Client:
        return self._client


@pytest.mark.parametrize("fails", [False, True])
async def test_the_client_is_closed_after_a_read_and_after_a_failed_one(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    async def get_json(client: object, request: str) -> object:
        if fails:
            raise RuntimeError("no answer")
        return LISTED

    monkeypatch.setattr(inst, "get_json", get_json)
    client = _Client()
    run = inst.read_choices(_Context(client), KINDS["docker"], "box", "log_containers")  # type: ignore[arg-type]
    if fails:
        with pytest.raises(RuntimeError):
            await run
    else:
        assert [c.name for c in await run] == ["Radarr", "sonarr", "web"]
    assert client.closed
