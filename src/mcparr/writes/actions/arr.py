"""What the actions on Sonarr, Radarr and Lidarr share: the reads of a plan, the send with its read
back, and what a plan refuses.

The three apps answer alike where this module reads them. Each file of an app holds what differs,
and cites that app's source. What holds for all three, read at Sonarr ``v4.0.20.3014``, Radarr
``v7.1.2.11103`` and Lidarr ``v3.1.6.5079``:

- A change is stored before it is answered, and a key an app does not know is ignored, so only the
  read back says what was done.
- An error can be answered after a part of a change was stored (500), so after a send that may
  have reached the app, the read back is taken too.
- ``GET /tag`` gives ``[{id, label}]`` and ``GET /qualityprofile`` every profile with its ``id``
  and ``name``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from mcparr.outbound.client import ServiceError
from mcparr.outbound.rules import _json_value
from mcparr.writes.spec import (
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
from mcparr.writes.wclient import WriteUnknown

MAX_ID: Final = 2_147_483_647


@dataclass(frozen=True, kw_only=True)
class ArrApp:
    """One of the three apps, and the item of it that its editor changes."""

    kind: str
    app: str
    noun: str
    """``series``, ``movie`` or ``artist``: also the name of the read rule of one, and the part
    of its editor's route."""
    api: str
    ids_key: str
    id_name: str
    public_key: str
    public_name: str
    public_word: str
    title_key: str
    auto_tags: bool = True
    """Whether the app runs its auto tagging rules when its editor saves."""
    queue: bool = False
    """Whether a save of the editor re-reads the item's queued downloads."""
    metadata_profile: bool = False
    any_label: bool = True
    """Whether the app takes any text as a tag's label."""


def instance_of(context: PlanContext, app: ArrApp, wanted: str | None) -> str:
    names = context.instances(app.kind)
    if wanted is None and len(names) == 1:
        return names[0]
    if wanted is not None and wanted in names:
        return wanted
    raise PlanRefused(
        "no_instance",
        f"There is no enabled {app.app} instance of that name, or there is more than one and none "
        "was named.",
    )


def unexpected(app: ArrApp) -> PlanRefused:
    return PlanRefused("unexpected_answer", f"{app.app}'s answer was not what MCParr expects.")


def _plain_json(app: ArrApp, content: bytes) -> Any:
    """The JSON an answer holds: no key twice and no number that is not finite."""
    found = _json_value(content)
    if found is None:
        raise unexpected(app)
    try:
        json.dumps(found[0], allow_nan=False)
    except (ValueError, RecursionError):
        raise unexpected(app) from None
    return found[0]


def one_object(app: ArrApp, value: Any) -> dict[str, Any]:
    """``value`` as one object, with no key twice, letter case apart, as the apps read them."""
    if not isinstance(value, dict) or len(value) != len({key.casefold() for key in value}):
        raise unexpected(app)
    return value


async def read(context: PlanContext, instance: str, rule: str, **request: Any) -> bytes:
    client = context.client(instance)
    try:
        response = await client.send(rule, **request)
    finally:
        await client.aclose()
    return response.content


async def read_object(
    context: PlanContext, app: ArrApp, instance: str, rule: str, **request: Any
) -> dict[str, Any]:
    content = await read(context, instance, rule, **request)
    return one_object(app, _plain_json(app, content))


async def read_list(
    context: PlanContext, app: ArrApp, instance: str, rule: str
) -> list[dict[str, Any]]:
    value = _plain_json(app, await read(context, instance, rule))
    if not isinstance(value, list):
        raise unexpected(app)
    return [one_object(app, entry) for entry in value]


