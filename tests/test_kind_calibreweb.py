"""Calibre-Web: its OPDS request list (R1; no writing GET, cover, metadata or updater request),
Basic authentication, safe XML parsing, and the book projection (R4, R5)."""

from __future__ import annotations

import base64
import time
from xml.sax.saxutils import escape

import httpx
import pytest
from kind_harness import FAKE_KEY, FAKE_PASSWORD, FAKE_USER, call, dumped
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds import calibreweb as cw
from mcparr.kinds.calibreweb import CALIBREWEB, REQUESTS
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolError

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
        ("GET", "/opds/new", (), ()),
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
        "/opds/new?offset=60",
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
    ]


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


# --- calibreweb_recent ---------------------------------------------------------------------------


async def test_recent_books_are_projected_without_comments_tags_or_links() -> None:
    output, context = await call(CALIBREWEB, "calibreweb_recent", answers())
    assert isinstance(output, cw.Books)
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
    assert (output.total, output.returned, output.truncated) == (120, 2, True)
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
    assert output.text().splitlines()[0] == "calibreweb main: 2 of 120 books"


async def test_recent_is_cut_to_the_limit_and_marks_a_next_page() -> None:
    page = feed(*(entry(uuid=UUID1) for _ in range(5)), next_page=True)
    output, _ = await call(CALIBREWEB, "calibreweb_recent", answers(**{RECENT: page}), {"limit": 3})
    assert isinstance(output, cw.Books)
    assert (output.total, output.returned, output.truncated) == (120, 3, True)


@pytest.mark.parametrize(
    ("page", "books", "total", "truncated"),
    [
        (feed(FIRST, SECOND), 2, 2, False),  # the whole library
        (feed(FIRST, SECOND, next_page=True), 2, 3, True),  # a count below what Calibre-Web has
        (feed(FIRST, SECOND), None, 2, False),  # no count
    ],
)
async def test_the_total_is_never_below_what_was_seen(
    page: bytes, books: int | None, total: int, truncated: bool
) -> None:
    output, _ = await call(
        CALIBREWEB,
        "calibreweb_recent",
        answers(**{RECENT: page, STATS: {**COUNTED, "books": books}}),
    )
    assert isinstance(output, cw.Books)
    assert (output.total, output.returned, output.truncated) == (total, 2, truncated)


# --- calibreweb_find ---------------------------------------------------------------------------


async def test_search_sends_only_the_query() -> None:
    output, context = await call(
        CALIBREWEB, "calibreweb_find", answers(), {"words": "  example / ? & book  "}
    )
    assert isinstance(output, cw.Books)
    [sent] = context.sent
    assert sent.url.path == SEARCH
    assert dict(sent.url.params) == {"query": "example / ? & book"}
    assert (output.total, output.returned, output.truncated) == (2, 2, False)


async def test_search_counts_every_match_and_returns_the_limit() -> None:
    many = feed(*(entry() for _ in range(7)))
    output, _ = await call(
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: many}), {"words": "x", "limit": 5}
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
        {"words": "x", "offset": 60},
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
        CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(odd, bare)}), {"words": "x"}
    )
    assert isinstance(output, cw.Books)
    first, second = output.books
    assert first.title is None
    assert first.uuid is None
    assert first.authors == [
        f"<<untrusted:calibreweb.book.author>>Author {n}<</>>" for n in range(10)
    ]
    assert (first.updated, first.published) == (None, None)
    assert (first.book_id, first.formats) == (9, ["azw3"])
    assert second.model_dump() == {
        "book_id": None,
        "uuid": None,
        "title": None,
        "authors": [],
        "updated": None,
        "published": None,
        "formats": [],
    }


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
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        naive = entry(updated="2026-12-10T08:00:00")
        output, _ = await call(
            CALIBREWEB, "calibreweb_find", answers(**{SEARCH: feed(naive)}), {"words": "x"}
        )
    finally:
        monkeypatch.undo()
        time.tzset()
    assert isinstance(output, cw.Books)
    assert output.books[0].updated == "2026-12-10T08:00:00Z"
