"""The rules for requests that change an app, and the match of a request as finally sent.

A :class:`WriteRule` pins a POST, PUT, PATCH or DELETE: every key of its query and body is pinned
to a value or typed, and each must be present, since an app may read a missing key as "all". A
:class:`RoundTripRule` sends an object back as it was read, but for the keys it names. Neither is
a :class:`~mcparr.outbound.rules.RequestRule`, so no :class:`~mcparr.outbound.rules.RequestList`,
and so no client that reads, can hold one.

A rule that names something MCParr must never send (a key that moves files, a command that
searches the whole library) is refused when it is built. A value that means "every one"
(``all``, a ``*``, empty text) is refused when it is sent.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, cast
from urllib.parse import parse_qsl

import httpx

from mcparr.outbound.rules import (
    _ID,
    _NAME,
    _UUID,
    ArgValue,
    BodyKind,
    FreeInt,
    FreeStr,
    JsonPin,
    PinnedArray,
    RequestNotAllowed,
    Scalar,
    _freeze_pin,
    _json_value,
    _same,
    encode_segment,
)
from mcparr.safety.masker import ignorable

WRITE_METHODS: Final = frozenset({"POST", "PUT", "PATCH", "DELETE"})
DEFAULT_ID_CAP: Final = 25
MAX_ID_CAP: Final = 100
_MAX_ID: Final = 2**31 - 1
_TYPED_PLACEHOLDER: Final = re.compile(r"\{([a-z][a-z0-9_]*):(int|uuid|container)\}")
# A container's name, as Docker takes one. Docker reads 12 or 64 hex digits as an id instead.
_CONTAINER: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_CONTAINER_ID: Final = re.compile(r"[0-9A-Fa-f]{12}|[0-9A-Fa-f]{64}")
_SEGMENT: Final = re.compile(r"[A-Za-z0-9._~-]+")
_HASH: Final = re.compile(r"[0-9A-Fa-f]{40}(?:[0-9A-Fa-f]{24})?")

# Keys no write rule may name, compared without case: they move files, add on the way, or carry
# a path, an address or a command of the caller's. A key that starts with "search" is one too.
_NEVER_KEYS: Final = frozenset(
    {
        "addoptions",
        "command",
        "downloadpath",
        "location",
        "path",
        "rootfolderpath",
        "savepath",
        "url",
        "urls",
    }
)
# Keys that say whether files or data go, compared without case: a rule may only pin them off.
_PINNED_OFF_KEYS: Final = frozenset(
    {"deletefiles", "movefiles", "del_files", "delete-local-data", "delete_local_data"}
)
# Commands that search the whole library with no ids, or rename files.
_NEVER_COMMANDS: Final = frozenset(
    {
        "cutoffunmetalbumsearch",
        "cutoffunmetepisodesearch",
        "cutoffunmetmoviessearch",
        "missingalbumsearch",
        "missingepisodesearch",
        "missingmoviessearch",
        "renameartist",
        "renamefiles",
        "renamemovie",
        "renameseries",
    }
)
# The key of the id list each refresh command takes. Under another key the app reads no ids, and
# refreshes everything.
_REFRESH_KEYS: Final = {
    "refreshartist": "artistIds",
    "refreshmovie": "movieIds",
    "refreshseries": "seriesIds",
}
# Path parts of a route that searches or grabs from an indexer, tests a connection, or acts on
# many items at once.
_NEVER_SEGMENTS: Final = frozenset({"bulk", "indexer", "release", "test", "testall"})


def _means_every(value: str) -> bool:
    """Whether ``value`` is empty, stands for every item, or names a command that is never sent."""
    folded = value.strip().casefold()
    return folded in {"", "all"} or "*" in folded or folded in _NEVER_COMMANDS


def never_sent(value: str) -> bool:
    """Whether a write rule never sends ``value``, for an action to refuse it before a preview."""
    return _means_every(value)


def _value_allowed(key: str, value: object) -> bool:
    """Whether ``value``, which MCParr is about to set at ``key``, may be sent."""
    if key.casefold() in {"hash", "hashes"}:
        return type(value) is str and _HASH.fullmatch(value) is not None
    if key.casefold() == "applytags":
        # "replace" takes every other tag off.
        return value in ("add", "remove")
    return not (isinstance(value, str) and _means_every(value))


@dataclass(frozen=True)
class Flag:
    """A free place that takes ``true`` or ``false``."""

    def accepts(self, value: object) -> bool:
        return type(value) is bool

    def accepts_text(self, text: str) -> bool:
        return text in {"true", "false"}


@dataclass(frozen=True)
class WholeNumber:
    """A free place that takes one whole number from ``minimum`` to ``maximum``."""

    minimum: int
    maximum: int = _MAX_ID

    def __post_init__(self) -> None:
        if type(self.minimum) is not int or type(self.maximum) is not int:
            raise ValueError("a number's bounds are whole numbers")
        if not 0 <= self.minimum <= self.maximum:
            raise ValueError("a number's bounds are 0 or more, the lower one first")

    def accepts(self, value: object) -> bool:
        return type(value) is int and self.minimum <= value <= self.maximum

    def accepts_text(self, text: str) -> bool:
        return (text == "0" or _ID.fullmatch(text) is not None) and self.accepts(int(text))


@dataclass(frozen=True)
class Text:
    """A free place that takes one string ``pattern`` matches as a whole."""

    pattern: str
    max_length: int = 128

    def __post_init__(self) -> None:
        if type(self.max_length) is not int or not 1 <= self.max_length <= 4096:
            raise ValueError("a text's max_length is 1 to 4096")
        try:
            re.compile(self.pattern)
        except re.error:
            raise ValueError("a text's pattern is not a regular expression") from None

    def accepts(self, value: object) -> bool:
        return (
            type(value) is str
            and len(value) <= self.max_length
            and re.fullmatch(self.pattern, value) is not None
        )

    def accepts_text(self, text: str) -> bool:
        return self.accepts(text)


@dataclass(frozen=True)
class Numbers:
    """A free place in a JSON body that takes a list of 1 to ``cap`` positive whole numbers,
    each once. It is a second list beside the ids of a rule."""

    cap: int = DEFAULT_ID_CAP

    def __post_init__(self) -> None:
        if type(self.cap) is not int or not 1 <= self.cap <= MAX_ID_CAP:
            raise ValueError(f"a number list's cap is 1 to {MAX_ID_CAP}")

    def accepts(self, value: object) -> bool:
        return _number_list(value, self.cap)

    def accepts_text(self, text: str) -> bool:
        return False


@dataclass(frozen=True)
class Names:
    """A free place in a form that takes a list of 1 to ``cap`` names, sent as one value with
    commas between them. ``pattern`` matches each as a whole. No name holds a comma or a
    character that does not show, is empty, has space around it, stands for every item or is
    there twice, whatever the case."""

    pattern: str
    cap: int = DEFAULT_ID_CAP
    max_length: int = 128

    def __post_init__(self) -> None:
        Text(self.pattern, self.max_length)  # the same bounds, and a pattern that compiles
        if type(self.cap) is not int or not 1 <= self.cap <= MAX_ID_CAP:
            raise ValueError(f"a name list's cap is 1 to {MAX_ID_CAP}")

    def accepts(self, value: object) -> bool:
        if not isinstance(value, list | tuple) or not 1 <= len(value) <= self.cap:
            return False
        one = Text(self.pattern, self.max_length)
        return all(
            one.accepts(name)
            and "," not in name
            and name == name.strip()
            and name.isprintable()
            and not any(map(ignorable, name))
            and not _means_every(name)
            for name in value
        ) and len({name.casefold() for name in value}) == len(value)

    def accepts_text(self, text: str) -> bool:
        return self.accepts(text.split(","))


type Place = Flag | WholeNumber | Text | Numbers | Names


def _number_list(value: object, cap: int) -> bool:
    """Whether ``value`` is a list of 1 to ``cap`` positive whole numbers, each once."""
    return (
        isinstance(value, list)
        and 1 <= len(value) <= cap
        and all(type(item) is int and 1 <= item <= _MAX_ID for item in value)
        and len(set(value)) == len(value)
    )


@dataclass(frozen=True)
class IdList:
    """The list of ids at the body key ``key``: 1 to ``cap`` positive whole numbers, each once."""

    key: str
    cap: int = DEFAULT_ID_CAP

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.key):
            raise ValueError(f"bad id list key {self.key!r}")
        if type(self.cap) is not int or not 1 <= self.cap <= MAX_ID_CAP:
            raise ValueError(f"an id list's cap is 1 to {MAX_ID_CAP}")

    def accepts(self, value: object) -> bool:
        return _number_list(value, self.cap)


def _refuse(rule: str, why: str) -> ValueError:
    return ValueError(f"{rule}: {why}")


def _folded(segments: Sequence[str]) -> tuple[str, ...]:
    """A route as it is compared with the routes MCParr refuses: an app may not tell letter case
    apart. Every such comparison is made on this."""
    return tuple(segment.casefold() for segment in segments)


def _check_route(rule: str, path: str) -> tuple[str, ...]:
    """The segments of ``path``: literal, or a placeholder that takes only an id."""
    if not path.startswith("/"):
        raise _refuse(rule, "path must start with '/'")
    segments = tuple(path.split("/")[1:])
    placeholders: list[str] = []
    for segment in segments:
        if found := _TYPED_PLACEHOLDER.fullmatch(segment):
            placeholders.append(found.group(1))
            continue
        if segment in {".", ".."} or not _SEGMENT.fullmatch(segment):
            raise _refuse(rule, f"bad path segment {segment!r} (a placeholder is typed)")
    if len(placeholders) != len(set(placeholders)):
        raise _refuse(rule, "a placeholder stands twice")
    folded = _folded(segments)
    if never := _NEVER_SEGMENTS.intersection(folded):
        raise _refuse(rule, f"the route {min(never)!r} is never written to")
    if "history" in folded and "failed" in folded:
        raise _refuse(rule, "a download is never marked as failed")
    return segments


def _check_key(rule: str, key: str) -> None:
    folded = key.casefold()
    if folded in _NEVER_KEYS or folded.startswith("search"):
        raise _refuse(rule, f"the key {key!r} is never sent")


def _check_pinned(rule: str, key: str, value: object) -> None:
    """A value a rule pins at ``key``."""
    if key.casefold() in _PINNED_OFF_KEYS and not (value is False or value == "false"):
        raise _refuse(rule, f"{key!r} is only ever pinned to false")
    if not _value_allowed(key, value):
        raise _refuse(rule, f"the value pinned at {key!r} is never sent")


def _check_free(rule: str, key: str, place: object, body: BodyKind | None) -> None:
    """A free place of the query (``body`` None) or of a body of that kind."""
    if not isinstance(place, Flag | WholeNumber | Text | Numbers | Names):
        raise _refuse(rule, f"the free key {key!r} needs a type")
    if isinstance(place, Numbers) and body is not BodyKind.JSON:
        raise _refuse(rule, f"the list of numbers at {key!r} goes in a JSON body")
    if isinstance(place, Names) and body is not BodyKind.FORM:
        raise _refuse(rule, f"the list of names at {key!r} goes in a form")
    if key.casefold() in _PINNED_OFF_KEYS:
        raise _refuse(rule, f"{key!r} is only ever pinned to false")


def _check_names(rule: str, names: Sequence[str]) -> None:
    """``names`` are all the keys of one place (the query, or the body)."""
    for name in names:
        if not _NAME.fullmatch(name) or "." in name:
            raise _refuse(rule, f"bad key {name!r}")
        _check_key(rule, name)
    if len(names) != len({name.casefold() for name in names}):
        raise _refuse(rule, "two keys are one key (an app may not tell them apart)")


def _walk_pin(rule: str, key: str, pin: JsonPin) -> None:
    if isinstance(pin, Mapping):
        _check_names(rule, list(pin))
        for name, item in pin.items():
            _walk_pin(rule, name, item)
    elif isinstance(pin, tuple):
        if not pin:
            raise _refuse(rule, f"an empty list at {key!r} may mean every item")
        for item in pin:
            _walk_pin(rule, key, item)
    elif isinstance(pin, FreeInt | FreeStr):
        if key.casefold() in _PINNED_OFF_KEYS:
            raise _refuse(rule, f"{key!r} is only ever pinned to false")
    else:
        _check_pinned(rule, key, pin)


def _free_values_allowed(key: str, value: object, pin: JsonPin) -> bool:
    """Whether each free place of ``pin`` holds, in ``value``, something that may be sent.
    ``value`` already has the shape of ``pin``."""
    if isinstance(pin, FreeInt | FreeStr):
        return _value_allowed(key, value)
    if isinstance(pin, Mapping) and isinstance(value, dict):
        return all(_free_values_allowed(k, value[k], item) for k, item in pin.items())
    if isinstance(pin, tuple) and isinstance(value, list):
        return all(_free_values_allowed(key, v, item) for v, item in zip(value, pin, strict=True))
    # A pinned scalar: the shape match has compared it already.
    return not isinstance(pin, Mapping | tuple)


@dataclass(frozen=True, kw_only=True)
class WriteRule:
    """One request that changes an app, every part of it pinned or typed.

    ``fixed_query``, ``fixed_body`` and ``fixed_arrays`` pin values. ``free_query`` and
    ``free_body`` give each free key its type. ``ids`` is the one list of ids. ``json_body`` pins
    a whole body (a JSON-RPC API) with its :class:`~mcparr.outbound.rules.FreeInt` and
    :class:`~mcparr.outbound.rules.FreeStr` places. Every key a rule names is required.
    """

    name: str
    method: str
    path: str
    fixed_query: Mapping[str, str] = field(default_factory=dict)
    free_query: Mapping[str, Place] = field(default_factory=dict)
    body: BodyKind = BodyKind.NONE
    fixed_body: Mapping[str, Scalar] = field(default_factory=dict)
    free_body: Mapping[str, Place] = field(default_factory=dict)
    fixed_arrays: Mapping[str, PinnedArray] = field(default_factory=dict)
    ids: IdList | None = None
    json_body: Mapping[str, JsonPin] | None = None
    segments: tuple[str, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.method not in WRITE_METHODS:
            raise _refuse(self.name, "method must be POST, PUT, PATCH or DELETE")
        object.__setattr__(self, "segments", _check_route(self.name, self.path))
        self._check_query()
        self._check_body()
        if self.method == "DELETE":
            self._check_delete()
        if _folded(self.segments)[-1] == "command":
            self._check_command()
        object.__setattr__(self, "fixed_query", MappingProxyType(dict(self.fixed_query)))
        object.__setattr__(self, "free_query", MappingProxyType(dict(self.free_query)))
        object.__setattr__(self, "fixed_body", MappingProxyType(dict(self.fixed_body)))
        object.__setattr__(self, "free_body", MappingProxyType(dict(self.free_body)))
        object.__setattr__(
            self,
            "fixed_arrays",
            MappingProxyType(
                {
                    key: tuple(MappingProxyType(dict(item)) for item in items)
                    for key, items in self.fixed_arrays.items()
                }
            ),
        )

    def _check_query(self) -> None:
        _check_names(self.name, [*self.fixed_query, *self.free_query])
        for key, value in self.fixed_query.items():
            if type(value) is not str:
                raise _refuse(self.name, f"the query value of {key!r} is a string")
            _check_pinned(self.name, key, value)
        for key, place in self.free_query.items():
            _check_free(self.name, key, place, None)

    def _check_body(self) -> None:
        keys = [*self.fixed_body, *self.free_body, *self.fixed_arrays]
        if self.ids is not None:
            keys.append(self.ids.key)
        if self.body is BodyKind.NONE and (keys or self.json_body is not None):
            raise _refuse(self.name, "body keys given for a request with no body")
        if self.json_body is not None:
            self._check_json_body(keys)
            return
        if self.body is not BodyKind.NONE and not keys:
            raise _refuse(self.name, "a body that names no key")
        if self.body is BodyKind.FORM and (self.fixed_arrays or self.ids is not None):
            raise _refuse(self.name, "a list needs a JSON body")
        _check_names(self.name, keys)
        for key, value in self.fixed_body.items():
            if not (isinstance(value, str | int | float | bool) or value is None):
                raise _refuse(self.name, f"the value pinned at {key!r} is not a scalar")
            if self.body is BodyKind.FORM and type(value) is not str:
                raise _refuse(self.name, f"the form value of {key!r} is a string")
            _check_pinned(self.name, key, value)
        for key, place in self.free_body.items():
            _check_free(self.name, key, place, self.body)
        for key, items in self.fixed_arrays.items():
            if key.casefold() in _PINNED_OFF_KEYS or not items or any(not item for item in items):
                raise _refuse(self.name, f"{key!r} must pin a list of objects")
            for item in items:
                _check_names(self.name, list(item))
                for name, value in item.items():
                    _check_pinned(self.name, name, value)

    def _check_json_body(self, other_keys: list[str]) -> None:
        if (
            self.body is not BodyKind.JSON
            or other_keys
            or not isinstance(self.json_body, Mapping)
            or not self.json_body
        ):
            raise _refuse(
                self.name, "a pinned JSON body is a non-empty object with no other body key"
            )
        names: list[str] = []
        frozen = _freeze_pin(self.name, self.json_body, names)
        _walk_pin(self.name, "", frozen)
        object.__setattr__(self, "json_body", frozen)

    def _check_delete(self) -> None:
        if self.body is not BodyKind.NONE:
            raise _refuse(self.name, "a DELETE has no body")
        if not any(
            (found := _TYPED_PLACEHOLDER.fullmatch(segment)) and found.group(2) != "container"
            for segment in self.segments
        ):
            raise _refuse(self.name, "a DELETE names one item by its id")
        if "queue" in _folded(self.segments):
            # The arr apps' defaults remove the download with its data, and search again.
            wanted = {"removeFromClient": "false", "skipRedownload": "true"}
            if any(self.fixed_query.get(k) != v for k, v in wanted.items()):
                raise _refuse(
                    self.name, "a queue item is removed with removeFromClient=false and no search"
                )

    def _check_command(self) -> None:
        """An arr command: its name is pinned, and it names what it acts on, since a refresh or a
        search with no ids takes the whole library."""
        name = self.fixed_body.get("name")
        if self.body is not BodyKind.JSON or type(name) is not str:
            raise _refuse(self.name, "a command pins its name")
        one = any(
            key.endswith("Id") and isinstance(place, WholeNumber) and place.minimum >= 1
            for key, place in self.free_body.items()
        )
        refresh = name.casefold().startswith("refresh")
        if self.ids is None and (refresh or not one):
            raise _refuse(self.name, "a command names what it acts on by ids")
        if refresh and (self.ids is None or _REFRESH_KEYS.get(name.casefold()) != self.ids.key):
            raise _refuse(self.name, "a refresh takes its ids under the app's own key")

    def placeholders(self) -> tuple[str, ...]:
        return tuple(
            found.group(1) for s in self.segments if (found := _TYPED_PLACEHOLDER.fullmatch(s))
        )


@dataclass(frozen=True, kw_only=True)
class RoundTripRule:
    """A PUT or PATCH of one whole object: the body is the object as it was read, equal in every
    key and JSON type, but for the keys in ``changes``. The route ends in the object's ``id``,
    which must be the body's: an app may take the body's."""

    name: str
    method: str
    path: str
    changes: frozenset[str]
    fixed_query: Mapping[str, str] = field(default_factory=dict)
    segments: tuple[str, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.method not in {"PUT", "PATCH"}:
            raise _refuse(self.name, "a round trip is a PUT or a PATCH")
        segments = _check_route(self.name, self.path)
        object.__setattr__(self, "segments", segments)
        if self.placeholders() != ("id",) or segments[-1] != "{id:int}":
            raise _refuse(self.name, "a round trip's route ends in {id:int}")
        if not self.changes:
            raise _refuse(self.name, "a round trip names the keys it changes")
        _check_names(self.name, sorted(self.changes))
        for key in self.changes:
            if key.casefold() == "id" or key.casefold() in _PINNED_OFF_KEYS:
                raise _refuse(self.name, f"{key!r} is never changed")
        _check_names(self.name, list(self.fixed_query))
        for key, value in self.fixed_query.items():
            if type(value) is not str:
                raise _refuse(self.name, f"the query value of {key!r} is a string")
            _check_pinned(self.name, key, value)
        object.__setattr__(self, "changes", frozenset(self.changes))
        object.__setattr__(self, "fixed_query", MappingProxyType(dict(self.fixed_query)))

    def placeholders(self) -> tuple[str, ...]:
        return tuple(
            found.group(1) for s in self.segments if (found := _TYPED_PLACEHOLDER.fullmatch(s))
        )


type AnyWriteRule = WriteRule | RoundTripRule


@dataclass(frozen=True)
class WriteList:
    """The write rules of one action, for one service kind."""

    kind: str
    rules: tuple[AnyWriteRule, ...]

    def __post_init__(self) -> None:
        for rule in self.rules:
            if not isinstance(rule, WriteRule | RoundTripRule):
                raise ValueError(f"{self.kind}: a write list holds write rules only")
            # Lidarr queues a move of the artist's files on every PUT of the whole artist.
            route = _folded(rule.segments)
            if (
                self.kind == "lidarr"
                and rule.method == "PUT"
                and (
                    route[-1] == "artist"
                    or (route[-2:-1] == ("artist",) and _TYPED_PLACEHOLDER.fullmatch(route[-1]))
                )
            ):
                raise ValueError(f"{self.kind}: {rule.name} would move the artist's files")
        names = [rule.name for rule in self.rules]
        if len(names) != len(set(names)):
            raise ValueError(f"{self.kind}: duplicate rule names")

    def rule(self, name: str) -> AnyWriteRule:
        for rule in self.rules:
            if rule.name == name:
                return rule
        raise RequestNotAllowed(f"{self.kind}: no write rule named {name!r}")

    def check(
        self, name: str, request: httpx.Request, base_path: str = "", read: bytes | None = None
    ) -> None:
        """Raise :class:`RequestNotAllowed` unless ``request``, as it is about to be sent,
        matches the rule ``name``. ``read`` is the app's answer a round trip sends back."""
        rule = self.rule(name)
        try:
            allowed = _matches(rule, request, base_path, read)
        except RecursionError:
            allowed = False
        if not allowed:
            raise RequestNotAllowed(f"{self.kind}: the request is off the write rule {name}")


