"""``qbittorrent_set_category`` and ``qbittorrent_change_tags``: the category or the tags of one
torrent.

Each change is one form ``POST`` with exactly two fields: ``/api/v2/torrents/setCategory``
(``hashes``, ``category``), ``/api/v2/torrents/addTags`` or ``removeTags`` (``hashes``, ``tags``).
Confirmed in qBittorrent's source (https://github.com/qbittorrent/qBittorrent, tags
``release-4.6.7``, ``release-5.0.0``, ``release-5.0.5``, ``release-5.1.0``, ``release-5.1.4``,
``release-5.2.0``, ``release-5.3.1`` and ``release-5.3.2``, under ``src/``):

- ``webui/api/torrentscontroller.cpp``: ``hashes`` is split on ``|``, and the value ``all`` is
  every torrent. An id that matches no torrent is skipped, and the answer is a success all the
  same, so only a read back tells. A torrent is found by its 40-hex ``hash``, which for a hybrid
  torrent is not its v1 info-hash. ``setCategory`` answers 409 for a category that does not exist.
  ``addTags`` splits ``tags`` on commas and makes a tag that does not exist. ``removeTags`` with no
  ``tags``, or an empty one, removes **every** tag.
- ``base/bittorrent/torrentimpl.cpp``, ``setCategory``: a torrent whose automatic torrent
  management (``auto_tmm``) is off is never moved. With it on, its files can move.
- ``base/bittorrent/sessionimpl.cpp``, 5.2.0 and later: a torrent whose share limit, limit action
  or (5.3) limit mode is "default" takes it from its category, then the parent categories, then
  the global settings. A timer then stops or removes a finished torrent that has reached its
  limit, with its files where the action says so. Before 5.2 a category holds no share limit
  (``base/bittorrent/categoryoptions.cpp``). Tags take no part.
- ``webui/api/serialize/serialize_torrent.cpp``: ``private`` is there from 5.0.0, null before the
  metadata (``has_metadata``); 4.6.7 does not give it. ``ratio_limit``, ``seeding_time_limit``,
  ``inactive_seeding_time_limit``, and from 5.2 ``share_limit_action`` and from 5.3
  ``share_limits_mode``, are the torrent's own settings (-2 and ``Default`` for the default).

A torrent is named by its ``download`` code (:mod:`mcparr.download_code`), which is what MCParr's
reads give: its hash is read here, held in memory and sent to qBittorrent, and is in no answer,
journal row or log. ``app/preferences`` is never read. The share limits are compared by what the
two categories hold, since the global settings are only in ``app/preferences``: where the two
could differ, the change is refused.

Names, categories and tags are masked with the tracker values of every torrent of the list, by
the code ``qbittorrent_torrents`` uses (:func:`mcparr.kinds.torrents.list_values`), declared for
the call as soon as the list is read. Where that code hides every name, nothing is changed.

The request names the torrent by its hash alone, so what qBittorrent holds is compared just before
the send and read back after it: a change in between those two is seen only by the read back.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Final, Literal

from pydantic import Field

from mcparr import download_code
from mcparr.kinds import torrents as tq
from mcparr.kinds.common import InstanceName, masking
from mcparr.kinds.qbittorrent import POOL, _tracker_urls, is_torrent
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import BodyKind, _json_value
from mcparr.safety import masker
from mcparr.safety.masker import Literal as Declare
from mcparr.safety.masker import declare_for_call, mask, mask_text
from mcparr.tools.registry import ToolInput
from mcparr.writes.classes import ActionClass, ArgKind, Confirmer, PersonReason, Privacy
from mcparr.writes.settings import Tags
from mcparr.writes.spec import (
    ActionSpec,
    ApplyContext,
    ApplyResult,
    Change,
    ExpectedRequest,
    Outcome,
    OwnerSetting,
    Plan,
    PlanContext,
    PlanRefused,
    Target,
)
from mcparr.writes.wclient import WriteUnknown
from mcparr.writes.wrules import Names, Text, WriteRule, never_sent

KIND: Final = "qbittorrent"
MAX_TAGS: Final = 10
MAX_TAG: Final = 64
MAX_CATEGORY: Final = 100
# The longest category or tag that is judged whole. A longer one is not shown.
MAX_JUDGED: Final = tq.MAX_NAME
_NOT_SHOWN: Final = "(not shown)"

_HASH_PLACE: Final = Text(r"[0-9a-f]{40}", max_length=40)
_CATEGORY_PLACE: Final = Text(r"[^\x00-\x1f\x7f]+", max_length=MAX_CATEGORY)
_TAGS_PLACE: Final = Names(r"[^\x00-\x1f\x7f]+", cap=MAX_TAGS, max_length=MAX_TAG)

SET_CATEGORY_RULE: Final = WriteRule(
    name="qbittorrent_set_torrent_category",
    method="POST",
    path="/api/v2/torrents/setCategory",
    body=BodyKind.FORM,
    free_body={"hashes": _HASH_PLACE, "category": _CATEGORY_PLACE},
)
ADD_TAGS_RULE: Final = WriteRule(
    name="qbittorrent_add_torrent_tags",
    method="POST",
    path="/api/v2/torrents/addTags",
    body=BodyKind.FORM,
    free_body={"hashes": _HASH_PLACE, "tags": _TAGS_PLACE},
)
REMOVE_TAGS_RULE: Final = WriteRule(
    name="qbittorrent_remove_torrent_tags",
    method="POST",
    path="/api/v2/torrents/removeTags",
    body=BodyKind.FORM,
    free_body={"hashes": _HASH_PLACE, "tags": _TAGS_PLACE},
)

# The versions whose source was read. The functions for categories, tags and share limits were
# compared over each release from 4.6.7 to 5.3.2: between the patch releases of one minor version
# only the caps of a torrent's own limits differ (5.1.1). A later 5.3 release is taken to be like
# them; another version may move files or set limits in another way.
_FIRST: Final = (4, 6, 7)
_PAST: Final = (5, 4, 0)
_WITH_LIMITS: Final = (5, 2, 0)
_WITH_MODE: Final = (5, 3, 0)
_VERSION: Final = re.compile(r"v?([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})(?:\.[0-9]{1,4})?")

# What the torrent list gives that is read. Everything else of a torrent is dropped as it comes.
_KEEP: Final = (
    "name",
    "hash",
    "infohash_v1",
    "infohash_v2",
    "category",
    "tags",
    "auto_tmm",
    "private",
    "has_metadata",
    "tracker",
    "magnet_uri",
    "ratio_limit",
    "seeding_time_limit",
    "inactive_seeding_time_limit",
    "share_limit_action",
    "share_limits_mode",
)

# A share setting's name, the value that means "the category's, else the global one", and whether
# another value is one qBittorrent writes.
_ACTIONS: Final = frozenset(
    {"Default", "Stop", "Remove", "RemoveWithContent", "EnableSuperSeeding"}
)
_MODES: Final = frozenset({"Default", "MatchAny", "MatchAll"})


def _ratio(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)  # type: ignore[arg-type]


def _minutes(value: object) -> bool:
    return type(value) is int


_SHARE: Final[Mapping[str, tuple[object, Callable[[object], bool]]]] = {
    "ratio_limit": (-2, _ratio),
    "seeding_time_limit": (-2, _minutes),
    "inactive_seeding_time_limit": (-2, _minutes),
    "share_limit_action": ("Default", lambda v: isinstance(v, str) and v in _ACTIONS),
    "share_limits_mode": ("Default", lambda v: isinstance(v, str) and v in _MODES),
}
_MODE: Final = "share_limits_mode"
# What a category holds that says nothing of share limits.
_CATEGORY_KEYS: Final = frozenset({"name", "savePath", "download_path"})

_DOWNLOAD: Final = f"^{download_code.PATTERN.pattern}$"
_CODE_PATTERN: Final = r"^[A-Za-z0-9_-]{1,128}$"
_HIDDEN_NAME: Final = "(name not shown: it holds a value of a tracker address)"
# The fields of a torrent whose values are declared (:func:`_tracker_urls`).
_ADDRESS_KEYS: Final = ("tracker", "magnet_uri")


class _TorrentInput(ToolInput):
    instance: InstanceName | None = Field(
        default=None,
        description="The qBittorrent instance to change; may be left out when there is one",
    )
    download: Annotated[str, Field(pattern=_DOWNLOAD, max_length=12)] = Field(
        description="The torrent's download code, as qbittorrent_torrents gives it (download)"
    )
    dry_run: bool = Field(default=False, description="true to preview alone, without a code")
    confirm_token: Annotated[
        str | None,
        Field(
            pattern=_CODE_PATTERN,
            max_length=128,
            description="The code from the preview of this same change. Leave it out to preview",
        ),
    ] = None


class SetCategoryInput(_TorrentInput):
    category: Annotated[str, ArgKind.ACTED] = Field(
        min_length=1,
        max_length=MAX_CATEGORY,
        description="An existing category, as qbittorrent_categories names it",
    )


class ChangeTagsInput(_TorrentInput):
    change: Literal["add", "remove"] = Field(description="Whether to add or to remove the tags")
    tags: list[Annotated[str, ArgKind.ACTED, Field(min_length=1, max_length=MAX_TAG)]] = Field(
        min_length=1,
        max_length=MAX_TAGS,
        description="The tags, in their exact letter case; no comma, no space around one",
    )


def _instance(context: PlanContext, wanted: str | None) -> str:
    names = context.instances(KIND)
    if wanted is None and len(names) == 1:
        return names[0]
    if wanted is not None and wanted in names:
        return wanted
    raise PlanRefused(
        "no_instance",
        "There is no enabled qBittorrent instance of that name, or there is more than one and "
        "none was named.",
    )


def _unexpected() -> PlanRefused:
    return PlanRefused("unexpected_answer", "qBittorrent's answer was not what MCParr expects.")


async def _json(client: ServiceClient, rule: str) -> object:
    found = _json_value((await client.send(rule)).content)
    if found is None:
        raise _unexpected()
    return found[0]


async def _version(client: ServiceClient) -> tuple[int, int, int]:
    content = (await client.send("version")).content
    found = _VERSION.fullmatch(content.decode("ascii", "replace").strip())
    version = (int(found[1]), int(found[2]), int(found[3])) if found is not None else None
    if version is None or not _FIRST <= version < _PAST:
        raise PlanRefused(
            "unknown_version",
            "MCParr changes torrents on qBittorrent 4.6.7 to 5.3 only, and this one is another "
            "version or does not say which.",
        )
    return version


def _values(listed: list[dict[str, str]], texts: list[object]) -> masker.Declared | None:
    return tq.list_values(listed, _tracker_urls, texts)


async def _find(
    client: ServiceClient, wanted: Callable[[object], bool]
) -> tuple[list[dict[str, Any]], masker.Declared | None]:
    """The torrents whose ``hash`` is ``wanted``, of the whole list, which is read as it comes,
    and the values of the whole list, as ``qbittorrent_torrents`` declares them: they are declared
    for the call here, so that every text of it hides them, a refusal and the log too. Of the
    other torrents only the tracker addresses are kept. None where the list is more than can be
    masked."""
    found: list[dict[str, Any]] = []
    addresses: list[dict[str, str]] = []
    odd = seen = 0

    def take(item: Any) -> None:
        nonlocal odd, seen
        if not is_torrent(item):
            odd += 1
            return
        address = {key: item[key] for key in _ADDRESS_KEYS if isinstance(item.get(key), str)}
        if address:
            addresses.append(address)
        if not isinstance(item.get("hash"), str):
            odd += 1
            return
        seen += 1
        if wanted(item["hash"]):
            found.append({key: item[key] for key in _KEEP if key in item})

    await client.send_each("torrents", take)
    if odd and not seen:
        raise _unexpected()
    texts = [torrent.get(key) for torrent in found for key in ("name", "category")]
    values = await masking(POOL, _values, addresses, texts)
    if values is not None:
        declare_for_call(values.literals)
    return found, values


async def _torrent(client: ServiceClient, download: str) -> tuple[dict[str, Any], masker.Declared]:
    found, values = await _find(client, lambda value: download_code.is_for(download, value))
    if values is None:
        raise PlanRefused(
            "too_much",
            "MCParr can't mask what qBittorrent's torrent list holds in one call (too many or too "
            "long tracker values, names or categories, or too much work), so it shows no name "
            "and changes nothing.",
        )
    if not found:
        raise PlanRefused("not_found", "qBittorrent has no torrent with this download code.")
    torrent = found[0]
    if (
        len(found) != 1
        or not _HASH_PLACE.accepts(torrent["hash"])
        or not isinstance(torrent.get("name"), str)
        or not isinstance(torrent.get("category"), str)
        or not isinstance(torrent.get("tags"), str)
    ):
        raise _unexpected()
    return torrent, values


def _privacy(torrent: Mapping[str, Any]) -> Privacy:
    """Private or public only where qBittorrent says so of a torrent it has the metadata of."""
    if torrent.get("private") is True:
        return Privacy.PRIVATE
    if torrent.get("private") is False and torrent.get("has_metadata") is True:
        return Privacy.PUBLIC
    return Privacy.UNKNOWN


class _Shown:
    """What of a torrent's text may be shown: the values of the whole torrent list are declared
    (:func:`_find`), and this torrent's hashes read as their codes."""

    def __init__(self, torrent: Mapping[str, Any], values: masker.Declared) -> None:
        self._hashes = [torrent.get(key) for key in ("hash", "infohash_v1", "infohash_v2")]
        self._declared = values
        # For the plan or the result, which keep them for the calls that follow.
        self.declared: tuple[Declare, ...] = values.literals

    def plain(self, value: str) -> bool:
        """Whether ``value`` holds nothing that only the torrent list's values tell as
        sensitive."""
        if len(value) > MAX_JUDGED or self._codes(value) != value:
            return False
        # The whole value: the journal keeps far more of it than an answer shows. By the masker
        # itself, since ``text`` adds what the call has declared to both sides.
        hidden = mask(value, self._declared)
        return hidden is not None and hidden == mask_text(value)

    def names(self, found: Sequence[str]) -> tuple[str, ...]:
        """The app's names, for a refusal to list."""
        return tuple(self._codes(name) for name in found)

    def _codes(self, value: str) -> str:
        for found in self._hashes:
            value = str(download_code.hide(value, found))
        return value

    def title(self, name: str) -> str:
        name = self._codes(name)
        return name if self.plain(name) else _HIDDEN_NAME


