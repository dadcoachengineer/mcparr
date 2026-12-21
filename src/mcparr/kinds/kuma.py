"""Uptime Kuma (PRD sections 4 and 5): its monitors, from its Prometheus metrics.

Uptime Kuma (MIT; ``server/server.js``, ``server/auth.js`` and ``server/prometheus.js``, read
2026-12-16 at 1.23.16 and 2.0.2) serves ``GET /metrics`` behind its API authentication: HTTP
Basic, where the password is an API key (``uk<id>_<secret>``) and the user name is not checked.
``/metrics`` is the only route behind that check, so an API key reaches nothing else. With Kuma's
authentication off, ``/metrics`` answers anyone. Until an API key is first created, Kuma takes its
own user name and password there instead, so MCParr's key mode needs a key. Kuma counts API requests
against one limit of 60 a minute.

The answer is Prometheus text. For each monitor Kuma sets ``monitor_status`` (1 up, 0 down,
2 pending, 3 maintenance), ``monitor_response_time`` (milliseconds) and, for a monitor that checks
a certificate, ``monitor_cert_is_valid`` and ``monitor_cert_days_remaining``, each labelled with
the monitor's ``monitor_name``, ``monitor_type``, ``monitor_url``, ``monitor_hostname`` and
``monitor_port`` (and ``monitor_id`` from 2.0). Its ``prometheus-api-metrics`` library (3.2.1,
Apache-2.0) adds ``app_version``, the version in Kuma's ``package.json``, which is the probe's.

Kuma sets a monitor's metrics at its heartbeats and removes them when the monitor stops, so a paused
monitor is not in ``/metrics``. Kuma keeps them in memory (``server/prometheus.js``, ``update`` from
``server/model/monitor.js``), so after Kuma restarts a live monitor is not in ``/metrics`` either
until its next heartbeat, which for a push monitor can be a whole push interval. A monitor with no
status yet may show only certificate figures, as unknown: a monitor that checks a certificate gets
those gauges in its first check, before its first heartbeat sets the status. Before 2.0 the labels
carry no id: two monitors with the same name, type, URL, host and port share one series. Which Kuma
release first served ``app_version`` is unconfirmed; a Kuma without it fails the probe closed, as
not Uptime Kuma's metrics.

MCParr returns each monitor's id, name, type, status, response time and certificate figures. The
URL, host name and port labels are never returned: a monitor's URL can hold a credential. No
socket.io client is used, since that interface can change monitors.
"""

from __future__ import annotations

import base64
import math
import re
from collections.abc import Callable, Iterator, Mapping
from enum import StrEnum
from typing import Final, Literal
from urllib.parse import unquote, unquote_plus

import anyio.to_thread
from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import Paged, PagedInput, choose_instance, text, word
from mcparr.kinds.servarr import NoOptions
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.redact import is_credential_name
from mcparr.tools.registry import ToolContext, ToolError, ToolItem, ToolSpec

KIND: Final = "kuma"

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"api_key"}),
    required_parts=frozenset(),
    options=NoOptions,
)

REQUESTS: Final = RequestList(kind=KIND, rules=(RequestRule("metrics", "GET", "/metrics"),))

type State = Literal["down", "pending", "maintenance", "unknown", "up"]
_STATES: Final[Mapping[float, State]] = {0: "down", 1: "up", 2: "pending", 3: "maintenance"}
# Monitors that need attention first.
_ORDER: Final[Mapping[State, int]] = {
    "down": 0,
    "pending": 1,
    "maintenance": 2,
    "unknown": 3,
    "up": 4,
}
_MONITOR_METRICS: Final = frozenset(
    {
        "monitor_status",
        "monitor_response_time",
        "monitor_cert_is_valid",
        "monitor_cert_days_remaining",
    }
)
# One sample line of the text format, as prom-client writes it: a name, labels, a value and an
# optional timestamp. A label value cannot hold an unescaped quote or a newline.
_SAMPLE: Final = re.compile(
    r"(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r'(?:\{(?P<labels>(?:[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\.)*",?)*)\})?'
    r"[ \t]+(?P<value>\S+)(?:[ \t]+-?[0-9]{1,20})?[ \t]*"
)
_PAIR: Final = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\\n]|\\.)*)"')
_ESCAPE: Final = re.compile(r"\\(.)")


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    key = credentials.get("api_key")
    if not key:
        return {}
    # Kuma checks only the password; the user name is left empty.
    return {"Authorization": "Basic " + base64.b64encode(f":{key}".encode()).decode("ascii")}


