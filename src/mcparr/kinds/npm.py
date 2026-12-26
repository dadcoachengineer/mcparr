"""Nginx Proxy Manager (PRD sections 4 and 5): its proxy hosts, certificates and access lists.

Nginx Proxy Manager (MIT; ``backend/``, read 2026-12-22 at tag v2.17.1, commit 89c43f5, with the
routes and the login checked at v2.12.6, v2.13.0 and v2.17.0 where a line below says so) has no API
key. A client logs in with ``POST /api/tokens`` and the JSON body ``{"identity": <email>,
"secret": <password>}`` (``routes/tokens.js`` 91-100, ``internal/token.js`` 24-98) and gets
``{"token": <JWT>, "expires": <ISO 8601>}``, a token for one day that it sends as
``Authorization: Bearer`` (``lib/express/jwt.js``). MCParr asks for no scope and no expiry, and
keeps the token in memory, per credential and address, until a minute before it ends
(:class:`~mcparr.outbound.login.SessionCache`), so one login serves every call of that day.

The login's answers, each from ``internal/token.js``:

- 200 with ``token``: logged in.
- 400 ``Invalid email or password``: refused (``AuthError``, ``lib/error.js`` 34-42, status 400 from
  v2.13.0; v2.12.6 and earlier answered 401). The same answer for an unknown, disabled or
  passwordless account (51). MCParr stores it and never sends that credential again by itself, as
  for qBittorrent (PRD R1). Its own texts are ``Invalid email or password``; at v2.9.22
  ``Invalid password`` or ``No relevant user found``.
  A 401 is a rejection whatever its body. A 400 with a body that is surely not about the credential
  (nginx's "plain HTTP request was sent to HTTPS port", or NPM's schema-validation text, which
  begins ``data``, ``lib/validator/api.js``) is an error with the 60 second pause, stored as
  nothing, and says what to check. Any other 400, including one whose body cannot be read, is held
  back like a rejection, since a later version may word its answer another way and a refused login
  is never sent again on its own (PRD R1): it says so, and waits for a person's retry.
- 200 with ``requires_2fa`` and a ``challenge_token`` (60-77, from v2.14.0): the password was right
  and the account has two-factor sign-in. MCParr cannot finish it, and reports a clear
  configuration error, stores no rejection (nothing was refused) and reads nothing.
- 429 (``lib/express/rate-limit.js`` 142-148, ``routes/tokens.js`` 12-31, from v2.17.0): 10 failed
  logins a minute for one address and account, 30 for one address; a request that ends under 400
  is not counted (``rate-limit.js`` 134-141). MCParr never retries a login within a call, and
  after one that ends in an HTTP error that is not a rejection it sends none for 60 seconds.

A read with a token that has ended answers 400 (``Token has expired``, ``models/token.js`` 69-70)
and one revoked by a password change 401 (``lib/access.js`` 97): MCParr forgets the session and
the next call logs in; the read is not sent again.

The reads (every list has no paging: NPM ignores ``limit`` and ``offset``, so MCParr cuts it):

- ``GET /api/`` (``routes/main.js`` 35-48): ``{"status", "setup", "version": {"major", "minor",
  "revision"}}``, the probe and ``npm_status``. NPM answers ``/api`` with a 302 to ``/api/``
  (``docker/rootfs/etc/nginx/conf.d/production.conf.template`` 10-12), so the rule is pinned with
  its trailing slash. The version is NPM's ``backend/package.json``, which says ``2.0.0`` in the
  source at v2.17.1: whether a release build stamps it is not in that repository, so it is shown as
  NPM reports it.
- ``GET /api/nginx/proxy-hosts`` (``routes/nginx/proxy_hosts.js`` 31-56, ``internal/proxy-host.js``
  435-464), asked with no parameter at all. ``npm_proxy_hosts`` matches its ``search`` itself, on
  the names it shows, and sends it nowhere. No ``expand``, so no owner, certificate or access
  list is read with it.
- ``GET /api/nginx/certificates`` (``routes/nginx/certificates.js`` 32-57,
  ``internal/certificate.js`` 655-684) for ``npm_certificates``, with ``expand`` of the four
  host lists to tell whether a certificate is used (see "Certificate use" below). NPM removes
  ``meta.certificate_key`` and ``meta.dns_provider_credentials`` from it (182-184); MCParr reads
  neither ``meta`` nor anything else it does not return. ``expires_on`` is written with no time
  zone, in the local time of NPM's process (362, 857, 1201). MCParr can't know that zone, and reads
  a time without one as UTC, so for an NPM that runs in another it is off by that zone's hours.
- ``GET /api/nginx/access-lists`` with ``expand=items,clients`` (``routes/nginx/access_lists.js``
  30-55, ``internal/access-list.js`` 384-422) for ``npm_access_lists``: only to count the entries.
  An item's ``password`` is blanked by NPM, but its ``hint`` is the password's first character
  and as many ``*`` as its length less one (447-464), so an item is never read past its count.

Certificate use. ``expand`` takes ``proxy_hosts``, ``redirection_hosts``, ``dead_hosts`` and
``streams`` (``models/certificate.js`` 80-135, ``internal/certificate.js`` 662 and 676-678 at
v2.17.1), each only the hosts not deleted, with every column of the host, ``advanced_config``
too. The relations are not checked against any permission but the list's own
(``certificates:list``, ``lib/access/certificates-list.json``: ``view`` or ``manage``, so "View
Only" is enough), and the expanded hosts are not narrowed by Item Visibility: ``user`` visibility
narrows which certificates are listed (by owner, 665-667) and not whose hosts are counted. Since
which version, from each tag's ``internal/certificate.js`` and ``models/certificate.js``: none
through v2.12.2, ``proxy_hosts``, ``redirection_hosts`` and ``dead_hosts`` from v2.12.3 to
v2.12.6 at least, all four from v2.13.0 (tags read: v2.5.0, v2.7.0 to v2.9.0, v2.9.22, v2.10.0,
v2.10.4, v2.11.0, v2.11.3, v2.12.0 to v2.12.6, v2.13.0, v2.17.1). An older NPM answers a name it
doesn't allow with an error for the whole request: ``allowGraph`` makes objection (3.0.1,
``QueryBuilder.js`` 1039-1058) reject the query with a validation error that has no ``status``,
which NPM's handler (``app.js``) answers as HTTP 500. So MCParr tries all four, then the three,
then none, and a kind it could not read is never "unused" (:func:`_use`). Elsewhere NPM uses no
certificate: the default site's template (``templates/default.conf``) has none, and the
renewal timer renews by expiry alone (``processExpiringHosts``). What no list shows: a custom
config, or a file in ``/data/nginx/custom``, that names a certificate's files
(``/etc/letsencrypt/live/npm-<id>/``, ``/data/custom_ssl/npm-<id>/``). An answer holds the hosts
with all their fields, so each certificate is read as it arrives
(:meth:`~mcparr.outbound.client.ServiceClient.send_each`) and only the count of each kind and
how many of them are switched off are kept: nothing else of a host is kept, returned or logged.

Never on the list: any ``POST``, ``PUT``, ``DELETE`` (other than the login), ``/api/settings``,
``/api/users``, ``/api/audit-log`` (its ``meta`` holds snapshots of what changed), ``/api/logs``,
the access logs, ``/api/schema``, certificate downloads and renewals, and the redirection host,
dead host and stream lists. Never returned: a host's ``advanced_config`` text and custom locations
(only whether there is a config, and how many locations), ``meta``, ``owner_user_id``, an access
list's items (user names, ``password``, ``hint``) and client rules (addresses), a certificate's
``meta`` and PEM, and the token.

What each tool may show of addresses (PRD R4, AGENTS.md "Sensitive fields"): a proxy host's domain
names, which are what it is asked about, its upstream's scheme and port, and its upstream's host
name (``sonarr``), so a person can tell which service a name goes to. An upstream written as an IP
address is ``[REDACTED-IP]`` (R4 as written), in every form NPM takes. An upstream written with a
user name and password (``user:pass@host``, which NPM's pattern allows) is not returned at all,
and its password is declared as a credential. See :func:`_upstream` for what is declared as what.
"""

