"""The searches for episodes, movies and albums: exactly the items named, one fixed command, sent
once, and an answer that claims no more than the app's own shows."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Final

import anyio
import httpx
import pytest
import yaml
from mcp import Client
from mcp.types import InputRequiredResult
from pydantic import Field

from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety.redact import HeldSecrets
from mcparr.tokens import set_token_tier
from mcparr.tools.registry import ActionRegistry, RegistryError, ToolInput
from mcparr.writes import limits as limits_module
from mcparr.writes.actions import arr_editor, arr_search, lidarr, radarr, sonarr
from mcparr.writes.classes import Audience, Effect, Tier
from mcparr.writes.elicit import ONE_AT_A_TIME, PromptTooLong, build_prompt
from mcparr.writes.guard import GuardRefused, check_arguments
from mcparr.writes.journal import Code
from mcparr.writes.limits import Limit, Refusal
from mcparr.writes.spec import ActionSpec, Change, Plan, Target
from mcparr.writes.token import MAX_PROMPT_CHARS
from mcparr.writes.wrules import WriteList, WriteRule, build_write_request
from writes.arr_rig import ARTIST_MBID, CLIENT_NAME, ArrRig, FakeArr, switches
from writes.person_rig import Hanging, Person, Served, said, serving
from writes.test_guard import AUTH

pytestmark = pytest.mark.anyio

EPISODES: Final = "sonarr_search_episode"
MOVIES: Final = "radarr_search_movie"
ALBUMS: Final = "lidarr_search_album"
SEARCHES: Final = (EPISODES, MOVIES, ALBUMS)
KIND: Final = {EPISODES: "sonarr", MOVIES: "radarr", ALBUMS: "lidarr"}
APPTEXT: Final = "APPTEXT-a-remote-server-wrote-this"
PAST: Final = "2001-02-03T00:00:00Z"
FUTURE: Final = "2999-01-01T00:00:00Z"
SECOND_MBID: Final = "00000000-0000-4000-8000-000000000002"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arr_search, "POLL_SECONDS", (0.0, 0.0, 0.0))


# --- the made-up apps -----------------------------------------------------------------------------


class SearchArr(FakeArr):
    """A made-up app with two of each parent, their items, a queue and commands."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        second = copy.deepcopy(self.item)
        second["id"] = 8
        if kind == "sonarr":
            second.update(title="The Made-Up Harbour", tvdbId=900002)
        elif kind == "radarr":
            second.update(title="The Made-Up Harbour", tmdbId=800002)
        else:
            second.update(artistName="The Made-Up Choir", foreignArtistId=SECOND_MBID)
        self.items: dict[int, dict[str, Any]] = {7: self.item, 8: second}
        self.lists: dict[int, list[dict[str, Any]]] = {}
        if kind == "radarr":
            for one in self.items.values():
                one.update(hasFile=False, isAvailable=True, digitalRelease=PAST)
        for parent, first in ((7, 101), (8, 111)):
            if kind == "sonarr":
                self.lists[parent] = [
                    {
                        "id": first + n,
                        "seriesId": parent,
                        "seasonNumber": 1,
                        "episodeNumber": n + 1,
                        "title": f"Made-Up Part {n + 1}",
                        "monitored": True,
                        "hasFile": False,
                        "airDateUtc": PAST,
                    }
                    for n in range(3)
                ]
            if kind == "lidarr":
                self.lists[parent] = [
                    {
                        "id": first + n,
                        "artistId": parent,
                        "title": f"Made-Up Album {n + 1}",
                        "monitored": True,
                        "releaseDate": PAST,
                        "statistics": {"trackFileCount": 0, "trackCount": 10},
                    }
                    for n in range(3)
                ]
        self.waiting: list[dict[str, Any]] = []
        self.unseen = 0
        """Rows the queue says it has and does not give."""
        self.commands: dict[int, dict[str, Any]] = {}
        self.outcome: dict[str, Any] = {"status": "completed", "message": APPTEXT}
        self.outcomes: list[dict[str, Any]] = []
        """The command as each read finds it; after the last, :attr:`outcome`."""

    def serve(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(self.api)
        params = request.url.params
        if request.method == "POST" and path == "/command":
            body = json.loads(request.content)
            number = 40 + len(self.commands)
            name = body.pop("name")
            found = {"id": number, "name": name, "body": {**body, "x": APPTEXT}}
            self.commands[number] = found
            return httpx.Response(201, json={**found, "status": "queued", "message": APPTEXT})
        if request.method != "GET":
            return httpx.Response(404, json={})
        if path.startswith("/command/"):
            found = self.commands[int(path.rsplit("/", 1)[1])]
            outcome = self.outcomes.pop(0) if self.outcomes else self.outcome
            extra = {"exception": APPTEXT, "clientUserAgent": APPTEXT}
            return httpx.Response(200, json={**found, **extra, **outcome})
        if path.startswith(f"/{self.noun}/"):
            item = self.items.get(int(path.rsplit("/", 1)[1]))
            return httpx.Response(200 if item else 404, json=item or {"message": "NotFound"})
        if path in ("/episode", "/album"):
            return httpx.Response(200, json=self.lists[int(params[f"{self.noun}Id"])])
        if path == "/queue":
            key = {"sonarr": "seriesIds", "radarr": "movieIds", "lidarr": "artistIds"}[self.kind]
            assert int(params[key]) in self.items
            total = len(self.waiting) + self.unseen
            return httpx.Response(200, json={"records": self.waiting, "totalRecords": total})
        return super().serve(request)

    def posted(self) -> list[Any]:
        return [json.loads(content) for _, path, content in self.sent if path == "/command"]


def child(kind: str, item_id: int, parent: int = 7) -> dict[str, Any]:
    """One item of a call, with its parent's ids."""
    if kind == "sonarr":
        return {"series_id": parent, "tvdb_id": 899_994 + parent, "episode_id": item_id}
    if kind == "radarr":
        return {"movie_id": item_id, "tmdb_id": 799_994 + item_id}
    mbid = ARTIST_MBID if parent == 7 else SECOND_MBID
    return {"artist_id": parent, "foreign_artist_id": mbid, "album_id": item_id}


KEY: Final = {EPISODES: "episodes", MOVIES: "movies", ALBUMS: "albums"}
ONE: Final[dict[str, dict[str, Any]]] = {
    EPISODES: {"episodes": [child("sonarr", 101)]},
    MOVIES: {"movies": [child("radarr", 7)]},
    ALBUMS: {"albums": [child("lidarr", 101)]},
}
TWO: Final[dict[str, dict[str, Any]]] = {
    EPISODES: {"episodes": [child("sonarr", 101), child("sonarr", 112, 8)]},
    MOVIES: {"movies": [child("radarr", 7), child("radarr", 8)]},
    ALBUMS: {"albums": [child("lidarr", 101), child("lidarr", 112, 8)]},
}
BODY: Final = {
    EPISODES: {"name": "EpisodeSearch", "episodeIds": [101]},
    MOVIES: {"name": "MoviesSearch", "movieIds": [7]},
    ALBUMS: {"name": "AlbumSearch", "albumIds": [101]},
}


def thing(app: SearchArr, item_id: int | None = None) -> dict[str, Any]:
    """The made-up episode, movie or album."""
    if app.kind == "radarr":
        return app.items[item_id or 7]
    wanted = item_id or 101
    return next(one for rows in app.lists.values() for one in rows if one["id"] == wanted)


def give_file(app: SearchArr, value: bool | None = True) -> None:
    found = thing(app)
    if app.kind == "lidarr":
        found["statistics"] = {} if value is None else {"trackFileCount": int(value)}
    elif value is None:
        del found["hasFile"]
    else:
        found["hasFile"] = value


# --- the server -----------------------------------------------------------------------------------


def build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: str | None = None,
    limits: dict[str, Any] | None = None,
) -> tuple[ArrRig, dict[str, SearchArr]]:
    """With ``owner`` "model", the owner chose "No one" for the three searches."""
    writes = switches(confirmers=None)
    for entry in writes["instances"].values():
        entry["indexer"] = True
    if owner is not None:
        writes["confirmers"] = {name: owner for name in SEARCHES}
    if limits is not None:
        writes["limits"] = limits
    rig = ArrRig(tmp_path, monkeypatch, writes=writes)
    apps = {kind: SearchArr(kind) for kind in rig.apps}
    rig.apps = dict(apps)
    set_token_tier(rig.data_dir, "local", Tier.INDEXER)
    return rig, apps