def _is_route_value(shape: str, text: str) -> bool:
    """Whether ``text`` fills a placeholder of ``shape``."""
    if shape == "container":
        return (
            _CONTAINER.fullmatch(text) is not None
            and _CONTAINER_ID.fullmatch(text) is None
            and not _means_every(text)
        )
    return (_ID if shape == "int" else _UUID).fullmatch(text) is not None


def _route_ids(rule: AnyWriteRule, request: httpx.Request, base_path: str) -> dict[str, str] | None:
    """The ids the request's path holds, by placeholder; None if the path is not the rule's."""
    try:
        raw = request.url.raw_path.split(b"?")[0].decode("ascii")
    except UnicodeDecodeError:
        return None
    base = base_path.rstrip("/")
    if not raw.startswith(base + "/"):
        return None
    segments = raw[len(base) :].split("/")[1:]
    if len(segments) != len(rule.segments):
        return None
    ids: dict[str, str] = {}
    for template, actual in zip(rule.segments, segments, strict=True):
        if found := _TYPED_PLACEHOLDER.fullmatch(template):
            if not _is_route_value(found.group(2), actual):
                return None
            ids[found.group(1)] = actual
        elif actual != template:
            return None
    return ids


def _pairs(text: str) -> dict[str, str] | None:
    """A query or a form as a mapping; None if it is malformed or names a key twice."""
    try:
        pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=bool(text))
    except ValueError:
        return None
    names = [name for name, _ in pairs]
    return dict(pairs) if len(names) == len(set(names)) else None