type Sample = tuple[str, dict[str, str], float]


def _unescape(raw: str) -> str:
    return _ESCAPE.sub(lambda m: "\n" if m.group(1) == "n" else m.group(1), raw)


def _sample(line: str) -> Sample | None:
    matched = _SAMPLE.fullmatch(line)
    if matched is None:
        return None
    name = matched.group("name")
    if name not in _MONITOR_METRICS and name != "app_version":
        return None
    labels: dict[str, str] = {}
    for key, raw in _PAIR.findall(matched.group("labels") or ""):
        if key in labels:
            return None
        labels[key] = _unescape(raw)
    try:
        value = float(matched.group("value"))
    except ValueError:
        return None
    return (name, labels, value) if math.isfinite(value) else None


def _samples(content: bytes) -> list[Sample]:
    """The samples MCParr reads, or ToolError if the answer is not Prometheus text."""
    try:
        body = content.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("the answer is not Prometheus metrics") from None
    lines = body.split("\n")
    if not any(line.startswith(("# TYPE ", "# HELP ")) for line in lines):
        raise ToolError("the answer is not Prometheus metrics")
    found: list[Sample] = []
    for line in lines:
        if line and not line.startswith("#"):
            sample = _sample(line.removesuffix("\r"))
            if sample is not None:
                found.append(sample)
    return found


async def _fetch(client: ServiceClient) -> list[Sample]:
    response = await client.send("metrics")
    return await anyio.to_thread.run_sync(_samples, response.content)


async def probe(client: ServiceClient) -> Probe:
    for name, labels, _ in await _fetch(client):
        if name == "app_version":
            return Probe(version=clean_version(labels.get("version")))
    # Kuma always reports its version: metrics without it are another exporter's.
    raise ToolError("the answer is not Uptime Kuma's metrics")


class MonitorStatus(StrEnum):
    up = "up"
    down = "down"
    pending = "pending"
    maintenance = "maintenance"


class MonitorsInput(PagedInput):
    status: MonitorStatus | None = Field(default=None, description="Only monitors in this status")


class Monitor(ToolItem):
    monitor_id: int | None = Field(description="Kuma's id for the monitor (from Kuma 2.0)")
    name: str | None
    type: str | None = Field(description="Its kind of check, such as http, ping or docker")
    status: State
    response_time_ms: float | None = Field(description="Its last response time")
    cert_valid: bool | None = Field(description="For a monitor that checks a certificate")
    cert_days_remaining: int | None = Field(description="Days until that certificate expires")


class Counts(ToolItem):
    up: int
    down: int
    pending: int
    maintenance: int
    unknown: int


class Monitors(Paged):
    items_field = "monitors"

    counts: Counts = Field(
        description="The monitors in Kuma's metrics, by status (a paused monitor is not there, "
        "nor, after Kuma restarts, one that has not beaten since)"
    )
    monitors: list[Monitor] = Field(description="Down first, then pending, maintenance, up")

    def text(self) -> str:
        c = self.counts
        lines = [
            f"{KIND} {self.instance}: {c.up} up, {c.down} down, {c.pending} pending, "
            f"{c.maintenance} in maintenance, {c.unknown} unknown"
        ]
        for m in self.monitors:
            line = f"{m.status}: {m.name or '?'} ({m.type or '?'})"
            if m.response_time_ms is not None:
                line += f", {m.response_time_ms:g} ms"
            if m.cert_days_remaining is not None:
                line += f", certificate {m.cert_days_remaining} days"
            lines.append(line)
        if self.truncated:
            lines.append(f"(showing {self.returned} of {self.total})")
        return "\n".join(lines)