def _target(download: str, torrent: Mapping[str, Any], shown: _Shown) -> Target:
    # The code, not the hash: the identity is shown to whoever confirms.
    return Target(identity=f"torrent:{download}", title=shown.title(torrent["name"]))


def _not_shown() -> PlanRefused:
    return PlanRefused(
        "tracker_value",
        "A category or tag of this change holds a value of a tracker address, or this torrent's "
        "hash, so MCParr does not show it or change it.",
    )


# --- the category -------------------------------------------------------------------------------


def _chain(categories: Mapping[str, Any], name: str) -> list[Mapping[str, Any]]:
    """The settings of ``name`` and its parents, as far as qBittorrent holds any."""
    found: list[Mapping[str, Any]] = []
    while name:
        options = categories.get(name)
        if options is not None:
            if not isinstance(options, dict):
                raise _unexpected()
            found.append(options)
        name = name.rpartition("/")[0]
    return found


def _untold() -> PlanRefused:
    return PlanRefused(
        "share_limits_unknown",
        "MCParr can't tell from what qBittorrent reports whether this category changes the "
        "torrent's share limits, which could stop or remove it.",
    )


def _share_keys(
    version: tuple[int, int, int], torrent: Mapping[str, Any], chains: list[Mapping[str, Any]]
) -> tuple[str, ...]:
    """The share settings a category can give this torrent, once every answer has the form of
    ``version``'s."""
    if version < _WITH_LIMITS:
        keys: tuple[str, ...] = ()
        if "share_limit_action" in torrent or _MODE in torrent:
            raise _untold()
    else:
        mode = version >= _WITH_MODE or _MODE in torrent or any(_MODE in c for c in chains)
        keys = tuple(key for key in _SHARE if mode or key != _MODE)
    for options in (torrent, *chains):
        if any(key not in options or not _SHARE[key][1](options[key]) for key in keys):
            raise _untold()
    if any(set(options) - _CATEGORY_KEYS - set(keys) for options in chains):
        raise _untold()
    return keys


