"""What a plan can read of the owner's settings: the tags, and the restarts of its one instance,
from the runtime the gate found. Nothing else of them, so a change of either refuses a confirm
whose plan depended on it."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Any

import pytest

from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import PersonReason
from mcparr.writes.settings import Restarts, Tags
from mcparr.writes.spec import (
    ActionSpec,
    ApplyContext,
    ApplyResult,
    OwnerSetting,
    Plan,
    PlanContext,
    PlanRefused,
)
from writes.preview_rig import ARGUMENTS, INSTANCE, SWITCHES, Rig, code_of, document, said

pytestmark = pytest.mark.anyio

RESTARTS = {
    "restartable": ["app", "other", "core"],
    "safe_to_bounce": ["app"],
    "essential": ["core"],
}
SETTINGS: dict[str, Any] = {
    **SWITCHES,
    "tags": {"allowed": ["keep"], "protected": ["pinned"]},
    "docker": {INSTANCE: RESTARTS},
}


class Seen:
    def __init__(self) -> None:
        self.found: list[tuple[Tags, Restarts]] = []
        self.reached: PlanContext | None = None


def spec(seen: Seen) -> ActionSpec:
    """The Sonarr action, held to the settings as a later action holds itself to them: it takes
    a container called app, which must be restartable and may need a person."""

    async def plan(context: PlanContext, arguments: Any) -> Plan:
        tags, restarts = context.tags(INSTANCE), context.restarts(INSTANCE)
        seen.found.append((tags, restarts))
        seen.reached = context
        if "app" not in restarts.restartable:
            raise PlanRefused("not_restartable", "The owner does not let this be restarted.")
        if tags.protected is None or "kept" in tags.protected:
            raise PlanRefused("protected", "This tag is protected.")
        found = await SET_MONITORED.plan(context, arguments)
        unsafe = "app" not in restarts.safe_to_bounce
        reasons = frozenset({PersonReason.NOT_SAFE_TO_RESTART} if unsafe else ())
        return replace(found, person_reasons=reasons)

    return replace(SET_MONITORED, plan=plan, owner_settings=frozenset(OwnerSetting))


async def test_a_plan_reads_the_tags_and_the_restarts_of_its_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = Seen()
    rig = Rig(tmp_path, monkeypatch, config=document(SETTINGS), action=spec(seen))
    async with rig.running() as c:
        result = await c.call()
    assert result["structuredContent"]["status"] == "preview"
    [(tags, restarts)] = seen.found
    assert tags == Tags(frozenset({"keep"}), frozenset({"pinned"}))
    assert restarts.restartable == {"app", "other"}
    assert restarts.safe_to_bounce == {"app"}
    assert restarts.essential == {"core"}
    with pytest.raises(FrozenInstanceError):
        tags.protected = frozenset()  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        restarts.restartable = frozenset()  # type: ignore[misc]
    reached = seen.reached
    assert reached is not None
    for read in (reached.tags, reached.restarts):
        with pytest.raises(Exception, match="one instance only"):
            read("films")
    # Nothing that holds the rest of the settings.
    assert not any(
        type(value).__name__ in {"WriteSettings", "Runtime", "Config"}
        for value in vars(reached).values()
    )


@pytest.mark.parametrize("tags", [["keep"], {"allowed": [], "protected": "pinned"}, {"x": []}])
async def test_tags_that_cannot_be_read_protect_every_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tags: Any
) -> None:
    seen = Seen()
    settings = {**SETTINGS, "tags": tags}
    rig = Rig(tmp_path, monkeypatch, config=document(settings), action=spec(seen))
    async with rig.running() as c:
        result = await c.call()
    assert result["isError"]
    assert seen.found[0][0].protected is None


async def test_a_plan_gets_the_restarts_of_its_own_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = Seen()
    other = {"restartable": ["elsewhere"], "safe_to_bounce": ["elsewhere"], "essential": []}
    settings = {**SETTINGS, "docker": {"films": other, INSTANCE: RESTARTS}}
    rig = Rig(tmp_path, monkeypatch, config=document(settings), action=spec(seen))
    async with rig.running() as c:
        await c.call()
    [(_, restarts)] = seen.found
    assert restarts.restartable == {"app", "other"}
    assert restarts.safe_to_bounce == {"app"}
    assert restarts.essential == {"core"}


async def test_an_instance_with_no_entry_may_restart_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = Seen()
    rig = Rig(tmp_path, monkeypatch, action=spec(seen))
    async with rig.running() as c:
        await c.call()
    assert seen.found[0][1] == Restarts()


@pytest.mark.parametrize(
    "changed",
    [
        {"docker": {INSTANCE: {**RESTARTS, "restartable": ["other"], "safe_to_bounce": []}}},
        {"docker": {INSTANCE: {**RESTARTS, "essential": ["core", "app"]}}},
        {"docker": {INSTANCE: {**RESTARTS, "safe_to_bounce": []}}},
        {"tags": {"allowed": ["keep"], "protected": ["kept"]}},
    ],
)
async def test_a_setting_changed_after_the_preview_refuses_the_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(SETTINGS), action=spec(Seen()))
    async with rig.running() as c:
        code = code_of(await c.call())
        rig.reload(document({**SETTINGS, **changed}))
        result = await c.call({**ARGUMENTS, "confirm_token": code})
    assert result["isError"], said(result)
    assert rig.sonarr.writes == []


async def test_the_same_settings_after_a_reload_let_the_confirm_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(SETTINGS), action=spec(Seen()))
    async with rig.running() as c:
        code = code_of(await c.call())
        rig.reload(document(SETTINGS))
        result = await c.call({**ARGUMENTS, "confirm_token": code})
    assert result["structuredContent"]["status"] == "applied"


def reading(setting: OwnerSetting, named: frozenset[OwnerSetting], *, at: str) -> ActionSpec:
    """The Sonarr action, which names ``named`` and reads ``setting`` when it plans or applies."""

    def read(context: PlanContext) -> None:
        (context.tags if setting is OwnerSetting.TAGS else context.restarts)(INSTANCE)

    async def plan(context: PlanContext, arguments: Any) -> Plan:
        if at == "plan":
            read(context)
        return await SET_MONITORED.plan(context, arguments)

    async def apply(context: ApplyContext, found: Plan) -> ApplyResult:
        if at == "apply":
            read(context)
        return await SET_MONITORED.apply(context, found)

    return replace(SET_MONITORED, plan=plan, apply=apply, owner_settings=named)


@pytest.mark.parametrize("setting", list(OwnerSetting))
@pytest.mark.parametrize("names_the_other", [False, True])
async def test_a_plan_cannot_read_a_setting_its_action_does_not_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: OwnerSetting, names_the_other: bool
) -> None:
    named = frozenset(OwnerSetting) - {setting} if names_the_other else frozenset[OwnerSetting]()
    action = reading(setting, named, at="plan")
    rig = Rig(tmp_path, monkeypatch, config=document(SETTINGS), action=action)
    async with rig.running() as c:
        result = await c.call()
    assert result["isError"]
    assert "does not name that setting in owner_settings" in said(result)
    assert rig.sonarr.writes == []


@pytest.mark.parametrize("setting", list(OwnerSetting))
async def test_an_apply_reads_the_setting_its_action_names_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: OwnerSetting
) -> None:
    for named, sent in ((frozenset({setting}), 1), (frozenset(OwnerSetting) - {setting}, 0)):
        folder = tmp_path / str(sent)
        folder.mkdir()
        action = reading(setting, named, at="apply")
        rig = Rig(folder, monkeypatch, config=document(SETTINGS), action=action)
        async with rig.running() as c:
            code = code_of(await c.call())
            result = await c.call({**ARGUMENTS, "confirm_token": code})
        assert len(rig.sonarr.writes) == sent, said(result)
