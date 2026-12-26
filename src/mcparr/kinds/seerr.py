"""Seerr, Overseerr and Jellyseerr (PRD sections 4 and 5): stored media requests, and their counts.

Grounded in Seerr ``v3.5.2`` (``seerr-team/seerr``, MIT; Jellyseerr is the same repository renamed)
and Overseerr ``v1.35.0`` (``sct/overseerr``, MIT, archived). The API key goes in the
``X-Api-Key`` header (``server/middleware/auth.ts``), the only place either reads it. It acts as
the first administrator: neither has a read-only or scoped key.

- ``GET /api/v1/request/count`` (``server/routes/request.ts``) counts stored requests: the probe,
  and ``seerr_request_counts``. ``GET /api/v1/status`` is not used: it asks GitHub for updates
  unless told not to, and Overseerr cannot be told. So Seerr's version is not reported.
- ``GET /api/v1/request`` lists stored requests, newest first (both handlers order by id, newest
  first, when no sort is sent, with the id as the second key, so the order is total). ``skip`` and
  ``take`` are read as numbers and become the query's ``skip`` and ``take`` of a read
  (``request.ts``, ``getManyAndCount``): ``take`` is the limit and ``skip`` the offset, and
  ``pageInfo.results`` is the count of the requests the filters match, the same on every page and
  past the end. ``filter`` and ``mediaType`` are closed lists, and ``mediaType`` is Seerr's and
  Jellyseerr's only. Overseerr's
  validator refuses a parameter its specification lacks, such as ``sortDirection``, which is
  therefore never sent. Seerr 3 and Jellyseerr 2 also ask each configured Sonarr and Radarr for
  its quality profiles as they answer this (``request.ts``, cached for an hour): a read, which
  searches nothing.

No search, discovery, movie, TV or media endpoint is used: those can look titles up at TMDB. A
request's title comes from stored data only: the title Sonarr or Radarr holds for its TVDB or TMDB
id, read from each enabled instance's library (PRD section 5).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Final, Self

import anyio
from pydantic import Field

from mcparr import person_code
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    as_app_dict,
    as_dict,
    as_list,
    choose_instance,
    get_json,
    library_item_key,
    read,
    read_each,
    text,
    when,
    whole,
)
from mcparr.kinds.servarr import OffsetInput, headers, schema, shown_range
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.shown import declare
from mcparr.tools.registry import ToolContext, ToolError, ToolInput, ToolOutput, ToolSpec

KIND: Final = "seerr"

SCHEMA: Final = schema(KIND)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("counts", "GET", "/api/v1/request/count"),
        RequestRule(
            "requests",
            "GET",
            "/api/v1/request",
            free_query=frozenset({"skip", "take", "filter", "mediaType"}),
        ),
    ),
)


MAX_SEASONS: Final = 100
# With a ``tmdb_id`` the request list is read this far, newest first, and searched in MCParr:
# Seerr's list has no filter for a TMDB id, and no route that finds stored media by one answers
# without asking TMDB (see the module note).
SEARCH_TAKE: Final = 250
# How long the title lookups, all of them together, may take: a slow library costs its titles, and
# the requests are still returned.
TITLES_DEADLINE_SECONDS: Final = 30.0

# ``MediaRequestStatus`` and ``MediaStatus`` (``server/constants/media.ts``), by value.
_REQUEST_STATUS: Final = {1: "pending", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}
# 6 is ``DELETED`` in Overseerr and ``BLOCKLISTED`` in Seerr and Jellyseerr, where 7 is ``DELETED``.
# In Seerr v3.5.2 ``GET /request`` does not list a request whose media is blocklisted
# (``request.ts`` filters on the media statuses, and ``BLOCKLISTED`` is in none of its lists), so a
# 6 there is Overseerr's deleted. Jellyseerr's source was not read for this: a 6 is reported as
# deleted anyway.
_MEDIA_STATUS: Final = {
    1: "unknown",
    2: "pending",
    3: "processing",
    4: "partially_available",
    5: "available",
    6: "deleted",
    7: "deleted",
}
_COUNTS: Final = (
    "total",
    "movie",
    "tv",
    "pending",
    "approved",
    "declined",
    "processing",
    "available",
    "completed",
)


async def probe(client: ServiceClient) -> Probe:
    as_app_dict(await get_json(client, "counts"), KIND, client.instance, *_COUNTS)
    return Probe(version=None)


def _id(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and 0 < found < 2**53 else None


class Counts(ToolOutput):
    instance: str
    total: int | None
    movie: int | None
    tv: int | None
    pending: int | None
    approved: int | None = Field(description="Approved, whether or not the media is available")
    declined: int | None
    processing: int | None = Field(description="Approved, and the media is not yet available")
    available: int | None = Field(description="Approved, and the media is available")
    completed: int | None

    def text(self) -> str:
        found = ", ".join(f"{name} {getattr(self, name)}" for name in _COUNTS[1:])
        return f"{KIND} {self.instance}: {self.total} requests ({found})"


async def request_counts(context: ToolContext, arguments: InstanceInput) -> Counts:
    instance = choose_instance(context, KIND, arguments.instance)
    data = as_app_dict(await read(context, instance, "counts"), KIND, instance, *_COUNTS)
    found: dict[str, Any] = {}
    for name in _COUNTS:
        value = whole(data.get(name))
        found[name] = value if value is not None and value >= 0 else None
    return Counts(instance=instance, **found)


class Filter(StrEnum):
    ALL = "all"
    PENDING = "pending"
    APPROVED = "approved"
    PROCESSING = "processing"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    COMPLETED = "completed"
    DELETED = "deleted"


class MediaType(StrEnum):
    MOVIE = "movie"
    TV = "tv"


class RequestsInput(OffsetInput):
    filter: Filter | None = Field(
        default=None,
        description="Which requests: pending; approved (or processing: approved, not yet "
        "available); available; unavailable (pending or approved, not yet available); failed; "
        "completed or deleted. Left out, all of them, declined ones included, except that "
        "Seerr (as of v3.5.2) does not list a request whose media is blocklisted",
    )
    media_type: MediaType | None = Field(
        default=None,
        description="Only movies or only TV. Seerr and Jellyseerr only: Overseerr refuses it",
    )
    tmdb_id: int | None = Field(
        default=None,
        ge=1,
        le=2_000_000_000,
        description="Only requests for this TMDB id (a movie and a show can share one: see type). "
        f"Seerr cannot filter by it, so MCParr reads {SEARCH_TAKE} requests from `offset` (the "
        "newest, with none) and picks the matches. Older requests are searched by reading on with "
        "the offset the answer gives (see searched and total)",
    )


class Request(ToolOutput):
    request_id: int | None
    type: str | None = Field(description="movie or tv")
    status: str | None = Field(description="pending, approved, declined, failed or completed")
    is_4k: bool
    media_status: str | None = Field(
        description="The media's status (its 4K status for a 4K request): unknown, pending, "
        "processing, partially_available, available or deleted"
    )
    tmdb_id: int | None
    tvdb_id: int | None
    rating_key: str | None = Field(
        description="Plex's id for the media: plex_item takes it. Null until Seerr has found the "
        "media in Plex"
    )
    rating_key_4k: str | None = Field(description="The same, for the 4K version")
    jellyfin_media_id: str | None = Field(
        description="Jellyfin's or Emby's item id for the media: jellyfin_item or emby_item takes "
        "it. Null until Seerr has found the media there"
    )
    jellyfin_media_id_4k: str | None = Field(description="The same, for the 4K version")
    seasons: list[int] = Field(description="The seasons requested, for TV")
    title: str | None = Field(
        description="The title Sonarr or Radarr stores for this id, if one of them has it"
    )
    title_from: str | None = Field(description="The Sonarr or Radarr instance the title is from")
    requester: str | None = Field(description="The requester's display name")
    person: str | None = Field(
        description=person_code.DESCRIPTION
        + " Here the requester: the same code in tracearr_history, tautulli_history and the "
        "media server's own tools is the same person, who asked and who watched. Null for a "
        "request by a local Seerr account, which has no media server account to make the code "
        "from: linking it to its media server account in Seerr gives it one, except for a managed "
        "Plex Home profile, which has no Plex login to link"
    )
    created: str | None
    updated: str | None
    local_account: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="True if the requester is a local Seerr account, whose person is null",
    )


LOCAL_ACCOUNT: Final = (
    "A request here is by a local Seerr account, which has no media server account, so its "
    "person is null. Linking it to its media server account in Seerr gives it a code. A managed "
    "Plex Home profile has no Plex login to link, so for its requests only the requester's name "
    "can be compared, and a name isn't proof."
)


class Requests(Paged):
    hidden_fields = ("places",)
    items_field = "requests"

    total: int | None  # type: ignore[assignment]
    requests: list[Request]
    searched: int | None = Field(
        description="With tmdb_id: how many requests were read to find the matches, from offset "
        "on, of total. A request outside them is not searched. Empty without tmdb_id"
    )
    titles_unavailable: list[str] = Field(
        description="Sonarr and Radarr instances whose library could not be read for titles"
    )
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    next_offset: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The offset that reads on: the position after the last request read for this "
        "page, which with tmdb_id is not the number of matches. Absent on the last page",
    )

    places: list[int] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With tmdb_id: each match's place in Seerr's list, counting from 0, so that "
        "offset can read on from just after any of them",
    )

    def first(self, count: int) -> Self:
        shorter = super().first(count)
        if self.places is not None:
            shorter = shorter.model_copy(update={"places": self.places[:count]})
        # Reading on starts after the last request kept, not after the last one read: also on a
        # page that reached the end and so named no offset, since what is cut off it is unread.
        if 0 < count < len(self.requests):
            known = self.places is not None and count <= len(self.places)
            after = self.places[count - 1] + 1 if self.places is not None and known else None
            if after is None:
                after = self.offset + count
            shorter = shorter.model_copy(update={"next_offset": after})
        return shorter

    empty_page_is_the_end = True

    counted: bool = Field(default=True, exclude=True)

    def past_end_note(self, arguments: ToolInput) -> str | None:
        """What an empty page is, by Seerr's own count: past the end from that count on. Below it,
        Seerr gave fewer requests than it counts. With ``tmdb_id`` the requests are matches among
        those read from ``offset`` on, so an empty page below the count may only have no match."""
        start = getattr(arguments, "offset", 0)
        if self.returned != 0 or not isinstance(start, int) or start <= 0:
            return None
        if not self.counted or self.total is None:
            # No number to name, and with tmdb_id not even an end.
            return f"No request is at offset={start} or after." if self.searched is None else None
        if start >= self.total:
            return f"No request is at offset={start} or after: Seerr lists {self.total}."
        if self.searched is None:
            return f"Seerr gave no request from offset={start} on, though it counts {self.total}."
        return None

    def unsure_words(self) -> str:
        return (
            "the next page may hold no match"
            if self.searched is not None
            else super().unsure_words()
        )

    def own_notes(self) -> list[str]:
        return [LOCAL_ACCOUNT] if any(r.local_account for r in self.requests) else []

    def _searched(self) -> str:
        """Which requests a search read: the newest, or those from the offset on."""
        if self.offset:
            what = (
                f"requests {self.offset + 1} to {self.offset + self.searched}"
                if self.searched
                else "no request"
            )
            older = "others"
        else:
            what = f"the newest {self.searched} requests"
            older = "older ones"
        last = self.offset + (self.searched or 0)
        if self.total is None:
            return f" (searched {what}; how many exist is not known, {older} may not be searched)"
        if self.total > last:
            read = what if self.offset else f"the newest {self.searched}"
            of = f"{self.total}" if self.offset else f"{self.total} requests"
            return f" (searched {read} of {of}, {older} not searched)"
        cut = ", and more matches than the limit shows" if self.truncated else ""
        if self.offset:
            return f" (searched {what}, the end{cut})"
        return f" (searched all {self.searched} requests{cut})"

    def text(self) -> str:
        shown = "?" if self.total is None else self.total
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {shown} requests"
            f"{'' if self.searched is not None else shown_range(self.returned, self.offset)}"
        ]
        if self.searched is not None:
            lines[0] += self._searched()
        for r in self.requests:
            name = r.title or f"tmdb {r.tmdb_id} tvdb {r.tvdb_id}"
            lines.append(f"{r.created or '?'}: {r.type} {name} ({r.status}), by {r.requester}")
        lines.extend(self.own_notes())
        return "\n".join(lines)


async def requests(context: ToolContext, arguments: RequestsInput) -> Requests:
    instance = choose_instance(context, KIND, arguments.instance)
    searching = arguments.tmdb_id is not None
    query: dict[str, str | int] = {
        "take": SEARCH_TAKE if searching else arguments.limit,
        "skip": arguments.offset,
    }
    if arguments.filter is not None:
        query["filter"] = arguments.filter.value
    if arguments.media_type is not None:
        query["mediaType"] = arguments.media_type.value
    data = as_dict(await read(context, instance, "requests", query=query), KIND, instance)
    results = as_list(data.get("results"), KIND, instance)
    page = as_dict(data.get("pageInfo"), KIND, instance)
    read_results = [as_dict(r, KIND, instance) for r in results]
    # Each request that can be shown, with its place among the requests Seerr lists.
    candidates = [
        (arguments.offset + at, r)
        for at, r in enumerate(read_results)
        if arguments.tmdb_id is None or _tmdb_of(r) == arguments.tmdb_id
    ]
    shown_results = candidates[: arguments.limit]
    declare(
        ValueKind.DISPLAY_NAME,
        (
            r["requestedBy"].get("displayName")
            for _, r in shown_results
            if isinstance(r.get("requestedBy"), dict)
        ),
    )
    found = [_request(r) for _, r in shown_results]
    found, unavailable = await _titles(context, found)
    reported = whole(page.get("results"))
    read_to = arguments.offset + len(read_results)
    if not searching:
        shown_to = arguments.offset + len(found)
        # Seerr's own count is kept, however far past the end the offset is.
        listed = reported if reported is not None else shown_to
        more = listed > shown_to
        output = Requests(
            instance=instance,
            total=listed,
            returned=len(found),
            truncated=more,
            requests=found,
            searched=None,
            titles_unavailable=unavailable,
            offset=arguments.offset,
            # An empty page leads nowhere, even where Seerr counts more than it gives.
            next_offset=shown_to if more and found else None,
            counted=reported is not None,
        )
    else:
        # Searching, only Seerr's own count says whether every request was read, and only a whole
        # number at least as large as the number read can be trusted: a missing or smaller one
        # leaves the total unknown and the search incomplete (not "not found"). The matches that
        # were read are all returned up to the limit; reading on starts after the last one shown,
        # or after the last one read when every match read is shown.
        # Past the end nothing is read, and Seerr's count stands as it is.
        past_end = not read_results
        total = reported if reported is not None and (reported >= read_to or past_end) else None
        unread = not past_end and (total is None or total > read_to)
        cut = len(found) < len(candidates)
        output = Requests(
            instance=instance,
            total=total,
            returned=len(found),
            truncated=unread or cut,
            requests=found,
            searched=len(read_results),
            titles_unavailable=unavailable,
            offset=arguments.offset,
            next_offset=(shown_results[-1][0] + 1) if cut else (read_to if unread else None),
            places=[at for at, _ in shown_results],
        )
    return output


def _is_local(user: object) -> bool:
    """Whether the requester is a local Seerr account (``UserType`` 2), which has no media server
    account to make a person's code from."""
    return isinstance(user, dict) and whole(user.get("userType")) == _LOCAL


