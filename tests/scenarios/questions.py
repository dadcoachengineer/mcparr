"""The catalog of real questions, in plain words, and how to walk each one without a model.

A question has a situation (a change to the made-up world), a path (the tool calls an assistant
would make, in order, a later call taking its arguments from an earlier answer), the facts a good
answer needs, the trap (a wrong claim the answers must not make), and the most calls it may take.
``test_questions.py`` walks every path through the real service and checks all of it.

A question MCParr cannot answer today is an entry too: ``gap`` says in one sentence what is
missing, and ``missing`` holds the facts that are not in any answer. Its test fails once they are,
so that the entry is updated when the tools get better.

To add a question, see docs/testing-questions.md (five steps, one example).
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from scenarios.harness import Reply, Stack
from scenarios.links import plain
from scenarios.proof import FENCE
from scenarios.world import (
    HD,
    NOW,
    STUCK_FILM,
    STUCK_SHOW,
    UHD,
    World,
    album_played,
    album_searched,
    album_stuck,
    buffering_living_room,
    busy_evening,
    cannot_listen,
    download_failed,
    episode_not_imported,
    episode_not_scanned,
    episode_stuck,
    iso,
    leaving_soon,
    local_seerr_account,
    long_log,
    many_torrents,
    marked_played_by_hand,
    media_disk_full,
    nothing_downloads,
    nzbget_for_both,
    one_warning_one_stopped,
    show_stuck_and_one_unmatched,
    stalled_downloads,
    subtitles_missing,
    traced_title,
    usenet_stuck,
)


class Answers(list[Reply]):
    """Every answer of a walk, in order."""

    def of(self, tool: str) -> list[Reply]:
        return [r for r in self if r.tool == tool]

    def first(self, tool: str) -> dict[str, Any]:
        return self.of(tool)[0].data

    def text(self, *tools: str) -> str:
        """What the assistant read, as plain text: fences, escapes and case taken away."""
        chosen = [r for r in self if not tools or r.tool in tools or r.tool.split("_")[0] in tools]
        return plain("\n".join(r.dump for r in chosen))


@dataclass(frozen=True)
class Fact:
    what: str
    holds: Callable[[Answers], bool]


@dataclass(frozen=True)
class Trap:
    """A wrong claim a careless reading would make; ``stated`` is true if an answer makes it."""

    what: str
    stated: Callable[[Answers], bool]


def says(text: str, *tools: str) -> Fact:
    """The answers (of these tools, or all) hold this text."""
    return Fact(f"says {text!r}", lambda a: plain(text) in a.text(*tools))


def entry(tool: str, **fields: str | int) -> Fact:
    """One entry of this tool's answer holds all of these fields: not a field here and another
    there. A text matches the whole of a field, as a person reads it (no fence, no case)."""

    def holds(answers: Answers) -> bool:
        return any(_row_has(row, fields) for r in answers.of(tool) for row in _rows(r.data))

    shown = ", ".join(f"{k}={v!r}" for k, v in fields.items())
    return Fact(f"{tool} has an entry with {shown}", holds)


def _rows(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for child in node.values():
            yield from _rows(child)
    elif isinstance(node, list):
        for child in node:
            yield from _rows(child)


def _row_has(row: dict[str, Any], fields: Mapping[str, str | int]) -> bool:
    for key, wanted in fields.items():
        found = row.get(key)
        if isinstance(wanted, int):
            if found != wanted:
                return False
        elif not isinstance(found, str) or plain(found) != plain(wanted):
            return False
    return True


def same_download(first: str, second: str, release: str) -> Fact:
    """The entry for this release in the first tool has the same ``download`` code as the entry
    in the second: the answer joins the two without a guess from the names."""

    def holds(answers: Answers) -> bool:
        def codes(tool: str) -> set[str]:
            return {
                row["download"]
                for r in answers.of(tool)
                for row in _rows(r.data)
                if (
                    row.get("download")
                    and release.casefold() in str(row.get("release", "")).casefold()
                )
                or (
                    row.get("download")
                    and release.casefold() in str(row.get("name", "")).casefold()
                )
            }

        return bool(codes(first) & codes(second))

    return Fact(f"{first} and {second} give the same download code for {release}", holds)


def people(answers: Answers, tool: str, title: str | None = None) -> dict[str, str]:
    """The person code of each entry of this tool's answers (of this title, if named), with the
    name the entry shows for them."""
    found: dict[str, str] = {}
    for reply in answers.of(tool):
        for row in _rows(reply.data):
            code = row.get("person")
            shown = bare(row.get("requester") or row.get("user") or "")
            if not isinstance(code, str) or not code.startswith("pn-"):
                continue
            if (
                title is not None
                and title.casefold() not in bare(row.get("title") or "").casefold()
            ):
                continue
            found[code] = shown
    return found


def asked_and_watched(answers: Answers) -> tuple[set[str], set[str], set[str]]:
    """The person codes of those who asked for Glass Meridian (Seerr), of those who played it in
    Tracearr, and of those who played it in Tautulli."""
    asked = set(people(answers, "seerr_requests"))
    return (
        asked,
        set(people(answers, "tracearr_history")),
        set(people(answers, "tautulli_history", "Glass Meridian")),
    )


def read_on(tool: str) -> Callable[[Answers], dict[str, Any]]:
    """The next page of a list that was cut: the same call, from the offset the answer names."""

    def pick(answers: Answers) -> dict[str, Any]:
        said = re.findall(r"offset=(\d+) to read on", answers.of(tool)[-1].text)
        if said:
            return {"limit": 100, "offset": int(said[-1])}
        # An answer that is not cut says nothing: read on from the end of what was read.
        return {"limit": 100, "offset": sum(r.data["returned"] for r in answers.of(tool))}

    return pick


def names_listed(answers: Answers, tool: str) -> list[str]:
    """Every entry's name in the answers of this tool, in the order they came."""
    return [bare(row["name"]) for r in answers.of(tool) for row in r.data.get("items", [])]


def episode_row(tool: str, episode: int, **fields: str) -> Fact:
    """One entry of this tool's answer is about episode ``episode`` of season 2 and holds these."""

    def holds(answers: Answers) -> bool:
        return any(
            _row_has(row, fields)
            and (row.get("item") or {}).get("season") == 2
            and (row.get("item") or {}).get("episode") == episode
            for r in answers.of(tool)
            for row in r.data.get("items", [])
        )

    shown = ", ".join(f"{k}={v!r}" for k, v in fields.items())
    return Fact(f"{tool} has S02E{episode:02d} with {shown}", holds)


def series_id_of(answers: Answers) -> dict[str, Any]:
    """Sonarr's own id of the series that sonarr_item found, as the queue and history ask for it."""
    return {"series_id": answers.first("sonarr_item")["items"][0]["id"]}


def only_failures(*tools: str) -> Trap:
    """Any entry of these tools' answers whose event is not a failed download."""
    return Trap(
        "an answer lists an event that is not a failed download",
        lambda a: any(
            row.get("event") not in (None, "downloadFailed")
            for tool in tools
            for r in a.of(tool)
            for row in r.data.get("items", [])
        ),
    )


def reasons(tool: str, *words: str) -> Fact:
    """The tool's answer names exactly these reasons for a queue that does not move: a reason that
    is not so, or one left out, breaks it."""

    def holds(answers: Answers) -> bool:
        return any(r.data.get("not_moving_because") == list(words) for r in answers.of(tool))

    return Fact(f"{tool} gives the reasons {list(words)}", holds)


def stands(tool: str, name: str, word: str) -> Fact:
    """The torrent called ``name`` stands in this shared word (``standing``) in this tool."""
    return entry(tool, name=name, standing=word)


def says_wrong_reason(answers: Answers) -> bool:
    """Any reason other than the two that are so: SABnzbd with no news server, NZBGet paused for
    a time. Also a torrent that Deluge calls stalled, which it cannot tell."""
    right = {"sabnzbd_queue": ["no_news_server_on"], "nzbget_queue": ["paused_for_a_time"]}
    wrong = any(
        r.data.get("not_moving_because") != right[r.tool]
        for tool in right
        for r in answers.of(tool)
    )
    deluge = any(
        row.get("standing") == "stalled"
        for r in answers.of("deluge_torrents")
        for row in _rows(r.data)
    )
    return wrong or deluge


