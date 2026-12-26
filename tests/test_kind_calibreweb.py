"""Calibre-Web: its OPDS request list (R1; no writing GET, cover, metadata or updater request),
Basic authentication, safe XML parsing, and the book projection (R4, R5)."""

from __future__ import annotations

import base64
import dataclasses
import os
import threading
import time
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pytest
from kind_harness import FAKE_KEY, FAKE_PASSWORD, FAKE_USER, call, dumped
from pydantic import ValidationError

from mcparr import files
from mcparr.config import Instance
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.kinds import KINDS
from mcparr.kinds import calibreweb as cw
from mcparr.kinds.base import Folder
from mcparr.kinds.calibreweb import CALIBREWEB, REQUESTS
from mcparr.logins import LoginLocks
from mcparr.outbound.client import (
    DEFAULT_MAX_RESPONSE_BYTES,
    ServiceClient,
    ServiceError,
)
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.service import MAX_RESULT_BYTES, _answer_size, allowed_for
from mcparr.tools.registry import ToolError
from mcparr.web import instances as inst

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8083"
LEAKY = "user@example.com 192.0.2.77 http://203.0.113.5/x?apikey=fake-api-key-6666"
STATS = "/opds/stats"
RECENT = "/opds/new"
SEARCH = "/opds/search"
UUID1 = "0b6f1c2e-6a59-4c1d-9b0e-2f4d8a1c3e5f"
UUID2 = "5d7e9f10-1a2b-4c3d-8e4f-506172839405"
ACQ = "http://opds-spec.org/acquisition"
COUNTED = {"books": 120, "authors": 80, "categories": 40, "series": 12}


def entry(
    *,
    title: str = "Example Book",
    uuid: str = UUID1,
    authors: tuple[str, ...] = ("Example Author",),
    updated: str = "2026-12-10T08:00:00+00:00",
    published: str = "2001-05-01T00:00:00+00:00",
    links: tuple[str, ...] = (
        '<link rel="http://opds-spec.org/acquisition" href="/opds/download/42/epub/" '
        'length="1000" title="EPUB" type="application/epub+zip"/>',
        '<link rel="http://opds-spec.org/acquisition" href="/opds/download/42/pdf/" '
        'type="application/pdf"/>',
    ),
    extra: str = "",
) -> str:
    names = "".join(f"<author><name>{escape(a)}</name></author>" for a in authors)
    return (
        f"<entry><title>{escape(title)}</title><id>urn:uuid:{uuid}</id>"
        f"<updated>{updated}</updated>{names}"
        "<publisher><name>Example Press</name></publisher>"
        f"<published>{published}</published>"
        "<dcterms:language>eng</dcterms:language>"
        '<category scheme="http://www.bisg.org/standards/bisac_subject/index.html" '
        'term="Private Tag" label="Private Tag"/>'
        '<content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">'
        "SERIES: Example Series [1.00]<br/>A comment, from /media/books/secret.epub</div></content>"
        '<link type="image/jpeg" href="/opds/cover/42" rel="http://opds-spec.org/image"/>'
        f"{''.join(links)}{extra}</entry>"
    )


def feed(*entries: str, next_page: bool = False) -> bytes:
    more = (
        '<link rel="next" title="Next" href="/opds/new?offset=60" '
        'type="application/atom+xml;profile=opds-catalog;type=feed;kind=navigation"/>'
        if next_page
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/" '
        'xmlns:dcterms="http://purl.org/dc/terms/">'
        "<id>urn:uuid:2853dacf-ed79-42f5-8e8a-a7bb3d1ae6a2</id>"
        "<updated>2026-12-16T10:00:00+00:00</updated>"
        '<link rel="self" href="/opds/new"/>'
        f"{more}<title>Example Library</title>"
        "<author><name>Example Library</name><uri>https://github.com/janeczku/calibre-web</uri>"
        f"</author>{''.join(entries)}</feed>"
    ).encode()


FIRST = entry()
SECOND = entry(
    title=f"Other {LEAKY}",
    uuid=UUID2,
    authors=("Second Author", "Third Author"),
    updated="2026-12-01T08:00:00+00:00",
    published="0101-01-01T00:00:00+00:00",  # Calibre's unknown date
    links=('<link rel="http://opds-spec.org/acquisition" href="/books/opds/download/7/mobi/"/>',),
)


def answers(**overrides: object) -> dict[str, object]:
    return {STATS: COUNTED, RECENT: feed(FIRST, SECOND), SEARCH: feed(FIRST, SECOND), **overrides}


