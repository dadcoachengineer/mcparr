"""A container named like a value MCParr holds (a login name) is masked in every answer. Its
details are still read, by its id, so a loop is found, and nothing names it (#618)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from test_kind_docker import summary
from test_stack_timeline import at, by, full_id, inspection, others, run, run_as_listed

from mcparr.config import ToolDefault, Tools
from mcparr.kinds.docker import DOCKER
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.tools import timeline as tl

pytestmark = pytest.mark.anyio

HELD = "fakecontainer"
OTHER = "otherhidden"


def world(
    *names: str, restarts: int = 36, up: str = "Up 9 minutes", made: bool = False, **state: Any
) -> dict[str, Any]:
    """The containers ``names``, each answered only by its id."""
    listing = []
    answers: dict[str, Any] = {}
    for name in names:
        created = int(at(4, 0).timestamp()) if made else 1_760_000_000
        listing.append(summary(name, "running", Id=full_id(name), Created=created, Status=up))
        times = {"StartedAt": "2026-12-25T07:51:00Z", "FinishedAt": "2026-12-25T07:50:00Z"}
        answers[f"/containers/{full_id(name)}/json"] = inspection(
            name, restarts=restarts, **{**times, **state}
        )
    return others(host=(DOCKER, {"/containers/json": listing, **answers}))


def held() -> HeldSecrets:
    return HeldSecrets([HELD, OTHER])


async def test_a_masked_container_that_docker_keeps_restarting_is_trouble() -> None:
    with holding(held()):
        output, context = await run(world=world(HELD))
        text = output.text()
        dumped = output.model_dump_json()
    group = by(output)[("docker", "host", "container_restarted_by_docker")]
    assert group.tier == "trouble"
    assert [m.restarts for m in group.members] == [36]
    assert "REDACTED" in (group.members[0].name or "")
    assert output.sources["host"].not_inspected == 0
    assert "had no restart count read" not in text
    assert HELD not in text + dumped
    assert any(r.url.path == f"/containers/{full_id(HELD)}/json" for _, r in context.read_from)


async def test_the_pointer_names_what_docker_container_takes_and_not_the_name() -> None:
    with holding(held()):
        output, _ = await run(world=world(HELD))
    see = by(output)[("docker", "host", "container_restarted_by_docker")].see
    assert see == f"docker_container with instance=host, container={full_id(HELD)[:12]}"
    assert re.fullmatch(DOCKER_NAME, see.rsplit("=", 1)[1])


DOCKER_NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"


async def test_a_name_that_is_shown_as_it_is_stays_in_the_pointer() -> None:
    output, _ = await run(world=world("plain"))
    see = by(output)[("docker", "host", "container_restarted_by_docker")].see
    assert see == "docker_container with instance=host, container=plain"


async def test_a_partly_masked_name_is_pointed_at_by_id() -> None:
    name = f"app-{HELD}"
    with holding(held()):
        output, _ = await run(world=world(name))
        dumped = output.model_dump_json()
    see = by(output)[("docker", "host", "container_restarted_by_docker")].see
    assert see.endswith(f"container={full_id(name)[:12]}")
    assert HELD not in dumped


async def test_two_containers_masked_alike_are_not_taken_for_one() -> None:
    """Only the one that ended badly merges its creation into that event."""
    mixed = world(HELD, made=True, up="Up 4 hours")
    listing = mixed["host"][1]["/containers/json"]
    listing.append(
        summary(
            OTHER,
            "running",
            Id=full_id(OTHER),
            Created=int(at(5, 0).timestamp()),
            Status="Up 3 hours",
        )
    )
    mixed["host"][1][f"/containers/{full_id(OTHER)}/json"] = inspection(
        OTHER, restarts=0, StartedAt="2026-12-25T05:00:01Z"
    )
    with holding(held()):
        output, _ = await run(world=mixed)
    groups = by(output)
    assert groups[("docker", "host", "container_restarted_by_docker")].count == 1
    assert groups[("docker", "host", "container_created")].count == 1


async def test_details_that_failed_may_be_read_by_asking_again() -> None:
    made = world("plain")
    del made["host"][1][f"/containers/{full_id('plain')}/json"]
    output, _ = await run(world=made)
    note = output.own_notes()[0]
    assert "asking again may read them for 1 container." in note
    assert "Asking again changes nothing" not in note


async def test_past_the_limit_no_shorter_window_is_advised() -> None:
    names = [f"app{n:03d}" for n in range(tl.MAX_INSPECTED + 50)]
    output, _ = await run(world=world(*names, restarts=0, up="Up 3 hours"))
    note = output.own_notes()[0]
    assert "at most 100 containers for each Docker" in note
    assert "reads any one whose name docker_containers shows" in note
    assert "so 50 containers were not asked for: docker_container reads any one" in note
    assert "since" not in note
    assert "asking again may" not in note


@pytest.mark.parametrize("why", ["switched_off", "no_count"])
async def test_no_call_to_ask_again_where_it_changes_nothing(why: str) -> None:
    made = world("plain")
    tools = None
    if why == "switched_off":
        tools = Tools(overrides={"docker_container": ToolDefault.DISABLED})
    else:
        del made["host"][1][f"/containers/{full_id('plain')}/json"]["RestartCount"]
    output, _ = await run(world=made, tools=tools)
    note = output.own_notes()[0]
    assert "Asking again changes nothing for 1 container" in note
    assert "asking again may" not in note
    assert "docker_container " not in note


BAD_IDS = {
    "missing": None,
    "short": "abc123abc123",
    "upper": "A" * 64,
    "not-text": 12345,
    "hostile": "a" * 64 + "/../../version?x=zzqxbad",
}


def with_id(made: dict[str, Any], name: str, value: object) -> dict[str, Any]:
    """The same world, its container's row with ``value`` as id, its detail asked by name."""
    listing, answers = made["host"][1]["/containers/json"], made["host"][1]
    row = {**listing[0], "Id": value}
    if value is None:
        del row["Id"]
    detail = answers.pop(f"/containers/{full_id(name)}/json")
    answers["/containers/json"] = [row]
    answers[f"/containers/{name}/json"] = detail
    return made


