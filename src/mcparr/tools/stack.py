"""Tools that span the stack. ``stack_health``: every instance's state and MCParr's own messages."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Final, Literal

import anyio

from mcparr import __version__, reasons
from mcparr.config import Instance
from mcparr.files import read_in_thread
from mcparr.health import Health, HealthMessage, Severity
from mcparr.installed import installed_version
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.outbound.client import (
    LoginConfiguration,
    LoginPaused,
    LoginWithheld,
    ServiceClient,
    ServiceError,
)
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety.masker import mask_text
from mcparr.safety.redact import REDACTED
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
INSTALL_READ_SECONDS = 2.0
# Held while a read of the installed version runs, an abandoned one included (#315).
_install_read = threading.Lock()
# The health message that says the MCParr installed on disk is not the one running (#319).
INSTALL_HEALTH_KEY: Final = "install"


class _Busy(Enum):
    """Another read of the installed version was still running, so none was made."""

    BUSY = "busy"


BUSY: Final = _Busy.BUSY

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
    installed_version: str | None = None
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
    """What ``stack_health`` reads besides the tool context: instances, kinds, health messages, and
    the MCParr version installed on disk now."""

    instances: Callable[[], Sequence[Instance]]
    kinds: Mapping[str, ServiceKind]
    messages: Callable[[], list[HealthMessage]]
    installed_version: Callable[[], str | None] = installed_version


@dataclass(frozen=True)
class ProbeResult:
    state: State
    version: str | None = None
    detail: str | None = None
    # Why the probe failed, one word of mcparr.reasons.REASONS; None where it did not (#421).
    reason: str | None = None


async def run_probe(kind: ServiceKind, client: ServiceClient, name: str) -> ProbeResult:
    """Send ``kind``'s probe through ``client`` and close it; any failure is a result, not raised.

    Used by ``stack_health`` and the interface's Test button, so both behave the same.
    """
    if kind.probe is None:
        await client.aclose()
        return ProbeResult("error", detail="this kind is read from files", reason=reasons.INTERNAL)
    result: Probe | None = None
    detail: str | None = None
    state: State = "ok"
    reason: str | None = None
    try:
        with anyio.move_on_after(PROBE_DEADLINE_SECONDS):
            result = await kind.probe(client)
        if result is None:
            state, detail, reason = "unreachable", "timed out", reasons.TIMED_OUT
    except ServiceError as error:
        # A withheld or paused login, or an account that cannot log in as it is, is a known state
        # of the instance, not a failure to reach it.
        known = error.status is not None or isinstance(
            error, LoginWithheld | LoginPaused | LoginConfiguration
        )
        state = "error" if known else "unreachable"
        detail = error.reason if error.status is None else f"{error.reason} (HTTP {error.status})"
        reason = error.code
    except (RequestNotAllowed, ValueError):
        state, detail, reason = "error", "unexpected response", reasons.INTERNAL
    except Exception:  # noqa: BLE001 - one odd instance must not hide the others
        _log.exception("probe of %s failed", name)
        state, detail, reason = "error", "unexpected response", reasons.INTERNAL
    finally:
        with anyio.CancelScope(shield=True):
            await client.aclose()
    version = clean_version(result.version) if result is not None else None
    if result is not None and result.problem is not None:
        state, detail, reason = "error", result.problem, result.reason or reasons.INTERNAL
    elif result is not None and result.note is not None:
        detail = result.note
    return ProbeResult(state, version, detail, reason)


async def probe_instance(
    context: ToolContext, instance: Instance, kind: ServiceKind
) -> ProbeResult:
    """One instance's state, as ``stack_health`` reports it, with the reason a probe failed.

    A switched-off instance and one read from files send nothing, and an instance whose address is
    not confirmed, or whose login was rejected before, sends no credential (R1)."""
    if not instance.enabled:
        return ProbeResult("disabled")
    if kind.probe is None:
        return ProbeResult("file_source")
    try:
        client = context.client(instance.name)
    except ToolError as error:
        return ProbeResult("not_confirmed", detail=str(error), reason=reasons.NOT_CONFIRMED)
    return await run_probe(kind, client, instance.name)


async def _probe(context: ToolContext, instance: Instance, kind: ServiceKind) -> InstanceHealth:
    base = {"instance": instance.name, "kind": instance.kind}
    result = await probe_instance(context, instance, kind)
    return InstanceHealth(**base, state=result.state, version=result.version, detail=result.detail)


async def _installed(read: Callable[[], str | None]) -> str | _Busy | None:
    """The installed version, or None if it can't be read in time or isn't a version. The read runs
    in a worker thread, abandoned after ``INSTALL_READ_SECONDS``, so a hung disk holds neither this
    call nor the event loop. While a read is still running, abandoned or not, no other starts and
    this gives ``BUSY``, so ``stack_health`` and ``check_install`` together never hold more than one
    of the file reads the tools share. This check never fails its caller (R6), and the value is kept
    to a version's form, though it is MCParr's own."""
    if not _install_read.acquire(blocking=False):
        return BUSY
    # Whichever comes first frees the flag: the read when it ends, or this call if it never began.
    claim = threading.Lock()

    def guarded() -> str | None:
        if not claim.acquire(blocking=False):
            return None
        try:
            return read()
        finally:
            _install_read.release()

    value: str | None = None
    try:
        with anyio.move_on_after(INSTALL_READ_SECONDS):
            value = await read_in_thread(guarded)
    except OSError as error:
        _log.warning("the installed MCParr version could not be read (%s)", type(error).__name__)
        return None
    except Exception:  # noqa: BLE001 - an unreadable install must not hide the instances
        _log.exception("reading the installed MCParr version failed")
        return None
    finally:
        if claim.acquire(blocking=False):
            _install_read.release()
    return clean_version(value)


def stale_message(running: str, installed: str) -> str:
    return (
        f"MCParr {running} is running, but {installed} is installed: restart MCParr, or reconnect "
        "the MCP client that started it"
    )


async def check_install(health: Health, read: Callable[[], str | None] = installed_version) -> None:
    """Set the ``install`` health message when the MCParr installed on disk is not the one running,
    as ``stack_health`` says it, and clear it when they match or the install can't be read, which
    is unknown, not stale (#319). It reads as ``stack_health`` does, under the same flag; while
    another read is still running, it makes none and the message stands."""
    installed = await _installed(read)
    if installed is BUSY:
        return
    if installed is None or installed == __version__:
        health.clear(INSTALL_HEALTH_KEY)
    else:
        health.set(INSTALL_HEALTH_KEY, Severity.WARNING, stale_message(__version__, installed))


def stack_health_tool(sources: StackSources) -> ToolSpec:
    async def run(context: ToolContext, _: NoArguments) -> StackHealth:
        instances = list(sources.instances())
        results: list[InstanceHealth | None] = [None] * len(instances)

        async def one(index: int, instance: Instance) -> None:
            results[index] = await _probe(context, instance, sources.kinds[instance.kind])

        async with anyio.create_task_group() as group:
            for index, instance in enumerate(instances):
                group.start_soon(one, index, instance)
        held = sources.messages()
        installed = await _installed(sources.installed_version)
        # This call's own read says whether the install is stale; while another read runs, it
        # makes none, and the health message the last check set stands (#319).
        first = [m for m in held if m.key == INSTALL_HEALTH_KEY]
        if installed is BUSY:
            installed = None
        elif installed is not None and installed != __version__:
            stale = stale_message(__version__, installed)
            first = [HealthMessage(INSTALL_HEALTH_KEY, Severity.WARNING, stale)]
        else:
            first = []
        messages = [
            Message(
                severity="error" if m.severity == "error" else "warning",
                message=mask_text(m.message, lines=True) or REDACTED,
            )
            for m in first + [m for m in held if m.key != INSTALL_HEALTH_KEY]
        ]
        return StackHealth(
            mcparr_version=__version__,
            installed_version=installed,
            instances=[r for r in results if r is not None],
            messages=messages,
        )

    return ToolSpec(
        name="stack_health",
        title="Stack health",
        description=(
            "Every configured instance: reachable or not, its version, MCParr's own health "
            "messages, and whether the MCParr installed on disk is the one running. Sends each "
            "instance only its status request. installed_version is null when the install can't "
            "be read, or was not read on this call because another read was in progress."
        ),
        service="stack",
        input_model=NoArguments,
        output_model=StackHealth,
        run=run,
    )