def fenced(field: str, value: str) -> str:
    return f"<<untrusted:calibreweb.{field}>>{value}<</>>"


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_exactly_these_reads() -> None:
    assert {
        (r.method, r.path, tuple(r.fixed_query.items()), tuple(sorted(r.free_query)))
        for r in REQUESTS.rules
    } == {
        ("GET", "/opds/stats", (), ()),
        ("GET", "/opds/new", (), ("offset",)),
        ("GET", "/opds/search", (), ("query",)),
    }


@pytest.mark.parametrize(
    "target",
    [
        "/opds/hot",  # deletes download rows as it answers
        "/opds/download/42/epub/",  # counts a download
        "/opds/cover/42",  # Calibre-Web Automated renders and caches a thumbnail
        "/opds/thumb_240_240/42",
        "/opds/search/x",
        "/opds/new?page=2",
        "/opds/new?offset=60&x=1",
        "/opds/search?query=x&offset=60",
        "/opds/stats?x=1",
        "/opds",
        "/opds/books",
        "/opds/readbooks",
        "/stats",
        "/get_updater_status",  # asks GitHub
        "/metadata/search?query=x",  # asks external providers
        "/ajax/book/" + UUID1,
        "/health",
        "/opds/../admin/view",
    ],
)
def test_any_other_request_is_refused(target: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/opds/search"), ("POST", "/opds/stats"), ("DELETE", "/opds/new")],
)
def test_a_write_is_refused(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, f"{BASE}{path}"))


def test_the_kind_is_registered() -> None:
    assert KINDS["calibreweb"] is CALIBREWEB
    assert CALIBREWEB.schema.credential_parts == frozenset({"username", "password"})
    assert CALIBREWEB.schema.required_parts == frozenset({"username", "password"})
    assert [t.name for t in CALIBREWEB.tools] == [
        "calibreweb_find",
        "calibreweb_recent",
        "calibreweb_stats",
        "calibreweb_ingest",
    ]
    [ingest] = [t for t in CALIBREWEB.tools if t.name == "calibreweb_ingest"]
    assert ingest.requests == ()
    # Through the service its client holds no rule, so it can send nothing (R1).
    assert allowed_for(ingest, KINDS) == {"calibreweb": frozenset()}


def test_basic_credentials_go_in_a_header() -> None:
    sent = CALIBREWEB.headers({"username": FAKE_USER, "password": "fake:pass-0000"})
    scheme, _, value = sent["Authorization"].partition(" ")
    assert scheme == "Basic"
    assert base64.b64decode(value) == f"{FAKE_USER}:fake:pass-0000".encode()


async def test_the_tool_sends_basic_credentials_and_no_query() -> None:
    _, context = await call(CALIBREWEB, "calibreweb_stats", answers())
    [sent] = context.sent
    # The harness gives each credential part of a header-authenticated kind the fake key.
    expected = base64.b64encode(f"{FAKE_KEY}:{FAKE_KEY}".encode()).decode()
    assert sent.headers["Authorization"] == f"Basic {expected}"
    assert FAKE_KEY not in str(sent.url)
    assert (sent.url.path, sent.url.query) == (STATS, b"")


# --- the probe -----------------------------------------------------------------------------------


def make_client(answer: httpx.MockTransport) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        CALIBREWEB.narrowed(CALIBREWEB.probe_requests),
        headers=CALIBREWEB.headers({"username": FAKE_USER, "password": FAKE_PASSWORD}),
        transport=answer,
    )


async def test_the_probe_reads_the_counts_and_reports_no_version() -> None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json=COUNTED)

    client = make_client(httpx.MockTransport(answer))
    assert CALIBREWEB.probe is not None
    assert (await CALIBREWEB.probe(client)).version is None
    await client.aclose()
    assert sent == [STATS]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401),
        httpx.Response(429, text="Too Many Requests"),
        httpx.Response(200, json=[]),
        httpx.Response(200, content=b"<html>"),
    ],
)
async def test_a_bad_probe_fails(response: httpx.Response) -> None:
    client = make_client(httpx.MockTransport(lambda _: response))
    assert CALIBREWEB.probe is not None
    with pytest.raises((ToolError, ServiceError)):
        await CALIBREWEB.probe(client)
    await client.aclose()


# --- calibreweb_stats ----------------------------------------------------------------------------


async def test_stats() -> None:
    output, _ = await call(CALIBREWEB, "calibreweb_stats", answers())
    assert isinstance(output, cw.Stats)
    assert output.model_dump(exclude={"instance"}) == COUNTED
    assert output.text() == "calibreweb main: 120 books, 80 authors, 40 tags, 12 series"


async def test_odd_stats_are_unknown() -> None:
    odd = {"books": "120", "authors": -1, "categories": True, "series": 1.5, "users": 3}
    output, _ = await call(CALIBREWEB, "calibreweb_stats", answers(**{STATS: odd}))
    assert isinstance(output, cw.Stats)
    assert output.model_dump(exclude={"instance"}) == dict.fromkeys(COUNTED)
    assert "users" not in dumped(output)


