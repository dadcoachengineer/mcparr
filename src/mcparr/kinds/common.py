"""What the service kinds' tools share: the instance argument, paging, JSON reading and fencing.

A tool for a kind with several instances takes an ``instance`` argument; with one enabled instance
it may be left out. A list is paged with ``limit`` (default 50, at most 500) and reports ``total``,
``returned`` and ``truncated`` (PRD section 5). A response that is not the JSON a tool expects is a
:class:`~mcparr.tools.registry.ToolError` that names the service and instance, never the body.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Final

import anyio.from_thread
import anyio.to_thread
import httpx
from pydantic import BeforeValidator, Field, field_validator

from mcparr import download_code, left_out, person_code
from mcparr.kinds.base import clean_version
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import Response, ServiceClient
from mcparr.outbound.rules import ArgValue, Scalar
from mcparr.safety import marker_guard
from mcparr.safety.fence import FENCE_CLOSE, TRUNCATION_MARKER, fence
from mcparr.safety.markers import SENTINEL, mark_runs_within
from mcparr.safety.masker import (
    EDGE_LEAST,
    MARKERS,
    Category,
    Declared,
    Edge,
    Literal,
    held_masker,
    mask,
    mask_held,
    mask_text,
)
from mcparr.safety.own import quoted_name
from mcparr.safety.redact import (
    REDACTED,
    current_held,
    held_bounded,
    last_step_at,
    shows_other,
    unstepped,
)
from mcparr.safety.shown import declared_names, hides, read_over, with_call_values
from mcparr.tools.registry import (
    NameAnInstance,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    UnexpectedAnswer,
    UnknownInstance,
)

DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 500

InstanceName = Annotated[
    str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$", max_length=32, description="Instance name")
]
RatingKeyNumber = Annotated[int, Field(ge=1, le=999_999_999)]
"""The number form of a media server's item id, shared by ``plex_item`` and ``tracearr_history``."""
Limit = Annotated[
    int, Field(ge=1, le=MAX_LIMIT, description=f"Most items to return (1 to {MAX_LIMIT})")
]


class InstanceInput(ToolInput):
    instance: InstanceName | None = Field(
        default=None, description="The instance to read; may be left out when there is one"
    )


# The one sentence every tool that an assistant may use to tell what was played carries (#520): a
# title missing from a history is not shown to be unplayed.
NOT_SHOWN_AS_PLAYED = (
    "A title not shown as played here may still have been played: a history reaches back only so "
    "far, a short play may be left out, and a mark set by hand is not a play, so never call "
    "something unwatched on this alone."
)


# For a tool that carries no play data at all, and for one whose list a person may delete from.
NO_PLAY_DATA = (
    "This has no play data: it does not show whether anyone has played a title, so never call "
    "something unwatched, or safe to delete, from it alone."
)
SCHEDULED_NOT_UNWATCHED = (
    "A title being scheduled here does not show that nobody has played it, and a title missing "
    "does not show that it was played: this tool does not read Maintainerr's rules or any play "
    "data, so never call something unwatched, or safe to delete, from it alone."
)


class PagedInput(InstanceInput):
    limit: Limit = DEFAULT_LIMIT


class DownloadInput(PagedInput):
    """A list that can be narrowed to one download by its code."""

    download: str | None = Field(
        default=None,
        min_length=1,
        max_length=download_code.LENGTH + len(download_code.PREFIX),
        pattern=download_code.PATTERN.pattern,
        description="Only this download, by its code (the `download` field of a queue or history "
        "of Sonarr or Radarr, or of a list of another client). The same code is the same download "
        "in every app.",
    )

    @field_validator("download", mode="before")
    @classmethod
    def _is_a_code(cls, value: object) -> object:
        if value is not None and not download_code.is_code(value):
            raise ValueError(
                "download: not a download code. Give a `download` value an app returned: "
                f"{download_code.PREFIX} and {download_code.LENGTH} letters or digits"
            )
        return value


