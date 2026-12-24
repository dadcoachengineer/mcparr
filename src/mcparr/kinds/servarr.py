"""What Sonarr and Radarr share (and Prowlarr's status): the v3 API's credential, status and health.

Each app takes its API key in the ``X-Api-Key`` header; none has a read-only key, so the key MCParr
holds could write, and only the request list keeps it to reads (PRD R1, R2). ``/system/status``
reports build information and ``/health`` the results of the app's last health checks
(``HealthCheckService.Results()``, which runs no check).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from mcparr.config import KindSchema
from mcparr.kinds.base import AppWarning, Probe, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    as_dict,
    as_list,
    choose_instance,
    get_json,
    message,
    when,
    word,
)
from mcparr.outbound.client import ServiceClient
from mcparr.tools.registry import ToolContext, ToolItem, ToolOutput

MAX_STATUS_MESSAGES: Final = 5


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


def schema(kind: str) -> KindSchema:
    return KindSchema(
        name=kind,
        credential_parts=frozenset({"api_key"}),
        required_parts=frozenset({"api_key"}),
        options=NoOptions,
    )


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-Api-Key": credentials["api_key"]}


async def probe(client: ServiceClient) -> Probe:
    data = await get_json(client, "status")
    return Probe(version=data.get("version") if isinstance(data, dict) else None)


async def read_warnings(client: ServiceClient) -> list[AppWarning]:
    """The app's health list for ``stack_health`` (#450): the results of its last checks, no new
    check. Only ``error`` is an error; ``warning``, ``notice`` and a type this does not know are
    warnings, and ``ok`` is nothing."""
    checks = as_list(await get_json(client, "health"), client.kind, client.instance)
    found: list[AppWarning] = []
    for check in checks:
        if not isinstance(check, dict) or check.get("type") == "ok":
            continue
        level: Literal["warning", "error"] = "error" if check.get("type") == "error" else "warning"
        source, text = check.get("source"), check.get("message")
        found.append(
            AppWarning(
                level,
                source if isinstance(source, str) else None,
                text if isinstance(text, str) else None,
            )
        )
    return found


class HealthIssue(ToolItem):
    source: str | None
    type: str | None
    message: str | None


class Status(ToolOutput):
    instance: str
    version: str | None
    branch: str | None
    start_time: str | None
    health: list[HealthIssue]

    def text(self) -> str:
        lines = [
            f"{self.instance}: version {self.version or 'unknown'}, "
            f"{len(self.health)} health issues"
        ]
        lines.extend(f"{h.type or 'issue'}: {h.message or ''}" for h in self.health)
        return "\n".join(lines)


async def read_status(context: ToolContext, kind: str, arguments: InstanceInput) -> Status:
    """The ``status`` and ``health`` requests, projected: no paths, URL base or auth method."""
    instance = choose_instance(context, kind, arguments.instance)
    client = context.client(instance)
    try:
        system = as_dict(await get_json(client, "status"), kind, instance)
        checks = as_list(await get_json(client, "health"), kind, instance)
    finally:
        await client.aclose()
    return Status(
        instance=instance,
        version=clean_version(system.get("version")),
        branch=word(system.get("branch")),
        start_time=when(system.get("startTime")),
        health=[
            HealthIssue(
                source=word(check.get("source"), max_length=80),
                type=word(check.get("type")),
                message=message(kind, "health.message", check.get("message")),
            )
            for check in checks
            if isinstance(check, dict)
        ],
    )


def status_messages(kind: str, value: object) -> list[str]:
    """A queue item's status messages, each redacted and fenced, at most five."""
    out: list[str] = []
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict):
            continue
        lines = entry.get("messages")
        for line in lines if isinstance(lines, list) else []:
            projected = message(kind, "queue.message", line)
            if projected is not None and len(out) < MAX_STATUS_MESSAGES:
                out.append(projected)
    return out


def quality(value: object) -> str | None:
    """The quality name of a queue or history record (``quality.quality.name``)."""
    if isinstance(value, dict) and isinstance(value.get("quality"), dict):
        return word(value["quality"].get("name"), max_length=60)
    return None
