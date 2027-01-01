"""Fixture actions, which exist only in the tests, and the hook that registers one.

:func:`register` is the only way an action reaches a service: it replaces the shipped list in
memory, for one test. Nothing in the package does that, and no setting can.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Annotated, Any

import pytest
from fake_kinds import InstanceName
from pydantic import Field

from mcparr.tools.registry import ToolInput
from mcparr.writes import shipped
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import ActionClass, Confirmer, Effect, PersonReason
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


@dataclass
class Found:
    """What the plan of the made-up at-once action says beside Sonarr's answer. A test changes it
    between two calls."""

    reasons: frozenset[PersonReason] = frozenset()
    parts: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    identity: str | None = None


def at_once(found: Found | None = None, **changed: Any) -> ActionSpec:
    """A made-up action that its owner can let run without a question: the shipped series switch,
    as if it searched. No shipped action is one."""
    read = Found() if found is None else found

    async def plan(context: PlanContext, arguments: Any) -> Plan:
        made = await SET_MONITORED.plan(context, arguments)
        if read.identity is not None:
            made = replace(made, target=replace(made.target, identity=read.identity))
        parts = read.parts
        if parts and "SELF" in parts:
            parts = tuple(made.target.identity if one == "SELF" else one for one in parts)
        return replace(
            made,
            person_reasons=read.reasons,
            parts=parts,
            unasked_notes=read.notes,
        )

    values: dict[str, Any] = {
        "plan": plan,
        "plan_reasons": frozenset(PersonReason),
        "cls": ActionClass.INDEXER,
        "effects": frozenset({Effect.SEARCH}),
        "confirmer": Confirmer.PERSON,
        "owner_may_delegate": True,
        "at_once": True,
    }
    return replace(SET_MONITORED, **{**values, **changed})