def _is_a_person_code(value: object) -> object:
    if value is not None and not person_code.is_code(value):
        raise ValueError(
            "person: not a person code. Give a `person` value an app returned: "
            f"{person_code.PREFIX} and {person_code.LENGTH} letters or digits"
        )
    return value


PersonCode = Annotated[
    str,
    Field(
        min_length=1,
        max_length=person_code.LENGTH + len(person_code.PREFIX),
        pattern=person_code.PATTERN.pattern,
    ),
    BeforeValidator(_is_a_person_code),
]
"""A person's code, as an argument: only the form of one is accepted, never an account id, so a
code cannot be tested against guessed ids through an argument (#534)."""


class Paged(ToolOutput):
    """A page of a list: how many there are, how many came back, and whether some were left."""

    instance: str
    total: int
    returned: int
    truncated: bool


# Letters that Unicode does not take apart into a base letter and a mark, as they are read in
# English: "aesop" finds "Æsop", "lodz" finds "Łódź". Applied to the case-folded text.
_UNDECOMPOSED: Final = {
    ord("æ"): "ae",
    ord("œ"): "oe",
    ord("ø"): "o",
    ord("ł"): "l",
    ord("đ"): "d",
    ord("ð"): "d",
    ord("þ"): "th",
    ord("ħ"): "h",
    0x131: "i",
}


def fold(value: str) -> str:
    """``value`` without accents and case, to match a title the way a person reads it.

    Combining marks are dropped before the decomposition as well as after it: each would be
    dropped anyway, and a long run of them out of canonical order costs a quadratic reordering.
    """
    bare = "".join(c for c in value if not unicodedata.combining(c))
    parts = unicodedata.normalize("NFKD", bare)
    folded = "".join(c for c in parts if not unicodedata.combining(c)).casefold()
    return folded.translate(_UNDECOMPOSED)


def choose_instance(context: ToolContext, kind: str, wanted: str | None) -> str:
    """The instance a call reads: the one named, or the only enabled one of ``kind``."""
    names = context.instances(kind)
    if wanted is not None:
        if wanted not in names:
            raise UnknownInstance(f"no enabled {kind} instance named {wanted!r}")
        return wanted
    if len(names) == 1:
        return names[0]
    if not names:
        raise UnknownInstance(f"no enabled {kind} instance")
    friendly = context.friendly_names(kind)
    text = f"name the {kind} instance to read: one of "
    spans = [(len("name the "), len("name the ") + len(kind))]
    for index, name in enumerate(names):
        if index:
            text += ", "
        spans.append((len(text), len(text) + len(name)))
        text += name
        if name in friendly:
            text += ' ("'
            shown = quoted_name(friendly[name])
            spans.append((len(text), len(text) + len(shown)))
            text += shown + '")'
    raise NameAnInstance(text, tuple(spans))


async def get_response_json(
    client: ServiceClient,
    rule: str,
    *,
    path: Mapping[str, ArgValue] | None = None,
    query: Mapping[str, Scalar] | None = None,
    body: Mapping[str, Scalar] | None = None,
) -> tuple[Any, httpx.Headers]:
    """Send ``rule``; the answer parsed as JSON, and its headers."""
    response: Response = await client.send(rule, path=path, query=query, body=body)
    try:
        return json.loads(response.content), response.headers
    except (UnicodeDecodeError, ValueError, RecursionError):  # too deep to parse is not JSON (#163)
        raise UnexpectedAnswer(
            f"{client.kind} instance {client.instance!r}: the answer is not JSON"
        ) from None


async def get_json(
    client: ServiceClient,
    rule: str,
    *,
    path: Mapping[str, ArgValue] | None = None,
    query: Mapping[str, Scalar] | None = None,
    body: Mapping[str, Scalar] | None = None,
) -> Any:
    """Send ``rule`` and parse the answer as JSON."""
    return (await get_response_json(client, rule, path=path, query=query, body=body))[0]