def _texts_match(
    found: Mapping[str, str], fixed: Mapping[str, Scalar], free: Mapping[str, Place]
) -> bool:
    if set(found) != set(fixed) | set(free):
        return False
    return all(found[key] == value for key, value in fixed.items()) and all(
        place.accepts_text(found[key]) and _value_allowed(key, found[key])
        for key, place in free.items()
    )


def _content_type(request: httpx.Request) -> str:
    return str(request.headers.get("content-type", "")).split(";")[0].strip().lower()


def _object(content: bytes) -> dict[str, object] | None:
    found = _json_value(content)
    if found is None or not isinstance(found[0], dict):
        return None
    return found[0]


def _body_matches(rule: WriteRule, request: httpx.Request) -> bool:
    if rule.body is BodyKind.NONE:
        return not request.content
    if rule.body is BodyKind.FORM:
        if _content_type(request) != "application/x-www-form-urlencoded":
            return False
        try:
            form = _pairs(request.content.decode("utf-8"))
        except UnicodeDecodeError:
            return False
        return form is not None and _texts_match(form, rule.fixed_body, rule.free_body)
    body = _object(request.content) if _content_type(request) == "application/json" else None
    if body is None:
        return False
    if rule.json_body is not None:
        return _same(body, rule.json_body) and _free_values_allowed("", body, rule.json_body)
    keys = set(rule.fixed_body) | set(rule.free_body) | set(rule.fixed_arrays)
    if rule.ids is not None:
        keys.add(rule.ids.key)
        if not rule.ids.accepts(body.get(rule.ids.key)):
            return False
    return (
        set(body) == keys
        and all(_same(body[key], value) for key, value in rule.fixed_body.items())
        and all(_same(body[key], items) for key, items in rule.fixed_arrays.items())
        and all(
            place.accepts(body[key]) and _value_allowed(key, body[key])
            for key, place in rule.free_body.items()
        )
    )