def _keeps_limits(
    version: tuple[int, int, int],
    torrent: Mapping[str, Any],
    categories: Mapping[str, Any],
    new: str,
) -> dict[str, object]:
    """Refuse a category that could give the torrent another share limit or limit action than it
    has now. Gives what was compared, for the next plan to find unchanged."""
    old_chain, new_chain = _chain(categories, torrent["category"]), _chain(categories, new)
    if torrent["category"] and torrent["category"] not in categories:
        raise _untold()
    keys = _share_keys(version, torrent, [*old_chain, *new_chain])
    compared: dict[str, object] = {}
    for key in keys:
        default = _SHARE[key][0]
        old, after = (
            next((c[key] for c in chain if c[key] != default), default)
            for chain in (old_chain, new_chain)
        )
        compared[key] = [torrent[key], old, after]
        if torrent[key] == default and old != after:
            raise PlanRefused(
                "share_limits",
                "This category, or a parent of it, could give the torrent other share limits or "
                "another action at the limit than it has now, and qBittorrent could then stop or "
                "remove it, with its files.",
            )
    return compared


async def plan_category(context: PlanContext, arguments: SetCategoryInput) -> Plan:
    instance = _instance(context, arguments.instance)
    wanted = arguments.category
    client = context.client(instance)
    try:
        version = await _version(client)
        torrent, values = await _torrent(client, arguments.download)
        categories = await _json(client, "categories")
    finally:
        await client.aclose()
    if not isinstance(categories, dict):
        raise _unexpected()
    shown = _Shown(torrent, values)
    if wanted not in categories:
        raise PlanRefused(
            "no_category",
            "qBittorrent has no category of exactly this name.",
            names=shown.names(sorted(categories)),
        )
    if never_sent(wanted) or not _CATEGORY_PLACE.accepts(wanted):
        raise PlanRefused("category_name", "MCParr never sends a category of this name.")
    old = torrent["category"]
    if not (shown.plain(wanted) and (not old or shown.plain(old))):
        raise _not_shown()
    no_change = old == wanted
    compared: dict[str, object] = {}
    if not no_change:
        if torrent.get("auto_tmm") is not False:
            raise PlanRefused(
                "auto_tmm",
                "Automatic torrent management is on for this torrent, or qBittorrent does not "
                "say: another category could move its files.",
            )
        compared = _keeps_limits(version, torrent, categories, wanted)
    return Plan(
        target=_target(arguments.download, torrent, shown),
        changes=() if no_change else (Change("category", old or None, wanted),),
        facts={
            "hash": torrent["hash"],
            "name": torrent["name"],
            "category": old,
            "version": list(version),
            "limits": compared,
        },
        no_change=no_change,
        privacy=_privacy(torrent),
        declared=shown.declared,
    )


