"""The searches in Sonarr, Radarr and Lidarr: for the episodes, movies or albums named, and for
nothing else. What the three share is here; each app's file reads its own items and cites its
source.

A search is one command, ``POST /api/{v}/command``, whose name is pinned in the write rule and
whose ids are those of items the plan read and matched against both ids the caller gave. There is
no request here that searches a season, a series, an artist or the library.

The command is sent once. Afterwards it is read by its id for a few seconds, and of that answer
two things are kept: its status, and the number in the app's own message where the whole message
is the one the app writes when a search ends. No other text of the app leaves this module.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import anyio

from mcparr.outbound.client import ServiceError
from mcparr.outbound.rules import BodyKind
from mcparr.writes.actions import arr
from mcparr.writes.actions.arr import ArrApp
from mcparr.writes.spec import (
    ApplyContext,
    ApplyResult,
    Change,
    ExpectedRequest,
    Outcome,
    OutcomeWords,
    Plan,
    PlanContext,
    PlanRefused,
    Target,
)
from mcparr.writes.wclient import WriteUnknown
from mcparr.writes.wrules import IdList, WriteRule

_log = logging.getLogger(__name__)

MOST: Final = 25
# The waits before each read of the command: about 15 seconds in all.
POLL_SECONDS: tuple[float, ...] = (0.5, 1.0, 2.0, 3.0, 4.0, 4.5)
QUEUE_ROWS: Final = 500
# Less than the question keeps of a name: two names alike this far are told apart by id.
_ALIKE: Final = 20
OTHER_EPISODES: Final = (
    "A release that holds other episodes too can be picked, and can replace their files."
)
# What an answer's ``changes`` names: a request, which is all the app's answer proves.
CHANGE: Final = "search_requested"
_QUEUE_UNREAD: Final = "MCParr couldn't read the whole queue."
_PENDING: Final = frozenset({"queued", "started"})
_ENDED_BADLY: Final = frozenset({"failed", "aborted", "cancelled", "orphaned"})


def command_rule(kind: str, api: str, command: str, key: str) -> WriteRule:
    return WriteRule(
        name=f"{kind}_search",
        method="POST",
        path=f"/api/{api}/command",
        body=BodyKind.JSON,
        fixed_body={"name": command},
        ids=IdList(key, cap=MOST),
    )


def outcome_words() -> OutcomeWords:
    return OutcomeWords(
        applied="Search requested: {app} took it.",
        unverified="The search was sent and {app} accepted it, but MCParr could not read how it "
        "went. Look at {app}'s queue.",
        drift="{app} took the search, and says it did not finish. It may still have sent "
        "releases to its download client. Look at {app}'s queue.",
        unknown="MCParr cannot tell whether {app} started the search: the request may have "
        "reached it{status}. MCParr sent it once and does not retry. Look at {app}'s queue.",
        refused="{app} refused the search{status}. It was sent once and will not be again.",
        unclear="{app} answered, but not as expected{status}, so MCParr cannot tell whether it "
        "started the search. MCParr sent it once and does not retry. Look in {app}.",
        drift_detail="the app says the search did not finish",
    )


@dataclass(frozen=True, kw_only=True)
class Wanted:
    """One episode, movie or album to search for, as the app was just read."""

    id: int
    identity: str
    name: str
    """The item's own name, an episode's number first."""
    parent: str = ""
    """The series' or artist's name; none for a movie."""
    folder: str = ""
    monitored: bool
    """The item is monitored, and its series or artist too."""
    has_file: bool | None
    """None where the app does not say."""
    cutoff: bool | None = None
    out: bool | None = True
    """False where the app's date is still to come, None where it gives no date."""

    def full(self, joined: str) -> str:
        return f"{self.name}{joined}{self.parent}" if self.parent else self.name


@dataclass(frozen=True, kw_only=True)
class Kind:
    """What differs between the three searches."""

    app: ArrApp
    singular: str
    plural: str
    joined: str
    """What stands between an item's name and its parent's: MCParr's own."""
    rule: WriteRule
    command: str
    key: str
    finished: tuple[re.Pattern[str], ...]
    """The app's message of a finished search, matched as a whole: ``count`` is the releases it
    says it sent, ``items`` the items it says the number is for, where it says."""
    specials: bool = False
    """Whether each item holds a season number, which may not be 0."""
    always: tuple[str, ...] = ()
    not_out: str = "not out yet"
    date_words: str = "date"
    """What the app has none of, where ``out`` is None."""


