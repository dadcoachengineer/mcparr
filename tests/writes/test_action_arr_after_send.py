"""What an arr action says once its request may have left: each value is what was asked for,
worded as that, or what was read back. What only held before the send (how many other tags stay)
is in no answer and no row after it. The app's other tags are removed in every case, so that a
count kept from the preview would be false."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from mcparr.writes.spec import stated
from writes.arr_rig import CLIENT_NAME, ArrRig, FakeArr, Fault, answer, switches
from writes.person_rig import Person, serving
from writes.preview_rig import code_of, said
from writes.test_action_arr_whole import CASES, DELEGABLE, Case

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


ASKED = {"monitored", "quality_profile", "tags_to_add", "tags_to_remove", "tag"}
READ = {
    "monitored",
    "quality_profile",
    "asked_tags_on_the_item",
    "asked_tags_off_the_item",
    "tag",
    "tag_exists",
    "episodes_as_asked",
    "albums_as_asked",
}
# Each field as the texts say it.
SAID = {
    "monitored": "monitored",
    "quality profile": "quality_profile",
    "tags to add": "tags_to_add",
    "tags to remove": "tags_to_remove",
    "new tag": "tag",
    "tag": "tag",
    "asked tags on it": "asked_tags_on_the_item",
    "asked tags no longer on it": "asked_tags_off_the_item",
    "episodes as asked": "episodes_as_asked",
    "albums as asked": "albums_as_asked",
}
OUTCOMES = ("made", "drift", "not verified", "unknown", "refused")
CREATE = [case for case in CASES if case.tool.endswith("_create_tag")]
NAMES = [case.tool for case in DELEGABLE]


def _others_go(app: FakeArr, case: Case) -> None:
    """Every tag but the asked ones leaves the item, as an auto tagging rule can do."""
    labels = case.arguments.get("tags", ()) if case.arguments.get("change") == "add" else ()
    asked = {tag["id"] for tag in app.tags if tag["label"] in {one.lower() for one in labels}}
    app.item["tags"] = sorted(set(app.item["tags"]) & asked)


def _end(app: FakeArr, case: Case, outcome: str) -> None:
    """Make the send of ``case`` end as ``outcome``."""

    def after(respond: Fault) -> Fault:
        async def fault(request: httpx.Request) -> httpx.Response:
            try:
                return await respond(request)
            finally:
                _others_go(app, case)

        return fault

    async def serve(request: httpx.Request) -> httpx.Response:
        return app.serve(request)

    ends: dict[str, Fault] = {
        "made": serve,
        "drift": answer(202, []),
        "not verified": serve,
        "unknown": app.stored_then_cut(),
        "refused": answer(400, {"message": "APPTEXT"}),
    }
    app.faults[case.request] = after(ends[outcome])
    if outcome != "not verified":
        return
    for path in (f"/{app.noun}/7", "/episode", "/album", "/tag"):

        async def unread(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500) if app.writes else app.serve(request)

        app.faults[("GET", path)] = unread


def _bare(text: str) -> str:
    return re.sub(r"<<untrusted:[a-z.]+>>|<</>>", "", text)


def _asked(text: str) -> set[str]:
    """The lines that say the change: "Change: field from a to b." and "field: value."."""
    found = set()
    for line in _bare(text).splitlines():
        # An error starts with the tool's own name.
        if re.match(r"(?:sonarr|radarr|lidarr)_\w+: ", line):
            continue
        match = re.match(r"(?:Change: ([a-z ]+) from |([A-Z][a-z ]+): )", line)
        if match and match[2] not in ("Target", "Read back from"):
            said_as = match[1] or match[2].lower()
            if said_as not in SAID:
                assert not match[1], line
                continue
            assert SAID[said_as] in ASKED, line
            found.add(line)
    return found


def _truth(app: FakeArr, case: Case, field: str) -> str:
    """What the app holds now for ``field``, as an answer words it."""
    words = {True: "yes", False: "no"}
    if field == "monitored":
        if case.stored[0] == "children":
            return words[case.stored[1]]
        return words[app.item["monitored"]]
    if field == "quality_profile":
        (name,) = [p["name"] for p in app.profiles if p["id"] == app.item["qualityProfileId"]]
        return str(name)
    labels = {tag["id"]: tag["label"] for tag in app.tags}
    if field.startswith("asked_tags_"):
        on = field == "asked_tags_on_the_item"
        held = sorted(labels[t] for t in case.body["tags"] if (t in app.item["tags"]) is on)
        return ", ".join(held) or "(nothing)"
    if field == "tag_exists":
        return words[case.arguments["label"] in labels.values()]
    if field == "tag":
        return str(case.arguments["label"])
    done = sum(
        1 for one in app.children if one["monitored"] is case.stored[1] and one["id"] % 10 != 3
    )
    return f"{done} of {len(case.items)}"


def _check(found: dict[str, Any], app: FakeArr, case: Case, preview: str, outcome: str) -> None:
    text = said(found)
    everything = str(found)
    for gone in (r"\bstays? as\b", "before_send", "other_tags", r"\b0 other"):
        assert not re.search(gone, everything), everything
    assert _asked(text) <= _asked(preview), text
    lines = re.findall(
        r"^Read back from \w+(?: after the change)?: (.*?)(?:, not .*)?\.$",
        _bare(text),
        re.MULTILINE,
    )
    read = []
    for line in lines:
        if line in ("the tag is there", "the tag is not there"):
            read.append(("tag_exists", "no" if "not" in line else "yes"))
        elif line != "it was found as asked":
            said_as, value = re.split(r" (?:is|are) ", line, maxsplit=1)
            read.append((SAID.get(said_as, said_as), value))
    for field, value in read:
        assert field in READ, text
        assert value == _truth(app, case, field), text
    if outcome in ("drift", "unknown"):
        assert read, text
    for change in found.get("structuredContent", {}).get("changes", []):
        assert change["field"] in ASKED, found


def _check_rows(rig: ArrRig) -> None:
    for row in rig.rows():
        assert not re.search(r"\bstays? as\b|other_tags", str(row)), row


@pytest.mark.parametrize("outcome", OUTCOMES)
@pytest.mark.parametrize("case", DELEGABLE, ids=NAMES)
async def test_no_answer_after_a_send_states_a_planned_value_as_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case, outcome: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps[case.kind]
    # One more tag on the item, so that each tag change leaves another to stay.
    app.tags.append({"id": 8, "label": "made-up"})
    app.item["tags"] = sorted({*app.item["tags"], 8})
    stays = len(set(app.item["tags"]) - set(case.body.get("tags", ())))
    async with rig.running() as c:
        first = await c.call(case.arguments, name=case.tool)
        _end(app, case, outcome)
        sent = {**case.arguments, "confirm_token": code_of(first)}
        done = await c.call(sent, name=case.tool)
        again = await c.call(sent, name=case.tool)
    preview = said(first)
    if case.tool.endswith("_change_tags"):
        kept = (
            "1 other tag stays as it is." if stays == 1 else f"{stays} other tags stay as they are."
        )
        assert kept in preview, preview
        assert first["structuredContent"]["before_send"] == [kept]
    assert app.writes == [case.request]
    for found in (done, again):
        _check(found, app, case, preview, outcome)
    _check_rows(rig)


@pytest.mark.parametrize("case", DELEGABLE, ids=NAMES)
async def test_an_ask_for_what_is_already_so_states_nothing_of_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps[case.kind]
    async with rig.running() as c:
        first = await c.call(case.arguments, name=case.tool)
        await c.call({**case.arguments, "confirm_token": code_of(first)}, name=case.tool)
        _others_go(app, case)
        later = await c.call(case.arguments, name=case.tool)
    assert not later.get("isError"), said(later)
    assert later["structuredContent"]["status"] == "no_change", said(later)
    assert later["structuredContent"]["changes"] == []
    assert not re.search(r"\bstays? as\b", str(later))


@pytest.mark.parametrize("outcome", OUTCOMES)
@pytest.mark.parametrize("case", CREATE, ids=[case.tool for case in CREATE])
async def test_no_answer_about_a_new_tag_states_one_that_was_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case, outcome: str
) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(confirmers=None))
    app = rig.apps[case.kind]

    async def meanwhile() -> None:
        _end(app, case, outcome)

    who = Person(meanwhile=meanwhile)
    async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
        done = await c.call_tool(case.tool, case.arguments)
    found = done.model_dump(by_alias=True, mode="json", exclude_none=True)
    assert app.writes == [case.request]
    _check(found, app, case, "New tag: made-up-4k.", outcome)


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_the_journal_keeps_the_tag_counts_of_an_unknown_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    (case,) = [case for case in CASES if case.tool == f"{kind}_set_quality_profile"]
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps[kind]
    app.item["tags"] = [1, 3]
    async with rig.running() as c:
        first = await c.call(case.arguments, name=case.tool)
        _end(app, case, "unknown")
        done = await c.call({**case.arguments, "confirm_token": code_of(first)}, name=case.tool)
    note = f"2 other tags were removed since the preview; look in {kind.capitalize()}."
    assert note in said(done), said(done)
    assert note in str(rig.rows()[-1]["detail"])


Make = Callable[[dict[str, Any]], None]


@pytest.mark.parametrize(
    ("tags", "note"),
    [
        ([1, 2, 3], "1 other tag was added since the preview"),
        ([1], "1 other tag was removed since the preview"),
        ([1, 2], "1 other tag was added and 1 other tag was removed since the preview"),
    ],
    ids=["added", "removed", "both"],
)
async def test_the_note_counts_only_what_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tags: list[int], note: str
) -> None:
    (case,) = [case for case in CASES if case.tool == "sonarr_set_quality_profile"]
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps["sonarr"]
    app.item["tags"] = [1, 3]
    app.auto = lambda item: item.update(tags=tags)
    async with rig.running() as c:
        first = await c.call(case.arguments, name=case.tool)
        done = await c.call({**case.arguments, "confirm_token": code_of(first)}, name=case.tool)
    assert f"{note}; look in Sonarr." in said(done), said(done)


def test_only_a_list_with_nothing_before_it_is_said_as_a_list() -> None:
    assert stated(None, ("kids",))
    assert stated(None, [])
    for old, new in (("a", "a"), (3, 3), (None, "kids"), (("a",), ("a",)), (None, None)):
        assert not stated(old, new), (old, new)
