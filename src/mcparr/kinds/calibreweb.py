"""Calibre-Web and Calibre-Web Automated (PRD sections 4 and 5): its catalogue, through OPDS.

Grounded in Calibre-Web ``0.6.28`` (``janeczku/calibre-web``) and Calibre-Web Automated ``v4.0.8``
(``crocodilestick/Calibre-Web-Automated``), both GPL-3.0: read for facts only, no code taken. OPDS
takes HTTP Basic authentication (``cps/usermanagement.py``); a user with no download right is
enough. Calibre-Web limits its OPDS routes to three requests a minute for each user name, and
clears the count on each successful login, so a real user (not the anonymous Guest, whose count is
never cleared) is needed.

- ``GET /opds/stats`` (``cps/opds.py``) counts books, authors, tags and series in Calibre's
  database, not applying a user's visibility limits: the probe, ``calibreweb_stats``, and the
  ``library_total`` of ``calibreweb_recent``. No OPDS route reports Calibre-Web's version, and its
  ``/stats`` page needs a browser login.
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

``calibreweb_ingest`` sends no request. It lists Calibre-Web Automated's ingest folder (v4.0.8,
``root/etc/s6-overlay/s6-rc.d/cwa-ingest-service/run`` and ``scripts/ingest_processor.py``) from a
read-only mount the administrator names in the instance's options: each regular file's path in the
folder, size and modified time, at most :data:`INGEST_DEPTH` subfolders down and
:data:`INGEST_ENTRIES` entries, following no link. Calibre-Web Automated watches the folder and its
subfolders, and after processing a file it usually removes it: it keeps, for example, files of a
format its settings ignore, and one it timed out waiting on. A name ending in one of its temporary
suffixes (``.crdownload``, ``.download``, ``.part``, ``.uploading``, ``.temp``) is reported as
partial, and its ``.cwa.json`` and ``.cwa.failed.json`` manifests as manifests. Its processing
state is in its own state files, which MCParr does not read, so a file being imported is not told
from one waiting. Paths are redacted and fenced like any text from a service.

A feed is parsed with ``defusedxml``, refusing any DTD, entity or external reference. Parsing
takes many times a feed's size in memory, so an answer is read only up to
:data:`MAX_FEED_BYTES`. A book's comment text, tags, series, ratings, custom columns and links are
never returned.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from xml.etree.ElementTree import Element, ParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring
from pydantic import BaseModel, ConfigDict, Field

from mcparr.config import KindSchema
from mcparr.files import FoundFile, read_in_thread, walk_files
from mcparr.kinds.base import Folder, Probe, ServiceKind, ToolNeed
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    PagedInput,
    as_app_dict,
    choose_instance,
    get_json,
    read,
    text,
    when,
    whole,
)
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ResponseTooLarge, ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools import fit
from mcparr.tools.registry import (
    FREE_TEXT,
    MAX_STRING_LENGTH,
    BadArguments,
    TooLarge,
    ToolContext,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
    Unreadable,
)

KIND: Final = "calibreweb"
# The ingest folder is walked this many subfolders down, and no further than this many entries.
INGEST_DEPTH: Final = 8
INGEST_ENTRIES: Final = 20_000
# What one listing may take of the result (the rest of a page is left out, and said to be).
INGEST_BUDGET: Final = fit.LINES_BUDGET
# Endings Calibre-Web Automated v4.0.8 treats as a file still being written (its ingest service's
# TEMP_SUFFIXES, and "temp" in its ingest processor), and its own manifests.
_PARTIAL: Final = tuple(f".{s}" for s in ("crdownload", "download", "part", "uploading", "temp"))
_MANIFEST: Final = (".cwa.json", ".cwa.failed.json")
# The largest answer read: a quarter of the usual cap, since a parsed feed takes up to about 45
# times its size in memory (#70). A page of 60 books is a small part of it.
MAX_FEED_BYTES: Final = 4 * 1024 * 1024


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ingest_folder: Annotated[
        str | None,
        Field(
            min_length=2,
            max_length=1024,
            pattern=r"^/[^\x00-\x1f\x7f]*$",
            title="Ingest folder",
            description=(
                "Calibre-Web Automated only, for calibreweb_ingest: the absolute path of its "
                "ingest folder on a read-only mount. Leave it empty if there is none"
            ),
        ),
    ] = None


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"username", "password"}),
    required_parts=frozenset({"username", "password"}),
    options=Options,
)


def paths(options: BaseModel) -> list[Path]:
    if not isinstance(options, Options):
        raise TypeError("not Calibre-Web's options")
    return [Folder(options.ingest_folder)] if options.ingest_folder is not None else []


def _has_ingest_folder(options: BaseModel) -> bool:
    return isinstance(options, Options) and options.ingest_folder is not None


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
    as_app_dict(await get_json(client, "stats"), KIND, client.instance, *_STATS)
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
    data = as_app_dict(await read(context, instance, "stats"), KIND, instance, *_STATS)
    counts: dict[str, Any] = {name: _count(data.get(name)) for name in _STATS}
    return Stats(instance=instance, **counts)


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
    items_field = "books"

    books: list[Book]

    def _head(self) -> str:
        return f"{KIND} {self.instance}: {self.returned} of {self.total} books"

    def text(self) -> str:
        lines = [self._head()]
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
    except ResponseTooLarge:
        # Nothing of the feed is returned: it is not read past MAX_FEED_BYTES (#70).
        cap = MAX_FEED_BYTES // 2**20
        why = f"its answer is larger than MCParr reads ({cap} MiB); use more specific words"
        if rule != "search":
            why = f"its newest books' feed is larger than MCParr reads ({cap} MiB)"
        raise TooLarge(f"{KIND} instance {instance!r}: {why}") from None
    finally:
        await client.aclose()
    try:
        root = fromstring(response.content, forbid_dtd=True)
    except (ParseError, DefusedXmlException, ValueError, LookupError):
        raise UnexpectedAnswer(
            f"{KIND} instance {instance!r}: the answer is not an OPDS feed"
        ) from None
    if root.tag != f"{_ATOM}feed":
        raise UnexpectedAnswer(f"{KIND} instance {instance!r}: the answer is not an OPDS feed")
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


class Recent(Books):
    total: int = Field(description="How many books the first page of the feed holds")
    truncated: bool = Field(
        description="True if books of the first page were left out, or the feed has more pages"
    )
    library_total: int | None = Field(
        description="How many books Calibre-Web's library holds, from its stats, which do not "
        "apply the user's visibility limits: a restricted user may see fewer"
    )

    def _head(self) -> str:
        head = f"{KIND} {self.instance}: {self.returned} of {self.total} books"
        head += " on the feed's first page"
        if self.library_total is not None:
            head += f", {self.library_total} in the library"
        # Every book of the first page was returned, so only a next page can have left some out.
        if self.truncated and self.returned == self.total:
            head += "; the feed has more"
        return head


async def recent(context: ToolContext, arguments: PagedInput) -> Recent:
    instance = choose_instance(context, KIND, arguments.instance)
    counted = await _stats(context, instance)
    root = await _feed(context, instance, "recent")
    entries = root.findall(f"{_ATOM}entry")
    found = [_book(entry) for entry in entries[: arguments.limit]]
    # Only the feed says whether the user may see more: the library's count may hold books the
    # user is not shown (#70).
    return Recent(
        instance=instance,
        total=len(entries),
        returned=len(found),
        truncated=len(entries) > len(found) or _has_next(root),
        books=found,
        library_total=counted.books,
    )


# --- calibreweb_find


class FindInput(PagedInput):
    narrows = ("words",)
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
        raise BadArguments("words: give at least one character that is not a space")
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


class IngestFile(ToolItem):
    name: str = Field(description="Its path inside the ingest folder")
    size: int = Field(description="Its size in bytes")
    modified: str | None = Field(description="When it last changed")
    state: Literal["file", "partial", "manifest"] = Field(
        description="partial: a name Calibre-Web Automated takes for a file still being written; "
        "manifest: Calibre-Web Automated's own note about a file; file: any other file"
    )


class Ingest(Paged):
    items_field = "files"

    files: list[IngestFile] = Field(description="The files, the longest unchanged first")
    partial: int = Field(description="How many of all the files are partial")
    manifests: int = Field(description="How many of all the files are manifests")
    complete: bool = Field(
        description="False if part of the folder was not listed: too many entries, subfolders "
        "too deep, a subfolder that could not be read, or an entry that could not be looked at"
    )

    def text(self) -> str:
        head = f"{KIND} {self.instance}: {self.total} files in the ingest folder"
        if self.partial or self.manifests:
            head += f" ({self.partial} partial, {self.manifests} manifests)"
        if not self.complete:
            head += "; part of the folder was not listed"
        lines = [head]
        lines.extend(
            f"{f.name}: {f.size} bytes, {f.state}, changed {f.modified or '?'}" for f in self.files
        )
        if self.truncated:
            lines.append(f"(showing {self.returned} of {self.total})")
        return "\n".join(lines)


def _state(name: str) -> Literal["file", "partial", "manifest"]:
    if name.endswith(_MANIFEST):
        return "manifest"
    return "partial" if name.endswith(_PARTIAL) else "file"


def _modified(seconds: float) -> str | None:
    try:
        moment = datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _shown(parts: Sequence[str]) -> str:
    """A path from the folder, as text: a name the file system could not decode is replaced."""
    joined = "/".join(parts)
    return joined.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


async def ingest(context: ToolContext, arguments: PagedInput) -> Ingest:
    instance = choose_instance(context, KIND, arguments.instance)
    folders = context.files(instance)
    if not folders:
        raise Unreadable(f"{KIND} instance {instance!r} has no ingest folder set")
    [folder] = folders
    try:
        found, complete = await read_in_thread(walk_files, folder, INGEST_DEPTH, INGEST_ENTRIES)
    except OSError as error:
        name = type(error).__name__
        raise Unreadable(
            f"{KIND} instance {instance!r}: its ingest folder cannot be read ({name})"
        ) from None
    states = [_state(f.parts[-1]) for f in found]
    ordered: list[tuple[FoundFile, Literal["file", "partial", "manifest"]]] = sorted(
        zip(found, states, strict=True), key=lambda pair: (pair[0].modified, pair[0].parts)
    )
    shown: list[IngestFile] = []
    budget = INGEST_BUDGET
    for entry, state in ordered[: arguments.limit]:
        item = IngestFile(
            name=text(KIND, "ingest.file", _shown(entry.parts)) or "",
            size=entry.size,
            modified=_modified(entry.modified),
            state=state,
        )
        cost = len(json.dumps(item.model_dump())) + 2
        if cost > budget:
            break
        budget -= cost
        shown.append(item)
    return Ingest(
        instance=instance,
        total=len(found),
        returned=len(shown),
        truncated=len(shown) < len(found) or not complete,
        files=shown,
        partial=states.count("partial"),
        manifests=states.count("manifest"),
        complete=complete,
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
        output_model=Recent,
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
    ToolSpec(
        name="calibreweb_ingest",
        title="Calibre-Web ingest folder",
        description="The files in Calibre-Web Automated's ingest folder, from a read-only mount: "
        "each file's path in the folder, size and last change, the longest unchanged first, and "
        "whether its name marks it as still being written or as Calibre-Web Automated's own "
        "manifest. Calibre-Web Automated usually removes a file once it has processed it.",
        service=KIND,
        input_model=PagedInput,
        output_model=Ingest,
        run=ingest,
    ),
)

CALIBREWEB: Final = ServiceKind(
    values=frozenset(
        {ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME, ValueKind.FILE_PATH}
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("stats",),
    headers=headers,
    tools=TOOLS,
    paths=paths,
    max_response_bytes=MAX_FEED_BYTES,
    needs=(ToolNeed("calibreweb_ingest", "ingest_folder", _has_ingest_folder),),
)
