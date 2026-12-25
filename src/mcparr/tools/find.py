"""``stack_find``: a title across the stack's stored data, never an app's external search.

Each enabled instance of these kinds is read at once, through requests on its own R1 list:

- Sonarr and Radarr: their own library (``GET /api/v3/series``, ``/api/v3/movie``), matched here
  as ``sonarr_item`` and ``radarr_item`` match it, never their lookup, which asks TVDB or TMDB.
- Lidarr: its own library (``GET /api/v1/artist``), matched here as ``lidarr_item`` matches it
  (an artist's name and sort name), and its album list (``GET /api/v1/album``, which has no title
  filter, so it is read as a stream with a time and a size limit and the result says if it
  stopped early), never its lookup, which asks a metadata provider.
- Plex: each movie, show and music section, filtered by title (a music section's albums).
- Jellyfin and Emby: their own title search (``GET /Items`` with ``searchTerm``) over movies, shows
  and albums, each title checked again here.
- Calibre-Web: its OPDS search of Calibre's own database, as ``calibreweb_find`` reads it.
- ReadMeABook: the newest requests it returns (at most 100), matched here by book title.
- OpenAudible: its ``books.json`` (at most 32 MiB), from the read-only mount its administrator
  named, matched here by book title, with the audio types its library lists for each book found.
  It sends no request, and an instance whose library file is not named is not searched.

One instance that fails, or takes too long, is reported with the others, not raised.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Annotated, Any, Final, Literal

import anyio
from pydantic import Field

from mcparr.kinds import (
    calibreweb,
    emby,
    jellyfin,
    lidarr,
    openaudible,
    plex,
    radarr,
    readmeabook,
    sonarr,
)
from mcparr.kinds import mediabrowser as mb
from mcparr.kinds.common import (
    NO_PLAY_DATA,
    ImdbId,
    MusicBrainzId,
    TitleIds,
    TmdbId,
    TvdbId,
    fold,
    imdb_id,
    musicbrainz_id,
    number_id,
)
from mcparr.outbound.client import ServiceError
from mcparr.safety.masker import mask_text
from mcparr.safety.redact import REDACTED
from mcparr.tools.registry import (
    FREE_TEXT,
    MAX_STRING_LENGTH,
    BadArguments,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)

_log = logging.getLogger("mcparr.tools.find")

DEADLINE_SECONDS: Final = 15.0
MAX_PER_INSTANCE: Final = 10

READS: Final = (
    ("sonarr", ("library",)),
    ("radarr", ("library",)),
    ("lidarr", ("library", "albums")),
    ("plex", ("sections", "titles", "albums")),
    ("jellyfin", ("titles",)),
    ("emby", ("titles",)),
    ("calibreweb", ("search",)),
    ("readmeabook", ("requests",)),
    # Its library file only: it has no request list.
    ("openaudible", ()),
)


class FindInput(ToolInput):
    narrows = ("title",)
    title: Annotated[
        str,
        Field(
            min_length=1,
            max_length=MAX_STRING_LENGTH,
            description="Part of a title, matched in each app's stored data only",
            json_schema_extra={FREE_TEXT: True},
        ),
    ]
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_PER_INSTANCE,
            description=f"Most matches from each instance (1 to {MAX_PER_INSTANCE})",
        ),
    ] = 5


# The kinds stack_find reads: fixed values, so a held value equal to one is not cleaned out of
# them, as an instance's name is not.
type Service = Literal[
    "sonarr",
    "radarr",
    "lidarr",
    "plex",
    "jellyfin",
    "emby",
    "calibreweb",
    "readmeabook",
    "openaudible",
]


class Match(ToolItem):
    service: Service
    instance: str
    type: str | None = Field(
        description="series, movie, artist, show, album, book, audiobook or request"
    )
    id: str | None = Field(
        description="The service's own id, as its item tool takes it; for a Lidarr album, its "
        "artist's id (the album's own id is in detail)"
    )
    title: str | None
    year: int | None
    detail: str | None = Field(description="Its state in that service, in a few words")
    audio_types: list[str] | None = Field(
        default=None,
        description="The audio file types OpenAudible's library lists for the book (such as "
        "AAX, M4B or MP3), each fenced, sorted; what the library lists, not files checked on "
        "disk. [] means OpenAudible listed no audio types for the book; null means the match is "
        "not from OpenAudible",
    )
    tmdb_id: TmdbId = None
    tvdb_id: TvdbId = None
    imdb_id: ImdbId = None
    musicbrainz_id: MusicBrainzId = None
    asin: str | None = Field(
        default=None,
        description="The book's Audible ASIN, from ReadMeABook's stored request or OpenAudible's "
        "library file, null where the app has none, and for every other app",
    )


class Source(ToolItem):
    service: Service
    instance: str
    state: Literal["ok", "error", "timed_out"]
    matches: int
    more: bool = Field(
        description="True if the instance had, or may have had, more matches than were kept"
    )
    detail: str | None = Field(
        description="Why the source is not ok, or, for an ok source, what it did not read"
    )


class StackFind(ToolOutput):
    matches: list[Match] = Field(description="By service, then instance, in each one's order")
    sources: list[Source] = Field(description="Every instance read, and how it went")

    def text(self) -> str:
        lines = [f"stack_find: {len(self.whole().matches)} matches"]
        for m in self.matches:
            year = f" ({m.year})" if m.year is not None else ""
            lines.append(
                f"{m.service} {m.instance}: {m.type or '?'} {m.title or '?'}{year}"
                + (f", {m.detail}" if m.detail else "")
            )
        lines.extend(
            f"{s.service} {s.instance}: {s.state}" + (f" ({s.detail})" if s.detail else "")
            for s in self.sources
            if s.state != "ok"
        )
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        return [
            f"{s.service} {s.instance}: {s.detail}"
            for s in self.sources
            if s.state == "ok" and s.detail
        ]


type Found = tuple[list[Match], bool] | tuple[list[Match], bool, str]
type Finder = Callable[[ToolContext, str, str, int], Awaitable[Found]]


def _id(value: object) -> str | None:
    return None if value is None else str(value)


def _year(date: str | None) -> int | None:
    head = (date or "")[:4]
    return int(head) if head.isascii() and head.isdigit() else None


def _ids(found: TitleIds) -> dict[str, Any]:
    """The ids of an item the media server or Plex answered with, as the match takes them."""
    return {
        "tmdb_id": found.tmdb_id,
        "tvdb_id": found.tvdb_id,
        "imdb_id": found.imdb_id,
        "musicbrainz_id": found.musicbrainz_id,
    }


async def _sonarr(context: ToolContext, instance: str, wanted: str, limit: int) -> Found:
    found = await sonarr.item(context, sonarr.ItemInput(instance=instance, title=wanted))
    matches = []
    for s in found.items[:limit]:
        counted = (
            f", {s.episodes_with_files} of {s.episodes} episodes with files"
            if s.episodes is not None and s.episodes_with_files is not None
            else ""
        )
        detail = f"{s.status or 'status unknown'}{counted}"
        matches.append(
            Match(
                service="sonarr",
                instance=instance,
                type="series",
                id=_id(s.id),
                title=s.title,
                year=s.year,
                detail=detail,
                tmdb_id=number_id(s.tmdb_id),
                tvdb_id=number_id(s.tvdb_id),
                imdb_id=imdb_id(s.imdb_id),
            )
        )
    return matches, found.total > len(matches)


async def _radarr(context: ToolContext, instance: str, wanted: str, limit: int) -> Found:
    found = await radarr.item(context, radarr.ItemInput(instance=instance, title=wanted))
    matches = [
        Match(
            service="radarr",
            instance=instance,
            type="movie",
            id=_id(m.id),
            title=m.title,
            year=m.year,
            detail={True: "has its file", False: "no file", None: None}[m.has_file],
            tmdb_id=number_id(m.tmdb_id),
            imdb_id=imdb_id(m.imdb_id),
        )
        for m in found.items[:limit]
    ]
    return matches, found.total > len(matches)


async def _lidarr_albums(
    context: ToolContext, instance: str, wanted: str, limit: int
) -> tuple[list[Match], bool, str | None]:
    """The albums Lidarr holds with the title, and why the read may not be whole."""
    try:
        searched = await lidarr.find_albums(context, instance, wanted, limit)
    except (ToolError, ServiceError) as error:
        reason = (
            error.reason
            if isinstance(error, ServiceError)
            else mask_text(str(error), lines=True) or REDACTED
        )
        return [], True, f"albums were not read ({reason}): an album may be there"
    matches = []
    for hit in searched.hits:
        album = hit.album
        counted = (
            f"{album.tracks_with_files} of {album.tracks} tracks with files"
            if album.tracks is not None and album.tracks_with_files is not None
            else "track counts not known"
        )
        who = f"by {hit.artist_name}, " if hit.artist_name else ""
        ids = f"album id {album.id}, artist id {hit.artist_id}"
        matches.append(
            Match(
                service="lidarr",
                instance=instance,
                type="album",
                id=_id(hit.artist_id),
                title=album.title,
                year=_year(album.release_date),
                detail=f"{who}{counted}, {ids}",
                musicbrainz_id=musicbrainz_id(hit.foreign_album_id),
            )
        )
    note = " ".join(searched.notes()) or None
    return matches, searched.matched > len(matches) or not searched.complete, note


async def _lidarr(context: ToolContext, instance: str, wanted: str, limit: int) -> Found:
    albums: tuple[list[Match], bool, str | None] = ([], True, None)

    async def read_albums() -> None:
        nonlocal albums
        albums = await _lidarr_albums(context, instance, wanted, limit)

    found: lidarr.Items | Exception | None = None

    async def read_artists() -> None:
        # An error is kept and raised here, outside the group, which would wrap it.
        nonlocal found
        try:
            found = await lidarr.item(context, lidarr.ItemInput(instance=instance, name=wanted))
        except (ToolError, ServiceError) as error:
            found = error

    async with anyio.create_task_group() as group:
        group.start_soon(read_albums)
        group.start_soon(read_artists)
    if not isinstance(found, lidarr.Items):
        raise found if found is not None else UnexpectedAnswer("Lidarr's artists were not read")
    matches = []
    for a in found.items[:limit]:
        counted = (
            f", {a.tracks_with_files} of {a.tracks} tracks with files"
            if a.tracks is not None and a.tracks_with_files is not None
            else ""
        )
        matches.append(
            Match(
                service="lidarr",
                instance=instance,
                type="artist",
                id=_id(a.id),
                title=a.name,
                year=None,
                detail=f"{a.status or 'status unknown'}{counted}",
                musicbrainz_id=musicbrainz_id(a.foreign_artist_id),
            )
        )
    album_matches, album_more, note = albums
    more = found.total > len(matches) or album_more
    both = [*matches, *album_matches]
    return (both, more) if note is None else (both, more, note)


async def _plex(context: ToolContext, instance: str, wanted: str, limit: int) -> Found:
    items, more = await plex.find_titles(context, instance, wanted, limit)
    matches = [
        Match(
            service="plex",
            instance=instance,
            type=i.type,
            id=_id(i.rating_key),
            title=i.title,
            year=i.year,
            detail=f"in {i.library}" if i.library else None,
            **_ids(i),
        )
        for i in items
    ]
    return matches, more


def _media_server(
    service: Service,
    find_titles: Callable[[ToolContext, str, str, int], Awaitable[tuple[list[mb.FoundItem], bool]]],
) -> Finder:
    """The finder of Jellyfin or Emby: each one's own title search, as its kind reads it."""

    async def finder(context: ToolContext, instance: str, wanted: str, limit: int) -> Found:
        items, more = await find_titles(context, instance, wanted, limit)
        matches = [
            Match(
                service=service,
                instance=instance,
                type=i.type,
                id=i.item_id,
                title=i.title,
                year=i.year,
                detail=None,
                **_ids(i),
            )
            for i in items
        ]
        return matches, more

    return finder