def _tmdb_of(item: dict[str, Any]) -> int | None:
    media = item.get("media")
    return _id(media.get("tmdbId")) if isinstance(media, dict) else None


def _request(item: dict[str, Any]) -> Request:
    media = item.get("media")
    media = media if isinstance(media, dict) else {}
    is_4k = item.get("is4k") is True
    kind = item.get("type")
    status = whole(item.get("status"))
    media_status = whole(media.get("status4k" if is_4k else "status"))
    requester = item.get("requestedBy")
    seasons = item.get("seasons")
    numbers = [
        n
        for s in (seasons if isinstance(seasons, list) else [])[:MAX_SEASONS]
        if isinstance(s, dict)
        and (n := whole(s.get("seasonNumber"))) is not None
        and 0 <= n < 10000
    ]
    return Request(
        request_id=_id(item.get("id")),
        type=kind if kind in ("movie", "tv") else None,
        status=_REQUEST_STATUS.get(status) if status is not None else None,
        is_4k=is_4k,
        media_status=_MEDIA_STATUS.get(media_status) if media_status is not None else None,
        tmdb_id=_id(media.get("tmdbId")),
        tvdb_id=_id(media.get("tvdbId")),
        rating_key=library_item_key(media.get("ratingKey")),
        rating_key_4k=library_item_key(media.get("ratingKey4k")),
        jellyfin_media_id=library_item_key(media.get("jellyfinMediaId")),
        jellyfin_media_id_4k=library_item_key(media.get("jellyfinMediaId4k")),
        seasons=numbers,
        title=None,
        title_from=None,
        requester=text(
            KIND,
            "request.requester",
            requester.get("displayName") if isinstance(requester, dict) else None,
            max_length=100,
        ),
        person=_person(requester),
        created=when(item.get("createdAt")),
        updated=when(item.get("updatedAt")),
        local_account=_is_local(requester),
    )