def detail_paths(context: Any) -> list[str]:
    return [r.url.path for i, r in context.read_from if i == "host"][1:]


@pytest.mark.parametrize("bad", BAD_IDS)
async def test_an_id_that_is_not_docker_s_is_not_asked_by_or_named(bad: str) -> None:
    output, context = await run_as_listed(with_id(world("plain"), "plain", BAD_IDS[bad]))
    assert detail_paths(context) == ["/containers/plain/json"]
    group = by(output)[("docker", "host", "container_restarted_by_docker")]
    assert group.see == "docker_container with instance=host, container=plain"


@pytest.mark.parametrize("bad", BAD_IDS)
async def test_with_no_usable_id_a_masked_container_is_not_asked_for(bad: str) -> None:
    with holding(held()):
        output, context = await run_as_listed(with_id(world(HELD), HELD, BAD_IDS[bad]))
        said = output.text() + output.model_dump_json()
    assert detail_paths(context) == []
    group = by(output)[("docker", "host", "container_restarted")]
    assert group.see == "docker_containers with instance=host"
    for value in (HELD, "zzqxbad", "abc123abc123", "AAAAAAAAAAAA"):
        assert value not in said
    note = output.own_notes()[0]
    assert "1 container has neither an ID nor a shown name" in note
    assert "switched off" not in note


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("web\u200bx", id="shown-as-another-name"),
        pytest.param("my app", id="no-name-docker-container-takes"),
    ],
)
async def test_a_name_that_docker_container_would_not_find_is_not_pointed_at(name: str) -> None:
    output, _ = await run(world=world(name))
    see = by(output)[("docker", "host", "container_restarted_by_docker")].see
    assert see == f"docker_container with instance=host, container={full_id(name)[:12]}"


async def test_with_no_id_and_no_name_one_event_does_not_drop_the_others_creation() -> None:
    made = world(HELD, OTHER, made=True, up="Up 4 hours", restarts=0)
    listing = made["host"][1]["/containers/json"]
    for row in listing:
        del row["Id"]
    listing[0].update(State="exited", Status="Exited (1) 3 hours ago")
    with holding(held()):
        output, _ = await run_as_listed(made)
    group = by(output)[("docker", "host", "container_created")]
    assert group.count == 1
    trouble = [g for g in output.groups if g.kind == "docker" and g.tier == "trouble"]
    assert [g.count for g in trouble] == [1]


async def test_with_docker_container_off_no_pointer_names_it() -> None:
    off = Tools(overrides={"docker_container": ToolDefault.DISABLED})
    output, _ = await run(world=world("plain"), tools=off)
    assert [g.see for g in output.groups if g.kind == "docker"] == [
        "docker_containers with instance=host"
    ]
    assert "docker_container " not in output.text()


@pytest.mark.parametrize("on", [True, False])
async def test_the_log_is_pointed_to_only_where_docker_logs_is_on(on: bool) -> None:
    tools = None if on else Tools(overrides={"docker_logs": ToolDefault.DISABLED})
    output, _ = await run(world=world("plain"), tools=tools)
    assert "keeps only its last exit" in output.text()
    assert ("docker_logs" in output.text()) is on


async def test_nothing_is_said_of_removals_where_docker_could_not_be_read() -> None:
    output, _ = await run(world=others(host=(DOCKER, {})))
    assert output.sources["host"].state == "not_read"
    assert tl.REMOVED_UNSEEN not in output.text()


def test_one_container_past_the_limit_is_said_in_the_singular() -> None:
    assert "so 1 container was not asked for" in tl._blind_note(1, 0, 1, 0)
    assert "2 containers have neither an ID nor a shown name" in tl._blind_note(2, 0, 0, 2)