def _planned_category(plan: Plan) -> tuple[str, str]:
    """The torrent's hash and the new category that a plan holds."""
    found = plan.facts.get("hash")
    if len(plan.changes) != 1 or not isinstance(found, str):
        raise ValueError("this plan holds no change to send")
    change = plan.changes[0]
    if (
        change.field != "category"
        or not isinstance(change.new, str)
        or not change.new
        or (change.old or "") != plan.facts.get("category")
        or change.old == change.new
    ):
        raise ValueError("this plan's change is not one of the category")
    return found, change.new


def expected_category(plan: Plan) -> ExpectedRequest:
    found, category = _planned_category(plan)
    return ExpectedRequest(
        rule=SET_CATEGORY_RULE.name, body={"hashes": found, "category": category}
    )


def category_meaning(plan: Plan) -> str:
    return (
        "No file moves. Sonarr, Radarr, other tools and scripts that act on a torrent's category "
        "may then treat this torrent differently, and could move or remove it later."
    )


def category_phrase(plan: Plan) -> str:
    return "Change the category of"


# --- the tags -----------------------------------------------------------------------------------


def _split(tags: str) -> list[str]:
    """The tags of one torrent, as the list joins them: a tag holds no comma."""
    return [tag for tag in (part.strip() for part in tags.split(",")) if tag]


