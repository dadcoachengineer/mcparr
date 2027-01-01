"""What goes wrong with the actions of Sonarr, Radarr and Lidarr: ids that are not the app's or
have become something else's, answers of another shape, an error or no answer after the send,
auto tagging in the same save, a state that changes between the preview and the yes, and the
owner's tag settings. Every refusal counts the changing requests sent: none."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.writes import shipped
from writes.arr_rig import CLIENT_NAME, ArrRig, FakeArr, answer, switches
from writes.person_rig import Person, serving
from writes.person_rig import said as person_said
from writes.preview_rig import code_of, said
from writes.test_action_arr_whole import CASES, DELEGABLE, MOVIE, SERIES, Case

pytestmark = pytest.mark.anyio

BY_TOOL = {case.tool: case for case in CASES}
ITEM_CASES = [case for case in CASES if not case.tool.endswith("_create_tag")]
EDITOR_CASES = [c for c in ITEM_CASES if c.request[1].endswith("/editor")]
AUTO_CASES = [c for c in EDITOR_CASES if c.kind != "lidarr"]
NOUNS = {"sonarr": "series", "radarr": "movie", "lidarr": "artist"}
PUBLIC = {"sonarr": "tvdbId", "radarr": "tmdbId", "lidarr": "foreignArtistId"}
PUBLIC_SAID = {"sonarr": "TVDB id", "radarr": "TMDB id", "lidarr": "MusicBrainz id"}
OTHER: dict[str, Any] = {
    "sonarr": 900002,
    "radarr": 800002,
    "lidarr": "00000000-0000-4000-8000-000000000002",
}


def ids(cases: list[Case]) -> list[str]:
    return [case.tool for case in cases]


def item_path(kind: str) -> str:
    return f"/{NOUNS[kind]}/7"


async def preview(rig: ArrRig, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """What a call answers before anyone has said yes. A new tag is a person's: one who declines."""
    if tool.endswith("_create_tag"):
        who = Person("decline")
        async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
            found = await c.call_tool(tool, arguments)
        # Every caller expects an end before the question: a person who is asked would decline.
        assert who.asked == []
        return found.model_dump(mode="json", by_alias=True, exclude_none=True)
    async with rig.running() as c:
        return await c.call(arguments, name=tool)


async def refused(rig: ArrRig, case: Case, arguments: dict[str, Any] | None = None) -> str:
    found = await preview(rig, case.tool, case.arguments if arguments is None else arguments)
    assert found["isError"], said(found)
    assert "APPTEXT" not in said(found)
    assert rig.apps[case.kind].writes == []
    return said(found)


async def confirmed(
    rig: ArrRig,
    case: Case,
    meanwhile: Callable[[FakeArr], object] = lambda app: None,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Preview, ``meanwhile``, then the yes: the assistant's, or for a change of several items,
    which only a person confirms, a person's."""
    arguments = case.arguments if arguments is None else arguments
    if len(case.items) > 1:

        async def before_the_yes() -> None:
            meanwhile(rig.apps[case.kind])

        who = Person(meanwhile=before_the_yes)
        async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as asking:  # type: ignore[arg-type]
            answered = await asking.call_tool(case.tool, case.arguments)
        assert len(who.asked) == 1
        return answered.model_dump(mode="json", by_alias=True, exclude_none=True)
    async with rig.running() as c:
        first = await c.call(arguments, name=case.tool)
        assert not first.get("isError"), said(first)
        meanwhile(rig.apps[case.kind])
        sent = {**arguments, "confirm_token": code_of(first)}
        return await c.call(sent, name=case.tool)


# --- ids ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ITEM_CASES, ids=ids(ITEM_CASES))
async def test_an_id_the_app_does_not_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    name = f"{NOUNS[case.kind]}_id"
    rig.apps[case.kind].faults[("GET", f"/{NOUNS[case.kind]}/8")] = answer(
        404, {"message": "APPTEXT"}
    )
    text = await refused(rig, case, {**case.arguments, name: 8})
    assert f"has no {NOUNS[case.kind]} with this {name}" in text


@pytest.mark.parametrize("case", ITEM_CASES, ids=ids(ITEM_CASES))
async def test_an_id_of_something_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps[case.kind].item[PUBLIC[case.kind]] = OTHER[case.kind]
    assert "Look the" in await refused(rig, case)


@pytest.mark.parametrize("case", ITEM_CASES, ids=ids(ITEM_CASES))
async def test_an_id_that_becomes_something_else_before_the_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    found = await confirmed(
        rig, case, lambda app: app.item.update({PUBLIC[app.kind]: OTHER[app.kind]})
    )
    assert found["isError"], said(found)
    assert rig.apps[case.kind].writes == []


@pytest.mark.parametrize("tool", ["sonarr_set_episodes_monitored", "lidarr_set_albums_monitored"])
@pytest.mark.parametrize("how", ["unknown", "of another parent"])
async def test_a_child_that_is_not_the_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, how: str
) -> None:
    case = BY_TOOL[tool]
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps[case.kind]
    key = "episode_ids" if case.kind == "sonarr" else "album_ids"
    wanted = list(case.arguments[key])
    if how == "unknown":
        wanted.append(999)
    else:
        parent = "seriesId" if case.kind == "sonarr" else "artistId"
        next(c for c in app.children if c["id"] == wanted[0])[parent] = 8
    text = await refused(rig, case, {**case.arguments, key: wanted})
    assert f"At least one of {key}" in text