async def read(
    context: ToolContext,
    instance: str,
    rule: str,
    *,
    path: Mapping[str, ArgValue] | None = None,
    query: Mapping[str, Scalar] | None = None,
) -> Any:
    """Open the instance's guarded client, send one request, close the client."""
    client = context.client(instance)
    try:
        return await get_json(client, rule, path=path, query=query)
    finally:
        await client.aclose()


async def read_each(
    context: ToolContext,
    instance: str,
    rule: str,
    on_element: Callable[[Any], None],
    *,
    path: Mapping[str, ArgValue] | None = None,
    query: Mapping[str, Scalar] | None = None,
    within: str | None = None,
    keep: Collection[str] = (),
    kept: dict[str, Any] | None = None,
    rows: Collection[str] = (),
) -> None:
    """Send one request whose answer is a JSON array (with ``within``, the member of an object
    that holds it), and pass each element to ``on_element`` as it arrives, keeping none of them
    (:meth:`ServiceClient.send_each`)."""
    client = context.client(instance)
    try:
        await client.send_each(
            rule,
            on_element,
            path=path,
            query=query,
            within=within,
            keep=keep,
            kept=kept,
            rows=rows,
        )
    finally:
        await client.aclose()


def unexpected(kind: str, instance: str) -> ToolError:
    return UnexpectedAnswer(
        f"{kind} instance {instance!r}: the answer is not in the expected shape"
    )


def read_rows(value: object, kind: str, instance: str, *keys: str) -> list[dict[str, Any]]:
    """The rows of a list the app answers: the objects that hold at least one of ``keys``, the
    key or keys every row of that app has (#540). A row that is not an object, or has none of
    them, is left out and counted, and the result says how many (:mod:`mcparr.left_out`). A list
    of which no row can be read is not in the expected shape: never an empty list, which would
    say that the app has nothing. With no ``keys`` any object is a row (a list whose rows have no
    one key in common, Tracearr's). A list the app sends empty is an empty list."""
    found = as_list(value, kind, instance)
    rows = [r for r in found if isinstance(r, dict) and (not keys or any(key in r for key in keys))]
    if found and not rows:
        raise unexpected(kind, instance)
    left_out.note(len(found) - len(rows))
    return rows


def read_keyed(value: object, kind: str, instance: str, *keys: str) -> dict[str, dict[str, Any]]:
    """The members of an object the app keys by id (Tdarr's nodes, Deluge's torrents): those that
    are objects holding at least one of ``keys``, by their key. As :func:`read_rows`: others are
    left out and counted, and an object of which no member can be read is not in the expected
    shape. An empty object stays empty."""
    found = as_dict(value, kind, instance)
    kept = {k: v for k, v in found.items() if isinstance(v, dict) and any(key in v for key in keys)}
    if found and not kept:
        raise unexpected(kind, instance)
    left_out.note(len(found) - len(kept))
    return kept


def read_members(value: object, kind: str, instance: str, *keys: str) -> list[dict[str, Any]]:
    """:func:`read_keyed`, as the list of its members."""
    return list(read_keyed(value, kind, instance, *keys).values())