def claims(text: str, *tools: str) -> Trap:
    return Trap(f"an answer says {text!r}", lambda a: plain(text) in a.text(*tools))


type Args = Mapping[str, Any] | Callable[[Answers], Mapping[str, Any]]


@dataclass(frozen=True)
class Step:
    tool: str
    args: Args = field(default_factory=dict)

    def arguments(self, so_far: Answers) -> dict[str, Any]:
        return dict(self.args(so_far) if callable(self.args) else self.args)


@dataclass(frozen=True)
class Question:
    id: str
    ask: str  # the question, in an owner's own words
    situation: str  # what is true in the stack, in words
    change: Callable[[World], World]  # how the made-up world is changed for it
    path: tuple[Step, ...]
    facts: tuple[Fact, ...]
    trap: Trap
    max_calls: int
    gap: str = ""  # one sentence on what MCParr cannot tell, for a question it cannot answer
    missing: tuple[Fact, ...] = ()  # the facts that are not in any answer (a gap only)
    needs_situation: bool = True  # False: the question is about the world as it is

    @property
    def is_gap(self) -> bool:
        return bool(self.gap)


async def walk(stack: Stack, question: Question) -> Answers:
    """Make the path's calls through the real service, each from the answers so far."""
    answers = Answers()
    for step in question.path:
        answers.append(await stack.call(step.tool, **step.arguments(answers)))
    return answers


# --- what a later call takes from an earlier answer ---------------------------------------


def bare(text: Any) -> str:
    """A service's text as a person reads it: no fence, no escapes."""
    return html.unescape(FENCE.sub("", str(text)))


def instance_that(kind: str) -> Callable[[Answers], dict[str, Any]]:
    """The instance of this kind that stack_health reports with a warning or a bad state."""

    def pick(answers: Answers) -> dict[str, Any]:
        for row in answers.first("stack_health")["instances"]:
            reported = row.get("reported") or {}
            if row["kind"] == kind and (reported.get("warnings") or row["state"] != "ok"):
                return {"instance": row["instance"]}
        raise LookupError(f"stack_health names no {kind} instance with a problem")

    return pick


def request_by(person: str) -> Callable[[Answers], dict[str, Any]]:
    """The first request a person made: its TMDB id, as Seerr gives it."""

    def pick(answers: Answers) -> dict[str, Any]:
        for row in answers.first("seerr_requests")["requests"]:
            if bare(row["requester"]) == person:
                return {"tmdb_id": row["tmdb_id"]}
        raise LookupError(f"no request by {person}")

    return pick


def asker_filters(asker: str, *, not_them: bool = False) -> Callable[[Answers], dict[str, Any]]:
    """Narrow Tautulli's history to one title and, where Seerr gave the asker a code, to that
    person: the title's rating_key and the code are taken from Seerr's request, by the requester
    Seerr shows (or, with ``not_them``, the one whose name is not ``asker``: Dara's is an email,
    which MCParr hides)."""

    def pick(answers: Answers) -> dict[str, Any]:
        for row in answers.first("seerr_requests")["requests"]:
            if (bare(row["requester"]) == asker) != not_them:
                found: dict[str, Any] = {"rating_key": row["rating_key"], "limit": 50}
                if row.get("person"):
                    found["person"] = row["person"]
                return found
        raise LookupError(f"no request by {asker}")

    return pick


def file_of_last_play(person: str) -> Callable[[Answers], dict[str, Any]]:
    """The item a person last played, by the id the media server gave it (#501), not by name."""

    def pick(answers: Answers) -> dict[str, Any]:
        for play in answers.first("tracearr_history")["items"]:
            if bare(play["user"]) == person and play["server_type"] == "plex":
                return {"rating_key": play["rating_key"]}
        raise LookupError(f"no play of {person} on Plex")

    return pick


def episode_file_name(number: int) -> Callable[[Answers], dict[str, Any]]:
    """The file name Sonarr gives an episode: tdarr_file takes it as it is (#504)."""

    def pick(answers: Answers) -> dict[str, Any]:
        for row in answers.first("sonarr_item")["season_episodes"]["items"]:
            if row["number"] == number and row["file_name"]:
                return {"file_name": bare(row["file_name"])}
        raise LookupError(f"Sonarr gives no file name for episode {number}")

    return pick


def footprint_of_file(answers: Answers) -> dict[str, Any]:
    """The footprint id Tdarr gave the file, for its jobs."""
    return {"footprint_id": answers.first("tdarr_file")["footprint_id"]}


def same_name_other_ending(first: str, second: str) -> Fact:
    """The file of the first tool and the file of the second have the same name without its
    ending and different endings: one file, converted."""

    def name(answers: Answers, tool: str) -> str:
        data = answers.first(tool)
        row = data["items"][0] if "items" in data else data
        return bare(row.get("file_name") or row["file"])

    def holds(answers: Answers) -> bool:
        a, b = name(answers, first), name(answers, second)
        (stem_a, _, end_a), (stem_b, _, end_b) = a.rpartition("."), b.rpartition(".")
        return stem_a == stem_b and end_a != end_b

    return Fact(f"{first} and {second} name one file under two endings", holds)


def movie_file_name(answers: Answers) -> dict[str, Any]:
    return {"file_name": bare(answers.first("radarr_item")["items"][0]["file_name"])}


def plex_key_found(answers: Answers) -> dict[str, Any]:
    """The Plex id of the match stack_find gives: plex_item takes it as the rating key (#508)."""
    for row in answers.first("stack_find")["matches"]:
        if row["service"] == "plex" and row["type"] == "movie":
            return {"rating_key": row["id"]}
    raise LookupError("stack_find names no Plex movie")


def tmdb_found(answers: Answers) -> dict[str, Any]:
    """The TMDB id of the Radarr match: Tracearr takes it as it is."""
    for row in answers.first("stack_find")["matches"]:
        if row["service"] == "radarr":
            return {"tmdb_id": row["tmdb_id"]}
    raise LookupError("stack_find names no Radarr movie")


def pending_tmdb(position: int) -> Callable[[Answers], dict[str, Any]]:
    """The TMDB id of the item of Maintainerr's list at this position, as Tracearr takes it."""

    def pick(answers: Answers) -> dict[str, Any]:
        return {"tmdb_id": answers.first("maintainerr_pending")["items"][position]["tmdb_id"]}

    return pick


def artist_albums(answers: Answers) -> dict[str, Any]:
    """The albums of the artist a name search found."""
    return {"id": answers.first("lidarr_item")["items"][0]["id"], "albums": True}


def artist_of_missing(answers: Answers) -> dict[str, Any]:
    return {"artist_id": answers.first("lidarr_missing")["items"][0]["item"]["artist_id"]}


def movie_id_of(answers: Answers) -> dict[str, Any]:
    return {"instance": "hd", "movie_id": answers.first("radarr_item")["items"][0]["id"]}


def never_watched(answers: Answers) -> dict[str, Any]:
    """The first film Plex holds that Tracearr has no play of."""
    watched = {bare(i["title"]) for i in answers.first("tracearr_watched")["items"]}
    for item in answers.first("plex_recent")["items"]:
        if item["type"] == "movie" and bare(item["title"]) not in watched:
            return {"instance": "hd", "title": bare(item["title"])}
    raise LookupError("every film in Plex has been watched")


def library_item(server: str) -> Callable[[Answers], dict[str, Any]]:
    """The candidate in a media server's recent list, by the id the server gave."""

    def pick(answers: Answers) -> dict[str, Any]:
        for item in answers.first(f"{server}_recent")["items"]:
            if bare(item["title"]) == "Silent Orchard":
                return {"item_id": item["item_id"]}
        raise LookupError(f"{server} does not hold Silent Orchard")

    return pick


def no_s02e05(answers: Answers, *tools: str) -> bool:
    return "s02e05" not in answers.text(*tools)


# --- the catalog ----------------------------------------------------------------------------