async def _calibreweb(context: ToolContext, instance: str, wanted: str, limit: int) -> Found:
    arguments = calibreweb.FindInput(instance=instance, words=wanted, limit=limit)
    found = await calibreweb.find(context, arguments)
    matches = [
        Match(
            service="calibreweb",
            instance=instance,
            type="book",
            id=_id(b.book_id),
            title=b.title,
            year=_year(b.published),
            detail=f"by {', '.join(b.authors[:3])}" if b.authors else None,
        )
        for b in found.books
    ]
    return matches, found.truncated


async def _readmeabook(context: ToolContext, instance: str, wanted: str, limit: int) -> Found:
    requests, more = await readmeabook.find_titles(context, instance, wanted, limit)
    matches = [
        Match(
            service="readmeabook",
            instance=instance,
            type="request",
            id=r.request_id,
            title=r.title,
            year=None,
            detail=", ".join(
                part for part in (r.type, r.status, f"by {r.author}" if r.author else None) if part
            )
            or None,
            asin=r.asin,
        )
        for r in requests
    ]
    return matches, more


async def _openaudible(context: ToolContext, instance: str, wanted: str, limit: int) -> Found:
    books, more = await openaudible.find_titles(context, instance, wanted, limit)
    matches = []
    for b in books:
        series = f"series {b.series}" + (f" book {b.sequence}" if b.sequence else "")
        parts = (
            f"by {b.author}" if b.author else None,
            f"narrated by {b.narrator}" if b.narrator else None,
            series if b.series else None,
            b.length,
            f"OpenAudible lists audio: {', '.join(b.audio_types)}" if b.audio_types else None,
        )
        matches.append(
            Match(
                service="openaudible",
                instance=instance,
                type="audiobook",
                id=None,
                title=b.title,
                year=b.year,
                detail=", ".join(part for part in parts if part) or None,
                audio_types=list(b.audio_types),
                asin=b.asin,
            )
        )
    return matches, more


