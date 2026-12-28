"""The request list of PRD rule R1, and argument encoding of rule R3.

Each service kind has a :class:`RequestList`: the only requests MCParr may send to it. A
:class:`RequestRule` pins a request by its HTTP method and an exact path template, and, for an API
that carries the operation in a parameter or the body, by that value too (Tautulli's ``cmd``,
Tdarr's ``data.collection`` and ``data.mode``). There is no prefix matching. A JSON body holds only
scalars, the empty arrays its rule names, and the arrays its rule pins to an exact value. A rule for
a JSON-RPC API pins the whole body (:attr:`RequestRule.json_body`): every key, array and value
exactly, with only the named :class:`FreeInt` and :class:`FreeStr` places free.

:meth:`RequestList.match` checks a request as finally sent: its method, its raw path split into
segments, its query string and its body. :func:`build_request` encodes every argument as a single
path segment, a single query value, or a single JSON or form scalar at a fixed key, then checks the
result against its own rule before returning it.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from urllib.parse import parse_qsl, quote, unquote

import httpx

type Scalar = str | int | float | bool | None
type ArgValue = str | int
type PinnedArray = tuple[Mapping[str, Scalar], ...]

_PLACEHOLDER: Final = re.compile(r"\{([a-z][a-z0-9_]*)(:int|:uuid)?\}")
_ID: Final = re.compile(r"[1-9][0-9]{0,9}")
_UUID: Final = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
_LITERAL_SEGMENT: Final = re.compile(r"[A-Za-z0-9._~-]+")
_DOTTED: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_NAME_IN_ITEM: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SLOT_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
_EMPTY: Mapping[str, Scalar] = MappingProxyType({})
_NO_ARRAYS: Mapping[str, PinnedArray] = MappingProxyType({})
_MAX_JSON_INT: Final = 2**53  # the largest whole number every JSON reader keeps exactly
_MAX_PIN_DEPTH: Final = 16
_MAX_SLOT_CHARS: Final = 4096


class RequestNotAllowed(Exception):
    """A request that is not on its service's request list. The message never holds the URL."""


@dataclass(frozen=True)
class FreeInt:
    """A place in a pinned JSON body that takes one whole number from ``minimum`` to ``maximum``.
    ``true``, ``1.0`` and a string are not whole numbers here. The caller gives it as the body
    argument ``name``."""

    name: str
    minimum: int
    maximum: int

    def __post_init__(self) -> None:
        if not _SLOT_NAME.fullmatch(self.name):
            raise ValueError(f"bad free place name {self.name!r}")
        for bound in (self.minimum, self.maximum):
            if type(bound) is not int or abs(bound) > _MAX_JSON_INT:
                raise ValueError(f"{self.name}: bounds are whole numbers within 2**53")
        if self.minimum > self.maximum:
            raise ValueError(f"{self.name}: minimum is above maximum")


@dataclass(frozen=True)
class FreeStr:
    """A place in a pinned JSON body that takes one string of at most ``max_length`` characters
    that ``pattern`` matches as a whole (``re.fullmatch``). The caller gives it as the body
    argument ``name``."""

    name: str
    pattern: str
    max_length: int = 256
    _compiled: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _SLOT_NAME.fullmatch(self.name):
            raise ValueError(f"bad free place name {self.name!r}")
        if type(self.max_length) is not int or not 1 <= self.max_length <= _MAX_SLOT_CHARS:
            raise ValueError(f"{self.name}: max_length is 1 to {_MAX_SLOT_CHARS}")
        try:
            compiled = re.compile(self.pattern)
        except re.error:
            raise ValueError(f"{self.name}: the pattern is not a regular expression") from None
        object.__setattr__(self, "_compiled", compiled)

    def accepts(self, value: str) -> bool:
        return len(value) <= self.max_length and self._compiled.fullmatch(value) is not None


