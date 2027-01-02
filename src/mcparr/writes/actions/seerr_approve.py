"""``seerr_approve_request``: approve pending requests in Seerr, Overseerr or Jellyseerr, movies
and shows in one list.

Each approval is ``POST /api/v1/request/{id}/approve`` with no body and no query. What follows is
from the source of Seerr (https://github.com/seerr-team/seerr, MIT, tag ``v3.5.2``), of
Jellyseerr (the same repository, tag ``v2.7.3``) and of Overseerr
(https://github.com/sct/overseerr, MIT, tag ``v1.35.0``); facts alone, no code of theirs.

- ``server/routes/request.ts``, ``/:requestId/:status``: Seerr answers 409 for a request that is
  not pending and 404 for an unknown id, and for any error inside the handler too, so a 404 says
  nothing of what became of the request. Jellyseerr and Overseerr approve a request in any state:
  MCParr's own look at the status, at the preview and right before each send, is what holds
  there.
- ``server/subscriber/MediaRequestSubscriber.ts``: an approved request is sent to the default
  Radarr or Sonarr of its kind (4K or not), or to the server it names. Seerr 3 takes the named
  one only where it is of the same kind; Jellyseerr and Overseerr do not look. With no server to
  take it the request stays approved and nothing is sent. A 200 does not show that anything
  arrived: where the app cannot be reached, Seerr 3 marks the request failed, and the others can
  leave it approved. A show whose TVDB id it cannot find is deleted.
- ``server/api/servarr/sonarr.ts``: for a series Sonarr already has, Seerr monitors it and the
  asked seasons and then asks for ``MissingEpisodeSearch``, which Sonarr runs over every
  monitored, aired, missing episode of the series, not of the asked seasons alone.
- ``server/lib/settings/index.ts``: ``preventSearch`` asks for no search; ``tagRequests`` adds a
  tag with the requester's number and name.
- ``server/routes/settings/radarr.ts`` and ``sonarr.ts``: ``GET /api/v1/settings/radarr`` and
  ``/sonarr`` return the stored servers, their API keys and addresses among the fields. Only
  ``id``, ``is4k``, ``isDefault``, ``preventSearch`` and ``tagRequests`` are kept; the keys and
  addresses are declared so that they are masked, and dropped.
- ``server/routes/movie.ts`` and ``tv.ts``: ``GET /api/v1/movie/{id}`` and ``/tv/{id}`` ask TMDB
  (Seerr 3 can be set to another provider for shows) and give the title, the date and, for a
  show, ``episodeCount`` of each season. This action alone reads them, for the requests it asks
  about: PRD rule R1 names the exception.

The action reads a configured Sonarr's series and episodes (GET alone), to count what a Sonarr
that has the show would search, and its series to see that a season reached it.

One call is one question at most. Several requests are sent one by one after one yes
(:class:`~mcparr.writes.spec.SendsEach`): each is read again right before its own send, one that
changed is left unsent, and the first other end that is not as planned stops the rest. Requests for
one show go one at a time (:func:`group`, :func:`watch`), since Seerr hands them on after it
answers.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final, cast

import anyio
from pydantic import Field

from mcparr.kinds.common import InstanceName
from mcparr.outbound.client import ServiceError
from mcparr.outbound.rules import _json_value
from mcparr.safety import masker
from mcparr.safety.masker import declare_for_call
from mcparr.safety.urls import host_literals, url_literals
from mcparr.tools.registry import ToolError, ToolInput
from mcparr.writes.actions import seerr
from mcparr.writes.actions.arr_search import released
from mcparr.writes.classes import ActionClass, Audience, Confirmer, Effect, PersonReason
from mcparr.writes.spec import (
    ActionSpec,
    ApplyContext,
    ApplyResult,
    Arrival,
    Change,
    ExpectedRequest,
    Outcome,
    OutcomeWords,
    Plan,
    PlanContext,
    PlanRefused,
    SendsEach,
    Target,
    Watch,
)
from mcparr.writes.wclient import WriteRefused, WriteUnknown
from mcparr.writes.wrules import WriteRule

APPROVE: Final = WriteRule(
    name="seerr_request_approve",
    method="POST",
    path="/api/v1/request/{request_id:int}/approve",
)

MOST: Final = 25
# All the title lookups together, and the reading of Sonarr: a slow one costs the title or the
# count, and the question is still asked.
LOOKUP_SECONDS: float = 10.0
SONARR_SECONDS: float = 8.0
_LOOKUPS_AT_ONCE: Final = 5
_APPROVED: Final = 2
_FAILED: Final = 4
_COMPLETED: Final = 5
_CHANGE: Final = Change("approved", False, True)
_APPS: Final = {"movie": "Radarr", "tv": "Sonarr"}
_SERVER_READS: Final = {"movie": "radarr_servers", "tv": "sonarr_servers"}
_DETAIL_READS: Final = {"movie": "movie_details", "tv": "show_details"}
_MAX_SEASONS_NAMED: Final = 10

TOLD: Final = "The person who asked, and Seerr's channels, may be told. MCParr can't undo it."
TOLD_EACH: Final = "The people who asked, and Seerr's channels, may be told. MCParr can't undo it."
AVAILABLE: Final = "Seerr already lists it as available."
TAGGED: Final = "Seerr also tags it with the requester's name."
COUNT_UNKNOWN: Final = "Episode count not known."
SEASON_PACK: Final = "A season pack can hold more."
WHOLE_SERIES: Final = (
    "If Sonarr already has the series, it can also search its missing episodes in other seasons."
)
MAY_NOT_HAVE_AIRED: Final = "Listed episodes may not have aired."
COMPLETED_NOTE: Final = "Seerr marked it completed, as it does for media it already has."
FAILED_NOTE: Final = (
    "Seerr marked it failed: it could not send it to Sonarr or Radarr. Retry it in Seerr."
)
GONE_NOTE: Final = "The request is no longer in Seerr. Seerr removes one it finds no TVDB id for."
HANDED: Final = (
    "Seerr hands it to Sonarr or Radarr after answering; MCParr has not checked that it arrived."
)


class RequestWanted(ToolInput):
    request_id: Annotated[int, Field(ge=1, le=seerr._MAX_ID)] = Field(
        description="Seerr's own id of the request (seerr_requests: request_id)"
    )
    tmdb_id: Annotated[int, Field(ge=1, le=seerr._MAX_ID)] = Field(
        description="Its TMDB id (seerr_requests: tmdb_id); another one is refused"
    )
    media_type: str = Field(
        pattern=r"^(movie|tv)$", max_length=5, description="movie or tv (seerr_requests: type)"
    )


class ApproveRequestInput(ToolInput):
    instance: InstanceName | None = Field(
        default=None,
        description="The Seerr instance to change; may be left out when there is one",
    )
    requests: Annotated[list[RequestWanted], Field(min_length=1, max_length=MOST)] = Field(
        description="Every request to approve, movies and shows together"
    )
    dry_run: bool = Field(default=False, description="true to preview alone, without asking")
    confirm_token: Annotated[
        str | None,
        Field(
            pattern=r"^[A-Za-z0-9_-]{1,128}$",
            max_length=128,
            description="The code from the preview of this same change. Leave it out to preview",
        ),
    ] = None


# --- the reads ------------------------------------------------------------------------------------


async def _read_json(context: PlanContext, instance: str, rule: str, **arguments: Any) -> Any:
    client = context.client(instance)
    try:
        response = await client.send(rule, **arguments)
    finally:
        await client.aclose()
    found = _json_value(response.content)
    if found is None:
        raise seerr._unexpected()
    return found[0]


@dataclass(frozen=True)
class _Server:
    id: int
    is_4k: bool
    default: bool
    prevent_search: bool
    tags: bool


async def _servers(
    context: PlanContext, instance: str, kind: str
) -> tuple[tuple[_Server, ...], tuple[masker.Literal, ...]]:
    """Seerr's stored servers of ``kind``, and the keys and addresses its answer holds, which are
    declared and kept nowhere else."""
    found = await _read_json(context, instance, _SERVER_READS[kind])
    if not isinstance(found, list) or not all(isinstance(one, dict) for one in found):
        raise seerr._unexpected()
    servers: list[_Server] = []
    declared: list[masker.Literal] = []
    for one in found:
        key, host, url = one.get("apiKey"), one.get("hostname"), one.get("externalUrl")
        if isinstance(key, str) and key.strip():
            declared.append(masker.Literal(key, masker.Category.CREDENTIAL))
        if isinstance(host, str) and host.strip():
            declared += host_literals(host)
        if isinstance(url, str) and url.strip():
            declared += url_literals(url, users=True, hosts=True)
        number = one.get("id")
        flags = [one.get(n) for n in ("is4k", "isDefault", "preventSearch", "tagRequests")]
        if type(number) is not int or not all(type(flag) is bool for flag in flags):
            raise PlanRefused(
                "unexpected_answer",
                "Seerr's answer was not what MCParr expects.",
                declared=tuple(declared),
            )
        servers.append(_Server(number, *(flag is True for flag in flags)))
    return tuple(servers), tuple(declared)


def _server_of(servers: tuple[_Server, ...], server_id: object, is_4k: bool) -> _Server | None:
    """The server every one of the three apps would send the request to, or None."""
    if server_id is None or (type(server_id) is int and server_id < 0):
        return next((one for one in servers if one.default and one.is_4k is is_4k), None)
    return next((one for one in servers if one.id == server_id and one.is_4k is is_4k), None)


def _no_server(kind: str, request: Mapping[str, Any], is_4k: bool) -> str:
    """Why no server can be named. With no server set on the request, each app takes the default
    of its kind and sends nothing without one. With one set that is not of its kind, the apps
    differ: one goes to the default, the others to that id or nowhere."""
    app, server_id = _APPS[kind], request.get("serverId")
    size = "4K" if is_4k else "non-4K"
    if server_id is None or (type(server_id) is int and server_id < 0):
        return (
            f"Seerr has no default {size} {app} server for this request, so approving it would "
            "send nothing."
        )
    return (
        f"It names a {app} server that Seerr does not have as a {size} one, so MCParr cannot tell "
        "where approving it would send it."
    )


@dataclass(frozen=True)
class _One:
    """One request as it was just read."""

    facts: dict[str, Any]
    name: str
    declared: tuple[masker.Literal, ...]
    tvdb_id: int | None


# The media statuses, by Seerr's number, that approving a request moves to 3, ``processing``:
# unknown, pending, blocklisted (deleted on Overseerr) and deleted, so every one but processing,
# partly available and available (``updateParentStatus``). The three apps do it alike.
_MOVED_BY_APPROVING: Final = (1, 2, 6, 7)
_PROCESSING: Final = 3


def _as_asked(now: Mapping[str, Any], asked: Mapping[str, Any]) -> bool:
    """Whether a request is still the one a yes was given to. The approval of another request for
    the same title, one of this call's included, moves the media to ``processing``; that move
    alone is passed over."""
    if now == dict(asked):
        return True
    return asked.get("media_code") in _MOVED_BY_APPROVING and now == {
        **asked,
        "media_code": _PROCESSING,
        "media_status": seerr._MEDIA[_PROCESSING],
    }


def _certain(request: dict[str, Any], kind: str) -> None:
    """A movie is one by the request's type, the media's and no season; a show the same way."""
    media, seasons = request.get("media"), request.get("seasons")
    if not (
        isinstance(media, dict)
        and media.get("mediaType") == kind
        and isinstance(seasons, list)
        and bool(seasons) == (kind == "tv")
    ):
        raise PlanRefused(
            "uncertain_type",
            "Seerr does not say clearly whether this request is for a movie or a show.",
        )


def _emails(request: dict[str, Any]) -> tuple[masker.Literal, ...]:
    """The account emails the answer holds, which are not returned."""
    found = []
    for who in ("requestedBy", "modifiedBy"):
        user = request.get(who)
        email = user.get("email") if isinstance(user, dict) else None
        if isinstance(email, str) and email.strip():
            found.append(masker.Literal(email, masker.Category.EMAIL))
    return tuple(found)


async def _read_one(
    context: PlanContext,
    instance: str,
    request_id: int,
    servers: Mapping[str, tuple[_Server, ...]] | None = None,
    wanted: RequestWanted | None = None,
) -> tuple[_One, tuple[masker.Literal, ...]]:
    """The request and the server it would go to. ``servers`` are those already read for this
    preview; without them they are read now, and what that answer declares is returned."""
    request = await seerr._read_request(context, instance, request_id)
    found_id, kind, tmdb_id, status = seerr._checked(request)
    if found_id != request_id:
        raise seerr._unexpected()
    if status != seerr._PENDING:
        said = seerr._STATUS.get(status)
        what = "not pending" if said is None else f"not pending, it is {said}"
        raise PlanRefused("not_pending", f"This request is {what}.", declared=_emails(request))
    if wanted is not None and (tmdb_id, kind) != (wanted.tmdb_id, wanted.media_type):
        raise PlanRefused(
            "target_mismatch",
            "It is for another TMDB id or another type than was given. Look it up again.",
            declared=_emails(request),
        )
    _certain(request, kind)
    facts = seerr._facts(request)
    extra: tuple[masker.Literal, ...] = ()
    if servers is None:
        found, extra = await _servers(context, instance, kind)
    else:
        found = servers[kind]
    server = _server_of(found, request.get("serverId"), facts["is_4k"])
    if server is None:
        raise PlanRefused("no_server", _no_server(kind, request, facts["is_4k"]), declared=extra)
    # The number too: ``media_status`` says nothing of several of them.
    code = request["media"].get("status4k" if facts["is_4k"] else "status")
    facts["media_code"] = code if type(code) is int else None
    facts["server_id"] = server.id
    facts["prevent_search"] = server.prevent_search
    facts["tag_requests"] = server.tags
    _, name = seerr._requester(request)
    tvdb_id = request["media"].get("tvdbId")
    declared = (*seerr._declared(name), *_emails(request), *extra)
    return _One(facts, name, declared, tvdb_id if type(tvdb_id) is int else None), extra


# --- the title and the count ----------------------------------------------------------------------


@dataclass(frozen=True)
class _Looked:
    """What Seerr's lookup says: the title, the year and the episodes of each season."""

    title: str
    year: int | None
    episodes: Mapping[int, int]


