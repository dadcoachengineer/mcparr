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

The request list filters by the requester (``requestedBy``, a Seerr user id: ``request.ts`` in
both, and both specifications list it) and by nothing a caller could give for a title or a TMDB
id. So a ``person`` is filtered by Seerr, and a title text by MCParr:

- ``GET /api/v1/user`` (``server/routes/user/index.ts``; ``take`` and ``skip``) lists the users with
  ``userType``, ``plexId`` and ``jellyfinUserId``. It is read only to find the user that a
  ``person`` code stands for. It holds emails too, which are never projected.

A local Seerr account has no media server account, so no ``person`` code. The option
``local_accounts`` of an instance can say who one is, by Seerr's user id. It is applied only to a
user Seerr marks as local, and the answer says that it comes from MCParr's setting. A code that no
account of any app has cannot be told apart without asking another app, which no tool does.

- ``GET /api/v1/request/{id}`` reads one stored request, with no TMDB call. No read tool sends
  it: the actions of :mod:`mcparr.writes.actions.seerr` read it.
- ``GET /api/v1/settings/radarr`` and ``/sonarr`` (the approval alone) give Seerr's stored
  servers, their API keys among the fields.
- ``GET /api/v1/movie/{id}`` and ``/tv/{id}`` make Seerr ask TMDB. The approval alone sends them,
  for the title and the episode count of the one request it asks about (PRD rule R1 names this
  exception). No read tool holds either rule.

No other search, discovery, movie, TV or media endpoint is used, and no read tool uses any: those
can look titles up at TMDB. To a read tool a
request's title comes from stored data only: the title Sonarr or Radarr holds for its TVDB or TMDB
id, read from each enabled instance's library (PRD section 5).
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Self

import anyio
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError

from mcparr import person_code
from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    PersonCode,
    as_app_dict,
    as_dict,
    as_list,
    check_cancelled,
    choose_instance,
    fold,
    get_json,
    library_item_key,
    masking,
    read,
    read_each,
    searchable,
    text,
    when,
    whole,
)
from mcparr.kinds.servarr import OffsetInput, headers, shown_range
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.shown import declare
from mcparr.tools.registry import (
    FREE_TEXT,
    BadArguments,
    ToolContext,
    ToolError,
    ToolInput,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "seerr"

# The most rows of ``local_accounts``.
MAX_LOCAL_ACCOUNTS: Final = 100


class LocalAccount(BaseModel):
    """One row of ``local_accounts``: which person a local Seerr account is."""

    model_config = ConfigDict(extra="forbid")

    seerr_user_id: int = Field(
        title="Seerr user ID",
        description="The number at the end of the user's page address in Seerr (/users/12)",
    )
    person: str = Field(
        title="Person code",
        description="The person value tautulli_history shows for them",
    )

    # A refusal names its field by its place, and no message repeats what was given.
    @field_validator("seerr_user_id", mode="before")
    @classmethod
    def _user_id(cls, value: object) -> object:
        if _id(value) is None or isinstance(value, float):
            raise ValueError("give the whole number at the end of the user's page in Seerr")
        return value

    @field_validator("person", mode="before")
    @classmethod
    def _code(cls, value: object) -> object:
        if not person_code.is_code(value):
            raise ValueError(
                f"not a person code. Give {person_code.PREFIX} and "
                f"{person_code.LENGTH} letters or digits, as tautulli_history shows it"
            )
        return value


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local_accounts: list[LocalAccount] = Field(
        default_factory=list,
        max_length=MAX_LOCAL_ACCOUNTS,
        title="Local accounts",
        description="Links a local Seerr account to a person. The ID is the number at the end of "
        "the user's page in Seerr (/users/12). The code is the `person` value in "
        "`tautulli_history`.",
        # For the Instances form: shown only with "Show advanced", and what adds a row.
        json_schema_extra={"x-advanced": True, "x-add": "Add account"},
    )

    @field_validator("local_accounts")
    @classmethod
    def _once_each(cls, rows: list[LocalAccount]) -> list[LocalAccount]:
        seen: set[int] = set()
        for index, row in enumerate(rows):
            if row.seerr_user_id in seen:
                # The row and column say which box of the form holds the second one.
                raise PydanticCustomError(
                    "listed_twice",
                    "the same Seerr user ID is there twice",
                    {"row": index, "column": "seerr_user_id"},
                )
            seen.add(row.seerr_user_id)
        return rows


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"api_key"}),
    required_parts=frozenset({"api_key"}),
    options=Options,
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("counts", "GET", "/api/v1/request/count"),
        RequestRule(
            "requests",
            "GET",
            "/api/v1/request",
            free_query=frozenset({"skip", "take", "filter", "mediaType", "requestedBy"}),
        ),
        RequestRule("users", "GET", "/api/v1/user", free_query=frozenset({"skip", "take"})),
        # One stored request: what the actions read. It asks TMDB nothing.
        RequestRule("request", "GET", "/api/v1/request/{id:int}"),
        # Read by seerr_approve_request alone. The first two return stored settings; the last two
        # make Seerr ask TMDB, and are the exception PRD rule R1 names.
        RequestRule("radarr_servers", "GET", "/api/v1/settings/radarr"),
        RequestRule("sonarr_servers", "GET", "/api/v1/settings/sonarr"),
        RequestRule("movie_details", "GET", "/api/v1/movie/{id:int}"),
        RequestRule("show_details", "GET", "/api/v1/tv/{id:int}"),
    ),
)