from __future__ import annotations

import ipaddress
import json
import math
import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal

import anyio
from pydantic import Field

from mcparr import left_out
from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    as_app_dict,
    check_cancelled,
    choose_instance,
    flag,
    get_json,
    masking,
    read_rows,
    searchable,
    text,
    unexpected,
    when,
    whole,
    word,
)
from mcparr.kinds.npm_config import (
    NO_RULES,
    RULES,
    UNKNOWN,
    Budget,
    Verdict,
)
from mcparr.kinds.servarr import NoOptions, OffsetInput
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import Response, ServiceClient, ServiceError
from mcparr.outbound.login import LoginForm, LoginUnusable, Session
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.fence import one_line, strip_invisible
from mcparr.safety.urls import url_literals
from mcparr.tools.registry import (
    Refused,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "npm"
# The threads that declare and mask a call's names (#352): two, apart from every other service's.
POOL: Final = anyio.CapacityLimiter(2)

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"username", "password"}),
    required_parts=frozenset({"username", "password"}),
    options=NoOptions,
)

LOGIN_RULE: Final = "login"
REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule(
            LOGIN_RULE,
            "POST",
            "/api/tokens",
            body=BodyKind.JSON,
            free_body=frozenset({"identity", "secret"}),
        ),
        RequestRule("status", "GET", "/api/"),
        RequestRule("proxy_hosts", "GET", "/api/nginx/proxy-hosts"),
        RequestRule("certificates", "GET", "/api/nginx/certificates"),
        RequestRule(
            "certificate_uses",
            "GET",
            "/api/nginx/certificates",
            fixed_query={"expand": "proxy_hosts,redirection_hosts,dead_hosts,streams"},
        ),
        RequestRule(
            "certificate_uses_v2_12",
            "GET",
            "/api/nginx/certificates",
            fixed_query={"expand": "proxy_hosts,redirection_hosts,dead_hosts"},
        ),
        RequestRule(
            "access_lists",
            "GET",
            "/api/nginx/access-lists",
            fixed_query={"expand": "items,clients"},
        ),
    ),
)

TWO_FACTOR: Final = (
    "this account has two-factor sign-in on, which MCParr cannot complete: use an account "
    "without it, with View permission only"
)
# How long no login is sent after one that ended in an HTTP error that is no rejection: NPM's
# rate limit is a window of a minute (routes/tokens.js 12-31).
_BACKOFF: Final = 60.0
# A JWT: three base64url parts.
_TOKEN: Final = re.compile(r"[A-Za-z0-9_-]{1,2048}\.[A-Za-z0-9_-]{1,4096}\.[A-Za-z0-9_-]{0,4096}")
# The most rows a call reads; NPM has no paging, and a crafted answer can hold many.
MAX_ROWS: Final = 2_000
# The longest a host or certificate name can be (NPM's own limit on a forward host is 255).
MAX_HOST: Final = 255
MAX_NAMES: Final = 100
# A longer name of a host, a certificate or an access list is not shown, as it is none that a
# person gave (NPM's columns hold 255 characters), and each of its addresses would cost time.
MAX_NAME: Final = 1_000


def _json(response: Response) -> object:
    try:
        return json.loads(response.content)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def _session(response: Response) -> Session | None:
    """The token and its end time from a login's answer; ``LoginUnusable`` for a two-factor
    challenge. None for anything else: an answer MCParr does not know is an error."""
    data = _json(response)
    if not isinstance(data, dict):
        return None
    if data.get("requires_2fa") is True:
        raise LoginUnusable(TWO_FACTOR)
    token, expires = data.get("token"), data.get("expires")
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return None
    ends: float | None = None
    if isinstance(expires, str) and (iso := when(expires)) is not None:
        ends = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    return Session(f"Bearer {token}", ends)


# What NPM's error answer says for a wrong login (``internal/token.js`` 9 and 51 at v2.17.1; the
# same text at v2.12.6 and v2.13.0 to v2.14.0, and at v2.9.22 ``Invalid password`` or ``No relevant
# user found``): ``{"error": {"code": 400, "message": "Invalid email or password", ...}}``. A 400 is
# also a validation error and nginx's "plain HTTP request was sent to HTTPS port": those say
# something else, and are an error with a pause, no rejection. A 401 is a rejection whatever it
# says, one of a proxy in front too: NPM before v2.13.0 answers a wrong login with it.
_WRONG_LOGIN: Final = frozenset(
    {"Invalid email or password", "Invalid password", "No relevant user found"}
)


