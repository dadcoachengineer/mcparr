"""Each new action of Sonarr, Radarr and Lidarr through the whole path: preview, the yes of the
assistant where the owner delegated it or of a person, the one request, the read back, a repeat of
the call, and the same ask again."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from mcparr.writes.actions import arr_editor
from writes.arr_rig import ARTIST_MBID, CLIENT_NAME, ArrRig, FakeArr, switches
from writes.person_rig import Person, serving
from writes.person_rig import said as person_said
from writes.preview_rig import code_of, said

pytestmark = pytest.mark.anyio

SERIES = {"series_id": 7, "tvdb_id": 900001}
MOVIE = {"movie_id": 7, "tmdb_id": 800001}
ARTIST = {"artist_id": 7, "foreign_artist_id": ARTIST_MBID}


@dataclass(frozen=True)
class Case:
    tool: str
    arguments: dict[str, Any]
    request: tuple[str, str]
    body: dict[str, Any]
    lines: tuple[str, ...]
    stored: tuple[str, Any]
    items: tuple[str, ...] = ()
    meaning: str = ""
    question: str = field(default="", compare=False)

    @property
    def kind(self) -> str:
        return self.tool.split("_", 1)[0]


def fenced(service: str, part: str, text: str) -> str:
    return f"<<untrusted:{service}.{part}>>{text}<</>>"


def _profile(kind: str, noun: str, target: dict[str, Any]) -> Case:
    return Case(
        tool=f"{kind}_set_quality_profile",
        arguments={**target, "quality_profile": "uhd"},
        request=("PUT", f"/{noun}/editor"),
        body={f"{noun}Ids": [7], "qualityProfileId": 6},
        lines=(
            f"Change: quality profile from {fenced(kind, 'value', 'HD Made-Up')} to "
            f"{fenced(kind, 'value', 'UHD')}.",
        ),
        stored=("qualityProfileId", 6),
        meaning="automatic release checks and imports will use the new profile",
        question="Change the quality profile of",
    )


def _tags(kind: str, noun: str, target: dict[str, Any], change: str) -> Case:
    add = change == "add"
    return Case(
        tool=f"{kind}_change_tags",
        arguments={**target, "change": change, "tags": ["Anime", "keep"] if add else ["keep"]},
        request=("PUT", f"/{noun}/editor"),
        # The tag the item has is not sent again.
        body={f"{noun}Ids": [7], "tags": [1] if add else [3], "applyTags": change},
        # The tags that move, never the item's list.
        lines=(
            (f"Tags to add: {fenced(kind, 'value', 'anime')}.", "1 other tag stays as it is.")
            if add
            else (f"Tags to remove: {fenced(kind, 'value', 'keep')}.",)
        ),
        stored=("tags", [1, 3] if add else []),
        meaning="Tags decide which indexers, download clients",
        question="Add tags to" if add else "Remove tags from",
    )


def _create(kind: str) -> Case:
    return Case(
        tool=f"{kind}_create_tag",
        arguments={"label": "made-up-4k"},
        request=("POST", "/tag"),
        body={"label": "made-up-4k"},
        lines=(f"New tag: {fenced(kind, 'value', 'made-up-4k')}.",),
        stored=("", None),
        meaning="deletes a tag that stays unused",
        question="Create the tag",
    )


def _episode(number: int) -> str:
    return fenced("sonarr", "item", f"S01E0{number} Made-Up Part {number}")


def _album(number: int) -> str:
    return fenced("lidarr", "item", f"Made-Up Album {number} (200{number})")


CASES = [
    Case(
        tool="sonarr_set_episodes_monitored",
        arguments={**SERIES, "episode_ids": [103, 102, 101], "monitored": True},
        request=("PUT", "/episode/monitor"),
        # The one that is monitored already is not sent.
        body={"episodeIds": [101, 102], "monitored": True},
        lines=("Change: monitored from no to yes.", "Items (2):"),
        stored=("children", True),
        items=(_episode(1), _episode(2)),
        meaning="can then download these episodes",
        question="Start monitoring episodes of",
    ),
    Case(
        tool="radarr_set_monitored",
        arguments={**MOVIE, "monitored": False},
        request=("PUT", "/movie/editor"),
        body={"movieIds": [7], "monitored": False},
        lines=("Change: monitored from yes to no.",),
        stored=("monitored", False),
        meaning="will then skip this movie",
        question="Stop monitoring",
    ),
    Case(
        tool="lidarr_set_albums_monitored",
        arguments={**ARTIST, "album_ids": [201, 202, 203], "monitored": True},
        request=("PUT", "/album/monitor"),
        body={"albumIds": [201, 202], "monitored": True},
        lines=("Change: monitored from no to yes.", "Items (2):"),
        stored=("children", True),
        items=(_album(1), _album(2)),
        meaning="can then download these albums",
        question="Start monitoring albums of",
    ),
    _profile("sonarr", "series", SERIES),
    _profile("radarr", "movie", MOVIE),
    _profile("lidarr", "artist", ARTIST),
    _tags("sonarr", "series", SERIES, "add"),
    _tags("radarr", "movie", MOVIE, "remove"),
    _tags("lidarr", "artist", ARTIST, "add"),
    _create("sonarr"),
    _create("radarr"),
    _create("lidarr"),
]


def _one_item(case: Case) -> Case:
    """``case`` with one item that changes: the assistant's yes takes no more than one."""
    if len(case.items) < 2:
        return case
    key = "episode_ids" if case.kind == "sonarr" else "album_ids"
    ids_key = "episodeIds" if case.kind == "sonarr" else "albumIds"
    first, monitored = (
        case.body[ids_key][0],
        case.arguments[key][-1 if case.kind == "lidarr" else 0],
    )
    return replace(
        case,
        arguments={**case.arguments, key: [monitored, first]},
        body={**case.body, ids_key: [first]},
        lines=(case.lines[0], "Items (1):"),
        items=case.items[:1],
    )