async def test_an_empty_library_is_an_answer_and_an_object_that_is_not_the_apps_is_not() -> None:
    empty = {"books": 0, "authors": 0, "categories": 0, "series": 0}
    output, _ = await call(CALIBREWEB, "calibreweb_stats", answers(**{STATS: empty}))
    assert output.text() == "calibreweb main: 0 books, 0 authors, 0 tags, 0 series"
    for body in ({}, {"message": "hello"}):
        with pytest.raises(ToolError, match="expected shape"):
            await call(CALIBREWEB, "calibreweb_stats", answers(**{STATS: body}))


# --- calibreweb_recent ---------------------------------------------------------------------------


async def test_recent_books_are_projected_without_comments_tags_or_links() -> None:
    output, context = await call(CALIBREWEB, "calibreweb_recent", answers())
    assert isinstance(output, cw.Recent)
    assert [r.url.path for r in context.sent] == [STATS, RECENT]
    assert context.sent[1].url.query == b""
    first, second = output.books
    assert first.model_dump() == {
        "book_id": 42,
        "uuid": UUID1,
        "title": fenced("book.title", "Example Book"),
        "authors": [fenced("book.author", "Example Author")],
        "updated": "2026-12-10T08:00:00Z",
        "published": "2001-05-01T00:00:00Z",
        "formats": ["epub", "pdf"],
    }
    assert (second.book_id, second.uuid, second.formats) == (7, UUID2, ["mobi"])
    assert second.authors == [
        fenced("book.author", "Second Author"),
        fenced("book.author", "Third Author"),
    ]
    assert second.published is None  # Calibre's unknown date
    assert (output.total, output.returned, output.truncated) == (2, 2, False)
    assert output.library_total == 120
    out = dumped(output)
    for secret in (
        "user@example.com",
        "192.0.2.77",
        "203.0.113",
        "fake-api-key-6666",
        "Private Tag",
        "Example Series",
        "/media/books",
        "Example Press",
        "/opds/",
        "Example Library",
        "eng",
    ):
        assert secret not in out, secret
    assert (
        output.text().splitlines()[0]
        == "calibreweb main: 2 of 2 books on the feed, 120 in the library"
    )


async def test_recent_is_cut_to_the_limit_and_marks_a_next_page() -> None:
    page = feed(*(entry(uuid=UUID1) for _ in range(5)), next_page=True)
    output, _ = await call(CALIBREWEB, "calibreweb_recent", answers(**{RECENT: page}), {"limit": 3})
    assert isinstance(output, cw.Recent)
    # The feed has more pages and gives no count: the total is not known.
    assert (output.total, output.returned, output.truncated) == (None, 3, True)
    head = "calibreweb main: 3 books on the feed, 120 in the library; the feed has more"
    assert output.text().splitlines()[0] == head


FEED = "calibreweb main: 2 of 2 books on the feed"


@pytest.mark.parametrize(
    ("page", "books", "total", "truncated", "head"),
    [
        (feed(FIRST, SECOND), 2, 2, False, f"{FEED}, 2 in the library"),  # the whole library
        # The next page says there is more, and the feed gives no count.
        (
            feed(FIRST, SECOND, next_page=True),
            2,
            None,
            True,
            "calibreweb main: 2 books on the feed, 2 in the library; the feed has more",
        ),
        (
            feed(FIRST, SECOND, next_page=True),
            None,
            None,
            True,
            "calibreweb main: 2 books on the feed; the feed has more",
        ),
        (feed(FIRST, SECOND), None, 2, False, FEED),  # no count of the library
        # #70: a restricted user sees every book the feed holds for them, of a larger library.
        (feed(FIRST, SECOND), 120, 2, False, f"{FEED}, 120 in the library"),
    ],
)
async def test_only_the_feed_says_whether_books_were_left_out(
    page: bytes, books: int | None, total: int | None, truncated: bool, head: str
) -> None:
    output, _ = await call(
        CALIBREWEB,
        "calibreweb_recent",
        answers(**{RECENT: page, STATS: {**COUNTED, "books": books}}),
    )
    assert isinstance(output, cw.Recent)
    assert (output.total, output.returned, output.truncated) == (total, 2, truncated)
    assert output.library_total == books
    assert output.text().splitlines()[0] == head


# --- calibreweb_find ---------------------------------------------------------------------------


