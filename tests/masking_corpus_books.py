"""The realistic corpus for the books and files group's move to the shared masker (#333, step 3).

The group is ReadMeABook, Calibre-Web, OpenAudible and qbit_manage. Each case is one text a tool
of the group returns, through the function that returns it: ReadMeABook's request title and
author, Calibre-Web's OPDS book title and author and its ingest file path, OpenAudible's
"downloading" and "converting" text, a finished job's title in its log and a library book's text,
and qbit_manage's count label.

The texts are release-like names, book and author names that look like logins or addresses, feed
text, ingest paths, job and error text with addresses and logins, and header lines with and
without a space after the colon. All values are fake.

``python tests/masking_corpus_books.py --write`` writes each case and what the checkout returns
for it, under every mode of :data:`MODES`, to :data:`SNAPSHOT`: run on a checkout of main
(:data:`COMMIT`), under two hash seeds that must agree. ``python tests/masking_corpus_books.py``
prints, as JSON, what this checkout returns for the snapshot's cases.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from kind_harness import FAKE_KEY, FAKE_PASSWORD

from mcparr.kinds import calibreweb, openaudible, qbitmanage, readmeabook
from mcparr.kinds.common import text
from mcparr.kinds.logtext import Record
from mcparr.safety.redact import HeldSecrets, holding

HERE = Path(__file__).parent
SNAPSHOT = HERE / "safety" / "data" / "books_main_2871863.json"
COMMIT = "2871863"

RMAB_TOKEN = "rmab_fakeToken0000000000000000"
# Held by the group's instances: a key, ReadMeABook's token and Calibre-Web's password.
KEYS = (FAKE_KEY, RMAB_TOKEN, FAKE_PASSWORD)
# Short passwords that are also words in book titles.
WORDS = ("plex", "movies")
# Values held only as a user name: Calibre-Web's own login is a common word.
USER_NAMES = ("admin", "reader", "dashboard")
MODES: dict[str, tuple[str, ...]] = {
    "nothing": (),
    "keys": KEYS,
    "words": (*KEYS, *WORDS),
    "names": (*KEYS, *WORDS, *USER_NAMES),
}

TITLES = (
    "The Hobbit",
    "Dune",
    "Project Hail Mary",
    "The Name of the Wind",
    "Harry Potter and the Philosopher's Stone",
    "Mistborn: The Final Empire",
    "Dune Messiah (Dune Chronicles, Book 2)",
    "Neuromancer",
    "1984",
    "The Hitchhiker's Guide to the Galaxy",
    "Words of Radiance (The Stormlight Archive, Book 2)",
    "A Game of Thrones: Book One of A Song of Ice and Fire",
    "Les Mis\u00e9rables",
    "\u0412\u043e\u0439\u043d\u0430 \u0438 \u043c\u0438\u0440",
    "\u543e\u8f29\u306f\u732b\u3067\u3042\u308b",
    "Cien a\u00f1os de soledad",
    "Atomic Habits: Tiny Changes, Remarkable Results",
    "Sapiens: A Brief History of Humankind",
    "Why We Sleep",
    "The Pragmatic Programmer, 20th Anniversary Edition",
    "Designing Data-Intensive Applications",
    "Linux Basics for Hackers",
    "Network Security: Admin Guide",
    "The Admin's Handbook to 192.0.2.0/24",
    "Movies and Meaning: A Cultural History of the Cinema",
    "Plex: A Novel",
    "Plexiglass Dreams",
    "The Reader",
    "The Reader's Companion",
    "Dashboard Confessional",
    "Calibre for Dummies",
    "Contact the author: author@example.com",
    "Letters to admin@example.org",
    "Visit https://example.com/books for more",
    "http://192.0.2.5/book",
    "Server at 2001:db8::5 is down",
    "How to Win Friends and Influence People",
    "Show.Name.S01E02.1080p.WEB-DL.DDP5.1.H.264-GRP",
    "Author Name - Book Title (2018) [EPUB]",
    "Author Name - Book Title (2018) (Narrated by Reader Name) [M4B 64kbps]",
    "[a1b2c3d4e5f6a7b8] Book Title",
    "Book Title 8c212779b4abde7c6bc608063a0d008b7e40ce32",
    "The Lord of the Rings: " + "Fellowship of the Ring " * 14,
    "A",
    "Chapter 1: It Was a Dark and Stormy Night",
)
NAMES = (
    "J. R. R. Tolkien",
    "Frank Herbert",
    "Brandon Sanderson",
    "Andy Weir",
    "Patrick Rothfuss",
    "Ursula K. Le Guin",
    "N. K. Jemisin",
    "Doe, Jane",
    "Brandon Sanderson, Michael Kramer, Kate Reading",
    "Isaac Asimov",
    "Gabriel Garc\u00eda M\u00e1rquez",
    "\u041b\u0435\u0432 \u0422\u043e\u043b\u0441\u0442\u043e\u0439",
    "jdoe",
    "john.doe",
    "jdoe@example.com",
    "@jdoe",
    "J. Doe (jdoe)",
    "Alice Smith <alice@example.com>",
    "admin",
    "Admin",
    "root",
    "reader",
    "The Reader",
    "plex",
    "Movies",
    "Plex Media Productions",
    "Dashboard",
    "Calibre Team",
    "user_8812",
    "xX_book_lover_Xx",
    "Narrator 192.0.2.7",
    "Wheel of Time Series",
    "The Stormlight Archive",
    "Book 2.5",
)
# Text a service writes about what it is doing or what went wrong, and header lines.
COMMON = (
    "Connection refused to 192.0.2.5:8080",
    "Error: connect ECONNREFUSED 203.0.113.9:443",
    "HTTP 401 for https://admin:fake-password-0000@203.0.113.5/opds",
    "GET http://192.0.2.5:8080/opds/search?query=dune&apikey=fake-api-key-0000",
    "Authorization: Bearer rmab_fakeToken0000000000000000",
    "Authorization:Bearer rmab_fakeToken0000000000000000",
    "X-Plex-Token: abc123abc123abc123ab",
    "X-Plex-Token:abc123abc123abc123ab",
    "Plex Media Server on nas.example.net: X-Plex-Token:abc123",
    # A header with no space after its colon, in a text that also holds a held value.
    "X-Plex-Token:abc123abc123abc123ab for key fake-api-key-0000",
    "Cookie:SID=fake-session-0000 retried with fake-password-0000",
    "Authorization:Bearer rmab_fakeToken0000000000000000 as reader",
    "reader X-Api-Key:fake-api-key-0000 from 192.0.2.5",
    "Cookie: SID=fake-session-0000 and fake-password-0000",
    # Nothing held: a header's value is hidden, and the cut at 300 falls inside its marker.
    "word " * 56 + "Authorization: Bearer fake-token-0000",
    "Cookie: SID=fake-session-0000; path=/",
    "Cookie:SID=fake-session-0000",
    "Set-Cookie: session=fake-session-0000; HttpOnly",
    "X-Api-Key:fake-api-key-0000",
    "X-Api-Key: fake-api-key-0000",
    "user admin logged in from 198.51.100.7",
    "Login failed for reader (2001:db8::5)",
    "Login failed for reader at 198.51.100.7 with password fake-password-0000",
    "/config/OpenAudible/books/The Hobbit.m4b",
    "/data/audiobooks/Author Name/Book Title/Book Title.m4b",
    "C:\\Users\\jdoe\\Documents\\Book.epub",
    "ffmpeg exited with code 1: /usr/bin/ffmpeg -activation_bytes 1a2b3c4d -i /data/x.aax",
    "mailto:ops@example.org",
    "jane.doe@example.com sent this",
    "token=fake-token-0000",
    "password=fake-password-0000",
    "api_key=fake-api-key-0000&page=2",
    "Retry in 30 seconds",
    "Done",
    "Download failed: timeout after 30s",
    "Timed out contacting api.example.com",
    "0123456789abcdef0123456789abcdef",
    "Line one\nLine two at 192.0.2.5\nX-Plex-Token:abc123",
    "Line one\r\nCookie:SID=fake-session-0000\r\nLine three",
    "Plex and chill",
    "plex",
    "PLEX",
    "watch movies at home",
    "MOVIES",
    "Moviesaurus",
    "router admin page",
    "ADMIN console",
    "the reader's digest",
    "Readers wanted",
    "Dashboard: 3 items",
    # A held key written in forms the redactor does not look for (bar 2).
    "fake&#45;api&#45;key&#45;0000",
    "fake%2Dapi%2Dkey%2D0000",
    "FAKE-API-KEY-0000",
    "fake-api-\u200bkey-0000",
    f"Stored with key {FAKE_KEY}",
    # The cut: a held value that straddles the end of a long text.
    "word " * 59 + "fake-password-0000 tail",
    "word " * 58 + "fake-api-key-0000 and 192.0.2.5",
)
PATHS = (
    "old.epub",
    "Some Author/book.mobi",
    "coming.epub.part",
    "old.epub.cwa.json",
    "gone.pdf.cwa.failed.json",
    "Author Name - Book Title (2020) (retail).epub",
    "downloads/The.Hobbit.1937.epub",
    "Brandon Sanderson/Mistborn/Mistborn - The Final Empire.epub",
    "9780000000000.epub",
    "admin/Title.epub",
    "reader/uploads/Title.epub",
    "plex/movies/Title.epub",
    "user@example.com/Title.epub",
    "jdoe/Documents/Book.pdf",
    "192.0.2.5 notes.txt",
    "backup 2001:db8::1.zip",
    "Title__by__Author__fake-api-key-0000.epub",
    "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6.epub",
    "tmp_8c212779b4abde7c6bc608063a0d008b7e40ce32.epub",
    "book (1).epub.crdownload",
    "X-Plex-Token:abc123.txt",
    "Authorization: Bearer fake-token-0000.txt",
    "Cookie:SID=fake-session-0000.txt",
    "title with\nnewline.epub",
    "\u041b\u0435\u0432/\u0412\u043e\u0439\u043d\u0430.epub",
    "\u543e\u8f29\u306f\u732b\u3067\u3042\u308b.mobi",
    "a/b/c/d/e/f/" + "deep-folder/" * 20 + "file.epub",
    "folder with spaces/Book Title - Author.azw3",
)
JOBS = (
    "The Hobbit",
    "Dune (Unabridged)",
    "Project Hail Mary",
    "Harry Potter and the Philosopher's Stone",
    "Book Title 45%",
    "Book Title: converting to M4B",
    "Downloading Book Title (3 of 12)",
    "Converting Book Title",
    "Book Title.aax -> Book Title.m4b",
    "Sapiens: A Brief History of Humankind",
    "Atomic Habits",
    "The Reader",
    "Movies and Meaning",
    "Plex: A Novel",
    "Admin Guide",
    "Error: Book Title failed: 401 for https://admin:fake-password-0000@203.0.113.5/",
    "Error: connect ECONNREFUSED 203.0.113.9:443",
    "Failed for reader at 198.51.100.7",
    "Book Title for user@example.com",
    "Book Title at http://192.0.2.5:8080/x?token=fake-token-0000",
    "Book Title X-Plex-Token:abc123",
)
LABELS = (
    "Torrents Categorized",
    "Torrents Tagged",
    "noHL Torrents Tagged",
    "Unregistered Torrents Removed",
    "Torrents Tagged with tracker.example.org",
    "Torrents Tagged with https://tracker.example.org/9f8e7d6c5b4a39281706f5e4d3c2b1a0/announce",
    "Torrents Tagged with https://tracker.example.net/announce?passkey=fake-passkey-0000",
    "Orphaned Files Deleted from /data/torrents",
    "Torrents Tagged with 192.0.2.5",
    "Torrents Tagged with admin",
    "Torrents Tagged with plex",
    "Torrents Tagged with movies",
    "Movies Torrents Categorized",
    "Torrents Tagged with user@example.com",
    "Torrents with X-Plex-Token:abc123",
    "Torrents with Cookie:SID=fake-session-0000",
    "Tag " + "long " * 25,
    "Share Limits Updated",
    "Cross-seed Torrents Tagged",
    "Torrents Tagged fake-api-key-0000",
)

SEQUENCES = ("1", "2", "2.5", "10", "0.5", "Book 1", "plex", "movies", "admin", "reader")
AUDIO_TYPES = ("AAX", "M4B", "MP3", "M4A", "PLEX", "MOVIES", "ADMIN", "READER")

Case = tuple[str, str, str]  # service, field, text


def cases() -> list[Case]:
    """Every case, in a fixed order, each (service, field, text)."""
    found: list[Case] = []
    for t in (*TITLES, *COMMON):
        found += [("readmeabook", "request.title", t), ("calibreweb", "book.title", t)]
    for n in (*NAMES, *COMMON[:20]):
        found += [("readmeabook", "request.author", n), ("calibreweb", "book.author", n)]
    found += [("calibreweb", "ingest.file", p) for p in (*PATHS, *COMMON)]
    for j in (*JOBS, *COMMON):
        found += [
            ("openaudible", "status.downloading", j),
            ("openaudible", "status.converting", j),
            ("openaudible", "event.title", j),
        ]
    for t in (*TITLES, *COMMON):
        found.append(("openaudible", "book.title", t))
    for n in (*NAMES, *COMMON[:20]):
        found += [("openaudible", "book.author", n), ("openaudible", "book.narrator", n)]
        found.append(("openaudible", "book.series", n))
    found += [("openaudible", "book.series_sequence", v) for v in SEQUENCES]
    found += [("openaudible", "book.audio_type", v) for v in AUDIO_TYPES]
    # A label is one log line's text, at most 100 characters: the pattern qbit_manage's reader uses.
    labels = [m for m in (*LABELS, *COMMON) if qbitmanage._COUNT.fullmatch(f"Total {m}: 3")]
    found += [("qbitmanage", "count.label", label) for label in labels]
    return found


def held(mode: str) -> HeldSecrets:
    """The values :data:`MODES` names for ``mode``: the user names watched (#300) and, where the
    redactor knows them (since #333), held as user names only."""
    values = MODES[mode]
    if "user_names" in inspect.signature(HeldSecrets).parameters:
        return HeldSecrets(values, watch=USER_NAMES, user_names=USER_NAMES)
    return HeldSecrets(values, watch=USER_NAMES)


def _calibre_book(field: str, value: str) -> str | None:
    """Calibre-Web's ``_book`` over an OPDS entry holding ``value`` as its title or author."""
    from defusedxml.ElementTree import fromstring

    title, author = (value, "A") if field == "book.title" else ("T", value)
    feed = (
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
        f"<title>{escape(title)}</title><id>urn:uuid:11111111-2222-3333-4444-555555555555</id>"
        f"<author><name>{escape(author)}</name></author></entry></feed>"
    )
    [entry] = fromstring(feed, forbid_dtd=True)
    book = calibreweb._book(entry)
    return book.title if field == "book.title" else book.authors[0] if book.authors else None


def _openaudible_log(title: str) -> str:
    stats = "size:1 remain:0 success:1 fail:0 threads:1 jobs:1"
    message = f"DownloadQueue completed:{title} DownloadQueue {stats}"
    return (
        "<log>\n<record>\n  <date>2026-12-16T13:00:00.123456789Z</date>\n"
        "  <level>INFO</level>\n  <class>org.openaudible.Audible</class>\n"
        "  <method>jobCompleted</method>\n"
        f"  <message>{escape(message)}</message>\n</record>\n"
    )


def _one(service: str, field: str, value: str) -> str | None:
    """What the group's tool function returns for ``value`` in ``field``."""
    if service == "readmeabook":
        key = "title" if field == "request.title" else "author"
        request = readmeabook._request({"audiobook": {key: value}})
        return request.title if key == "title" else request.author
    if service == "calibreweb" and field == "ingest.file":
        return text(calibreweb.KIND, field, calibreweb._shown(value.split("/"))) or ""
    if service == "calibreweb":
        return _calibre_book(field, value)
    if service == "qbitmanage":
        [count] = qbitmanage._summary([Record("2026-12-16 09:00:00", f"Total {value}: 3")])[1]
        return count.label
    if field in ("status.downloading", "status.converting"):
        key = field.removeprefix("status.").capitalize()
        content = json.dumps({"status": {key: value}}).encode()
        state = openaudible.status(content, 0.0)
        return state.downloading if key == "Downloading" else state.converting
    if field == "event.title":
        [event] = openaudible.log(_openaudible_log(value).encode())[0]
        return event.title
    if field == "book.series_sequence":
        return openaudible._book({"series_name": "S", "series_sequence": value}).sequence
    if field == "book.audio_type":
        types = openaudible._book({}, (value,)).audio_types
        return types[0] if types else None
    fields = {
        "book.title": "title",
        "book.author": "author",
        "book.narrator": "narrated_by",
        "book.series": "series_name",
    }
    book = openaudible._book({fields[field]: value})
    return {
        "book.title": book.title,
        "book.author": book.author,
        "book.narrator": book.narrator,
        "book.series": book.series,
    }[field]


def returned(listed: list[Case], mode: str) -> list[str | None]:
    """What each case returns while MCParr holds the values of ``mode``."""
    with holding(held(mode)):
        return [_one(*case) for case in listed]


def run(listed: list[Case]) -> dict[str, list[str | None]]:
    return {mode: returned(listed, mode) for mode in MODES}


def main(arguments: list[str]) -> None:
    if "--write" in arguments:
        listed = cases()
        snapshot: dict[str, Any] = {
            "commit": COMMIT,
            "modes": {mode: list(values) for mode, values in MODES.items()},
            "user_names": list(USER_NAMES),
            "cases": [list(case) for case in listed],
            "returned": run(listed),
        }
        SNAPSHOT.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False) + "\n")
        return
    listed = [(s, f, t) for s, f, t in json.loads(SNAPSHOT.read_text())["cases"]]
    sys.stdout.write(json.dumps(run(listed)))


if __name__ == "__main__":
    main(sys.argv[1:])