def as_dict(value: object, kind: str, instance: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise unexpected(kind, instance)
    return value


def as_app_dict(value: object, kind: str, instance: str, *keys: str) -> dict[str, Any]:
    """An answer that is an object holding at least one of ``keys``, which the app's own answer to
    that request always has. An answer without any (a bare ``{}``, or another service's) is not
    the app's (#506), so a status check never calls it ``ok``."""
    data = as_dict(value, kind, instance)
    if not any(key in data for key in keys):
        raise unexpected(kind, instance)
    return data


# The apps whose status answer names the app, as they write it, by kind (#560).
_APP_TITLES: Final = {
    "sonarr": "Sonarr",
    "radarr": "Radarr",
    "lidarr": "Lidarr",
    "prowlarr": "Prowlarr",
    "jellyfin": "Jellyfin",
    "emby": "Emby",
}


def other_app(name: object, kind: str) -> str | None:
    """What a status answer says it is when that is another app this knows (``this is Sonarr, not
    Radarr``, one sentence for the page, Test, ``stack_health`` and the Activity's reason), else
    None. A name that is missing, not text or not one of those apps (an old version, a fork, a
    renamed build) is no proof of anything, and the instance stays as it was (#560). Case is
    ignored, and so is anything after the name (Jellyfin's is "Jellyfin Server")."""
    if not isinstance(name, str) or kind not in _APP_TITLES:
        return None
    said = name.strip().casefold()
    for other, title in _APP_TITLES.items():
        if other != kind and (said == other or said.startswith(other + " ")):
            return f"this is {title}, not {_APP_TITLES[kind]}: check the address and the key"
    return None


_DIGIT_VERSION: Final = re.compile(r"v?[0-9]+\.[ -~]{0,63}")


def app_version(value: object, kind: str, instance: str) -> str | None:
    """The version of an app whose own version text always has a number with a dot, after an
    optional ``v`` (qBittorrent's ``QBT_VERSION`` is ``v`` and the number, a build or status suffix
    after it; Maintainerr's is its package version, ``0.0.0`` without one), whatever follows:
    ``5.3.0.1``, ``v4.6.7``, ``4.6.7rc1``. Any other text is not the app's (#506), and nothing
    printable is turned away for what follows the number. The result is the version as it is
    shown, None where it is too odd to show."""
    if not isinstance(value, str) or not _DIGIT_VERSION.fullmatch(value) or "<" in value:
        raise unexpected(kind, instance)
    return clean_version(value)


def as_list(value: object, kind: str, instance: str) -> list[Any]:
    if not isinstance(value, list):
        raise unexpected(kind, instance)
    return value


def records(value: object, kind: str, instance: str) -> tuple[list[dict[str, Any]], int]:
    """The records and total of a Servarr-style page (``records`` and ``totalRecords``)."""
    page = as_dict(value, kind, instance)
    found = as_list(page.get("records"), kind, instance)
    items = [item for item in found if isinstance(item, dict)]
    if found and not items:
        raise unexpected(kind, instance)
    left_out.note(len(found) - len(items))
    total = whole(page.get("totalRecords"))
    return items, max(total if total is not None else 0, len(items))


# --- projecting single values: each returns None for a value of the wrong type.


def masked_plain(value: str, *, lines: bool = False) -> str:
    """``value`` as a kind masks it on the shared masker, with no last step: the
    values the call holds masked as one text (see :func:`mcparr.safety.masker.mask_text`), the
    whole text hidden where the masker gives none. Every pick a kind makes is made on this, and
    :func:`stepped_text` lays the step over what is picked (#379). With ``lines`` the line breaks
    of ``value`` stay."""
    with unstepped():
        masked = mask_text(value, lines=lines)
    return REDACTED if masked is None else masked


def stepped_text(
    service: str, value: str, masked: str, limit: int, *, lines: bool = False
) -> tuple[str, bool]:
    """What :func:`text` shows of ``masked``, ``value`` masked without the step (see
    :func:`masked_plain`), cut to ``limit``: the cut falls where it falls on ``masked``, and the
    step, the call's setting and the numbers are laid over what is left, within the room the cut
    leaves. The text, and whether it is cut. ``value`` may be a text that ``masked`` is only
    partly of: what cannot be laid over it is left as ``masked`` has it."""
    stepped, at, cut = last_step_at(masked, limit, MARKERS)
    declared = declared_names()
    read, at = read_over(service, value, declared, masked, stepped, at, limit, lines=lines)
    shown, at = marker_guard.attempt(
        "numbering a text",
        mark_runs_within,
        lambda: (read, at),
        value,
        read,
        declared,
        service,
        at=at,
        limit=limit,
        lines=lines,
    )
    return shown[:at], cut or at < len(shown)


def text(
    service: str,
    field: str,
    value: object,
    *,
    max_length: int = 300,
    declared: Declared | None = None,
    then: Callable[[str], str] | None = None,
    edge: Edge | None = None,
    edge_least: int = EDGE_LEAST,
) -> str | None:
    """Untrusted text from a service (a title, a name), redacted (R4) and then fenced (R5).

    Every free-text value passes the redactor, not only error text: a download client or indexer
    can be named after its host or account, and a queue title can be the URL a download comes from.

    With ``declared``, the values a kind declares sensitive for the call, the text takes the
    shared masker's path (:func:`mcparr.safety.masker.mask`), and the cut to ``max_length`` never
    splits a marker (#333). A kind that declares nothing gets that path too, with the values the
    call holds alone. Where a call is numbered
    (:mod:`mcparr.safety.markers`), a masked address, host name, email or user name is written so
    that the call's last step gives it its number. The cut to ``max_length`` falls where it falls
    on the masker's answer without the last step, and a number is given only where its text still
    fits (see :func:`mcparr.safety.markers.mark_runs_within`). What the call's service shows
    beyond the default is read over the masker's answer (:func:`mcparr.safety.shown.read_over`)
    before that, at the place of the cut of the default's answer: it moves no cut. With no
    ``declared``, the values the call's service declared by kind (see
    :func:`mcparr.safety.shown.declare`) are the ones declared.

    ``then`` is a pass of the kind's own that runs on the masker's answer and may only replace runs
    of it by markers: what it gives is checked, and where it shows anything new the whole text is
    masked (see :func:`mcparr.safety.masker._after`). ``edge`` (``"start"`` or ``"end"``) also
    masks the part of a value, ``edge_least`` characters or more, at that edge of the text, where
    someone else cut it. Both need the masker's path.

    The values the whole call declared (an action's plan) are added to ``declared`` here, so in
    such a call a comparison of ``text(declared=...)`` with ``text()`` finds no difference.
    """
    if not isinstance(value, str) or value == "":
        return None
    if declared is None:
        declared = declared_names()
    # And what the whole call declared, as an action's plan does.
    declared = with_call_values(declared, service)
    # Every pick, and the cut, are made on the answer without the last step: the cut falls
    # where it falls there, and the step, the setting and the numbers are laid over what is
    # left, each within the room the cut leaves (#379).
    with unstepped():
        masked = (
            mask(value, declared, edge=edge, edge_least=edge_least, then=then)
            if declared is not None
            else mask_text(value, edge=edge, edge_least=edge_least, then=then)
        )
    stepped, at, cut = last_step_at(REDACTED if masked is None else masked, max_length, MARKERS)
    read, at = read_over(service, value, declared, masked, stepped, at, max_length)
    shown, at = marker_guard.attempt(
        "numbering a text",
        mark_runs_within,
        lambda: (read, at),
        value,
        read,
        declared,
        service,
        at=at,
        limit=max_length,
        lines=False,
    )
    return fence(
        service,
        field,
        shown[:at],
        max_length=max(max_length, at),
        whole=MARKERS,
        cut=cut or at < len(shown),
    )


# What stands for a dot in a kept run while the shape passes read the text: an ASCII character that
# no shape reads, and that a kept value (digits and dots) and a Docker tag can not hold.
_STAND_IN: Final = "~"


def device_text(
    service: str,
    field: str,
    value: object,
    *,
    max_length: int = 100,
    declared: Declared | None = None,
) -> str | None:
    """A device's name, as :func:`text` gives it, hidden in this field alone where the call's
    setting hides device names (#535). It is not declared for the whole call as a person's name
    is: a player reports "Chrome", "TV" or "Roku" as its name, and the same word in the platform,
    the app or a title must stay readable. Hidden, the name reads ``[REDACTED]``, or
    ``[REDACTED-DEVICE-1]`` where the call is numbered, with one number for each name."""
    if not isinstance(value, str) or value.strip() == "" or not hides(ValueKind.DEVICE_NAME):
        return text(service, field, value, max_length=max_length, declared=declared)
    base = declared if declared is not None else declared_names()
    found = {*(base.literals if base is not None else ()), Literal(value, Category.DEVICE_NAME)}
    here = Declared(tuple(sorted(found, key=lambda lit: (lit.value, lit.category))))
    return text(service, field, value, max_length=max_length, declared=here)


def text_keeping(
    service: str,
    field: str,
    value: object,
    kept: list[tuple[int, int]],
    *,
    max_length: int = 300,
) -> str | None:
    """:func:`text`, except that each run of ``value`` at ``kept`` (start, end), which holds only
    digits and dots, is not read by the shape passes as an address: a version (``4.10.3.0``) that
    a field's own form tells from one. A value the call holds or declares is still masked, in
    every form, as it is in :func:`text`, and so is a run that one touches. The text goes through
    :func:`text` as it is, and nothing is kept, wherever the masker's values would not be found
    just as before: in a text with a character that a fence changes (so that places differ), or
    that holds the stand-in; where a value found touches a kept run; where runs overlap; or where
    a kept run is not in the answer as it was written (a cut, or a value found over its stand-in).
    Only a field whose form tells a version from an address may use it (``tests/
    test_kinds_use_the_masker.py`` allows Docker's image alone)."""
    shown = text(service, field, value, max_length=max_length)
    if not isinstance(value, str) or not kept or shown is None:
        return shown
    if not value.isascii() or not value.isprintable() or _STAND_IN in value:
        return shown
    if any(not 0 <= a < b <= len(value) or set(value[a:b]) - set("0123456789.") for a, b in kept):
        return shown
    runs = sorted(kept)
    if any(runs[i][1] > runs[i + 1][0] for i in range(len(runs) - 1)):
        return shown
    stand = value
    for a, b in runs:
        stand = stand[:a] + stand[a:b].replace(".", _STAND_IN) + stand[b:]
    declared = declared_names()
    held = current_held()
    masker = held_masker(held) if declared is None else declared.masker(frozenset(), held)
    if any(s.start < b and a < s.end for s in masker.spans(value) for a, b in runs):
        return shown
    shapes = text(service, field, stand, max_length=max_length)
    if shapes is None:
        return shown
    for a, b in runs:
        kept_form = stand[a:b]
        if kept_form not in shapes:
            return shown
        shapes = shapes.replace(kept_form, value[a:b], 1)
    return shapes


async def masking[**P, T](
    pool: anyio.CapacityLimiter, func: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """``func(*args)`` in a worker thread of ``pool``, in a copy of this call's context: it sees
    the values held for the call, and a user name it notes is noted for it. Each service that
    masks has a pool of its own, of two: a thread can not be stopped, so how many may run is
    small, and one service's calls never wait behind another's. A call that waits for a thread
    is cancelled by the call deadline; one that has a thread stops at its next
    :func:`check_cancelled` (#352)."""
    if kwargs:
        raise TypeError("no keyword arguments")
    return await anyio.to_thread.run_sync(func, *args, limiter=pool)


def check_cancelled() -> None:
    """In a worker thread of :func:`masking`, raise if the call that started it was cancelled, so
    that the thread ends and its slot is free; elsewhere, nothing."""
    try:
        anyio.from_thread.check_cancelled()
    except anyio.NoEventLoopError:
        return


def redacted(service: str, field: str, value: object, *, max_length: int = 300) -> str | None:
    """The redaction marker alone, fenced, in place of a text a kind may not show; None where
    there is no text, as :func:`text` gives (#352)."""
    if not isinstance(value, str) or value == "":
        return None
    return fence(service, field, REDACTED, max_length=max_length, whole=MARKERS)


def bounded_text(
    service: str, field: str, make: Callable[[], str | None], max_length: int = 300
) -> str | None:
    """``make()``, a kind's fenced text, bounded by the same with only the held forms f2c9936
    held, from what the kind read to the text it gives, any cut included; where it shows more,
    the fence holds the marker alone (see :func:`mcparr.safety.redact.bounded`) (#134)."""
    masked: str | None = fence(service, field, REDACTED, max_length=max_length)
    return held_bounded(
        make, masked, shows=lambda shown, before: shows_other(unfenced(shown), unfenced(before))
    )


def unfenced(fenced: str | None) -> str:
    """The text inside a fence (see :func:`mcparr.safety.fence.fence`), whose markup is MCParr's
    own; "" for None."""
    if fenced is None:
        return ""
    return _FENCE_OPEN.sub("", fenced, count=1).removesuffix(FENCE_CLOSE)


def as_read(fenced: str | None) -> str:
    """A kind's fenced text as an assistant reads it: the masked text, escapes undone, the cut
    notice and a marker's number left out. Never raw text."""
    shown = (
        unfenced(fenced).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    ).removesuffix(TRUNCATION_MARKER)
    # A sentinel is what a numbered marker is written as until the call's last step (see
    # :mod:`mcparr.safety.markers`): read as the marker the call has without numbers.
    return SENTINEL.sub(
        lambda m: REDACTED if m.group(2) == "^" else f"[REDACTED-{m.group(1)}]", shown
    )


def searchable(fenced: str | None) -> str:
    """:func:`as_read` in one letter case, for a search by text the caller gives. A text that
    matches only what is hidden matches nothing."""
    return as_read(fenced).casefold()


# A fence's opening markup, as fence() writes it.
_FENCE_OPEN: Final = re.compile(r"<<untrusted:[a-z0-9_.]*>>")

# The most of a message() that is shown.
MESSAGE_LENGTH: Final = 500


def message(service: str, field: str, value: object) -> str | None:
    """Longer untrusted free text (an error, a health message): redacted and fenced."""
    return text(service, field, value, max_length=MESSAGE_LENGTH)


def plain_word(value: object, *, max_length: int = 40) -> str | None:
    """:func:`word` as the service wrote it, for the kind to compare. Never for a result: what a
    word means does not change where a held credential is the same word, and what is shown does."""
    if not isinstance(value, str) or not 0 < len(value) <= max_length:
        return None
    return value if all(c.isascii() and (c.isalnum() or c in "-_ ") for c in value) else None


def word(value: object, *, max_length: int = 40, identifier: bool = False) -> str | None:
    """An enumeration value a service reports (a status, a protocol): plain letters only. It is
    text from outside, so a held credential in it is masked as in any text, in any case; with
    ``identifier`` it is an id that a client passes back, and is kept as it is."""
    plain = plain_word(value, max_length=max_length)
    return plain if plain is None or identifier else mask_held(plain)


_ITEM_KEY: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")


def library_item_key(value: object) -> str | None:
    """A media server's id for an item (a Plex rating key, a Jellyfin or Emby item id) as another
    app wrote it: text of letters, digits, ``-`` and ``_``, or a whole number, given as the text
    an item tool takes. An id is not secret, and a client passes it back as it is."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53:
        return str(value)
    if isinstance(value, str) and _ITEM_KEY.fullmatch(value):
        return value
    return None


def whole(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def marked(value: object) -> bool | None:
    """A yes or no a service writes as a flag, a 0 or 1, or the text "0" or "1" (Plex's ``live``
    attribute, Tautulli's ``live``). Anything else, and a missing value, is None: "no" is only
    what the service said, never what its silence suggests."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value in ("0", "1"):
        return value == "1"
    return None


def when(value: object) -> str | None:
    """A time a service reports, as ISO 8601 in UTC, or None if it is not one."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        moved = parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        # OverflowError: a time near year 1 or 9999 whose offset moves it out of range.
        return None
    return moved.isoformat().replace("+00:00", "Z")


# --- a title's ids in other apps ------------------------------------------------------------------

# The forms an id has where an app writes it. They are checked, never trusted: an app's text that
# is not one of these is left out, so no free text comes out as an id. A TMDB or TVDB id is a whole
# number, an IMDB id is ``tt`` and digits, an Audible ASIN is ten capital letters and digits, and
# a MusicBrainz id is a lower-case UUID.
_NUMBER_ID: Final = re.compile(r"[1-9][0-9]{0,9}")
_IMDB_ID: Final = re.compile(r"tt[0-9]{1,10}")
_ASIN: Final = re.compile(r"[0-9A-Z]{10}")
_MBID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MAX_NUMBER_ID: Final = 2_000_000_000


def number_id(value: object) -> int | None:
    """A TMDB or TVDB id: a whole number from 1 to 2 000 000 000, as a number or as digits."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        found = int(value) if _NUMBER_ID.fullmatch(value) else None
    elif isinstance(value, int):
        found = value
    else:
        return None
    return found if found is not None and 1 <= found <= MAX_NUMBER_ID else None


def imdb_id(value: object) -> str | None:
    """An IMDB id: ``tt`` and one to ten digits."""
    return value if isinstance(value, str) and _IMDB_ID.fullmatch(value) else None


def musicbrainz_id(value: object) -> str | None:
    """A MusicBrainz id: a UUID in lower case, with its dashes."""
    return value if isinstance(value, str) and _MBID.fullmatch(value) else None


def asin(value: object) -> str | None:
    """An Audible ASIN: ten capital letters and digits."""
    return value if isinstance(value, str) and _ASIN.fullmatch(value) else None


TmdbId = Annotated[
    int | None,
    Field(
        description="The title's TMDB id, null where the app stores none (or none of that form). "
        "A movie and a show can have the same number"
    ),
]
TvdbId = Annotated[
    int | None,
    Field(
        description="The title's TVDB id, null where the app stores none (or none of that form). "
        "A movie and a show can have the same number"
    ),
]
ImdbId = Annotated[
    str | None,
    Field(
        description="The title's IMDB id (tt and digits), null where the app stores none "
        "(or none of that form)"
    ),
]


MusicBrainzId = Annotated[
    str | None,
    Field(
        description="The MusicBrainz id (a UUID) of an artist, null where the app stores none "
        "(or none of that form)"
    ),
]


class TitleIds(ToolItem):
    """The ids a title has in the databases the apps share, where the app stores them. Each is
    checked for its form (:func:`number_id`, :func:`imdb_id`) and is null where the app has none
    or has text that is not one."""

    tmdb_id: TmdbId = None
    tvdb_id: TvdbId = None
    imdb_id: ImdbId = None
    musicbrainz_id: MusicBrainzId = None


def title_ids(
    tmdb: object = None, tvdb: object = None, imdb: object = None, musicbrainz: object = None
) -> TitleIds:
    """The ids of a title as an app stores them, each one only if it has its form."""
    return TitleIds(
        tmdb_id=number_id(tmdb),
        tvdb_id=number_id(tvdb),
        imdb_id=imdb_id(imdb),
        musicbrainz_id=musicbrainz_id(musicbrainz),
    )


def ids_from_provider(provided: object) -> TitleIds:
    """The ids in a ``ProviderIds`` object (Jellyfin and Emby), whose names are in any case."""
    if not isinstance(provided, dict):
        return TitleIds()
    lowered = {k.lower(): v for k, v in provided.items() if isinstance(k, str)}
    return title_ids(lowered.get("tmdb"), lowered.get("tvdb"), lowered.get("imdb"))


def ids_from_guids(guids: object) -> TitleIds:
    """The ids in a Plex ``Guid`` list, each ``{"id": "tmdb://603"}``: for each scheme, the first
    that has its form."""
    tmdb: int | None = None
    tvdb: int | None = None
    imdb: str | None = None
    for guid in guids if isinstance(guids, list) else []:
        value = guid.get("id") if isinstance(guid, dict) else None
        scheme, _, rest = value.partition("://") if isinstance(value, str) else ("", "", "")
        if scheme == "tmdb":
            tmdb = tmdb or number_id(rest)
        elif scheme == "tvdb":
            tvdb = tvdb or number_id(rest)
        elif scheme == "imdb":
            imdb = imdb or imdb_id(rest)
    return TitleIds(tmdb_id=tmdb, tvdb_id=tvdb, imdb_id=imdb)