async def test_a_feed_over_the_kind_cap_is_refused() -> None:
    # #70: parsing takes many times a feed's size, so a feed is read only up to a lower cap.
    assert CALIBREWEB.max_response_bytes == cw.MAX_FEED_BYTES < DEFAULT_MAX_RESPONSE_BYTES
    big = feed(entry(extra=f"<padding>{'x' * cw.MAX_FEED_BYTES}</padding>"))
    assert len(big) < DEFAULT_MAX_RESPONSE_BYTES
    with pytest.raises(ToolError) as found:
        await call(CALIBREWEB, "calibreweb_find", answers(**{SEARCH: big}), {"words": "x"})
    assert str(found.value) == (
        "calibreweb instance 'main': its answer is larger than MCParr reads (4 MiB); "
        "use more specific words"
    )
    with pytest.raises(ToolError) as recent:
        await call(CALIBREWEB, "calibreweb_recent", answers(**{RECENT: big}))
    assert str(recent.value) == (
        "calibreweb instance 'main': its newest books' feed is larger than MCParr reads (4 MiB)"
    )


async def test_search_sends_only_the_query() -> None:
    output, context = await call(
        CALIBREWEB, "calibreweb_find", answers(), {"words": "  example / ? & book  "}
    )
    assert isinstance(output, cw.Books)
    [sent] = context.sent
    assert sent.url.path == SEARCH
    assert dict(sent.url.params) == {"query": "example / ? & book"}
    # Of the feed's two books only the one whose title shows "example" and "book" stays.
    assert (output.total, output.returned, output.truncated) == (1, 1, False)


async def test_search_counts_every_match_and_returns_the_limit() -> None:
    many = feed(*(entry() for _ in range(7)))
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: many}), {"words": "book", "limit": 5}
    )
    assert isinstance(output, cw.Books)
    assert (output.total, output.returned, output.truncated) == (7, 5, True)


async def test_no_match_is_an_empty_list() -> None:
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed()}), {"words": "x"}
    )
    assert isinstance(output, cw.Books)
    assert (output.total, output.returned, output.books) == (0, 0, [])


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"words": ""},
        {"words": "x" * 201},
        {"words": "x", "limit": 0},
        {"words": "x", "offset": -1},
        {"words": "x", "offset": 1_000_001},
        {"words": "x", "instance": "Main"},
    ],
)
async def test_arguments_outside_the_schema_are_refused(arguments: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await call(CALIBREWEB, "calibreweb_find", answers(), arguments)


async def test_a_blank_query_is_refused_before_any_request() -> None:
    with pytest.raises(ToolError, match="not a space"):
        await call(CALIBREWEB, "calibreweb_find", answers(), {"words": "   "})


# --- XML safety and odd feeds --------------------------------------------------------------------

LAUGHS = (
    b'<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY a "aaaaaaaaaa">'
    b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
    b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>&b;</title></entry></feed>'
)
EXTERNAL = (
    b'<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
    b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>&x;</title></entry></feed>'
)


@pytest.mark.parametrize(
    "body",
    [
        LAUGHS,
        EXTERNAL,
        b'<?xml version="1.0"?><!DOCTYPE feed><feed xmlns="http://www.w3.org/2005/Atom"/>',
        b"<feed xmlns='http://www.w3.org/2005/Atom'><entry>",  # not well formed
        b"<html><body>Login</body></html>",  # not a feed
        b'<feed xmlns="http://example.com/other"/>',  # not Atom
        b"",
        b"\xff\xfe",
    ],
)
async def test_a_hostile_or_odd_answer_fails_closed(body: bytes) -> None:
    with pytest.raises(ToolError, match="not an OPDS feed"):
        await call(CALIBREWEB, "calibreweb_find", answers(**{SEARCH: body}), {"words": "x"})


async def test_odd_entries_keep_only_what_is_well_formed() -> None:
    odd = entry(
        title="",
        uuid="NOT-A-UUID",
        authors=tuple(f"Author {n}" for n in range(15)),
        updated="yesterday",
        published="2001-13-40T00:00:00+00:00",
        links=(
            '<link rel="http://opds-spec.org/acquisition" href="http://203.0.113.5/opds/download/9/epub/"/>',
            '<link rel="http://opds-spec.org/acquisition" href="/opds/download/9/EPUB/"/>',
            '<link rel="http://opds-spec.org/acquisition" href="/opds/download/9/epub/?x=1"/>',
            f'<link rel="{ACQ}" href="/opds/download/12345678901/epub/"/>',
            '<link rel="http://opds-spec.org/image" href="/opds/download/9/jpg/"/>',
            '<link rel="http://opds-spec.org/acquisition"/>',
            '<link rel="http://opds-spec.org/acquisition" href="/opds/download/9/azw3/"/>',
            '<link rel="http://opds-spec.org/acquisition" href="/opds/download/10/azw3/"/>',
        ),
    )
    bare = "<entry><id>urn:uuid:" + UUID1 + "x</id></entry>"
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(odd, bare)}), {"words": "author"}
    )
    assert isinstance(output, cw.Books)
    [first] = output.books  # the bare entry shows nothing a search word could match
    assert first.title is None
    assert first.uuid is None
    assert first.authors == [
        f"<<untrusted:calibreweb.book.author>>Author {n}<</>>" for n in range(10)
    ]
    assert (first.updated, first.published) == (None, None)
    assert (first.book_id, first.formats) == (9, ["azw3"])