@pytest.mark.parametrize("tool", ["sonarr_set_episodes_monitored", "lidarr_set_albums_monitored"])
@pytest.mark.parametrize("wanted", [[], [101] * 2, list(range(1, 27))], ids=["none", "twice", "26"])
async def test_a_list_of_ids_that_is_not_one_to_25_each_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, wanted: list[int]
) -> None:
    case = BY_TOOL[tool]
    rig = ArrRig(tmp_path, monkeypatch)
    key = "episode_ids" if case.kind == "sonarr" else "album_ids"
    await refused(rig, case, {**case.arguments, key: wanted})
    assert rig.apps[case.kind].log == []


@pytest.mark.parametrize("tool", ["sonarr_set_episodes_monitored", "lidarr_set_albums_monitored"])
async def test_the_owners_cap_on_the_items_of_one_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    case = BY_TOOL[tool]
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"limits": {"bulk_max": 1}}))
    assert "items in one call (at most 1)" in await refused(rig, case)
    (row,) = rig.rows()
    assert (row["event"], row["detail"]) == ("refused", "limit; items in one call (at most 1)")


@pytest.mark.parametrize("case", ITEM_CASES, ids=ids(ITEM_CASES))
async def test_an_app_that_answers_with_another_item_than_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps[case.kind].item["id"] = 8
    rig.apps[case.kind].faults[("GET", item_path(case.kind))] = answer(
        200, rig.apps[case.kind].item
    )
    assert "was not what MCParr expects" in await refused(rig, case)


@pytest.mark.parametrize("tool", ["sonarr_set_episodes_monitored", "lidarr_set_albums_monitored"])
async def test_a_child_that_is_listed_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    case = BY_TOOL[tool]
    rig = ArrRig(tmp_path, monkeypatch)
    children = rig.apps[case.kind].children
    children.append(dict(children[0], monitored=not children[0]["monitored"]))
    assert "was not what MCParr expects" in await refused(rig, case)


# --- what the app answers ---------------------------------------------------------------------


def _reads(case: Case) -> list[str]:
    """The paths a preview of ``case`` reads."""
    paths = ["/system/status"]
    if case.tool.endswith("_create_tag"):
        return [*paths, "/tag"]
    paths.append(item_path(case.kind))
    if case.tool == "sonarr_set_episodes_monitored":
        return [*paths, "/episode"]
    if case.tool == "lidarr_set_albums_monitored":
        return [*paths, "/album"]
    paths.append("/qualityprofile")
    if case.tool.endswith("_change_tags"):
        paths.append("/tag")
    if case.kind == "lidarr":
        paths.append("/metadataprofile")
    if case.kind == "radarr":
        paths.append("/queue")
    return paths


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
async def test_an_answer_of_another_shape_or_an_error_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps[case.kind]
    shapes: list[object] = [b"not json", None, 5, "APPTEXT", [5], [{}], {"a": 1}]
    faults = [*(answer(200, shape) for shape in shapes), answer(500, "APPTEXT")]
    create = case.tool.endswith("_create_tag")
    async with rig.running() as c:
        for path in _reads(case):
            for fault in faults:
                app.faults = {("GET", path): fault}
                if create:
                    continue
                found = await c.call({**case.arguments, "dry_run": True}, name=case.tool)
                assert found.get("isError"), (path, said(found))
                assert "APPTEXT" not in said(found)
    if create:
        for path in _reads(case):
            for fault in faults:
                app.faults = {("GET", path): fault}
                found = await preview(rig, case.tool, case.arguments)
                assert found.get("isError"), (path, said(found))
                assert "APPTEXT" not in said(found)
    assert app.writes == []


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
async def test_another_app_at_the_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps[case.kind].status["appName"] = "Whisparr"
    assert "is not" in await refused(rig, case)