type FreePlace = FreeInt | FreeStr
type JsonPin = Scalar | FreePlace | Mapping[str, JsonPin] | Sequence[JsonPin]


def _freeze_pin(rule: str, value: object, names: list[str], depth: int = 0) -> JsonPin:
    """``value`` as a read-only pin: objects as mappings, arrays as tuples. ``names`` collects
    the names of its free places, each of which may stand once."""
    if depth > _MAX_PIN_DEPTH:
        raise ValueError(f"{rule}: the pinned body is nested too deeply")
    if isinstance(value, FreeInt | FreeStr):
        if value.name in names:
            raise ValueError(f"{rule}: free place {value.name!r} stands twice")
        names.append(value.name)
        return value
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError(f"{rule}: a pinned object has a key that is not a string")
        return MappingProxyType(
            {k: _freeze_pin(rule, v, names, depth + 1) for k, v in value.items()}
        )
    if isinstance(value, tuple | list):
        return tuple(_freeze_pin(rule, v, names, depth + 1) for v in value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{rule}: a pinned number is not finite")
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    raise ValueError(f"{rule}: a pinned value is not JSON")


def _thaw_pin(pin: JsonPin, args: Mapping[str, Scalar]) -> object:
    """The JSON value of ``pin``, each free place filled from ``args``."""
    if isinstance(pin, FreeInt | FreeStr):
        return args[pin.name]
    if isinstance(pin, Mapping):
        return {key: _thaw_pin(item, args) for key, item in pin.items()}
    if isinstance(pin, tuple):
        return [_thaw_pin(item, args) for item in pin]
    return pin


def render_pin(pin: JsonPin) -> object:
    """A pin as plain JSON for the Tools page: a free place shows what it takes."""
    if isinstance(pin, FreeInt):
        return {"free": pin.name, "type": "integer", "minimum": pin.minimum, "maximum": pin.maximum}
    if isinstance(pin, FreeStr):
        return {
            "free": pin.name,
            "type": "string",
            "pattern": pin.pattern,
            "max_length": pin.max_length,
        }
    if isinstance(pin, Mapping):
        return {key: render_pin(item) for key, item in pin.items()}
    if isinstance(pin, tuple):
        return [render_pin(item) for item in pin]
    return pin


def _pin_names(pin: JsonPin) -> frozenset[str]:
    names: list[str] = []
    _freeze_pin("pin", pin, names)
    return frozenset(names)


class BodyKind(StrEnum):
    NONE = "none"
    JSON = "json"
    FORM = "form"


@dataclass(frozen=True)
class RequestRule:
    """One request MCParr may send.

    ``path`` is a template relative to the instance's base URL, such as ``/api/v3/series/{id:int}``;
    a ``{name}`` placeholder stands for exactly one path segment, and ``{name:int}`` for a positive
    whole number only, so that a word such as ``lookup`` (a route that searches a metadata provider)
    cannot take its place; ``{name:uuid}`` takes a UUID in its 8-4-4-4-12 form only.
    ``fixed_query`` and ``fixed_body`` pin parameters to exact values; ``free_query`` and
    ``free_body`` name the parameters MCParr may set to any single scalar. A body key is a dotted
    path into a JSON object (``data.mode``) or a form field name. ``empty_arrays`` names JSON keys
    that must hold an empty array (Tdarr's status tables take ``filters: []``). ``fixed_arrays``
    pins a JSON key to one exact array of flat objects (Tdarr's
    ``sorts: [{"id": "lastHealthCheckDate", "desc": true}]``), compared with each value's JSON
    type, so ``1`` is not ``true``. No other array is allowed.

    ``json_body`` pins a whole JSON body instead (a JSON-RPC API, where one path carries every
    method): its object, keys, arrays of any nesting and scalars must be equal to the request's,
    each scalar of the same JSON type (``1`` is not ``true`` nor ``1.0``), and nothing else is
    allowed: no other key, no longer or shorter array, no duplicate key. Only the places named
    :class:`FreeInt` and :class:`FreeStr` vary, each by its own type, range or pattern, and a
    caller gives them as the body arguments of that name. It cannot be combined with the keys
    above. Rules that share one path are told apart by the body alone.

    ``auth_body`` lets the client add the credential of the request list's ``auth_body`` names to
    a form body (SABnzbd's ``apikey``). A tool never gives it: it is not a free key.
    """

    name: str
    method: str
    path: str
    fixed_query: Mapping[str, str] = field(default_factory=dict)
    free_query: frozenset[str] = frozenset()
    body: BodyKind = BodyKind.NONE
    fixed_body: Mapping[str, Scalar] = field(default_factory=dict)
    free_body: frozenset[str] = frozenset()
    empty_arrays: frozenset[str] = frozenset()
    fixed_arrays: Mapping[str, PinnedArray] = field(default_factory=dict)
    json_body: Mapping[str, JsonPin] | None = None
    auth_body: bool = False

    def __post_init__(self) -> None:
        if self.method not in {"GET", "POST"}:
            raise ValueError(f"{self.name}: method must be GET or POST")
        if not self.path.startswith("/") or self.path != self.path.strip():
            raise ValueError(f"{self.name}: path must start with '/'")
        named = self.path.split("/")[1:]
        if len(named) > 1 and named[-1] == "":
            # One closing slash is part of the path: a Go ServeMux route such as ``/api/`` answers
            # ``/api`` with a redirect, which MCParr refuses. No other empty segment is allowed.
            named = named[:-1]
        for segment in named:
            if not (_PLACEHOLDER.fullmatch(segment) or _LITERAL_SEGMENT.fullmatch(segment)):
                raise ValueError(f"{self.name}: bad path segment {segment!r}")
            if segment in {".", ".."}:
                raise ValueError(f"{self.name}: dot segment in path")
        for name in [*self.fixed_query, *self.free_query]:
            if not _NAME.fullmatch(name):
                raise ValueError(f"{self.name}: bad query parameter name {name!r}")
        if set(self.fixed_query) & self.free_query:
            raise ValueError(f"{self.name}: a query parameter is both fixed and free")
        if self.body is BodyKind.NONE and (self.fixed_body or self.free_body):
            raise ValueError(f"{self.name}: body keys given for a request with no body")
        if set(self.fixed_body) & self.free_body:
            raise ValueError(f"{self.name}: a body key is both fixed and free")
        if self.empty_arrays and self.body is not BodyKind.JSON:
            raise ValueError(f"{self.name}: an empty array needs a JSON body")
        if self.empty_arrays & (set(self.fixed_body) | self.free_body):
            raise ValueError(f"{self.name}: a body key is both an empty array and a value")
        if self.fixed_arrays and self.body is not BodyKind.JSON:
            raise ValueError(f"{self.name}: a pinned array needs a JSON body")
        if set(self.fixed_arrays) & (set(self.fixed_body) | self.free_body | self.empty_arrays):
            raise ValueError(f"{self.name}: a pinned array's key is also another key")
        for key, items in self.fixed_arrays.items():
            if not items or any(
                not item or any(not _NAME_IN_ITEM.fullmatch(k) for k in item) for item in items
            ):
                raise ValueError(f"{self.name}: {key} must pin a list of objects with plain keys")
        if self.json_body is not None:
            if self.body is not BodyKind.JSON:
                raise ValueError(f"{self.name}: a pinned JSON body needs a JSON body")
            if (
                self.fixed_body
                or self.free_body
                or self.empty_arrays
                or self.fixed_arrays
                or not isinstance(self.json_body, Mapping)
                or not self.json_body
            ):
                raise ValueError(
                    f"{self.name}: a pinned JSON body is a non-empty object with no other body key"
                )
            names: list[str] = []
            frozen = _freeze_pin(self.name, self.json_body, names)
            if not isinstance(frozen, Mapping):
                raise ValueError(f"{self.name}: a pinned JSON body is an object")
            object.__setattr__(self, "json_body", frozen)
        if self.auth_body and self.body is not BodyKind.FORM:
            raise ValueError(f"{self.name}: a credential in the body needs a form body")
        key_pattern = _DOTTED if self.body is BodyKind.JSON else _NAME
        keys = [*self.fixed_body, *self.free_body, *self.empty_arrays, *self.fixed_arrays]
        for key in keys:
            if not key_pattern.fullmatch(key):
                raise ValueError(f"{self.name}: bad body key {key!r}")
        if self.body is BodyKind.JSON and any(
            other.startswith(f"{key}.") for key in keys for other in keys
        ):
            raise ValueError(f"{self.name}: a body key holds another")
        object.__setattr__(self, "fixed_query", MappingProxyType(dict(self.fixed_query)))
        object.__setattr__(self, "fixed_body", MappingProxyType(dict(self.fixed_body)))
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

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(self.path.split("/")[1:])

    @property
    def free_places(self) -> frozenset[str]:
        """The body arguments a caller may give: the free keys, or the free places of the pinned
        body."""
        if self.json_body is None:
            return self.free_body
        return _pin_names(self.json_body)

    def placeholders(self) -> tuple[str, ...]:
        return tuple(m.group(1) for s in self.segments if (m := _PLACEHOLDER.fullmatch(s)))


@dataclass(frozen=True)
class RequestList:
    """The closed list of requests MCParr may send to one service kind.

    ``auth_query`` names query parameters that carry a credential (Tautulli's ``apikey``): the
    client may add them to any request, with any value. ``auth_body`` names the form fields that
    carry a credential, which the client adds to the requests of the rules that say ``auth_body``
    (SABnzbd's ``apikey``); no rule's own keys may reuse them.
    """

    kind: str
    rules: tuple[RequestRule, ...]
    auth_query: frozenset[str] = frozenset()
    auth_body: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if any(not isinstance(rule, RequestRule) for rule in self.rules):
            raise ValueError(f"{self.kind}: a request list holds rules for reading only")
        names = [rule.name for rule in self.rules]
        if len(names) != len(set(names)):
            raise ValueError(f"{self.kind}: duplicate rule names")
        for rule in self.rules:
            if self.auth_query & (set(rule.fixed_query) | rule.free_query):
                raise ValueError(f"{self.kind}: {rule.name} reuses a credential parameter name")
            if self.auth_body & (set(rule.fixed_body) | rule.free_body):
                raise ValueError(f"{self.kind}: {rule.name} reuses a credential body key")
            if rule.auth_body and not self.auth_body:
                raise ValueError(f"{self.kind}: {rule.name} takes a credential the list lacks")

    def _body_names(self, rule: RequestRule) -> frozenset[str]:
        return self.auth_body if rule.auth_body else frozenset()

    def rule(self, name: str) -> RequestRule:
        for rule in self.rules:
            if rule.name == name:
                return rule
        raise RequestNotAllowed(f"{self.kind}: no request rule named {name!r}")

    def match(self, request: httpx.Request, base_path: str = "") -> RequestRule:
        """Return the rule ``request`` matches, or raise :class:`RequestNotAllowed`."""
        for rule in self.rules:
            if _matches(rule, request, base_path, self.auth_query, self._body_names(rule)):
                return rule
        raise RequestNotAllowed(
            f"{self.kind}: a {request.method} request is not on the request list"
        )


def _split_raw_path(raw_path: str, base_path: str) -> list[str] | None:
    base = base_path.rstrip("/")
    if base:
        if not (raw_path == base or raw_path.startswith(base + "/")):
            return None
        raw_path = raw_path[len(base) :]
    if not raw_path.startswith("/"):
        return None
    return raw_path.split("/")[1:]


def _path_matches(rule: RequestRule, segments: list[str]) -> bool:
    if len(segments) != len(rule.segments):
        return False
    for template, actual in zip(rule.segments, segments, strict=True):
        if placeholder := _PLACEHOLDER.fullmatch(template):
            if placeholder.group(2) == ":int" and not _ID.fullmatch(actual):
                return False
            if placeholder.group(2) == ":uuid" and not _UUID.fullmatch(actual):
                return False
            decoded = unquote(actual)
            if actual == "" or decoded in {".", ".."} or "/" in decoded or "\\" in decoded:
                return False
        elif actual != template:
            return False
    return True


def _query_matches(rule: RequestRule, raw_query: str, auth_query: frozenset[str]) -> bool:
    try:
        pairs = parse_qsl(raw_query, keep_blank_values=True, strict_parsing=bool(raw_query))
    except ValueError:
        return False
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        return False
    params = dict(pairs)
    for name, value in rule.fixed_query.items():
        if params.get(name) != value:
            return False
    allowed = set(rule.fixed_query) | rule.free_query | auth_query
    return set(params) <= allowed


def _same(value: object, expected: object) -> bool:
    """Whether ``value`` is ``expected``, each part of the same JSON type (``1`` is not ``true``
    nor ``1.0``). A free place of a pinned body takes a value of its own type, range or pattern."""
    if isinstance(expected, FreeInt):
        return type(value) is int and expected.minimum <= value <= expected.maximum
    if isinstance(expected, FreeStr):
        return type(value) is str and expected.accepts(value)
    if isinstance(expected, Mapping):
        return (
            isinstance(value, dict)
            and set(value) == set(expected)
            and all(_same(value[k], expected[k]) for k in expected)
        )
    if isinstance(expected, tuple | list):
        return (
            isinstance(value, list)
            and len(value) == len(expected)
            and all(_same(v, e) for v, e in zip(value, expected, strict=True))
        )
    return type(value) is type(expected) and value == expected


def _flatten(
    value: object,
    prefix: str,
    out: dict[str, Scalar],
    arrays: set[str],
    pinned: Mapping[str, PinnedArray] = _NO_ARRAYS,
    matched: set[str] | None = None,
) -> bool:
    if isinstance(value, dict):
        if not value and prefix:
            return False
        for key, item in value.items():
            if not isinstance(key, str) or "." in key:
                return False
            name = f"{prefix}.{key}" if prefix else key
            if not _flatten(item, name, out, arrays, pinned, matched):
                return False
        return True
    if isinstance(value, list):
        if not prefix:
            return False
        if prefix in pinned:
            if matched is None or not _same(value, pinned[prefix]):
                return False
            matched.add(prefix)
            return True
        if value:
            return False
        arrays.add(prefix)
        return True
    if isinstance(value, str | int | float | bool) or value is None:
        if not prefix:
            return False
        out[prefix] = value
        return True
    return False


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate JSON key")
    return dict(pairs)


def _no_constant(name: str) -> object:
    raise ValueError(f"JSON constant {name} is not allowed")


def _json_value(content: bytes) -> tuple[object] | None:
    """The one value a JSON body holds, in a tuple (``null`` is a value); None if it is not JSON
    that MCParr reads: strict UTF-8, no duplicate key, no ``NaN`` or ``Infinity``."""
    try:
        # Strict UTF-8 as text: json.loads on bytes would also take UTF-16, UTF-32 and a
        # UTF-8 BOM, and on a str it refuses a BOM.
        return (
            json.loads(
                content.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant
            ),
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def _body_fields(
    rule: RequestRule, request: httpx.Request
) -> tuple[dict[str, Scalar], frozenset[str], frozenset[str]] | None:
    """The body's scalars by dotted key, the keys of its empty arrays, and the keys of the arrays
    equal to the ones its rule pins; None if it is none of these."""
    content = request.content
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if rule.body is BodyKind.NONE:
        return ({}, frozenset(), frozenset()) if not content else None
    if rule.body is BodyKind.JSON:
        if content_type != "application/json":
            return None
        found = _json_value(content)
        if found is None:
            return None
        (parsed,) = found
        flat: dict[str, Scalar] = {}
        arrays: set[str] = set()
        matched: set[str] = set()
        if not isinstance(parsed, dict) or not _flatten(
            parsed, "", flat, arrays, rule.fixed_arrays, matched
        ):
            return None
        return flat, frozenset(arrays), frozenset(matched)
    if content_type != "application/x-www-form-urlencoded":
        return None
    try:
        pairs = parse_qsl(content.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
    except (UnicodeDecodeError, ValueError):
        return None
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        return None
    return dict(pairs), frozenset(), frozenset()


def _body_matches(rule: RequestRule, request: httpx.Request, auth_body: frozenset[str]) -> bool:
    if rule.json_body is not None:
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        parsed = _json_value(request.content) if content_type == "application/json" else None
        return parsed is not None and _same(parsed[0], rule.json_body)
    found = _body_fields(rule, request)
    if found is None:
        return False
    fields, arrays, matched = found
    if arrays != rule.empty_arrays or matched != set(rule.fixed_arrays):
        return False
    for key, value in rule.fixed_body.items():
        if key not in fields:
            return False
        actual = fields[key]
        expected: Scalar = str(value) if rule.body is BodyKind.FORM else value
        if type(actual) is not type(expected) or actual != expected:
            return False
    return set(fields) <= set(rule.fixed_body) | rule.free_body | auth_body


def _matches(
    rule: RequestRule,
    request: httpx.Request,
    base_path: str,
    auth_query: frozenset[str],
    auth_body: frozenset[str] = frozenset(),
) -> bool:
    if request.method != rule.method:
        return False
    if request.url.fragment:
        return False
    try:
        raw_path = request.url.raw_path.split(b"?")[0].decode("ascii")
        raw_query = request.url.query.decode("ascii")
    except UnicodeDecodeError:
        return False
    segments = _split_raw_path(raw_path, base_path)
    if segments is None or not _path_matches(rule, segments):
        return False
    if not _query_matches(rule, raw_query, auth_query):
        return False
    return _body_matches(rule, request, auth_body)


def encode_segment(value: ArgValue) -> str:
    """Encode one argument as exactly one path segment (R3)."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise TypeError("a path argument must be a string or an integer")
    text = str(value)
    if text in {"", ".", ".."}:
        raise ValueError("a path argument cannot be empty or a dot segment")
    if "/" in text or "\\" in text:
        raise ValueError("a path argument cannot hold a slash or a backslash")
    return quote(text, safe="")


def _nest(flat: Mapping[str, object]) -> dict[str, object]:
    root: dict[str, object] = {}
    for dotted, value in flat.items():
        node = root
        *parents, leaf = dotted.split(".")
        for part in parents:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise ValueError(f"body key {dotted!r} conflicts with another key")
            node = child
        if leaf in node:
            raise ValueError(f"body key {dotted!r} conflicts with another key")
        node[leaf] = value
    return root


def _check_scalars(kind: str, values: Mapping[str, object]) -> None:
    for name, value in values.items():
        if not (isinstance(value, str | int | float | bool) or value is None):
            raise TypeError(f"{kind} {name!r} must be a single scalar")


def build_request(
    request_list: RequestList,
    rule_name: str,
    base_url: str,
    *,
    path: Mapping[str, ArgValue] | None = None,
    query: Mapping[str, Scalar] | None = None,
    body: Mapping[str, Scalar] | None = None,
    auth: Mapping[str, str] | None = None,
) -> httpx.Request:
    """Build the request ``rule_name`` describes, with each argument as a single encoded value.

    ``auth`` is the credential of a form body (the list's ``auth_body``), which only the client
    gives, and only to a rule that takes it.

    Raises :class:`RequestNotAllowed` if the result does not match its own rule, which means an
    argument tried to add a segment, a parameter or a key.
    """
    rule = request_list.rule(rule_name)
    path_args = dict(path or {})
    if set(path_args) != set(rule.placeholders()):
        raise ValueError(
            f"{request_list.kind}: {rule_name} needs path arguments {rule.placeholders()}"
        )
    segments: list[str] = []
    for template in rule.segments:
        placeholder = _PLACEHOLDER.fullmatch(template)
        if placeholder is None:
            segments.append(template)
            continue
        arg = path_args[placeholder.group(1)]
        if placeholder.group(2) == ":int" and (isinstance(arg, bool) or not isinstance(arg, int)):
            raise TypeError(f"{request_list.kind}: {rule_name} takes a whole number id")
        if placeholder.group(2) == ":uuid" and not (isinstance(arg, str) and _UUID.fullmatch(arg)):
            raise TypeError(f"{request_list.kind}: {rule_name} takes a UUID id")
        segments.append(encode_segment(arg))

    query_args = dict(query or {})
    _check_scalars("query parameter", query_args)
    unknown_query = set(query_args) - rule.free_query
    if unknown_query:
        raise ValueError(f"{request_list.kind}: {rule_name} does not take {sorted(unknown_query)}")
    params: dict[str, str] = dict(rule.fixed_query)
    for name, value in query_args.items():
        if value is None:
            continue
        params[name] = str(value).lower() if isinstance(value, bool) else str(value)

    body_args = dict(body or {})
    _check_scalars("body key", body_args)
    if rule.body is BodyKind.NONE and body_args:
        raise ValueError(f"{request_list.kind}: {rule_name} takes no body")
    unknown_body = set(body_args) - rule.free_places
    if unknown_body:
        raise ValueError(f"{request_list.kind}: {rule_name} does not take {sorted(unknown_body)}")
    if rule.json_body is not None and set(body_args) != rule.free_places:
        raise ValueError(
            f"{request_list.kind}: {rule_name} needs body arguments {sorted(rule.free_places)}"
        )
    auth_args = dict(auth or {})
    if auth_args and (not rule.auth_body or set(auth_args) - request_list.auth_body):
        raise ValueError(f"{request_list.kind}: {rule_name} does not take a credential")
    fields: dict[str, Scalar] = {**rule.fixed_body, **body_args, **auth_args}

    url = httpx.URL(base_url.rstrip("/") + "/" + "/".join(segments)).copy_with(
        params=params or None
    )
    content: bytes | None = None
    headers: dict[str, str] = {}
    if rule.json_body is not None:
        content = json.dumps(
            _thaw_pin(rule.json_body, body_args), separators=(",", ":"), allow_nan=False
        ).encode()
        headers["content-type"] = "application/json"
    elif rule.body is BodyKind.JSON:
        nested = _nest(
            {
                **fields,
                **{key: [] for key in sorted(rule.empty_arrays)},
                **{key: [dict(i) for i in items] for key, items in rule.fixed_arrays.items()},
            }
        )
        content = json.dumps(nested, separators=(",", ":"), allow_nan=False).encode()
        headers["content-type"] = "application/json"
    elif rule.body is BodyKind.FORM:
        form = {k: ("" if v is None else str(v)) for k, v in fields.items()}
        content = str(httpx.QueryParams(form)).encode()
        headers["content-type"] = "application/x-www-form-urlencoded"
    request = httpx.Request(rule.method, url, content=content, headers=headers)
    base_path = httpx.URL(base_url).raw_path.decode("ascii").split("?")[0]
    if not _matches(rule, request, base_path, frozenset(), request_list._body_names(rule)):
        raise RequestNotAllowed(f"{request_list.kind}: {rule_name} built a request off its rule")
    return request