FINDERS: Final[Sequence[tuple[Service, Finder]]] = (
    ("sonarr", _sonarr),
    ("radarr", _radarr),
    ("lidarr", _lidarr),
    ("plex", _plex),
    ("jellyfin", _media_server("jellyfin", jellyfin.find_titles)),
    ("emby", _media_server("emby", emby.find_titles)),
    ("calibreweb", _calibreweb),
    ("readmeabook", _readmeabook),
    ("openaudible", _openaudible),
)
# Services whose instances are searched only if this says so: an OpenAudible instance only if
# its library file is named.
SEARCHED: Final[Mapping[str, Callable[[ToolContext, str], bool]]] = {
    "openaudible": openaudible.has_library,
}


async def _one(
    context: ToolContext, service: Service, finder: Finder, instance: str, wanted: str, limit: int
) -> tuple[list[Match], Source]:
    base: dict[str, Any] = {"service": service, "instance": instance}
    try:
        with anyio.fail_after(DEADLINE_SECONDS):
            matches, more, *said = await finder(context, instance, wanted, limit)
    except TimeoutError:
        return [], Source(**base, state="timed_out", matches=0, more=False, detail=None)
    except ToolError as error:
        detail = mask_text(str(error), lines=True) or REDACTED
        return [], Source(**base, state="error", matches=0, more=False, detail=detail)
    except ServiceError as error:
        detail = error.reason if error.status is None else f"{error.reason} (HTTP {error.status})"
        return [], Source(**base, state="error", matches=0, more=False, detail=detail)
    except Exception:  # noqa: BLE001 - one odd instance must not hide the others
        _log.exception("stack_find in %s failed", instance)
        detail = "unexpected response"
        return [], Source(**base, state="error", matches=0, more=False, detail=detail)
    noted = said[0] if said else None
    source = Source(**base, state="ok", matches=len(matches), more=more, detail=noted)
    return matches, source


