"""What a service kind provides: its config schema, its R1 request list, its tools and its probe.

Steps 5 to 10 of the build order each add kinds; the skeleton has none, so ``stack_health`` and the
registry are tested against a fake kind.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel

from mcparr.config import KindSchema
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import DEFAULT_MAX_RESPONSE_BYTES, ServiceClient
from mcparr.outbound.login import LoginForm, SessionHandshake
from mcparr.outbound.rules import RequestList
from mcparr.tools.registry import ToolSpec

_VERSION: Final = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,39}")


def clean_version(value: object) -> str | None:
    """A version string as a service reports it, or None if it does not look like one."""
    if isinstance(value, str) and _VERSION.fullmatch(value):
        return value
    return None


@dataclass(frozen=True)
class Probe:
    """What ``stack_health`` learns from one instance's status request."""

    version: str | None
    # A reason the instance is not fine although it answered, in one sentence: Test shows it as
    # an error. ``note`` is a remark on an instance that is fine.
    problem: str | None = None
    note: str | None = None
    # The word for ``problem`` from mcparr.reasons.REASONS, set where the kind judges it (#421).
    reason: str | None = None


@dataclass(frozen=True)
class AppWarning:
    """One warning or error an app reports about itself, as the app wrote it: raw text, which
    ``stack_health`` masks, fences and cuts. ``level`` is ``"warning"`` or ``"error"``."""

    level: Literal["warning", "error"]
    source: str | None
    text: str | None


@dataclass(frozen=True)
class ToolNeed:
    """An option of an instance that one of its kind's tools cannot work without, though the
    instance itself does (#479). ``given`` says whether the instance's validated options have it.
    A tool that is switched off needs none, so ``setup_gaps`` leaves it out."""

    tool: str
    option: str
    given: Callable[[BaseModel], bool]


@dataclass(frozen=True)
class Choice:
    """One name an option can be chosen from, and what the app says of it that the interface uses
    to group the names: ``image`` and ``service`` only help to tell a media service from another,
    and are never shown. ``running`` is False for one that is stopped."""

    name: str
    image: str | None = None
    service: str | None = None
    running: bool = True


@dataclass(frozen=True)
class ChoiceList:
    """The names an option that is a list of names can be chosen from (#503): what ``tool`` reads
    with its ``request`` of the app, and how ``names`` takes them from the answer. The interface
    shows them as checkboxes. It sends only the request the tool already sends, so the app's
    permissions are as they are."""

    tool: str
    request: str
    names: Callable[[object], list[Choice]]


type ProbeFunction = Callable[[ServiceClient], Awaitable[Probe]]
# Reads the app's stored list of its own warnings (never starts a check). It may send only the
# requests in ``warning_requests``.
type WarningsFunction = Callable[[ServiceClient], Awaitable[Sequence[AppWarning]]]


@dataclass(frozen=True)
class Place:
    """Where an app keeps its media, and how much room is left there: a root folder's path and
    its free bytes, as the app wrote them. ``stack_health`` keeps only a keyed code of the path
    and the free bytes (#537); a path is never kept or shown."""

    path: str
    free: int


# The most containers a snapshot keeps: a longer list is not kept at all, since a part of one
# would read as removals.
MAX_ROSTER: Final = 500


@dataclass(frozen=True)
class Listed:
    """One container of an app's whole list: its name and the id it was made with. A snapshot keeps
    a keyed code of each, never either of them (#623)."""

    name: str
    ident: str


# Reads the whole list of the app's containers, or None where it can't be sure that it is whole.
type RosterFunction = Callable[[ServiceClient], Awaitable[Sequence[Listed] | None]]


# Reads the places of the app (its root folders), with the requests in ``place_requests``.
type PlacesFunction = Callable[[ServiceClient], Awaitable[Sequence[Place]]]
type HeaderFunction = Callable[[Mapping[str, str]], Mapping[str, str]]
type PathFunction = Callable[[BaseModel], Sequence[Path]]


class Folder(Path):
    """A path a kind reads as a folder, which the Test button checks is one (#72)."""


def no_headers(_: Mapping[str, str]) -> Mapping[str, str]:
    return {}


