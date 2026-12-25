"""MouseHole (PRD sections 4 and 5): the stored result and time of its last update, never a new one.

MouseHole (``src/backend/app.ts`` and ``src/backend/handlers``, branch ``master``, commit fa71fc8,
read 2026-12-16) keeps its seedbox address up to date at its tracker. Both requests here read its
state file and send nothing to the tracker, and neither needs a credential:

- ``GET /health``: the status of the last contact, "a pure read of the last contact";
- ``GET /metrics``: the same status, and the time of that contact, in the Prometheus text format.

``POST /updates`` (which contacts the tracker), ``PUT /cookie``, ``POST /login`` and ``GET /state``
(which needs a login) are not on the list.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Final

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    as_app_dict,
    choose_instance,
    get_json,
    unexpected,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools.registry import ToolContext, ToolOutput, ToolSpec

KIND: Final = "mousehole"

# ``CONTACT_STATUSES`` in src/shared/public-state.ts.
STATUSES: Final = frozenset({"ok", "throttled", "rejected", "unreachable", "no-cookie", "pending"})
# The gauges src/backend/handlers/metrics.ts writes: one line
# per status, 1 for the current one, and the contact's Unix time.
_RESULT: Final = re.compile(r'mousehole_last_[a-z]+_contact\{result="([a-z-]{1,20})"\} 1')
_TIME: Final = re.compile(
    r"mousehole_last_[a-z]+_contact_timestamp_seconds ([0-9]{1,10}(?:\.[0-9]{1,9})?)"
)

SCHEMA: Final = KindSchema(
    name=KIND, credential_parts=frozenset(), required_parts=frozenset(), options=NoOptions
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("health", "GET", "/health"),
        RequestRule("metrics", "GET", "/metrics"),
    ),
)


async def probe(client: ServiceClient) -> Probe:
    as_app_dict(
        await get_json(client, "health"),
        KIND,
        client.instance,
        "lastMamContactResult",
        "ok",
        "isOnline",
    )
    return Probe(version=None)


class Status(ToolOutput):
    instance: str
    result: str | None
    last_contact: str | None

    def text(self) -> str:
        at = f" at {self.last_contact}" if self.last_contact else ""
        return f"{KIND} {self.instance}: last update {self.result or 'unknown'}{at}"


def _time(seconds: str) -> str:
    """Seconds since 1970, at most ten digits (before 2286), as ISO 8601 in UTC."""
    return datetime.fromtimestamp(float(seconds), tz=UTC).isoformat().replace("+00:00", "Z")


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        response = await client.send("metrics")
    finally:
        await client.aclose()
    try:
        lines = response.content.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        raise unexpected(KIND, instance) from None
    if not any("mousehole_" in line for line in lines):
        raise unexpected(KIND, instance)  # not MouseHole's metrics (its own always name it)
    results = {m.group(1) for line in lines if (m := _RESULT.fullmatch(line))} & STATUSES
    times = [m.group(1) for line in lines if (m := _TIME.fullmatch(line))]
    return Status(
        instance=instance,
        result=next(iter(results)) if len(results) == 1 else None,
        last_contact=_time(times[0]) if len(times) == 1 else None,
    )


TOOLS: Final = (
    ToolSpec(
        name="mousehole_status",
        title="MouseHole status",
        description=(
            "The result and time of MouseHole's last seedbox address update, as it stored them. "
            "No update is started."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("metrics",),
    ),
)

MOUSEHOLE: Final = ServiceKind(
    values=frozenset(),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("health",),
    tools=TOOLS,
)