@pytest.mark.parametrize("case", EDITOR_CASES, ids=ids(EDITOR_CASES))
@pytest.mark.parametrize("stored", [0, 99, None], ids=["zero", "deleted", "none"])
async def test_an_item_whose_quality_profile_the_app_would_fail_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case, stored: int | None
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps[case.kind].item["qualityProfileId"] = stored
    assert "stored quality profile" in await refused(rig, case)


@pytest.mark.parametrize("tool", ["lidarr_set_quality_profile", "lidarr_change_tags"])
@pytest.mark.parametrize("stored", [0, 99])
async def test_an_artist_whose_metadata_profile_lidarr_would_fail_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, stored: int
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps["lidarr"].item["metadataProfileId"] = stored
    assert "stored metadata profile" in await refused(rig, BY_TOOL[tool])


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_a_profile_name_the_app_does_not_have_or_has_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    case = BY_TOOL[f"{kind}_set_quality_profile"]
    rig = ArrRig(tmp_path, monkeypatch)
    async with rig.running() as c:
        unknown = await c.call({**case.arguments, "quality_profile": "8K"}, name=case.tool)
        rig.apps[kind].profiles.append({"id": 8, "name": "Uhd"})
        twice = await c.call(case.arguments, name=case.tool)
    assert "has no quality profile of that name" in said(unknown), said(unknown)
    assert "ask the user" in said(unknown)
    for name in ("HD Made-Up", "UHD"):
        assert f"<<untrusted:{kind}.name>>{name}<</>>" in said(unknown), said(unknown)
    assert "more than one quality profile of that name" in said(twice), said(twice)
    assert rig.apps[kind].writes == []


async def test_a_profile_name_is_taken_as_written_before_letter_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = BY_TOOL["sonarr_set_quality_profile"]
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps["sonarr"].profiles.append({"id": 8, "name": "Uhd"})
    await confirmed(rig, case, arguments={**case.arguments, "quality_profile": "Uhd"})
    assert rig.apps["sonarr"].body() == {"seriesIds": [7], "qualityProfileId": 8}


# --- between the preview and the yes -----------------------------------------------------------


CHANGES: dict[str, Callable[[FakeArr], object]] = {
    "title": lambda app: app.item.update(
        {"artistName" if app.kind == "lidarr" else "title": "Another"}
    ),
    "monitored": lambda app: app.item.update(monitored=not app.item["monitored"]),
    "tags": lambda app: app.item.update(tags=[2, 3]),
    "restarted": lambda app: app.status.update(startTime="2030-01-02T00:00:00Z"),
}


@pytest.mark.parametrize("case", EDITOR_CASES, ids=ids(EDITOR_CASES))
@pytest.mark.parametrize("change", CHANGES)
async def test_a_state_that_changed_before_the_yes_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case, change: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    found = await confirmed(rig, case, CHANGES[change])
    assert found["isError"], said(found)
    assert rig.apps[case.kind].writes == []


@pytest.mark.parametrize("tool", ["sonarr_set_episodes_monitored", "lidarr_set_albums_monitored"])
@pytest.mark.parametrize("what", ["a child's flag", "the parent's flag", "a title"])
async def test_a_child_or_parent_that_changed_before_the_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, what: str
) -> None:
    case = BY_TOOL[tool]

    def meanwhile(app: FakeArr) -> None:
        if what == "the parent's flag":
            app.item["monitored"] = False
        elif what == "a title":
            app.children[1]["title"] = "Another"
        else:
            # The one already monitored is not sent, and its change ends the preview too.
            app.children[0]["monitored"] = False

    rig = ArrRig(tmp_path, monkeypatch)
    found = await confirmed(rig, case, meanwhile)
    assert found["isError"], said(found)
    assert rig.apps[case.kind].writes == []


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_a_tag_made_before_the_yes_is_not_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps[kind]
    app.tags.append({"id": 9, "label": "Made-Up"})
    found = await preview(rig, f"{kind}_create_tag", {"label": "made-up"})
    assert found["structuredContent"]["status"] == "no_change", said(found)
    assert app.writes == []


@pytest.mark.parametrize("label", ["all", "renamefiles", "Made Up", "a_b", "", "a" * 65, "a\n"])
async def test_a_label_that_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    found = await preview(rig, "sonarr_create_tag", {"label": label})
    assert found["isError"], said(found)
    if label in ("all", "renamefiles"):
        assert "does not send this word" in said(found)
    assert rig.apps["sonarr"].writes == []


# --- after the send -----------------------------------------------------------------------------


AFTER = ["500 after it was stored", "no answer"]


