"""Tools that span the stack. ``stack_health``: every instance's state and MCParr's own messages."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import anyio

from mcparr import __version__
from mcparr.config import Instance
from mcparr.health import HealthMessage
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.outbound.client import ServiceError
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety.redact import redact
from mcparr.tools.registry import (
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

_log = logging.getLogger("mcparr.tools.stack")

PROBE_DEADLINE_SECONDS = 15.0

type State = Literal["ok", "unreachable", "error", "not_confirmed", "disabled", "file_source"]


class InstanceHealth(ToolItem):
    instance: str
    kind: str
    state: State
    version: str | None = None
    detail: str | None = None


class Message(ToolItem):
    severity: Literal["warning", "error"]
    message: str


class StackHealth(ToolOutput):
    mcparr_version: str
    instances: list[InstanceHealth]
    messages: list[Message]

    def text(self) -> str:
        healthy = sum(1 for i in self.instances if i.state in {"ok", "file_source"})
        lines = [
            f"{healthy} of {len(self.instances)} instances healthy; "
            f"{len(self.messages)} health messages"
        ]
        for item in self.instances:
            version = f" {item.version}" if item.version else ""
            detail = f" ({item.detail})" if item.detail else ""
            lines.append(f"{item.kind} {item.instance}: {item.state}{version}{detail}")
        lines.extend(f"{m.severity}: {m.message}" for m in self.messages)
        return "\n".join(lines)


class NoArguments(ToolInput):
    pass


@dataclass(frozen=True)
class StackSources:
    """What ``stack_health`` reads besides the tool context: instances, kinds, health messages."""

    instances: Callable[[], Sequence[Instance]]
    kinds: Mapping[str, ServiceKind]
    messages: Callable[[], list[HealthMessage]]


async def _probe(context: ToolContext, instance: Instance, kind: ServiceKind) -> InstanceHealth:
    base = {"instance": instance.name, "kind": instance.kind}
    if not instance.enabled:
        return InstanceHealth(**base, state="disabled")
    if kind.probe is None:
        return InstanceHealth(**base, state="file_source")
    try:
        client = context.client(instance.name)
    except ToolError as error:
        return InstanceHealth(**base, state="not_confirmed", detail=str(error))
    result: Probe | None = None
    detail: str | None = None
    state: State = "ok"
    try:
        with anyio.move_on_after(PROBE_DEADLINE_SECONDS):
            result = await kind.probe(client)
        if result is None:
            state, detail = "unreachable", "timed out"
    except ServiceError as error:
        state = "error" if error.status is not None else "unreachable"
        detail = error.reason if error.status is None else f"{error.reason} (HTTP {error.status})"
    except (RequestNotAllowed, ValueError):
        state, detail = "error", "unexpected response"
    except Exception:  # noqa: BLE001 - one odd instance must not hide the others
        _log.exception("stack_health: probe of %s failed", instance.name)
        state, detail = "error", "unexpected response"
    finally:
        await client.aclose()
    version = clean_version(result.version) if result is not None else None
    return InstanceHealth(**base, state=state, version=version, detail=detail)


def stack_health_tool(sources: StackSources) -> ToolSpec:
    async def run(context: ToolContext, _: NoArguments) -> StackHealth:
        instances = list(sources.instances())
        results: list[InstanceHealth | None] = [None] * len(instances)

        async def one(index: int, instance: Instance) -> None:
            results[index] = await _probe(context, instance, sources.kinds[instance.kind])

        async with anyio.create_task_group() as group:
            for index, instance in enumerate(instances):
                group.start_soon(one, index, instance)
        messages = [
            Message(
                severity="error" if m.severity == "error" else "warning",
                message=redact(m.message),
            )
            for m in sources.messages()
        ]
        return StackHealth(
            mcparr_version=__version__,
            instances=[r for r in results if r is not None],
            messages=messages,
        )

    return ToolSpec(
        name="stack_health",
        title="Stack health",
        description=(
            "Every configured instance: reachable or not, its version, and MCParr's own health "
            "messages. Sends each instance only its status request."
        ),
        service="stack",
        input_model=NoArguments,
        output_model=StackHealth,
        run=run,
    )