async def _look_up(context: PlanContext, instance: str, kind: str, tmdb_id: int) -> _Looked | None:
    try:
        found = await _read_json(context, instance, _DETAIL_READS[kind], path={"id": tmdb_id})
    except (ServiceError, PlanRefused):
        return None
    if not isinstance(found, dict) or found.get("id") != tmdb_id:
        return None
    title = found.get("title" if kind == "movie" else "name")
    date = found.get("releaseDate" if kind == "movie" else "firstAirDate")
    if not isinstance(title, str) or not title.strip():
        return None
    year = None
    if isinstance(date, str) and date[:4].isascii() and date[:4].isdigit():
        year = int(date[:4])
    episodes: dict[int, int] = {}
    seasons = found.get("seasons")
    for season in seasons if isinstance(seasons, list) else ():
        if not isinstance(season, dict):
            continue
        number, count = season.get("seasonNumber"), season.get("episodeCount")
        if type(number) is int and type(count) is int and 0 <= count < 100_000:
            episodes[number] = count
    return _Looked(title, year, episodes)


async def _look_up_all(
    context: PlanContext, instance: str, wanted: list[RequestWanted]
) -> list[_Looked | None]:
    found: list[_Looked | None] = [None] * len(wanted)
    room = anyio.CapacityLimiter(_LOOKUPS_AT_ONCE)

    async def one(index: int) -> None:
        async with room:
            item = wanted[index]
            found[index] = await _look_up(context, instance, item.media_type, item.tmdb_id)

    with anyio.move_on_after(LOOKUP_SECONDS):
        async with anyio.create_task_group() as group:
            for index in range(len(wanted)):
                group.start_soon(one, index)
    return found