@contextlib.asynccontextmanager
async def served(
    rig: ArrRig, person: Person | None = None, *, can_ask: bool = True
) -> AsyncIterator[tuple[Client, Person, Served]]:
    answers = person or Person()
    async with serving(rig) as s, s.client(answers if can_ask else None) as client:  # type: ignore[arg-type]
        yield client, answers, s


async def call(
    rig: ArrRig,
    tool: str,
    arguments: dict[str, Any],
    person: Person | None = None,
    *,
    can_ask: bool = True,
) -> tuple[str, Any, Person]:
    async with served(rig, person, can_ask=can_ask) as (client, answers, _):
        result = await client.call_tool(tool, dict(arguments))
    return said(result), result, answers


def no() -> Person:
    return Person(content={"decision": "Do not run"})


# --- exactly the items named ----------------------------------------------------------------------


@pytest.mark.parametrize("tool", SEARCHES)
async def test_one_item_under_no_one_is_one_post_with_its_id_and_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    text, result, person = await call(rig, tool, ONE[tool], can_ask=False)
    assert not result.is_error, text
    assert person.asked == []
    assert app.posted() == [BODY[tool]]
    assert app.writes == [("POST", "/command")]
    assert all(other.log == [] for other in apps.values() if other is not app)
    sending = rig.rows()[0]
    assert (sending["confirmed_by"], sending["plan"]) == ("not-asked", "search requested")


@pytest.mark.parametrize("tool", SEARCHES)
async def test_by_default_a_person_is_asked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    text, result, person = await call(rig, tool, ONE[tool])
    assert not result.is_error, text
    assert len(person.asked) == 1
    assert person.asked[0].startswith("Search your indexers for <<")
    assert apps[KIND[tool]].posted() == [BODY[tool]]


@pytest.mark.parametrize("tool", SEARCHES)
async def test_two_parents_are_one_question_and_one_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    text, result, person = await call(rig, tool, TWO[tool])
    assert not result.is_error, text
    assert len(person.asked) == 1
    question = person.asked[0]
    assert "2 in all" in question
    assert "takes more than one item" not in question  # the person is being asked
    parent = {EPISODES: "The Made-Up Harbour", MOVIES: "The Made-Up Harbour"}
    assert parent.get(tool, "The Made-Up Choir") in question
    (posted,) = app.posted()
    assert (
        sorted(next(v for k, v in posted.items() if k != "name"))
        == {
            EPISODES: [101, 112],
            MOVIES: [7, 8],
            ALBUMS: [101, 112],
        }[tool]
    )


@pytest.mark.parametrize("tool", SEARCHES)
async def test_a_no_a_dry_run_and_a_client_that_cannot_ask_send_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    for number, (arguments, person, can_ask) in enumerate(
        (
            (ONE[tool], no(), True),
            ({**ONE[tool], "dry_run": True}, Person(), True),
            (ONE[tool], None, False),
        )
    ):
        rig, apps = build(tmp_path / str(number), monkeypatch)
        _, _, answers = await call(rig, tool, arguments, person, can_ask=can_ask)
        assert apps[KIND[tool]].writes == []
        assert len(answers.asked) == (1 if number == 0 else 0)


@pytest.mark.parametrize("tool", SEARCHES)
async def test_a_dry_run_under_no_one_sends_nothing_and_says_what_a_search_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    text, _, _ = await call(rig, tool, {**ONE[tool], "dry_run": True})
    assert apps[KIND[tool]].writes == []
    assert "Preview: nothing has been changed." in text
    assert "can download what it picks without asking again" in text


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize("wrong", ["empty", "missing", "26", "twice", "unnamed id", "extra"])
async def test_a_list_that_is_not_one_to_25_items_each_once_reads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, wrong: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    ((key, (one,)),) = ONE[tool].items()
    last = list(one)[-1]
    variants: dict[str, dict[str, Any]] = {
        "empty": {key: []},
        "missing": {},
        "26": {key: [{**one, last: 500 + n} for n in range(26)]},
        "twice": {key: [one, dict(one)]},
        "unnamed id": {key: [{k: v for k, v in one.items() if k != last}]},
        "extra": {key: [{**one, "season": 1}]},
    }
    _, result, _ = await call(rig, tool, variants[wrong])
    assert result.is_error
    assert apps[KIND[tool]].log == []


async def test_one_artist_written_in_two_cases_is_the_same_album_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    mbid = "0000000a-0000-4000-8000-00000000000b"
    apps["lidarr"].items[7]["foreignArtistId"] = mbid
    one = {"artist_id": 7, "foreign_artist_id": mbid, "album_id": 101}
    two = {**one, "foreign_artist_id": mbid.upper()}
    text, result, _ = await call(rig, ALBUMS, {"albums": [one, two]})
    assert result.is_error
    assert "there twice" in text
    assert apps["lidarr"].log == []


@pytest.mark.parametrize("tool", SEARCHES)
async def test_the_second_ids_of_every_item_are_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    ((key, (first, second)),) = TWO[tool].items()
    name = {EPISODES: "tvdb_id", MOVIES: "tmdb_id", ALBUMS: "foreign_artist_id"}[tool]
    other = first[name]
    text, result, person = await call(rig, tool, {key: [first, {**second, name: other}]})
    assert result.is_error, text
    assert "has another" in text
    assert (person.asked, apps[KIND[tool]].writes) == ([], [])


@pytest.mark.parametrize("tool", [EPISODES, ALBUMS])
async def test_an_item_of_another_parent_is_not_searched_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    ((key, (first, second)),) = TWO[tool].items()
    last = list(first)[-1]
    # The first series' item, named with the second series.
    wrong = {**second, last: first[last]}
    text, result, person = await call(rig, tool, {key: [wrong]})
    assert result.is_error
    assert "named with it" in text
    assert (person.asked, apps[KIND[tool]].writes) == ([], [])


async def test_a_movie_the_app_does_not_have_stops_the_whole_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    arguments = {"movies": [child("radarr", 7), child("radarr", 9)]}
    text, result, _ = await call(rig, MOVIES, arguments)
    assert result.is_error
    assert "has no movie with this movie_id" in text
    assert apps["radarr"].writes == []


async def test_a_special_is_not_searched_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    thing(apps["sonarr"], 112)["seasonNumber"] = 0
    text, result, person = await call(rig, EPISODES, TWO[EPISODES])
    assert result.is_error
    assert "MCParr does not search for specials" in text
    assert (person.asked, apps["sonarr"].writes) == ([], [])


# --- what is said beforehand, and after -----------------------------------------------------------


def _condition(app: SearchArr, what: str) -> None:
    found = thing(app)
    if what == "file":
        give_file(app)
    elif what == "file unsaid":
        give_file(app, None)
    elif what == "item unmonitored":
        found["monitored"] = False
    elif what == "parent unmonitored":
        app.items[7]["monitored"] = False
    elif what == "not out":
        if app.kind == "radarr":
            found["digitalRelease"] = FUTURE
        else:
            found["airDateUtc" if app.kind == "sonarr" else "releaseDate"] = FUTURE
    elif what == "no date":
        key = {"sonarr": "airDateUtc", "radarr": "digitalRelease", "lidarr": "releaseDate"}
        del found[key[app.kind]]
    elif what == "queue partly":
        app.unseen = 1
    elif what == "queue fails":

        async def fails(_: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={})

        app.faults[("GET", "/queue")] = fails


