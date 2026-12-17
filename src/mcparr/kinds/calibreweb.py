"""Calibre-Web and Calibre-Web Automated (PRD sections 4 and 5): its catalogue, through OPDS.

Grounded in Calibre-Web ``0.6.28`` (``janeczku/calibre-web``) and Calibre-Web Automated ``v4.0.8``
(``crocodilestick/Calibre-Web-Automated``), both GPL-3.0: read for facts only, no code taken. OPDS
takes HTTP Basic authentication (``cps/usermanagement.py``); a user with no download right is
enough. Calibre-Web limits its OPDS routes to three requests a minute for each user name, and
clears the count on each successful login, so a real user (not the anonymous Guest, whose count is
never cleared) is needed.

- ``GET /opds/stats`` (``cps/opds.py``) counts books, authors, tags and series in Calibre's
  database: the probe, ``calibreweb_stats``, and the total of ``calibreweb_recent``. No OPDS route
  reports Calibre-Web's version, and its ``/stats`` page needs a browser login.
- ``GET /opds/new`` with no parameter is the first page of the most recently added books (as many
  as Calibre-Web's books-per-page setting, 60 by default): ``calibreweb_recent``.
- ``GET /opds/search`` with only ``query`` matches the books in Calibre's own database that the
  user may see (by title, author, tag, series and other fields, with SQLite), asks no external
  provider, and returns the matches in one feed: ``calibreweb_find``.

Not used: ``/opds/download/...``, which records the download in Calibre-Web's own database, and
``/opds/hot``, which can delete download records as it answers; covers, which Calibre-Web
Automated renders and caches on request; ``/opds/search/<term>``, which reads ``RAW_URI``, a WSGI
server variable that not every server sets; the metadata search, which asks external providers;
and the updater, which asks GitHub.

A feed is parsed with ``defusedxml``, refusing any DTD, entity or external reference. A book's
comment text, tags, series, ratings, custom columns and links are never returned.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from typing import Annotated, Final
from xml.etree.ElementTree import Element, ParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring
from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    PagedInput,
    as_dict,
    choose_instance,
    get_json,
    read,
    text,
    when,
    whole,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools.registry import (
    FREE_TEXT,
    MAX_STRING_LENGTH,
    ToolContext,
    ToolError,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "calibreweb"

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"username", "password"}),
    required_parts=frozenset({"username", "password"}),
    options=NoOptions,
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("stats", "GET", "/opds/stats"),
        RequestRule("recent", "GET", "/opds/new"),
        RequestRule("search", "GET", "/opds/search", free_query=frozenset({"query"})),
    ),
)

MAX_AUTHORS: Final = 10

_ATOM: Final = "{http://www.w3.org/2005/Atom}"
_ACQUISITION: Final = "http://opds-spec.org/acquisition"
_UUID: Final = re.compile(
    r"urn:uuid:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)
# ``/opds/download/<book id>/<format>/``, after any URL prefix Calibre-Web is served under.
_DOWNLOAD: Final = re.compile(
    r"(?:/[^/?#]+)*/opds/download/([0-9]{1,10})/([a-z0-9][a-z0-9_-]{0,15})/"
)
_STATS: Final = ("books", "authors", "categories", "series")


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    pair = f"{credentials['username']}:{credentials['password']}".encode()
    return {"Authorization": f"Basic {base64.b64encode(pair).decode('ascii')}"}


async def probe(client: ServiceClient) -> Probe:
    as_dict(await get_json(client, "stats"), KIND, client.instance)
    return Probe(version=None)


# --- calibreweb_stats


class Stats(ToolOutput):
    instance: str
    books: int | None
    authors: int | None
    categories: int | None = Field(description="Tags")
    series: int | None

    def text(self) -> str:
        return (
            f"{KIND} {self.instance}: {self.books} books, {self.authors} authors, "
            f"{self.categories} tags, {self.series} series"
        )


def _count(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and found >= 0 else None


async def _stats(context: ToolContext, instance: str) -> Stats:
    data = as_dict(await read(context, instance, "stats"), KIND, instance)
    return Stats(instance=instance, **{name: _count(data.get(name)) for name in _STATS})


async def stats(context: ToolContext, arguments: InstanceInput) -> Stats:
    instance = choose_instance(context, KIND, arguments.instance)
    return await _stats(context, instance)


# --- feeds


class Book(ToolItem):
    book_id: int | None = Field(description="Calibre's id for the book, from its download links")
    uuid: str | None
    title: str | None
    authors: list[str]
    updated: str | None = Field(
        description="The entry's time: in Calibre-Web, its last metadata or cover change (the date "
        "added if it has none); in Calibre-Web Automated, the date added"
    )
    published: str | None
    formats: list[str] = Field(description="The formats the library holds, such as epub")


class Books(Paged):
    books: list[Book]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} books"]
        for b in self.books:
            by = ", ".join(b.authors) or "?"
            lines.append(
                f"{b.title or '?'} by {by} ({', '.join(b.formats)}), updated {b.updated or '?'}"
            )
        return "\n".join(lines)


async def _feed(
    context: ToolContext, instance: str, rule: str, query: Mapping[str, str] | None = None
) -> Element:
    client = context.client(instance)
    try:
        response = await client.send(rule, query=query)
    finally:
        await client.aclose()
    try:
        root = fromstring(response.content, forbid_dtd=True)
    except (ParseError, DefusedXmlException, ValueError, LookupError):
        raise ToolError(f"{KIND} instance {instance!r}: the answer is not an OPDS feed") from None
    if root.tag != f"{_ATOM}feed":
        raise ToolError(f"{KIND} instance {instance!r}: the answer is not an OPDS feed")
    return root


def _child_text(element: Element, tag: str) -> str | None:
    child = element.find(f"{_ATOM}{tag}")
    return child.text if child is not None else None


def _published(value: str | None) -> str | None:
    found = when(value)
    # Calibre stores an unknown publication date as the year 101.
    return found if found is not None and found[:4] >= "1000" else None


def _book(entry: Element) -> Book:
    uuid = _UUID.fullmatch((_child_text(entry, "id") or "").strip())
    names = [
        text(KIND, "book.author", name.text)
        for name in entry.findall(f"{_ATOM}author/{_ATOM}name")[:MAX_AUTHORS]
    ]
    book_id: int | None = None
    formats: list[str] = []
    for link in entry.findall(f"{_ATOM}link"):
        if link.get("rel") != _ACQUISITION:
            continue
        found = _DOWNLOAD.fullmatch(link.get("href") or "")
        if found is None:
            continue
        book_id = book_id or int(found.group(1))
        if found.group(2) not in formats:
            formats.append(found.group(2))
    return Book(
        book_id=book_id,
        uuid=uuid.group(1) if uuid else None,
        title=text(KIND, "book.title", _child_text(entry, "title")),
        authors=[name for name in names if name is not None],
        updated=when((_child_text(entry, "updated") or "").strip()),
        published=_published((_child_text(entry, "published") or "").strip()),
        formats=formats,
    )


def _has_next(root: Element) -> bool:
    return any(link.get("rel") == "next" for link in root.findall(f"{_ATOM}link"))


# --- calibreweb_recent


async def recent(context: ToolContext, arguments: PagedInput) -> Books:
    instance = choose_instance(context, KIND, arguments.instance)
    counted = await _stats(context, instance)
    root = await _feed(context, instance, "recent")
    entries = root.findall(f"{_ATOM}entry")
    found = [_book(entry) for entry in entries[: arguments.limit]]
    more = len(entries) > len(found) or _has_next(root)
    total = max(counted.books or 0, len(found) + (1 if more else 0))
    return Books(
        instance=instance,
        total=total,
        returned=len(found),
        truncated=total > len(found),
        books=found,
    )


# --- calibreweb_find


class FindInput(PagedInput):
    words: Annotated[
        str,
        Field(
            min_length=1,
            max_length=MAX_STRING_LENGTH,
            description="Words to find in Calibre-Web's own catalogue (titles, authors, tags, "
            "series and other fields); never sent to an external provider",
            json_schema_extra={FREE_TEXT: True},
        ),
    ]


async def find(context: ToolContext, arguments: FindInput) -> Books:
    instance = choose_instance(context, KIND, arguments.instance)
    term = arguments.words.strip()
    if not term:
        raise ToolError("words: give at least one character that is not a space")
    root = await _feed(context, instance, "search", {"query": term})
    entries = root.findall(f"{_ATOM}entry")
    found = [_book(entry) for entry in entries[: arguments.limit]]
    return Books(
        instance=instance,
        total=len(entries),
        returned=len(found),
        truncated=len(entries) > len(found),
        books=found,
    )


TOOLS: Final = (
    ToolSpec(
        name="calibreweb_find",
        title="Calibre-Web find",
        description="Books in Calibre-Web's own catalogue that match some words, through OPDS: "
        "each book's title, authors, last change, publication date, formats and ids. "
        "Nothing is looked up at an external provider.",
        service=KIND,
        input_model=FindInput,
        output_model=Books,
        run=find,
        requests=("search",),
    ),
    ToolSpec(
        name="calibreweb_recent",
        title="Calibre-Web recent books",
        description="The books most recently added to Calibre-Web's library, newest first, "
        "through OPDS: at most one page of Calibre-Web's feed (60 books by default).",
        service=KIND,
        input_model=PagedInput,
        output_model=Books,
        run=recent,
        requests=("stats", "recent"),
    ),
    ToolSpec(
        name="calibreweb_stats",
        title="Calibre-Web stats",
        description="How many books, authors, tags and series Calibre-Web's library holds.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Stats,
        run=stats,
        requests=("stats",),
    ),
)

CALIBREWEB: Final = ServiceKind(
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("stats",),
    headers=headers,
    tools=TOOLS,
)