async def read_children(
    context: PlanContext,
    app: ArrApp,
    instance: str,
    rule: str,
    parent_key: str,
    parent_id: int,
    wanted: frozenset[int],
) -> dict[int, dict[str, Any]]:
    """Of the episodes or albums of one series or artist, those of ``wanted``, by id. The list is
    read by the parent and one entry at a time: never by the ids, which the apps answer with 500
    for one they do not have, and never without the parent."""
    found: dict[int, dict[str, Any]] = {}
    twice = False

    def take(entry: Any) -> None:
        nonlocal twice
        if not isinstance(entry, dict) or entry.get(parent_key) != parent_id:
            return
        identity = entry.get("id")
        if type(identity) is int and identity in wanted:
            twice = twice or identity in found
            found[identity] = entry

    client = context.client(instance)
    try:
        await client.send_each(rule, take, query={parent_key: parent_id}, rows=("id",))
    finally:
        await client.aclose()
    if twice:
        raise unexpected(app)
    return {identity: one_object(app, entry) for identity, entry in found.items()}


async def read_status(context: PlanContext, app: ArrApp, instance: str) -> tuple[str, str]:
    """When the app started and what it calls itself. A restored or restarted app gives other
    values, which ends an earlier preview."""
    status = await read_object(context, app, instance, "status")
    if status.get("appName") != app.app:
        raise PlanRefused(
            f"not_{app.kind}", f"The app at this instance's address is not {app.app}."
        )
    started, name = status.get("startTime"), status.get("instanceName")
    if not isinstance(started, str) or not started or not isinstance(name, str):
        raise unexpected(app)
    return started, name


def whole(app: ArrApp, value: object, *, least: int = 0) -> int:
    if type(value) is not int or value < least:
        raise unexpected(app)
    return value


def tag_ids(app: ArrApp, value: object) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise unexpected(app)
    return tuple(sorted({whole(app, item, least=1) for item in value}))


def display_title(title: str, year: int) -> str:
    """The title with the year, which the apps leave out of most titles."""
    if year <= 0 or re.search(rf"\({year}\)\s*$", title):
        return title
    return f"{title} ({year})"


def folder(path: object) -> str:
    """The last part of a folder, never the folders above it."""
    if not isinstance(path, str):
        return ""
    return re.split(r"[/\\]", path.rstrip("/\\"))[-1]


@dataclass(frozen=True)
class Item:
    """The series, movie or artist a change is about, as it was just read."""

    record: Mapping[str, Any]
    id: int
    public: int | str
    title: str
    """The app's own title, with the year where the app keeps one apart."""
    monitored: bool
    tags: tuple[int, ...]

    def target(self, app: ArrApp) -> Target:
        return Target(
            identity=f"{app.noun}:{self.id}:{app.public_name.removesuffix('_id')}:{self.public}",
            title=self.title,
            path_tail=folder(self.record.get("path")),
        )

    def facts(self) -> dict[str, object]:
        return {
            "item_id": self.id,
            "public_id": self.public,
            "title": self.title,
            "monitored": self.monitored,
            "tag_ids": self.tags,
        }


def _public(app: ArrApp, value: object) -> int | str:
    """The id that names the item outside the app: a number, or for Lidarr a MusicBrainz id."""
    if app.public_key == "foreignArtistId":
        if not isinstance(value, str) or not value:
            raise unexpected(app)
        return value.casefold()
    return whole(app, value, least=1)


def as_item(app: ArrApp, record: Mapping[str, Any]) -> Item:
    title = record.get(app.title_key)
    year = whole(app, record.get("year")) if app.title_key == "title" else 0
    monitored = record.get("monitored")
    if not isinstance(title, str) or not title or type(monitored) is not bool:
        raise unexpected(app)
    return Item(
        record=record,
        id=whole(app, record.get("id"), least=1),
        public=_public(app, record.get(app.public_key)),
        title=display_title(title, year),
        monitored=monitored,
        tags=tag_ids(app, record.get("tags")),
    )


async def read_item(context: PlanContext, app: ArrApp, instance: str, item_id: int) -> Item:
    record = await read_object(context, app, instance, app.noun, path={"id": item_id})
    return as_item(app, record)