MAX_SEASONS: Final = 100
# With a ``tmdb_id`` the request list is read this far, newest first, and searched in MCParr:
# Seerr's list has no filter for a TMDB id, and no route that finds stored media by one answers
# without asking TMDB (see the module note).
SEARCH_TAKE: Final = 250
# A title text is matched by MCParr, on requests it reads this many at a time, newest first, until
# the limit is matched, this many are read or this many seconds have passed: at most four reads of
# the request list. The rest is read on with ``next_offset``.
SCAN_TAKE: Final = 500
SCAN_REQUESTS: Final = 2000
SCAN_SECONDS: Final = 20.0
# Seerr's users are read this many pages of this size at most, for a person code.
USERS_TAKE: Final = 100
MAX_USER_PAGES: Final = 5
_SEARCH_MAX: Final = 100
POOL: Final = anyio.CapacityLimiter(2)  # the threads that mask titles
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
    narrows = ("filter", "media_type", "tmdb_id", "search", "person")
    search: str | None = Field(
        default=None,
        min_length=1,
        max_length=_SEARCH_MAX,
        json_schema_extra={FREE_TEXT: True},
        description="Only requests whose title holds this text, in any case, with or without "
        "accents. The titles are "
        "Sonarr's and Radarr's, as shown here: a request neither library holds has none and "
        f"cannot match. MCParr reads up to {SCAN_REQUESTS} requests from `offset` (the newest, "
        "with none); the answer says how many, and `next_offset` reads on",
    )
    person: PersonCode | None = Field(
        default=None,
        description="Only this person's requests, by the `person` code of an earlier answer of "
        "any app (never an id or a name). A code no user in Seerr's list has is an error, not an "
        "empty answer. Where more than one Seerr account is this person, MCParr picks their "
        "requests itself, among as many as `search` reads",
    )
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
        "the offset the answer gives (see searched and total). With `search` too, both are "
        "matched on what `search` reads",
    )

    @field_validator("search")
    @classmethod
    def _plain_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        found = value.strip()
        # A text of accents alone folds to nothing, and nothing is in every title.
        if not fold(found).strip() or any(ord(c) < 32 or ord(c) == 127 for c in found):
            raise ValueError("search: give some text of a title, without control characters")
        return found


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
        "from: linking it to its media server account in Seerr gives it one, and MCParr's "
        "local_accounts setting can say who one is that Seerr cannot link, such as a managed "
        "Plex Home profile"
    )
    person_from: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="setting: the person code is what MCParr's local_accounts setting says of "
        "this local account, not from Seerr",
    )
    created: str | None
    updated: str | None
    local_account: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="True if the requester is a local Seerr account whose person is null",
    )