def sentence(what: str, app: str, had: str) -> str:
    early = "so a fake or early release could be picked."
    file = f"You already {had} a file for this. {app} may replace it if it finds a better version."
    radarr = app == "Radarr"
    not_out = "not out on digital or disc yet" if radarr else "not out yet"
    date = "digital or disc release date" if radarr else "date"
    return {
        "file": file,
        "file unsaid": f"MCParr can't tell whether you already {had} a file for this.",
        "item unmonitored": "It is not monitored.",
        "parent unmonitored": "It is not monitored.",
        "not out": f"It is {not_out}, {early}",
        "no date": f"{app} has no {date} for it, {early}",
        "queue partly": "MCParr couldn't read the whole queue.",
        "queue fails": "MCParr couldn't read the whole queue.",
    }[what]


CONDITIONS: Final = (
    "file",
    "file unsaid",
    "item unmonitored",
    "parent unmonitored",
    "not out",
    "no date",
    "queue partly",
    "queue fails",
)


def cases() -> list[Any]:
    return [
        pytest.param(tool, what, id=f"{KIND[tool]}-{what}")
        for tool in SEARCHES
        for what in CONDITIONS
        if not (tool == MOVIES and what == "parent unmonitored")
    ]


@pytest.mark.parametrize(("tool", "what"), cases())
async def test_the_question_says_what_the_answer_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, what: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    _condition(apps[KIND[tool]], what)
    _, _, person = await call(rig, tool, ONE[tool], no())
    assert sentence(what, KIND[tool].capitalize(), "have") in person.asked[0]


@pytest.mark.parametrize(("tool", "what"), cases())
async def test_no_one_runs_it_all_the_same_and_the_answer_says_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, what: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    _condition(app, what)
    text, result, person = await call(rig, tool, ONE[tool])
    assert not result.is_error, text
    assert (person.asked, app.posted()) == ([], [BODY[tool]])
    expected = sentence(what, KIND[tool].capitalize(), "had")
    assert expected in text
    assert expected in result.structured_content["notes"]


@pytest.mark.parametrize("tool", SEARCHES)
async def test_what_does_not_apply_is_not_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, _ = build(tmp_path, monkeypatch)
    _, _, person = await call(rig, tool, ONE[tool], no())
    question = person.asked[0]
    for words in ("a file for", "not monitored", "out yet", "no date", "whole queue"):
        assert words not in question
    assert (arr_search.OTHER_EPISODES in question) is (tool == EPISODES)


async def test_the_sentence_of_a_release_with_other_episodes_follows_a_search_nobody_saw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, _ = build(tmp_path, monkeypatch, owner="model")
    text, _, _ = await call(rig, EPISODES, ONE[EPISODES])
    assert (
        "A release that holds other episodes too can be picked, and can replace their files."
        in text
    )


async def test_one_item_of_several_with_a_file_is_said_for_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    give_file(apps["sonarr"])
    thing(apps["sonarr"], 112)["monitored"] = False
    _, _, person = await call(rig, EPISODES, TWO[EPISODES], no())
    assert "You already have a file for one or more of these." in person.asked[0]
    assert "One or more are not monitored" in person.asked[0]


@pytest.mark.parametrize("tool", SEARCHES)
async def test_an_item_already_in_the_queue_is_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    row = {EPISODES: "episodeId", MOVIES: "movieId", ALBUMS: "albumId"}[tool]
    second = {EPISODES: 112, MOVIES: 8, ALBUMS: 112}[tool]
    app.waiting = [{row: second}]
    app.unseen = 3
    text, result, person = await call(rig, tool, TWO[tool])
    assert result.is_error
    assert "already in" in text
    assert "searches for none of them" in text
    named = {EPISODES: "S01E02 Made-Up Part 2, of", MOVIES: "The Made-Up Harbour"}
    assert named.get(tool, "Made-Up Album 2 (2001), by") in text
    assert (person.asked, app.writes) == ([], [])


# --- names ----------------------------------------------------------------------------------------


async def test_the_episodes_number_and_name_come_first_and_survive_the_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    apps["sonarr"].items[7]["title"] = "Series " + "long " * 40
    thing(apps["sonarr"])["title"] = "Name " + "more " * 40
    _, _, person = await call(rig, EPISODES, ONE[EPISODES], no())
    question = person.asked[0]
    assert question.startswith("Search your indexers for <<S01E01 Name more")
    assert ">>, of <<Series long" in question


@pytest.mark.parametrize("tool", SEARCHES)
async def test_25_items_with_long_names_and_everything_to_say_fit_one_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    app = apps[KIND[tool]]
    wanted = []
    for n in range(25):
        parent, item = 300 + n, 600 + n
        long = f"{n:02d} " + "Made Up Name " * 16
        if tool == MOVIES:
            record = copy.deepcopy(app.items[7])
            record.update(
                id=item,
                title=long,
                tmdbId=799_994 + item,
                monitored=False,
                hasFile=True,
                digitalRelease=FUTURE,
            )
            app.items[item] = record
            wanted.append(child("radarr", item))
            continue
        record = copy.deepcopy(app.items[7])
        row = copy.deepcopy(app.lists[7][0])
        row.update(id=item, title=long, monitored=False)
        if tool == EPISODES:
            record.update(id=parent, title=long, tvdbId=899_994 + parent)
            row.update(seriesId=parent, episodeNumber=n + 10, hasFile=True, airDateUtc=FUTURE)
            wanted.append(child("sonarr", item, parent))
        else:
            record.update(id=parent, artistName=long)
            row.update(artistId=parent, releaseDate=FUTURE, statistics={"trackFileCount": 4})
            wanted.append({"artist_id": parent, "foreign_artist_id": ARTIST_MBID, "album_id": item})
        app.items[parent], app.lists[parent] = record, [row]
    # One that does not say whether it has a file, beside those that have one: both lines.
    if tool == MOVIES:
        del app.items[600]["hasFile"]
    elif tool == EPISODES:
        del app.lists[300][0]["hasFile"]
    else:
        app.lists[300][0]["statistics"] = {}
    app.unseen = 1
    text, _, person = await call(rig, tool, {KEY[tool]: wanted}, no())
    assert person.asked, text
    question = person.asked[0]
    assert len(question) < MAX_PROMPT_CHARS
    for n in range(25):
        first = f"<<S01E{n + 10} {n:02d} Made Up" if tool == EPISODES else f"<<{n:02d} Made Up"
        assert first in question
    assert "couldn't read the whole queue" in question
    assert "can't tell whether you already have a file" in question
    assert app.writes == []


async def test_two_that_read_alike_are_told_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    first, second = apps["lidarr"].lists[7][:2]
    second["title"] = first["title"]
    arguments = {"albums": [child("lidarr", 101), child("lidarr", 102)]}
    _, _, person = await call(rig, ALBUMS, arguments, no())
    assert ">> [id 101], by <<" in person.asked[0]
    assert ">> [id 102], by <<" in person.asked[0]


async def test_an_album_named_as_its_artist_can_be_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    name = "The Made-Up Orchestra of Very Long Names and Longer Ones"
    apps["lidarr"].items[7]["artistName"] = name
    for row in apps["lidarr"].lists[7][:2]:
        row["title"] = name
    apps["lidarr"].lists[7][1]["releaseDate"] = "2002-03-04T00:00:00Z"
    arguments = {"albums": [child("lidarr", 101), child("lidarr", 102)]}
    text, _, person = await call(rig, ALBUMS, arguments, no())
    assert person.asked, text
    assert "[id 101]" in person.asked[0]