def _days(value: float | None) -> int | None:
    """Whole days, past (negative) or to come, within a hundred years."""
    if value is None or not value.is_integer() or abs(value) > 36_500:
        return None
    return int(value)


# A URL's host and port, after its userinfo: a name in any script or percent-encoded, an IPv4
# address, or an IPv6 one in brackets (its "]" may be missing), then the end or what follows a
# host ("\\" too, which a browser reads as "/").
_HOST: Final = re.compile(r"(?:[^/?#@\\\s\[\]]*|\[[0-9A-Za-z:.%]*\]?)(?::[0-9]*)?(?=[/?#\\]|\Z)")
# What separates a URL's parameters, in its query, its fragment or its path.
_PARAMS: Final = re.compile(r"[&;?#]")
# A credential-named parameter's value that is no secret: a flag, or a word a monitor's own path
# uses. Such a value, or one shorter than this, is not declared (#333).
_NOT_A_SECRET: Final = frozenset({"true", "false", "none", "null", "yes", "no", "health"})
_SECRET_FROM: Final = 4
# How deep a URL in a parameter of a URL is read for its own secrets.
_NESTED_URLS: Final = 4


def _url_literals(url: str, depth: int = 0) -> Iterator[masker.Literal]:
    """What a monitor's URL holds that is masked wherever it stands: its password, and each value
    of a parameter named as a credential's, as written and decoded. Not its user name, which
    waits for the operator's toggle, nor its host, which a monitor's name shows as it did before
    (#333).

    The URL is read by hand, as the redactor reads one, not by :func:`urllib.parse.urlsplit`: a
    password may hold a ``/``, ``?``, ``#`` or ``@`` that a parser takes as the end of the host,
    and a parser refuses some URLs whole. Each ``@`` that a host follows, with no ``/``, ``?`` or
    ``#`` in the user name before it, may end the userinfo, so the password up to each is
    declared: one ``@`` may be the password's own, or the path's or the query's. A parameter is
    read anywhere after the scheme, in the query, the fragment (``#token=``) or the path, split at
    ``&``, ``;``, ``?`` and ``#``. Its value is not declared if it is shorter than 4 characters
    or ``true``, ``false``, ``none``, ``null``, ``yes``, ``no`` or ``health``, in any case,
    counting no default-ignorable character. A parameter's value that is itself a URL, as
    written or decoded, is read the same way, to 4 deep. A value with a percent escape past
    ASCII is decoded as UTF-8 and as Latin-1, and a
    decoding that is no text (invalid UTF-8) is not declared."""
    _, scheme, rest = url.partition("://")
    if not scheme:
        return
    for at in (i for i, char in enumerate(rest) if char == "@"):
        user, colon, password = rest[:at].partition(":")
        if colon and password and _HOST.match(rest, at + 1) and not any(c in user for c in "/?#"):
            for value in _readings(password, unquote):
                yield masker.Literal(value, masker.Category.CREDENTIAL)
    for pair in _PARAMS.split(rest):
        name, _, raw = pair.partition("=")
        if not raw:
            continue
        readings = _readings(raw, unquote_plus)
        if depth < _NESTED_URLS:
            for nested in readings:
                yield from _url_literals(nested, depth + 1)
        if not is_credential_name(unquote_plus(name)):
            continue
        # Its length, and what it reads as, are of the value without the characters masked as
        # not there: "%C2%ADhealth" is "health".
        decoded = "".join(c for c in unquote_plus(raw) if not masker.ignorable(c))
        if len(decoded) < _SECRET_FROM or decoded.casefold() in _NOT_A_SECRET:
            continue
        for value in readings:
            yield masker.Literal(value, masker.Category.CREDENTIAL)


# A percent escape of a byte past ASCII, which UTF-8 and Latin-1 read differently.
_PAST_ASCII: Final = re.compile(r"%[89A-Fa-f][0-9A-Fa-f]")