def _is_wrong_login(body: bytes) -> bool:
    """Whether an error answer to the login is NPM's own for a wrong user name or password."""
    try:
        data = json.loads(body)
    except ValueError:
        return False
    error = data.get("error") if isinstance(data, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return isinstance(message, str) and message in _WRONG_LOGIN


def _not_a_refusal(body: bytes) -> str | None:
    """A fixed reason for a 400 whose body is surely not about the credential: nginx's answer to a
    plain request sent to a TLS port (the instance's URL has the wrong scheme), or NPM's own
    validation error (``lib/validator/api.js`` 38-41 at v2.17.1: ajv's text, which begins
    ``data``), so the request is not what NPM expects. Any other body is None."""
    if b"plain HTTP request was sent to HTTPS port" in body:
        return "the login got a web server's answer that it wants https: check the instance's URL"
    try:
        data = json.loads(body)
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if isinstance(message, str) and message.startswith("data"):
        return (
            "NPM refused the login request as malformed, which is not about the credential: "
            "check the instance's URL leads to NPM's own API and that NPM is a supported version"
        )
    return None


LOGIN: Final = LoginForm(
    rule=LOGIN_RULE,
    fields=lambda c: {"identity": c["username"], "secret": c["password"]},
    session=_session,
    # 400 from v2.13.0, 401 before it (internal/token.js, lib/error.js).
    rejected_statuses=frozenset({400, 401}),
    rejected_body=_is_wrong_login,
    checked_statuses=frozenset({400}),
    not_a_refusal=_not_a_refusal,
    unrecognized_reason=(
        "login refused with HTTP 400 for a reason MCParr does not recognize; "
        "it is not sent again until a person retries it"
    ),
    parts=frozenset({"username", "password"}),
    header="Authorization",
    # An ended token answers 400, a revoked one 401 (models/token.js, lib/access.js).
    ended_statuses=frozenset({400, 401}),
    session_required=True,
    backoff_seconds=_BACKOFF,
)


def _version(value: object) -> str | None:
    """``major.minor.revision`` from NPM's ``{"major", "minor", "revision"}``."""
    if not isinstance(value, dict):
        return None
    parts = [whole(value.get(name)) for name in ("major", "minor", "revision")]
    if any(p is None or not 0 <= p < 10_000 for p in parts):
        return None
    return clean_version(".".join(str(p) for p in parts))


async def probe(client: ServiceClient) -> Probe:
    data = _json(await client.send("status"))
    if not isinstance(data, dict) or data.get("status") != "OK":
        raise ValueError("not Nginx Proxy Manager")
    return Probe(version=_version(data.get("version")))


# --- reading --------------------------------------------------------------------------------------


async def _list(
    context: ToolContext, instance: str, rule: str
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """The rows of the array a list route answers (each holds ``id``), and the login's token,
    which the caller declares so that it is masked wherever it stands. The client is closed
    first."""
    client = context.client(instance)
    try:
        data = await get_json(client, rule)
        token = (client.session_value or "").removeprefix("Bearer ")
    except ServiceError as error:
        raise _refused(instance, error) from None
    finally:
        await client.aclose()
    return read_rows(data, KIND, instance, "id"), (token,) if token else ()


def _refused(instance: str, error: ServiceError) -> ServiceError | ToolError:
    """A refused read, said as what it means: NPM answers an account that may not see a list with
    403, and a token it no longer takes with 400 or 401."""
    if error.status == 403:
        return Refused(
            f"{KIND} instance {instance!r}: this account may not read the list (HTTP 403); give "
            "it View permission on proxy hosts, certificates and access lists, and visibility All"
        )
    if error.status in LOGIN.ended_statuses:
        return Refused(
            f"{KIND} instance {instance!r}: NPM refused the session (HTTP {error.status}); it is "
            "dropped, and the next call logs in again"
        )
    return error


def _now() -> datetime:
    return datetime.now(UTC)


def _tokens(tokens: tuple[str, ...]) -> set[masker.Literal]:
    """The login's token, declared a credential: it is masked wherever it stands (R4)."""
    return {masker.Literal(t, masker.Category.CREDENTIAL) for t in tokens}


def _declare(found: set[masker.Literal]) -> masker.Declared:
    return masker.Declared(tuple(sorted(found, key=lambda lit: (lit.value, lit.category))))


# --- npm_status -----------------------------------------------------------------------------------


class Status(ToolOutput):
    instance: str
    version: str | None

    def text(self) -> str:
        return f"{KIND} {self.instance}: version {self.version or 'unknown'}"


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        data = as_app_dict(await get_json(client, "status"), KIND, instance, "status", "version")
    finally:
        await client.aclose()
    return Status(instance=instance, version=_version(data.get("version")))


# --- npm_proxy_hosts ------------------------------------------------------------------------------

_SEARCH: Final = r"^[^\x00-\x1f\x7f]+$"


class HostsInput(OffsetInput):
    narrows = ("search",)
    search: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=_SEARCH,
        description="Only hosts with a domain name that holds this text, in any letter case, as "
        "the name is shown (a name that is masked is searched as its marker). Every character "
        "stands for itself",
    )


Rules = Verdict


class ProxyHost(ToolItem):
    id: int | None
    domain_names: list[str]
    enabled: bool | None
    forward_scheme: Literal["http", "https"] | None
    forward_host: str | None = Field(
        description="The upstream's host name, so you can tell which service a name goes to; "
        "an IP address shows as [REDACTED-IP]. null means it is not shown: it is written with a "
        "login, or is neither a host name nor an address, so it can be neither shown nor masked"
    )
    forward_port: int | None
    ssl_forced: bool | None
    websockets: bool | None = Field(description="Whether websocket upgrades are allowed")
    certificate_id: int | None = Field(description="None if the host has no certificate")
    access_list_id: int | None = Field(description="None if the host has no access list")
    custom_locations: int | None = Field(
        description="How many custom locations the host has; each can forward elsewhere"
    )
    has_advanced_config: bool | None = Field(
        description="Whether it has custom nginx config, which is never returned"
    )
    config_access_rules: Rules = Field(
        description="Whether the host's custom nginx config holds access rules (allow, deny, "
        "auth_basic, auth_request, satisfy; not `allow all` or an `off`): rules, no_rules, or "
        "unknown if it has an include, Lua, njs or Perl, a return of a 4xx or of a variable "
        "(an if block can answer 403), or text MCParr cannot read. A hint that rules exist, "
        "never a statement of who can reach the host"
    )
    location_access_rules: Rules | None = Field(
        description="The same for the host's custom locations, each of which has a config of "
        "its own: rules if any holds some; null if the host has no custom locations"
    )


class NpmPaged(Paged):
    """A list NPM does not page: MCParr reads at most :data:`MAX_ROWS` rows of it."""

    counts_offset_rows = True
    unread: int = Field(
        description="Rows NPM has beyond the first 2,000, which were not read; 0 if all were"
    )

    def reach(self, arguments: ToolInput) -> int | None:
        return self.total - self.unread

    def own_notes(self) -> list[str]:
        return _cut_note(self.unread)


def _unread(rows: list[Any]) -> int:
    return max(0, len(rows) - MAX_ROWS)


def _cut_note(unread: int) -> list[str]:
    return [f"(NPM has {unread} more rows than the 2,000 read)"] if unread else []


class ProxyHosts(NpmPaged):
    items_field = "hosts"

    hosts: list[ProxyHost]
    searched: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="True when a `search` was given: `total` then counts the matching hosts "
        "among the rows read, and a host in rows not read (see `unread`) was not searched",
    )
    hosts_searched: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With `search`: how many hosts were searched, whether they matched or not",
    )

    def reach(self, arguments: ToolInput) -> int | None:
        # A search is matched on the rows read, and every host it found can be paged to.
        return None if self.searched else super().reach(arguments)

    def own_notes(self) -> list[str]:
        if not self.searched:
            return super().own_notes()
        return (
            [
                f"(NPM has {self.unread} more rows than the 2,000 read, which the search did not "
                "look in)"
            ]
            if self.unread
            else []
        )

    def text(self) -> str:
        head = f"{self.returned} of {self.total} proxy hosts"
        if self.searched and self.total == 0:
            # "0 of 0" would read as if NPM had no hosts. The search text is not repeated, so
            # that one matching only something hidden reads as one that matches nowhere.
            head = f"no proxy host matches the search ({self.hosts_searched} searched)"
        lines = [f"{KIND} {self.instance}: {head}"]
        for h in self.hosts:
            state = "on" if h.enabled else "off" if h.enabled is False else "?"
            where = (
                f"{h.forward_scheme}://{h.forward_host}:{h.forward_port}"
                if h.forward_host is not None
                else f"upstream not shown (it holds a login or is not a plain host name), "
                f"{h.forward_scheme} port {h.forward_port}"
            )
            rules = ""
            if h.config_access_rules != NO_RULES:
                rules += f", config access rules: {h.config_access_rules}"
            if h.location_access_rules not in (None, NO_RULES):
                rules += f", location access rules: {h.location_access_rules}"
            lines.append(
                f"{', '.join(h.domain_names)} [{state}] -> {where}, "
                f"certificate {h.certificate_id}, access list {h.access_list_id}{rules}"
            )
        if self.truncated:
            lines.append(f"(showing {self.returned} of {self.total})")
        lines.extend(self.own_notes())
        return "\n".join(lines)