LOCAL_ACCOUNT: Final = (
    "A request here is by a local Seerr account, which has no media server account, so its "
    "person is null. Linking it to its media server account in Seerr gives it a code. For one "
    "that cannot be linked, such as a managed Plex Home profile, MCParr's local_accounts "
    "setting of this instance can say who it is. Without that only the requester's name can be "
    "compared, and a name isn't proof."
)
LINKED: Final = (
    "Where person_from is setting, the code is what MCParr's local_accounts setting says of that "
    "local account: Seerr does not say who it is."
)


class Requests(Paged):
    hidden_fields = ("places",)
    items_field = "requests"

    total: int | None = Field(  # type: ignore[assignment]
        description="Seerr's count of the list the requests were read from. With person it is "
        "that person's count only where Seerr did the filtering: where MCParr picks their "
        "requests itself, it counts the whole list"
    )
    requests: list[Request]
    searched: int | None = Field(
        description="With tmdb_id or search, or a person whose requests MCParr picks itself (more "
        "than one account is theirs, or a linked account where not every user was read): how many "
        "requests were read to find the matches, from offset on, of total. A request outside them "
        "is not searched. Empty otherwise"
    )
    untitled: int | None = Field(
        default=None,
        exclude_if=lambda value: not value,
        description="With search: how many of the requests read could not be matched, because no "
        "Sonarr or Radarr library that was read holds a title for them",
    )
    titles_unavailable: list[str] = Field(
        description="Sonarr and Radarr instances whose library could not be read for titles"
    )
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    next_offset: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The offset that reads on: the position after the last request read for this "
        "page, which with tmdb_id or search, or a person whose requests MCParr picks itself, is "
        "not the number of matches. Absent on the last page",
    )

    places: list[int] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With tmdb_id or search, or a person whose requests MCParr picks itself: "
        "each match's place in Seerr's list, counting from 0, so that offset can read on from "
        "just after any of them",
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
    # What the call asked and met, for the notes: not part of the answer.
    person_asked: str | None = Field(default=None, exclude=True)
    person_linked: bool = Field(default=False, exclude=True)
    person_scanned: bool = Field(default=False, exclude=True)
    text_asked: bool = Field(default=False, exclude=True)
    time_up: bool = Field(default=False, exclude=True)
    shrank: bool = Field(default=False, exclude=True)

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
        if self.searched == 0:
            return (
                f"Seerr gave no request from offset={start} on, though it counts {self.total}: "
                "those were not searched."
            )
        return None

    def unsure_words(self) -> str:
        return (
            "the next page may hold no match"
            if self.searched is not None
            else super().unsure_words()
        )

    def own_notes(self) -> list[str]:
        said = [LOCAL_ACCOUNT] if any(r.local_account for r in self.requests) else []
        if any(r.person_from for r in self.requests):
            said.append(LINKED)
        if self.shrank:
            said.append(
                "Requests were removed while MCParr read, so one may have been passed over: ask "
                "again."
            )
        if self.time_up:
            said.append("The time for reading ran out.")
        if self.text_asked:
            said.extend(self._title_notes())
        if self.person_asked is not None and not self.returned:
            said.extend(self._person_notes())
        return said

    def _person_notes(self) -> list[str]:
        """What an empty answer for a person leaves out, so that it is not read as no request."""
        said: list[str] = []
        if self.person_scanned and self.truncated and not self.text_asked:
            said.append(
                "No request read is by this person, and not all were read: this does not mean "
                "that they never requested anything."
            )
        if self.person_linked:
            said.append(
                "Only requests under this person's own account and the local accounts that "
                "MCParr's setting links to them are counted: not those under any other account "
                "(an unlinked local Seerr account, or another media server's)."
            )
        else:
            said.append(
                "Seerr lists only what was requested under this account: a request made under "
                "another one (a local Seerr account, or another media server's) is not counted."
            )
        return said

    def _title_notes(self) -> list[str]:
        """What a title search could not match, so that no match is not read as no request."""
        # Said of every title search, so that it tells nothing of this answer.
        said = [
            "Titles are compared as this answer shows them: text that MCParr does not show "
            "cannot match."
        ]
        if self.untitled:
            said.append(
                f"{self.untitled} of the requests read have no title in the Sonarr and Radarr "
                "libraries read, so whether their titles hold the text is not known."
            )
        if self.titles_unavailable:
            said.append(
                f"Not read for titles: {', '.join(self.titles_unavailable)}. A request only it "
                "holds a title for cannot match."
            )
        if not self.returned and (self.truncated or self.untitled or self.titles_unavailable):
            said.append("No match here does not mean that it was never requested.")
        return said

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
        if self.shrank:
            return f" (searched {what}; the list changed while it was read)"
        cut = ", and more matches than the limit shows" if self.truncated else ""
        if self.offset:
            return f" (searched {what}, the end{cut})"
        return f" (searched all {self.searched} requests{cut})"

    def text(self) -> str:
        shown = "?" if self.total is None else self.total
        by = "" if self.person_asked is None else f" by {self.person_asked}"
        counted = f"{self.returned} of {shown} requests{by}"
        if self.person_scanned:
            # Seerr's count is then of its whole list, not of the person's requests.
            noun = "request" if self.returned == 1 else "requests"
            counted = f"{self.returned} {noun}{by}, of {shown} in Seerr's list"
        lines = [
            f"{KIND} {self.instance}: {counted}"
            f"{'' if self.searched is not None else shown_range(self.returned, self.offset)}"
        ]
        if self.searched is not None:
            lines[0] += self._searched()
        for r in self.requests:
            name = r.title or f"tmdb {r.tmdb_id} tvdb {r.tvdb_id}"
            lines.append(f"{r.created or '?'}: {r.type} {name} ({r.status}), by {r.requester}")
        lines.extend(self.own_notes())
        return "\n".join(lines)