async def queued(
    context: PlanContext,
    app: ArrApp,
    instance: str,
    parent_query: str,
    parent_id: int,
    row_key: str,
    wanted: frozenset[int],
) -> tuple[frozenset[int], bool]:
    """Which of ``wanted`` are in the queue of one movie, series or artist, and whether the queue
    was read whole. A queue that cannot be read stops no search: it is said."""
    try:
        answer = await arr.read_object(
            context,
            app,
            instance,
            "queue",
            query={"pageSize": QUEUE_ROWS, parent_query: parent_id},
        )
        records, total = answer.get("records"), arr.whole(app, answer.get("totalRecords"))
        if not isinstance(records, list):
            raise arr.unexpected(app)
    except (ServiceError, PlanRefused):
        return frozenset(), False
    found = frozenset(
        row[row_key]
        for row in records
        if isinstance(row, dict) and type(row.get(row_key)) is int and row[row_key] in wanted
    )
    return found, total <= len(records)


def released(value: object) -> bool | None:
    """Whether a date the app gives has passed; None where it gives none that can be read."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return when <= datetime.now(UTC)


def cutoff_of(file: object) -> bool | None:
    found = file.get("qualityCutoffNotMet") if isinstance(file, dict) else None
    return found if type(found) is bool else None


def _some(wanted: Sequence[Wanted], one: str, many: str) -> str:
    return one if len(wanted) == 1 else many


def _said(kind: Kind, wanted: Sequence[Wanted], queue_read: bool, *, had: str) -> list[str]:
    """What holds of the items before the search: ``had`` is "have" in a question and "had" in
    the answer of a search that nobody was asked about."""
    app = kind.app.app
    said = []
    which = _some(wanted, "this", "one or more of these")
    if any(one.has_file for one in wanted):
        said.append(
            f"You already {had} a file for {which}. {app} may replace it if it finds a better "
            "version."
        )
    if any(one.has_file is None for one in wanted):
        said.append(f"MCParr can't tell whether you already {had} a file for {which}.")
    if any(not one.monitored for one in wanted):
        who = _some(wanted, "It is", "One or more are")
        said.append(f"{who} not monitored.")
    early = "so a fake or early release could be picked."
    if any(one.out is False for one in wanted):
        who = _some(wanted, "It is", "One or more are")
        said.append(f"{who} {kind.not_out}, {early}")
    elif any(one.out is None for one in wanted):
        who = _some(wanted, "it", "one or more of these")
        said.append(f"{app} has no {kind.date_words} for {who}, {early}")
    if not queue_read:
        said.append(_QUEUE_UNREAD)
    said += kind.always
    return said


def search_plan(
    kind: Kind,
    wanted: Sequence[Wanted],
    *,
    in_queue: frozenset[int],
    queue_read: bool,
    started: str,
    app_name: str,
) -> Plan:
    """The plan of a search for ``wanted``, which is in the order it was asked."""
    app = kind.app.app
    waiting = [one for one in wanted if one.id in in_queue]
    if waiting:
        raise PlanRefused(
            "already_queued",
            f"At least one of these is already in {app}'s queue, so MCParr searches for none of "
            "them.",
            names=tuple(one.full(kind.joined) for one in waiting),
        )
    parts = tuple(one.identity for one in wanted)
    several = len(wanted) > 1
    labels = [one.full(kind.joined) for one in wanted]
    # Two that may read alike once cut are told apart by the app's id, which no cut reaches.
    starts = [(one.name[:_ALIKE], one.parent[:_ALIKE]) for one in wanted]
    named = tuple(
        (
            one.name,
            (f" [id {one.id}]" if starts.count(start) > 1 else "")
            + (kind.joined if one.parent else ""),
            one.parent,
        )
        for one, start in zip(wanted, starts, strict=True)
    )
    return Plan(
        target=Target(
            identity="+".join(sorted(parts)),
            title=f"{len(wanted)} {kind.plural}" if several else labels[0],
            path_tail="" if several else wanted[0].folder,
        ),
        changes=(Change(CHANGE, False, True),),
        parts=parts,
        items=tuple(labels) if several else (),
        named=named,
        facts={
            "send": tuple(one.id for one in wanted),
            "identities": parts,
            "titles": tuple(labels),
            "monitored": tuple(one.monitored for one in wanted),
            "has_file": tuple(one.has_file for one in wanted),
            "cutoff": tuple(one.cutoff for one in wanted),
            "queue_read": queue_read,
            "app_started": started,
            "app_name": app_name,
        },
        before_send=tuple(_said(kind, wanted, queue_read, had="have")),
        unasked_notes=tuple(_said(kind, wanted, queue_read, had="had")),
    )


def refuse_special(season: int) -> None:
    if season < 1:
        raise PlanRefused(
            "special_episode",
            "A special can fetch a whole season-0 pack, so MCParr does not search for specials.",
        )


def expected(kind: Kind, plan: Plan) -> ExpectedRequest:
    """The one request ``plan`` may send: the ids that were read, to the rule that pins the
    command's name. None for no item, for one twice and for a number that is none."""
    send = plan.facts.get("send")
    if (
        not isinstance(send, tuple)
        or not 1 <= len(send) <= MOST
        or not all(type(one) is int and one >= 1 for one in send)
        or len(set(send)) != len(send)
        or len(send) != len(plan.parts)
    ):
        raise ValueError("this plan names no items to search for")
    return ExpectedRequest(rule=kind.rule.name, body={kind.key: list(send)})