def _round_trip_matches(
    changes: Collection[str], request: httpx.Request, route_id: str, read: bytes | None
) -> bool:
    if read is None or _content_type(request) != "application/json":
        return False
    sent, before = _object(request.content), _object(read)
    if sent is None or before is None or set(sent) != set(before):
        return False
    # The object that was read is the one the route names, and ``id`` is never a changed key.
    identity = before.get("id")
    if type(identity) is not int or str(identity) != route_id:
        return False
    for key, value in before.items():
        new = sent[key]
        if key not in changes:
            if not _same(new, value):
                return False
            continue
        # A changed value is a scalar of the type the app gave.
        if type(new) is not type(value) or not isinstance(new, str | int | float):
            return False
        if not _value_allowed(key, new):
            return False
    return set(changes) <= set(before)


def _matches(
    rule: AnyWriteRule, request: httpx.Request, base_path: str, read: bytes | None
) -> bool:
    if request.method != rule.method or request.url.fragment or request.url.userinfo:
        return False
    ids = _route_ids(rule, request, base_path)
    try:
        query = _pairs(request.url.query.decode("ascii"))
    except UnicodeDecodeError:
        return False
    if ids is None or query is None:
        return False
    if isinstance(rule, RoundTripRule):
        return _texts_match(query, rule.fixed_query, {}) and _round_trip_matches(
            rule.changes, request, ids["id"], read
        )
    return _texts_match(query, rule.fixed_query, rule.free_query) and _body_matches(rule, request)