_HOST_NAME: Final = re.compile(
    r"(?:[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?)(?:\.[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}"
    r"[A-Za-z0-9_])?)*\.?"
)


# Runs of numbers joined by dashes or underscores, wherever they stand, a word's last digits too
# (``ec2-192-0-2-5``, ``static192-0-2-5``). Neither pattern can read a character twice, so a long
# name costs time in proportion to its length.
_NUMBERS: Final = re.compile(r"(?<![0-9])[0-9]++(?:[-_][0-9]++){3,}+")
_NUMBER: Final = re.compile(r"[0-9]+")
# A date before other numbers (``2026-12-22-10-30``) is no part of an address.
_DATE: Final = re.compile(
    r"(?:19|20)[0-9]{2}[-_](?:0?[1-9]|1[0-2])[-_](?:0?[1-9]|[12][0-9]|3[01])(?![0-9])"
)
# IPv6 with ``-`` for ``:`` and ``--`` for ``::``, as sslip.io and nip.io take it, also after a
# word (``host2001-db8--5``).
_HEX_GROUPS: Final = re.compile(
    r"(?:(?<![0-9A-Za-z])|(?<=[G-Zg-z])(?=[0-9]))"
    r"(?:[0-9A-Fa-f]{1,4}--?){1,}+(?:[0-9A-Fa-f]{1,4}(?![0-9A-Za-z]))?+"
)
# The eight hexadecimal digits that nip.io takes for an IPv4 address (``app-c0000205.nip.io``), and
# that some providers write in the name of a customer's line (``x-c0000205.dyn.example.net``).
_HEX_LABEL: Final = re.compile(
    r"(?<![0-9A-Za-z])[0-9A-Fa-f]{8}(?=\.(?:(?:nip|sslip)\.io|dyn\.))", re.IGNORECASE
)
_HEX_RUN: Final = re.compile(
    r"(?<![A-Za-z0-9_-])(?:0[xX][0-9A-Fa-f]+|[0-9]+)(?:\.(?:0[xX][0-9A-Fa-f]+|[0-9]+)){3}"
    r"(?![A-Za-z0-9_-])"
)