async def test_a_prefixed_install_keeps_its_ids() -> None:
    prefixed = entry(links=(f'<link rel="{ACQ}" href="/books/lib/opds/download/5/epub/"/>',))
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(prefixed)}), {"words": "x"}
    )
    assert isinstance(output, cw.Books)
    assert (output.books[0].book_id, output.books[0].formats) == (5, ["epub"])


async def test_an_untrusted_title_is_redacted_and_fenced() -> None:
    output, _ = await call(CALIBREWEB, "calibreweb_recent", answers())
    assert isinstance(output, cw.Books)
    title = output.books[1].title
    assert title is not None
    assert title.startswith("<<untrusted:calibreweb.book.title>>Other ")
    for secret in ("user@example.com", "192.0.2.77", "fake-api-key-6666"):
        assert secret not in title


@pytest.mark.parametrize("encoding", ["bogus", "UCS-4"])
async def test_an_unknown_encoding_fails_closed(encoding: str) -> None:
    body = feed(FIRST).replace(b'encoding="UTF-8"', f'encoding="{encoding}"'.encode())
    with pytest.raises(ToolError, match="not an OPDS feed"):
        await call(CALIBREWEB, "calibreweb_find", answers(**{SEARCH: body}), {"words": "x"})


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"])
async def test_a_time_moved_out_of_range_is_unknown(value: str) -> None:
    odd = entry(updated=value, published=value)
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(odd)}), {"words": "x"}
    )
    assert isinstance(output, cw.Books)
    assert (output.books[0].updated, output.books[0].published) == (None, None)


async def test_calibre_format_names_with_underscores_and_hyphens_are_kept() -> None:
    named = entry(
        links=(
            f'<link rel="{ACQ}" href="/opds/download/8/original_epub/"/>',
            f'<link rel="{ACQ}" href="/opds/download/8/kfx-zip/"/>',
            f'<link rel="{ACQ}" href="/opds/download/8/_epub/"/>',
            f'<link rel="{ACQ}" href="/opds/download/8/{"x" * 17}/"/>',
        )
    )
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(named)}), {"words": "x"}
    )
    assert isinstance(output, cw.Books)
    assert (output.books[0].book_id, output.books[0].formats) == (8, ["original_epub", "kfx-zip"])


async def test_a_published_year_before_1000_is_unknown() -> None:
    old = entry(published="0999-12-31T00:00:00+00:00")
    later = entry(published="1000-01-01T00:00:00+00:00")
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(old, later)}), {"words": "x"}
    )
    assert isinstance(output, cw.Books)
    assert [b.published for b in output.books] == [None, "1000-01-01T00:00:00Z"]


async def test_zero_counts_are_counts() -> None:
    zero = {"books": 0, "authors": 0, "categories": 0, "series": 0}
    output, _ = await call(CALIBREWEB, "calibreweb_stats", answers(**{STATS: zero}))
    assert isinstance(output, cw.Stats)
    assert output.model_dump(exclude={"instance"}) == zero


@pytest.mark.parametrize("prefix", ["/a?b", "/a#b"])
async def test_a_download_link_with_a_query_or_fragment_before_it_is_ignored(prefix: str) -> None:
    odd = entry(links=(f'<link rel="{ACQ}" href="{prefix}/opds/download/8/epub/"/>',))
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(odd)}), {"words": "x"}
    )
    assert isinstance(output, cw.Books)
    assert (output.books[0].book_id, output.books[0].formats) == (None, [])


async def test_a_time_with_no_offset_is_utc_whatever_the_local_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        with monkeypatch.context() as zone:
            zone.setenv("TZ", "America/New_York")
            time.tzset()
            naive = entry(updated="2026-12-10T08:00:00")
            output, _ = await call(
                CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(naive)}), {"words": "x"}
            )
    finally:
        # Once the context has put TZ back.
        time.tzset()
    assert isinstance(output, cw.Books)
    assert output.books[0].updated == "2026-12-10T08:00:00Z"


# --- calibreweb_ingest ---------------------------------------------------------------------------


def ingest_folder(root: Path) -> Path:
    folder = root / "ingest"
    (folder / "Some Author").mkdir(parents=True)
    files = {
        "old.epub": (b"x" * 10, 1_000),
        "Some Author/book.mobi": (b"x" * 3, 3_000),
        "coming.epub.part": (b"x", 2_000),
        "old.epub.cwa.json": (b"{}", 4_000),
        "gone.pdf.cwa.failed.json": (b"{}", 5_000),
    }
    for name, (content, moment) in files.items():
        (folder / name).write_bytes(content)
        os.utime(folder / name, (moment, moment))
    return folder