# What kind of media server a Seerr user's account is on, by Seerr's ``UserType``
# (``constants/user.ts``, v3.5.2): 1 Plex, 3 Jellyfin, 4 Emby. A local user (2) has none.
_ACCOUNT_KIND: Final = {1: "plex", 3: "jellyfin", 4: "emby"}
_LOCAL: Final = 2


def _person(user: object) -> str | None:
    """The person's code from the id of the requester's media server account: ``plexId`` for Plex,
    ``jellyfinUserId`` for Jellyfin and Emby. Seerr's own user id says nothing of the person
    elsewhere, so it is not used."""
    if not isinstance(user, dict):
        return None
    kind = _ACCOUNT_KIND.get(whole(user.get("userType")) or 0)
    if kind is None:
        return None
    return person_code.code(kind, user.get("plexId" if kind == "plex" else "jellyfinUserId"))


# The libraries a title can come from, and the ids each is keyed by, in the order they are tried.
_LIBRARIES: Final = (("sonarr", "tv", ("tvdbId", "tmdbId")), ("radarr", "movie", ("tmdbId",)))


async def _titles(context: ToolContext, found: list[Request]) -> tuple[list[Request], list[str]]:
    """Each request with the title Sonarr's or Radarr's stored library holds for its id, and the
    instances whose library could not be read, in time or at all. A library is read only when a
    request needs it, and all of them within TITLES_DEADLINE_SECONDS: past that, the libraries not
    yet read are named and the requests keep the titles found."""
    titled = list(found)
    unavailable: list[str] = []
    deadline = anyio.current_time() + TITLES_DEADLINE_SECONDS
    for kind, media, keys in _LIBRARIES:
        if not any(r.type == media for r in titled):
            continue
        libraries: list[tuple[str, list[Any]]] = []
        names = context.instances(kind)
        done: set[str] = set()
        remaining = deadline - anyio.current_time()
        if remaining <= 0:
            unavailable.extend(names)
            continue
        with anyio.move_on_after(remaining) as scope:
            for instance in names:
                # Of each entry, only its ids and title are kept: a library can be tens of
                # megabytes.
                library: list[Any] = []

                def take(
                    entry: Any, library: list[Any] = library, keys: tuple[str, ...] = keys
                ) -> None:
                    if isinstance(entry, dict):
                        library.append({k: entry.get(k) for k in (*keys, "title")})

                try:
                    await read_each(context, instance, "library", take, rows=("id", "title", *keys))
                except (ToolError, ServiceError):
                    unavailable.append(instance)
                else:
                    libraries.append((instance, library))
                done.add(instance)
        if scope.cancelled_caught:
            unavailable.extend(n for n in names if n not in done)
        # Each id in turn across every instance: a TVDB match anywhere beats a TMDB one.
        for key in keys:
            for instance, library in libraries:
                titles = _by_id(library, key)
                titled = [_titled(r, media, key, titles, kind, instance) for r in titled]
    return titled, unavailable