def address_forms(name: object) -> list[masker.Literal]:
    """The IP addresses a name writes in a way the shape passes miss, each declared
    ``Category.ADDRESS``: so ``[REDACTED]`` now, and #333 step 4's setting can show them.

    - Four numbers of 0 to 255 joined by dashes or underscores, whatever stands before or after
      them (``192-0-2-5.example.com``, ``ec2-192-0-2-5.compute.example``). In a run of more
      numbers, all that can be part of one.
    - The dashed IPv6 form that sslip.io and nip.io take (``2001-db8--5``): groups of up to four
      hexadecimal digits with a ``--`` among them, or eight groups or more.
    - Eight hexadecimal digits before ``.nip.io``, ``.sslip.io`` or ``.dyn.``.
    - Four dotted numbers of which one is written ``0x``, whole (``0xc6.51.100.7``,
      ``192.0.2.0xff``).

    An ``ip-`` before one goes with it. A date (``2026-12-22-10-30``) and three numbers
    (``app-1-2-3``) are none of these. Four small numbers that are a version (``app-1-2-3-4``) can't
    be told from an address, and are hidden.
    """
    if not isinstance(name, str):
        return []
    # As the text that is shown will have them: no invisible character between two digits.
    name = strip_invisible(one_line(name))
    spans = [*_dashed_v4(name), *_dashed_v6(name)]
    spans += [found.span() for found in _HEX_LABEL.finditer(name)]
    spans += [f.span() for f in _HEX_RUN.finditer(name) if "0x" in f.group().lower()]
    found: set[str] = set()
    for start, end in spans:
        found.add(name[start:end])
        if name[max(0, start - 3) : start].lower() == "ip-":
            found.add(name[start - 3 : end])
    return [masker.Literal(value, masker.Category.ADDRESS) for value in sorted(found)]


def _dashed_v4(name: str) -> Iterator[tuple[int, int]]:
    for run in _NUMBERS.finditer(name):
        date = _DATE.match(name, run.start(), run.end())
        numbers = list(_NUMBER.finditer(name, date.end() if date else run.start(), run.end()))
        fits = [len(n.group()) <= 3 and int(n.group()) <= 255 for n in numbers]
        start: int | None = None
        for i in range(len(numbers) - 3):
            if all(fits[i : i + 4]):
                start = i if start is None else start
                if not (i + 4 < len(numbers) and fits[i + 4]):
                    yield numbers[start].start(), numbers[i + 3].end()
                    start = None


def _dashed_v6(name: str) -> Iterator[tuple[int, int]]:
    for run in _HEX_GROUPS.finditer(name):
        written = run.group()
        groups = len(written.replace("--", "-").strip("-").split("-"))
        # A ``--`` in front is a ``::`` too, but for the one of punycode (``xn--``).
        front = name[max(0, run.start() - 4) : run.start()].lower()
        leading = front.endswith("--") and front != "xn--"
        if groups >= 2 and (leading or "--" in written or groups >= 8):
            yield (
                run.start() - (2 if leading else 0),
                run.end() if written.endswith("--") else run.start() + len(written.rstrip("-")),
            )


def _name(value: object) -> str | None:
    """A name NPM gave, or None for one that is not shown."""
    return value if isinstance(value, str) and len(value) <= MAX_NAME else None


def _name_forms(names: object) -> list[masker.Literal]:
    """:func:`address_forms` of each name of a list NPM gave."""
    if not isinstance(names, list):
        return []
    return [lit for name in names[:MAX_NAMES] for lit in address_forms(_name(name))]