async def plan_item(
    context: PlanContext, app: ArrApp, instance: str, item_id: int, public: int | str
) -> Item:
    """The item both ids name, or a refusal."""
    try:
        item = await read_item(context, app, instance, item_id)
    except ServiceError as error:
        if error.status != 404:
            raise
        gone = ", or its quality profile no longer exists" if app.kind == "radarr" else ""
        raise PlanRefused(
            "not_found", f"{app.app} has no {app.noun} with this {app.id_name}{gone}."
        ) from None
    if item.id != item_id:
        raise unexpected(app)
    wanted = public.casefold() if isinstance(public, str) else public
    if item.public != wanted:
        raise PlanRefused(
            "target_mismatch",
            f"The {app.noun} with this {app.id_name} has another {app.public_word} than "
            f"{app.public_name}. Look the {app.noun} up again.",
        )
    return item


async def profiles(
    context: PlanContext, app: ArrApp, instance: str, rule: str = "quality_profiles"
) -> dict[int, str]:
    found: dict[int, str] = {}
    for entry in await read_list(context, app, instance, rule):
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise unexpected(app)
        found[whole(app, entry.get("id"), least=1)] = name
    return found


async def checked_profiles(
    context: PlanContext, app: ArrApp, instance: str, item: Item
) -> dict[int, str]:
    """The app's quality profiles, after a look that the item's stored profile is one of them.
    The editor saves the whole item, and each app fails on one whose profile is none."""
    found = await profiles(context, app, instance)
    kinds = [("qualityProfileId", "quality", found)]
    if app.metadata_profile:
        metadata = await profiles(context, app, instance, "metadata_profiles")
        kinds.append(("metadataProfileId", "metadata", metadata))
    for key, word, known in kinds:
        stored = item.record.get(key)
        if type(stored) is not int or stored not in known:
            raise PlanRefused(
                "bad_profile",
                f"This {app.noun}'s stored {word} profile is not one that {app.app} has, so "
                f"{app.app} would fail on the change. Set its {word} profile in {app.app} first.",
            )
    return found


async def app_tags(context: PlanContext, app: ArrApp, instance: str) -> dict[int, str]:
    """The app's own tags, label by id. Not the owner's tag settings (``context.tags``)."""
    found: dict[int, str] = {}
    for entry in await read_list(context, app, instance, "tags"):
        label = entry.get("label")
        if not isinstance(label, str):
            raise unexpected(app)
        found[whole(app, entry.get("id"), least=1)] = label
    return found


def labels(known: Mapping[int, str], ids: tuple[int, ...]) -> tuple[str, ...]:
    return tuple(sorted(known.get(one, f"tag {one}") for one in ids))


QUEUE_ROWS: Final = 100


async def queued(context: PlanContext, app: ArrApp, instance: str, item: Item) -> bool | None:
    """Whether a download of the movie is in Radarr's queue; None where the answer does not hold
    the whole queue (a Radarr that ignores ``movieIds``), so that it cannot be told."""
    if not app.queue:
        return False
    answer = await read_object(
        context, app, instance, "queue", query={"pageSize": QUEUE_ROWS, "movieIds": item.id}
    )
    records, total = answer.get("records"), whole(app, answer.get("totalRecords"))
    if not isinstance(records, list):
        raise unexpected(app)
    if any(isinstance(row, dict) and row.get("movieId") == item.id for row in records):
        return True
    return None if total > len(records) else False


def queue_warning(plan: Plan) -> str:
    """What to add to a meaning where a save can disturb a queued download."""
    waiting = plan.facts.get("queued")
    if waiting is False:
        return ""
    some = (
        "A download of this movie is queued"
        if waiting
        else "MCParr could not see the whole queue; if a download of this movie is queued"
    )
    return (
        f" {some}: this save can make Radarr lose its match to the movie, and the import then "
        "waits for you."
    )


# --- the send and the read back ------------------------------------------------------------------