def _by_id(library: list[Any], key: str) -> dict[int, object]:
    titles: dict[int, object] = {}
    for entry in library:
        if isinstance(entry, dict) and (found := _id(entry.get(key))) is not None:
            title = entry.get("title")
            if found not in titles and isinstance(title, str) and title.strip():
                titles[found] = title
    return titles


def _titled(
    request: Request, media: str, key: str, titles: dict[int, object], kind: str, instance: str
) -> Request:
    if request.type != media or request.title is not None:
        return request
    wanted = request.tvdb_id if key == "tvdbId" else request.tmdb_id
    title = text(kind, "title", titles.get(wanted)) if wanted is not None else None
    if title is None:
        return request
    return request.model_copy(update={"title": title, "title_from": instance})


TOOLS: Final = (
    ToolSpec(
        name="seerr_requests",
        title="Seerr requests",
        description="Media requests stored in Seerr (or Overseerr or Jellyseerr), newest first: "
        "each one's type, status, the media's status, TMDB and TVDB ids, the media server's own id "
        "of the media (rating_key for plex_item, jellyfin_media_id for jellyfin_item or "
        "emby_item, null until Seerr has found it there), seasons and requester's display name. "
        "A title is given only where Sonarr's or Radarr's stored library holds that id; nothing "
        f"is looked up at TMDB. With tmdb_id, {SEARCH_TAKE} requests from offset (the newest, with "
        "none) are searched for it (Seerr has no filter for it): read on with next_offset to "
        "search older ones. " + person_code.SENTENCE,
        service=KIND,
        input_model=RequestsInput,
        output_model=Requests,
        run=requests,
        requests=("requests",),
        reads=(("sonarr", ("library",)), ("radarr", ("library",))),
    ),
    ToolSpec(
        name="seerr_request_counts",
        title="Seerr request counts",
        description="How many requests Seerr (or Overseerr or Jellyseerr) stores, by type and "
        "status.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Counts,
        run=request_counts,
        requests=("counts",),
    ),
)

SEERR: Final = ServiceKind(
    values=frozenset(
        {ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME, ValueKind.DISPLAY_NAME}
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("counts",),
    headers=headers,
    tools=TOOLS,
)
