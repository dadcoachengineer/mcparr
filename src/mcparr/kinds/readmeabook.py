"""ReadMeABook (PRD sections 4 and 5): its stored audiobook and ebook requests.

Grounded in ReadMeABook ``v1.4.0`` (``kikootwo/ReadMeABook``, AGPL-3.0: read for facts only, no
code taken). An API token (``rmab_...``) goes in an ``Authorization: Bearer`` header
(``src/lib/middleware/auth.ts``). A token is not read-only: ReadMeABook lets one call a short list
of endpoints, writes among them (``POST /api/requests``, which starts a search, and its cancel), so
only MCParr's request list keeps it to reads. An admin-role token sees every user's requests; a
user-role token sees its own.

- ``GET /api/version`` reads ReadMeABook's environment and needs no token: the version, in the
  probe. ``GET /api/health`` is not used: its error answer quotes the database's error.
- ``GET /api/requests`` (``src/app/api/requests/route.ts``) lists stored requests, newest first,
  from ReadMeABook's database alone, with counts by status group: the probe's test of the token
  (``take=1``), and ``readmeabook_requests``. ``take`` (at most 100), ``status`` and ``type``,
  from closed lists, and ``cursor`` are the only parameters sent. The route has no ``skip``: it
  pages by cursor (``findMany`` with ``cursor: {id}`` and ``skip: 1``, ``orderBy`` of the creation
  time, newest first), the answer's ``nextCursor`` is the id of the last request of a page and is
  null on the last, and the ``counts`` are of the whole list with the type and status group set,
  whatever the page. A cursor is only a position in a read. Checking a token also records when it
  was last used, in ReadMeABook's own database.

Nothing that reaches Audible (``/api/audiobooks/*``, ``/api/authors/*``), Prowlarr or a download
client (``/api/admin/downloads/active``) is used.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any, Final, Self

from pydantic import Field

from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    as_app_dict,
    as_dict,
    as_list,
    asin,
    choose_instance,
    fold,
    get_json,
    read,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import schema
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools.registry import ToolContext, ToolItem, ToolSpec

KIND: Final = "readmeabook"

SCHEMA: Final = schema(KIND)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("version", "GET", "/api/version"),
        RequestRule(
            "requests",
            "GET",
            "/api/requests",
            free_query=frozenset({"take", "status", "type", "cursor"}),
        ),
    ),
)

# ReadMeABook's own cap on ``take``.
MAX_REQUESTS: Final = 100

_UUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TYPES: Final = ("audiobook", "ebook")


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"Authorization": f"Bearer {credentials['api_key']}"}


async def probe(client: ServiceClient) -> Probe:
    version = as_app_dict(
        await get_json(client, "version"), KIND, client.instance, "fullVersion", "version"
    )
    as_app_dict(
        await get_json(client, "requests", query={"take": 1}),
        KIND,
        client.instance,
        "requests",
        "success",
    )
    found = version.get("fullVersion")
    return Probe(version=clean_version(found) if found != "unknown" else None)


class Group(StrEnum):
    """ReadMeABook's status groups (``STATUS_GROUPS`` in ``route.ts``)."""

    ACTIVE = "active"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class BookType(StrEnum):
    AUDIOBOOK = "audiobook"
    EBOOK = "ebook"


class RequestsInput(InstanceInput):
    pages_by = "cursor"
    narrows = ("status", "type")
    status: Group | None = Field(
        default=None,
        description="Which requests: active (pending, searching, downloading or processing); "
        "waiting (for a search, an import, approval or a release); completed (downloaded or "
        "available); failed; or cancelled (cancelled or denied). Left out, all of them",
    )
    type: BookType | None = Field(default=None, description="Only audiobooks or only ebooks")
    limit: Annotated[
        int,
        Field(ge=1, le=MAX_REQUESTS, description=f"Most requests to return (1 to {MAX_REQUESTS})"),
    ] = 50
    cursor: str | None = Field(
        default=None,
        pattern=_UUID.pattern,
        max_length=36,
        description="The next_cursor of the last answer, to read the requests after it",
    )


class Request(ToolItem):
    request_id: str | None
    type: str | None = Field(description="audiobook or ebook")
    status: str | None = Field(
        description="pending, awaiting_approval, denied, searching, downloading, processing, "
        "downloaded, available, failed, cancelled, awaiting_search, awaiting_import, "
        "awaiting_release or warn"
    )
    progress: int | None = Field(description="Percent, 0 to 100")
    title: str | None
    author: str | None
    created: str | None
    updated: str | None
    completed: str | None


class Counts(ToolItem):
    all: int | None
    active: int | None
    waiting: int | None
    completed: int | None
    failed: int | None
    cancelled: int | None