def _break(app: FakeArr, case: Case, how: str) -> None:
    app.faults[case.request] = app.stored_then(500) if how == AFTER[0] else app.stored_then_cut()


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
@pytest.mark.parametrize("how", AFTER)
async def test_a_send_with_no_clear_answer_is_unknown_and_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case, how: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches())
    if case.tool.endswith("_create_tag"):
        # A person confirms it: the path is the person's.
        _break(rig.apps[case.kind], case, how)
        who = Person()
        async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
            done = await c.call_tool(case.tool, case.arguments)
        text = person_said(done)
    else:
        found = await confirmed(rig, case, lambda app: _break(app, case, how))
        assert found["isError"]
        text = said(found)
    assert "cannot tell whether" in text, text
    assert "Read back from" in text, text
    assert "APPTEXT" not in text
    assert rig.apps[case.kind].writes == [case.request]
    assert rig.rows()[-1]["outcome"] == "unknown"


async def test_a_part_stored_before_a_500_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = BY_TOOL["sonarr_set_episodes_monitored"]
    rig = ArrRig(tmp_path, monkeypatch)

    async def one_stored(request: httpx.Request) -> httpx.Response:
        next(c for c in rig.apps["sonarr"].children if c["id"] == 101)["monitored"] = True
        return httpx.Response(500, json={"message": "APPTEXT"})

    found = await confirmed(rig, case, lambda app: app.faults.update({case.request: one_stored}))
    assert "episodes as asked are <<untrusted:sonarr.value>>1 of 2<</>>." in said(found)
    assert "cannot tell whether" in said(found)


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
@pytest.mark.parametrize("status", [400, 401, 404])
async def test_an_apps_refusal_is_told_without_its_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case, status: int
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    fault = answer(status, {"message": "APPTEXT"})
    if case.tool.endswith("_create_tag"):
        rig.apps[case.kind].faults[case.request] = fault
        who = Person()
        async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
            text = person_said(await c.call_tool(case.tool, case.arguments))
    else:
        text = said(
            await confirmed(rig, case, lambda app: app.faults.update({case.request: fault}))
        )
    assert "refused the change" in text, text
    assert "APPTEXT" not in text
    assert rig.apps[case.kind].writes == [case.request]


@pytest.mark.parametrize("case", ITEM_CASES, ids=ids(ITEM_CASES))
async def test_a_read_back_that_fails_is_not_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)

    def meanwhile(app: FakeArr) -> None:
        async def fault(request: httpx.Request) -> httpx.Response:
            if app.writes:
                return httpx.Response(500)
            return app.serve(request)

        app.faults[("GET", item_path(app.kind))] = fault

    found = await confirmed(rig, case, meanwhile)
    assert found["structuredContent"]["status"] == "applied_unverified", said(found)


@pytest.mark.parametrize("case", ITEM_CASES, ids=ids(ITEM_CASES))
async def test_a_change_the_app_answers_and_does_not_hold_is_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    found = await confirmed(
        rig, case, lambda app: app.faults.update({case.request: answer(202, [])})
    )
    assert "reading it back shows something else" in said(found), said(found)
    assert rig.rows()[-1]["outcome"] == "drift"


@pytest.mark.parametrize("case", ITEM_CASES, ids=ids(ITEM_CASES))
async def test_an_id_that_is_another_things_at_the_read_back_is_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)

    def meanwhile(app: FakeArr) -> None:
        async def fault(request: httpx.Request) -> httpx.Response:
            app.item[PUBLIC[app.kind]] = OTHER[app.kind]
            return app.serve(request)

        app.faults[case.request] = fault

    found = await confirmed(rig, case, meanwhile)
    assert f"{PUBLIC_SAID[case.kind]} is" in said(found), said(found)
    assert rig.rows()[-1]["outcome"] == "drift"


# --- auto tagging -------------------------------------------------------------------------------


def _adds_kids(item: dict[str, Any]) -> None:
    item["tags"] = sorted(set(item["tags"]) | {2})


def _note(added: int, removed: int, app: str) -> str:
    counts = [(added, "added"), (removed, "removed")]
    parts = [f"{n} other {'tag was' if n == 1 else 'tags were'} {what}" for n, what in counts if n]
    return f"{' and '.join(parts)} since the preview; look in {app}."