def _unread(settings: Tags, wanted: str) -> PlanRefused:
    """A tag list that cannot be read: which one, and the name at fault where one is."""
    place, name = next(
        (fault for fault in settings.faults if fault[0] in (wanted, "writes.tags")),
        (wanted, None),
    )
    return PlanRefused(
        "tags_unread",
        f"MCParr cannot read {place}, so no tag is changed. Its owner can see why under "
        "Settings, Changes, or in config.yaml.",
        names=() if name is None else (name,),
    )


def _allowed(settings: Tags, wanted: Sequence[str]) -> None:
    """Hold the owner's tag settings, in both directions."""
    if settings.protected is None:
        raise _unread(settings, "writes.tags.protected")
    protected = {tag.casefold() for tag in settings.protected}
    if any(tag.casefold() in protected for tag in wanted):
        raise PlanRefused("tag_protected", "MCParr's owner protects one of these tags.")
    if any(tag not in settings.allowed for tag in wanted):
        if any(place == "writes.tags.allowed" for place, _ in settings.faults):
            raise _unread(settings, "writes.tags.allowed")
        raise PlanRefused(
            "tag_not_allowed",
            "MCParr changes only the tags its owner allows in Settings, Changes (or "
            "writes.tags.allowed in config.yaml), and one of these is not there."
            + ("" if settings.allowed else " No tag is listed there."),
            names=tuple(sorted(settings.allowed)),
        )