async def test_two_movies_that_are_masked_alike_are_not_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    apps["radarr"].items[7]["title"] = "203.0.113.5 the made-up film"
    apps["radarr"].items[8]["title"] = "203.0.113.6 the made-up film"
    text, result, person = await call(rig, MOVIES, TWO[MOVIES])
    assert result.is_error, text
    assert "cannot be shown to a person clearly" in text
    assert (person.asked, apps["radarr"].writes) == ([], [])


def question_of(action: ActionSpec) -> str:
    plan = Plan(
        target=Target("episode:1:tvdb:2", "S01E01 Made-Up Part 1"),
        changes=(Change("search_requested", False, True),),
        facts={},
    )
    return build_prompt(instance=None, action=action, plan=plan, mask=lambda text: text)


STATED: Final = "the app can search your indexers"


def test_a_question_that_begins_by_saying_it_searches_says_it_once() -> None:
    question = question_of(sonarr.SEARCH_EPISODE)
    assert question.startswith("Search your indexers for <<")
    assert question.count("your indexers") == 1
    assert "It also means" not in question


@pytest.mark.parametrize(
    "words",
    ["Start a search for", "Search your library for", "Ask for", None],
    ids=["another verb", "another place", "says nothing", "no words of its own"],
)
def test_a_search_the_first_words_do_not_state_is_still_said(words: str | None) -> None:
    phrase = None if words is None else (lambda _: words)
    question = question_of(dataclasses.replace(sonarr.SEARCH_EPISODE, phrase=phrase))
    assert f"It also means: {STATED}." in question


def test_a_search_named_only_by_the_items_title_is_still_said() -> None:
    action = dataclasses.replace(sonarr.SEARCH_EPISODE, phrase=lambda _: "Take")
    plan = Plan(
        target=Target("episode:1:tvdb:2", "Search your indexers "),
        changes=(),
        facts={},
    )
    question = build_prompt(instance=None, action=action, plan=plan, mask=lambda text: text)
    assert f"It also means: {STATED}." in question


def test_the_other_effects_of_a_search_are_still_said() -> None:
    action = dataclasses.replace(
        sonarr.SEARCH_EPISODE,
        effects=frozenset({Effect.SEARCH, Effect.NOTIFY}),
        audience=Audience.REQUESTER,
    )
    assert "It also means: people are told." in question_of(action)


# --- the wait on each item ------------------------------------------------------------------------


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize("order", ["list, then one", "one, then list", "list, then turned round"])
async def test_each_item_of_a_list_waits_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, order: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    ((key, both),) = TWO[tool].items()
    first, second = {
        "list, then one": (both, both[1:]),
        "one, then list": (both[1:], both),
        "list, then turned round": (both, both[::-1]),
    }[order]
    async with served(rig) as (client, person, _):
        sent = await client.call_tool(tool, {key: first})
        assert not sent.is_error, said(sent)
        again = await client.call_tool(tool, {key: second})
    assert again.is_error
    assert "Refused by a limit" in said(again)
    assert len(apps[KIND[tool]].posted()) == 1
    assert len(person.asked) == (1 if len(first) > 1 else 0)


async def test_over_the_hourly_number_asks_nobody_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model", limits={"indexer": {"per_hour": 1}})
    async with served(rig) as (client, person, _):
        assert not (await client.call_tool(MOVIES, ONE[MOVIES])).is_error
        for arguments in ({"movies": [child("radarr", 8)]}, TWO[MOVIES]):
            over = await client.call_tool(MOVIES, arguments)
            assert "Refused by a limit" in said(over)
    assert (person.asked, len(apps["radarr"].posted())) == ([], 1)


async def test_without_an_hourly_number_one_item_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = {"indexer": {"per_hour": "off"}}
    rig, apps = build(tmp_path, monkeypatch, owner="model", limits=limits)
    _, _, person = await call(rig, MOVIES, ONE[MOVIES], no())
    assert (len(person.asked), apps["radarr"].writes) == (1, [])


async def test_what_changed_before_the_send_is_not_searched_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps["radarr"]
    reads = 0

    async def gains_a_file(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        reads += 1
        return httpx.Response(200, json={**app.items[7], "hasFile": reads > 1})

    app.faults[("GET", "/movie/7")] = gains_a_file
    text, result, _ = await call(rig, MOVIES, ONE[MOVIES])
    assert result.is_error, text
    assert (reads, app.writes) == (2, [])


# --- who may --------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", SEARCHES)
async def test_a_token_below_the_level_neither_sees_nor_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    set_token_tier(rig.data_dir, "local", Tier.LOCAL)
    async with served(rig) as (client, _, _):
        names = {one.name for one in (await client.list_tools()).tools}
        result = await client.call_tool(tool, ONE[tool])
    assert result.is_error
    assert "is offered" in said(result)
    assert not names & set(SEARCHES)
    assert apps[KIND[tool]].log == []


# --- how it ends ----------------------------------------------------------------------------------

FINISHED: Final = {
    EPISODES: "Episode search completed. {n} reports downloaded.",
    MOVIES: "Completed search for {m} movies. {n} reports downloaded.",
    ALBUMS: "Album search completed. {n} reports downloaded.",
}
KEPT: Final = "If the same search was already waiting, {app} kept that one."


def answered(result: Any) -> str:
    return json.dumps(result.structured_content) + said(result)


def written(rig: ArrRig) -> str:
    return json.dumps(rig.rows(), default=str)


def clean(rig: ArrRig, result: Any, caplog: pytest.LogCaptureFixture) -> None:
    """No text of the app's command reaches an answer, a row of the journal or the log."""
    assert APPTEXT not in answered(result)
    assert APPTEXT not in written(rig)
    assert APPTEXT not in caplog.text


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize("count", [0, 1, 3])
async def test_a_finished_search_of_one_says_the_number_the_app_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tool: str,
    count: int,
) -> None:
    caplog.set_level(logging.DEBUG)
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    app.outcome = {"status": "completed", "message": FINISHED[tool].format(n=count, m=1)}
    text, result, _ = await call(rig, tool, ONE[tool])
    name = KIND[tool].capitalize()
    releases = "release" if count == 1 else "releases"
    said_so = (
        f"{name} finished the search and says it sent {count} {releases} to its download client."
    )
    assert said_so in text
    assert ("That does not show why." in text) is (count == 0)
    assert text.startswith(f"Search requested: {name} took it.")
    assert KEPT.format(app=name) in text
    assert result.structured_content["status"] == "applied"
    assert result.structured_content["message"].startswith(f"Search requested: {name} took it.")
    for claim in (
        "searched",
        "Searched",
        "found nothing",
        "downloaded",
        "Read back",
        "The change was made",
    ):
        assert claim not in answered(result)
    assert "can download what it picks" not in text
    end = rig.rows()[-1]
    assert (end["outcome"], said_so in str(end["detail"])) == ("applied", True)
    clean(rig, result, caplog)