def _upstream(value: object, scheme: object) -> tuple[str | None, list[masker.Literal]]:
    """The upstream host to show, and what to declare of it.

    What is declared as what:

    - A host name (``sonarr``, ``nas.example.com``) is shown, fenced as outside text. It is not
      declared, so a domain name that has the same word keeps it.
    - An IP address (IPv4 or IPv6, with or without brackets, or one inside a longer name such as
      ``192.0.2.5.nip.example``) is masked by its shape as ``[REDACTED-IP]``, as PRD R4 says. One
      the shape passes do not find (a decimal number, ``0x`` or zero-padded parts) is declared
      ``Category.ADDRESS``, so it is ``[REDACTED]`` now and the address setting of #333 step 4
      can act on it. Brackets and a path after a ``/`` are dropped.
    - An address written with dashes or ``0x`` inside a name is declared too (see
      :func:`address_forms`), here and in every domain name of the call.
    - Anything that is neither a host name nor an address (a user name and password in it, which
      NPM's pattern allows, white space, other characters) is not shown. A password in it is
      declared ``Category.CREDENTIAL`` through :func:`url_literals`.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_HOST:
        return None, []
    host = value.partition("/")[0]
    if "@" in host:
        scheme_name = scheme if scheme in ("http", "https") else "http"
        return None, list(url_literals(f"{scheme_name}://{value}"))
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if not _is_address(bare) and not (_HOST_NAME.fullmatch(host) and len(host) <= 253):
        return None, []
    # The shape passes hide the forms they know; any other that is a number is declared.
    if _numeric(bare) and masker.mask_text(bare) == bare:
        return bare, [masker.Literal(bare, masker.Category.ADDRESS)]
    return bare, address_forms(bare)


def _is_address(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _numeric(host: str) -> bool:
    """A host that is only numbers (``3232235777``, ``192.0.2.05``, ``0x7f.1``) or an IPv6
    address: a name has a letter beyond the ``0x`` digits."""
    return (
        ":" in host
        or re.fullmatch(r"(?:[0-9]+|0[xX][0-9A-Fa-f]+)(?:\.(?:[0-9]+|0[xX][0-9A-Fa-f]+))*", host)
        is not None
    )


def _hosts(
    rows: list[Any], tokens: tuple[str, ...], limit: int, start: int = 0, search: str | None = None
) -> tuple[list[ProxyHost], int]:
    """The hosts shown, and how many hosts there are to page through: the rows read, or with a
    ``search`` the ones whose shown domain names hold it (see :func:`searchable`), never the raw
    names. Runs in a worker thread: the declaring and the masking are CPU work that no other
    request waits for (#352). Every forward host of every row read is declared, the rows past the
    limit too: its value is masked wherever it stands."""
    wanted = [r for r in rows[:MAX_ROWS] if isinstance(r, dict)]
    found = _tokens(tokens)
    forwards: list[str | None] = []
    for row in wanted:
        check_cancelled()
        shown, more = _upstream(row.get("forward_host"), row.get("forward_scheme"))
        forwards.append(shown)
        found.update(more)
        found.update(_name_forms(row.get("domain_names")))
    declared = _declare(found)
    names: list[list[str]] | None = None
    chosen = list(range(len(wanted)))
    if search is not None:
        # Every row is masked, whatever the text: the work does not tell what matched.
        needle = search.casefold()
        names = []
        for row in wanted:
            check_cancelled()
            names.append(_domains(row, declared))
        chosen = [i for i in chosen if any(needle in searchable(name) for name in names[i])]
    hosts: list[ProxyHost] = []
    budget = Budget()
    for i in chosen[start : start + limit]:
        check_cancelled()
        hosts.append(_host(wanted[i], forwards[i], declared, budget, names[i] if names else None))
    return hosts, len(chosen) if search is not None else len(rows)


def _id(value: object) -> int | None:
    """An id NPM gives: 0 means none."""
    number = whole(value)
    return number if number is not None and number > 0 else None


def _location_rules(locations: object, budget: Budget) -> Verdict | None:
    """The verdict for a host's custom locations together: rules if one holds some, else unknown
    if one can't be read, else no_rules; None for a host with none."""
    if not isinstance(locations, list) or not locations:
        return None
    found: set[str] = set()
    for location in locations:
        if not isinstance(location, dict):
            found.add(UNKNOWN)
        elif location.get("advanced_config") is None:
            found.add(NO_RULES)
        else:
            found.add(budget.rules(location["advanced_config"]))
    return RULES if RULES in found else UNKNOWN if UNKNOWN in found else NO_RULES


def _domains(row: dict[str, Any], declared: masker.Declared) -> list[str]:
    """The domain names of a row as they are shown: masked and fenced."""
    names = row.get("domain_names")
    return [
        shown
        for name in (names[:MAX_NAMES] if isinstance(names, list) else [])
        if (
            shown := text(KIND, "proxy_host.domain", _name(name), max_length=255, declared=declared)
        )
    ]


def _host(
    row: dict[str, Any],
    forward: str | None,
    declared: masker.Declared,
    budget: Budget,
    shown_names: list[str] | None = None,
) -> ProxyHost:
    domains = shown_names if shown_names is not None else _domains(row, declared)
    scheme = row.get("forward_scheme")
    port = whole(row.get("forward_port"))
    locations = row.get("locations")
    config = row.get("advanced_config")
    return ProxyHost(
        id=_id(row.get("id")),
        domain_names=domains,
        enabled=flag(row.get("enabled")),
        forward_scheme=scheme if scheme in ("http", "https") else None,
        forward_host=text(
            KIND, "proxy_host.forward_host", forward, max_length=255, declared=declared
        ),
        forward_port=port if port is not None and 1 <= port <= 65535 else None,
        ssl_forced=flag(row.get("ssl_forced")),
        websockets=flag(row.get("allow_websocket_upgrade")),
        certificate_id=_id(row.get("certificate_id")),
        access_list_id=_id(row.get("access_list_id")),
        custom_locations=len(locations) if isinstance(locations, list) else None,
        has_advanced_config=bool(config.strip()) if isinstance(config, str) else None,
        config_access_rules=NO_RULES if config is None else budget.rules(config),
        location_access_rules=_location_rules(locations, budget),
    )


async def proxy_hosts(context: ToolContext, arguments: HostsInput) -> ProxyHosts:
    instance = choose_instance(context, KIND, arguments.instance)
    rows, tokens = await _list(context, instance, "proxy_hosts")
    hosts, total = await masking(
        POOL, _hosts, rows, tokens, arguments.limit, arguments.offset, arguments.search
    )
    return ProxyHosts(
        instance=instance,
        total=total,
        returned=len(hosts),
        truncated=arguments.offset + len(hosts) < total,
        unread=_unread(rows),
        searched=arguments.search is not None,
        hosts_searched=None
        if arguments.search is None
        else sum(isinstance(row, dict) for row in rows[:MAX_ROWS]),
        hosts=hosts,
    )


# --- npm_certificates -----------------------------------------------------------------------------

# The host lists a certificate row can carry, in the order they are tried, with the rule that asks
# for them: all four (NPM from v2.13.0), then the three of v2.12.3 to v2.12.6, then none.
_KINDS: Final = ("proxy_hosts", "redirection_hosts", "dead_hosts", "streams")
_ASKS: Final = ("certificate_uses", "certificate_uses_v2_12", "certificates")
# NPM answers a relation it doesn't allow with HTTP 500 (see the module's text).
_NOT_ALLOWED: Final = 500
# The longest a certificate and its hosts can be: one element of the answer, read whole.
MAX_CERTIFICATE_CHARS: Final = 32 * 1024 * 1024

Usage = Literal["used", "unused", "unknown"]


class CertificatesInput(OffsetInput):
    narrows = ("only_unused",)
    only_unused: bool = Field(
        default=False,
        description="Only the certificates that no host uses. One whose use could not be read is "
        "not one of them: it is unknown",
    )


class Certificate(ToolItem):
    id: int | None
    nice_name: str | None
    domain_names: list[str]
    provider: str | None = Field(description="letsencrypt, or other for one uploaded")
    expires_on: str | None
    days_until_expiry: int | None = Field(description="Negative once it has expired")
    expired: bool | None
    usage: Usage = Field(
        description="used if a host or stream uses it, unused if none of the four kinds does, "
        "unknown if a kind could not be read and none of the others uses it. Unused is not "
        "advice to delete: a certificate may be kept for a host not set up yet, or by hand"
    )
    proxy_hosts: int | None = Field(
        description="How many proxy hosts use it, switched off ones too; null if not read"
    )
    redirection_hosts: int | None = Field(
        description="How many redirection hosts use it, switched off ones too; null if not read "
        "(NPM before v2.12.3 does not say)"
    )
    dead_hosts: int | None = Field(
        description="How many 404 hosts use it, switched off ones too; null if not read "
        "(NPM before v2.12.3 does not say)"
    )
    streams: int | None = Field(
        description="How many streams use it, switched off ones too; null if not read "
        "(NPM before v2.13.0 does not say)"
    )
    disabled_hosts: int | None = Field(
        description="How many of those hosts and streams are switched off: each still uses the "
        "certificate, and counts. null if no kind was read"
    )


class Certificates(NpmPaged):
    items_field = "certificates"

    certificates: list[Certificate] = Field(description="The soonest to expire first")

    def reach(self, arguments: ToolInput) -> int | None:
        # Only the unused ones are counted then, and all of them were read.
        return None if getattr(arguments, "only_unused", False) else super().reach(arguments)

    unused: int = Field(
        description="How many of the certificates read are unused, whether returned or not"
    )
    unknown: int = Field(
        description="How many of the certificates read have use that could not be told"
    )

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} certificates"]
        for c in self.certificates:
            left = "?" if c.days_until_expiry is None else f"{c.days_until_expiry} days"
            lines.append(
                f"{c.nice_name} ({', '.join(c.domain_names)}): {c.provider}, {left}, {_used(c)}"
            )
        lines.append(f"{self.unused} unused, {self.unknown} with use unknown")
        if self.truncated:
            lines.append(f"(showing {self.returned} of {self.total})")
        lines.extend(_cut_note(self.unread))
        return "\n".join(lines)