def _linked(context: ToolContext, instance: str) -> dict[int, str]:
    """``local_accounts`` of the instance: the person code by Seerr user id."""
    options = context.options(instance)
    if not isinstance(options, Options):
        return {}
    return {row.seerr_user_id: row.person for row in options.local_accounts}


def _person_of(user: object, linked: Mapping[int, str]) -> tuple[str | None, bool]:
    """The requester's person code, and whether it comes from the setting. The setting is applied
    only to a user Seerr marks as local: an account of a media server has its own code."""
    if isinstance(user, dict) and _is_local(user):
        found = linked.get(_id(user.get("id")) or 0)
        return found, found is not None
    return _person(user), False


async def _person_user(
    context: ToolContext, instance: str, person: str, linked: Mapping[int, str]
) -> int | None:
    """The Seerr user id that ``requestedBy`` takes for ``person``, from Seerr's own list of
    users, or None where one id cannot stand for them (more than one account is theirs, or the
    setting links one and not every user was read), so that the requests are picked by their
    person code. A code that no user has is an error: an empty list would read as "never
    requested"."""
    rows = {key for key, code in linked.items() if code == person}
    found: set[int] = set()
    own: set[int] = set()  # those of them with a media server account, not linked rows
    read_users = 0
    counted: int | None = None
    ended = False
    for _ in range(MAX_USER_PAGES):
        data = as_dict(
            await read(context, instance, "users", query={"take": USERS_TAKE, "skip": read_users}),
            KIND,
            instance,
        )
        users = as_list(data.get("results"), KIND, instance)
        counted = whole(as_dict(data.get("pageInfo"), KIND, instance).get("results"))
        read_users += len(users)
        declare(
            ValueKind.DISPLAY_NAME,
            (u.get("displayName") for u in users if isinstance(u, dict)),
        )
        for user in users:
            code, from_setting = _person_of(user, linked)
            if code != person or (key := _id(user.get("id"))) is None:
                continue
            found.add(key)
            if not from_setting:
                own.add(key)
        ended = len(users) < USERS_TAKE or (counted is not None and read_users >= counted)
        if ended:
            break
    every = ended and (counted is None or read_users >= counted)
    # A linked row beyond the users read may be theirs: the requests themselves will tell.
    if rows and not every:
        return None
    # Two accounts of a media server with one code are not one person MCParr can vouch for.
    if len(own) > 1:
        raise BadArguments("person: more than one Seerr user has that code")
    if len(found) > 1:
        return None
    if found:
        return found.pop()
    if not every:
        raise BadArguments(
            f"person: not among the {read_users} Seerr users read, and not all were read: this "
            "is not an answer that they never requested. Narrow by title with search, and read "
            "the requesters"
        )
    if rows:
        raise BadArguments(
            "person: no user Seerr lists has that code. The local_accounts setting links it to a "
            "Seerr user ID that no local account in Seerr's list has: this is not an answer that "
            "they never requested. Narrow by title with search, and read the requesters"
        )
    raise BadArguments(
        "person: no user Seerr lists has that code, and local_accounts links none to it. It may "
        "be a removed user, or a person of another media server: this is not an answer that they "
        "never requested. A local Seerr account has no code unless the setting gives it one. "
        "Narrow by title with search, and read the requesters"
    )


