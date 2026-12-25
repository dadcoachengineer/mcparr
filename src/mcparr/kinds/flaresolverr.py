"""FlareSolverr (PRD sections 4 and 5): whether it is up, and nothing else.

FlareSolverr (``src/flaresolverr.py`` and ``src/flaresolverr_service.py``, branch ``master``,
commit cc2224b, read 2026-12-16) has no credential. ``GET /health`` answers ``{"status": "ok"}``
from a constant. ``POST /v1`` runs a browser request to a URL it is given, so it is never on the
list. Neither is ``GET /``: it reports the version, but it can start a browser to learn its user
agent, so FlareSolverr's version is not reported.
"""

from __future__ import annotations

from typing import Final

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    as_app_dict,
    choose_instance,
    get_json,
    read,
    word,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools.registry import ToolContext, ToolOutput, ToolSpec

KIND: Final = "flaresolverr"

SCHEMA: Final = KindSchema(
    name=KIND, credential_parts=frozenset(), required_parts=frozenset(), options=NoOptions
)

REQUESTS: Final = RequestList(kind=KIND, rules=(RequestRule("health", "GET", "/health"),))


async def probe(client: ServiceClient) -> Probe:
    as_app_dict(await get_json(client, "health"), KIND, client.instance, "status")
    return Probe(version=None)


class Health(ToolOutput):
    instance: str
    status: str | None

    def text(self) -> str:
        return f"{KIND} {self.instance}: {self.status or 'unknown'}"


async def health(context: ToolContext, arguments: InstanceInput) -> Health:
    instance = choose_instance(context, KIND, arguments.instance)
    data = as_app_dict(await read(context, instance, "health"), KIND, instance, "status")
    return Health(instance=instance, status=word(data.get("status")))


TOOLS: Final = (
    ToolSpec(
        name="flaresolverr_health",
        title="FlareSolverr health",
        description="Whether FlareSolverr answers its health check. It is never asked to solve.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Health,
        run=health,
        requests=("health",),
    ),
)

FLARESOLVERR: Final = ServiceKind(
    values=frozenset(),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("health",),
    tools=TOOLS,
)