def _used(c: Certificate) -> str:
    if c.usage == "unused":
        return "unused"
    counts = [
        f"{n} {label}"
        for n, label in (
            (c.proxy_hosts, "proxy hosts"),
            (c.redirection_hosts, "redirection hosts"),
            (c.dead_hosts, "404 hosts"),
            (c.streams, "streams"),
        )
        if n
    ]
    return ("used by " + ", ".join(counts)) if c.usage == "used" else "use unknown"


def _expiry(value: object) -> datetime | None:
    iso = when(value)
    return datetime.fromisoformat(iso.replace("Z", "+00:00")) if iso is not None else None


def _use(counts: Mapping[str, int | None]) -> Usage:
    """used if any kind has a host, unused only if every kind was read and has none, else
    unknown: a kind NPM did not answer for says nothing."""
    if any(n for n in counts.values() if n):
        return "used"
    return "unused" if all(n == 0 for n in counts.values()) else "unknown"


def _kept(row: dict[str, Any]) -> dict[str, Any]:
    """What of a certificate and its hosts is kept as it arrives: the fields the tool shows, how
    many hosts of each kind and how many of them are off. Nothing else of a host is kept, so the
    memory of a call is a row for each certificate, however large its hosts' config is."""
    names = row.get("domain_names")
    counts: dict[str, int | None] = {}
    off: int | None = None
    for kind in _KINDS:
        hosts = row.get(kind)
        counts[kind] = len(hosts) if isinstance(hosts, list) else None
        if isinstance(hosts, list):
            off = (off or 0) + sum(
                1 for h in hosts if isinstance(h, dict) and flag(h.get("enabled")) is False
            )
    provider, expires = row.get("provider"), row.get("expires_on")
    return {
        "id": row.get("id") if whole(row.get("id")) is not None else None,
        "nice_name": _name(row.get("nice_name")),
        "domain_names": [_name(n) for n in names[:MAX_NAMES]] if isinstance(names, list) else [],
        "provider": provider if isinstance(provider, str) and len(provider) <= MAX_NAME else None,
        "expires_on": expires if isinstance(expires, str) and len(expires) <= 40 else None,
        "counts": counts,
        "off": off,
    }


def _certificate(
    row: dict[str, Any], now: datetime, declared: masker.Declared
) -> tuple[datetime | None, Certificate]:
    ends = _expiry(row.get("expires_on"))
    counts: Mapping[str, int | None] = row["counts"]
    return ends, Certificate(
        id=_id(row.get("id")),
        nice_name=text(
            KIND, "certificate.nice_name", _name(row.get("nice_name")), declared=declared
        ),
        domain_names=[
            shown
            for name in row["domain_names"]
            if (
                shown := text(
                    KIND, "certificate.domain", _name(name), max_length=255, declared=declared
                )
            )
        ],
        provider=word(row.get("provider")),
        expires_on=when(row.get("expires_on")),
        days_until_expiry=(
            math.floor((ends - now).total_seconds() / 86_400) if ends is not None else None
        ),
        expired=ends <= now if ends is not None else None,
        usage=_use(counts),
        proxy_hosts=counts["proxy_hosts"],
        redirection_hosts=counts["redirection_hosts"],
        dead_hosts=counts["dead_hosts"],
        streams=counts["streams"],
        disabled_hosts=row["off"],
    )


def _certificates(
    rows: list[dict[str, Any]], tokens: tuple[str, ...], now: datetime
) -> list[tuple[datetime | None, Certificate]]:
    forms = _tokens(tokens)
    for row in rows:
        forms.update(_name_forms(row["domain_names"]), address_forms(row["nice_name"]))
    declared = _declare(forms)
    found = []
    for row in rows:
        check_cancelled()
        found.append(_certificate(row, now, declared))
    found.sort(key=lambda pair: (pair[0] is None, pair[0] or now, pair[1].id or 0))
    return found


async def _attempt(
    client: ServiceClient, rule: str
) -> tuple[list[dict[str, Any]], int, tuple[str, ...]]:
    kept: list[dict[str, Any]] = []
    seen = readable = 0

    def take(element: Any) -> None:
        nonlocal seen, readable
        seen += 1
        readable += isinstance(element, dict) and "id" in element
        if seen <= MAX_ROWS and isinstance(element, dict):
            kept.append(_kept(element))

    await client.send_each(rule, take, max_element_chars=MAX_CERTIFICATE_CHARS)
    if seen and not readable:  # not one row of the app's: never "no certificates" (#540)
        raise unexpected(client.kind, client.instance)
    left_out.note(seen - readable)
    token = (client.session_value or "").removeprefix("Bearer ")
    return kept, seen, (token,) if token else ()


async def _read_certificates(
    context: ToolContext, instance: str
) -> tuple[list[dict[str, Any]], int, tuple[str, ...]]:
    """The certificates, each reduced to what :func:`_kept` keeps, how many NPM listed in all, and
    the login's token. Asks for the four host lists, and for fewer when NPM answers HTTP 500 to
    a list it doesn't allow (an older NPM): the same list again, with less."""
    client = context.client(instance)
    try:
        for rule in _ASKS[:-1]:
            try:
                return await _attempt(client, rule)
            except ServiceError as error:
                if error.status != _NOT_ALLOWED:
                    raise _refused(instance, error) from None
        return await _attempt(client, _ASKS[-1])
    except ServiceError as error:
        raise _refused(instance, error) from None
    finally:
        await client.aclose()