async def test_ingest_lists_the_folder_oldest_first(tmp_path: Path) -> None:
    folder = ingest_folder(tmp_path)
    output, context = await call(CALIBREWEB, "calibreweb_ingest", {}, files=[folder])
    assert isinstance(output, cw.Ingest)
    assert context.sent == []
    assert [(f.name, f.size, f.modified, f.state) for f in output.files] == [
        ("<<untrusted:calibreweb.ingest.file>>old.epub<</>>", 10, "1970-01-01T00:16:40Z", "file"),
        (
            "<<untrusted:calibreweb.ingest.file>>coming.epub.part<</>>",
            1,
            "1970-01-01T00:33:20Z",
            "partial",
        ),
        (
            "<<untrusted:calibreweb.ingest.file>>Some Author/book.mobi<</>>",
            3,
            "1970-01-01T00:50:00Z",
            "file",
        ),
        (
            "<<untrusted:calibreweb.ingest.file>>old.epub.cwa.json<</>>",
            2,
            "1970-01-01T01:06:40Z",
            "manifest",
        ),
        (
            "<<untrusted:calibreweb.ingest.file>>gone.pdf.cwa.failed.json<</>>",
            2,
            "1970-01-01T01:23:20Z",
            "manifest",
        ),
    ]
    assert (output.total, output.returned, output.truncated, output.complete) == (5, 5, False, True)
    assert (output.partial, output.manifests) == (1, 2)
    assert str(tmp_path) not in dumped(output)
    assert output.text().splitlines()[0] == (
        "calibreweb main: 5 files in the ingest folder (1 partial, 2 manifests)"
    )


@pytest.mark.parametrize(
    ("name", "state"),
    [
        ("a.crdownload", "partial"),
        ("a.download", "partial"),
        ("a.uploading", "partial"),
        ("a.temp", "partial"),
        ("a.PART", "file"),
        ("apart", "file"),
        ("a.cwa.json.epub", "file"),
        ("a.epub", "file"),
    ],
)
async def test_a_file_is_partial_or_a_manifest_only_by_its_exact_ending(
    tmp_path: Path, name: str, state: str
) -> None:
    (tmp_path / name).write_bytes(b"")
    output, _ = await call(CALIBREWEB, "calibreweb_ingest", {}, files=[tmp_path])
    assert isinstance(output, cw.Ingest)
    assert [f.state for f in output.files] == [state]


async def test_ingest_shows_a_page_and_counts_every_file(tmp_path: Path) -> None:
    folder = ingest_folder(tmp_path)
    output, _ = await call(CALIBREWEB, "calibreweb_ingest", {}, {"limit": 2}, files=[folder])
    assert isinstance(output, cw.Ingest)
    assert (output.total, output.returned, output.truncated) == (5, 2, True)
    assert (output.partial, output.manifests) == (1, 2)
    assert output.text().endswith("(showing 2 of 5)")


async def test_an_empty_folder(tmp_path: Path) -> None:
    output, _ = await call(CALIBREWEB, "calibreweb_ingest", {}, files=[tmp_path])
    assert isinstance(output, cw.Ingest)
    assert (output.total, output.files, output.truncated) == (0, [], False)
    assert output.text() == "calibreweb main: 0 files in the ingest folder"


async def test_a_folder_listed_in_part_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = ingest_folder(tmp_path)
    monkeypatch.setattr(cw, "INGEST_DEPTH", 0)
    output, _ = await call(CALIBREWEB, "calibreweb_ingest", {}, files=[folder])
    assert isinstance(output, cw.Ingest)
    assert (output.total, output.complete, output.truncated) == (4, False, True)
    assert output.text().splitlines()[0].endswith("; part of the folder was not listed")


async def test_a_listing_stays_inside_the_result_cap(tmp_path: Path) -> None:
    for n in range(500):
        # 248 bytes: within the 255-byte name limit of Linux file systems, and the longest page
        # still passes the result cap without the budget.
        (tmp_path / f"{n:03d}{'\u4e66' * 80}.epub").write_bytes(b"")
    output, _ = await call(CALIBREWEB, "calibreweb_ingest", {}, {"limit": 500}, files=[tmp_path])
    assert isinstance(output, cw.Ingest)
    assert _answer_size(output, output.model_dump(mode="json"), None) <= MAX_RESULT_BYTES
    assert 0 < output.returned < 500
    assert (output.total, output.truncated) == (500, True)


