"""What a service kind provides: its config schema, its R1 request list, its tools and its probe.

Steps 5 to 10 of the build order each add kinds; the skeleton has none, so ``stack_health`` and the
registry are tested against a fake kind.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from pydantic import BaseModel

from mcparr.config import KindSchema
from mcparr.outbound.client import ServiceClient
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


type ProbeFunction = Callable[[ServiceClient], Awaitable[Probe]]
type HeaderFunction = Callable[[Mapping[str, str]], Mapping[str, str]]
type PathFunction = Callable[[BaseModel], Sequence[Path]]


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
    # The interface's Test button checks them.
    paths: PathFunction | None = None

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
        for tool in self.tools:
            if tool.service != self.schema.name:
                raise ValueError(f"{tool.name}: belongs to {tool.service}, not {self.schema.name}")

    @property
    def name(self) -> str:
        return self.schema.name

    @property
    def rule_names(self) -> frozenset[str]:
        if self.request_list is None:
            return frozenset()
        return frozenset(rule.name for rule in self.request_list.rules)