def _object(content: bytes) -> dict[str, Any]:
    found = json.loads(content)
    if not isinstance(found, dict):
        raise ValueError("not an object")
    return found


def _command_id(kind: Kind, content: bytes, send: Sequence[int]) -> int:
    """The id of the command the app took, where its answer is of this search."""
    found = _object(content)
    body, name, number = found.get("body"), found.get("name"), found.get("id")
    ids = body.get(kind.key) if isinstance(body, dict) else None
    if (
        type(number) is not int
        or number < 1
        or not isinstance(name, str)
        or name.casefold() != kind.command.casefold()
        or not isinstance(ids, list)
        or not all(type(one) is int for one in ids)
        or sorted(ids) != sorted(send)
    ):
        raise ValueError("not the command that was sent")
    return number


async def _status(context: ApplyContext, kind: Kind, instance: str, number: int) -> tuple[str, Any]:
    """The status of the command and its message, once it has ended or the waits are over."""
    status, message = "queued", None
    for wait in POLL_SECONDS:
        await anyio.sleep(wait)
        found = await arr.read_object(context, kind.app, instance, "command", path={"id": number})
        said = found.get("status")
        if not isinstance(said, str):
            raise arr.unexpected(kind.app)
        status, message = said.casefold(), found.get("message")
        if status not in _PENDING:
            break
    return status, message


def _releases(kind: Kind, message: object, items: int) -> str:
    """What MCParr says of a search that finished: a number only where it covers the call."""
    app = kind.app.app
    for pattern in kind.finished:
        found = pattern.fullmatch(message) if isinstance(message, str) else None
        if found is None:
            continue
        # Sonarr and Lidarr report once for each id, so a message holds the last one alone.
        # Radarr's own total says how many items it is for.
        covered = found.groupdict().get("items")
        if items > 1 and (covered is None or int(covered) != items):
            return (
                f"{app} took the search for {items} {kind.plural}, and MCParr cannot tell how "
                "many releases it sent."
            )
        count = int(found["count"])
        plural = "" if count == 1 else "s"
        why = " That does not show why." if count == 0 else ""
        return (
            f"{app} finished the search and says it sent {count} release{plural} to its download "
            f"client.{why}"
        )
    return f"{app} finished the search. MCParr could not read how many releases it sent."


async def send_search(context: ApplyContext, kind: Kind, plan: Plan) -> ApplyResult:
    """Send the search once and read the command back. A lost or unclear answer is unknown and
    the request is never sent again."""
    request = expected(kind, plan)
    send = plan.facts["send"]
    assert isinstance(send, tuple)  # noqa: S101 - expected() has looked
    app = kind.app.app
    (instance,) = context.instances(kind.app.kind)
    try:
        response = await context.writer(instance).send(request.rule, body=request.body)
    except WriteUnknown:
        return ApplyResult(Outcome.UNKNOWN)
    try:
        number = _command_id(kind, response.content, send)
    except Exception:  # noqa: BLE001 - whatever it holds, it is not the command's answer
        _log.warning("%s: the answer to a search was not that of its command", app)
        return ApplyResult(Outcome.UNKNOWN)
    try:
        status, message = await _status(context, kind, instance, number)
    except Exception as error:  # noqa: BLE001 - the app answered; only its end is not known
        _log.warning("%s: a search was sent and not read back (%s)", app, type(error).__name__)
        return ApplyResult(Outcome.APPLIED_UNVERIFIED)
    if status in _ENDED_BADLY:
        return ApplyResult(Outcome.DRIFT)
    if status in _PENDING:
        note = f"{app} had not finished the search. Look at the queue later."
    elif status == "completed":
        note = _releases(kind, message, len(send))
    else:
        return ApplyResult(Outcome.APPLIED_UNVERIFIED)
    return ApplyResult(
        Outcome.APPLIED,
        (Change(CHANGE, True, True),),
        notes=(note, f"If the same search was already waiting, {app} kept that one."),
        keep_notes=True,
    )


def meaning(kind: Kind) -> str:
    return (
        f"{kind.app.app} can download what it picks without asking again, and may send its own "
        "notifications."
    )


def phrase(plan: Plan) -> str:
    return "Search your indexers for"