@dataclass(frozen=True)
class _Held:
    """What the one Sonarr that has a show would search: the aired episodes with no file of the
    asked seasons, and the monitored ones of the others."""

    asked: int
    others: int
    unlisted: tuple[int, ...]


async def _sonarr_counts(
    context: PlanContext, shows: list[_One], servers: tuple[_Server, ...]
) -> dict[int, _Held]:
    """By request id, for the shows the one enabled Sonarr has, where Seerr has one Sonarr server
    that is not 4K. With several, the request may go to another than MCParr reads. Whatever
    cannot be read is not known. A 4K show goes to a server MCParr cannot name, so it has none."""
    found: dict[int, _Held] = {}
    names = context.other_instances("sonarr")
    shows = [one for one in shows if not one.facts["is_4k"]]
    if len(names) != 1 or sum(not one.is_4k for one in servers) != 1 or not shows:
        return found
    with anyio.move_on_after(SONARR_SECONDS):
        try:
            client = context.other_client(names[0])
            listed = _json_value((await client.send("library")).content)
            if listed is None or not isinstance(listed[0], list):
                return found
            for show in shows:
                series = _series(listed[0], show)
                if series is None:
                    continue
                response = await client.send("episodes", query={"seriesId": series})
                episodes = _json_value(response.content)
                if episodes is not None:
                    held = _held(episodes[0], show.facts["seasons"])
                    if held is not None:
                        found[show.facts["request_id"]] = held
        except (ServiceError, ToolError):
            pass
    return found


