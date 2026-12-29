"""A name copied from a read's answer is taken by an action as by a read tool: fence and escapes
off, before anything looks at it."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import Field

from mcparr.safety.fence import fence
from mcparr.safety.unfence import MAX_UNFENCED, unfence_name
from mcparr.writes.actions.sonarr import SET_MONITORED, SetMonitoredInput
from mcparr.writes.classes import ArgKind
from mcparr.writes.spec import ActionSpec, Plan, PlanContext
from writes.preview_rig import ARGUMENTS, Rig, code_of, said

pytestmark = pytest.mark.anyio

Name = Annotated[str, ArgKind.ACTED, Field(max_length=20)]


class NamedInput(SetMonitoredInput):
    label: Name = ""
    labels: list[Name] | None = Field(default=None, min_length=1, max_length=5)


def fenced(name: str) -> str:
    return str(fence("sonarr", "tag", name))


def named(seen: list[tuple[str, list[str]]]) -> ActionSpec:
    async def plan(context: PlanContext, arguments: Any) -> Plan:
        seen.append((arguments.label, arguments.labels or []))
        return await SET_MONITORED.plan(context, arguments)

    return replace(SET_MONITORED, input_model=NamedInput, plan=plan)


@pytest.mark.parametrize(
    ("typed", "name"),
    [
        (fenced("movies"), "movies"),
        (fenced("R&D <new>"), "R&D <new>"),
        ("R&amp;D", "R&D"),
        ("&amp;lt;", "&lt;"),
        ("movies", "movies"),
        # Not exactly one whole fence: as typed.
        (f" {fenced('a')}", f" {fenced('a')}"),
        (f"{fenced('a')}{fenced('b')}", f"{fenced('a')}{fenced('b')}"),
        ("<<untrusted:sonarr.tag>>R&amp;D", "<<untrusted:sonarr.tag>>R&amp;D"),
        ("R&amp;D<</>>", "R&amp;D<</>>"),
        ("a" * MAX_UNFENCED + "&amp;", "a" * MAX_UNFENCED + "&amp;"),
    ],
)
def test_only_one_whole_fence_is_taken_off(typed: str, name: str) -> None:
    assert unfence_name(typed) == name


async def test_the_plan_and_the_code_read_the_name_without_its_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, list[str]]] = []
    rig = Rig(tmp_path, monkeypatch, action=named(seen))
    # Longer than the limit as typed, within it as a name.
    sent = {**ARGUMENTS, "label": fenced("R&D"), "labels": [fenced("movies"), "tv"]}
    async with rig.running() as client:
        code = code_of(await client.call(sent))
        plain = {**ARGUMENTS, "label": "R&D", "labels": ["movies", "tv"], "confirm_token": code}
        answer = await client.call(plain)
    assert seen == [("R&D", ["movies", "tv"])] * 2
    assert "The change was made." in said(answer)


async def test_a_name_twice_is_found_once_the_fence_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, list[str]]] = []
    rig = Rig(tmp_path, monkeypatch, action=named(seen))
    async with rig.running() as client:
        answer = await client.call({**ARGUMENTS, "labels": [fenced("movies"), "movies"]})
    assert "an item is there twice" in said(answer)
    assert seen == []
    assert rig.sonarr.log == []


@pytest.mark.parametrize("name", ["confirm_token", "instance"])
async def test_a_code_and_an_id_are_taken_as_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=named([]))
    value = fenced("sonarr-main" if name == "instance" else "abc")
    async with rig.running() as client:
        answer = await client.call({**ARGUMENTS, name: value})
    assert "invalid arguments" in said(answer)
    assert rig.sonarr.writes == []