async def _read_requests(
    context: ToolContext, instance: str, query: dict[str, str | int]
) -> tuple[list[dict[str, Any]], int | None]:
    """A page of Seerr's request list, and Seerr's count of the whole list."""
    data = as_dict(await read(context, instance, "requests", query=query), KIND, instance)
    results = as_list(data.get("results"), KIND, instance)
    page = as_dict(data.get("pageInfo"), KIND, instance)
    return [as_dict(r, KIND, instance) for r in results], whole(page.get("results"))


def _declare_requesters(results: list[dict[str, Any]]) -> None:
    declare(
        ValueKind.DISPLAY_NAME,
        (
            r["requestedBy"].get("displayName")
            for r in results
            if isinstance(r.get("requestedBy"), dict)
        ),
    )


def _placed(
    results: list[dict[str, Any]],
    arguments: RequestsInput,
    linked: Mapping[int, str],
    person: str | None = None,
) -> list[tuple[int, dict[str, Any]]]:
    """Each request that fits ``tmdb_id`` and ``person``, with its place among the requests
    Seerr lists."""
    return [
        (arguments.offset + at, r)
        for at, r in enumerate(results)
        if (arguments.tmdb_id is None or _tmdb_of(r) == arguments.tmdb_id)
        and (person is None or _person_of(r.get("requestedBy"), linked)[0] == person)
    ]


@dataclass(frozen=True)
class _Scan:
    """What a title search read and met."""

    results: list[dict[str, Any]]
    reported: int | None
    matches: list[tuple[int, Request]]
    untitled: int
    time_up: bool
    # Seerr's count fell between two reads: requests were removed, and one may have moved into
    # the pages already read.
    shrank: bool


def _matching(
    candidates: list[tuple[int, dict[str, Any]]],
    libraries: _Libraries,
    wanted: str | None,
    linked: Mapping[int, str],
) -> tuple[list[tuple[int, Request]], int]:
    """The candidates whose title, as the answer shows it, holds ``wanted`` (all of them without
    it), and how many have no title to compare. A request listed twice, as one is when another is
    made while the pages are read, is matched once. Run in a worker thread: it masks every
    title."""
    matches: list[tuple[int, Request]] = []
    seen: set[int] = set()
    untitled = 0
    for at, raw in candidates:
        check_cancelled()  # a cancelled call frees its thread at the next request
        request = _request(raw, linked)
        if request.request_id is not None:
            if request.request_id in seen:
                continue
            seen.add(request.request_id)
        request = libraries.titled(request)
        if wanted is None:
            matches.append((at, request))
        elif request.title is None:
            untitled += 1
        elif wanted in fold(searchable(request.title)):
            matches.append((at, request))
    return matches, untitled


