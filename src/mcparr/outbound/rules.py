"""The request list of PRD rule R1, and argument encoding of rule R3.

Each service kind has a :class:`RequestList`: the only requests MCParr may send to it. A
:class:`RequestRule` pins a request by its HTTP method and an exact path template, and, for an API
that carries the operation in a parameter or the body, by that value too (Tautulli's ``cmd``,
Tdarr's ``data.collection`` and ``data.mode``). There is no prefix matching. A JSON body holds only
scalars, the empty arrays its rule names, and the arrays its rule pins to an exact value.

:meth:`RequestList.match` checks a request as finally sent: its method, its raw path split into
segments, its query string and its body. :func:`build_request` encodes every argument as a single
path segment, a single query value, or a single JSON or form scalar at a fixed key, then checks the
result against its own rule before returning it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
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
_EMPTY: Mapping[str, Scalar] = MappingProxyType({})
_NO_ARRAYS: Mapping[str, PinnedArray] = MappingProxyType({})


class RequestNotAllowed(Exception):
    """A request that is not on its service's request list. The message never holds the URL."""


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

    def placeholders(self) -> tuple[str, ...]:
        return tuple(m.group(1) for s in self.segments if (m := _PLACEHOLDER.fullmatch(s)))


@dataclass(frozen=True)
class RequestList:
    """The closed list of requests MCParr may send to one service kind.

    ``auth_query`` names query parameters that carry a credential (Tautulli's ``apikey``): the
    client may add them to any request, with any value.
    """

    kind: str
    rules: tuple[RequestRule, ...]
    auth_query: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        names = [rule.name for rule in self.rules]
        if len(names) != len(set(names)):
            raise ValueError(f"{self.kind}: duplicate rule names")
        for rule in self.rules:
            if self.auth_query & (set(rule.fixed_query) | rule.free_query):
                raise ValueError(f"{self.kind}: {rule.name} reuses a credential parameter name")

    def rule(self, name: str) -> RequestRule:
        for rule in self.rules:
            if rule.name == name:
                return rule
        raise RequestNotAllowed(f"{self.kind}: no request rule named {name!r}")

    def match(self, request: httpx.Request, base_path: str = "") -> RequestRule:
        """Return the rule ``request`` matches, or raise :class:`RequestNotAllowed`."""
        for rule in self.rules:
            if _matches(rule, request, base_path, self.auth_query):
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
    nor ``1.0``)."""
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
        try:
            # Strict UTF-8 as text: json.loads on bytes would also take UTF-16, UTF-32 and a
            # UTF-8 BOM, and on a str it refuses a BOM.
            parsed = json.loads(
                content.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant
            )
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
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


def _body_matches(rule: RequestRule, request: httpx.Request) -> bool:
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
    return set(fields) <= set(rule.fixed_body) | rule.free_body


def _matches(
    rule: RequestRule, request: httpx.Request, base_path: str, auth_query: frozenset[str]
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
    return _body_matches(rule, request)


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
) -> httpx.Request:
    """Build the request ``rule_name`` describes, with each argument as a single encoded value.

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
    unknown_body = set(body_args) - rule.free_body
    if unknown_body:
        raise ValueError(f"{request_list.kind}: {rule_name} does not take {sorted(unknown_body)}")
    fields: dict[str, Scalar] = {**rule.fixed_body, **body_args}

    url = httpx.URL(base_url.rstrip("/") + "/" + "/".join(segments)).copy_with(
        params=params or None
    )
    content: bytes | None = None
    headers: dict[str, str] = {}
    if rule.body is BodyKind.JSON:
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
    if not _matches(rule, request, base_path, frozenset()):
        raise RequestNotAllowed(f"{request_list.kind}: {rule_name} built a request off its rule")
    return request