def _readings(raw: str, unquoted: Callable[..., str]) -> list[str]:
    """``raw`` as written and decoded: as UTF-8, and as Latin-1 too where it has an escape past
    ASCII. A decoding that is no text (a byte no character reads from) is left out; a U+FFFD
    that is written, or escaped as valid UTF-8, is a character of the secret and stays."""
    read: list[str] = []
    for encoding in ("utf-8", "latin-1") if _PAST_ASCII.search(raw) else ("utf-8",):
        try:
            read.append(unquoted(raw, encoding=encoding, errors="strict"))
        except UnicodeDecodeError:
            continue
    return list(dict.fromkeys([raw, *read]))


def _declared(samples: list[Sample]) -> masker.Declared:
    """The sensitive values of every monitor's URL in the call (#333)."""
    found = {
        literal
        for _, labels, _ in samples
        if (url := labels.get("monitor_url"))
        for literal in _url_literals(url)
    }
    return masker.Declared(tuple(sorted(found, key=lambda lit: (lit.value, lit.category))))


def _monitors(samples: list[Sample]) -> list[Monitor]:
    """One monitor for each label set: every metric of a monitor carries the same labels."""
    declared = _declared(samples)
    values: dict[tuple[tuple[str, str], ...], dict[str, float]] = {}
    for name, labels, value in samples:
        if name in _MONITOR_METRICS and "monitor_name" in labels:
            # prom-client writes one sample per label set; any repeat is ignored.
            values.setdefault(tuple(sorted(labels.items())), {}).setdefault(name, value)
    found: list[Monitor] = []
    for key, metrics in values.items():
        labels = dict(key)
        raw_id = labels.get("monitor_id", "")
        status = metrics.get("monitor_status")
        valid = metrics.get("monitor_cert_is_valid")
        time = metrics.get("monitor_response_time")
        days = metrics.get("monitor_cert_days_remaining")
        found.append(
            Monitor(
                monitor_id=int(raw_id)
                if raw_id.isascii() and raw_id.isdigit() and len(raw_id) <= 10
                else None,
                name=text(
                    KIND, "monitor.name", labels["monitor_name"], max_length=200, declared=declared
                ),
                type=word(labels.get("monitor_type")),
                status=_STATES.get(status, "unknown") if status is not None else "unknown",
                response_time_ms=time if time is not None and time >= 0 else None,
                cert_valid=valid == 1 if valid in (0, 1) else None,
                cert_days_remaining=_days(days),
            )
        )
    found.sort(key=lambda m: (_ORDER[m.status], m.name or "", m.monitor_id or 0))
    return found


async def monitors(context: ToolContext, arguments: MonitorsInput) -> Monitors:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        samples = await _fetch(client)
    finally:
        await client.aclose()
    every = _monitors(samples)
    states = [m.status for m in every]
    counts = Counts(
        up=states.count("up"),
        down=states.count("down"),
        pending=states.count("pending"),
        maintenance=states.count("maintenance"),
        unknown=states.count("unknown"),
    )
    wanted = [m for m in every if arguments.status is None or m.status == arguments.status]
    shown = wanted[: arguments.limit]
    return Monitors(
        instance=instance,
        total=len(wanted),
        returned=len(shown),
        truncated=len(shown) < len(wanted),
        counts=counts,
        monitors=shown,
    )


TOOLS: Final = (
    ToolSpec(
        name="kuma_status",
        title="Uptime Kuma status",
        description="Uptime Kuma's monitors, from its Prometheus metrics: each monitor's name, "
        "type, status (up, down, pending or maintenance), last response time and certificate "
        "days left, down first, and how many are in each status. A paused monitor is not "
        "in Kuma's metrics, so it is not listed, and after Kuma restarts neither is a live monitor "
        "until its next heartbeat (up to a push monitor's whole interval): a monitor missing from "
        "one read to the next is not paused or recovered for that alone. One with no status yet "
        "may show only certificate figures, as unknown. Never a monitor's URL or host.",
        service=KIND,
        input_model=MonitorsInput,
        output_model=Monitors,
        run=monitors,
        requests=("metrics",),
    ),
)

KUMA: Final = ServiceKind(
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("metrics",),
    headers=headers,
    tools=TOOLS,
)