async def certificates(context: ToolContext, arguments: CertificatesInput) -> Certificates:
    instance = choose_instance(context, KIND, arguments.instance)
    rows, seen, tokens = await _read_certificates(context, instance)
    found = await masking(POOL, _certificates, rows, tokens, _now())
    unused = sum(1 for _, c in found if c.usage == "unused")
    unknown = sum(1 for _, c in found if c.usage == "unknown")
    matching = [c for _, c in found if c.usage == "unused" or not arguments.only_unused]
    shown = matching[arguments.offset : arguments.offset + arguments.limit]
    return Certificates(
        instance=instance,
        total=len(matching) if arguments.only_unused else seen,
        returned=len(shown),
        truncated=arguments.offset + len(shown)
        < (len(matching) if arguments.only_unused else seen),
        unread=max(0, seen - MAX_ROWS),
        certificates=shown,
        unused=unused,
        unknown=unknown,
    )


# --- npm_access_lists -----------------------------------------------------------------------------


class AccessList(ToolItem):
    id: int | None
    name: str | None
    satisfy_any: bool | None = Field(
        description="True if a visitor needs only one of the user logins and the client rules"
    )
    pass_auth: bool | None = Field(description="Whether the login is passed on to the upstream")
    auth_users: int | None = Field(description="How many user logins the list has; never who")
    client_rules: int | None = Field(description="How many allow or deny rules; never their ranges")


class AccessLists(NpmPaged):
    items_field = "access_lists"

    access_lists: list[AccessList]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} access lists"]
        for a in self.access_lists:
            lines.append(
                f"{a.name}: {a.auth_users} users, {a.client_rules} client rules, "
                f"{'any' if a.satisfy_any else 'all'} must pass"
            )
        lines.extend(_cut_note(self.unread))
        return "\n".join(lines)


def _access_list(row: dict[str, Any], declared: masker.Declared) -> AccessList:
    items, clients = row.get("items"), row.get("clients")
    return AccessList(
        id=_id(row.get("id")),
        name=text(KIND, "access_list.name", _name(row.get("name")), declared=declared),
        satisfy_any=flag(row.get("satisfy_any")),
        pass_auth=flag(row.get("pass_auth")),
        auth_users=len(items) if isinstance(items, list) else None,
        client_rules=len(clients) if isinstance(clients, list) else None,
    )


def _access_lists(rows: list[Any], tokens: tuple[str, ...]) -> list[AccessList]:
    forms = _tokens(tokens)
    for row in rows[:MAX_ROWS]:
        if isinstance(row, dict):
            forms.update(address_forms(_name(row.get("name"))))
    declared = _declare(forms)
    found = []
    for row in rows[:MAX_ROWS]:
        check_cancelled()
        if isinstance(row, dict):
            found.append(_access_list(row, declared))
    return found


async def access_lists(context: ToolContext, arguments: OffsetInput) -> AccessLists:
    instance = choose_instance(context, KIND, arguments.instance)
    rows, tokens = await _list(context, instance, "access_lists")
    found = await masking(POOL, _access_lists, rows, tokens)
    shown = found[arguments.offset : arguments.offset + arguments.limit]
    return AccessLists(
        instance=instance,
        total=len(rows),
        returned=len(shown),
        truncated=arguments.offset + len(shown) < len(rows),
        unread=_unread(rows),
        access_lists=shown,
    )


TOOLS: Final = (
    ToolSpec(
        name="npm_status",
        title="Nginx Proxy Manager status",
        description="Whether Nginx Proxy Manager answers, and its version.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("status",),
    ),
    ToolSpec(
        name="npm_proxy_hosts",
        title="Nginx Proxy Manager proxy hosts",
        description=(
            "Proxy hosts, by domain name: each one's domain names, whether it is on, the "
            "scheme and port it forwards to, whether SSL is forced and websockets are allowed, "
            "its certificate id and access list id, how many custom locations it has, and "
            "whether it has custom nginx config, and whether that config and its custom locations' "
            "configs hold access rules (allow, deny, auth_basic, auth_request, satisfy): rules, "
            'no_rules or unknown, for "which hosts have access rules?". Only a hint that rules '
            "exist, never who can reach the host. An optional `search` keeps the hosts with a "
            "domain name that holds the text. The upstream's host name shows and an IP address is "
            "masked. To find when a host's certificate expires, join its certificate id to the "
            "id from npm_certificates. Never the custom config, a location's upstream or an "
            "owner."
        ),
        service=KIND,
        input_model=HostsInput,
        output_model=ProxyHosts,
        run=proxy_hosts,
        requests=("proxy_hosts",),
    ),
    ToolSpec(
        name="npm_certificates",
        title="Nginx Proxy Manager certificates",
        description=(
            "Certificates, the soonest to expire first: id, name, domain names, provider "
            "(letsencrypt or other), expiry time and days until it. The time can be hours off if "
            'NPM runs in a time zone other than UTC. Also whether each is still used, for "which '
            'certificates can go?": how many proxy hosts, redirection hosts, 404 hosts and '
            "streams use it (switched off ones too, as they still use it) and `usage`: used, "
            "unused or unknown (a kind an older NPM can't list is unknown, never unused). "
            "`only_unused` keeps the unused ones. It can't see a custom nginx config that names "
            "a certificate's files. Never a certificate, a key "
            "or a DNS provider's credentials. Join its id to a proxy host's certificate id from "
            "npm_proxy_hosts."
        ),
        service=KIND,
        input_model=CertificatesInput,
        output_model=Certificates,
        run=certificates,
        requests=_ASKS,
    ),
    ToolSpec(
        name="npm_access_lists",
        title="Nginx Proxy Manager access lists",
        description=(
            "Access lists: id, name, whether one check is enough, whether the login is passed "
            "on, and how many user logins and client rules each has. Never a user name, "
            "password or address."
        ),
        service=KIND,
        input_model=OffsetInput,
        output_model=AccessLists,
        run=access_lists,
        requests=("access_lists",),
    ),
)

NPM: Final = ServiceKind(
    values=frozenset({ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME}),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("status",),
    tools=TOOLS,
    login=LOGIN,
)