def build_write_request(
    write_list: WriteList,
    rule_name: str,
    base_url: str,
    *,
    path: Mapping[str, ArgValue] | None = None,
    query: Mapping[str, Scalar] | None = None,
    body: Mapping[str, object] | None = None,
    read: bytes | None = None,
) -> httpx.Request:
    """The request of ``rule_name``. The caller gives the free values only; for a round trip, the
    whole object to send. Raises :class:`RequestNotAllowed` if the result is off its rule."""
    rule = write_list.rule(rule_name)
    path_args = dict(path or {})
    if set(path_args) != set(rule.placeholders()):
        raise RequestNotAllowed(f"{write_list.kind}: {rule_name} needs {rule.placeholders()}")
    segments: list[str] = []
    for template in rule.segments:
        found = _TYPED_PLACEHOLDER.fullmatch(template)
        if found is None:
            segments.append(template)
            continue
        value = path_args[found.group(1)]
        wanted = int if found.group(2) == "int" else str
        if type(value) is not wanted:
            raise RequestNotAllowed(f"{write_list.kind}: {rule_name} takes an id in its path")
        segments.append(encode_segment(value))

    query_args = dict(query or {})
    free_query = rule.free_query if isinstance(rule, WriteRule) else {}
    if set(query_args) - set(free_query) or not all(
        free_query[name].accepts(value) for name, value in query_args.items()
    ):
        raise RequestNotAllowed(f"{write_list.kind}: {rule_name} does not take that query")
    params: dict[str, str] = dict(rule.fixed_query)
    for name, scalar in query_args.items():
        params[name] = str(scalar).lower() if isinstance(scalar, bool) else str(scalar)

    given = dict(body or {})
    content: bytes | None = None
    headers: dict[str, str] = {}
    if isinstance(rule, RoundTripRule):
        content, headers = _json_content(write_list.kind, rule_name, given)
    else:
        if set(given) & (set(rule.fixed_body) | set(rule.fixed_arrays)):
            raise RequestNotAllowed(f"{write_list.kind}: {rule_name} pins a key that was given")
        if rule.body is BodyKind.NONE:
            if given:
                raise RequestNotAllowed(f"{write_list.kind}: {rule_name} takes no body")
        elif rule.json_body is not None:
            content, headers = _json_content(
                write_list.kind,
                rule_name,
                _filled(write_list.kind, rule.name, rule.json_body, given),
            )
        elif rule.body is BodyKind.JSON:
            arrays = {k: [dict(i) for i in items] for k, items in rule.fixed_arrays.items()}
            content, headers = _json_content(
                write_list.kind, rule_name, {**rule.fixed_body, **arrays, **given}
            )
        else:
            if not all(
                key in rule.free_body and rule.free_body[key].accepts(value)
                for key, value in given.items()
            ):
                raise RequestNotAllowed(f"{write_list.kind}: {rule_name} does not take that body")
            form: dict[str, str] = {}
            for key, item in {**rule.fixed_body, **given}.items():
                if isinstance(rule.free_body.get(key), Names):
                    form[key] = ",".join(cast("Sequence[str]", item))
                else:
                    form[key] = str(item).lower() if isinstance(item, bool) else str(item)
            content = str(httpx.QueryParams(form)).encode()
            headers = {"content-type": "application/x-www-form-urlencoded"}

    url = httpx.URL(base_url.rstrip("/") + "/" + "/".join(segments)).copy_with(
        params=params or None
    )
    request = httpx.Request(rule.method, url, content=content, headers=headers)
    base_path = httpx.URL(base_url).raw_path.decode("ascii").split("?")[0]
    write_list.check(rule_name, request, base_path, read)
    return request


def _json_content(kind: str, rule: str, value: object) -> tuple[bytes, dict[str, str]]:
    try:
        content = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise RequestNotAllowed(f"{kind}: {rule} takes JSON values") from None
    return content, {"content-type": "application/json"}


def _filled(
    kind: str, rule: str, pinned: Mapping[str, JsonPin], given: Mapping[str, object]
) -> object:
    """The pinned body with each free place filled from ``given``, by the place's name."""
    used: set[str] = set()

    def fill(pin: JsonPin) -> object:
        if isinstance(pin, FreeInt | FreeStr):
            if pin.name not in given:
                raise RequestNotAllowed(f"{kind}: {rule} needs {pin.name}")
            used.add(pin.name)
            return given[pin.name]
        if isinstance(pin, Mapping):
            return {key: fill(item) for key, item in pin.items()}
        if isinstance(pin, tuple):
            return [fill(item) for item in pin]
        return pin

    value = fill(pinned)
    if set(given) != used:
        raise RequestNotAllowed(f"{kind}: {rule} does not take those values")
    return value