async def _scan(
    context: ToolContext,
    instance: str,
    arguments: RequestsInput,
    query: dict[str, str | int],
    libraries: _Libraries,
    wanted: str | None,
    linked: Mapping[int, str],
    person: str | None,
) -> _Scan:
    """Seerr's list from ``offset`` on, read until ``limit`` requests match the title text and
    ``person``, the list ends, or the bound on requests or time is reached."""
    results: list[dict[str, Any]] = []
    stop = time.monotonic() + SCAN_SECONDS
    time_up = False
    counted: int | None = None
    shrank = False
    while True:
        rows, reported = await _read_requests(
            context,
            instance,
            {**query, "take": SCAN_TAKE, "skip": arguments.offset + len(results)},
        )
        rows = rows[:SCAN_TAKE]
        if counted is not None and reported is not None and reported < counted:
            shrank = True
        counted = reported if reported is not None else counted
        # After the read, so that an answer that is not Seerr's is said to be that.
        if wanted is not None and not any(context.instances(kind) for kind, _, _ in _LIBRARIES):
            raise BadArguments(
                "search: a request's title comes from Sonarr or Radarr, and neither is set up, so "
                "no title can be searched. This says nothing of what was requested"
            )
        results.extend(rows)
        # Every name read is declared before any title is compared, so that no title is matched
        # on a name that the answer hides.
        _declare_requesters(results)
        candidates = _placed(results, arguments, linked, person)
        await libraries.load({r.get("type") for _, r in candidates})
        matches, untitled = await masking(POOL, _matching, candidates, libraries, wanted, linked)
        read_to = arguments.offset + len(results)
        if (
            len(matches) >= arguments.limit
            or len(rows) < SCAN_TAKE
            or len(results) >= SCAN_REQUESTS
            or (reported is not None and read_to >= reported)
        ):
            break
        if time.monotonic() > stop:
            time_up = True
            break
    return _Scan(results, reported, matches, untitled, time_up, shrank)


async def requests(context: ToolContext, arguments: RequestsInput) -> Requests:
    instance = choose_instance(context, KIND, arguments.instance)
    wanted = None if arguments.search is None else fold(arguments.search)
    linked = _linked(context, instance)
    query: dict[str, str | int] = {}
    if arguments.filter is not None:
        query["filter"] = arguments.filter.value
    if arguments.media_type is not None:
        query["mediaType"] = arguments.media_type.value
    # The person whose requests MCParr picks itself, where Seerr's filter cannot.
    picked: str | None = None
    if arguments.person is not None:
        user_id = await _person_user(context, instance, arguments.person, linked)
        if user_id is None:
            picked = arguments.person
        else:
            query["requestedBy"] = user_id
    searching = wanted is not None or arguments.tmdb_id is not None or picked is not None
    libraries = _Libraries(context)
    untitled = None
    time_up = shrank = False
    if wanted is None and picked is None:
        take = SEARCH_TAKE if searching else arguments.limit
        read_results, reported = await _read_requests(
            context, instance, {**query, "take": take, "skip": arguments.offset}
        )
        candidates = _placed(read_results, arguments, linked)
        shown_results = candidates[: arguments.limit]
        matched = len(candidates)
        _declare_requesters([r for _, r in shown_results])
        found = [_request(r, linked) for _, r in shown_results]
        await libraries.load({r.type for r in found})
        found = [libraries.titled(r) for r in found]
        places = [at for at, _ in shown_results]
    else:
        scan = await _scan(context, instance, arguments, query, libraries, wanted, linked, picked)
        read_results, reported, time_up = scan.results, scan.reported, scan.time_up
        shrank = scan.shrank
        matched = len(scan.matches)
        untitled = scan.untitled
        found = [r for _, r in scan.matches[: arguments.limit]]
        places = [at for at, _ in scan.matches[: arguments.limit]]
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
            titles_unavailable=libraries.unavailable,
            offset=arguments.offset,
            # An empty page leads nowhere, even where Seerr counts more than it gives.
            next_offset=shown_to if more and found else None,
            counted=reported is not None,
            person_asked=arguments.person,
            person_linked=arguments.person in linked.values(),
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
        # Nothing given from an offset below Seerr's count: those were not searched, and there is
        # no further offset to name.
        missing = past_end and reported is not None and reported > arguments.offset
        cut = len(found) < matched
        output = Requests(
            instance=instance,
            total=total,
            returned=len(found),
            truncated=unread or cut or missing or shrank,
            requests=found,
            searched=len(read_results),
            untitled=untitled,
            titles_unavailable=libraries.unavailable,
            offset=arguments.offset,
            next_offset=(places[-1] + 1) if cut else (read_to if unread else None),
            places=places,
            person_asked=arguments.person,
            person_linked=arguments.person in linked.values(),
            person_scanned=picked is not None,
            text_asked=wanted is not None,
            time_up=time_up,
            shrank=shrank,
        )
    return output


