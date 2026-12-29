"""``seerr_decline_request``: decline one pending request in Seerr, Overseerr or Jellyseerr.

The change is ``POST /api/v1/request/{id}/decline`` with no body and no query. Confirmed in
Seerr's source (https://github.com/seerr-team/seerr, tag ``v3.5.2``):

- ``server/routes/request.ts``: the route needs the permission to manage requests, which the API
  key has. It takes ``pending`` requests only and answers 409 for any other, sets the status to
  declined, saves and answers 200 with the request. It reads no body, and no route takes a
  reason. It answers 404 "Request not found." for an unknown id and also for any error inside
  the handler, so a 404 says nothing of what became of the request.
- ``server/subscriber/MediaRequestSubscriber.ts``: a decline sets every requested season to
  declined, a movie's media status back to unknown unless it is deleted, and a show's only from
  pending. Nothing is sent to Sonarr or Radarr, which only an approved request reaches.
- ``server/entity/MediaRequest.ts``: the person who asked is told (email, web push and what they
  set up, where the server has those on), and so is every notification agent of the server whose
  types include a decline. To write the message Seerr asks TMDB for the title.
- ``server/lib/watchlistsync.ts``: a title on a watchlist that Seerr syncs can be requested again
  by itself, once a decline has set its media status to unknown.
- ``server/routes/request.ts`` has no call that makes a declined request pending or approved
  again.
- ``server/index.ts``: with CSRF protection on, the server refuses a POST that has an API key
  alone.
- ``server/routes/request.ts``, ``GET /api/v1/request/{id}``: stored rows only, no TMDB call. Its
  ``requestedBy`` holds the account's email and other fields, of which the id and the display
  name alone are read. It holds no title.

Jellyseerr ``v2.7.3`` (the same repository) and Overseerr ``v1.35.0``
(https://github.com/sct/overseerr) decline a request in any state, and approve a declined one.
MCParr's own look at the status, at the preview and again right before the send, is what holds
there.

No title is shown: Seerr stores none for a request, and asking it for one would make it ask TMDB.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Final, Literal

from pydantic import Field

from mcparr.kinds.common import InstanceName, when
from mcparr.outbound.client import ServiceError
from mcparr.outbound.rules import _json_value
from mcparr.safety import masker
from mcparr.safety.fence import clean_text
from mcparr.safety.shown import current_setting
from mcparr.tools.registry import ToolInput
from mcparr.writes.classes import ActionClass, Audience, Confirmer, Effect
from mcparr.writes.spec import (
    ActionSpec,
    ApplyContext,
    ApplyResult,
    Change,
    ExpectedRequest,
    Outcome,
    Plan,
    PlanContext,
    PlanRefused,
    Target,
)
from mcparr.writes.wclient import WriteRefused, WriteUnknown
from mcparr.writes.wrules import WriteRule

KIND: Final = "seerr"

DECLINE: Final = WriteRule(
    name="seerr_request_decline",
    method="POST",
    path="/api/v1/request/{request_id:int}/decline",
)

_MAX_ID: Final = 2_147_483_647
_PENDING: Final = 1
_DECLINED: Final = 3
# ``MediaRequestStatus`` and ``MediaStatus`` (``server/constants/media.ts``), in MCParr's words.
_STATUS: Final = {1: "pending", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}
# A media status that says more than "not there yet": a decline can reset it. 6 is blocklisted on
# Seerr and Jellyseerr, and deleted on Overseerr.
_MEDIA: Final = {
    3: "processing",
    4: "partially available",
    5: "available",
    6: "blocklisted (on Overseerr: deleted)",
}
_MAX_SEASONS: Final = 100
# A longer display name is not cut, which could leave part of a hidden value: it is left out.
_MAX_NAME: Final = 200
_ADDRESS_FORM: Final = re.compile(r"[^\s@]+@[^\s@]+")


class DeclineRequestInput(ToolInput):
    instance: InstanceName | None = Field(
        default=None,
        description="The Seerr instance to change; may be left out when there is one",
    )
    request_id: Annotated[int, Field(ge=1, le=_MAX_ID)] = Field(
        description="Seerr's own id of the request, as seerr_requests gives it (request_id)"
    )
    tmdb_id: Annotated[int, Field(ge=1, le=_MAX_ID)] = Field(
        description="The TMDB id of the same request, as seerr_requests gives it (tmdb_id). The "
        "change is refused if the request with request_id has another one"
    )
    media_type: Literal["movie", "tv"] = Field(
        description="movie or tv: the type of the same request, as seerr_requests gives it"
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


def _instance(context: PlanContext, wanted: str | None) -> str:
    names = context.instances(KIND)
    if wanted is None and len(names) == 1:
        return names[0]
    if wanted is not None and wanted in names:
        return wanted
    raise PlanRefused(
        "no_instance",
        "There is no enabled Seerr instance of that name, or there is more than one and none "
        "was named.",
    )


def _unexpected() -> PlanRefused:
    return PlanRefused("unexpected_answer", "Seerr's answer was not what MCParr expects.")


async def _read_request(context: PlanContext, instance: str, request_id: int) -> dict[str, Any]:
    """The stored request: an object with no key twice (letter case apart)."""
    client = context.client(instance)
    try:
        response = await client.send("request", path={"id": request_id})
    finally:
        await client.aclose()
    found = _json_value(response.content)
    value = found[0] if found is not None else None
    if not isinstance(value, dict) or len(value) != len({key.casefold() for key in value}):
        raise _unexpected()
    try:
        json.dumps(value, allow_nan=False)
    except (ValueError, RecursionError):
        raise _unexpected() from None
    return value


def _checked(request: dict[str, Any]) -> tuple[int, str, int, int]:
    """The id, the type, the TMDB id and the status of a request."""
    request_id, kind, status = request.get("id"), request.get("type"), request.get("status")
    media = request.get("media")
    tmdb_id = media.get("tmdbId") if isinstance(media, dict) else None
    if (
        type(request_id) is not int
        or kind not in ("movie", "tv")
        or type(tmdb_id) is not int
        or type(status) is not int
    ):
        raise _unexpected()
    return request_id, kind, tmdb_id, status


def _not_pending(status: int) -> PlanRefused:
    said = _STATUS.get(status)
    what = "not pending" if said is None else f"not pending, it is {said}"
    return PlanRefused("not_pending", f"This request is {what}, so MCParr does not decline it.")


def _seasons(request: dict[str, Any]) -> tuple[int, ...]:
    """Every requested season's number. A list that cannot be read whole refuses: a part of it
    would understate what is declined."""
    seasons = request.get("seasons")
    if not isinstance(seasons, list) or len(seasons) > _MAX_SEASONS:
        raise _unexpected()
    numbers: set[int] = set()
    for season in seasons:
        number = season.get("seasonNumber") if isinstance(season, dict) else None
        if type(number) is not int or not 0 <= number < 10000:
            raise _unexpected()
        numbers.add(number)
    return tuple(sorted(numbers))


def _requester(request: dict[str, Any]) -> tuple[int | None, str]:
    """Seerr's number for the user who asked, and their display name or ``""``. Nothing else of
    the account is read: it holds an email."""
    user = request.get("requestedBy")
    if not isinstance(user, dict):
        return None, ""
    number, name = user.get("id"), user.get("displayName")
    return (
        number if type(number) is int else None,
        name if isinstance(name, str) else "",
    )


def _asked_by(number: int | None, name: str) -> str:
    who = "a user Seerr does not name" if number is None else f"Seerr user {number}"
    if not name.strip():
        return f"Asked by {who}"
    if len(name) > _MAX_NAME:
        return f"Asked by {who}, whose name is too long to show"
    return f"Asked by {name}"


def _declared(name: str) -> tuple[masker.Literal, ...]:
    """The requester's name, which MCParr masks as the settings say and never writes down. One in
    the form of an email address is that too, and is hidden where either kind is."""
    if not name.strip():
        return ()
    found = [masker.Literal(name, masker.Category.DISPLAY_NAME)]
    if _ADDRESS_FORM.fullmatch(name.strip()):
        found.append(masker.Literal(name, masker.Category.EMAIL))
    return tuple(found)


def _hides_only_the_name(
    own: tuple[str, ...], asked_by: str, name: str, declared: tuple[masker.Literal, ...]
) -> bool:
    """Whether hiding the requester's name hides nothing else of what the preview and the question
    are made of: each of ``own``, MCParr's words for this request, reads as with no name, and of
    ``asked_by`` the name alone is hidden. A word hidden beside it would tell the name, and could
    leave nobody able to tell which request this is."""
    setting = current_setting()
    hidden = tuple(
        one
        for one in declared
        if (
            one.category in setting.hidden
            if one.category is masker.Category.DISPLAY_NAME
            else one.category not in setting.restore
        )
    )
    if not hidden:
        return True
    values, nothing = masker.Declared(hidden), masker.Declared()
    if any(masker.mask(one, values) != masker.mask(one, nothing) for one in own):
        return False
    said = masker.mask(clean_text(asked_by), values)
    if name not in asked_by:  # too long to show, so it is not in the line
        return said == masker.mask(clean_text(asked_by), nothing)
    return said is not None and said.removeprefix("Asked by ") in masker.MARKERS


def _details(
    kind: str, seasons: tuple[int, ...], by: str, asked: str | None, media_status: str | None
) -> tuple[str, ...]:
    found: list[str] = []
    if kind == "tv":
        listed = ", ".join(str(number) for number in seasons)
        word = "Season" if len(seasons) == 1 else "Seasons"
        found.append(f"{word} {listed}" if seasons else "No season listed")
    found.append(by)
    if asked is None:
        found.append("Asked at a time Seerr does not say")
    else:
        found.append(f"Asked on {asked[:10]} {asked[11:16]} UTC")
    if media_status is not None:
        found.append(f"Seerr has the media as {media_status}")
    return tuple(found)


def _facts(request: dict[str, Any]) -> dict[str, Any]:
    """What a request says of itself that a yes is given to. The read right before the send has
    to give every one of them again."""
    request_id, kind, tmdb_id, status = _checked(request)
    is_4k = request.get("is4k")
    if type(is_4k) is not bool:
        raise _unexpected()
    number, _ = _requester(request)
    media = request["media"].get("status4k" if is_4k else "status")
    return {
        "request_id": request_id,
        "tmdb_id": tmdb_id,
        "type": kind,
        "is_4k": is_4k,
        "status": status,
        "seasons": _seasons(request) if kind == "tv" else (),
        "requester_id": number,
        "created": when(request.get("createdAt")),
        "updated": when(request.get("updatedAt")),
        "media_status": _MEDIA.get(media) if type(media) is int else None,
    }


async def plan(context: PlanContext, arguments: DeclineRequestInput) -> Plan:
    instance = _instance(context, arguments.instance)
    try:
        request = await _read_request(context, instance, arguments.request_id)
    except ServiceError as error:
        if error.status != 404:
            raise
        raise PlanRefused("not_found", "Seerr has no request with this request_id.") from None
    request_id, kind, tmdb_id, status = _checked(request)
    if request_id != arguments.request_id:
        raise _unexpected()
    if tmdb_id != arguments.tmdb_id or kind != arguments.media_type:
        raise PlanRefused(
            "target_mismatch",
            "The request with this request_id is for another TMDB id or another type. Look the "
            "request up again.",
        )
    if status != _PENDING:
        raise _not_pending(status)
    facts = _facts(request)
    _, name = _requester(request)
    declared = _declared(name)
    what = "movie" if kind == "movie" else "TV show"
    what = f"4K {what}" if facts["is_4k"] else what[:1].upper() + what[1:]
    target = Target(
        identity=f"request:{request_id}:tmdb:{tmdb_id}", title=f"{what}, TMDB {tmdb_id}"
    )
    asked_by = _asked_by(facts["requester_id"], name)
    items = _details(kind, facts["seasons"], asked_by, facts["created"], facts["media_status"])
    change = Change("status", "pending", "declined")
    words = (
        target.title,
        target.identity,
        change.field,
        "pending",
        "declined",
        *(item for item in items if item != asked_by),
    )
    if not _hides_only_the_name(words, asked_by, name, declared):
        raise PlanRefused(
            "words_hidden",
            "The masking settings hide the requester's name, and that would also hide other "
            "words that say which request this is and what happens to it. MCParr does not "
            "decline it.",
            declared=declared,
        )
    return Plan(
        target=target,
        changes=(change,),
        items=items,
        facts=facts,
        declared=declared,
    )


def _planned(plan: Plan) -> int:
    """The request id that a plan to decline holds."""
    request_id = plan.facts.get("request_id")
    if type(request_id) is not int or plan.facts.get("status") != _PENDING:
        raise ValueError("this plan names no pending request")
    if plan.changes != (Change("status", "pending", "declined"),):
        raise ValueError("this plan's change is not a decline")
    return request_id


def expected_request(plan: Plan) -> ExpectedRequest:
    """The one request ``plan`` may send."""
    return ExpectedRequest(rule=DECLINE.name, path={"request_id": _planned(plan)})


def meaning(plan: Plan) -> str:
    return (
        "MCParr can't show the title: if unsure, look the request up in Seerr first. The person "
        "who asked, and Seerr's channels, may be told, with no reason. MCParr can't undo it, and "
        "a watchlist can request the title again."
    )


def phrase(plan: Plan) -> str:
    return "Decline the request for"


async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
    """Read the request once more, send the request of :func:`expected_request` once, then read
    the request again. A 404 and an answer that was cut say nothing of what Seerr did: what the
    read back shows is given with the unknown outcome."""
    request_id = _planned(plan)
    request = expected_request(plan)
    # One instance: the one that was previewed.
    (instance,) = context.instances(KIND)
    # Older apps decline a request in any state. An error here ends the change, with nothing sent.
    try:
        found = _facts(await _read_request(context, instance, request_id))
    except ServiceError as error:
        if error.status == 404:
            raise PlanRefused(
                "not_found", "The request is gone from Seerr, so there is nothing to decline."
            ) from None
        raise PlanRefused(
            "unreadable",
            "Seerr could not be read right before the send, so MCParr does not decline the "
            "request.",
        ) from None
    if found["status"] != _PENDING:
        raise _not_pending(found["status"])
    # Every fact: the plan was made from the same function.
    if found != dict(plan.facts):
        raise PlanRefused(
            "changed", "The request changed since the preview, so MCParr does not decline it."
        )
    try:
        await context.writer(instance).send(request.rule, path=request.path)
    except (WriteRefused, WriteUnknown) as error:
        if isinstance(error, WriteRefused) and error.status != 404:
            raise
        return ApplyResult(Outcome.UNKNOWN, await _read_back(context, instance, plan))
    try:
        observed = await _read_back(context, instance, plan, must=True)
    except Exception:  # noqa: BLE001 - the change was answered; only the read back failed
        return ApplyResult(Outcome.APPLIED_UNVERIFIED)
    if observed != (Change("status", "declined", "declined"),):
        return ApplyResult(Outcome.DRIFT, observed)
    return ApplyResult(Outcome.APPLIED, observed)


async def _read_back(
    context: ApplyContext, instance: str, plan: Plan, *, must: bool = False
) -> tuple[Change, ...]:
    """What the request looks like now, against a declined one. Without ``must``, a read that
    fails shows nothing."""
    request_id = _planned(plan)
    try:
        found_id, _, tmdb_id, status = _checked(await _read_request(context, instance, request_id))
    except (ServiceError, PlanRefused):
        if must:
            raise
        return ()
    other = tuple(
        Change(field, sent, got)
        for field, sent, got in (
            ("id", request_id, found_id),
            ("tmdbId", plan.facts.get("tmdb_id"), tmdb_id),
        )
        if sent != got and isinstance(sent, int)
    )
    return other or (Change("status", "declined", _STATUS.get(status, "not known")),)


DECLINE_REQUEST: Final = ActionSpec(
    name="seerr_decline_request",
    title="Decline a request",
    description=(
        "Declines one pending request in Seerr, Overseerr or Jellyseerr. The person who asked "
        "and Seerr's notification channels can be told, without a reason. MCParr can't undo it, "
        "and a watchlist may request the title again. The preview has no title: get it from "
        "seerr_requests where it has one, and tell the user first. Seerr refuses this with CSRF "
        "protection on."
    ),
    service=KIND,
    cls=ActionClass.LOCAL,
    effects=frozenset({Effect.NOTIFY, Effect.PROVIDER}),
    audience=Audience.REQUESTER,
    input_model=DeclineRequestInput,
    plan=plan,
    apply=apply,
    expected=expected_request,
    meaning=meaning,
    phrase=phrase,
    own_words=True,
    plan_reads=("request",),
    write_rules=(DECLINE,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    idempotent=True,
    items_word="details",
    meaning_names_audience=True,
    # Seerr answers 404 for any error inside its handler.
    unknown_statuses=frozenset({404}),
    refusal_notes={
        403: "Seerr answers this way when its CSRF protection is on, which refuses an API key, "
        "or when the key may not manage requests.",
        409: "The request was not pending any more.",
    },
)