class Requests(Paged):
    items_field = "requests"

    def first(self, count: int) -> Self:
        # What was cut off is not what next_cursor leads to, so no cursor is given.
        return super().first(count).model_copy(update={"next_cursor": None})

    requests: list[Request]
    next_cursor: str | None = Field(
        default=None, description="Pass as cursor to read the page after this one; null on the last"
    )
    counts: Counts = Field(
        description="Requests by status group, of the type asked for, whatever the status asked for"
    )

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} requests"]
        for r in self.requests:
            lines.append(
                f"{r.created or '?'}: {r.type} {r.title or '?'} by {r.author or '?'} ({r.status})"
            )
        return "\n".join(lines)


def _count(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and found >= 0 else None


def _request(item: dict[str, Any]) -> Request:
    book = item.get("audiobook")
    book = book if isinstance(book, dict) else {}
    request_id = item.get("id")
    kind = item.get("type")
    progress = whole(item.get("progress"))
    return Request(
        request_id=request_id
        if isinstance(request_id, str) and _UUID.fullmatch(request_id)
        else None,
        type=kind if kind in _TYPES else None,
        status=word(item.get("status")),
        progress=progress if progress is not None and 0 <= progress <= 100 else None,
        title=text(KIND, "request.title", book.get("title")),
        author=text(KIND, "request.author", book.get("author")),
        created=when(item.get("createdAt")),
        updated=when(item.get("updatedAt")),
        completed=when(item.get("completedAt")),
    )


async def requests(context: ToolContext, arguments: RequestsInput) -> Requests:
    instance = choose_instance(context, KIND, arguments.instance)
    query: dict[str, str | int] = {"take": arguments.limit}
    if arguments.status is not None:
        query["status"] = arguments.status.value
    if arguments.type is not None:
        query["type"] = arguments.type.value
    if arguments.cursor is not None:
        query["cursor"] = arguments.cursor
    data = as_dict(await read(context, instance, "requests", query=query), KIND, instance)
    items = as_list(data.get("requests"), KIND, instance)
    found = [_request(item) for item in items[: arguments.limit] if isinstance(item, dict)]
    counted = data.get("counts")
    counted = counted if isinstance(counted, dict) else {}
    counts = Counts(**{name: _count(counted.get(name)) for name in Counts.model_fields})
    group = arguments.status.value if arguments.status is not None else "all"
    reported = getattr(counts, group)
    total = max(reported if reported is not None else 0, len(found))
    after = data.get("nextCursor")
    # The cursor is the id of the page's last request. One that is no id, or that comes with no
    # request (a cursor the app no longer knows), leads nowhere: then nothing follows.
    usable = isinstance(after, str) and _UUID.fullmatch(after) is not None and bool(found)
    next_cursor = after if usable and isinstance(after, str) else None
    return Requests(
        instance=instance,
        total=total,
        returned=len(found),
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        requests=found,
        counts=counts,
    )


class FoundRequest(Request):
    """A request ``stack_find`` found, with the ASIN of its book as ReadMeABook stores it."""

    asin: str | None


async def find_titles(
    context: ToolContext, instance: str, wanted: str, limit: int
) -> tuple[list[FoundRequest], bool]:
    """Requests among the newest ReadMeABook returns (its cap) whose book's title holds
    ``wanted``, and whether there may be more: there were, or a full page left older requests
    unread."""
    folded = fold(wanted)
    data = as_dict(
        await read(context, instance, "requests", query={"take": MAX_REQUESTS}), KIND, instance
    )
    found = []
    items = as_list(data.get("requests"), KIND, instance)
    for item in items[:MAX_REQUESTS]:
        book = item.get("audiobook") if isinstance(item, dict) else None
        title = book.get("title") if isinstance(book, dict) else None
        if (
            isinstance(item, dict)
            and isinstance(book, dict)
            and isinstance(title, str)
            and folded in fold(title)
        ):
            found.append(
                FoundRequest(**_request(item).model_dump(), asin=asin(book.get("audibleAsin")))
            )
    return found[:limit], len(found) > limit or len(items) >= MAX_REQUESTS


TOOLS: Final = (
    ToolSpec(
        name="readmeabook_requests",
        title="ReadMeABook requests",
        description="Audiobook and ebook requests stored in ReadMeABook, newest first: each "
        "one's type, status, progress, title, author and times, with counts by status group. "
        "Requesters are not named. Nothing is looked up at Audible.",
        service=KIND,
        input_model=RequestsInput,
        output_model=Requests,
        run=requests,
        requests=("requests",),
    ),
)

READMEABOOK: Final = ServiceKind(
    values=frozenset({ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME}),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("version", "requests"),
    headers=headers,
    tools=TOOLS,
)
