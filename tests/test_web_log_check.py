"""The log check's route (#480): behind the login, counts only, nothing of the log or the
container leaves the server or lands in its log, and no assistant reaches it (R7)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import yaml
from test_instance_choices import DOCKER, _free_slots, made
from test_kind_docker import frame, inspection
from test_web_instances import Site

from mcparr import service as service_module
from mcparr.cli import tool_names
from mcparr.kinds import KINDS
from mcparr.masking_policy import capabilities
from mcparr.runtime import Runtime, load_runtime
from mcparr.safety import redact
from mcparr.web import api

pytestmark = pytest.mark.anyio

URL = "/api/v1/instances/box/log-check"
CANARY_LINE = "canary-line-text-0000"
CANARY_USER = "canary-login-user"
CANARY_CONTAINER = "canary-container"
LOG = b"".join(
    frame(1, f"2026-12-25T10:00:0{i}Z {text}\n".encode())
    for i, text in enumerate(
        [
            f"{CANARY_LINE} mail alice@example.org",
            f"fetch http://{CANARY_USER}:hunter2pass@example.org/feed from 192.0.2.44",
            "t https://tracker.example.net/announce?k=1",
            "Cookie: sid=abcdef123456",
            "nothing here",
        ]
    )
)
COUNTS = {
    "lines_read": 5,
    "lines_asked": 500,
    "lines_checked": 5,
    "lines_available": 5,
    "stopped": None,
    "tracker_links": 1,
    "links_with_login": 1,
    "emails": 1,
    "addresses": 1,
    "other_values": 1,
    "already_hidden": 0,
}


def docker_replies(site: Site, name: str = CANARY_CONTAINER, content: bytes = LOG) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/containers/{name}/json":
            return httpx.Response(200, json=inspection(name))
        if request.url.path == f"/containers/{name}/logs":
            return httpx.Response(200, content=content)
        return httpx.Response(404, json={"message": "no such container"})

    site.net.reply = reply


def several(site: Site) -> list[str]:
    return [f"{r.method} {r.url.path}" for r in site.net.requests]


async def test_the_counts_come_back_and_nothing_else(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    site = made(tmp_path, DOCKER)
    docker_replies(site)
    # MCParr's own loggers at their lowest level. The libraries' are held at WARNING in the
    # server (applog), so their lines are not MCParr's log.
    caplog.set_level(logging.DEBUG, logger="mcparr")
    async with site.client() as c:
        found = await c.post(URL, json={"container": CANARY_CONTAINER})
    assert found.status_code == 200
    body = found.json()
    assert body == {**COUNTS, "listed": False}
    # Nothing of the log, the login or the container is in the answer, the application's log
    # or Activity.
    written = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("mcparr"))
    assert "a log check ran on instance box" in written
    everything = found.text + written + json.dumps([vars(r) for r in site.db.activity_page()])
    for secret in (CANARY_LINE, CANARY_USER, CANARY_CONTAINER, "alice", "192.0.2.44", "hunter2"):
        assert secret not in everything
    assert site.db.activity_page() == []
    assert several(site) == [
        f"GET /containers/{CANARY_CONTAINER}/json",
        f"GET /containers/{CANARY_CONTAINER}/logs",
    ]


async def test_a_ticked_container_says_so(tmp_path: Path) -> None:
    site = made(tmp_path, {**DOCKER, "options": {"log_containers": [CANARY_CONTAINER]}})
    docker_replies(site)
    async with site.client() as c:
        body = (await c.post(URL, json={"container": CANARY_CONTAINER})).json()
    assert body["listed"] is True


async def test_with_the_condition_off_an_unticked_container_is_refused_and_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr.kinds import docker_check

    monkeypatch.setattr(docker_check, "CHECK_UNTICKED", False)
    site = made(tmp_path, DOCKER)
    docker_replies(site)
    async with site.client() as c:
        found = await c.post(URL, json={"container": CANARY_CONTAINER})
    assert found.status_code == 400
    assert site.net.requests == []


@pytest.mark.parametrize(
    "body",
    [{}, {"container": 5}, {"container": ""}, {"container": "x" * 129}, {"container": "a", "x": 1}],
)
async def test_a_bad_body_is_refused_and_asks_nothing(tmp_path: Path, body: dict[str, Any]) -> None:
    site = made(tmp_path, DOCKER)
    async with site.client() as c:
        assert (await c.post(URL, json=body)).status_code == 400
    assert site.net.requests == []


@pytest.mark.parametrize("name", ["../info", "a/b", "-web", "web?x=1"])
async def test_a_name_that_is_not_a_docker_name_asks_nothing(tmp_path: Path, name: str) -> None:
    site = made(tmp_path, DOCKER)
    async with site.client() as c:
        assert (await c.post(URL, json={"container": name})).status_code == 400
    assert site.net.requests == []


async def test_an_unknown_instance_or_another_kind_is_not_found(tmp_path: Path) -> None:
    site = made(
        tmp_path, DOCKER, {"kind": "flaresolverr", "name": "plain", "url": "http://192.0.2.21:8191"}
    )
    async with site.client() as c:
        for path in ("/api/v1/instances/nope/log-check", "/api/v1/instances/plain/log-check"):
            assert (await c.post(path, json={"container": "web"})).status_code == 404
    assert site.net.requests == []


async def test_a_switched_off_instance_asks_nothing(tmp_path: Path) -> None:
    site = made(tmp_path, {**DOCKER, "enabled": False})
    async with site.client() as c:
        found = await c.post(URL, json={"container": "web"})
    assert found.status_code >= 400
    assert site.net.requests == []


async def test_a_container_docker_does_not_have_is_not_found_and_not_named(tmp_path: Path) -> None:
    site = made(tmp_path, DOCKER)
    site.net.reply = lambda request: httpx.Response(404, json={"message": "no such container"})
    async with site.client() as c:
        found = await c.post(URL, json={"container": CANARY_CONTAINER})
    assert found.status_code in (404, 502)
    assert CANARY_CONTAINER not in found.text


async def test_an_app_that_fails_gives_a_masked_reason_and_no_counts(tmp_path: Path) -> None:
    site = made(tmp_path, DOCKER)
    held = "held-value-in-an-error-0000"
    redact.hold_for_process(redact.HeldSecrets([held]))
    site.net.reply = lambda request: httpx.Response(500, text=f"boom {held} {CANARY_CONTAINER}")
    async with site.client() as c:
        found = await c.post(URL, json={"container": CANARY_CONTAINER})
    assert found.status_code == 502
    assert held not in found.text
    assert CANARY_CONTAINER not in found.text
    assert set(found.json()) == {"error", "reason"}


async def test_the_slot_is_given_back_and_a_busy_server_is_refused(tmp_path: Path) -> None:
    site = made(tmp_path, DOCKER)
    docker_replies(site)
    free = _free_slots(site)
    async with site.client() as c:
        assert (await c.post(URL, json={"container": CANARY_CONTAINER})).status_code == 200
        assert _free_slots(site) == free
        for _ in range(free):
            assert site.state.test_slots.take()
        busy = await c.post(URL, json={"container": CANARY_CONTAINER})
        for _ in range(free):
            site.state.test_slots.release()
    assert busy.status_code == 429
    assert len(site.net.requests) == 2


async def test_the_check_ends_at_its_time_and_the_work_ends_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = made(tmp_path, DOCKER)
    state = {"started": False, "finished": False, "cancelled": False}

    async def slow(context: object, instance: str, container: str) -> object:
        state["started"] = True
        try:
            await anyio.sleep(30)
            state["finished"] = True
        except BaseException:
            state["cancelled"] = True
            raise
        raise AssertionError("unreachable")

    monkeypatch.setattr(service_module, "check_log", slow)
    monkeypatch.setattr(service_module, "HARD_SECONDS", 0.05)
    free = _free_slots(site)
    async with site.client() as c:
        found = await c.post(URL, json={"container": "web"})
    assert found.status_code == 504
    assert state == {"started": True, "finished": False, "cancelled": True}
    assert _free_slots(site) == free


async def test_the_check_does_not_hold_up_the_servers_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = made(tmp_path, DOCKER)
    ticks = 0

    async def slow(context: object, instance: str, container: str) -> object:
        await anyio.sleep(0.3)
        raise TimeoutError

    async def beat() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(0.01)
            ticks += 1

    monkeypatch.setattr(service_module, "check_log", slow)
    async with site.client() as c, anyio.create_task_group() as group:
        group.start_soon(beat)
        await c.post(URL, json={"container": "web"})
        group.cancel_scope.cancel()
    assert ticks >= 10


def test_no_tool_offers_the_check() -> None:
    # R7: the interface alone starts it. Docker's tools are the ones it had.
    assert {t.name for t in KINDS["docker"].tools} == {
        "docker_containers",
        "docker_container",
        "docker_logs",
    }
    for kind in KINDS.values():
        for tool in kind.tools:
            assert "check" not in tool.name or "log" not in tool.name


async def test_a_check_that_runs_out_of_time_answers_how_far_it_got(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from mcparr.kinds import docker as dk
    from mcparr.kinds import docker_check

    real = dk._line

    def slow(stream: Any, raw: bytes, *, first: bool = False) -> Any:
        time.sleep(0.05)
        return real(stream, raw, first=first)

    monkeypatch.setattr("mcparr.kinds.docker_check._line", slow)
    monkeypatch.setattr(docker_check, "CHECK_SECONDS", 0.2)
    site = made(tmp_path, DOCKER)
    docker_replies(
        site,
        content=b"".join(
            frame(1, f"2026-12-25T10:00:00Z n{i} a@example.org\n".encode()) for i in range(100)
        ),
    )
    async with site.client() as c:
        found = await c.post(URL, json={"container": CANARY_CONTAINER})
    body = found.json()
    assert found.status_code == 200
    assert body["stopped"] == "time"
    assert body["lines_available"] == 100
    assert 0 < body["lines_checked"] < 100
    assert body["emails"] == body["lines_checked"]


async def test_a_value_mcparr_holds_for_another_instance_is_hidden_and_counted(
    tmp_path: Path,
) -> None:
    held = "held-key-of-another-app-0000"
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "instances": [
                    DOCKER,
                    {
                        "kind": "sonarr",
                        "name": "tv",
                        "url": "http://192.0.2.30:8989",
                        "credential": {"api_key": {"env": "TV_KEY"}},
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    site = Site(tmp_path, env={"TV_KEY": held}, kinds=KINDS)
    docker_replies(
        site, content=frame(1, f"2026-12-25T10:00:00Z calling with {held} now\n".encode())
    )
    async with site.client() as c:
        body = (await c.post(URL, json={"container": CANARY_CONTAINER})).json()
    assert body["other_values"] == 1
    assert held not in json.dumps(body)


class MaskedSite(Site):
    """A site whose runtime knows what each kind lets an administrator show."""

    def runtime(self) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds={k: v.schema for k, v in self.kinds.items()},
            tools=tool_names(KINDS),
            env=self.env,
            masking=capabilities(KINDS),
        )


async def test_the_counts_follow_the_settings_in_force(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "instances": [DOCKER],
                "masking": {"services": {"docker": {"email": "show"}}},
            }
        ),
        encoding="utf-8",
    )
    site = MaskedSite(tmp_path, kinds=KINDS)
    docker_replies(
        site, content=frame(1, b"2026-12-25T10:00:00Z mail a@example.org from 192.0.2.44\n")
    )
    async with site.client() as c:
        body = (await c.post(URL, json={"container": CANARY_CONTAINER})).json()
    # The setting that shows email addresses to an assistant shows them here: nothing to hide.
    assert (body["emails"], body["addresses"]) == (0, 1)


async def test_the_check_is_not_a_save_and_waits_for_no_reload(tmp_path: Path) -> None:
    assert ("POST", "/instances/{name}/log-check") in api.NOT_SAVES
    site = made(tmp_path, DOCKER)
    docker_replies(site)
    waited: list[float] = []

    async def apply(timeout: float) -> bool:
        waited.append(timeout)
        return True

    site.state.apply = apply
    async with site.client() as c:
        body = (await c.post(URL, json={"container": CANARY_CONTAINER})).json()
    assert waited == []
    assert "applied" not in body


async def test_a_process_with_no_mcp_service_says_the_check_is_not_available(
    tmp_path: Path,
) -> None:
    site = made(tmp_path, DOCKER)
    site.state.log_check = None
    async with site.client() as c:
        found = await c.post(URL, json={"container": "web"})
    assert found.status_code == 503
    assert site.net.requests == []