@pytest.mark.parametrize(
    ("tool", "message", "told"),
    [
        (MOVIES, "Movie search completed. 2 reports downloaded.", "says it sent 2 releases"),
        (EPISODES, "Episode search completed. 2 reports downloaded. " + APPTEXT, "could not read"),
        (EPISODES, APPTEXT + " Episode search completed. 2 reports downloaded.", "could not read"),
        (ALBUMS, "Episode search completed. 2 reports downloaded.", "could not read"),
        (ALBUMS, None, "could not read"),
        (MOVIES, 7, "could not read"),
    ],
    ids=["radarr 5.2", "more after", "more before", "another app's", "none", "a number"],
)
async def test_only_the_apps_whole_message_gives_a_number(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tool: str,
    message: object,
    told: str,
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    apps[KIND[tool]].outcome = {"status": "completed", "message": message}
    text, result, _ = await call(rig, tool, ONE[tool])
    assert told in text
    clean(rig, result, caplog)


@pytest.mark.parametrize("tool", SEARCHES)
async def test_a_number_for_several_is_told_only_where_it_covers_them_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    apps[KIND[tool]].outcome = {"status": "completed", "message": FINISHED[tool].format(n=5, m=2)}
    text, result, _ = await call(rig, tool, TWO[tool])
    assert not result.is_error, text
    if tool == MOVIES:
        assert "says it sent 5 releases" in text
    else:
        assert "took the search for 2 " in text
        assert "cannot tell how many releases it sent" in text
        assert "sent 5" not in text


@pytest.mark.parametrize(
    "message",
    [
        "Completed search for 1 movies. 5 reports downloaded.",
        "Movie search completed. 5 reports downloaded.",
    ],
    ids=["another total", "no total"],
)
async def test_radarrs_number_for_another_total_is_not_told_of_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    apps["radarr"].outcome = {"status": "completed", "message": message}
    text, _, _ = await call(rig, MOVIES, TWO[MOVIES])
    assert "sent 5" not in text


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize("status", ["queued", "started"])
async def test_a_search_still_running_is_said_to_be(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, status: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    app.outcome = {"status": status, "message": FINISHED[tool].format(n=1, m=1)}
    text, result, _ = await call(rig, tool, ONE[tool])
    assert f"{KIND[tool].capitalize()} had not finished the search." in text
    assert "sent 1" not in text
    assert result.structured_content["status"] == "applied"
    # Read as often as there are waits, and no more.
    assert app.log.count(("GET", "/command/40")) == 3


async def test_a_command_is_read_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps["radarr"]
    app.outcomes = [{"status": "queued"}]
    app.outcome = {"status": "completed", "message": FINISHED[MOVIES].format(n=1, m=1)}
    text, _, _ = await call(rig, MOVIES, ONE[MOVIES])
    assert "sent 1 release " in text
    assert app.log.count(("GET", "/command/40")) == 2


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize("status", ["failed", "aborted", "cancelled", "orphaned"])
async def test_a_search_the_app_did_not_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tool: str,
    status: str,
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    app.outcome = {"status": status, "message": APPTEXT}
    text, result, _ = await call(rig, tool, ONE[tool])
    assert result.is_error
    assert "took the search, and says it did not finish." in text
    assert "reading it back" not in text
    end = rig.rows()[-1]
    assert (end["outcome"], end["detail"]) == ("drift", "the app says the search did not finish")
    assert len(app.posted()) == 1
    clean(rig, result, caplog)


BROKEN: Final = {
    "the read fails": (500, {"message": APPTEXT}),
    "not an object": (200, [APPTEXT]),
    "a status that is none": (200, {"status": APPTEXT}),
    "no status": (200, {"message": APPTEXT}),
}


@pytest.mark.parametrize(("status", "body"), BROKEN.values(), ids=BROKEN.keys())
async def test_a_command_that_cannot_be_read_is_not_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: object,
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")

    async def broken(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    apps["sonarr"].faults[("GET", "/command/40")] = broken
    text, result, _ = await call(rig, EPISODES, ONE[EPISODES])
    assert "Sonarr accepted it, but MCParr could not read how it went." in text
    assert result.structured_content["status"] == "applied_unverified"
    assert len(apps["sonarr"].posted()) == 1
    clean(rig, result, caplog)


@pytest.mark.parametrize("value", ["2019-05-01T00:00:00", "2019-05-01"])
def test_a_release_date_without_a_time_zone_is_no_date(value: str) -> None:
    assert arr_search.released(value) is None


def test_true_is_not_the_id_1_in_the_answer_of_a_command() -> None:
    body = {"id": 40, "name": "EpisodeSearch", "body": {"episodeIds": [True]}}
    with pytest.raises(ValueError, match="not the command"):
        arr_search._command_id(sonarr.SEARCHED, json.dumps(body).encode(), (1,))


def assert_unclear(rig: ArrRig, text: str, result: Any) -> None:
    assert result.is_error, text
    assert rig.rows()[-1]["outcome"] == "unknown"
    # Nothing was read again, and the journal does not say that it was.
    assert rig.rows()[-1]["detail"] == "the app's answer did not show what happened"
    assert (
        "Sonarr answered, but not as expected (HTTP 201), so MCParr cannot tell whether it "
        "started the search. MCParr sent it once and does not retry. Look in Sonarr." in text
    )
    assert "accepted it" not in text


@pytest.mark.parametrize("body", [b"<html>made up</html>", b"[]", b""], ids=repr)
async def test_an_answer_to_a_search_that_cannot_be_read_ends_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps["sonarr"]

    async def other(_: httpx.Request) -> httpx.Response:
        return httpx.Response(201, content=body)

    app.faults[("POST", "/command")] = other
    text, result, _ = await call(rig, EPISODES, ONE[EPISODES])
    assert_unclear(rig, text, result)
    assert [path for _, path, _ in app.sent] == ["/command"]


@pytest.mark.parametrize(
    "changed",
    [
        {"id": 0},
        {"id": "40"},
        {"name": "MissingEpisodeSearch"},
        {"body": {"episodeIds": [101, 102]}},
        {"body": {}},
        {"id": True},
        {"body": {"episodeIds": [True]}},
    ],
    ids=str,
)
async def test_an_answer_that_is_not_of_this_search_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps["sonarr"]
    found = {"id": 40, "name": "EpisodeSearch", "body": {"episodeIds": [101]}, **changed}

    async def other(_: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json=found)

    app.faults[("POST", "/command")] = other
    text, result, _ = await call(rig, EPISODES, ONE[EPISODES])
    assert_unclear(rig, text, result)
    assert not any(path.startswith("/command/") for _, path in app.log)


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize("how", ["cut", "500", "503"])
async def test_a_lost_answer_is_unknown_and_never_sent_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tool: str,
    how: str,
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    app.faults[("POST", "/command")] = (
        app.stored_then_cut() if how == "cut" else app.stored_then(int(how))
    )
    text, result, _ = await call(rig, tool, ONE[tool])
    name = KIND[tool].capitalize()
    assert result.is_error
    assert f"{tool}: MCParr cannot tell whether {name} started the search" in text
    assert "does not retry" in text
    assert rig.rows()[-1]["outcome"] == "unknown"
    assert len(app.posted()) == 1
    assert not any(path.startswith("/command/") for _, path in app.log)
    clean(rig, result, caplog)


async def test_a_refusal_of_the_app_is_said_without_its_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")

    async def refuses(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": APPTEXT})

    apps["lidarr"].faults[("POST", "/command")] = refuses
    text, result, _ = await call(rig, ALBUMS, ONE[ALBUMS])
    assert "Lidarr refused the search (HTTP 400)." in text
    assert "You already had" not in text
    clean(rig, result, caplog)


async def test_a_question_still_open_when_another_call_asks_for_the_same_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    person = Hanging(content={"decision": "Do not run"})
    async with served(rig, person) as (client, _, _), anyio.create_task_group() as group:

        async def first() -> None:
            await client.call_tool(MOVIES, TWO[MOVIES])

        group.start_soon(first)
        await person.arrived.wait()
        other = await client.call_tool(MOVIES, ONE[MOVIES])
        person.answer()
    assert other.is_error
    assert apps["radarr"].writes == []


# --- the words ------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", SEARCHES)
async def test_the_description_says_who_confirms_and_promises_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    for number, owner in enumerate((None, "model")):
        rig, _ = build(tmp_path / str(number), monkeypatch, owner=owner)
        async with served(rig) as (client, _, _):
            (found,) = [t for t in (await client.list_tools()).tools if t.name == tool]
        text = str(found.description)
        assert "25 at most" in text
        assert ("lets this run without asking" in text) is (owner == "model")
        assert ("A person confirms this change" in text) is (owner is None)
        assert "there is no" in text.casefold()
        token = found.input_schema["properties"]["confirm_token"]["description"]
        assert "no code" in token
        assert found.annotations is not None
        assert found.annotations.open_world_hint is True


# --- at build and at send -------------------------------------------------------------------------

RULES: Final = (
    (sonarr.SEARCH, "episodeIds"),
    (radarr.SEARCH, "movieIds"),
    (lidarr.SEARCH, "albumIds"),
)


@pytest.mark.parametrize(
    "command",
    [
        "MissingEpisodeSearch",
        "CutoffUnmetEpisodeSearch",
        "MissingMoviesSearch",
        "CutoffUnmetMoviesSearch",
        "MissingAlbumSearch",
        "CutoffUnmetAlbumSearch",
    ],
)
def test_no_rule_can_be_built_for_a_library_search(command: str) -> None:
    with pytest.raises(ValueError, match="never sent"):
        dataclasses.replace(sonarr.SEARCH, fixed_body={"name": command})


@pytest.mark.parametrize(("rule", "key"), RULES, ids=["sonarr", "radarr", "lidarr"])
def test_the_rule_sends_its_own_command_with_1_to_25_ids_and_nothing_else(
    rule: WriteRule, key: str
) -> None:
    name = rule.fixed_body["name"]
    rules = WriteList(rule.name.split("_")[0], (rule,))

    def send(body: dict[str, Any]) -> Any:
        return json.loads(
            build_write_request(rules, rule.name, "http://192.0.2.10:8989", body=body).content
        )

    assert send({key: [1, 2]}) == {"name": name, key: [1, 2]}
    bodies: tuple[dict[str, Any], ...] = (
        {},
        {key: []},
        {key: list(range(1, 27))},
        {key: [1, 1]},
        {key: [0]},
        {key: [1], "seriesId": 7},
        {key: [1], "seasonNumber": 1},
        {key: [1], "name": "SeasonSearch"},
        {key: [1], "name": "MissingEpisodeSearch"},
        {"name": name},
    )
    for body in bodies:
        with pytest.raises(RequestNotAllowed):
            send(body)


@pytest.mark.parametrize("module", [sonarr, radarr, lidarr], ids=["sonarr", "radarr", "lidarr"])
def test_a_plan_with_no_clear_items_has_no_request(module: Any) -> None:
    def plan(send: object, parts: tuple[str, ...]) -> Plan:
        facts = {} if send is None else {"send": send}
        return Plan(target=Target("t", "t"), changes=(), facts=facts, parts=parts)

    assert module.expected_search(plan((1, 2), ("a", "b"))).body is not None
    for send, parts in (
        (None, ("a",)),
        ((), ()),
        ((0,), ("a",)),
        ((True,), ("a",)),
        (("1",), ("a",)),
        ((1, 1), ("a", "b")),
        (tuple(range(1, 27)), tuple("abcdefghijklmnopqrstuvwxyz")),
        ((1, 2), ("a",)),
    ):
        with pytest.raises(ValueError, match="no items"):
            module.expected_search(plan(send, parts))


async def test_the_guard_reads_the_fields_of_each_object() -> None:
    arguments = lidarr.SearchAlbumsInput.model_validate(ONE[ALBUMS])
    await check_arguments(arguments, held=HeldSecrets(()), authorization=AUTH)
    with pytest.raises(GuardRefused, match="albums"):
        await check_arguments(arguments, held=HeldSecrets((ARTIST_MBID,)), authorization=AUTH)


class _Free(ToolInput):
    label: Annotated[str, Field(max_length=10)]


class _Open(ToolInput):
    item_id: int


class _Optional(ToolInput):
    item_id: Annotated[int, Field(ge=1, le=9)] = 1


class _Nested(ToolInput):
    ids: Annotated[list[Annotated[int, Field(ge=1, le=9)]], Field(min_length=1, max_length=2)]


class _Flag(ToolInput):
    item_id: Annotated[int, Field(ge=1, le=9)]
    delete_files: bool


@pytest.mark.parametrize(
    "item", [_Free, _Open, _Optional, _Nested, _Flag], ids=lambda one: one.__name__
)
def test_a_lists_object_holds_required_ids_alone(item: type[ToolInput]) -> None:
    class Input(ToolInput):
        instance: arr_editor.Instance = None
        episodes: Annotated[list[item], Field(min_length=1, max_length=25)]  # type: ignore[valid-type]
        dry_run: arr_editor.DryRun = False
        confirm_token: arr_editor.ConfirmToken = None

    spec = dataclasses.replace(sonarr.SEARCH_EPISODE, input_model=Input)
    with pytest.raises(RegistryError):
        ActionRegistry.build(
            [spec], {"sonarr": frozenset(sonarr.SEARCH_EPISODE.plan_reads)}, read_tools=()
        )


def test_the_client_name_is_the_rigs() -> None:
    assert CLIENT_NAME == "scripted"


# --- a call of several that is refused holds its items --------------------------------------------

TOGETHER: Final = "because it was asked for together with others."


def alone(tool: str, which: int = 0) -> dict[str, Any]:
    """A call for one of the two items of ``TWO[tool]``."""
    (name, items) = next((k, v) for k, v in TWO[tool].items() if isinstance(v, list))
    return {name: [items[which]]}


async def refused_then_alone(
    rig: ArrRig, tool: str, app: SearchArr, person: Person | None = None, *, can_ask: bool = True
) -> str:
    """The two of ``TWO[tool]``, which is refused, and each of them by itself after it: what the
    first call was told."""
    async with served(rig, person, can_ask=can_ask) as (client, _, _):
        first = await client.call_tool(tool, dict(TWO[tool]))
        assert first.is_error, said(first)
        for which in (0, 1):
            second = await client.call_tool(tool, alone(tool, which))
            assert second.is_error, said(second)
            assert TOGETHER in said(second), said(second)
    assert app.posted() == []
    return said(first)


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize(
    "limits",
    [{"bulk_max": 1}, {"prompt_per_hour": 0}],
    ids=["too many items", "no question left"],
)
async def test_several_refused_by_a_limit_do_not_go_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, limits: dict[str, Any]
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model", limits=limits)
    told = await refused_then_alone(rig, tool, apps[KIND[tool]])
    assert told.endswith(ONE_AT_A_TIME)


@pytest.mark.parametrize("tool", SEARCHES)
async def test_several_whose_question_is_too_long_do_not_go_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    def too_long(**_: Any) -> str:
        raise PromptTooLong("Too long to ask about. Nothing was sent.")

    monkeypatch.setattr("mcparr.writes.person.build_prompt", too_long)
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    told = await refused_then_alone(rig, tool, apps[KIND[tool]])
    assert told.endswith(ONE_AT_A_TIME)


async def test_several_beside_a_question_that_waits_do_not_go_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps["sonarr"]
    waiting = Hanging()
    other = {"episodes": [child("sonarr", 102), child("sonarr", 111, 8)]}
    async with (
        serving(rig) as s,  # type: ignore[arg-type]
        s.client(waiting) as client,
        anyio.create_task_group() as group,
    ):

        async def first() -> None:
            await client.call_tool(EPISODES, dict(TWO[EPISODES]))

        group.start_soon(first)
        await waiting.arrived.wait()
        async with s.client(Person()) as second:
            beside = await second.call_tool(EPISODES, other)
            assert beside.is_error, said(beside)
            assert said(beside).endswith(ONE_AT_A_TIME)
            for item in other["episodes"]:
                one = await second.call_tool(EPISODES, {"episodes": [item]})
                assert TOGETHER in said(one), said(one)
        assert app.posted() == []
        waiting.answer()


def queued_second(app: SearchArr, tool: str) -> None:
    row = {EPISODES: "episodeId", MOVIES: "movieId", ALBUMS: "albumId"}[tool]
    app.waiting = [{row: {EPISODES: 112, MOVIES: 8, ALBUMS: 112}[tool]}]
    app.unseen = 3


def wrong_second(app: SearchArr, tool: str) -> dict[str, Any]:
    """The two of ``TWO[tool]``, the second with an id that is not its parent's or its own."""
    arguments = copy.deepcopy(TWO[tool])
    second = arguments[KEY[tool]][1]
    second[{EPISODES: "tvdb_id", MOVIES: "tmdb_id", ALBUMS: "artist_id"}[tool]] += 1
    return arguments


async def then_the_other_runs(
    rig: ArrRig, tool: str, app: SearchArr, arguments: dict[str, Any]
) -> str:
    """``arguments`` of two, refused for its second, and then its first by itself, which runs
    at once: what the first call was told."""
    async with served(rig) as (client, person, _):
        first = await client.call_tool(tool, dict(arguments))
        assert first.is_error, said(first)
        assert ONE_AT_A_TIME not in said(first)
        second = await client.call_tool(tool, alone(tool, 0))
        assert not second.is_error, said(second)
        assert person.asked == []
    assert app.posted() == [BODY[tool]]
    return said(first)


@pytest.mark.parametrize("tool", SEARCHES)
async def test_one_item_in_the_queue_does_not_hold_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    queued_second(app, tool)
    assert "already in" in await then_the_other_runs(rig, tool, app, TWO[tool])


@pytest.mark.parametrize("tool", SEARCHES)
async def test_one_wrong_id_does_not_hold_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    await then_the_other_runs(rig, tool, app, wrong_second(app, tool))


async def test_a_special_does_not_hold_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps["sonarr"]
    next(e for e in app.lists[8] if e["id"] == 112)["seasonNumber"] = 0
    told = await then_the_other_runs(rig, EPISODES, app, TWO[EPISODES])
    assert "special" in told


async def test_two_that_would_read_alike_do_not_hold_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    apps["radarr"].items[7]["title"] = "203.0.113.5 the made-up film"
    apps["radarr"].items[8]["title"] = "203.0.113.6 the made-up film"
    told = await then_the_other_runs(rig, MOVIES, apps["radarr"], TWO[MOVIES])
    assert "cannot be shown to a person clearly" in told


@pytest.mark.parametrize("tool", SEARCHES)
async def test_several_that_the_app_cannot_be_read_for_do_not_go_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]

    async def down(_: SearchArr, request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    async with served(rig) as (client, _, _):
        with monkeypatch.context() as patched:
            patched.setattr(type(app), "__call__", down)
            first = await client.call_tool(tool, dict(TWO[tool]))
        assert first.is_error, said(first)
        assert said(first).endswith(ONE_AT_A_TIME)
        second = await client.call_tool(tool, alone(tool))
        assert TOGETHER in said(second), said(second)
    assert app.posted() == []


@pytest.mark.parametrize("tool", SEARCHES)
async def test_several_from_a_client_that_cannot_be_asked_do_not_go_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    await refused_then_alone(rig, tool, apps[KIND[tool]], can_ask=False)


@pytest.mark.parametrize("tool", SEARCHES)
async def test_an_item_refusal_leaves_an_earlier_hold_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    async with served(rig) as (client, _, s):
        with monkeypatch.context() as patched:
            patched.setattr(s.harness.limits, "preview", lambda _: Refusal(Limit.PREVIEWS, 60.0))
            await client.call_tool(tool, dict(TWO[tool]))
        queued_second(app, tool)
        await client.call_tool(tool, dict(TWO[tool]))
        one = await client.call_tool(tool, alone(tool))
        assert TOGETHER in said(one), said(one)
    assert app.posted() == []


@pytest.mark.parametrize("tool", SEARCHES)
async def test_a_call_over_the_preview_budget_holds_its_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    async with served(rig) as (client, _, s):
        real = s.harness.limits.preview
        monkeypatch.setattr(s.harness.limits, "preview", lambda _: Refusal(Limit.PREVIEWS, 60.0))
        first = await client.call_tool(tool, dict(TWO[tool]))
        assert said(first).endswith(ONE_AT_A_TIME)
        monkeypatch.setattr(s.harness.limits, "preview", real)
        second = await client.call_tool(tool, alone(tool))
        assert TOGETHER in said(second), said(second)
    assert apps[KIND[tool]].posted() == []


@pytest.mark.parametrize("tool", SEARCHES)
async def test_what_is_held_costs_no_dry_run_no_question_and_no_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    def too_long(**_: Any) -> str:
        raise PromptTooLong("Too long to ask about. Nothing was sent.")

    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    async with served(rig) as (client, person, _):
        with monkeypatch.context() as patched:
            patched.setattr("mcparr.writes.person.build_prompt", too_long)
            assert (await client.call_tool(tool, dict(TWO[tool]))).is_error
        for arguments in (alone(tool), TWO[tool]):
            dry = await client.call_tool(tool, {**arguments, "dry_run": True})
            assert not dry.is_error, said(dry)
        assert app.posted() == []
        # The same two, asked about as ever, and sent on the yes.
        again = await client.call_tool(tool, dict(TWO[tool]))
        assert not again.is_error, said(again)
        assert ONE_AT_A_TIME not in said(again)
        assert len(person.asked) == 1
    assert len(app.posted()) == 1


@pytest.mark.parametrize("tool", SEARCHES)
async def test_a_dry_run_of_several_holds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model", limits={"bulk_max": 2})
    async with served(rig) as (client, _, _):
        await client.call_tool(tool, {**TWO[tool], "dry_run": True})
        one = await client.call_tool(tool, alone(tool))
        assert not one.is_error, said(one)
    assert apps[KIND[tool]].posted() == [BODY[tool]]


@pytest.mark.parametrize("tool", SEARCHES)
async def test_where_a_person_confirms_nothing_is_held_and_nothing_is_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, limits={"bulk_max": 1})
    async with served(rig) as (client, person, _):
        first = await client.call_tool(tool, dict(TWO[tool]))
        assert ONE_AT_A_TIME not in said(first)
        one = await client.call_tool(tool, alone(tool))
        assert not one.is_error, said(one)
        assert len(person.asked) == 1
    assert apps[KIND[tool]].posted() == [BODY[tool]]


@pytest.mark.parametrize("tool", SEARCHES)
async def test_one_item_refused_holds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    async with served(rig) as (client, _, s):
        real = s.harness.limits.preview
        monkeypatch.setattr(s.harness.limits, "preview", lambda _: Refusal(Limit.PREVIEWS, 60.0))
        first = await client.call_tool(tool, alone(tool))
        assert ONE_AT_A_TIME not in said(first)
        monkeypatch.setattr(s.harness.limits, "preview", real)
        assert not (await client.call_tool(tool, alone(tool))).is_error
    assert apps[KIND[tool]].posted() == [BODY[tool]]


def choose_no_one(rig: ArrRig) -> None:
    """The owner chooses "No one" for the searches, and the server reloads."""
    path = rig.data_dir / "config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config["writes"]["confirmers"] = {name: "model" for name in SEARCHES}
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    rig.service.use(rig.load())
    assert rig.service.change_log is not None
    assert rig.service.change_log.record(rig.service.runtime.writes)


@pytest.mark.parametrize("tool", SEARCHES)
async def test_a_question_voided_by_choosing_no_one_does_not_stand_in_the_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    async with serving(rig) as s, s.client(Person(), mode="auto") as client:  # type: ignore[arg-type]
        parked = await client.session.call_tool(tool, dict(ONE[tool]), allow_input_required=True)
        assert isinstance(parked, InputRequiredResult)
        choose_no_one(rig)
        result = await client.call_tool(tool, dict(ONE[tool]))
        assert not result.is_error, said(result)
    assert [row["event"] for row in rig.rows()] == ["asked", "refused", "sending", "settled"]
    assert apps[KIND[tool]].posted() == [BODY[tool]]


async def test_a_question_the_limits_registered_and_then_refused_is_not_left_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    async with served(rig) as (client, person, s):
        real = s.harness.limits.prompt

        def refused_after(subject: Any) -> Refusal:
            assert real(subject) is None
            assert s.harness.limits._questions
            return Refusal(Limit.UNREADABLE)

        monkeypatch.setattr(s.harness.limits, "prompt", refused_after)
        result = await client.call_tool(EPISODES, dict(ONE[EPISODES]))
        assert result.is_error, said(result)
        assert s.harness.limits._questions == {}
    assert (person.asked, apps["sonarr"].posted()) == ([], [])


@pytest.mark.parametrize("tool", SEARCHES)
async def test_several_refused_while_one_of_them_is_on_its_way_stop_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    async with served(rig) as (client, _, s):
        real = s.harness.limits.check

        def beside(subject: Any) -> Any:
            # What a call of several holds, between this one's preview and its send.
            s.harness.limits.together(subject)
            return real(subject)

        monkeypatch.setattr(s.harness.limits, "check", beside)
        result = await client.call_tool(tool, alone(tool))
        assert TOGETHER in said(result), said(result)
    assert apps[KIND[tool]].posted() == []


async def test_a_voided_question_that_cannot_be_ended_is_not_said_to_be_answerable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    waiting = Hanging()
    async with (
        serving(rig) as s,  # type: ignore[arg-type]
        s.client(waiting) as client,
        anyio.create_task_group() as group,
    ):

        async def first() -> None:
            await client.call_tool(EPISODES, dict(ONE[EPISODES]))

        group.start_soon(first)
        await waiting.arrived.wait()
        # The question is in the call that asked it, so nothing can end it before its answer.
        choose_no_one(rig)
        async with s.client(Person()) as other:
            beside = await other.call_tool(EPISODES, dict(ONE[EPISODES]))
        assert beside.is_error
        assert "if the settings changed since, its answer sends nothing" in said(beside)
        waiting.answer()
    assert apps["sonarr"].posted() == []


# --- what a refused call of several holds ---------------------------------------------------------


def second_item(app: SearchArr, tool: str) -> dict[str, Any]:
    """The episode, movie or album that ``TWO[tool]`` names second."""
    if tool == MOVIES:
        return app.items[8]
    return next(one for one in app.lists[8] if one["id"] == 112)


@pytest.mark.parametrize("tool", SEARCHES)
async def test_one_item_that_the_app_does_not_have_does_not_hold_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    del app.items[8]
    text = await then_the_other_runs(rig, tool, app, dict(TWO[tool]))
    assert "has no " in text, text


@pytest.mark.parametrize("tool", [EPISODES, ALBUMS])
async def test_one_item_of_another_parent_does_not_hold_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    arguments = copy.deepcopy(TWO[tool])
    arguments[KEY[tool]][1][{EPISODES: "episode_id", ALBUMS: "album_id"}[tool]] = 999
    text = await then_the_other_runs(rig, tool, app, arguments)
    assert ("of this series" if tool == EPISODES else "of the artist") in text or (
        "of the series" in text
    ), text


def bad_answer(app: SearchArr, what: str) -> None:
    async def html(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>made up</html>")

    async def loading(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "Loading"})

    async def bare(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": 7})

    async def nameless(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**app.status, "appName": None})

    item = ("GET", f"/{app.noun}/7")
    fault = {
        "status is HTML": (("GET", "/system/status"), html),
        "status has no appName": (("GET", "/system/status"), nameless),
        "item is bare": (item, bare),
        "item is loading": (item, loading),
    }[what]
    app.faults[fault[0]] = fault[1]


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize(
    "what", ["status is HTML", "status has no appName", "item is bare", "item is loading"]
)
async def test_several_over_an_answer_that_is_not_expected_do_not_go_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, what: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps[KIND[tool]]
    async with served(rig) as (client, _, _):
        bad_answer(app, what)
        first = await client.call_tool(tool, dict(TWO[tool]))
        assert first.is_error, said(first)
        assert said(first).endswith(ONE_AT_A_TIME), said(first)
        app.faults.clear()
        second = await client.call_tool(tool, alone(tool))
        assert second.is_error, said(second)
        assert TOGETHER in said(second), said(second)
    assert app.posted() == []


def gate_refuses(s: Any, patched: pytest.MonkeyPatch, how: str) -> None:
    previews = s.harness.previews
    if how == "journal locked":
        refusal = SimpleNamespace(code=Code.UNWRITABLE)
        patched.setattr(previews._journal, "locked", lambda **_: refusal)
    else:
        patched.setattr(type(previews._service.runtime), "credentials_for", lambda *_: None)


@pytest.mark.parametrize("tool", SEARCHES)
@pytest.mark.parametrize("how", ["journal locked", "no credentials"])
async def test_several_refused_at_the_gate_do_not_go_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, how: str
) -> None:
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    async with served(rig) as (client, _, s):
        with monkeypatch.context() as patched:
            gate_refuses(s, patched, how)
            first = await client.call_tool(tool, dict(TWO[tool]))
        assert first.is_error, said(first)
        assert said(first).endswith(ONE_AT_A_TIME), said(first)
        second = await client.call_tool(tool, alone(tool))
        assert second.is_error, said(second)
        assert TOGETHER in said(second), said(second)
    assert apps[KIND[tool]].posted() == []


async def test_more_holds_than_are_kept_hold_everything_of_that_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(limits_module, "HELD_MOST", 3)
    rig, apps = build(tmp_path, monkeypatch, owner="model")
    app = apps["sonarr"]
    async with served(rig) as (client, _, s):
        with monkeypatch.context() as patched:
            patched.setattr(s.harness.limits, "preview", lambda _: Refusal(Limit.PREVIEWS, 60.0))
            for first in (101, 111):
                items = [child("sonarr", first, 7 if first == 101 else 8)]
                items.append(child("sonarr", first + 1, 7 if first == 101 else 8))
                await client.call_tool(EPISODES, {"episodes": items})
        assert len(s.harness.limits._held) == 3
        # One that no call before named: past the cap, it waits too.
        other = await client.call_tool(EPISODES, {"episodes": [child("sonarr", 103)]})
        assert other.is_error, said(other)
        assert TOGETHER in said(other), said(other)
        # Once the wait is over, both are forgotten.
        later = s.harness.limits._monotonic() + 3600
        monkeypatch.setattr(s.harness.limits, "_monotonic", lambda: later)
        freed = await client.call_tool(EPISODES, {"episodes": [child("sonarr", 103)]})
        assert not freed.is_error, said(freed)
    assert app.posted() == [{"name": "EpisodeSearch", "episodeIds": [103]}]


@pytest.mark.parametrize(
    ("release", "said_of_it"),
    [
        ({"inCinemas": PAST}, "Radarr has no digital or disc release date for it, "),
        ({"digitalRelease": FUTURE}, "It is not out on digital or disc yet, "),
        ({"physicalRelease": FUTURE}, "It is not out on digital or disc yet, "),
        ({"digitalRelease": FUTURE, "physicalRelease": PAST}, None),
        ({"digitalRelease": PAST, "physicalRelease": FUTURE}, None),
    ],
    ids=["cinema only", "digital to come", "disc to come", "disc out", "digital out"],
)
async def test_a_movie_is_out_by_its_home_dates_and_not_by_what_radarr_would_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release: dict[str, str],
    said_of_it: str | None,
) -> None:
    rig, apps = build(tmp_path, monkeypatch)
    movie = apps["radarr"].items[7]
    del movie["digitalRelease"]
    movie.update(release)
    # True all along, as with a minimum availability of Announced.
    assert movie["isAvailable"] is True
    _, _, person = await call(rig, MOVIES, ONE[MOVIES], no())
    question = person.asked[0]
    if said_of_it is None:
        assert "a fake or early release" not in question
    else:
        assert f"{said_of_it}so a fake or early release could be picked." in question