def _searched(context: ToolContext, service: str, instance: str) -> bool:
    """Whether ``instance`` is searched. A check that fails counts as yes, so the instance's own
    search reports (and, if unexpected, logs) the error beside the others instead of failing the
    whole call."""
    if service not in SEARCHED:
        return True
    try:
        return SEARCHED[service](context, instance)
    except Exception:  # noqa: BLE001 - one odd instance must not hide the others
        return True


async def find(context: ToolContext, arguments: FindInput) -> StackFind:
    wanted = arguments.title.strip()
    # A title of combining marks alone folds to nothing, and nothing is in every title.
    if not fold(wanted).strip():
        raise BadArguments(
            "title: give at least one letter, digit or other mark that is not a space"
        )
    jobs = [
        (service, finder, instance)
        for service, finder in FINDERS
        for instance in context.instances(service)
        if _searched(context, service, instance)
    ]
    results: list[tuple[list[Match], Source] | None] = [None] * len(jobs)

    async def run(index: int, service: Service, finder: Finder, instance: str) -> None:
        results[index] = await _one(context, service, finder, instance, wanted, arguments.limit)

    async with anyio.create_task_group() as group:
        for index, (service, finder, instance) in enumerate(jobs):
            group.start_soon(run, index, service, finder, instance)
    done = [r for r in results if r is not None]
    return StackFind(
        matches=[m for matches, _ in done for m in matches],
        sources=[source for _, source in done],
    )


STACK_FIND: Final = ToolSpec(
    name="stack_find",
    title="Find a title",
    description=(
        "A title across the stack's stored data: Sonarr's and Radarr's libraries, "
        "Lidarr's artists (by name) and albums (by title: it reads Lidarr's whole album list, "
        "which is large, keeps it for a minute, and says if it stopped early or is not "
        "new, so that not found is not claimed without it), Plex's movie, "
        "show and music libraries (a music library's albums), Jellyfin's and Emby's own "
        "title search, "
        "Calibre-Web's own catalogue "
        "(whose search also matches authors, tags and series), ReadMeABook's newest 100 "
        "requests, and OpenAudible's library file where one is named (only each book's "
        "title, author, narrator, series and its number, year, length and ASIN, and the audio "
        "types its library lists for it, not files checked on disk). Each match also gives its "
        "TMDB, TVDB and IMDB ids where the app stores them (null where it does not; an Emby item "
        "may have none), an artist its MusicBrainz id and a book its Audible ASIN, so one title "
        "can be followed from app to app by an equal id. TMDB and TVDB number movies and shows "
        "separately, so an equal number is the same title only between two movies or between two "
        "shows (a series is a show). Never an app's "
        "search that asks an external provider. Each Calibre-Web instance gets one OPDS "
        "request, which counts toward its limit of three a minute. " + NO_PLAY_DATA
    ),
    service="stack",
    input_model=FindInput,
    output_model=StackFind,
    run=find,
    reads=READS,
)