@pytest.mark.parametrize("case", AUTO_CASES, ids=ids(AUTO_CASES))
async def test_tags_that_auto_tagging_changes_are_told_as_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    async with rig.running() as c:
        rig.apps[case.kind].auto = _adds_kids
        first = await c.call(case.arguments, name=case.tool)
        sent = {**case.arguments, "confirm_token": code_of(first)}
        done = await c.call(sent, name=case.tool)
        again = await c.call(sent, name=case.tool)
    note = _note(1, 0, case.kind.capitalize())
    assert done["structuredContent"]["status"] == "applied", said(done)
    assert note in done["structuredContent"]["message"]
    for found in (done, again):
        assert note in said(found), said(found)
        assert "kids" not in str(found)
    # And the owner can see it later.
    assert note in str(rig.rows()[-1]["detail"])


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_a_tag_change_shows_and_records_no_other_tag_of_the_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    case = BY_TOOL[f"{kind}_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": {"allowed": ["kids"]}}))
    app = rig.apps[kind]
    app.tags.append({"id": 8, "label": "7 - a requester"})
    app.item["tags"] = [1, 3, 8]
    arguments = {**case.arguments, "change": "add", "tags": ["kids"]}
    async with rig.running() as c:
        first = await c.call(arguments, name=case.tool)
        sent = {**arguments, "confirm_token": code_of(first)}
        done = await c.call(sent, name=case.tool)
        again = await c.call(sent, name=case.tool)
    value = f"<<untrusted:{kind}.value>>kids<</>>"
    assert "3 other tags stay as they are." in said(first), said(first)
    assert f"asked tags on it are {value}." in said(done), said(done)
    told = done["structuredContent"]["message"]
    assert f"tags added: {value}" in told, told
    for shown in (str(first), str(done), str(again), str(rig.rows())):
        assert "requester" not in shown
        assert "anime" not in shown
        assert "keep" not in shown


async def test_the_question_names_only_the_tags_that_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(confirmers=None))
    who = Person("decline")
    case = BY_TOOL["sonarr_change_tags"]
    async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
        await c.call_tool(case.tool, case.arguments)
    (question,) = who.asked
    assert "Tags to add: <<anime>>." in question, question
    assert "1 other tag stays as it is." in question, question
    assert "goes from" not in question
    assert "keep" not in question