@dataclass(frozen=True)
class Seen:
    """What the read back found. ``now`` is each thing asked for as it was read (its name, what
    was asked, what was found), ``wrong`` those that are not as asked, ``others`` how many other
    tags the item gained and lost, and ``made`` what to say of a change that holds, where that
    is not ``now``."""

    now: tuple[Change, ...]
    wrong: tuple[Change, ...] = ()
    others: tuple[int, int] = (0, 0)
    made: tuple[Change, ...] = ()


def seen(*asked: Change, others: tuple[int, int] = (0, 0), made: tuple[Change, ...] = ()) -> Seen:
    """``asked`` holds for each thing asked for: its name, the value sent and the value read."""
    return Seen(asked, tuple(c for c in asked if c.old != c.new), others, made)


def _others(app: ArrApp, others: tuple[int, int]) -> tuple[str, ...]:
    """A note of the other tags that changed: what the app's auto tagging rules, or someone else,
    did. Numbers alone, never labels. Nothing tells which save did it."""
    parts = [
        f"{count} other {'tag was' if count == 1 else 'tags were'} {what}"
        for count, what in zip(others, ("added", "removed"), strict=True)
        if count
    ]
    if not parts:
        return ()
    return (f"{' and '.join(parts)} since the preview; look in {app.app}.",)


async def send_once(
    context: ApplyContext,
    app: ArrApp,
    request: ExpectedRequest,
    look: Callable[[str], Awaitable[Seen]],
) -> ApplyResult:
    """Send ``request`` once, then read back with ``look``. An app's refusal and a request that
    did not leave pass through; after one that may have reached the app, the read back is told."""
    # One instance: the one that was previewed.
    (instance,) = context.instances(app.kind)
    try:
        await context.writer(instance).send(request.rule, body=request.body)
    except WriteUnknown:
        try:
            found = await look(instance)
        except Exception:  # noqa: BLE001 - it stays unknown, with nothing to say
            return ApplyResult(Outcome.UNKNOWN)
        notes = _others(app, found.others)
        return ApplyResult(Outcome.UNKNOWN, found.now, notes=notes, keep_notes=True)
    try:
        found = await look(instance)
    except Exception:  # noqa: BLE001 - the change was answered; only the read back failed
        return ApplyResult(Outcome.APPLIED_UNVERIFIED)
    notes = _others(app, found.others)
    if found.wrong:
        return ApplyResult(Outcome.DRIFT, found.wrong, notes=notes, keep_notes=True)
    return ApplyResult(Outcome.APPLIED, found.made or found.now, notes=notes, keep_notes=True)


def planned_item(plan: Plan, field: str) -> tuple[int, int | str, Change]:
    """The item's two ids and the one change of ``field`` that a plan holds."""
    item_id, public = plan.facts.get("item_id"), plan.facts.get("public_id")
    if len(plan.changes) != 1 or plan.changes[0].field != field:
        raise ValueError(f"this plan holds no change of {field}")
    if type(item_id) is not int or not isinstance(public, int | str):
        raise ValueError("this plan names no item")
    change = plan.changes[0]
    if change.old == change.new:
        raise ValueError("this plan changes nothing")
    return item_id, public, change


async def look_at_item(
    context: PlanContext, app: ArrApp, instance: str, item_id: int, public: int | str
) -> tuple[Item, tuple[Change, ...]]:
    """The item read again, and what of its two ids is another: an id that now is something
    else's."""
    item = await read_item(context, app, instance, item_id)
    other = tuple(
        Change(field, sent, got)
        for field, sent, got in (("id", item_id, item.id), (app.public_key, public, item.public))
        if sent != got
    )
    return item, other


def other_tags(expected: set[int], found: tuple[int, ...]) -> tuple[int, int]:
    """How many tags the item has beyond ``expected``, and how many of those are gone."""
    return len(set(found) - expected), len(expected - set(found))
