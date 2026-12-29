"""A question about a change in one of the arrs that ends without a yes leaves no declared value
in the journal. The arr actions declare none of their own, so each plan here is given some."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

from mcparr.safety.masker import Category, Literal
from mcparr.writes import shipped
from mcparr.writes.spec import ActionSpec, Plan, PlanContext, Target
from writes.arr_rig import CLIENT_NAME, ArrRig, switches
from writes.person_rig import Hanging, Person, serving
from writes.test_action_arr_whole import CASES
from writes.test_declared import PASSKEY
from writes.test_person_ends import expire, until

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


NAME = "Robin Quillfeather"
VALUES = (Literal(PASSKEY, Category.CREDENTIAL), Literal(NAME, Category.DISPLAY_NAME))
TOOLS = ("sonarr_set_episodes_monitored", "radarr_change_tags", "lidarr_set_albums_monitored")


def _declaring(action: ActionSpec) -> ActionSpec:
    async def plan(context: PlanContext, arguments: Any) -> Plan:
        found = await action.plan(context, arguments)
        target = Target(found.target.identity, f"Show of {NAME} {PASSKEY}", found.target.path_tail)
        items = tuple(f"{item} {PASSKEY}" for item in found.items)
        return replace(found, target=target, items=items, declared=VALUES)

    return replace(action, plan=plan)


def _rig(data: Path, monkeypatch: pytest.MonkeyPatch, tool: str) -> ArrRig:
    actions = tuple(_declaring(a) if a.name == tool else a for a in shipped.ACTIONS)
    monkeypatch.setattr(shipped, "ACTIONS", actions)
    return ArrRig(data, monkeypatch, writes=switches(confirmers=None))


def _assert_clean(rig: ArrRig, event: str) -> None:
    rows = rig.rows()
    assert [row["event"] for row in rows] == ["asked", event], rows
    for row in rows:
        assert "[REDACTED]" in str(row["target"]), rows
    for value in (PASSKEY, NAME):
        assert value not in str(rows)
        assert value not in str(rig.db.recent_activity())
    assert all(app.writes == [] for app in rig.apps.values())


def _arguments(tool: str) -> dict[str, Any]:
    (case,) = [case for case in CASES if case.tool == tool]
    return case.arguments


@pytest.mark.parametrize("tool", TOOLS)
async def test_a_declined_question_leaves_no_declared_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig = _rig(tmp_path, monkeypatch, tool)
    who = Person("decline")
    async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
        await c.call_tool(tool, _arguments(tool))
    assert len(who.asked) == 1
    _assert_clean(rig, "declined")


@pytest.mark.parametrize("tool", TOOLS)
async def test_a_question_that_times_out_leaves_no_declared_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig = _rig(tmp_path, monkeypatch, tool)
    assert rig.service.harness is not None
    rig.service.harness.settle_every = 0.05
    who = Hanging()
    async with (
        serving(rig) as s,  # type: ignore[arg-type]
        s.client(who, name=CLIENT_NAME) as c,
        anyio.create_task_group() as group,
    ):
        group.start_soon(c.call_tool, tool, _arguments(tool))
        await who.arrived.wait()
        expire(s)
        await until(lambda: "timed_out" in [row["event"] for row in rig.rows()])
        who.answer()
    _assert_clean(rig, "timed_out")


@pytest.mark.parametrize("tool", TOOLS)
async def test_a_question_that_a_stop_ends_leaves_no_declared_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig = _rig(tmp_path, monkeypatch, tool)
    who = Hanging()
    async with (
        serving(rig) as s,  # type: ignore[arg-type]
        s.client(who, name=CLIENT_NAME) as c,
        anyio.create_task_group() as group,
    ):
        group.start_soon(c.call_tool, tool, _arguments(tool))
        await who.arrived.wait()
        await rig.service.close_actions()
        who.answer()
    _assert_clean(rig, "cancelled")