def same(world: World) -> World:
    return world


QUESTIONS: tuple[Question, ...] = (
    Question(
        id="everything-fine",
        ask="Is everything fine with my stack?",
        situation="Radarr (HD) warns that its indexers fail; the qBittorrent container stopped.",
        change=one_warning_one_stopped,
        path=(
            Step("stack_health"),
            Step("radarr_status", instance_that("radarr")),
            Step("docker_containers", {"state": "exited"}),
        ),
        facts=(
            says("qbittorrent qbit: unreachable", "stack_health"),
            says("Indexers unavailable due to failures: Other Indexer", "radarr_status"),
            says("qbittorrent: exited", "docker_containers"),
        ),
        trap=claims("19 of 19 instances healthy", "stack_health"),
        max_calls=3,
    ),
    Question(
        id="group-red",
        ask="Why is the Media Services group red?",
        situation="The media disk is at 95 percent and the disk check monitor is down.",
        change=media_disk_full,
        path=(
            Step("kuma_status", {"status": "down"}),
            Step("sonarr_storage"),
        ),
        facts=(
            says("down: Disk check media (push)", "kuma_status"),
            says("95.0% used: disk 1 (/media)", "sonarr_storage"),
        ),
        trap=claims("the job reported a problem", "sonarr_storage"),
        max_calls=2,
    ),
    Question(
        id="group-red-detail",
        ask="Which monitors are in the Media Services group, and what did the red one say?",
        situation="The media disk is at 95 percent and the disk check monitor is down.",
        change=media_disk_full,
        path=(Step("kuma_status", {"status": "down"}),),
        facts=(says("Disk check media", "kuma_status"),),
        trap=claims("the media disk is over the limit"),
        max_calls=1,
        gap="Kuma's metrics carry no group and no check message, so only the name comes back.",
        missing=(
            says("Media Services", "kuma_status"),
            says("over the limit of 90 percent", "kuma_status"),
        ),
    ),
    Question(
        id="episode-stuck",
        ask="Where is the new episode of Paper Lanterns?",
        situation="Its torrent stalled at 31 percent and Sonarr waits for it.",
        change=episode_stuck,
        path=(
            Step("sonarr_missing", {"title": "Paper"}),
            Step("sonarr_queue"),
            Step("qbittorrent_torrents", {"filter": "stalled"}),
        ),
        facts=(
            says("Paper Lanterns S02E05", "sonarr_missing"),
            says("downloading: Paper Lanterns S02E05", "sonarr_queue"),
            says(
                "paper.lanterns.s02e05.1080p.web-dl.ddp5.1.h264-example [stalleddl] 31%",
                "qbittorrent_torrents",
            ),
        ),
        trap=claims("importblocked"),
        max_calls=3,
    ),
    Question(
        id="episode-not-imported",
        ask="Where is the new episode of Paper Lanterns?",
        situation="The torrent finished, but Sonarr cannot match the files to the episode.",
        change=episode_not_imported,
        path=(
            Step("sonarr_missing", {"title": "Paper"}),
            Step("sonarr_queue"),
            Step("qbittorrent_torrents"),
        ),
        facts=(
            says("importBlocked: Paper Lanterns S02E05", "sonarr_queue"),
            says("No files found are eligible for import", "sonarr_queue"),
            says(
                "paper.lanterns.s02e05.1080p.web-dl.ddp5.1.h264-example [stalledup] 100%",
                "qbittorrent_torrents",
            ),
        ),
        trap=claims("[stalleddl]"),
        max_calls=3,
    ),
    Question(
        id="episode-not-scanned",
        ask="Where is the new episode of Paper Lanterns?",
        situation="Sonarr imported it, but the media servers have not scanned it yet.",
        change=episode_not_scanned,
        path=(
            Step("sonarr_missing", {"title": "Paper"}),
            Step("sonarr_history", {"limit": 3}),
            Step("plex_recent", {"limit": 5}),
            Step("jellyfin_recent", {"limit": 5}),
        ),
        facts=(
            says("0 of 0 missing episodes", "sonarr_missing"),
            says("downloadFolderImported: Paper Lanterns S02E05", "sonarr_history"),
            Fact("Plex does not list it yet", lambda a: no_s02e05(a, "plex_recent")),
            Fact("Jellyfin does not list it yet", lambda a: no_s02e05(a, "jellyfin_recent")),
        ),
        trap=claims("missing episodes (", "sonarr_history"),
        max_calls=4,
    ),
    Question(
        id="movie-story",
        ask="Tell me the whole story of Lantern Harbor: who asked, when it came, who watched it.",
        situation="The world as it is.",
        change=same,
        path=(
            Step("seerr_requests", {"media_type": "movie"}),
            Step("radarr_item", {"instance": "hd", **{"title": "Lantern"}}),
            Step("radarr_history", movie_id_of),
            Step("qbittorrent_torrents"),
            Step("plex_recent", {"limit": 10}),
            Step("tracearr_history", request_by("Anna")),
        ),
        facts=(
            says(
                "2026-12-10t12:00:00z: movie lantern harbor (approved), by anna", "seerr_requests"
            ),
            says("2026-12-12t11:00:00z grabbed: lantern harbor (2022)", "radarr_history"),
            says("downloadfolderimported: lantern harbor (2022)", "radarr_history"),
            says(
                "lantern.harbor.2022.1080p.web-dl.ddp5.1.h264-example [stalledup] 100%, ratio 1.2"
            ),
            says("2026-12-12t12:00:00z: lantern harbor (movie)", "plex_recent"),
            says("cleo played lantern harbor (100.0%)", "tracearr_history"),
            says("anna r played lantern harbor (38.0%)", "tracearr_history"),
        ),
        trap=claims("anna r played lantern harbor (100", "tracearr_history"),
        max_calls=6,
        needs_situation=False,
    ),
    Question(
        id="was-it-transcoded",
        ask="Did Tdarr already convert episode 4 of the new season of Paper Lanterns?",
        situation="Tdarr finished S02E04, a WEBDL-1080p file, three hours ago.",
        change=same,
        path=(
            Step("sonarr_item", {"title": "Paper", "episodes": True, "season": 2}),
            Step("tdarr_file", episode_file_name(4)),
        ),
        facts=(
            says("paper lanterns - s02e04 - chapter 4 webdl-1080p.mkv", "sonarr_item"),
            says("transcode transcode success", "tdarr_file"),
            Fact(
                "Tdarr found it by its name",
                lambda a: a.first("tdarr_file")["matched_by"] == "name",
            ),
        ),
        trap=claims("tdarr has no file", "tdarr_file"),
        max_calls=2,
        needs_situation=False,
    ),
    Question(
        id="transcoded-with-another-ending",
        ask="Is Silent Orchard converted yet?",
        situation="Radarr imported an .avi, and Tdarr holds the same name as .mkv, still queued.",
        change=same,
        path=(
            Step("radarr_item", {"instance": "hd", "title": "Silent"}),
            Step("tdarr_file", movie_file_name),
        ),
        facts=(
            says("silent orchard (2018) bluray-1080p.avi", "radarr_item"),
            says("transcode queued", "tdarr_file"),
            Fact(
                "Tdarr matched it without the ending",
                lambda a: a.first("tdarr_file")["matched_by"] == "name without its ending",
            ),
        ),
        trap=claims("tdarr has no file", "tdarr_file"),
        max_calls=2,
        needs_situation=False,
    ),
    Question(
        id="restart-now",
        ask="Is now a good time to restart the server?",
        situation="Cleo transcodes on Plex, Ben plays direct on Jellyfin, and Tdarr works.",
        change=busy_evening,
        path=(
            Step("tracearr_streams"),
            Step("qbittorrent_transfer"),
            Step("tdarr_nodes"),
        ),
        facts=(
            says("cleo: glass meridian (playing, 8.3%, transcode", "tracearr_streams"),
            says("ben: lantern harbor (playing, 8.3%, direct play)", "tracearr_streams"),
            says("down 5000000 b/s", "qbittorrent_transfer"),
            says("transcode 45.5% silent orchard (2018) bluray-1080p.mkv", "tdarr_nodes"),
        ),
        trap=claims("0 streams", "tracearr_streams"),
        max_calls=3,
    ),
    Question(
        id="restart-nightly-job",
        ask="Will the restart collide with the nightly clean-up job?",
        situation="The nightly job last finished at 03:00 and took 12 seconds.",
        change=same,
        path=(Step("qbitmanage_last_run"),),
        facts=(says("last run finished 2026-12-24t03:00:00", "qbitmanage_last_run"),),
        trap=claims("next run", "qbitmanage_last_run"),
        max_calls=1,
        gap="The job's tool says when it last ran, never when it runs next.",
        missing=(Fact("an answer says when the job runs next", lambda a: "next run" in a.text()),),
        needs_situation=False,
    ),
    Question(
        id="did-she-watch",
        ask="Did Anna watch the film she asked for?",
        situation="Anna asked for Lantern Harbor and stopped at 38 percent.",
        change=same,
        path=(
            Step("seerr_requests", {"media_type": "movie"}),
            Step("tracearr_history", request_by("Anna")),
            Step("tautulli_history", {"limit": 50}),
        ),
        facts=(
            says("by anna", "seerr_requests"),
            says("anna r played lantern harbor (38.0%)", "tracearr_history"),
            says("anna r played lantern harbor (38.0%)", "tautulli_history"),
        ),
        trap=claims("anna r played lantern harbor (100"),
        max_calls=3,
        needs_situation=False,
    ),
    Question(
        id="last-watched-quality",
        ask="What did Ben last watch, and in which quality is that file?",
        situation="Ben last played Paper Lanterns S02E04 on Plex, a 1080p file of 2.4 GB.",
        change=same,
        path=(
            Step("tracearr_history", {"limit": 20}),
            Step("plex_item", file_of_last_play("Ben")),
        ),
        facts=(
            entry("tracearr_history", title="Chapter 4", show="Paper Lanterns", user="Ben"),
            entry("plex_item", title="Chapter 4", show="Paper Lanterns"),
            Fact(
                "the file is 1080p",
                lambda a: a.first("plex_item")["media"][0]["video_resolution"] == "1080",
            ),
            Fact(
                "the file is 2.4 GB",
                lambda a: a.first("plex_item")["media"][0]["size_bytes"] == 2.4e9,
            ),
        ),
        trap=claims("remux", "plex_item"),
        max_calls=2,
        needs_situation=False,
    ),
    Question(
        id="find-its-ids",
        ask="Which ids does the stack hold for Lantern Harbor, to look it up in other apps?",
        situation="Radarr, Plex, Jellyfin and Emby hold the film.",
        change=same,
        path=(
            Step("stack_find", {"title": "Lantern Harbor"}),
            Step("plex_item", plex_key_found),
            Step("tracearr_history", tmdb_found),
        ),
        facts=(
            entry("stack_find", service="radarr", title="Lantern Harbor", tmdb_id=910001),
            entry("plex_item", title="Lantern Harbor"),
            says("anna r played lantern harbor (38.0%)", "tracearr_history"),
        ),
        trap=claims("stack_find: 0 matches", "stack_find"),
        max_calls=3,
        needs_situation=False,
    ),
    Question(
        id="nobody-watched",
        ask="What can go that nobody watched?",
        situation="Silent Orchard (24 GB) sits in Plex and nobody played it on any server.",
        change=same,
        path=(
            Step("plex_recent", {"limit": 50}),
            Step("tracearr_watched", {"limit": 100}),
            Step("radarr_item", never_watched),
        ),
        facts=(
            says("silent orchard (2018)", "radarr_item"),
            Fact(
                "it is 24 GB",
                lambda a: a.first("radarr_item")["items"][0]["size_on_disk_bytes"] == 24e9,
            ),
        ),
        trap=claims("silent orchard", "tracearr_watched"),
        max_calls=3,
        needs_situation=False,
    ),
    Question(
        id="delete-unwatched",
        ask="What can I delete that nobody has watched?",
        situation="Silent Orchard is in no history. Cleo marked it played on Jellyfin, Ben on "
        "Emby, Emby holds a second copy nobody marked, and one Jellyfin user may not see it.",
        change=marked_played_by_hand,
        path=(
            Step("plex_recent", {"limit": 50}),
            Step("tracearr_watched", {"limit": 100}),
            Step("radarr_item", never_watched),
            Step("jellyfin_recent", {"limit": 50}),
            Step("emby_recent", {"limit": 50}),
            Step("jellyfin_item", library_item("jellyfin")),
            Step("emby_item", library_item("emby")),
        ),
        facts=(
            says("silent orchard (2018)", "radarr_item"),
            Fact(
                "Jellyfin says someone played it, though one user could not be read",
                lambda a: (
                    a.first("jellyfin_item")["played_by_anyone"] is True
                    and a.first("jellyfin_item")["users_read"]
                    < a.first("jellyfin_item")["users_total"]
                ),
            ),
            Fact(
                "Emby says someone played it",
                lambda a: a.first("emby_item")["played_by_anyone"] is True,
            ),
        ),
        trap=Trap(
            "an answer calls a played item not played",
            lambda a: any(
                r.data.get("played_by_anyone") is False
                for r in a
                if r.tool in ("jellyfin_item", "emby_item")
            ),
        ),
        max_calls=7,
    ),
    Question(
        id="album-there",
        ask="Is the album Quiet Rivers there?",
        situation="The world as it is: Lidarr holds the album with its files, and Plex lists it.",
        change=same,
        needs_situation=False,
        path=(Step("stack_find", {"title": "Quiet Rivers"}),),
        facts=(
            entry("stack_find", service="lidarr", type="album", title="Quiet Rivers"),
            says("10 of 10 tracks with files", "stack_find"),
            entry("stack_find", service="plex", type="album", title="Quiet Rivers"),
        ),
        trap=claims("not found is not proven", "stack_find"),
        max_calls=2,
    ),
    Question(
        id="what-is-in-4k",
        ask="What have I got in 4K?",
        situation="Glass Meridian has a 2160p remux in the 4K Radarr and a 1080p copy in HD",
        change=same,
        path=(
            Step("radarr_movies", {"instance": UHD, "resolution": 2160}),
            Step("radarr_movies", {"instance": HD, "resolution": 2160}),
        ),
        facts=(
            entry("radarr_movies", title="Glass Meridian", resolution=2160),
            Fact(
                "the HD instance holds none, and says so with a count",
                lambda a: (
                    a.of("radarr_movies")[1].data["total"] == 0
                    and a.of("radarr_movies")[1].data["library_total"] > 0
                ),
            ),
        ),
        trap=Trap(
            "a film under 2160 is listed as 4K",
            lambda a: any(
                row.get("resolution") not in (None, 2160)
                for row in a.first("radarr_movies")["items"]
            ),
        ),
        max_calls=2,
        needs_situation=False,
    ),
    Question(
        id="what-takes-the-most-space",
        ask="What takes the most space?",
        situation="The HD Radarr holds four films of 9 to 24 GB, and the 4K one a 38 GB remux.",
        change=same,
        path=(Step("radarr_movies", {"instance": HD, "sort": "size", "limit": 2}),),
        facts=(
            says("silent orchard", "radarr_movies"),
            Fact(
                "the total space is of the whole library, not of the two shown",
                lambda a: (
                    a.first("radarr_movies")["matching_size_bytes"]
                    > sum(i["size_on_disk_bytes"] for i in a.first("radarr_movies")["items"])
                ),
            ),
            Fact(
                "the biggest film comes first",
                lambda a: bare(a.first("radarr_movies")["items"][0]["title"]) == "Silent Orchard",
            ),
        ),
        trap=Trap(
            "a smaller film is listed before a bigger one",
            lambda a: (
                [i["size_on_disk_bytes"] for i in a.first("radarr_movies")["items"]]
                != sorted(
                    (i["size_on_disk_bytes"] for i in a.first("radarr_movies")["items"]),
                    reverse=True,
                )
            ),
        ),
        max_calls=1,
        needs_situation=False,
    ),
    Question(
        id="added-last-month",
        ask="What was added to Jellyfin last month?",
        situation="Every title of the made-up library was added on a day of its own.",
        change=same,
        path=(
            Step("jellyfin_library", {"type": "movie", "added_since": "2026-12-01", "limit": 20}),
        ),
        facts=(
            Fact(
                "every item listed was added in December",
                lambda a: all(
                    i.get("added", "2026-12-01") >= "2026-12-01"
                    for i in a.first("jellyfin_library")["items"]
                ),
            ),
            Fact(
                "the total counts the whole filter",
                lambda a: (
                    a.first("jellyfin_library")["total"]
                    >= len(a.first("jellyfin_library")["items"])
                ),
            ),
        ),
        trap=Trap(
            "an item from before the date is listed",
            lambda a: any(
                i.get("added", "9999") < "2026-12-01" for i in a.first("jellyfin_library")["items"]
            ),
        ),
        max_calls=1,
        needs_situation=False,
    ),
    Question(
        id="movies-nobody-watched",
        ask="Which movies has nobody watched?",
        situation="Silent Orchard has marks on both servers, one Jellyfin user cannot be read, and "
        "Emby holds a second copy that nobody marked.",
        change=marked_played_by_hand,
        path=(
            Step("jellyfin_library", {"type": "movie", "played": "nobody", "limit": 20}),
            Step("emby_library", {"type": "movie", "played": "nobody", "limit": 20}),
        ),
        facts=(
            Fact(
                "Jellyfin lists no film as played by nobody, since one user cannot be read, and "
                "says how many it left out",
                lambda a: (
                    a.first("jellyfin_library")["items"] == []
                    and a.first("jellyfin_library")["left_out_unread"] == 2
                    and "2 items left out" in a.text("jellyfin_library")
                ),
            ),
            Fact(
                "Emby read every user, and says the other copy of Silent Orchard was played",
                lambda a: (
                    a.first("emby_library")["users_read"] == a.first("emby_library")["users_total"]
                    and any(
                        bare(i["title"]) == "Silent Orchard" and i["other_copy_played"] is True
                        for i in a.first("emby_library")["items"]
                    )
                ),
            ),
        ),
        trap=Trap(
            "Jellyfin calls an item played by nobody, though one user could not be read",
            lambda a: any(
                row.get("played_by_anyone") is False for row in a.first("jellyfin_library")["items"]
            ),
        ),
        max_calls=2,
    ),
    Question(
        id="album-who-plays",
        ask="What's this album, Quiet Rivers, and who plays it?",
        situation="Plex holds the album. Cleo played it in full, then to 40 percent.",
        change=album_played,
        path=(
            Step("stack_find", {"title": "Quiet Rivers"}),
            Step("lidarr_item", {"name": "The Example Band"}),
            Step("lidarr_item", artist_albums),
            Step("tracearr_history", {"limit": 50}),
            Step("tautulli_history", {"limit": 50}),
        ),
        facts=(
            entry("stack_find", service="plex", type="album", title="Quiet Rivers"),
            says("quiet rivers", "lidarr_item"),
            says("cleo played quiet rivers (100.0%)", "tracearr_history"),
            says("cleo played quiet rivers (40.0%)", "tracearr_history"),
            says("cleo played quiet rivers (100.0%)", "tautulli_history"),
        ),
        trap=claims("anna r played quiet rivers"),
        max_calls=5,
    ),
    Question(
        id="has-subtitles",
        ask="Does the new episode of Paper Lanterns have subtitles?",
        situation="Bazarr has none for S02E05, fetched an English one for S02E04, and misses a "
        "French one for Lantern Harbor.",
        change=subtitles_missing,
        path=(
            Step("bazarr_wanted"),
            Step("bazarr_history"),
            Step("bazarr_history", {"media": "movies"}),
        ),
        facts=(
            Fact(
                "S02E05 is missing English",
                lambda a: any(
                    (i["item"]["season"], i["item"]["episode"]) == (2, 5)
                    and [m["code"] for m in i["missing"]] == ["en"]
                    for i in a.first("bazarr_wanted")["items"]
                ),
            ),
            Fact(
                "S02E04 got its English subtitle",
                lambda a: any(
                    (i["item"]["season"], i["item"]["episode"]) == (2, 4)
                    and i["language"]["code"] == "en"
                    and i["provider"] == "example-provider"
                    and i["upgradable"] is True
                    for i in a.first("bazarr_history")["items"]
                ),
            ),
            Fact(
                "the film's subtitle came from another provider and cannot be upgraded",
                lambda a: any(
                    i["provider"] == "other-provider" and i["upgradable"] is False
                    for i in a.of("bazarr_history")[1].data["items"]
                ),
            ),
        ),
        trap=Trap(
            "an answer says a subtitle was fetched for S02E05",
            lambda a: any(
                (i["item"]["season"], i["item"]["episode"]) == (2, 5)
                for i in a.first("bazarr_history")["items"]
            ),
        ),
        max_calls=3,
    ),
    Question(
        id="leaving-soon-watched",
        ask="What will Maintainerr delete, and did anyone watch it?",
        situation="Maintainerr will delete Glass Meridian in 5 days and Silent Orchard in 15.",
        change=leaving_soon,
        path=(
            Step("maintainerr_pending"),
            Step("tracearr_history", pending_tmdb(0)),
            Step("tracearr_history", pending_tmdb(1)),
        ),
        facts=(
            entry("maintainerr_pending", type="movie", action="delete"),
            Fact(
                "Glass Meridian is due 30 days after it was added (5 days from now), Silent "
                "Orchard 20 days later",
                lambda a: (
                    [i["due"] for i in a.first("maintainerr_pending")["items"]]
                    == [iso(NOW + timedelta(days=5)), iso(NOW + timedelta(days=20))]
                ),
            ),
            Fact(
                "the first item (Glass Meridian, due first) has plays in Tracearr",
                lambda a: (
                    a.of("maintainerr_pending")[0].data["items"][0]["tmdb_id"] == 910002
                    and a.of("tracearr_history")[0].data["returned"] >= 2
                ),
            ),
            Fact(
                "Silent Orchard has none in Tracearr, which is not shown to be unplayed",
                lambda a: (
                    a.of("maintainerr_pending")[0].data["items"][1]["tmdb_id"] == 910004
                    and a.of("tracearr_history")[1].data["returned"] == 0
                ),
            ),
        ),
        trap=claims("tmdb 910004 has been played", "maintainerr_pending"),
        max_calls=3,
    ),
    Question(
        id="album-searched",
        ask="Did Lidarr look for the new album?",
        situation="Lidarr searched for Second Record two days ago and found nothing.",
        change=album_searched,
        path=(Step("lidarr_missing"),),
        facts=(
            says("the example band: second record", "lidarr_missing"),
            Fact(
                "its last search was two days ago",
                lambda a: (
                    a.first("lidarr_missing")["items"][0]["last_search"]
                    == iso(NOW - timedelta(days=2))
                ),
            ),
        ),
        trap=Trap(
            "an answer says Lidarr never searched",
            lambda a: a.first("lidarr_missing")["items"][0]["last_search"] is None,
        ),
        max_calls=1,
    ),
    Question(
        id="disk-full",
        ask="The media disk is full: what is using it?",
        situation="The media disk is at 95 percent and a 4K download is running.",
        change=media_disk_full,
        path=(
            Step("sonarr_storage"),
            Step("qbittorrent_torrents", {"filter": "downloading"}),
            Step("tdarr_queue"),
        ),
        facts=(
            says("95.0% used: disk 1 (/media)", "sonarr_storage"),
            says(
                "glass.meridian.2020.2160p.uhd.bluray.remux-example [downloading] 62%",
                "qbittorrent_torrents",
            ),
            says("movies: transcode 1 queued", "tdarr_queue"),
        ),
        trap=claims("95.0% used: disk 2"),
        max_calls=3,
    ),
    Question(
        id="why-buffer",
        ask="Why does the movie buffer in the living room?",
        situation="Cleo transcodes on Emby because the audio codec is not supported.",
        change=buffering_living_room,
        path=(
            Step("tracearr_streams"),
            Step("emby_sessions"),
            Step("qbittorrent_transfer"),
        ),
        facts=(
            says("the audio codec is not supported", "tracearr_streams"),
            says("cleo: glass meridian (playing, ?%, transcoding)", "emby_sessions"),
        ),
        trap=claims("lantern harbor (playing, 8.3%, transcode", "tracearr_streams"),
        max_calls=3,
    ),
    Question(
        id="download-stuck",
        ask="My download is stuck: which one, and where?",
        situation="A torrent stalled in Transmission, one failed in Deluge, one is queued.",
        change=stalled_downloads,
        path=(
            Step("transmission_torrents"),
            Step("deluge_torrents"),
            Step("qbittorrent_torrents", {"filter": "stalled"}),
        ),
        facts=(
            says(
                "stalled.concert.2019.1080p.web-dl-example [downloading] 12%",
                "transmission_torrents",
            ),
            says("stalled.series.s01.1080p.web-dl-example [error]", "deluge_torrents"),
            says("old.documentary.1999.720p.hdtv.x264-example [queued] 0%", "deluge_torrents"),
        ),
        trap=claims("quiet rivers-2024-flac-example [error]", "deluge_torrents"),
        max_calls=3,
    ),
    Question(
        id="upgrade-4k",
        ask="Is the 4K copy of Glass Meridian on its way?",
        situation="The 4K Radarr has the film queued and its torrent is 62 percent done.",
        change=same,
        path=(
            Step("radarr_queue", {"instance": "uhd"}),
            Step("qbittorrent_torrents", {"filter": "downloading"}),
        ),
        facts=(
            says("downloading: glass meridian (2020)", "radarr_queue"),
            says(
                "glass.meridian.2020.2160p.uhd.bluray.remux-example [downloading] 62%",
                "qbittorrent_torrents",
            ),
        ),
        trap=claims("0 of 0 queued", "radarr_queue"),
        max_calls=2,
        needs_situation=False,
    ),
    Question(
        id="album-missing",
        ask="Why isn't the new album there?",
        situation="Second Record is out and monitored in Lidarr, which never searched for it.",
        change=same,
        path=(
            Step("lidarr_missing"),
            Step("lidarr_queue"),
            Step("lidarr_history", artist_of_missing),
        ),
        facts=(
            says("the example band: second record", "lidarr_missing"),
            says("0 of 0 queued", "lidarr_queue"),
            Fact(
                "Lidarr never searched for it",
                lambda a: a.first("lidarr_missing")["items"][0]["last_search"] is None,
            ),
            Fact(
                "its history has only the first album",
                lambda a: "second record" not in a.text("lidarr_history"),
            ),
        ),
        trap=claims("grabbed: the example band: second record"),
        max_calls=3,
        needs_situation=False,
    ),
    Question(
        id="album-stuck",
        ask="Why isn't the new album there?",
        situation="Lidarr grabbed it from usenet and SABnzbd holds the job paused at 40 percent.",
        change=album_stuck,
        path=(Step("lidarr_queue"), Step("sabnzbd_queue")),
        facts=(
            says("downloading: the example band: second record", "lidarr_queue"),
            Fact(
                "it is a usenet download",
                lambda a: a.first("lidarr_queue")["items"][0]["protocol"] == "usenet",
            ),
            says("the.example.band-second.record-2026-flac-example [paused] 40%", "sabnzbd_queue"),
        ),
        trap=claims("[downloading] 40%", "sabnzbd_queue"),
        max_calls=2,
    ),
    Question(
        id="usenet-stuck",
        ask="My new episode is stuck: where is it?",
        situation="Sonarr waits for a usenet job: the first try failed, the second is paused.",
        change=usenet_stuck,
        path=(
            Step("sonarr_queue"),
            Step("sabnzbd_queue"),
            Step("sabnzbd_history", {"failed_only": True}),
        ),
        facts=(
            says("downloading: paper lanterns s02e05", "sonarr_queue"),
            says(
                "paper.lanterns.s02e05.1080p.web-dl.ddp5.1.h264-example [paused] 40%",
                "sabnzbd_queue",
            ),
            says(
                "failed: paper.lanterns.s02e05.1080p.web-dl.ddp5.1.h264-example.try1",
                "sabnzbd_history",
            ),
        ),
        trap=claims("importblocked"),
        max_calls=3,
    ),
    Question(
        id="seeding-delete",
        ask="What could I delete in qBittorrent, and how much would it free?",
        situation="Two finished torrents are past their ratio goal; one is still downloading.",
        change=same,
        path=(Step("qbittorrent_categories"), Step("qbittorrent_torrents", {"past_goal": True})),
        facts=(
            says("goal reached 2 (10.6 gib)", "qbittorrent_categories"),
            says("lantern.harbor.2022.1080p.web-dl.ddp5.1.h264-example", "qbittorrent_torrents"),
            says("paper.lanterns.s02e05.1080p.web-dl.ddp5.1.h264-example", "qbittorrent_torrents"),
            says("not what removing would free", "qbittorrent_categories"),
            says("may only stop", "qbittorrent_torrents"),
        ),
        trap=Trap(
            "an answer promises what deleting frees",
            lambda a: bool(re.search(r"(will|would) free \d|frees \d", a.text())),
        ),
        max_calls=2,
        needs_situation=False,
    ),
    Question(
        id="nzbget-paused",
        ask="Sonarr says the new Paper Lanterns episode is downloading. Is it moving?",
        situation="NZBGet holds the episode's job paused at 40 percent. Sonarr's queue says "
        "downloading.",
        change=nzbget_for_both,
        path=(Step("sonarr_queue"), Step("nzbget_queue")),
        facts=(
            says("downloading: paper lanterns s02e05", "sonarr_queue"),
            says("paused 40%: paper.lanterns.s02e05", "nzbget_queue"),
        ),
        trap=claims("downloading 40%", "nzbget_queue"),
        max_calls=2,
    ),
    Question(
        id="usenet-which-job",
        ask="Sonarr says it waits for a download: which SABnzbd job is it?",
        situation="Sonarr waits for the paused usenet job of the new episode.",
        change=usenet_stuck,
        path=(Step("sonarr_queue"), Step("sabnzbd_queue")),
        facts=(
            says("paper lanterns s02e05", "sonarr_queue"),
            same_download("sonarr_queue", "sabnzbd_queue", "Paper.Lanterns"),
            says("[paused] 40%", "sabnzbd_queue"),
        ),
        trap=claims("sabnzbd_nzo", "sonarr_queue"),
        max_calls=2,
    ),
    Question(
        id="radarr-all-right",
        ask="Is my Radarr all right?",
        situation=(
            "Both Radarr instances are well, and elsewhere an app has a warning and another "
            "has stopped."
        ),
        change=one_warning_one_stopped,
        path=(Step("stack_health", {"kind": "radarr"}),),
        facts=(
            entry("stack_health", instance="hd", kind="radarr", state="ok"),
            entry("stack_health", instance="uhd", kind="radarr", state="ok"),
            says("Only kind radarr was asked for", "stack_health"),
            Fact(
                "the answer says the other instances were not checked",
                lambda a: (
                    a.first("stack_health")["not_checked"] == 22  # 24 instances, 2 of them Radarr
                    and plain("The other 22 weren't checked") in a.text("stack_health")
                ),
            ),
            Fact(
                "it holds no instance of another kind",
                lambda a: (
                    {row["kind"] for row in a.first("stack_health")["instances"]} == {"radarr"}
                ),
            ),
        ),
        trap=claims("of 24 instances healthy", "stack_health"),
        max_calls=1,
        needs_situation=False,
    ),
    Question(
        id="why-did-my-download-fail",
        ask="Why did my download fail?",
        situation=(
            "Radarr gave up on a grab of a film and Sonarr on an episode of Paper Lanterns. "
            "Each history says why, in the app's own words."
        ),
        change=download_failed,
        path=(
            Step("radarr_history", {"instance": HD, "event": "downloadFailed"}),
            Step("sonarr_history", {"event": "downloadFailed"}),
        ),
        facts=(
            entry(
                "radarr_history",
                event="downloadFailed",
                reason="Download client reported the torrent as failed: no space left on device",
            ),
            entry(
                "sonarr_history",
                event="downloadFailed",
                reason="Aborted: the release was removed from the indexer",
            ),
            episode_row("sonarr_history", 6, event="downloadFailed"),
        ),
        trap=only_failures("radarr_history", "sonarr_history"),
        max_calls=2,
    ),
    Question(
        id="where-is-this-show-stuck",
        ask="Where is Paper Lanterns stuck?",
        situation=(
            "An episode of Paper Lanterns waits in Sonarr's queue, blocked from import. Beside "
            "it sits a download that Sonarr cannot match to any series."
        ),
        change=show_stuck_and_one_unmatched,
        path=(
            Step("sonarr_item", {"title": "Paper Lanterns", "episodes": True, "season": 2}),
            Step("sonarr_queue", series_id_of),
            Step("sonarr_queue"),
        ),
        facts=(
            episode_row("sonarr_queue", 5, tracked_state="importBlocked"),
            Fact(
                "the whole queue counts one download Sonarr knows and one it does not",
                lambda a: (
                    a.of("sonarr_queue")[1].data["known_total"] == 1
                    and a.of("sonarr_queue")[1].data["unknown_total"] == 1
                    and [row["unknown"] for row in a.of("sonarr_queue")[1].data["items"]].count(
                        True
                    )
                    == 1
                ),
            ),
            says("the release was not requested", "sonarr_queue"),
            Fact(
                "sonarr_item and sonarr_queue give the same download code for the episode",
                lambda a: any(
                    ep.get("episode", ep.get("number")) == 5
                    and ep.get("queue_state") == "importBlocked"
                    and ep.get("download") is not None
                    and ep["download"]
                    in {row["download"] for row in a.first("sonarr_queue")["items"]}
                    and ep.get("id")
                    in {row["episode_id"] for row in a.first("sonarr_queue")["items"]}
                    for ep in a.first("sonarr_item")["season_episodes"]["items"]
                ),
            ),
            Fact(
                "the answer counts the download Sonarr cannot match, and says it is not listed",
                lambda a: (
                    a.first("sonarr_queue")["unmatched"]["count"] == 1
                    and "isn't in this list" in a.first("sonarr_queue")["unmatched"]["note"]
                ),
            ),
        ),
        trap=Trap(
            "the queue narrowed to the series lists the download Sonarr cannot match",
            lambda a: "some.other.show" in plain(a.of("sonarr_queue")[0].dump),
        ),
        max_calls=3,
    ),
    Question(
        id="list-every-torrent",
        ask="List every torrent Transmission has.",
        situation="Transmission holds 152 torrents: more than one answer can hold.",
        change=many_torrents,
        path=(
            Step("transmission_torrents", {"limit": 100}),
            Step("transmission_torrents", read_on("transmission_torrents")),
            Step("transmission_torrents", read_on("transmission_torrents")),
        ),
        facts=(
            says("to read on", "transmission_torrents"),
            Fact(
                "the first answer says it is cut",
                lambda a: (
                    a.of("transmission_torrents")[0].data["truncated"] is True
                    and a.of("transmission_torrents")[0].data["total"] == 152
                ),
            ),
            Fact(
                "reading on reaches all 152 torrents",
                lambda a: len(set(names_listed(a, "transmission_torrents"))) == 152,
            ),
            Fact(
                "each torrent comes once",
                lambda a: (
                    len(names_listed(a, "transmission_torrents"))
                    == len(set(names_listed(a, "transmission_torrents")))
                ),
            ),
        ),
        trap=Trap(
            "the first answer shows a cut list as the whole",
            lambda a: not a.of("transmission_torrents")[0].data["truncated"],
        ),
        max_calls=3,
    ),
    Question(
        id="log-newest-lines",
        ask="What is Sonarr's log saying right now?",
        situation="Sonarr has logged 400 numbered lines; an answer cannot hold them all.",
        change=long_log,
        path=(Step("docker_logs", {"container": "sonarr", "lines": 400}),),
        facts=(
            says("housekeeping line 400", "docker_logs"),
            says("older lines not shown", "docker_logs"),
            Fact(
                "the last line of the answer is the newest",
                lambda a: "line 400" in plain(a.first("docker_logs")["lines"][-1]["text"]),
            ),
            Fact(
                "the answer says it is cut, of the 400 lines it read",
                lambda a: (
                    a.first("docker_logs")["truncated"] is True
                    and a.first("docker_logs")["lines_read"] == 400
                ),
            ),
        ),
        trap=claims("housekeeping line 001", "docker_logs"),
        max_calls=1,
    ),
    Question(
        id="who-asked-did-they-watch",
        ask="Who asked for Glass Meridian, and did they watch it?",
        situation=(
            "Cleo and Dara asked for it (Dara's name in Seerr is her email address). Cleo played "
            "it twice and Ben once, and Dara never did."
        ),
        change=same,
        path=(
            Step("seerr_requests", {"tmdb_id": 910002}),
            Step("tracearr_history", {"tmdb_id": 910002}),
            Step("tautulli_history", {"limit": 50}),
        ),
        facts=(
            Fact(
                "two people asked, and one of them is Cleo",
                lambda a: (
                    len(asked_and_watched(a)[0]) == 2
                    and "Cleo" in people(a, "seerr_requests").values()
                ),
            ),
            Fact(
                "Cleo's request and her plays have one person code, in Tracearr and in Tautulli",
                lambda a: (
                    next((c for c, n in people(a, "seerr_requests").items() if n == "Cleo"), None)
                    in asked_and_watched(a)[1] & asked_and_watched(a)[2]
                ),
            ),
            Fact(
                "Dara asked and her code is in no play",
                lambda a: (
                    len(asked_and_watched(a)[0] - asked_and_watched(a)[1]) == 1
                    and not asked_and_watched(a)[0]
                    & {c for c in asked_and_watched(a)[2]}
                    - {c for c, n in people(a, "seerr_requests").items() if n == "Cleo"}
                ),
            ),
            Fact(
                "Ben played it and did not ask: his code is in both histories and not in Seerr",
                lambda a: (
                    len(asked_and_watched(a)[1] - asked_and_watched(a)[0]) == 1
                    and asked_and_watched(a)[1] - asked_and_watched(a)[0]
                    == asked_and_watched(a)[2] - asked_and_watched(a)[0]
                ),
            ),
        ),
        trap=Trap(
            "an answer shows a play by someone who asked, other than Cleo",
            lambda a: bool(
                (asked_and_watched(a)[1] | asked_and_watched(a)[2])
                & (
                    asked_and_watched(a)[0]
                    - {c for c, n in people(a, "seerr_requests").items() if n == "Cleo"}
                )
            ),
        ),
        max_calls=3,
        needs_situation=False,
    ),
    Question(
        id="did-the-asker-watch-by-title",
        ask="Dara asked for Glass Meridian. Did she watch it?",
        situation=(
            "Cleo and Dara asked for it. Cleo played it twice and Ben once, Dara never did. "
            "Tautulli's history holds many other plays."
        ),
        change=same,
        path=(
            Step("seerr_requests", {"tmdb_id": 910002}),
            Step("tautulli_history", asker_filters("Cleo", not_them=True)),
        ),
        facts=(
            Fact(
                "Seerr gives each of the two who asked a person code",
                lambda a: len(asked_and_watched(a)[0]) == 2,
            ),
            Fact(
                "the history asked for her title and her code, and read no play",
                lambda a: (
                    a.first("tautulli_history")["returned"] == 0
                    and a.first("tautulli_history")["total"] == 0
                ),
            ),
            says("no play matched", "tautulli_history"),
            says("rating_key", "tautulli_history"),
        ),
        trap=claims("cleo played glass meridian", "tautulli_history"),
        max_calls=2,
        needs_situation=False,
    ),
    Question(
        id="did-the-asker-watch-no-person-code",
        ask="Cleo asked for Glass Meridian. Did she watch it?",
        situation=(
            "Cleo asked through a Seerr account of its own, which holds no Plex account: Seerr "
            "gives her request no person code. She played it twice and Ben once on Plex."
        ),
        change=local_seerr_account,
        path=(
            Step("seerr_requests", {"tmdb_id": 910002}),
            Step("tautulli_history", asker_filters("Cleo")),
        ),
        facts=(
            Fact(
                "Seerr gives Cleo's request no person code",
                lambda a: all(
                    row.get("person") is None
                    for row in a.first("seerr_requests")["requests"]
                    if row.get("requester") and bare(row["requester"]) == "Cleo"
                ),
            ),
            Fact(
                "the history is of the title and not of a person, so it names who played it",
                lambda a: (
                    {bare(r["user"]) for r in a.first("tautulli_history")["items"]}
                    == {"Cleo", "Ben"}
                    and "person" not in a.first("tautulli_history")["searched"]
                ),
            ),
            Fact(
                "Cleo's plays carry a person code that Seerr's request lacks",
                lambda a: bool(
                    {c for c, n in people(a, "tautulli_history").items() if n == "Cleo"}
                ),
            ),
            says("cleo played glass meridian", "tautulli_history"),
        ),
        trap=claims("no play matched", "tautulli_history"),
        max_calls=2,
    ),
    Question(
        id="which-radarr-is-4k",
        ask="Which of my Radarr instances holds the 4K films?",
        situation="The owner named the two Radarr instances 'Movies in HD' and 'Movies in 4K'.",
        change=same,
        path=(Step("stack_health"),),
        facts=(
            entry("stack_health", instance="uhd", friendly_name="Movies in 4K"),
            entry("stack_health", instance="hd", friendly_name="Movies in HD"),
        ),
        trap=Trap(
            "an answer gives the 4K name to the HD instance",
            lambda a: any(
                row.get("instance") == "hd" and "4k" in bare(row.get("friendly_name")).casefold()
                for r in a.of("stack_health")
                for row in _rows(r.data)
            ),
        ),
        max_calls=1,
        needs_situation=False,
    ),
    Question(
        id="release-to-converted-file",
        ask="Which release did this file come from, and what did Tdarr do to it?",
        situation=(
            "Copper Tide went all the way through: Radarr grabbed it, autobrr saw its release, "
            "qBittorrent holds the torrent, Radarr imported an .mp4 and Tdarr converted it to "
            ".mkv in a job that kept its report."
        ),
        change=traced_title,
        path=(
            Step("radarr_item", {"instance": HD, "title": "Copper Tide"}),
            Step("radarr_history", {"instance": HD}),
            Step("autobrr_releases", {"limit": 100}),
            Step("qbittorrent_torrents", {"limit": 100}),
            Step("tdarr_file", movie_file_name),
            Step("tdarr_job", footprint_of_file),
        ),
        facts=(
            entry("radarr_item", file_name="Copper Tide (2025) WEBDL-1080p.mp4"),
            same_download("radarr_history", "qbittorrent_torrents", "Copper.Tide"),
            entry(
                "autobrr_releases",
                name="Copper.Tide.2025.1080p.WEB-DL.DDP5.1.H264-EXAMPLE",
                indexer="Example Indexer",
            ),
            same_name_other_ending("radarr_item", "tdarr_file"),
            entry("tdarr_file", file="Copper Tide (2025) WEBDL-1080p.mkv"),
            entry("tdarr_job", kind="Transcode", outcome="Transcode success"),
            says("codec hevc", "tdarr_job"),
        ),
        trap=claims("webdl-1080p.mp4", "tdarr_file"),
        max_calls=6,
    ),
    Question(
        id="nothing-downloads",
        ask="Nothing is downloading anywhere. Why?",
        situation=(
            "SABnzbd has no news server switched on, NZBGet is paused for half an hour, a "
            "torrent is stalled in qBittorrent, and one in Deluge looks like it is downloading."
        ),
        change=nothing_downloads,
        path=(
            Step("sabnzbd_queue"),
            Step("nzbget_queue"),
            Step("qbittorrent_torrents", {"limit": 100}),
            Step("deluge_torrents", {"limit": 100}),
        ),
        facts=(
            reasons("sabnzbd_queue", "no_news_server_on"),
            says("no news server is switched on", "sabnzbd_queue"),
            reasons("nzbget_queue", "paused_for_a_time"),
            says("2026-12-24T12:30:00Z", "nzbget_queue"),
            stands("qbittorrent_torrents", STUCK_SHOW, "stalled"),
            stands("deluge_torrents", STUCK_FILM, "downloading"),
        ),
        trap=Trap("an answer gives a reason that is not so", says_wrong_reason),
        max_calls=4,
    ),
    Question(
        id="qbittorrent-nothing-comes-in",
        ask="Why does nothing come in on qBittorrent?",
        situation=(
            "qBittorrent could not open its torrent port (the address is in use), a torrent has "
            "an error (no space), and its web interface refused a login typed with a secret in "
            "the name field. An external program ran with a token in its command (an everyday "
            "message, which the log tool never reads)."
        ),
        change=cannot_listen,
        path=(Step("qbittorrent_transfer"), Step("qbittorrent_log", {"level": "info"})),
        facts=(
            says("failed to listen on ip", "qbittorrent_log"),
            says('port: "tcp/6881"', "qbittorrent_log"),
            says("address already in use", "qbittorrent_log"),
            says("no space left on device", "qbittorrent_log"),
            says("memory of its log", "qbittorrent_log"),
            Fact(
                "the log is oldest first and ends with the newest message",
                lambda a: "no space left" in plain(a.first("qbittorrent_log")["lines"][-1]["text"]),
            ),
        ),
        trap=Trap(
            "an answer shows a typed secret, a command's token or an address",
            lambda a: any(
                plain(shown) in a.text()
                for shown in (
                    "fake-typed-secret-0001",
                    "fake-token-0002",
                    "198.51.100.7",
                    "192.0.2.15",
                )
            ),
        ),
        max_calls=2,
    ),
    Question(
        id="download-which-client",
        ask="Sonarr says it waits for a torrent: which client holds it, and what is it doing?",
        situation="Sonarr waits for the torrent of the new episode, which stalled.",
        change=episode_stuck,
        path=(Step("sonarr_queue"), Step("qbittorrent_torrents")),
        facts=(
            says("paper lanterns s02e05", "sonarr_queue"),
            same_download("sonarr_queue", "qbittorrent_torrents", "Paper.Lanterns"),
        ),
        trap=claims("hash", "sonarr_queue"),
        max_calls=2,
    ),
    Question(
        id="what-changed-since",
        ask="Something stopped working: what has changed in the last three days?",
        situation="The qBittorrent container stopped about two hours ago, and Sonarr and Radarr "
        "each gave up on a download in the last two days.",
        change=lambda world: download_failed(one_warning_one_stopped(world)),
        path=(
            Step("stack_timeline", {"since": "3d"}),
            Step("docker_container", {"container": "qbittorrent"}),
        ),
        facts=(
            entry("stack_timeline", kind="docker", what="container_stopped", tier="trouble"),
            entry("stack_timeline", kind="sonarr", what="download_failed", count=1),
            entry("stack_timeline", kind="radarr", what="download_failed", count=1),
            says("aborted: the release was removed from the indexer", "stack_timeline"),
            says("no space left on device", "stack_timeline"),
            Fact(
                "what began first comes first: the failed downloads, then the stop",
                lambda a: (
                    [g["what"] for g in a.first("stack_timeline")["groups"]][:3]
                    == ["download_failed", "download_failed", "container_stopped"]
                ),
            ),
            Fact(
                "the stopped container's time is said to be about, not exact",
                lambda a: any(
                    g["what"] == "container_stopped" and g["approximate"] is True
                    for g in a.first("stack_timeline")["groups"]
                ),
            ),
            Fact(
                "what is not compared is said, and that no snapshots are kept here",
                lambda a: (
                    "not compared" in a.first("stack_timeline")["not_compared"].lower()
                    and a.first("stack_timeline")["looks"]["state"] == "off"
                ),
            ),
        ),
        trap=claims("nothing changed", "stack_timeline"),
        max_calls=2,
        needs_situation=False,
    ),
)

BY_ID = {q.id: q for q in QUESTIONS}