async def test_auto_tagging_that_adds_and_removes_tags_gives_no_planned_value_as_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = BY_TOOL["sonarr_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps["sonarr"].auto = lambda item: item.update(tags=[1, 2])
    arguments = {**SERIES, "change": "add", "tags": ["kids"]}
    found = await confirmed(rig, case, arguments=arguments)
    text = said(found)
    value = "<<untrusted:sonarr.value>>kids<</>>"
    assert f"Read back from Sonarr after the change: asked tags on it are {value}." in text
    assert _note(1, 1, "Sonarr") in text
    assert "keep" not in text
    assert "anime" not in text


@pytest.mark.parametrize("how", AFTER)
async def test_an_unknown_end_says_which_asked_tags_are_on_the_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    case = BY_TOOL["sonarr_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps["sonarr"]

    async def nothing_stored(request: httpx.Request) -> httpx.Response:
        if how == AFTER[0]:
            return httpx.Response(500, json={"message": "APPTEXT"})
        raise httpx.ReadTimeout("fake: no answer", request=request)

    found = await confirmed(rig, case, lambda _: app.faults.update({case.request: nothing_stored}))
    assert "asked tags on it are (nothing)." in said(found), said(found)
    assert "tags to add are" not in said(found)


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_a_third_profile_at_the_read_back_is_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    case = BY_TOOL[f"{kind}_set_quality_profile"]
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps[kind]
    app.profiles.append({"id": 8, "name": "Third"})

    def meanwhile(_: FakeArr) -> None:
        async def fault(request: httpx.Request) -> httpx.Response:
            response = app.serve(request)
            app.item["qualityProfileId"] = 8
            return response

        app.faults[case.request] = fault

    found = await confirmed(rig, case, meanwhile)
    assert "reading it back shows something else" in said(found), said(found)
    assert f"quality profile is <<untrusted:{kind}.value>>Third<</>>, not " in said(found)
    assert rig.rows()[-1]["outcome"] == "drift"


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_two_tags_that_differ_only_in_case_have_their_own_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    case = BY_TOOL[f"{kind}_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps[kind].tags.append({"id": 8, "label": "Anime"})
    text = await refused(rig, case, {**case.arguments, "change": "add", "tags": ["anime"]})
    assert "differ only in upper and lower case" in text
    assert "create_tag" not in text


async def test_an_allowed_label_allows_no_label_that_only_folds_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tags = {"allowed": ["strasse"]}
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    rig.apps["sonarr"].tags.append({"id": 8, "label": "stra\u00dfe"})
    case = BY_TOOL["sonarr_change_tags"]
    async with rig.running() as c:
        other = await c.call({**case.arguments, "tags": ["stra\u00dfe"]}, name=case.tool)
        # Nor is the other tag taken for the allowed name.
        found = await c.call({**case.arguments, "tags": ["strasse"]}, name=case.tool)
    assert NOT_LISTED in said(other), said(other)
    assert rig.apps["sonarr"].writes == []
    assert "has no tag of one of these labels" in said(found), said(found)


async def test_a_label_that_only_folds_to_an_existing_one_is_still_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": {"allowed": ["strasse"]}}))
    rig.apps["sonarr"].tags.append({"id": 8, "label": "stra\u00dfe"})
    who = Person("decline")
    async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
        await c.call_tool("sonarr_create_tag", {"label": "strasse"})
    (question,) = who.asked
    assert "Create the tag <<strasse>>" in question, question


@pytest.mark.parametrize(
    ("allowed", "words"),
    [
        (
            ["kids", "Keep"],
            "Names: <<untrusted:sonarr.name>>keep<</>>, <<untrusted:sonarr.name>>kids<</>>.",
        ),
        ([], "None can be changed."),
        ([f"t{n:02}" for n in range(30)], "t19<</>>, and 10 more."),
    ],
    ids=["two", "none", "thirty"],
)
async def test_a_tag_that_is_not_allowed_is_told_what_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: list[str], words: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": {"allowed": allowed}}))
    case = BY_TOOL["sonarr_change_tags"]
    assert words in await refused(rig, case, {**case.arguments, "tags": ["anime"]})


@pytest.mark.parametrize(
    ("allowed", "words"),
    [
        (["kids", "keep"], "Names: <<untrusted:sonarr.name>>kids<</>>."),
        (["Keep"], "None can be changed."),
    ],
    ids=["one-protected", "all-protected"],
)
async def test_a_protected_tag_is_not_named_as_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: list[str], words: str
) -> None:
    tags = {"allowed": allowed, "protected": ["KEEP"]}
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    case = BY_TOOL["sonarr_change_tags"]
    text = await refused(rig, case, {**case.arguments, "tags": ["anime"]})
    assert words in text, text
    assert "keep<</>>" not in text, text


@pytest.mark.parametrize(
    "tool",
    [
        "radarr_set_monitored",
        "radarr_set_quality_profile",
        "sonarr_set_quality_profile",
        "sonarr_change_tags",
    ],
)
async def test_the_preview_warns_of_auto_tagging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    found = await preview(rig, tool, BY_TOOL[tool].arguments)
    assert "auto tagging rules run on the same save" in said(found), said(found)


@pytest.mark.parametrize("change", ["add", "remove"])
@pytest.mark.parametrize("kind", ["sonarr", "radarr"])
async def test_auto_tagging_that_takes_the_asked_tag_back_is_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, change: str
) -> None:
    target = SERIES if kind == "sonarr" else MOVIE
    rig = ArrRig(tmp_path, monkeypatch)
    old = [3] if change == "add" else [1, 3]
    rig.apps[kind].item["tags"] = list(old)
    rig.apps[kind].auto = lambda item: item.update(tags=list(old))
    arguments = {**target, "change": change, "tags": ["anime"]}
    async with rig.running() as c:
        first = await c.call(arguments, name=f"{kind}_change_tags")
        found = await c.call(
            {**arguments, "confirm_token": code_of(first)}, name=f"{kind}_change_tags"
        )
    field = "asked tags on it" if change == "add" else "asked tags no longer on it"
    assert "reading it back shows something else" in said(found), said(found)
    assert f"{field} are (nothing), not " in said(found), said(found)
    # The asked tag is not one of the other tags.
    for text in (str(found), str(rig.rows()[-1]["detail"])):
        assert not re.search(r"other tags? w(as|ere)", text), text


# --- the owner's tag settings ------------------------------------------------------------------


UNREAD = "cannot read writes.tags.protected, so no tag is changed"
WHOLE = "cannot read writes.tags, so no tag is changed"
PROTECTED = "owner protects one of these tags"
NOT_LISTED = "writes.tags.allowed in config.yaml), and one of these is not there"
BOTH = ["anime", "keep"]


@pytest.mark.parametrize(
    ("tags", "words"),
    [
        ({"allowed": BOTH, "protected": ["ANIME"]}, PROTECTED),
        ({"allowed": BOTH, "protected": ["Keep"]}, PROTECTED),
        ({}, NOT_LISTED),
        ({"allowed": []}, NOT_LISTED),
        ({"allowed": ["kids"]}, NOT_LISTED),
        ({"allowed": ["anime"]}, NOT_LISTED),
        ({"allowed": "anime"}, "cannot read writes.tags.allowed, so no tag is changed"),
        ({"allowed": BOTH, "protected": "anime"}, UNREAD),
        ({"allowed": BOTH, "unknown": []}, WHOLE),
    ],
    ids=repr,
)
@pytest.mark.parametrize("change", ["add", "remove"])
@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_a_tag_the_settings_do_not_allow_is_neither_added_nor_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tags: dict[str, Any],
    words: str,
    change: str,
    kind: str,
) -> None:
    case = BY_TOOL[f"{kind}_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    arguments = {**case.arguments, "change": change, "tags": BOTH}
    assert words in await refused(rig, case, arguments)


async def test_a_list_written_with_capitals_allows_the_apps_lower_case_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tags = {"allowed": ["ANIME"], "protected": ["Kids"]}
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    case = BY_TOOL["sonarr_change_tags"]
    found = await confirmed(rig, case, arguments={**SERIES, "change": "add", "tags": ["anime"]})
    assert found["structuredContent"]["status"] == "applied", said(found)


@pytest.mark.parametrize(
    ("tags", "words"),
    [
        ({"allowed": ["made-up"], "protected": ["Made-Up"]}, PROTECTED),
        ({}, NOT_LISTED),
        ({"allowed": ["kids"]}, NOT_LISTED),
        ({"allowed": ["made-up"], "protected": 5}, UNREAD),
    ],
    ids=repr,
)
async def test_a_tag_the_settings_do_not_allow_is_not_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tags: dict[str, Any], words: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    found = await preview(rig, "sonarr_create_tag", {"label": "made-up"})
    assert words in said(found), said(found)
    assert rig.apps["sonarr"].log == []


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_a_label_the_app_does_not_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    case = BY_TOOL[f"{kind}_change_tags"]
    tags = {"allowed": ["anime", "nothing"]}
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    text = await refused(rig, case, {**case.arguments, "tags": ["anime", "nothing"]})
    assert f"{kind}_create_tag" in text


@pytest.mark.parametrize(
    "tags", [[], ["anime", "Anime"], [f"t{n}" for n in range(11)]], ids=["none", "twice", "11"]
)
async def test_a_list_of_labels_that_is_not_one_to_10_each_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tags: list[str]
) -> None:
    case = BY_TOOL["sonarr_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    await refused(rig, case, {**case.arguments, "tags": tags})
    assert rig.apps["sonarr"].log == []


# --- what the preview warns of ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "parent"),
    [("sonarr_set_episodes_monitored", "series"), ("lidarr_set_albums_monitored", "artist")],
)
async def test_an_unmonitored_parent_is_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, parent: str
) -> None:
    # One item: a preview of two is a person's.
    (case,) = [one for one in DELEGABLE if one.tool == tool]
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps[case.kind].item["monitored"] = False
    found = await preview(rig, tool, case.arguments)
    assert f"The {parent} is not monitored, so this has no effect" in said(found)