def _series(library: list[Any], show: _One) -> int | None:
    """Sonarr's id of the show, by its TVDB id, else its TMDB id."""
    for key, wanted in (("tvdbId", show.tvdb_id), ("tmdbId", show.facts["tmdb_id"])):
        if not wanted:
            continue
        for series in library:
            if isinstance(series, dict) and series.get(key) == wanted:
                number = series.get("id")
                return number if type(number) is int else None
    return None


def _held(episodes: object, seasons: tuple[int, ...]) -> _Held | None:
    if not isinstance(episodes, list):
        return None
    asked = others = 0
    listed: set[int] = set()
    for episode in episodes:
        if not isinstance(episode, dict):
            return None
        season, file = episode.get("seasonNumber"), episode.get("hasFile")
        monitored = episode.get("monitored")
        if type(season) is not int or type(file) is not bool or type(monitored) is not bool:
            return None
        listed.add(season)
        if file or not released(episode.get("airDateUtc")):
            continue
        if season in seasons:
            asked += 1
        elif monitored:
            others += 1
    return _Held(asked, others, tuple(one for one in seasons if one not in listed))


# --- the words ------------------------------------------------------------------------------------


def _many(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _seasons_said(seasons: tuple[int, ...]) -> str:
    if len(seasons) > _MAX_SEASONS_NAMED:
        return f"{len(seasons)} seasons"
    word = "season" if len(seasons) == 1 else "seasons"
    return f"{word} {', '.join(str(one) for one in seasons)}"


def _listed(looked: _Looked | None, seasons: tuple[int, ...]) -> int | None:
    """The episodes of the asked seasons as Seerr lists them, or None where it has none for one:
    a season listed with no episode is one TMDB has no count for yet."""
    if looked is None or any(not looked.episodes.get(one) for one in seasons):
        return None
    return sum(looked.episodes[one] for one in seasons)


def _asked_count(looked: _Looked | None, held: _Held) -> int | None:
    """The episodes of the asked seasons: Sonarr's, and Seerr's for a season Sonarr does not list
    yet. None where Seerr has no count for such a season."""
    if not held.unlisted:
        return held.asked
    added = _listed(looked, held.unlisted)
    return None if added is None else held.asked + added


def _listed_said(looked: _Looked | None, seasons: tuple[int, ...]) -> str:
    listed = _listed(looked, seasons)
    if listed is None:
        return COUNT_UNKNOWN
    return f"{_many(listed, 'episode')} in the seasons asked for, as Seerr lists them."


def _show_sentences(
    facts: Mapping[str, Any], looked: _Looked | None, held: _Held | None
) -> list[str]:
    """The episode count of one show, and what else of the series can be searched."""
    searches = not facts["prevent_search"]
    if held is None:
        listed = _listed(looked, facts["seasons"])
        if listed is None:
            said = [COUNT_UNKNOWN]
        else:
            said = [f"{_listed_said(looked, facts['seasons'])[:-1]}; some may not have aired."]
            if searches:
                said.append(SEASON_PACK)
        return [*said, WHOLE_SERIES] if searches else said
    asked = _asked_count(looked, held)
    if asked is None:
        said = [
            f"Episode count not known: the Sonarr MCParr reads does not list "
            f"{_seasons_said(held.unlisted)} yet."
        ]
        return [*said, WHOLE_SERIES] if searches else said
    if not searches:
        becomes = "becomes" if asked == 1 else "become"
        said = [
            f"By the Sonarr MCParr reads, {_many(asked, 'missing episode')} of these seasons "
            f"{becomes} monitored."
        ]
    elif held.others:
        said = [
            f"Up to {_many(asked + held.others, 'episode')} to search, by the Sonarr MCParr "
            f"reads: {asked} in the seasons asked for, {held.others} in other seasons."
        ]
    elif asked:
        said = [f"Up to {_many(asked, 'episode')} to search, by the Sonarr MCParr reads."]
    else:
        said = ["The Sonarr MCParr reads has no aired episode without a file now."]
    if held.unlisted:
        named = _seasons_said(held.unlisted)
        said.append(
            f"That Sonarr does not list {named} yet: counted as Seerr lists "
            f"{'it' if len(held.unlisted) == 1 else 'them'}."
        )
    if searches and asked + held.others:
        said.append(SEASON_PACK)
    return said


def _show_count(
    facts: Mapping[str, Any], looked: _Looked | None, held: _Held | None
) -> tuple[str, bool]:
    """The count in the line of a show among several, and whether Seerr's list gave any of it."""
    if held is not None:
        asked = _asked_count(looked, held)
        if asked is None:
            return "episode count not known", False
        from_seerr = bool(held.unlisted)
        if facts["prevent_search"]:
            return f"{_many(asked, 'missing episode')} to monitor", from_seerr
        others = f" ({held.others} in other seasons)" if held.others else ""
        return f"up to {_many(asked + held.others, 'episode')} to search{others}", from_seerr
    listed = _listed(looked, facts["seasons"])
    if listed is None:
        return "episode count not known", False
    return f"{_many(listed, 'episode')} listed", True


def _kind(facts: Mapping[str, Any]) -> str:
    what = "movie" if facts["type"] == "movie" else "show"
    return f"4K {what}" if facts["is_4k"] else what


def _title(facts: Mapping[str, Any]) -> str:
    """The target by its ids, MCParr's words alone."""
    what = _kind(facts)
    return f"{what[:1].upper()}{what[1:]}, TMDB {facts['tmdb_id']}"


def _asked_by(one: _One) -> tuple[str, str]:
    """Who asked, as MCParr's words and the name, which is the app's text."""
    number = one.facts["requester_id"]
    if one.name.strip() and len(one.name) <= seerr._MAX_NAME:
        return "asked by ", one.name
    said = seerr._asked_by(number, one.name)
    return said[:1].lower() + said[1:], ""


def _label(one: _One, looked: _Looked | None, count: str | None) -> tuple[str, str, str]:
    """The request for people: the title, then MCParr's words, then the requester's name."""
    facts = one.facts
    year = "" if looked is None or looked.year is None else f", {looked.year}"
    seasons = ""
    if facts["type"] == "tv":
        seasons = f", {_seasons_said(facts['seasons'])}"
        if count is not None:
            seasons = f"{seasons}: {count}"
    by, name = _asked_by(one)
    title = f"TMDB {facts['tmdb_id']}" if looked is None else looked.title
    return title, f" ({_kind(facts)}{year}){seasons}, {by}", name


def _words_hidden(one: _One, identity: str) -> bool:
    by = seerr._asked_by(one.facts["requester_id"], one.name)
    words = (_title(one.facts), identity, _CHANGE.field)
    return not seerr._hides_only_the_name(words, by, one.name, seerr._declared(one.name))


def _link(facts: Mapping[str, Any]) -> str:
    return f"https://www.themoviedb.org/{facts['type']}/{facts['tmdb_id']}"


# --- the plan -------------------------------------------------------------------------------------


def _about(request_id: int, found: PlanRefused, several: bool) -> PlanRefused:
    """``found`` saying which request of several it is about, and that none is approved."""
    if not several:
        return PlanRefused(
            found.code,
            f"{found.message} MCParr does not approve it.",
            declared=found.declared,
        )
    return PlanRefused(
        found.code,
        f"Request {request_id}: {found.message} MCParr approves none of them.",
        declared=found.declared,
    )


async def plan(context: PlanContext, arguments: ApproveRequestInput) -> Plan:
    instance = seerr._instance(context, arguments.instance)
    wanted = arguments.requests
    several = len(wanted) > 1
    servers: dict[str, tuple[_Server, ...]] = {}
    declared: list[masker.Literal] = []
    for kind in ("movie", "tv"):
        if any(one.media_type == kind for one in wanted):
            servers[kind], found = await _servers(context, instance, kind)
            declared += found
    read: list[_One] = []
    for item in wanted:
        try:
            try:
                one, _ = await _read_one(context, instance, item.request_id, servers, wanted=item)
            except ServiceError as error:
                if error.status != 404:
                    raise
                raise PlanRefused("not_found", "Seerr has no request with this id.") from None
            identity = f"request:{item.request_id}:tmdb:{item.tmdb_id}"
            if _words_hidden(one, identity):
                raise PlanRefused(
                    "words_hidden",
                    "The masking settings hide the requester's name, and that would also hide "
                    "words that say which request this is.",
                )
        except PlanRefused as found:
            found = PlanRefused(found.code, found.message, declared=(*declared, *found.declared))
            raise _about(item.request_id, found, several) from None
        read.append(one)
        declared += one.declared
    looked = await _look_up_all(context, instance, wanted)
    held = await _sonarr_counts(
        context,
        [
            one
            for one in read
            if one.facts["type"] == "tv" and one.facts["media_status"] != "available"
        ],
        servers.get("tv", ()),
    )
    return _plan(read, looked, held, tuple(dict.fromkeys(declared)))


def _plan(
    read: list[_One],
    looked: list[_Looked | None],
    held: Mapping[int, _Held],
    declared: tuple[masker.Literal, ...],
) -> Plan:
    facts = [one.facts for one in read]
    parts = tuple(f"request:{f['request_id']}:tmdb:{f['tmdb_id']}" for f in facts)
    if len(read) == 1:
        one, found = read[0], looked[0]
        before: list[str] = []
        if found is None:
            before.append(f"Title not known. See {_link(one.facts)}")
        notes = [_unasked(one.facts)]
        if one.facts["media_status"] == "available":
            if one.facts["type"] == "tv":
                before.append(_listed_said(found, one.facts["seasons"]))
            before.append(AVAILABLE)
            notes.append(AVAILABLE)
        elif one.facts["type"] == "tv":
            before += _show_sentences(one.facts, found, held.get(one.facts["request_id"]))
        if one.facts["tag_requests"]:
            before.append(TAGGED)
            notes.append(TAGGED)
        return Plan(
            target=Target(identity=parts[0], title=_title(one.facts)),
            changes=(_CHANGE,),
            parts=parts,
            label=_label(one, found, None),
            facts=one.facts,
            person_reasons=(
                frozenset({PersonReason.SHOW}) if one.facts["type"] == "tv" else frozenset()
            ),
            declared=declared,
            before_send=tuple(before),
            unasked_notes=tuple(notes),
        )
    named: list[tuple[str, str, str]] = []
    items: list[str] = []
    listed = warn = False
    for one, found in zip(read, looked, strict=True):
        f = one.facts
        count = None
        if f["media_status"] == "available":
            if f["type"] == "tv":
                count, by_seerr = _show_count(f, found, None)
                listed = listed or by_seerr
                count = f"already available, {count}"
        elif f["type"] == "tv":
            sonarr = held.get(f["request_id"])
            count, by_seerr = _show_count(f, found, sonarr)
            listed = listed or by_seerr
            unsure = sonarr is None or _asked_count(found, sonarr) is None
            warn = warn or (unsure and not f["prevent_search"])
        title, between, name = _label(one, found, count)
        if f["media_status"] == "available" and f["type"] == "movie":
            between = f" (already available){between}"
        named.append((title, between, name))
        seasons = f", {_seasons_said(f['seasons'])}" if f["type"] == "tv" else ""
        by = seerr._asked_by(f["requester_id"], one.name)
        items.append(f"{_title(f)}{seasons}, {by[:1].lower()}{by[1:]}")
    # Two lines that read alike are told apart by their request ids.
    alike = Counter(named)
    for index, (title, between, name) in enumerate(named):
        if alike[title, between, name] > 1:
            named[index] = (title, f"{between}, request {facts[index]['request_id']}", name)
    before = []
    if listed:
        before.append(MAY_NOT_HAVE_AIRED)
    if warn:
        before.append(
            "For a series Sonarr already has, it can also search missing episodes of other seasons."
        )
    if any(found is None for found in looked):
        before.append("Where only a TMDB id shows, the title is not known.")
    if any(f["tag_requests"] for f in facts):
        before.append("Seerr also tags with the requester's name.")
    numbers = ",".join(str(number) for number in sorted(f["request_id"] for f in facts))
    return Plan(
        target=Target(identity=f"requests:{numbers}", title=f"{len(read)} requests"),
        changes=(_CHANGE,),
        parts=parts,
        items=tuple(items),
        named=tuple(named),
        # A person is asked for several whatever they are: the harness adds that reason.
        facts={"each": tuple(facts)},
        declared=declared,
        before_send=tuple(before),
    )


def split(plan: Plan) -> tuple[Plan, ...]:
    """The plan of each request of a plan of several."""
    each = plan.facts["each"]
    assert isinstance(each, tuple)  # noqa: S101 - _plan made it
    return tuple(
        Plan(
            target=Target(identity=identity, title=_title(facts)),
            changes=(_CHANGE,),
            parts=(identity,),
            label=label,
            facts=facts,
            declared=plan.declared,
        )
        for identity, label, facts in zip(plan.parts, plan.named, each, strict=True)
    )


# --- the send -------------------------------------------------------------------------------------


def _planned(plan: Plan) -> int:
    request_id = plan.facts.get("request_id")
    if type(request_id) is not int or plan.facts.get("status") != seerr._PENDING:
        raise ValueError("this plan names no one pending request")
    if plan.changes != (_CHANGE,):
        raise ValueError("this plan's change is not an approval")
    return request_id


def expected_request(plan: Plan) -> ExpectedRequest:
    """The one request the plan of one approval may send."""
    return ExpectedRequest(rule=APPROVE.name, path={"request_id": _planned(plan)})


def _unasked(facts: Mapping[str, Any]) -> str:
    app = _APPS[facts["type"]]
    if facts["prevent_search"]:
        return f"Seerr asks {app} for no search; it can still be downloaded later. {TOLD}"
    return f"{app} can search your indexers and download it. {TOLD}"


def meaning(plan: Plan) -> str:
    each = plan.facts.get("each")
    if isinstance(each, tuple):
        if all(f["prevent_search"] for f in each):
            return (
                "Seerr asks TMDB and sends each to Radarr or Sonarr, and asks for no search; "
                f"they can still be downloaded later. {TOLD_EACH}"
            )
        return (
            "Seerr asks TMDB and sends each to Radarr or Sonarr, which can search your indexers "
            f"and download. {TOLD_EACH}"
        )
    app = _APPS.get(str(plan.facts.get("type")), "Radarr or Sonarr")
    if plan.facts.get("prevent_search"):
        return (
            f"Seerr asks TMDB and sends it to {app}, and asks for no search; it can still be "
            f"downloaded later. {TOLD}"
        )
    return (
        f"Seerr asks TMDB and sends it to {app}, which can search your indexers and download it. "
        f"{TOLD}"
    )


def phrase(plan: Plan) -> str:
    return "Approve" if "each" in plan.facts else "Approve the request for"


async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
    """Read the request and Seerr's servers once more, send the request of
    :func:`expected_request` once, then read the request once. A 404 and an answer that was cut
    say nothing of what Seerr did."""
    request_id = _planned(plan)
    request = expected_request(plan)
    (instance,) = context.instances(seerr.KIND)
    try:
        found, extra = await _read_one(context, instance, request_id)
    except ServiceError as error:
        if error.status == 404:
            raise PlanRefused("not_found", "The request is gone from Seerr.") from None
        raise PlanRefused("unreadable", "Seerr could not be read right before the send.") from None
    if not _as_asked(found.facts, plan.facts):
        raise PlanRefused("changed", "It changed since you were asked.", declared=extra)
    try:
        await context.writer(instance).send(request.rule, path=request.path)
    except (WriteRefused, WriteUnknown) as error:
        if isinstance(error, WriteRefused) and error.status != 404:
            raise
        after = await _read_back(context, instance, plan)
        return ApplyResult(Outcome.UNKNOWN, after.observed, declared=extra)
    after = await _read_back(context, instance, plan)
    return ApplyResult(
        after.outcome, after.observed, notes=after.notes, keep_notes=True, declared=extra
    )


async def _read_back(context: ApplyContext, instance: str, plan: Plan) -> ApplyResult:
    """What the request looks like now."""
    request_id = _planned(plan)
    try:
        request = await seerr._read_request(context, instance, request_id)
        found_id, _, tmdb_id, status = seerr._checked(request)
    except ServiceError as error:
        if error.status == 404:
            gone = Change("status", "approved", "gone")
            return ApplyResult(Outcome.DRIFT, (gone,), notes=(GONE_NOTE,))
        return ApplyResult(Outcome.APPLIED_UNVERIFIED)
    except PlanRefused:
        return ApplyResult(Outcome.APPLIED_UNVERIFIED)
    other = tuple(
        Change(field, sent, got)
        for field, sent, got in (
            ("id", request_id, found_id),
            ("tmdbId", plan.facts.get("tmdb_id"), tmdb_id),
        )
        if sent != got and isinstance(sent, int)
    )
    if other:
        return ApplyResult(Outcome.DRIFT, other)
    if status in (_APPROVED, _COMPLETED):
        note = HANDED if status == _APPROVED else COMPLETED_NOTE
        return ApplyResult(Outcome.APPLIED, (Change("approved", True, True),), notes=(note,))
    got = Change("status", "approved", seerr._STATUS.get(status, "not known"))
    notes = (FAILED_NOTE,) if status == _FAILED else ()
    return ApplyResult(Outcome.DRIFT, (got,), notes=notes)


# --- one request of a show at a time -------------------------------------------------------------

# Why a request of a show that follows another of the same one was not sent.
HELD: Final = {
    Arrival.WAITING: (
        "MCParr has not yet seen Seerr pass another season of this show to Sonarr. Ask again in "
        "a minute"
    ),
    Arrival.BLIND: (
        "MCParr cannot see when Seerr is done passing another season of this show to Sonarr. Ask "
        "again in a minute"
    ),
    Arrival.FAILED: (
        "Seerr could not pass another season of this show to Sonarr. Look in Seerr, then ask again"
    ),
}


def group(plan: Plan) -> str | None:
    """Seerr hands a show to Sonarr after it answers: it looks the series up, then adds it, or
    saves the whole series back (``addSeries``). Two at once for one series can add it twice, or
    switch each other's season off. A movie has one request of each size, and a show Seerr has
    as available is handed to nothing."""
    facts = plan.facts
    if facts["type"] != "tv" or facts["media_status"] == "available":
        return None
    return f"{facts['tmdb_id']}:{facts['is_4k']}"


async def _monitored(
    context: PlanContext, name: str, tvdb_id: object, tmdb_id: object, seasons: tuple[int, ...]
) -> bool | None:
    """Whether the Sonarr ``name`` has the series with every one of ``seasons`` monitored. None
    where it cannot be read."""
    try:
        client = context.other_client(name)
        try:
            listed = _json_value((await client.send("library")).content)
        finally:
            await client.aclose()
    except (ServiceError, ToolError):
        return None
    if listed is None or not isinstance(listed[0], list):
        return None
    for key, wanted in (("tvdbId", tvdb_id), ("tmdbId", tmdb_id)):
        for series in listed[0]:
            if wanted and isinstance(series, dict) and series.get(key) == wanted:
                found = series.get("seasons")
                on = {
                    one.get("seasonNumber")
                    for one in (found if isinstance(found, list) else ())
                    if isinstance(one, dict) and one.get("monitored") is True
                }
                return set(seasons) <= on
    return False


async def _stored(context: PlanContext, instance: str, request_id: int) -> dict[str, Any]:
    """The request as Seerr stores it now, its account emails declared."""
    request = await seerr._read_request(context, instance, request_id)
    declare_for_call(_emails(request))
    return request


async def _one_server(context: PlanContext, instance: str) -> bool:
    """Whether Seerr has exactly one Sonarr server that is not 4K."""
    try:
        servers, declared = await _servers(context, instance, "tv")
    except (ServiceError, PlanRefused):
        return False
    declare_for_call(declared)
    return sum(not one.is_4k for one in servers) == 1


async def watch(context: PlanContext, plan: Plan) -> Watch:
    """What will show that Seerr has passed a show's request on. By Sonarr where the one MCParr
    reads is taken to be the one Seerr sends to, as for the count, and does not show the seasons
    monitored already. Else by the media's id of the series in Sonarr (``externalServiceId``),
    which Seerr stores once it is done, where it had none. Else nothing shows it."""
    (instance,) = context.instances(seerr.KIND)
    facts = plan.facts
    request_id, tmdb_id = _planned(plan), facts["tmdb_id"]
    seasons = cast(tuple[int, ...], facts["seasons"])
    key = "externalServiceId4k" if facts["is_4k"] else "externalServiceId"
    sonarr: str | None = None
    unset = False
    tvdb_id: object = None
    try:
        media = (await _stored(context, instance, request_id))["media"]
        tvdb_id, unset = media.get("tvdbId"), media.get(key) is None
    except (ServiceError, PlanRefused, KeyError, AttributeError):
        pass
    names = context.other_instances("sonarr")
    # Seasons that are on before the send would show nothing of it.
    if (
        not facts["is_4k"]
        and len(names) == 1
        and await _one_server(context, instance)
        and await _monitored(context, names[0], tvdb_id, tmdb_id, seasons) is False
    ):
        sonarr = names[0]

    async def look(context: PlanContext) -> Arrival:
        try:
            request = await _stored(context, instance, request_id)
        except ServiceError as error:
            # Seerr removes a show it finds no TVDB id for.
            return Arrival.FAILED if error.status == 404 else Arrival.WAITING
        except PlanRefused:
            return Arrival.WAITING
        status, media = request.get("status"), request.get("media")
        if status == _FAILED:
            return Arrival.FAILED
        # Marked complete, nothing is handed over.
        if status == _COMPLETED:
            return Arrival.ARRIVED
        if sonarr is not None:
            there = await _monitored(context, sonarr, tvdb_id, tmdb_id, seasons)
            return Arrival.ARRIVED if there else Arrival.WAITING
        if not unset:
            return Arrival.BLIND
        stored = isinstance(media, dict) and media.get(key) is not None
        return Arrival.ARRIVED if stored else Arrival.WAITING

    return look


APPROVE_REQUEST: Final = ActionSpec(
    name="seerr_approve_request",
    title="Approve a request",
    description=(
        "Approves pending requests in Seerr, Overseerr or Jellyseerr, movies and shows together, "
        "25 at most, and no more than the hourly limit of indexer changes (20 by default). Put "
        "every request the user asked for in one call. Seerr then sends each to Radarr or Sonarr, "
        "which can search your indexers and download; for a series Sonarr has, also its missing "
        "episodes of other seasons. The person who asked can be told, and MCParr can't undo it. "
        "Seerr refuses this with CSRF protection on."
    ),
    service=seerr.KIND,
    cls=ActionClass.INDEXER,
    effects=frozenset({Effect.SEARCH, Effect.NOTIFY, Effect.PROVIDER}),
    audience=Audience.REQUESTER,
    input_model=ApproveRequestInput,
    plan=plan,
    apply=apply,
    expected=expected_request,
    meaning=meaning,
    phrase=phrase,
    outcome_words=OutcomeWords(
        applied="Approved: {app} took it.",
        unverified="The approval was sent and {app} accepted it, but MCParr could not read it "
        "back. Look at the request in {app}.",
        drift="{app} accepted the approval, but the request does not read back as approved. Look "
        "at it in {app}.",
        unknown="MCParr cannot tell whether {app} approved it: the request may have reached "
        "it{status}. MCParr sent it once and does not retry. Look at the request in {app}.",
        refused="{app} refused the approval{status}. It was sent once and will not be again.",
        drift_detail="the request does not read back as approved",
    ),
    own_words=True,
    plan_reads=(
        "request",
        "radarr_servers",
        "sonarr_servers",
        "movie_details",
        "show_details",
    ),
    other_reads={"sonarr": ("library", "episodes")},
    write_rules=(APPROVE,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    at_once=True,
    plan_reasons=frozenset({PersonReason.MANY, PersonReason.SHOW}),
    sends_each=SendsEach(
        split=split,
        skips=frozenset({"changed", "not_pending", "not_found", "uncertain_type"}),
        done="approved",
        wanted=lambda arguments: len(cast(ApproveRequestInput, arguments).requests),
        group=group,
        watch=watch,
        held=HELD,
    ),
    items_capped=True,
    items_word="requests",
    idempotent=True,
    meaning_names_audience=True,
    # Seerr answers 404 for any error inside its handler.
    unknown_statuses=frozenset({404}),
    refusal_notes={
        403: "Seerr answers this way when its CSRF protection is on, which refuses an API key, "
        "or when the key may not manage requests.",
        409: "The request was not pending any more.",
    },
)
