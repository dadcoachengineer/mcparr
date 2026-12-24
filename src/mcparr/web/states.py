"""The state of each instance, for Home and Instances (#460, #462).

One route serves both pages from the probes ``stack_health`` sends (:func:`probe_instance`), so
the two cannot disagree and the pages send none of their own. The answer is kept for
:data:`CACHE_SECONDS` and shared: askers who come while a run is under way wait for that run, and
Refresh asks anew. Nothing runs unless someone asks, a request waits at most :data:`WAIT_SECONDS`
(an app that is slower is shown as ``checking`` and the page asks again), and the run goes on
without the request that began it. A login an app rejected is withheld by the same gate as every
tool call, so it is not sent again here (R1).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import re
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Final

import anyio

from mcparr import reasons
from mcparr.config import Instance, Tools
from mcparr.kinds.base import ServiceKind
from mcparr.safety.masker import mask_for_log
from mcparr.setup_gaps import setup_gaps
from mcparr.tools.registry import ToolContext
from mcparr.tools.stack import ProbeResult, Reported, probe_instance, reported_by
from mcparr.web.instances import KIND_GROUPS, KIND_LABELS, KindLabel, app_name, shown_name

CACHE_SECONDS: Final = 60.0
# How long one request waits for the run before it answers with what has come in.
WAIT_SECONDS: Final = 3.0
# A Refresh joins a run that began less than this long ago, so a double click sends one run.
JOIN_SECONDS: Final = 5.0

_log = logging.getLogger("mcparr.web")


type Signature = tuple[tuple[str, str, str | None, bool, str], ...]

# Keyed, so that what a run is remembered by is not a plain hash of a credential. It lives only in
# this process and is never written or shown.
_KEY: Final = secrets.token_bytes(32)


def _digest(*parts: str) -> str:
    mac = hmac.new(_KEY, digestmod=hashlib.sha256)
    for part in parts:
        mac.update(part.encode("utf-8", "surrogatepass"))
        mac.update(b"\0")
    return mac.hexdigest()


@dataclass(frozen=True)
class Row:
    instance: str
    kind: str
    state: str
    version: str | None = None
    detail: str | None = None
    ms: int | None = None
    # What the app says about itself (#450), as ``stack_health`` reads it; None where it keeps no
    # such list or is not ``ok``.
    reported: Reported | None = None
    # The instance's friendly name as a page shows it (masked), or None (#468).
    label: str | None = None

    def reports(self) -> dict[str, bool | int] | None:
        """How many warnings and errors the app reports in all, as ``stack_health`` counts them
        (not only the ones listed); None where it keeps no list or is not ``ok``."""
        found = self.reported
        if found is None:
            return None
        return {"read": found.read, "errors": found.errors, "warnings": found.warnings}

    def warnings(self) -> list[dict[str, str | None]]:
        """This app's own warnings as the page lists them: text only, masked as ``stack_health``
        masks it, at most as many as it shows, and one line for the rest or for a list that could
        not be read (the app is then not fully checked, never healthy)."""
        found = self.reported
        if found is None:
            return []
        base: dict[str, str | None] = {"instance": self.instance, "see": found.see}
        if not found.read:
            return [
                {
                    **base,
                    "check": "its own warnings",
                    "severity": "warning",
                    "message": "Its own warnings could not be read, so it is not fully checked.",
                }
            ]
        rows: list[dict[str, str | None]] = [
            {
                **base,
                "check": item.source or "unnamed",
                "severity": item.level,
                "message": unfenced(item.message or ""),
            }
            for item in found.items
        ]
        if found.more:
            rows.append(
                {
                    **base,
                    "check": "more",
                    "severity": "warning",
                    "message": f"and {found.more} more",
                    "more": str(found.more),
                }
            )
        return rows

    def view(self) -> dict[str, Any]:
        label = KIND_LABELS.get(self.kind, KindLabel(self.kind, "Other"))
        return {
            "instance": self.instance,
            "label": self.label,
            "kind": self.kind,
            "app": app_name(self.kind),
            "icon": label.icon,
            "group": label.group,
            "group_rank": KIND_GROUPS.index(label.group),
            "state": self.state,
            "version": self.version,
            "detail": self.detail,
            "ms": self.ms,
            "reports": self.reports(),
        }


_FENCE = re.compile(r"<<untrusted:[A-Za-z0-9_.-]+>>(.*?)<</>>", re.DOTALL)


def unfenced(text: str) -> str:
    """An app's text without the fence that tells an assistant it is data: the page shows it as
    text, never as markup, and the fence only adds noise there."""
    inner = _FENCE.sub(r"\1", text).strip()
    # The fence escapes angle brackets so a text cannot forge it; the page shows text, and React
    # writes it as text, so they are shown as they were written.
    return inner.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _word(result: ProbeResult) -> str:
    """The page's word for a probe's state: a refused login is its own."""
    if result.state == "error" and result.reason == reasons.REFUSED:
        return "refused"
    if result.state == "file_source":
        return "files"
    return result.state


@dataclass
class _Run:
    started: float
    signature: Signature
    order: list[Instance]
    rows: dict[str, Row] = field(default_factory=dict)
    finished: float | None = None
    finished_at: float | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)


class StateBoard:
    """The kept answer and the run that makes the next one."""

    def __init__(
        self,
        instances: Callable[[], Sequence[Instance]],
        kinds: Mapping[str, ServiceKind],
        context: Callable[[], ToolContext],
        *,
        masking: Callable[[], AbstractContextManager[object]] = contextlib.nullcontext,
        clock: Callable[[], float] = time.monotonic,
        cache_seconds: float = CACHE_SECONDS,
        wait_seconds: float = WAIT_SECONDS,
        tools: Callable[[], Tools] = Tools,
        held: Callable[[], Mapping[str, frozenset[str]]] = dict,
    ) -> None:
        self._instances = instances
        self._kinds = kinds
        self._context = context
        # What a text from an app is read under: the settings a tool call of the stack reads under.
        self._masking = masking
        self._clock = clock
        self._cache = cache_seconds
        self._wait = wait_seconds
        # The tool allowlist, for the setup notes (#479).
        self._tools = tools
        # The values each instance holds now, whatever their source, to tell a changed credential.
        self._held = held
        self._run: _Run | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def _signature(self, instances: Sequence[Instance]) -> Signature:
        """What a run was made for: an instance's name, kind, address and switch, and a keyed
        digest of everything else a probe reads: its options, where each credential part comes
        from (a variable, a file and its key) and the values it holds now. A change of any of them
        asks anew; none of it is kept in the clear."""
        held = self._held()
        return tuple(
            (
                i.name,
                i.kind,
                i.url,
                i.enabled,
                _digest(
                    i.model_dump_json(exclude={"name", "kind", "url", "enabled"}),
                    *sorted(held.get(i.name, frozenset())),
                ),
            )
            for i in instances
        )

    def _wanted(self, refresh: bool, instances: Sequence[Instance]) -> bool:
        """Whether this ask begins a run."""
        run = self._run
        if run is None:
            return True
        age = self._clock() - run.started
        if run.signature != self._signature(instances):
            return run.finished is not None or age >= JOIN_SECONDS
        if run.finished is None:
            return refresh and age >= JOIN_SECONDS
        return refresh or self._clock() - run.finished >= self._cache

    async def read(self, *, refresh: bool = False) -> dict[str, Any]:
        instances = list(self._instances())
        if self._wanted(refresh, instances):
            self._begin(instances)
        run = self._run
        assert run is not None  # noqa: S101 - _begin set it
        with anyio.move_on_after(self._wait):
            await run.done.wait()
        return self._view(run)

    def _begin(self, instances: list[Instance]) -> None:
        run = _Run(self._clock(), self._signature(instances), instances)
        self._run = run
        task = asyncio.get_running_loop().create_task(self._execute(run))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _execute(self, run: _Run) -> None:
        context = self._context()

        async def one(instance: Instance) -> None:
            begun = self._clock()
            try:
                kind = self._kinds[instance.kind]
                # The same read as stack_health's (list included), one run for both pages.
                result = await probe_instance(context, instance, kind, warnings=True)
                with self._masking():
                    reported = reported_by(instance.name, kind, result)
            except Exception:  # noqa: BLE001 - one odd instance must not hide the others
                _log.exception("the state of instance %s could not be read", instance.name)
                result = ProbeResult("error", detail="unexpected response", reason=reasons.INTERNAL)
                reported = None
            took = round((self._clock() - begun) * 1000)
            probed = result.state in {"ok", "unreachable", "error"}
            detail = result.detail if result.state != "not_confirmed" else None
            run.rows[instance.name] = Row(
                instance.name,
                instance.kind,
                _word(result),
                result.version,
                mask_for_log(detail) if detail else None,
                took if probed else None,
                reported,
                shown_name(instance),
            )

        try:
            async with anyio.create_task_group() as group:
                for instance in run.order:
                    group.start_soon(one, instance)
        finally:
            run.finished = self._clock()
            run.finished_at = time.time()
            run.done.set()

    def _view(self, run: _Run) -> dict[str, Any]:
        rows = [
            run.rows.get(i.name) or Row(i.name, i.kind, "checking", label=shown_name(i))
            for i in run.order
        ]
        return {
            "complete": run.done.is_set(),
            "checked_at": run.finished_at,
            "instances": [row.view() for row in rows],
            "warnings": [w for row in rows for w in row.warnings()],
            # Where an instance works but a tool cannot yet, for want of an option (#479): from the
            # configuration alone, no request, and no state or warning of the app.
            "setup": [
                {"instance": g.instance, "tool": g.tool, "option": g.option, "message": g.message}
                for g in setup_gaps(run.order, self._kinds, self._tools())
            ],
        }
