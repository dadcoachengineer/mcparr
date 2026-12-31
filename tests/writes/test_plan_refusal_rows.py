"""The journal's row for a change that an action's plan refuses: at the preview, and where the
plan is made again at the confirmation."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.safety.masker import Category, Literal
from mcparr.tools.registry import ToolError
from mcparr.writes.actions.docker import RESTART_CONTAINER
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.preview import QUIET_ROWS_PER_HOUR
from mcparr.writes.spec import PlanRefused
from writes import preview_rig
from writes.arr_rig import ArrRig
from writes.confirm_rig import at_read, confirmed, events, running
from writes.person_rig import Person, make_rig, person_document, serving
from writes.preview_rig import ARGUMENTS, NAME, Rig, code_of, said
from writes.test_action_arr_wrong import BY_TOOL
from writes.test_action_docker import NAME as CONTAINER
from writes.test_action_docker import FakeDocker, row
from writes.test_action_sonarr import TVDB_ID
from writes.test_docker_restart_server import TOOL, fake, server  # noqa: F401 - a fixture

pytestmark = pytest.mark.anyio

WRONG: dict[str, Any] = {**ARGUMENTS, "tvdb_id": TVDB_ID + 1}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def rows(rig: Rig | ArrRig) -> list[tuple[object, object, str]]:
    return [(r["event"], r["detail"], str(r["plan"])) for r in rig.rows()]


async def ask(rig: Rig | ArrRig, tool: str, arguments: dict[str, Any]) -> str:
    async with rig.running() as c:
        found = await c.call(arguments, name=tool)
    assert found["isError"], said(found)
    return said(found)


@pytest.mark.parametrize(
    ("asked", "lists", "code"),
    [
        ("other", {}, "not_restartable"),
        (CONTAINER, {"restartable": [CONTAINER], "essential": [CONTAINER]}, "essential"),
        ("no-such-one", {"restartable": ["no-such-one"]}, "not_found"),
    ],
    ids=["unlisted", "never-restart", "not-found"],
)
async def test_a_refused_restart_has_one_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeDocker,  # noqa: F811
    asked: str,
    lists: dict[str, Any],
    code: str,
) -> None:
    fake.rows = [row("c" * 64, CONTAINER), row("d" * 64, "other")]
    if code == "not_found":

        async def missing(_: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"message": "No such container"})

        fake.faults[("GET", f"/containers/{asked}/json", 1)] = missing
    rig = server(tmp_path, monkeypatch, **lists)
    answer = await ask(rig, TOOL, {"container": asked})
    [(event, detail, planned)] = rows(rig)
    assert (event, detail) == ("refused", "gate")
    assert planned.startswith(f"not planned ({code}): "), planned
    assert planned.endswith(f"Asked for: container: {asked}"), planned
    # The row's sentence is the answer's.
    assert planned.split("): ", 1)[1].split(" Asked for:")[0] in answer
    [stored] = rig.rows()
    assert (stored["tool"], stored["instance"], stored["class"]) == (TOOL, "box", "local")
    assert fake.writes == []


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_a_tag_that_is_not_listed_has_a_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    case = BY_TOOL[f"{kind}_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    await ask(rig, case.tool, {**case.arguments, "change": "add", "tags": ["secret-shelf", "x"]})
    [(event, detail, planned)] = rows(rig)
    assert (event, detail) == ("refused", "gate")
    assert "change: add; tags: secret-shelf, x" in planned, planned


async def test_the_apps_names_that_the_answer_lists_are_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = BY_TOOL["sonarr_set_quality_profile"]
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps["sonarr"].profiles.append({"id": 8, "name": "Only-In-The-App"})
    answer = await ask(rig, case.tool, {**case.arguments, "quality_profile": "Nope"})
    assert "Only-In-The-App" in answer
    [(_, _, planned)] = rows(rig)
    assert "quality_profile: Nope" in planned
    assert "Only-In-The-App" not in planned


async def test_what_was_asked_for_is_masked_by_its_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = BY_TOOL["sonarr_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    await ask(rig, case.tool, {**case.arguments, "change": "add", "tags": ["user@example.com"]})
    [(_, _, planned)] = rows(rig)
    assert "tags: [REDACTED" in planned, planned
    assert "user@example.com" not in str(rig.rows())


async def test_what_the_refusal_declares_is_masked_in_what_was_asked_for(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeDocker,  # noqa: F811
) -> None:
    async def plan(context: Any, arguments: Any) -> Any:
        declared = (Literal("zebracorn", Category.CREDENTIAL),)
        raise PlanRefused("fake", "Not this one.", declared=declared)

    config = preview_rig.document(
        {
            "enabled": True,
            "instances": {"box": {"local": True, "actions": {TOOL: True}}},
            "confirmers": {TOOL: "model"},
        },
        [{"kind": "docker", "name": "box", "url": "http://192.0.2.20:2375"}],
    )
    action = replace(RESTART_CONTAINER, plan=plan)
    rig = Rig(tmp_path, monkeypatch, config=config, action=action)
    await ask(rig, TOOL, {"container": "zebracorn"})
    [(_, _, planned)] = rows(rig)
    assert planned.startswith("not planned (fake): Not this one. Asked for: container: [")
    assert "zebracorn" not in str(rig.rows())


async def test_the_rows_share_the_hourly_cap_on_rows_that_count_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        for _ in range(QUIET_ROWS_PER_HOUR + 3):
            await c.call(WRONG)
        assert len(rig.rows()) == QUIET_ROWS_PER_HOUR
        # A refusal by the gate comes out of the same share.
        await c.call({**ARGUMENTS, "instance": "sonarr-none"})
        assert len(rig.rows()) == QUIET_ROWS_PER_HOUR
        answered = await c.call(WRONG)
    assert "has another TheTVDB id" in said(answered)


async def test_the_rows_count_toward_no_limit_pause_or_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    async with running(rig) as c:
        for _ in range(5):
            await c.call(WRONG)
        first = await c.call(ARGUMENTS)
        done = await c.call(confirmed(code_of(first)))
    assert done["isError"] is False, said(done)
    assert [event for event, _ in events(rig)][:6] == ["refused"] * 5 + ["sending"]


async def test_a_row_that_cannot_be_written_changes_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path / "written", monkeypatch)
    wanted = await ask(rig, NAME, WRONG)
    other = Rig(tmp_path / "failing", monkeypatch)

    def failing(*args: Any, **kwargs: Any) -> None:
        raise OSError("fake: no space")

    monkeypatch.setattr(other.service.journal, "record", failing)
    assert await ask(other, NAME, WRONG) == wanted
    assert other.rows() == []


async def test_an_error_of_the_app_is_not_a_refusal_of_mcparrs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def plan(context: Any, arguments: Any) -> Any:
        raise ToolError("fake: the app did not answer")

    async def slow(context: Any, arguments: Any) -> Any:
        await anyio.sleep(30)

    for number, one in enumerate((plan, slow)):
        action = replace(SET_MONITORED, plan=one)
        rig = Rig(tmp_path / str(number), monkeypatch, action=action)
        rig.previews.plan_seconds = 0.05
        await ask(rig, NAME, ARGUMENTS)
        assert rig.rows() == []


# --- the plan made again at the confirmation ------------------------------------------------------


async def test_a_refusal_at_the_confirming_call_has_one_row_that_says_why(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeDocker,  # noqa: F811
) -> None:
    rig = server(tmp_path, monkeypatch)
    async with running(rig) as c:
        first = await c.call({"container": CONTAINER}, name=TOOL)
        fake.found["State"].update({"Running": False, "Status": "exited"})
        then = await c.call(confirmed(code_of(first), {"container": CONTAINER}), name=TOOL)
    assert then["isError"], said(then)
    [(event, detail, planned)] = rows(rig)
    assert (event, detail) == ("refused", "after_token")
    assert planned.startswith("not planned (not_running): "), planned
    assert planned.endswith(f"Asked for: container: {CONTAINER}")
    assert fake.writes == []


@pytest.mark.parametrize("reloaded", [False, True], ids=["refused", "voided"])
async def test_a_question_whose_plan_refuses_afterwards_keeps_one_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reloaded: bool
) -> None:
    rig = make_rig(tmp_path, monkeypatch)

    def changed() -> None:
        rig.sonarr.series["tvdbId"] = TVDB_ID + 1
        if reloaded:
            rig.reload(person_document())

    at_read(rig, 2, changed)
    person = Person()
    async with serving(rig) as served, served.client(person) as c:
        result = await served.ask(c)
    assert result.is_error, result
    assert len(person.asked) == 1
    assert [event for event, _, _ in rows(rig)] == ["asked", "refused"]
    asked, ended = rig.rows()
    assert asked["attempt"] == ended["attempt"]
    if reloaded:
        assert (ended["detail"], ended["plan"]) == ("voided", None)
    else:
        assert ended["detail"] == "after_token"
        assert str(ended["plan"]).startswith("not planned (target_mismatch): ")
