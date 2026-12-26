"""A container named like a value MCParr holds (a login name) is masked in every answer. Its
details are still read, by its id, so a loop is found, and nothing names it (#618)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from test_kind_docker import summary
from test_stack_timeline import at, by, full_id, inspection, others, run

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


async def test_details_that_failed_are_worth_asking_again() -> None:
    made = world("plain")
    del made["host"][1][f"/containers/{full_id('plain')}/json"]
    output, _ = await run(world=made)
    note = output.own_notes()[0]
    assert "ask again for 1 container." in note
    assert "Asking again changes nothing" not in note


async def test_past_the_limit_asks_for_a_shorter_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tl, "MAX_INSPECTED", 0)
    output, _ = await run(world=world("plain"))
    note = output.own_notes()[0]
    assert "ask with a shorter since for 1 container." in note
    assert "ask again for" not in note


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
    assert "ask again for" not in note
    assert "shorter since" not in note