async def plan_tags(context: PlanContext, arguments: ChangeTagsInput) -> Plan:
    instance = _instance(context, arguments.instance)
    wanted = arguments.tags
    # One at a time: a list of names to the rule is a list of different ones, whatever the case.
    if not all(_TAGS_PLACE.accepts([tag]) for tag in wanted):
        raise PlanRefused(
            "tag_name",
            "A tag has no comma and no space around it, holds only characters that show, and is "
            "not the word all or a *.",
        )
    _allowed(context.tags(instance), wanted)
    client = context.client(instance)
    try:
        version = await _version(client)
        torrent, values = await _torrent(client, arguments.download)
        known = await _json(client, "tags")
    finally:
        await client.aclose()
    if not isinstance(known, list) or not all(isinstance(tag, str) for tag in known):
        raise _unexpected()
    old = _split(torrent["tags"])
    adding = arguments.change == "add"
    changed = [tag for tag in wanted if (tag in old) is not adding]
    new = [*old, *changed] if adding else [tag for tag in old if tag not in changed]
    shown = _Shown(torrent, values)
    if any(len(tag) > MAX_JUDGED for tag in (*old, *new)):
        raise PlanRefused(
            "tag_too_long",
            "A tag of this torrent is too long for MCParr to show whole, so it changes no tag "
            "of it.",
        )
    if not all(shown.plain(tag) for tag in (*old, *new)):
        raise _not_shown()
    made = adding and any(tag not in known for tag in changed)
    return Plan(
        target=_target(arguments.download, torrent, shown),
        changes=(Change("tags", tuple(old), tuple(new)),) if changed else (),
        facts={
            "hash": torrent["hash"],
            "name": torrent["name"],
            "tags": old,
            "change": arguments.change,
            "version": list(version),
        },
        no_change=not changed,
        privacy=_privacy(torrent),
        person_reasons=frozenset({PersonReason.NEW_NAME}) if made else frozenset(),
        declared=shown.declared,
    )


