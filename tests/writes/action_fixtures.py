"""Fixture actions, which exist only in the tests, and the hook that registers one.

:func:`register` is the only way an action reaches a service: it replaces the shipped list in
memory, for one test. Nothing in the package does that, and no setting can.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

import pytest
from fake_kinds import InstanceName
from pydantic import Field

from mcparr.tools.registry import ToolInput
from mcparr.writes import shipped
from mcparr.writes.classes import ActionClass
from mcparr.writes.spec import ActionSpec, ApplyContext, ApplyResult, Plan, PlanContext
from mcparr.writes.wrules import RoundTripRule


class FlagInput(ToolInput):
    instance: InstanceName | None = None
    dry_run: bool = False
    confirm_token: Annotated[
        str | None, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$", max_length=100)
    ] = None


SET_FLAG = RoundTripRule(
    name="set_flag", method="PUT", path="/api/v3/item/{id:int}", changes=frozenset({"monitored"})
)


@dataclass(frozen=True)
class WriteRuleStub:
    name: str = "set_flag"
    method: str = "PUT"


async def never_plan(context: PlanContext, arguments: Any) -> Plan:
    raise AssertionError("no action is planned")


async def never_apply(context: ApplyContext, plan: Plan) -> ApplyResult:
    raise AssertionError("no action is applied")


def means(plan: Plan) -> str:
    return "A fixture sentence."


def action(**changed: Any) -> ActionSpec:
    values: dict[str, Any] = {
        "name": "fakearr_set_flag",
        "title": "Set a flag",
        "description": "A fixture action.",
        "service": "fakearr",
        "cls": ActionClass.LOCAL,
        "effects": frozenset(),
        "input_model": FlagInput,
        "plan": never_plan,
        "apply": never_apply,
        "plan_reads": ("item",),
        "write_rules": (SET_FLAG,),
        "targets_torrent": False,
        "meaning": means,
    }
    return ActionSpec(**{**values, **changed})


def register(monkeypatch: pytest.MonkeyPatch, *specs: ActionSpec) -> None:
    monkeypatch.setattr(shipped, "ACTIONS", specs)