DELEGABLE = [_one_item(case) for case in CASES if not case.tool.endswith("_create_tag")]


def stored(app: FakeArr, case: Case) -> None:
    key, value = case.stored
    if key == "children":
        sent = case.body["episodeIds" if case.kind == "sonarr" else "albumIds"]
        assert all(child["monitored"] is value for child in app.children if child["id"] in sent)
    elif key:
        assert app.item[key] == value
    else:
        assert app.tags[-1] == {"id": 9, "label": "made-up-4k"}


@pytest.mark.parametrize("case", DELEGABLE, ids=lambda case: case.tool)
async def test_preview_a_delegated_yes_a_repeat_and_the_same_ask_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    app = rig.apps[case.kind]
    async with rig.running() as c:
        preview = await c.call(case.arguments, name=case.tool)
        assert not preview.get("isError"), said(preview)
        assert app.writes == []
        sent = {**case.arguments, "confirm_token": code_of(preview)}
        done = await c.call(sent, name=case.tool)
        again = await c.call(sent, name=case.tool)
        later = await c.call(case.arguments, name=case.tool)
    for line in case.lines:
        assert line in said(preview), said(preview)
    assert case.meaning in said(preview)
    assert preview["structuredContent"].get("items", []) == list(case.items)
    assert done["structuredContent"]["status"] == "applied", said(done)
    assert done["structuredContent"].get("items", []) == list(case.items)
    assert "also_changed" not in done["structuredContent"]
    assert again["structuredContent"]["replayed"] is True
    assert later["structuredContent"]["status"] == "no_change", said(later)
    assert app.writes == [case.request]
    assert app.body() == case.body
    stored(app, case)
    assert [row["outcome"] for row in rig.rows()][-1] == "applied"
    # No other app heard of it.
    assert all(not other.log for kind, other in rig.apps.items() if kind != case.kind)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
async def test_a_persons_yes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(confirmers=None))
    app = rig.apps[case.kind]
    who = Person()
    async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
        done = await c.call_tool(case.tool, case.arguments)
    assert done.structured_content is not None, person_said(done)
    assert done.structured_content["status"] == "applied", person_said(done)
    (question,) = who.asked
    assert question.startswith(f"{case.question} <<"), question
    for item in case.items:
        assert item.split(">>")[1].removesuffix("<</") in question
    assert app.writes == [case.request]
    assert app.body() == case.body
    stored(app, case)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
async def test_a_person_who_declines_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(confirmers=None))
    who = Person("decline")
    async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
        await c.call_tool(case.tool, case.arguments)
    assert len(who.asked) == 1
    assert rig.apps[case.kind].writes == []


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
async def test_a_dry_run_sends_nothing_and_gives_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    rig = ArrRig(tmp_path, monkeypatch)
    async with rig.running() as c:
        found = await c.call({**case.arguments, "dry_run": True}, name=case.tool)
    assert found["structuredContent"]["status"] == "dry_run", said(found)
    assert "confirm_token" not in found["structuredContent"]
    assert rig.apps[case.kind].writes == []


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_a_new_tag_is_a_persons_whatever_the_settings_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    tool = f"{kind}_create_tag"
    writes = switches()
    writes["confirmers"][tool] = "model"
    rig = ArrRig(tmp_path, monkeypatch, writes=writes)
    async with rig.running() as c:
        found = await c.call({"label": "made-up"}, name=tool)
    assert found["isError"]
    assert "confirm_token" not in str(found)
    assert rig.apps[kind].writes == []


@pytest.mark.parametrize("kind", ["sonarr", "radarr", "lidarr"])
async def test_what_holds_before_a_send_holds_nothing_an_app_or_a_caller_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The tag actions alone have such a sentence, and it is said to be MCParr's own."""
    moved, kept = "zzsentinel-moved", "zzsentinel-kept"
    writes = switches(writes={"tags": {"allowed": [moved]}})
    rig = ArrRig(tmp_path, monkeypatch, writes=writes)
    app = rig.apps[kind]
    app.tags = [{"id": 1, "label": moved}, {"id": 3, "label": kept}]
    for field_name in ("title", "artistName", "path", "rootFolderPath"):
        if field_name in app.item:
            app.item[field_name] = f"/zzsentinel/{field_name}"
    app.profiles[0]["name"] = "zzsentinel profile"
    app.status["instanceName"] = "zzsentinel instance"
    targets: dict[str, dict[str, Any]] = {"sonarr": SERIES, "radarr": MOVIE, "lidarr": ARTIST}
    arguments = {**targets[kind], "change": "add", "tags": [moved]}
    async with rig.running() as c:
        preview = await c.call(arguments, name=f"{kind}_change_tags")
    (sentence,) = preview["structuredContent"]["before_send"]
    assert sentence == "1 other tag stays as it is."


def test_no_other_action_says_anything_before_its_send() -> None:
    """A new one has to be shown to hold nothing of an app's before it is said to be own."""
    folder = Path(arr_editor.__file__).parent
    saying = {one.name for one in folder.glob("*.py") if "before_send=" in one.read_text()}
    # docker.py says one fixed sentence, about the media server a container is tied to, and
    # arr_search.py fixed sentences of its own with the app's name. seerr_approve.py says
    # counts, fixed sentences, the app's name and a link made from a TMDB id.
    assert saying == {"arr_editor.py", "arr_search.py", "docker.py", "seerr_approve.py"}