def _planned_tags(plan: Plan) -> tuple[str, bool, list[str], list[str]]:
    """The torrent's hash, whether tags are added, the ones that are sent and the tags the torrent
    has after it."""
    found, how, before = (plan.facts.get(key) for key in ("hash", "change", "tags"))
    if len(plan.changes) != 1 or not isinstance(found, str) or how not in ("add", "remove"):
        raise ValueError("this plan holds no change to send")
    change = plan.changes[0]
    if (
        change.field != "tags"
        or not isinstance(change.old, tuple)
        or not isinstance(change.new, tuple)
        or list(change.old) != before
    ):
        raise ValueError("this plan's change is not one of the tags")
    old = [str(tag) for tag in change.old]
    new = [str(tag) for tag in change.new]
    adding = how == "add"
    less, more = (old, new) if adding else (new, old)
    sent = [tag for tag in more if tag not in less]
    if not sent or any(tag not in more for tag in less):
        raise ValueError("this plan's tags do not go one way")
    return found, adding, sent, new


def expected_tags(plan: Plan) -> ExpectedRequest:
    found, adding, sent, _ = _planned_tags(plan)
    rule = ADD_TAGS_RULE if adding else REMOVE_TAGS_RULE
    # Never empty: the rule takes 1 to MAX_TAGS names, and no tags would remove every one.
    return ExpectedRequest(rule=rule.name, body={"hashes": found, "tags": sent})


def tags_meaning(plan: Plan) -> str:
    return (
        "Cleanup tools and scripts that act on a torrent's tags may then treat this torrent "
        "differently, and could move or remove it later."
    )


def tags_phrase(plan: Plan) -> str:
    return "Add tags to" if _planned_tags(plan)[1] else "Remove tags from"


# --- the send and the read back -----------------------------------------------------------------


async def _read_back(
    context: ApplyContext, instance: str, found: str
) -> tuple[dict[str, Any] | None, masker.Declared | None]:
    client = context.client(instance)
    try:
        torrents, values = await _find(client, lambda value: value == found)
    finally:
        await client.aclose()
    return (torrents[0] if torrents else None), values


_GONE: Final = (Change("torrent", "there", "gone"),)


async def _send(context: ApplyContext, instance: str, request: ExpectedRequest) -> bool:
    """Send ``request`` once. False where the answer was lost: it may or may not have arrived."""
    try:
        await context.writer(instance).send(request.rule, body=request.body)
    except WriteUnknown:
        return False
    return True


def _category_found(
    torrent: Mapping[str, Any], values: masker.Declared, asked: str
) -> tuple[Change, _Shown]:
    """The torrent's category as read. One the plan did not ask for was not judged by it."""
    now = torrent.get("category")
    if not isinstance(now, str):
        raise _unexpected()
    shown = _Shown(torrent, values)
    if now and now != asked and not shown.plain(now):
        now = _NOT_SHOWN
    return Change("category", asked, now or None), shown


def _tags_found(
    torrent: Mapping[str, Any], values: masker.Declared, asked: list[str]
) -> tuple[Change, _Shown]:
    """The torrent's tags as read: the asked ones, in the asked order, where they are the same."""
    joined = torrent.get("tags")
    if not isinstance(joined, str):
        raise _unexpected()
    tags = _split(joined)
    shown = _Shown(torrent, values)
    if sorted(tags) == sorted(asked):
        found = tuple(asked)
    else:
        found = tuple(tag if shown.plain(tag) else _NOT_SHOWN for tag in tags)
    return Change("tags", tuple(asked), found), shown