def _is_local(user: object) -> bool:
    """Whether the requester is a local Seerr account (``UserType`` 2), which has no media server
    account to make a person's code from."""
    return isinstance(user, dict) and whole(user.get("userType")) == _LOCAL


def _tmdb_of(item: dict[str, Any]) -> int | None:
    media = item.get("media")
    return _id(media.get("tmdbId")) if isinstance(media, dict) else None


def _request(item: dict[str, Any], linked: Mapping[int, str]) -> Request:
    media = item.get("media")
    media = media if isinstance(media, dict) else {}
    is_4k = item.get("is4k") is True
    kind = item.get("type")
    status = whole(item.get("status"))
    media_status = whole(media.get("status4k" if is_4k else "status"))
    requester = item.get("requestedBy")
    seasons = item.get("seasons")
    person, from_setting = _person_of(requester, linked)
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
        person=person,
        person_from="setting" if from_setting else None,
        created=when(item.get("createdAt")),
        updated=when(item.get("updatedAt")),
        local_account=_is_local(requester) and not from_setting,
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


class _Libraries:
    """The titles Sonarr's and Radarr's stored libraries hold, for one call. A library is read
    once, when a request first needs it, and all of them within TITLES_DEADLINE_SECONDS of
    reading: past that, the libraries not yet read are named in ``unavailable`` and the requests
    keep the titles found."""

    def __init__(self, context: ToolContext) -> None:
        self._context = context
        self._left = TITLES_DEADLINE_SECONDS
        # By kind: each instance read, and its titles by each id.
        self._titles: dict[str, list[tuple[str, dict[str, dict[int, object]]]]] = {}
        self.unavailable: list[str] = []

    async def load(self, media: set[Any]) -> None:
        """Read the libraries that hold titles of these types (``movie``, ``tv``)."""
        for kind, held, keys in _LIBRARIES:
            if held in media and kind not in self._titles:
                self._titles[kind] = await self._load(kind, keys)

    async def _load(
        self, kind: str, keys: tuple[str, ...]
    ) -> list[tuple[str, dict[str, dict[int, object]]]]:
        libraries: list[tuple[str, dict[str, dict[int, object]]]] = []
        names = self._context.instances(kind)
        done: set[str] = set()
        if self._left <= 0:
            self.unavailable.extend(names)
            return libraries
        began = anyio.current_time()
        with anyio.move_on_after(self._left) as scope:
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
                    await read_each(
                        self._context, instance, "library", take, rows=("id", "title", *keys)
                    )
                except (ToolError, ServiceError):
                    self.unavailable.append(instance)
                else:
                    libraries.append((instance, {key: _by_id(library, key) for key in keys}))
                done.add(instance)
        self._left -= anyio.current_time() - began
        if scope.cancelled_caught:
            self._left = 0
            self.unavailable.extend(n for n in names if n not in done)
        return libraries

    def titled(self, request: Request) -> Request:
        """``request`` with the title a loaded library holds for its id, if one does."""
        for kind, media, keys in _LIBRARIES:
            # Each id in turn across every instance: a TVDB match anywhere beats a TMDB one.
            for key in keys:
                for instance, titles in self._titles.get(kind, []):
                    request = _titled(request, media, key, titles[key], kind, instance)
        return request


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
        "search older ones. search narrows by a title's text and person by a person code. "
        + person_code.SENTENCE,
        service=KIND,
        input_model=RequestsInput,
        output_model=Requests,
        run=requests,
        requests=("requests", "users"),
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
