"""``jellyfin_library`` and ``emby_library`` (#536): the list of a media server's library, with the
play mark of every user, and "played by nobody" only where every user was read (#520).

A made-up server answers ``/Items`` as the real ones do for what the request names: by ``ids``, by
type and parent, in the order asked for (by date added or by name), from ``startIndex`` for
``limit``, for a user as that user sees it (``isPlayed`` filters by that user's marks, and the
user's list leaves out what the user may not see, while a read by ``ids`` gives the real mark).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import call, tool
from pydantic import ValidationError
from test_kind_emby import INFO as EMBY_INFO
from test_kind_emby import PUBLIC as EMBY_PUBLIC
from test_kind_jellyfin import INFO as JF_INFO
from test_kind_jellyfin import PUBLIC as JF_PUBLIC

from mcparr.kinds import common
from mcparr.kinds import mediabrowser as mb
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

USERS = [f"{n:02x}" * 16 for n in range(0xA1, 0xA1 + 3)]  # three users, ids of 32 hex digits


@dataclass
class Server:
    """A Jellyfin (``emby`` False) or an Emby, made up from movies and what each user played."""

    emby: bool
    movies: list[dict[str, Any]]
    played: dict[str, set[str]] = field(default_factory=dict)
    hidden: dict[str, set[str]] = field(default_factory=dict)  # what a user may not see
    partway: dict[str, set[str]] = field(default_factory=dict)  # a saved position, no mark
    stale: dict[str, set[str]] = field(default_factory=dict)  # in a user's played list, no mark
    refuse: dict[str, int] = field(default_factory=dict)  # a user's read answers this status
    users: list[str] = field(default_factory=lambda: list(USERS))
    folders: dict[str, str] = field(default_factory=dict)  # a library's id and its name
    sent: list[httpx.Request] = field(default_factory=list)

    @property
    def kind(self) -> Any:
        return EMBY if self.emby else JELLYFIN

    @property
    def tool(self) -> str:
        return "emby_library" if self.emby else "jellyfin_library"

    def answers(self) -> dict[str, Any]:
        prefix = "/emby" if self.emby else ""
        found: dict[str, Any] = {
            f"{prefix}/System/Info/Public": EMBY_PUBLIC if self.emby else JF_PUBLIC,
            f"{prefix}/System/Info": EMBY_INFO if self.emby else JF_INFO,
            f"{prefix}/Items": self.items,
        }
        roster = [{"Name": f"User {n}", "Id": u} for n, u in enumerate(self.users)]
        shown = [
            {"Name": name, "CollectionType": "movies", "ItemId": ident}
            for ident, name in self.folders.items()
        ]
        if self.emby:
            found["/emby/Library/VirtualFolders/Query"] = {
                "Items": shown,
                "TotalRecordCount": len(shown),
            }
        else:
            found["/Library/VirtualFolders"] = shown
        if self.emby:
            found["/emby/Users/Query"] = {"Items": roster, "TotalRecordCount": len(roster)}
            for user in self.users:
                found[f"/emby/Users/{user}/Items"] = self.items
        else:
            found["/Users"] = roster
        return found

    def items(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        params = {k.lower(): v for k, v in request.url.params.items()}
        user = params.get("userid")
        parts = request.url.path.split("/")
        if "Users" in parts:
            user = parts[parts.index("Users") + 1]
        if user is not None and user in self.refuse:
            return httpx.Response(self.refuse[user])
        rows = [dict(m) for m in self.movies]
        if "parentid" in params:
            rows = [
                m
                for m in rows
                if params["parentid"] in (m.get("ParentId"), *m.get("ParentIds", ()))
            ]
        if "includeitemtypes" in params:
            rows = [m for m in rows if m["Type"] in params["includeitemtypes"].split(",")]
        if user is not None and user in self.hidden:
            rows = [m for m in rows if m["Id"] not in self.hidden[user]]
        if "ids" in params:
            rows = [m for m in rows if m["Id"] in params["ids"].split(",")]
        if params.get("isplayed") == "true":
            listed = self.played.get(user or "", set()) | self.stale.get(user or "", set())
            rows = [m for m in rows if m["Id"] in listed]
        by = params.get("sortby", "")
        if by.startswith("DateCreated"):
            rows.sort(key=lambda m: (m["DateCreated"], m["Name"]), reverse=True)
        elif by.startswith("SortName"):
            rows.sort(key=lambda m: m["Name"])
        total = len(rows)
        start = int(params.get("startindex", "0"))
        if self.emby and start >= total > 0:
            total = 0  # Emby counts 0 for a page past the end, not the list's own count
        rows = rows[start : start + int(params.get("limit", "100000"))]
        for m in rows:
            if "mediasources" not in params.get("fields", "").lower():
                m.pop("MediaSources", None)
            if params.get("enableuserdata") == "true" and user is not None:
                m["UserData"] = {
                    "Played": m["Id"] in self.played.get(user, set()),
                    "PlaybackPositionTicks": 9_000_000_000
                    if m["Id"] in self.partway.get(user, set())
                    else 0,
                }
        return httpx.Response(
            200, json={"Items": rows, "TotalRecordCount": total, "StartIndex": start}
        )


def movie(
    n: int, *, day: int = 1, gib: float = 4.0, height: int = 1080, **more: Any
) -> dict[str, Any]:
    ident = f"{n:032x}"
    found: dict[str, Any] = {
        "Name": f"Film {n:03d}",
        "Id": ident,
        "Type": "Movie",
        "ProductionYear": 2000 + n % 20,
        "DateCreated": f"2026-12-{day:02d}T10:00:00Z",
        "ProviderIds": {"Tmdb": str(9000 + n)},
        "MediaSources": [
            {
                "Id": ident,
                "Size": int(gib * 1024**3),
                "Container": "mkv",
                "MediaStreams": [
                    {"Type": "Video", "Codec": "hevc", "Width": 1920, "Height": height}
                ],
            }
        ],
    }
    found.update(more)
    return found


def titles(output: Any) -> list[str]:
    return [re.sub(r"<<[^>]*>>|<</>>", "", i.title) for i in output.items]


async def run(server: Server, **arguments: Any) -> Any:
    output, _ = await call(server.kind, server.tool, server.answers(), arguments)
    assert isinstance(output, mb.LibraryList)
    return output


@pytest.fixture(params=["jellyfin", "emby"])
def emby(request: pytest.FixtureRequest) -> bool:
    return bool(request.param == "emby")


def library(emby: bool, count: int = 6) -> Server:
    """Six movies added on days 1 to 6, so newest first is 6, 5, 4... For Emby their ids are plain
    numbers."""
    movies = [movie(n, day=n) for n in range(1, count + 1)]
    if emby:
        for m in movies:
            m["Id"] = str(int(m["Id"], 16))
            m["MediaSources"][0]["Id"] = m["Id"]
    return Server(emby, movies)


def mid(server: Server, n: int) -> str:
    return str(server.movies[n - 1]["Id"])


async def test_a_page_of_the_library_newest_first_with_its_total_and_where_to_read_on(
    emby: bool,
) -> None:
    server = library(emby)
    first = await run(server, limit=4)
    assert titles(first) == ["Film 006", "Film 005", "Film 004", "Film 003"]
    assert (first.total, first.exact_total, first.next_offset) == (6, True, 4)
    assert first.scanned is None  # the server paged itself
    second = await run(server, limit=4, offset=first.next_offset)
    assert titles(second) == ["Film 002", "Film 001"]
    assert second.next_offset is None
    assert second.truncated is False
    row = first.items[0]
    assert (row.size_bytes, row.height, row.versions) == (4 * 1024**3, 1080, 1)
    assert row.played_by_anyone is None  # `played` was not asked for: not read, not "no"
    assert row.users_read is None


async def test_by_title_and_added_since_with_an_exact_count(emby: bool) -> None:
    server = library(emby)
    output = await run(server, added_since="2026-12-04", sort="title")
    assert titles(output) == ["Film 004", "Film 005", "Film 006"]
    assert (output.total, output.exact_total) == (3, True)
    assert output.scanned == 6
    newest = await run(server, added_since="2026-12-04")
    assert titles(newest) == ["Film 006", "Film 005", "Film 004"]
    before = await run(server, added_before="2026-12-03", sort="title")
    assert titles(before) == ["Film 001", "Film 002"]


async def test_the_scan_for_a_date_stops_at_the_first_older_item_when_newest_first(
    emby: bool,
) -> None:
    server = library(emby, count=30)
    for n, m in enumerate(server.movies, start=1):
        m["DateCreated"] = f"2026-11-{n:02d}T10:00:00Z"
    output = await run(server, added_since="2026-11-29")
    assert titles(output) == ["Film 030", "Film 029"]
    assert output.total == 2
    reads = [r for r in server.sent if "startindex" in {k.lower() for k in r.url.params}]
    assert len(reads) == 1  # one page of 1,000 held the whole library: no second read


async def test_played_show_reads_every_user_for_the_page_and_never_says_no_for_unread(
    emby: bool,
) -> None:
    server = library(emby)
    server.played = {USERS[0]: {mid(server, 6)}, USERS[1]: {mid(server, 6), mid(server, 5)}}
    output = await run(server, played="show", limit=3)
    row = {i.title: i for i in output.items}
    six, five, four = output.items
    assert (six.played_by_anyone, six.users_played, six.users_read) == (True, 2, 3)
    assert (five.played_by_anyone, five.users_played) == (True, 1)
    assert (four.played_by_anyone, four.users_played, four.users_read) == (False, 0, 3)
    assert (output.users_total, output.users_read) == (3, 3)
    assert row
    assert "all 3 users" in " ".join(output.own_notes())


async def test_nobody_lists_the_items_no_user_has_played_and_counts_them(emby: bool) -> None:
    server = library(emby)
    server.played = {
        USERS[0]: {mid(server, 6), mid(server, 3)},
        USERS[2]: {mid(server, 5)},
    }
    output = await run(server, played="nobody", sort="title")
    assert titles(output) == ["Film 001", "Film 002", "Film 004"]
    assert all(i.played_by_anyone is False for i in output.items)
    assert output.total == 3
    assert (output.exact_total, output.total_bound) == (False, "at_most")
    said = " ".join(output.own_notes())
    assert "total is at most this" in said
    assert "not the number of films that can be deleted" in said
    somebody = await run(server, played="somebody", sort="title")
    assert titles(somebody) == ["Film 003", "Film 005", "Film 006"]
    assert all(i.played_by_anyone is True for i in somebody.items)


async def test_an_item_a_user_may_not_see_is_left_out_of_nobody_and_counted(emby: bool) -> None:
    """The user's own list and the read by id both leave the item out: that user is not read for
    it, so it is not said to be played by nobody, and it is not listed under that name."""
    server = library(emby)
    server.played = {USERS[1]: {mid(server, 2)}}
    server.hidden = {USERS[1]: {mid(server, 2)}}
    output = await run(server, played="nobody", sort="title")
    assert mid(server, 2) not in {i.item_id for i in output.items}
    assert output.left_out_unread == 1
    assert "1 item left out, since not every user's mark could be read" in " ".join(
        output.own_notes()
    )
    assert output.items
    assert all(i.played_by_anyone is False for i in output.items)
    assert all(i.users_read == 3 for i in output.items)
    assert "Marks were read for" not in " ".join(output.own_notes()).replace("For the items", "")


async def test_a_user_who_could_not_be_read_means_nobody_is_never_said(emby: bool) -> None:
    server = library(emby)
    server.played = {USERS[0]: {mid(server, 6)}}
    server.refuse = {USERS[2]: 403}
    nobody = await run(server, played="nobody", sort="title", limit=10)
    assert nobody.items == []  # every item is unread for one user: none is called nobody's
    assert nobody.left_out_unread == 5
    assert "Marks were read for 2 of 3 users." in nobody.own_notes()
    assert "5 items left out" in " ".join(nobody.own_notes())
    # Past the end nothing was left out, so no item is said to be missing for its marks.
    past = await run(server, played="nobody", sort="title", offset=50)
    assert (past.items, past.left_out_unread or 0) == ([], 0)
    assert "Marks were read for 2 of 3 users." in past.own_notes()
    assert "left out, since" not in " ".join(past.own_notes())
    # A page emptied by the check isn't past the end, and the sentence of the end isn't said there.
    asked = tool(server.kind, server.tool).input_model
    emptied = await run(server, played="nobody", sort="title", offset=2)
    assert (emptied.items, emptied.left_out_unread) == ([], 3)
    assert emptied.past_end_note(asked.model_validate({"played": "nobody", "offset": 2})) is None
    said = past.past_end_note(asked.model_validate({"played": "nobody", "offset": 50}))
    assert said == "No row is at offset=50 or after."
    shown = await run(server, played="show", sort="title", limit=10)
    assert all(i.played_by_anyone in (None, True) for i in shown.items)
    assert all(i.users_read == 2 for i in shown.items)
    assert (shown.users_total, shown.users_read) == (3, 2)
    said = " ".join(shown.own_notes())
    assert "not every user could be read" in said
    assert "`users_read` is below 3" in said


async def test_users_read_counts_only_the_users_whose_list_was_read_to_its_end(emby: bool) -> None:
    server = library(emby)
    server.played = {USERS[0]: {m["Id"] for m in server.movies}}
    server.refuse = {USERS[2]: 403}
    output = await run(server, played="nobody")
    assert output.items == []  # the one user read played everything
    assert (output.users_total, output.users_read) == (3, 2)


async def test_a_failed_read_of_the_users_is_an_error_not_an_empty_nobody(emby: bool) -> None:
    server = library(emby)
    server.users = []
    with pytest.raises(ToolError, match="could not be read"):
        await run(server, played="nobody")
    shown = await run(server, played="show")
    assert all(i.played_by_anyone is None for i in shown.items)


async def test_another_copy_of_a_title_is_counted_and_a_played_copy_is_said(emby: bool) -> None:
    server = library(emby)
    twin = movie(7, day=7, ProviderIds={"Tmdb": "9001"})
    twin["Id"] = str(700) if emby else f"{700:032x}"
    twin["MediaSources"][0]["Id"] = twin["Id"]
    server.movies.append(twin)
    server.played = {USERS[0]: {twin["Id"]}}
    output = await run(server, played="nobody", sort="title", limit=20)
    one = next(i for i in output.items if "Film 001" in i.title)
    assert (one.other_copies, one.other_copy_played, one.played_by_anyone) == (1, True, False)
    others = [i for i in output.items if i is not one]
    assert all(i.other_copies == 0 and i.other_copy_played is None for i in others)


async def test_a_series_has_no_mark_and_is_refused_for_played(emby: bool) -> None:
    server = library(emby)
    with pytest.raises(ToolError, match="only a movie, episode or video"):
        await run(server, type="series", played="nobody")


async def test_a_type_the_server_did_not_filter_is_an_error(emby: bool) -> None:
    server = library(emby)
    server.movies[0]["Type"] = "Series"
    answers = server.answers()
    answers[("/emby" if emby else "") + "/Items"] = lambda r: httpx.Response(
        200, json={"Items": server.movies, "TotalRecordCount": 6}
    )
    with pytest.raises(ToolError, match="did not apply the filter"):
        await call(server.kind, server.tool, answers, {})


@pytest.mark.parametrize(
    "bad",
    [{"limit": 101}, {"added_since": "soon"}, {"type": "photo"}, {"played": "everybody"}],
)
def test_a_bad_argument_is_refused(bad: dict[str, Any]) -> None:
    model = tool(JELLYFIN, "jellyfin_library").input_model
    with pytest.raises(ValidationError):
        model.model_validate(bad)


def test_the_description_says_nobody_needs_every_user_read() -> None:
    said = tool(JELLYFIN, "jellyfin_library").description
    assert "only when every user was read" in said
    assert "another copy" in said


async def test_a_page_cut_for_size_reads_on_after_its_last_item(emby: bool) -> None:
    server = library(emby)
    output = await run(server, limit=5)
    cut = output.first(2)
    assert (cut.returned, cut.next_offset) == (2, 2)
    assert output.next_offset == 5


async def test_somebody_part_way_is_shown_and_never_listed_as_played_by_nobody(emby: bool) -> None:
    server = library(emby)
    server.partway = {USERS[1]: {mid(server, 3)}}
    nobody = await run(server, played="nobody", sort="title")
    assert "Film 003" not in titles(nobody)
    assert nobody.left_out_part_way == 1
    said = " ".join(nobody.own_notes())
    assert "part way through is left out (1 here)" in said
    assert "MARKED as played" in said
    shown = await run(server, played="show", sort="title")
    row = next(i for i in shown.items if "Film 003" in i.title)
    assert (row.played_by_anyone, row.users_part_way) == (False, 1)
    assert "marked played by nobody, 1 part way through" in shown.text()


async def test_a_read_with_no_saved_position_is_not_a_read(emby: bool) -> None:
    server = library(emby)
    answers = server.answers()
    plain = answers[("/emby" if emby else "") + "/Items"]

    def without_position(request: httpx.Request) -> httpx.Response:
        found = plain(request)
        body = found.json()
        for m in body["Items"]:
            m.get("UserData", {}).pop("PlaybackPositionTicks", None)
        return httpx.Response(200, json=body)

    for key in answers:
        if key.endswith("/Items"):
            answers[key] = without_position
    output, _ = await call(server.kind, server.tool, answers, {"played": "show"})
    assert isinstance(output, mb.LibraryList)
    assert all(i.played_by_anyone is None and i.users_read == 0 for i in output.items)


async def test_another_copy_in_a_library_the_filter_leaves_out_is_still_counted(emby: bool) -> None:
    """A film added in December has a played copy added in March: the date filter leaves the
    copy out of the scan, and the count must still find it."""
    server = library(emby)
    twin = movie(7, day=1, ProviderIds={"Tmdb": "9006"})
    twin["DateCreated"] = "2026-03-01T10:00:00Z"
    twin["Id"] = str(700) if emby else f"{700:032x}"
    twin["MediaSources"][0]["Id"] = twin["Id"]
    server.movies.append(twin)
    server.played = {USERS[0]: {twin["Id"]}}
    output = await run(server, played="nobody", added_since="2026-12-01", sort="title", limit=20)
    six = next(i for i in output.items if "Film 006" in i.title)
    assert (six.other_copies, six.other_copy_played) == (1, True)
    assert all(twin["Id"] != i.item_id for i in output.items)


async def test_other_copies_is_not_known_where_the_server_was_not_read_to_the_end(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mb, "MAX_SCAN", 3)
    monkeypatch.setattr(mb, "SCAN_PAGE", 3)
    server = library(emby, count=8)
    output = await run(server, played="show", limit=2)
    assert all(i.other_copies is None for i in output.items)


async def test_thirty_users_are_never_read_to_the_end_so_nobody_is_not_said(emby: bool) -> None:
    server = library(emby)
    server.users = [f"{n:032x}" for n in range(0xC00, 0xC00 + 30)]
    server.played = {server.users[27]: {mid(server, 1)}}  # a user beyond the 25 read
    nobody = await run(server, played="nobody", sort="title", limit=10)
    assert nobody.items == []  # it may have been played by the 28th: none is said to be nobody's
    assert nobody.left_out_unread == 6
    shown = await run(server, played="show", sort="title", limit=10)
    assert (shown.users_total, shown.users_read) == (30, 25)
    assert all(i.played_by_anyone is None for i in shown.items)
    assert "below 30" in " ".join(shown.own_notes())


async def test_a_library_of_more_than_one_page_is_scanned_to_its_end(emby: bool) -> None:
    server = library(emby, count=2_300)
    for n, m in enumerate(server.movies, start=1):
        m["DateCreated"] = f"2026-01-{1 + n % 28:02d}T10:00:00Z"
    output = await run(server, added_since="2026-01-01", limit=5)
    assert (output.total, output.exact_total, output.scanned) == (2_300, True, 2_300)


async def test_the_played_items_of_a_user_are_read_past_one_page(emby: bool) -> None:
    server = library(emby, count=1_600)
    server.played = {USERS[0]: {m["Id"] for m in server.movies[:1_500]}}
    output = await run(server, played="nobody", sort="title", limit=100)
    assert output.total == 100  # 1,600 films and 1,500 played by one user
    assert all(i.played_by_anyone is False for i in output.items)


async def test_a_user_whose_list_is_refused_does_not_stop_the_others(emby: bool) -> None:
    server = library(emby)
    server.refuse = {USERS[0]: 404}
    server.played = {USERS[1]: {mid(server, 2)}}
    output = await run(server, played="somebody")
    assert titles(output) == ["Film 002"]
    assert output.users_read == 2


async def test_a_somebody_list_drops_an_item_the_check_by_id_says_nobody_marked(emby: bool) -> None:
    server = library(emby)
    server.stale = {USERS[0]: {mid(server, 4)}}  # in the list of played items, with no mark
    server.played = {USERS[1]: {mid(server, 2)}}
    output = await run(server, played="somebody", sort="title")
    assert titles(output) == ["Film 002"]


async def test_a_page_cut_for_size_after_nobody_reads_on_from_the_last_item_shown(
    emby: bool,
) -> None:
    server = library(emby)
    server.partway = {USERS[0]: {mid(server, 2)}}  # left out: sits between the shown items
    server.played = {USERS[1]: {mid(server, 4)}}
    output = await run(server, played="nobody", sort="title", limit=10)
    assert output.places == [0, 2, 3, 4]
    cut = output.first(2)
    assert titles(cut) == ["Film 001", "Film 003"]
    assert cut.next_offset == 3


async def test_a_scan_cut_at_its_limit_says_the_total_is_at_least(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mb, "MAX_SCAN", 3)
    monkeypatch.setattr(mb, "SCAN_PAGE", 3)
    server = library(emby, count=8)
    output = await run(server, added_since="2026-12-01")
    assert (output.exact_total, output.total_bound, output.scanned) == (False, "at_least", 3)
    assert "at least" in output.text()


async def test_somebody_does_not_claim_a_bound_in_either_direction(emby: bool) -> None:
    server = library(emby)
    server.refuse = {USERS[2]: 403}
    server.played = {USERS[0]: {mid(server, 1)}}
    output = await run(server, played="somebody")
    assert (output.exact_total, output.total_bound) == (False, "not_known")


async def test_a_page_that_reaches_past_the_total_of_the_server_is_refused(emby: bool) -> None:
    server = library(emby)
    answers = server.answers()
    key = ("/emby" if emby else "") + "/Items"

    def ignores_the_start(request: httpx.Request) -> httpx.Response:
        found = server.items(request)
        body = found.json()
        body.pop("StartIndex")
        body["Items"] = body["Items"][:3]
        body["TotalRecordCount"] = 2
        return httpx.Response(200, json=body)

    answers[key] = ignores_the_start
    with pytest.raises(ToolError, match="past the server's own total"):
        await call(server.kind, server.tool, answers, {"limit": 3})


async def test_the_places_are_kept_for_the_cut_and_left_out_of_the_answer(emby: bool) -> None:
    assert mb.LibraryList.hidden_fields == ("places",)
    server = library(emby)
    output = await run(server, limit=4)
    assert output.places == [0, 1, 2, 3]
    assert not hasattr(output.items[0], "position")


async def test_a_page_of_nobody_may_be_empty_while_the_list_goes_on_and_says_so(emby: bool) -> None:
    server = library(emby, count=6)
    server.partway = {USERS[0]: {m["Id"] for m in server.movies}}  # every film is part way
    output = await run(server, played="nobody", limit=4)
    assert output.returned == 0
    assert output.next_offset == 4
    assert output.read_on_unsure()
    assert "no item that fits while the list goes on" in output.unsure_words()
    assert not (await run(server, limit=4)).read_on_unsure()


def with_libraries(server: Server) -> tuple[str, str]:
    """Two libraries: the first six films... are in the first, any that are added later in the
    second. Returns their ids."""
    first, second = ("9001", "9002") if server.emby else (f"{0xF1:032x}", f"{0xF2:032x}")
    server.folders = {first: "Films", second: "More films"}
    for m in server.movies:
        m["ParentId"] = first
    return first, second


async def test_a_copy_in_another_library_is_found_when_the_list_is_of_one_library(
    emby: bool,
) -> None:
    """The scan narrowed by library_id must not be the one that looks for copies."""
    server = library(emby)
    first, second = with_libraries(server)
    twin = movie(7, day=1, ProviderIds={"Tmdb": "9006"})
    twin["Id"] = str(700) if emby else f"{700:032x}"
    twin["MediaSources"][0]["Id"] = twin["Id"]
    twin["ParentId"] = second
    server.movies.append(twin)
    output = await run(server, played="nobody", library_id=first, sort="title", limit=20)
    six = next(i for i in output.items if "Film 006" in i.title)
    assert (six.other_copies, six.other_copy_played) == (1, None)
    assert all(i.item_id != twin["Id"] for i in output.items)


async def test_an_item_with_no_external_id_has_copies_not_known_never_none_found(
    emby: bool,
) -> None:
    server = library(emby)
    server.movies[0]["ProviderIds"] = {}
    output = await run(server, played="nobody", sort="title", limit=20)
    bare = next(i for i in output.items if "Film 001" in i.title)
    other = next(i for i in output.items if "Film 002" in i.title)
    assert bare.other_copies is None
    assert other.other_copies == 0
    assert "other copies not known" in output.text()
    assert "no external id to match a copy by" in " ".join(output.own_notes())


async def test_show_does_not_look_for_copies_and_reads_no_scan(emby: bool) -> None:
    server = library(emby)
    output = await run(server, played="show", limit=3)
    assert all(i.other_copies is None for i in output.items)
    ids_reads = [
        r for r in server.sent if "DateCreated,ProviderIds" in str(r.url).replace("%2C", ",")
    ]
    assert not ids_reads


async def test_a_nobody_scan_that_is_not_complete_is_not_known_not_at_most(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mb, "MAX_SCAN", 3)
    monkeypatch.setattr(mb, "SCAN_PAGE", 3)
    server = library(emby, count=8)
    output = await run(server, played="nobody", limit=5)
    assert (output.exact_total, output.total_bound) == (False, "not_known")


async def test_a_copy_found_in_a_scan_cut_at_its_limit_is_still_not_known(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mb, "MAX_SCAN", 3)
    monkeypatch.setattr(mb, "SCAN_PAGE", 3)
    server = library(emby, count=8)
    server.movies[1]["ProviderIds"] = server.movies[0]["ProviderIds"]  # a copy in the first page
    output = await run(server, played="nobody", sort="title", limit=5)
    assert output.items
    assert all(i.other_copies is None for i in output.items)


async def test_an_item_a_user_played_and_has_a_saved_position_in_is_not_part_way(
    emby: bool,
) -> None:
    server = library(emby)
    server.played = {USERS[0]: {mid(server, 3)}}
    server.partway = {USERS[0]: {mid(server, 3)}, USERS[1]: {mid(server, 3)}}
    output = await run(server, played="show", sort="title")
    row = next(i for i in output.items if "Film 003" in i.title)
    assert (row.users_played, row.users_part_way) == (1, 1)  # the other user only


async def test_the_scan_is_kept_for_a_minute_and_the_marks_are_not(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = library(emby, count=30)
    now = [1000.0]
    monkeypatch.setattr(mb, "_clock", lambda: now[0])

    def scans() -> int:
        return len(
            [r for r in server.sent if "DateCreated,ProviderIds" in str(r.url).replace("%2C", ",")]
        )

    first = await run(server, played="nobody", sort="title", limit=10)
    assert first.list_seconds_ago is None
    made = scans()
    assert made == 1  # one scan is the list and the whole server for the copies
    now[0] += 20
    server.played = {USERS[0]: {mid(server, 1)}}  # a film watched since: the marks are read anew
    second = await run(server, played="nobody", sort="title", limit=10, offset=first.next_offset)
    assert scans() == made
    assert second.list_seconds_ago == 20
    assert "20 seconds ago" in " ".join(second.own_notes())
    again = await run(server, played="nobody", sort="title", limit=10)
    assert "Film 001" not in titles(again)  # not in the page: the mark of now
    now[0] += 61
    await run(server, played="nobody", sort="title", limit=10)
    assert scans() == made + 1  # a minute later it is read again


async def test_the_kept_scans_are_dropped_at_a_stop_and_by_another_credential(emby: bool) -> None:
    server = library(emby, count=6)
    await run(server, played="nobody")
    assert mb._KEPT_SCANS
    mb.forget_scans()
    assert not mb._KEPT_SCANS


async def test_a_scan_cut_at_its_limit_is_not_kept(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mb, "MAX_SCAN", 3)
    monkeypatch.setattr(mb, "SCAN_PAGE", 3)
    server = library(emby, count=8)
    await run(server, played="nobody", limit=5)
    assert not mb._KEPT_SCANS


async def test_a_file_in_a_folder_of_two_libraries_is_one_item_counted_once(emby: bool) -> None:
    server = library(emby)
    first, second = with_libraries(server)
    server.movies[2]["ParentIds"] = [second]  # the folder of Film 003 belongs to both libraries
    in_first = await run(server, played="nobody", library_id=first, sort="title", limit=20)
    in_second = await run(server, played="nobody", library_id=second, sort="title", limit=20)
    both = await run(server, played="nobody", sort="title", limit=20)
    assert titles(in_second) == ["Film 003"]
    assert titles(both).count("Film 003") == 1
    assert titles(in_first) == titles(both)
    row = in_second.items[0]
    assert (row.other_copies, row.other_copy_played) == (0, None)  # not a copy of itself


async def test_a_hidden_library_and_a_copy_some_users_cannot_see(emby: bool) -> None:
    server = library(emby)
    owner, other, third = USERS
    server.played = {owner: {mid(server, 1)}}  # a film only the owner watched, hidden from the rest
    server.hidden = {other: {mid(server, 1), mid(server, 2)}, third: {mid(server, 1)}}
    output = await run(server, played="show", sort="title", limit=20)
    by_title = {re.sub(r"<<[^>]*>>|<</>>", "", i.title): i for i in output.items}
    assert by_title["Film 001"].played_by_anyone is True  # one mark is enough
    assert by_title["Film 002"].played_by_anyone is None  # two users cannot see it: not known
    assert by_title["Film 003"].played_by_anyone is False
    nobody = await run(server, played="nobody", sort="title", limit=20)
    assert "Film 002" not in titles(nobody)  # left out, and counted
    assert nobody.left_out_unread == 1


async def test_a_film_half_watched_by_one_user_and_watched_by_another(emby: bool) -> None:
    server = library(emby)
    server.played = {USERS[0]: {mid(server, 4)}}
    server.partway = {USERS[1]: {mid(server, 4)}}
    output = await run(server, played="show", sort="title", limit=20)
    row = next(i for i in output.items if "Film 004" in i.title)
    assert (row.played_by_anyone, row.users_played, row.users_part_way) == (True, 1, 1)


async def test_the_episodes_of_a_show_each_have_a_mark_of_their_own(emby: bool) -> None:
    server = library(emby, count=3)
    for m in server.movies:
        m["Type"] = "Episode"
    server.played = {USERS[0]: {mid(server, 1)}}
    server.partway = {USERS[0]: {mid(server, 2)}}  # 30 percent in; the third is not begun
    output = await run(server, type="episode", played="show", sort="title")
    marks = [(i.played_by_anyone, i.users_played, i.users_part_way) for i in output.items]
    assert marks == [(True, 1, 0), (False, 0, 1), (False, 0, 0)]
    nobody = await run(server, type="episode", played="nobody", sort="title")
    assert titles(nobody) == ["Film 003"]  # the one not begun, and not the one at 30 percent


def scan_reads(server: Server) -> int:
    return len(
        [r for r in server.sent if "DateCreated,ProviderIds" in str(r.url).replace("%2C", ",")]
    )


async def test_a_kept_scan_is_not_used_for_another_credential_or_another_address(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kind_harness

    server = library(emby, count=6)
    part = next(iter(server.kind.schema.credential_parts))
    await call(server.kind, server.tool, server.answers(), {"played": "nobody"})
    made = scan_reads(server)
    assert made == 1
    await call(server.kind, server.tool, server.answers(), {"played": "nobody"})
    assert scan_reads(server) == made  # the same instance: kept
    await call(
        server.kind,
        server.tool,
        server.answers(),
        {"played": "nobody"},
        credentials={part: "another-key-0123456789"},
    )
    assert scan_reads(server) == made + 1  # another credential: read anew
    monkeypatch.setattr(kind_harness, "BASE_URL", "http://192.0.2.77:8096")
    await call(server.kind, server.tool, server.answers(), {"played": "nobody"})
    assert scan_reads(server) == made + 2  # another address: read anew


async def test_two_calls_at_once_share_one_read_of_the_scan(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = library(emby, count=6)
    real = mb._scan

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await anyio.sleep(0.05)  # the read is under way when the second call comes
        return await real(*args, **kwargs)

    monkeypatch.setattr(mb, "_scan", slow)
    answers = server.answers()

    async def one() -> None:
        await call(server.kind, server.tool, answers, {"played": "nobody"})

    async with anyio.create_task_group() as group:
        group.start_soon(one)
        group.start_soon(one)
    assert scan_reads(server) == 1


async def test_five_calls_at_once_read_the_users_four_reads_at_a_time_in_all(
    emby: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = library(emby, count=6)
    part = next(iter(server.kind.schema.credential_parts))
    under_way: dict[object, int] = {}
    most: dict[object, int] = {}
    most_in_all = [0]
    real = common.get_json

    async def slow(client: Any, rule: str, **kwargs: Any) -> Any:
        if rule not in ("played_list", "played"):
            return await real(client, rule, **kwargs)
        key = client.fingerprint()
        under_way[key] = under_way.get(key, 0) + 1
        most[key] = max(most.get(key, 0), under_way[key])
        most_in_all[0] = max(most_in_all[0], sum(under_way.values()))
        try:
            await anyio.sleep(0.02)  # the read takes a while, so that reads overlap
            return await real(client, rule, **kwargs)
        finally:
            under_way[key] -= 1

    monkeypatch.setattr(mb, "get_json", slow)

    async def one(credentials: dict[str, str] | None) -> None:
        await call(
            server.kind,
            server.tool,
            server.answers(),
            {"played": "nobody"},
            credentials=credentials,
        )

    async with anyio.create_task_group() as group:
        for _ in range(5):
            group.start_soon(one, None)
        for _ in range(5):
            group.start_soon(one, {part: "another-key-0123456789"})
    # Five calls with one key share four reads (a limit for each call would let 15 through) ...
    assert len(most) == 2
    assert all(2 <= n <= mb.PLAYER_READS_AT_ONCE for n in most.values())
    # ... and a second key is another server's limit, not the same one.
    assert most_in_all[0] > mb.PLAYER_READS_AT_ONCE


async def test_a_page_past_the_end_has_the_lists_own_total_and_nothing_after_it(emby: bool) -> None:
    server = library(emby, count=9)
    output = await run(server, offset=40)
    assert (output.returned, output.total, output.exact_total) == (0, 9, True)
    assert (output.truncated, output.next_offset) == (False, None)
    recent, _ = await call(
        server.kind, f"{server.tool.split('_')[0]}_recent", server.answers(), {"offset": 40}
    )
    assert isinstance(recent, mb.Recent)
    assert (recent.returned, recent.total, recent.truncated, recent.next_offset) == (
        0,
        9,
        False,
        None,
    )
    collections, _ = await call(
        server.kind, f"{server.tool.split('_')[0]}_collections", server.answers(), {"offset": 40}
    )
    assert isinstance(collections, mb.Collections)
    assert collections.truncated is False


async def test_the_count_past_the_end_is_the_count_of_the_same_filter(emby: bool) -> None:
    """The list's own count is asked for with the library and the type of the page: an extra film
    in another library and an item of another type must not be in it."""
    server = library(emby, count=6)
    first, second = with_libraries(server)
    other = movie(7, day=1)
    other["Id"] = "700" if emby else f"{700:032x}"
    other["ParentId"] = second
    show = movie(8, day=1, Type="Series")
    show["Id"] = "800" if emby else f"{800:032x}"
    show["ParentId"] = first
    server.movies.extend([other, show])
    output = await run(server, library_id=first, offset=40)
    assert (output.returned, output.total, output.truncated) == (0, 6, False)
    recent, _ = await call(
        server.kind,
        f"{server.tool.split('_')[0]}_recent",
        server.answers(),
        {"offset": 40, "library_id": first},
    )
    assert isinstance(recent, mb.Recent)
    assert (recent.returned, recent.total, recent.truncated) == (0, 6, False)