@dataclass(frozen=True)
class ServiceKind:
    """One kind of service.

    ``probe`` can send only the requests named in ``probe_requests``, because the client it gets
    holds only those rules.
    """

    schema: KindSchema
    request_list: RequestList | None
    probe: ProbeFunction | None
    headers: HeaderFunction = no_headers
    tools: tuple[ToolSpec, ...] = field(default=())
    probe_requests: tuple[str, ...] = ()
    # For a kind read from files: the paths, from an instance's options, that must be readable.
    # The interface's Test button checks them, and that each :class:`Folder` is a folder.
    paths: PathFunction | None = None
    # For a kind that logs in before it reads (qBittorrent): its login, on its request list. Every
    # client of an instance of the kind holds the login rule as well as its own (R1).
    login: LoginForm | None = None
    # For a kind whose API refuses a request until it carries a session id that the refusal offers
    # (Transmission's 409): the client takes the id and repeats the request once.
    handshake: SessionHandshake | None = None
    # For a kind whose credential goes in a form body (SABnzbd's ``apikey``), as ``headers`` gives
    # a header: the field values from the credential parts. A field must be on the request list's
    # ``auth_body``, and only a rule that says so carries it; no tool code sees the key.
    body_credentials: HeaderFunction = no_headers
    # The largest answer a client of the kind reads whole: lower for a kind whose answers cost
    # many times their size to parse.
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    # The kinds of value a setting can show or mask in this kind's results (#333), rated from its
    # fields and docs/services.md. Never the credential, which no setting can show.
    values: frozenset[ValueKind] = frozenset()
    # For an app that keeps a list of its own health warnings: how ``stack_health`` reads it (#450),
    # the rules it sends (on the request list, and sent by ``stack_health`` only, never by Test),
    # and the tool that shows the whole list.
    warnings: WarningsFunction | None = None
    warning_requests: tuple[str, ...] = ()
    warnings_tool: str | None = None
    # For an app that tells how much room is left where it keeps its media: how a snapshot reads
    # it (#537), and the rules it sends, on the request list and sent by no other call.
    places: PlacesFunction | None = None
    place_requests: tuple[str, ...] = ()
    # For an app that lists containers: how a snapshot reads the whole list (#623), the rules it
    # sends, and the tool that lists them, which switched off stops the read.
    roster: RosterFunction | None = None
    roster_requests: tuple[str, ...] = ()
    roster_tool: str | None = None
    # The options a tool of the kind cannot work without (#479): ``stack_health`` says which
    # are missing, beside a state that stays what it was.
    needs: tuple[ToolNeed, ...] = ()
    # The options that are lists of names the app can list (#503), by option name.
    choices: Mapping[str, ChoiceList] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.request_list is not None and self.request_list.kind != self.schema.name:
            raise ValueError(f"{self.schema.name}: request list is for {self.request_list.kind}")
        if self.schema.url_required != (self.request_list is not None):
            raise ValueError(
                f"{self.schema.name}: a kind with a URL has a request list, and only it"
            )
        if (self.probe is None) != (not self.probe_requests):
            raise ValueError(f"{self.schema.name}: a probe names its requests, and only a probe")
        if not set(self.probe_requests) <= self.rule_names:
            raise ValueError(f"{self.schema.name}: probe requests are not on the request list")
        if (self.warnings is None) != (not self.warning_requests) or (self.warnings is None) != (
            self.warnings_tool is None
        ):
            raise ValueError(
                f"{self.schema.name}: warnings, their requests and their tool come together"
            )
        if self.warnings is not None and self.probe is None:
            raise ValueError(f"{self.schema.name}: warnings are read beside a probe")
        if not set(self.warning_requests) <= self.rule_names:
            raise ValueError(f"{self.schema.name}: warning requests are not on the request list")
        if self.warnings_tool is not None and self.warnings_tool not in {
            tool.name for tool in self.tools
        }:
            raise ValueError(f"{self.schema.name}: {self.warnings_tool} is not one of its tools")
        if (self.places is None) != (not self.place_requests):
            raise ValueError(f"{self.schema.name}: places and their requests come together")
        if not set(self.place_requests) <= self.rule_names:
            raise ValueError(f"{self.schema.name}: place requests are not on the request list")
        if (self.roster is None) != (not self.roster_requests) or (self.roster is None) != (
            self.roster_tool is None
        ):
            raise ValueError(f"{self.schema.name}: a roster, its requests and its tool go together")
        if not set(self.roster_requests) <= self.rule_names:
            raise ValueError(f"{self.schema.name}: roster requests are not on the request list")
        for option, listing in self.choices.items():
            if option not in self.schema.options.model_fields:
                raise ValueError(f"{self.schema.name}: {option} is not one of its options")
            if listing.request not in self.rule_names:
                raise ValueError(f"{self.schema.name}: {option}'s request is not on its list")
            if listing.tool not in {tool.name for tool in self.tools}:
                raise ValueError(f"{self.schema.name}: {listing.tool} is not one of its tools")
        if self.login is not None and self.login.rule not in self.rule_names:
            raise ValueError(f"{self.schema.name}: the login request is not on the request list")
        if self.request_list is None and (
            self.handshake or self.body_credentials is not no_headers
        ):
            raise ValueError(f"{self.schema.name}: a kind read from files has no request to sign")
        if (
            self.handshake is not None
            and self.handshake.header.lower() in self._credential_headers()
        ):
            raise ValueError(
                f"{self.schema.name}: the handshake header is one of the credential headers"
            )
        if ValueKind.CREDENTIAL in self.values:
            raise ValueError(
                f"{self.schema.name}: a credential can never be shown, so it is no setting"
            )
        for need in self.needs:
            if need.tool not in {tool.name for tool in self.tools}:
                raise ValueError(f"{self.schema.name}: {need.tool} is not one of its tools")
            if need.option not in self.schema.options.model_fields:
                raise ValueError(f"{self.schema.name}: {need.option} is not one of its options")
        for tool in self.tools:
            if tool.service != self.schema.name:
                raise ValueError(f"{tool.name}: belongs to {tool.service}, not {self.schema.name}")

    def _credential_headers(self) -> set[str]:
        """The names, in lower case, of the headers the kind sends for its credential when an
        instance gives every part of it. A session id sent in one would replace the credential
        or be replaced by it."""
        parts = {part: "x" for part in self.schema.credential_parts}
        try:
            return {name.lower() for name in self.headers(parts)}
        except (KeyError, ValueError, TypeError):
            return set()

    @property
    def name(self) -> str:
        return self.schema.name

    def narrowed(self, rules: Iterable[str]) -> RequestList:
        """The request list holding only ``rules``, and the login if the kind has one."""
        if self.request_list is None:
            raise ValueError(f"{self.schema.name}: a kind read from files has no request list")
        keep = set(rules) | ({self.login.rule} if self.login is not None else set())
        return dataclasses.replace(
            self.request_list,
            rules=tuple(rule for rule in self.request_list.rules if rule.name in keep),
        )

    @property
    def rule_names(self) -> frozenset[str]:
        if self.request_list is None:
            return frozenset()
        return frozenset(rule.name for rule in self.request_list.rules)
