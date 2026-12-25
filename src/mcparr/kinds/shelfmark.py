"""Shelfmark (PRD sections 4 and 5): its counters, with its read-only API key.

Grounded in Shelfmark ``v1.8.0`` (``calibrain/shelfmark``, MIT; read for facts, no code taken).
Shelfmark has two static keys (``docs/api-access.md``, ``shelfmark/core/auth_middleware.py``): an
admin key, which can do anything, and a read-only key (``SHELFMARK_API_KEY_READONLY``), which
Shelfmark itself lets reach one endpoint, ``GET /api/stats``, and nothing else of those that
need a credential (its middleware checks no key at ``/api/health`` or under ``/api/auth/``:
``auth_middleware.py`` lines 50-52 and 84-111 at ``v1.8.0``). MCParr is given
the read-only key, sent in the ``X-Api-Key`` header, or no key when Shelfmark's authentication is
off (it then checks none).

- ``GET /api/stats`` (``shelfmark/core/stats_routes.py``, ``shelfmark/core/stats.py``) counts rows
  of Shelfmark's request and download history tables, on a read-only database connection, with no
  titles or user names: the probe, and ``shelfmark_stats``. Shelfmark reports no version to this
  key.

No title is read, by choice: MCParr holds only the read-only key. With authentication on,
Shelfmark's only other credentials are a user's sign-in and the admin key, which Shelfmark's
documentation calls root-equivalent: an admin can set a script the server runs. Of the endpoints
with titles, the download lists (``GET /api/activity/snapshot`` and ``GET /api/status``) also write
delivery states to Shelfmark's database as they answer, and can reopen a failed request; others,
such as ``GET /api/queue/order``, read only (PRD section 5).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    as_app_dict,
    choose_instance,
    get_json,
    read,
    when,
    whole,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools.registry import ToolContext, ToolItem, ToolOutput, ToolSpec

KIND: Final = "shelfmark"

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"api_key"}),
    required_parts=frozenset(),
    options=NoOptions,
)

REQUESTS: Final = RequestList(kind=KIND, rules=(RequestRule("stats", "GET", "/api/stats"),))


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    key = credentials.get("api_key")
    return {"X-Api-Key": key} if key else {}


# What Shelfmark's stats answer always has; an object with none of them is not Shelfmark's.
STATS_KEYS: Final = ("added", "queue", "requests", "errors", "generated_at")


async def probe(client: ServiceClient) -> Probe:
    as_app_dict(
        await get_json(client, "stats"),
        KIND,
        client.instance,
        *STATS_KEYS,
    )
    return Probe(version=None)


class Added(ToolItem):
    ebook_7d: int | None
    audiobook_7d: int | None
    total_7d: int | None = Field(description="Of every format, other than ebook and audiobook too")
    ebook_30d: int | None
    audiobook_30d: int | None
    total_30d: int | None


class Queue(ToolItem):
    active: int | None = Field(description="Downloads Shelfmark records as under way")
    awaiting_pickup: int | None = Field(
        description="Pending requests not yet handed to the download queue"
    )
    queued: int | None = Field(description="Requests whose download is queued")


class Requests(ToolItem):
    pending: int | None
    delivered: int | None
    failed: int | None
    cancelled: int | None
    rejected: int | None


class Stats(ToolOutput):
    instance: str
    generated_at: str | None = Field(description="When Shelfmark counted, in UTC")
    added: Added = Field(description="Downloads completed in the last 7 and 30 days, by format")
    queue: Queue
    requests: Requests = Field(description="Requests by status or delivery outcome")
    failed_7d: int | None = Field(description="Downloads that failed in the last 7 days")

    def text(self) -> str:
        a, q, r = self.added, self.queue, self.requests
        return (
            f"{KIND} {self.instance}: added {a.total_7d} in 7 days, {a.total_30d} in 30 "
            f"({a.ebook_30d} ebooks, {a.audiobook_30d} audiobooks); queue {q.active} active, "
            f"{q.queued} queued, {q.awaiting_pickup} awaiting pickup; requests {r.pending} "
            f"pending, {r.delivered} delivered, {r.failed} failed, {r.cancelled} cancelled, "
            f"{r.rejected} rejected; {self.failed_7d} failed downloads in 7 days"
        )


def _count(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and found >= 0 else None


def _counts[T: ToolItem](model: type[T], value: object) -> T:
    group: dict[str, Any] = value if isinstance(value, dict) else {}
    return model(**{name: _count(group.get(name)) for name in model.model_fields})


async def stats(context: ToolContext, arguments: InstanceInput) -> Stats:
    instance = choose_instance(context, KIND, arguments.instance)
    data = as_app_dict(await read(context, instance, "stats"), KIND, instance, *STATS_KEYS)
    errors = data.get("errors")
    return Stats(
        instance=instance,
        generated_at=when(data.get("generated_at")),
        added=_counts(Added, data.get("added")),
        queue=_counts(Queue, data.get("queue")),
        requests=_counts(Requests, data.get("requests")),
        failed_7d=_count(errors.get("failed_7d")) if isinstance(errors, dict) else None,
    )


TOOLS: Final = (
    ToolSpec(
        name="shelfmark_stats",
        title="Shelfmark stats",
        description="Shelfmark's counters: books downloaded in the last 7 and 30 days by format, "
        "the download queue, requests by outcome, and failed downloads in the last 7 days. "
        "Counts only: Shelfmark's read-only key reaches no list of titles.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Stats,
        run=stats,
        requests=("stats",),
    ),
)

SHELFMARK: Final = ServiceKind(
    values=frozenset(),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("stats",),
    headers=headers,
    tools=TOOLS,
)