async def test_ingest_needs_a_folder(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="has no ingest folder set"):
        await call(CALIBREWEB, "calibreweb_ingest", {})
    with pytest.raises(ToolError, match=r"cannot be read \(FileNotFoundError\)") as raised:
        await call(CALIBREWEB, "calibreweb_ingest", {}, files=[tmp_path / "gone"])
    assert str(tmp_path) not in str(raised.value)


def test_a_name_the_file_system_could_not_decode_is_replaced() -> None:
    assert cw._shown(("a", "b\udcff.epub")) == "a/b\ufffd.epub"


def test_a_time_out_of_range_is_unknown() -> None:
    assert cw._modified(1e20) is None
    assert cw._modified(0) == "1970-01-01T00:00:00Z"


def test_the_ingest_folder_is_an_optional_absolute_path() -> None:
    assert cw.paths(cw.Options()) == []
    [folder] = cw.paths(cw.Options(ingest_folder="/books/ingest"))
    assert (folder, type(folder)) == (Path("/books/ingest"), Folder)
    for bad in ("relative/path", "/", "/a\nb"):
        with pytest.raises(ValidationError):
            cw.Options(ingest_folder=bad)
    with pytest.raises(ValidationError):
        cw.Options.model_validate({"ingest_folder": "/x", "other": 1})
    with pytest.raises(TypeError):
        cw.paths(cw.FindInput(words="x"))


def plan_for(folder: Path | None) -> inst.TestPlan:
    options = {"ingest_folder": str(folder)} if folder is not None else {}
    instance = Instance(
        kind="calibreweb", name="main", url="http://192.0.2.10:8083", options=options
    )
    return inst.TestPlan(instance, CALIBREWEB, {})


async def run_test(tmp_path: Path, plan: inst.TestPlan, status: int) -> tuple[str, str | None]:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == STATS
        return httpx.Response(status, json=COUNTED)

    result = await inst.run_test(
        plan,
        {"username": FAKE_USER, "password": FAKE_PASSWORD},
        httpx.MockTransport(answer),
        Database(tmp_path / "mcparr.db"),
        open_credential_file(tmp_path, create=True),
        LoginLocks(),
    )
    return result.state, result.detail


async def test_the_test_button_checks_the_ingest_folder_after_the_probe(tmp_path: Path) -> None:
    folder = tmp_path / "ingest"
    assert (await run_test(tmp_path, plan_for(None), 200))[0] == "ok"
    state, detail = await run_test(tmp_path, plan_for(folder), 200)
    assert state == "error"
    assert "is not there" in (detail or "")
    folder.mkdir()
    assert (await run_test(tmp_path, plan_for(folder), 200))[0] == "ok"
    # A failed probe is reported first.
    folder.rmdir()
    state, detail = await run_test(tmp_path, plan_for(folder), 401)
    assert state == "error"
    assert "is not there" not in (detail or "")


async def test_the_test_button_reads_no_more_than_the_kind_allows(tmp_path: Path) -> None:
    # #70: COUNTED as JSON is longer than 10 bytes.
    plan = plan_for(None)
    small = dataclasses.replace(CALIBREWEB, max_response_bytes=10)
    state, detail = await run_test(tmp_path, dataclasses.replace(plan, kind=small), 200)
    assert (state, detail) == ("unreachable", "response too large")


async def test_the_test_button_refuses_a_file_as_the_ingest_folder(tmp_path: Path) -> None:
    # #72: the tool would fail with NotADirectoryError.
    (tmp_path / "ingest").write_bytes(b"")
    state, detail = await run_test(tmp_path, plan_for(tmp_path / "ingest"), 200)
    assert (state, detail) == ("error", f"{tmp_path / 'ingest'} is not a folder")


async def test_too_many_stuck_reads_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #186: with every read place taken, the tool fails at once.
    monkeypatch.setattr(files, "_reads", threading.BoundedSemaphore(1))
    files._reads.acquire()
    with pytest.raises(ToolError, match="FileReadsStuckError"):
        await call(CALIBREWEB, "calibreweb_ingest", {}, files=[tmp_path])