RADARR = [c for c in EDITOR_CASES if c.kind == "radarr"]


@pytest.mark.parametrize("case", RADARR, ids=ids(RADARR))
@pytest.mark.parametrize(
    ("queue", "words"),
    [
        ({"records": [{"movieId": 7}], "totalRecords": 1}, "A download of this movie is queued"),
        ({"records": [{"movieId": 8}], "totalRecords": 500}, "could not see the whole queue"),
        ({"records": [{"movieId": 8}], "totalRecords": 1}, None),
    ],
    ids=["queued", "not all read", "another movie's"],
)
async def test_a_queued_download_of_the_movie_is_said(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
    queue: dict[str, Any],
    words: str | None,
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    rig.apps["radarr"].queue = queue
    found = await preview(rig, case.tool, case.arguments)
    if words is None:
        assert "queue" not in said(found)
    else:
        assert words in said(found)
        assert "lose its match" in said(found)
    assert {"pageSize": "100", "movieIds": "7"}.items() <= next(
        q for q in rig.apps["radarr"].queries if "movieIds" in q
    ).items()


async def test_a_download_that_is_queued_before_the_yes_ends_the_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    queue = {"records": [{"movieId": 7}], "totalRecords": 1}
    found = await confirmed(
        rig, BY_TOOL["radarr_set_monitored"], lambda app: setattr(app, "queue", queue)
    )
    assert found["isError"], said(found)
    assert rig.apps["radarr"].writes == []


async def test_a_stop_cuts_the_read_back_after_a_send_with_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = BY_TOOL["sonarr_set_quality_profile"]
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps["sonarr"]

    def meanwhile(_: FakeArr) -> None:
        async def slow(request: httpx.Request) -> httpx.Response:
            if app.writes:
                rig.service.interrupt_calls()
                # Longer than a stop has, and not forever: uncut, it is read and told.
                await anyio.sleep(5)
            return app.serve(request)

        app.faults[("GET", "/series/7")] = slow
        app.faults[case.request] = app.stored_then_cut()

    found = await confirmed(rig, case, meanwhile)
    assert "cannot tell whether" in said(found), said(found)
    assert "Read back from" not in said(found)
    assert rig.rows()[-1]["outcome"] == "unknown"


async def test_the_record_names_the_tags_in_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = BY_TOOL["sonarr_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    await confirmed(rig, case)
    plans = [str(row["plan"]) for row in rig.rows() if row["plan"]]
    assert plans, plans
    assert set(plans) == {"tags to add: anime"}, plans


# Whether a plan's items are things the change changes. A new action gets its line here.
CAPPED = {
    "sonarr_set_monitored": False,
    "qbittorrent_set_category": False,
    "qbittorrent_change_tags": False,
    "docker_restart_container": False,
    "seerr_decline_request": False,
    "sonarr_set_episodes_monitored": True,
    "sonarr_set_quality_profile": False,
    "sonarr_change_tags": False,
    "sonarr_create_tag": False,
    "radarr_set_monitored": False,
    "radarr_set_quality_profile": False,
    "radarr_change_tags": False,
    "radarr_create_tag": False,
    "lidarr_set_albums_monitored": True,
    "lidarr_set_quality_profile": False,
    "lidarr_change_tags": False,
    "lidarr_create_tag": False,
    "sonarr_search_episode": True,
    "radarr_search_movie": True,
    "lidarr_search_album": True,
    "seerr_approve_request": True,
}


def test_the_cap_on_items_holds_for_the_actions_whose_items_are_changed() -> None:
    assert {action.name: action.items_capped for action in shipped.ACTIONS} == CAPPED


@pytest.mark.parametrize("kind", ["sonarr", "lidarr"])
async def test_a_label_with_a_comma_is_one_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    target = BY_TOOL[f"{kind}_change_tags"].arguments
    arguments = {**target, "change": "add", "tags": ["tv,kids"]}
    # Neither half is the tag: to protect or to allow "kids" says nothing of "tv,kids".
    tags = {"allowed": ["TV,Kids"], "protected": ["tv", "kids"]}
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    rig.apps[kind].tags.append({"id": 4, "label": "tv,kids"})
    async with rig.running() as c:
        first = await c.call(arguments, name=f"{kind}_change_tags")
        await c.call({**arguments, "confirm_token": code_of(first)}, name=f"{kind}_change_tags")
    assert said(first).count("tv,kids") >= 1, said(first)
    assert 4 in rig.apps[kind].item["tags"]
    assert len(rig.apps[kind].writes) == 1


@pytest.mark.parametrize(
    ("tags", "words"),
    [
        ({"allowed": ["tv", "kids"]}, NOT_LISTED),
        ({"allowed": ["tv,kids"], "protected": ["TV,KIDS"]}, PROTECTED),
    ],
    ids=["halves-allowed", "whole-protected"],
)
async def test_the_lists_compare_a_label_with_a_comma_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tags: dict[str, Any], words: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    rig.apps["sonarr"].tags.append({"id": 4, "label": "tv,kids"})
    case = BY_TOOL["sonarr_change_tags"]
    assert words in await refused(rig, case, {**case.arguments, "tags": ["tv,kids"]})


@pytest.mark.parametrize(
    ("kind", "names"),
    [("sonarr", ["kids", "tv,kids"]), ("lidarr", ["kids", "tv,kids"]), ("radarr", ["kids"])],
)
async def test_the_allowed_labels_named_are_those_the_app_can_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, names: list[str]
) -> None:
    tags = {"allowed": ["tv,kids", "kids"]}
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(writes={"tags": tags}))
    case = BY_TOOL[f"{kind}_change_tags"]
    text = await refused(rig, case, {**case.arguments, "tags": ["anime"]})
    assert re.findall(r"\.name>>(.*?)<</>>", text) == names, text


@pytest.mark.parametrize("case", ITEM_CASES, ids=ids(ITEM_CASES))
async def test_two_items_ask_a_person_even_where_the_assistant_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    """A caller that cannot be asked gets no code for two episodes or albums, and one for one."""
    rig = ArrRig(tmp_path, monkeypatch)
    found = await preview(rig, case.tool, case.arguments)
    if len(case.items) > 1:
        assert found["isError"], said(found)
        assert "takes more than one item" in said(found)
        assert "Do not send them one at a time." in said(found)
    else:
        assert code_of(found)
    assert rig.apps[case.kind].writes == []