async def _result(
    context: ApplyContext,
    instance: str,
    torrent_hash: str,
    answered: bool,
    read: Callable[[Mapping[str, Any], masker.Declared], tuple[Change, _Shown]],
) -> ApplyResult:
    """What the torrent shows after the send, read once. Without an answer the outcome stays
    unknown whatever it shows: another program could have made it so."""
    unread = ApplyResult(Outcome.APPLIED_UNVERIFIED if answered else Outcome.UNKNOWN)
    try:
        torrent, values = await _read_back(context, instance, torrent_hash)
        if torrent is None:
            return ApplyResult(Outcome.DRIFT if answered else Outcome.UNKNOWN, _GONE)
        if values is None:  # too much to mask, so no text of it is shown
            return unread
        change, shown = read(torrent, values)
    except Exception:  # noqa: BLE001 - only the read back failed; what was sent stands
        return unread
    if not answered:
        outcome = Outcome.UNKNOWN
    else:
        outcome = Outcome.APPLIED if change.new == change.old else Outcome.DRIFT
    return ApplyResult(outcome, (change,), declared=shown.declared)


async def apply_category(context: ApplyContext, plan: Plan) -> ApplyResult:
    """Send the request of :func:`expected_category` once, then read the torrent again: a success
    answer says nothing of whether there was a torrent to change."""
    found, category = _planned_category(plan)
    request = expected_category(plan)
    (instance,) = context.instances(KIND)
    answered = await _send(context, instance, request)
    return await _result(
        context,
        instance,
        found,
        answered,
        lambda torrent, values: _category_found(torrent, values, category),
    )


async def apply_tags(context: ApplyContext, plan: Plan) -> ApplyResult:
    """As :func:`apply_category`. The torrent's tags must be exactly the previewed ones."""
    found, _, _, new = _planned_tags(plan)
    request = expected_tags(plan)
    (instance,) = context.instances(KIND)
    answered = await _send(context, instance, request)
    return await _result(
        context,
        instance,
        found,
        answered,
        lambda torrent, values: _tags_found(torrent, values, new),
    )


SET_CATEGORY: Final = ActionSpec(
    name="qbittorrent_set_category",
    title="Set a torrent's category",
    description=(
        "Puts one torrent in an existing qBittorrent category. Refused where it could move files "
        "(automatic torrent management on) or change the torrent's share limits."
    ),
    service=KIND,
    cls=ActionClass.LOCAL,
    effects=frozenset(),
    input_model=SetCategoryInput,
    plan=plan_category,
    apply=apply_category,
    expected=expected_category,
    meaning=category_meaning,
    phrase=category_phrase,
    plan_reads=("version", "torrents", "categories"),
    write_rules=(SET_CATEGORY_RULE,),
    targets_torrent=True,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)

CHANGE_TAGS: Final = ActionSpec(
    name="qbittorrent_change_tags",
    title="Add or remove a torrent's tags",
    description=(
        "Adds or removes tags of one torrent in qBittorrent. Only tags that MCParr's owner lists "
        "as allowed."
    ),
    service=KIND,
    cls=ActionClass.LOCAL,
    effects=frozenset(),
    input_model=ChangeTagsInput,
    plan=plan_tags,
    apply=apply_tags,
    expected=expected_tags,
    meaning=tags_meaning,
    phrase=tags_phrase,
    plan_reads=("version", "torrents", "tags"),
    owner_settings=frozenset({OwnerSetting.TAGS}),
    write_rules=(ADD_TAGS_RULE, REMOVE_TAGS_RULE),
    targets_torrent=True,
    plan_reasons=frozenset({PersonReason.NEW_NAME}),
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)