async def test_only_a_book_that_shows_each_word_is_returned_and_counted() -> None:
    books = feed(
        entry(title="Dune", authors=("Frank Herbert",)),
        entry(title="Dune Messiah", authors=("Frank Herbert",)),
        entry(title="Emma", authors=("Jane Austen",), extra="<category term='Dune' label='Dune'/>"),
        entry(title="Other", authors=("A. Writer",)),
    )

    async def ask(words: str, **more: object) -> cw.Books:
        output, _ = await call(
            CALIBREWEB, "calibreweb_find", answers(**{SEARCH: books}), {"words": words, **more}
        )
        assert isinstance(output, cw.Books)
        return output

    # "Emma" matches Dune only through a tag the answer does not show: it is not a match.
    found = await ask("dune")
    assert [b.title for b in found.books] == [
        "<<untrusted:calibreweb.book.title>>Dune<</>>",
        "<<untrusted:calibreweb.book.title>>Dune Messiah<</>>",
    ]
    # The words of a fence are not in the book: "untrusted" finds nothing.
    assert (await ask("untrusted")).total == 0
    assert (found.total, found.returned, found.truncated) == (2, 2, False)
    # A word in the title and another in the authors both count, in any case.
    assert (await ask("HERBERT dune messiah")).total == 1
    # A word found only in a hidden field gives the answer of a word found nowhere.
    hidden, nowhere = await ask("austen jane tag-only"), await ask("zzz")
    assert hidden.model_dump() == nowhere.model_dump() | {"instance": hidden.instance}
    paged = await ask("dune", limit=1, offset=1)
    assert (paged.total, paged.returned, paged.truncated) == (2, 1, False)


@pytest.mark.parametrize(
    ("title", "authors", "words"),
    [
        ("Dvořák: A Life", ("Someone",), "dvorak"),
        ("Jane Eyre", ("Charlotte Brontë",), "bronte"),
        ("It's a Wonderful Life", ("Someone",), "its"),
        ("Jean-Paul", ("Someone",), "jean paul"),
        ("Jean-Paul", ("Someone",), "JEANPAUL"),
        ("Война и мир", ("Толстой",), "война"),
    ],
)
async def test_accents_case_and_punctuation_do_not_hide_a_book(
    title: str, authors: tuple[str, ...], words: str
) -> None:
    page = feed(entry(title=title, authors=authors))
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: page}), {"words": words}
    )
    assert isinstance(output, cw.Books)
    assert output.total == 1


async def test_a_book_found_only_by_transliteration_is_not_returned() -> None:
    page = feed(entry(title="Война и мир", authors=("Толстой",)))
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: page}), {"words": "voina"}
    )
    assert isinstance(output, cw.Books)
    assert (output.total, output.returned) == (0, 0)


async def test_a_held_word_in_a_title_matches_what_is_shown_and_not_what_is_held() -> None:
    held = "Zq7-fake-password-0000"
    page = feed(entry(title=f"Notes {held} here"))
    with holding(HeldSecrets([held])):
        by_value, _ = await call(
            CALIBREWEB, "calibreweb_find", answers(**{SEARCH: page}), {"words": held}
        )
        by_notes, _ = await call(
            CALIBREWEB, "calibreweb_find", answers(**{SEARCH: page}), {"words": "notes"}
        )
    assert isinstance(by_value, cw.Books)
    assert isinstance(by_notes, cw.Books)
    assert (by_value.total, by_value.returned) == (0, 0)
    assert by_notes.total == 1
    assert held not in dumped(by_notes)


async def test_far_past_the_end_a_search_has_the_same_total_and_no_book() -> None:
    page = feed(*(entry() for _ in range(3)))
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: page}), {"words": "book", "offset": 9000}
    )
    assert isinstance(output, cw.Books)
    assert (output.total, output.returned, output.truncated) == (3, 0, False)


async def test_aesop_finds_the_book_whose_title_starts_with_a_ligature() -> None:
    page = feed(entry(title="Æsop's Fables"), entry(title="Łódź Stories", authors=("Đorđe",)))
    for words, total in (("aesop", 1), ("lodz", 1), ("djordje", 0), ("dorde", 1)):
        output, _ = await call(
            CALIBREWEB, "calibreweb_find", answers(**{SEARCH: page}), {"words": words}
        )
        assert isinstance(output, cw.Books)
        assert output.total == total, words


@pytest.mark.parametrize(("matches", "said"), [(0, True), (1, True), (2, True), (3, False)])
async def test_a_search_with_few_books_says_what_it_does_not_look_at(
    matches: int, said: bool
) -> None:
    page = feed(*(entry() for _ in range(matches)))
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: page}), {"words": "book"}
    )
    assert isinstance(output, cw.Found)
    assert (cw.NOT_FOUND_BY in output.own_notes()) is said
    assert (cw.NOT_FOUND_BY in output.text()) is said


async def test_the_cut_notice_of_a_long_title_is_not_something_to_search_for() -> None:
    page = feed(entry(title="Ab " * 200))
    for words, total in (("truncated", 0), ("ab", 1)):
        output, _ = await call(
            CALIBREWEB, "calibreweb_find", answers(**{SEARCH: page}), {"words": words}
        )
        assert isinstance(output, cw.Books)
        assert output.total == total, words


async def test_words_that_match_no_book_do_not_read_as_an_empty_library() -> None:
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed()}), {"words": "zzqx"}
    )
    assert output.text().splitlines()[0] == (
        "calibreweb main: no book's title or authors match the words"
    )
