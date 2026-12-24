"""The realistic corpus for autobrr's move to the shared masker (#333, step 7).

Each row is one question to the kind's own functions: the connection errors of an IRC network and
of its channels (read with the network's own nick, password, invite command, bouncer and proxy, as
``/api/irc`` gives them), the rejections of a release, and the names of a release, a filter, an
indexer and a filter's match fields. The errors are what an IRC client, a TLS stack, a SOCKS proxy
and a bouncer say, with the held values in the forms an app writes them. All values are fake, from
the documentation address ranges.

:data:`MUST_STAY_HIDDEN` lists the lines that today's host-name pass, its rule for a nick followed
by digits, and its rule for a short network value hide, and the part of each that must stay hidden
once the kind moves: none of them is a held value, so the shared masker, which hides only what a
call declares, would show them.

Run it as ``python tests/masking_autobrr.py`` (see :mod:`masking_kinds`).
"""

from __future__ import annotations

import masking_kinds
from masking_kinds import Answer, Row

from mcparr.kinds import autobrr as ab
from mcparr.safety.masker import Category, Declared
from mcparr.safety.redact import REDACTED_HOST, holding

KIND = "autobrr"
KEY = "fake-api-key-0000"

# Networks as /api/irc gives them. The first has every identifying field, the second a nick of
# three letters, the third values of four to seven characters, the fourth an address for a server.
NETWORKS: tuple[dict[str, object], ...] = (
    {
        "name": "ExampleNet",
        "server": "irc.example.net",
        "pass": "ircpass-8f3a2c",
        "nick": "demo_bot",
        "current_nick": "demo_bot",
        "preferred_nick": "demo_bot",
        "invite_command": "PRIVMSG ExampleBot :!invite demo_bot inv-key-77ab12",
        "bouncer_addr": "",
        "auth": {"account": "demoacct", "password": "ns-pass-5521"},
        "proxy": {
            "name": "edge",
            "addr": "198.51.100.9:1080",
            "user": "proxyuser",
            "pass": "px-9921",
        },
    },
    {
        "name": "OtherNet",
        "server": "irc.example.org",
        "pass": "",
        "nick": "bob",
        "current_nick": "bob",
        "preferred_nick": "bob",
        "invite_command": "/msg Announcer invite bob k1",
        "bouncer_addr": "bnc.example.net:7000",
        "auth": {"account": "bob", "password": ""},
    },
    {
        "name": "FourNet",
        "server": "ircs.example.com",
        "pass": "",
        "nick": "luna",
        "current_nick": "luna",
        "preferred_nick": "luna",
        "invite_command": "",
        "bouncer_addr": "",
        "auth": {"account": "kestrel", "password": "ns1x"},
    },
    {
        "name": "AddrNet",
        "server": "198.51.100.40",
        "pass": "alice-secret-pass",
        "nick": "Alice_Fake",
        "current_nick": "Alice_Fake",
        "preferred_nick": "Alice_Fake",
        "invite_command": "",
        "bouncer_addr": "",
        "auth": {"account": "alicefake", "password": "alice-ns-pw-3"},
    },
)
# A template: {host}, {nick}, {account}, {password} and {ip} are the network's own.
ERRORS = (
    "dial tcp {host}:6697: connect: connection refused",
    "dial tcp 192.0.2.77:6697: i/o timeout",
    "lookup {host} on 192.0.2.53:53: no such host",
    "read tcp 192.0.2.10:51234->192.0.2.77:6697: read: connection reset by peer",
    "ERROR :Closing Link: {nick}[192.0.2.10] (Ping timeout: 240 seconds)",
    "ERROR :Closing Link: {nick}[~{nick}@192.0.2.10] (Banned)",
    "{host} 433 * {nick} :Nickname is already in use.",
    "Nickname {nick} is already in use, trying {nick}_",
    "NickServ: Invalid password for {account}.",
    "NickServ!NickServ@services.example.net NOTICE {nick} :Password incorrect for {account}",
    "SASL authentication failed for {account}: invalid credentials",
    "SASL authentication failed: Invalid account credentials ({account}/{password})",
    "identify failed: you sent password {password} for account {account}",
    "{host} 464 {nick} :Password incorrect",
    "{host} 474 {nick} #announce :Cannot join channel (+b) - you are banned",
    "invite command failed: ExampleBot says invalid key inv-key-77ab12 for {nick}",
    "proxyconnect tcp: dial tcp 198.51.100.9:1080: connect: connection refused",
    "socks5://proxyuser:px-9921@198.51.100.9:1080: authentication failed",
    "{nick}!~{nick}@192.0.2.10 QUIT :Ping timeout: 240 seconds",
    "{nick}@{host} disconnected",
    "user:{password}@{host} refused (address 192.0.2.77)",
    "irc://{nick}:{password}@{host}:6697/ not reachable",
    "connect to 2001:db8::7 port 6697 failed: Network is unreachable",
    "NOTICE AUTH :*** Could not resolve your hostname; using your IP address (192.0.2.10) instead.",
    "Welcome to the ExampleNet IRC Network {nick}!~{nick}@192.0.2.10",
    "Registration timed out while authenticating {account}@{host}",
    "[irc] {nick} failed to join #announce on {host}:6697: Cannot join channel (+r)",
    "EOF",
    "Authorization: Bearer fake-token-0000",
    "Request headers: X-Api-Key:" + KEY,
)
# The held keys in the forms an app writes them.
FORMS = (
    f"api error: key {KEY}",
    f"api error: key {KEY.upper()}",
    "api error: key fake%2Dapi%2Dkey%2D0000",
    "api error: key fake\\u002dapi-key-0000",
    "api error: key fake&#45;api-key-0000",
    "api error: key fake-api\u200b-key-0000",
    "api error: login admin password fake-password-0000",
    "api error: ab12cd34ef56ab12cd34ef56ab12cd34 refused for user mcparr",
    "Plex Media Server and Library 'Movies' refused dashboard",
)
# What no network value or held value names, and today's host-name pass hides: a host the error
# names, which a call cannot declare. The last part of each must stay hidden.
HOSTS = (
    ("x509: certificate is valid for ircd.example.org, not irc.example.net", "ircd.example.org"),
    ('Get "https://relay.example.net/status": context deadline exceeded', "relay.example.net"),
    ("lookup jdoe.ddns.example: no such host", "jdoe.ddns.example"),
    ("websocket: bad handshake from edge.example.com", "edge.example.com"),
    ("bouncer bnc2.example.net:7000 refused: user not found", "bnc2.example.net"),
    ("ops@mail.example.org refused the connection", "mail.example.org"),
)
# A nick followed by digits (the alternative nick an IRC server asks for): today's rule hides the
# nick in it, and shows the digits.
NICKS = (
    "Nickname bob is taken, using bob12",
    "433 * bob12 :Nickname is already in use",
    "ERROR :Closing Link: bob2[192.0.2.10] (Ping timeout)",
    "bob_ was dropped; bob_0 joined #announce",
)
# A network value of 4 to 7 characters inside a longer word: today it is hidden anywhere.
SHORT_VALUES = (
    "lunaris joined #announce",
    "the kestrels left; kestrelnet is down",
    "ns1xyz rejected the identify",
    "dial tcp relay-luna.example.net:6697: connection refused",
)
REJECTIONS = (
    "size not matched: release size 120.5 GB, max 80 GB",
    "match releases: got Show.Name.S01E02.720p.WEB-DL-GRP want Other.Show*",
    "except releases: matched 'Show.Name.S01E02.720p.WEB-DL.DDP5.1.H.264-NTb' on *720p*",
    "uploader not matched: got ExampleUser01 want TrustedUploader",
    'push error: Post "http://192.0.2.10:8080/api/v2/torrents/add": connect: connection refused',
    "push error: 403 Forbidden from http://203.0.113.5:7878/api/v3/release/push?apikey=" + KEY,
    "push error: sonarr returned 401 (X-Api-Key: " + KEY + ")",
    "action error: path /mnt/downloads/tv/Show.Name does not exist",
    "match description: matched 'Reported by user jdoe@example.org'",
    "push rejected: Plex Show S02E05 already in Library 'Movies' (admin)",
)
RELEASES = (
    "Show.Name.S01E02.1080p.WEB-DL.DDP5.1.H.264-NTb",
    "Movie.Name.2021.2160p.UHD.BluRay.REMUX.HDR.HEVC.Atmos-FraMeSToR",
    "Movie.Name.2021.1080p.BluRay.x264-GRP",
    "Artist - Album Name (2020) [FLAC 24bit]",
    "[SubGroup] Anime Title - 12 [1080p][HEVC][A1B2C3D4]",
    "Plex.Movies.Compilation.2018.720p.BluRay.x264-GRP",
    "Admin.Of.The.Dead.2020.1080p.BluRay.x264-GRP",
    "Show.Name.2024.S01E05.PROPER.1080p.WEB.h264-ETHEL",
)
NAMES = (
    ("network.name", "ExampleNet"),
    ("network.name", "198.51.100.40 secondary"),
    ("network.name", "Plex IRC"),
    ("filter.name", "TV 1080p"),
    ("filter.name", "Movies 4K Freeleech"),
    ("filter.name", "dashboard filter"),
    ("indexer.name", "ExampleTracker"),
    ("indexer.name", "Example-Tracker (IRC)"),
    ("indexer.name", "Movies Torrents"),
)
MATCHES = (
    ("match_releases", "Show.Name*,Other.Show*,*1080p*"),
    ("except_releases", "*CAM*,*TS*,*HDTS*"),
    ("match_uploaders", "TrustedUploader,Example_User"),
    ("shows", "Show Name,Other Show"),
    ("match_description", "(?i)internal|scene"),
)


CHANNELS = ("#announce", "#Movies-HD", "#plex-requests", "#admin")
# An action and a client as a release's push names them, and what the push was rejected with.
PUSHES = (
    (
        "qBittorrent TV",
        "qBit-seedbox",
        "rejected by qBittorrent: Show.Name.S01E02 already in the list",
    ),
    (
        "Sonarr push",
        "Sonarr",
        "push error: 403 Forbidden from http://203.0.113.5:7878/x?apikey=" + KEY,
    ),
    ("Plex scan", "Plex Movies", "action error: user admin may not scan Library 'Movies'"),
)


# File and release names in an error (#384), where a host name beside one must stay hidden. Each
# is a name that proves itself a release or an episode. The last has a site's address before it.
M = "Matrix.1999.1080p.BluRay.x264-GRP.mkv"
GLUED = f"failed: www.example.org.The.{M}"
FILE_NAMES = (
    f"push rejected: https://example.org/download/12/{M}",
    f"failed: /data/films/The.{M}",
    "subtitle error: /data/tv/Show/Show.S01E02.en.srt not found",
    "match releases: got Show.Name.S01E02.720p.WEB-DL.DDP5.1.H.264-NTb.mp4 want Other.Show*",
    'Post "https://relay.example.net/api/add": file Some.2023.1080p.torrent was refused',
    "archive error: /downloads/Dune.2021.2160p.UHD.BluRay.x264-GRP.rar is not a torrent",
    f"https://tracker.example.test/redirect/irc.example.net/{M}",
    "failed: Some.Release.Name.2023.MKV.",
    GLUED,
)
# What each of those shows that main hid, by the exact text: what is shown, and what main wrote in
# its place. Nothing else may differ.
SHOWN_NAMES: dict[str, tuple[tuple[str, str], ...]] = {
    FILE_NAMES[0]: ((M, REDACTED_HOST),),
    FILE_NAMES[1]: ((f"The.{M}", REDACTED_HOST),),
    FILE_NAMES[2]: (("Show.S01E02.en.srt", REDACTED_HOST),),
    FILE_NAMES[3]: (("Show.Name.S01E02.720p.WEB-DL.DDP5.1.H.264-NTb.mp4", REDACTED_HOST),),
    FILE_NAMES[4]: (("Some.2023.1080p.torrent", REDACTED_HOST),),
    FILE_NAMES[5]: (("Dune.2021.2160p.UHD.BluRay.x264-GRP.rar", REDACTED_HOST),),
    FILE_NAMES[6]: ((M, REDACTED_HOST),),
    FILE_NAMES[7]: (("Some.Release.Name.2023.MKV", REDACTED_HOST),),
    GLUED: ((f"{REDACTED_HOST}.The.{M}", REDACTED_HOST),),
}
# Names that stay hidden: no sign of a release, a host among the labels after the sign, a file
# extension that a host may end in, a name that is an extension and nothing else, and a name with
# no extension.
HIDDEN_NAMES = (
    ("failed: Some.Release.Name.2023.1080p.zip", "Some.Release.Name.2023"),
    ("failed: irc.example.zip", "irc.example.zip"),
    ("failed: irc.example.net.mkv", "irc.example.net"),
    ("failed: irc.torrent", "irc.torrent"),
    ("failed: report.mkv", "report.mkv"),
    ("failed: kP9xLm2Q.1999.1080p.BluRay.mkv", "kP9xLm2Q"),
    ("failed: Show.S01E02.1080p.tracker.example.test.mkv", "tracker.example.test"),
    ("failed: Some.Release.Name.2023.1080p.WEB.H264-GRP", "Some.Release.Name.2023"),
    ("failed: /redirect/irc.example.net/x", "irc.example.net"),
)


def secrets(*values: str) -> Declared:
    """Network values as a test names them, with no field: each one a credential."""
    return Declared(tuple(sorted({ab._literal(v, Category.CREDENTIAL) for v in values}, key=repr)))


def read_errors(field: str, value: object, values: tuple[str, ...] | list[str] = ()) -> list[str]:
    """The errors the kind returns for ``value``, read with the network values ``values``."""
    return ab._errors(field, value, secrets(*values) if values else None)


def _fill(template: str, net: dict[str, object]) -> str:
    auth = net["auth"]
    assert isinstance(auth, dict)
    return template.format(
        host=net["server"],
        nick=net["nick"],
        account=auth["account"],
        password=auth["password"] or "x",
    )


# What the shared masker hides that main did not, each with the reason (#333, step 7). A row is
# listed in ``data/kinds_autobrr_changes.json`` with the first reason its parts hold.
# An address at a network value: one marker for the whole address, not two beside an "@".
_AT_VALUE = (
    "{nick}@{host} disconnected",
    "Registration timed out while authenticating {account}@{host}",
)
ADDRESS_AT_VALUE = frozenset(_fill(t, n) for t in _AT_VALUE for n in NETWORKS)
# A host name a short network value is inside: the whole name, not the value alone.
HOST_WITH_VALUE = frozenset({SHORT_VALUES[3]})
# A held key written in a form main does not read.
KEY_FORMS = frozenset(FORMS[2:5])
# A short held word (a credential of four characters or more, or a user name) found in any case
# and inside a word, as the masker finds it.
SHORT_WORDS = frozenset(
    {FORMS[8], REJECTIONS[9], RELEASES[5], "Plex IRC", "Movies 4K Freeleech"}
    | {"Movies Torrents", "#Movies-HD", PUSHES[2][0], PUSHES[2][1], PUSHES[2][2]}
)
# A name that ends in a file extension is not read as a host name (#384).
FILE_NAME_ROWS = frozenset(FILE_NAMES)
FILE_NAME_REASON = "a file or release name is not read as a host name"
# The path of a link is hidden whole in autobrr's errors, a key in it or not (#444). A row that is
# also a file name's, and shows that name outside the path, is listed under the file name's.
LINK_PATH_REASON = "the path of a link is hidden whole"
LINK_PATH_ROWS = frozenset(
    {
        'Get "https://relay.example.net/status": context deadline exceeded',
        "push error: Post "
        '"http://192.0.2.10:8080/api/v2/torrents/add": connect: connection refused',
        "push error: 403 Forbidden from http://203.0.113.5:7878/api/v3/release/push"
        "?apikey=fake-api-key-0000",
        "push error: 403 Forbidden from http://203.0.113.5:7878/x?apikey=fake-api-key-0000",
        "push rejected: https://example.org/download/12/Matrix.1999.1080p.BluRay.x264-GRP.mkv",
        "https://tracker.example.test/redirect/irc.example.net/Matrix.1999.1080p.BluRay.x264-GRP.mkv",
    }
)
REASONS = {
    LINK_PATH_REASON: LINK_PATH_ROWS,
    "an address at a network value is masked whole": ADDRESS_AT_VALUE,
    "a host name that holds a network value is masked whole": HOST_WITH_VALUE,
    "a held key in a form main does not read": KEY_FORMS,
    "a short held word, in any case and inside a word": SHORT_WORDS,
    FILE_NAME_REASON: FILE_NAME_ROWS,
}


def why(row: Row) -> str | None:
    """The reason the shared masker hides more of ``row`` than main did, or None."""
    texts = [t for part in row for t in (part if isinstance(part, list) else [part])]
    for reason, lines in REASONS.items():
        if any(t in lines for t in texts):
            return reason
    return None


def rows() -> list[Row]:
    found: list[Row] = []
    for template in ERRORS:
        for n in range(len(NETWORKS)):
            if n < 2 or "{nick}" in template:
                found.append(["network", n, _fill(template, NETWORKS[n])])
    found.extend(["network", 0, text] for text in FORMS)
    found.extend(["network", 1, text] for text in masking_kinds.LOGINS)
    found.extend(["network", 1, text] for text in FORMS[:3])
    found.extend(["channel", 0, _fill(t, NETWORKS[0])] for t in ERRORS[4:9])
    found.extend(["network", 1, text] for text, _ in HOSTS)
    found.extend(["network", 1, text] for text in NICKS)
    found.extend(["network", 2, text] for text in SHORT_VALUES)
    found.extend(["rejection", text] for text in REJECTIONS)
    found.extend(["release", text] for text in RELEASES)
    found.extend(["name", field, text] for field, text in NAMES)
    found.extend(["match", key, value] for key, value in MATCHES)
    found.extend(["channel name", text] for text in CHANNELS)
    found.extend(["push", *push] for push in PUSHES)
    # After the rows above, so that the numbers of the rows that were there stay what they were.
    found.extend(["network", 1, text] for text in FILE_NAMES)
    found.extend(["network", 1, text] for text, _ in HIDDEN_NAMES)
    return found


# The lines of HOSTS, NICKS and SHORT_VALUES, and of the names above, with the part of each that
# must stay hidden.
MUST_STAY_HIDDEN: tuple[tuple[Row, str], ...] = (
    *((["network", 1, text], hidden) for text, hidden in HOSTS),
    (["network", 1, NICKS[0]], "bob"),
    (["network", 1, NICKS[1]], "bob"),
    (["network", 1, NICKS[2]], "bob"),
    (["network", 1, NICKS[3]], "bob"),
    (["network", 2, SHORT_VALUES[0]], "luna"),
    (["network", 2, SHORT_VALUES[1]], "kestrel"),
    (["network", 2, SHORT_VALUES[2]], "ns1x"),
    (["network", 2, SHORT_VALUES[3]], "luna"),
    (["network", 1, FILE_NAMES[0]], "example.org"),
    (["network", 1, FILE_NAMES[4]], "relay.example.net"),
    (["network", 1, FILE_NAMES[6]], "tracker.example.test"),
    (["network", 1, FILE_NAMES[6]], "irc.example.net"),
    (["network", 1, GLUED], "example.org"),
    *((["network", 1, text], hidden) for text, hidden in HIDDEN_NAMES),
)


def answer(row: Row) -> Answer:
    """What the kind's own function gives for one row."""
    how, *args = row
    if how in ("network", "channel"):
        index, text = args
        assert isinstance(index, int)
        assert isinstance(text, str)
        net = {**NETWORKS[index], "connection_errors": [text]}
        if how == "channel":
            net["channels"] = [{"name": "#announce", "connection_errors": [text]}]
            return list(ab._networks([net])[0].channels[0].errors)
        return list(ab._networks([net])[0].errors)
    if how == "rejection":
        return list(ab._releases([{"rejections": [args[0]]}])[0].rejections)
    if how == "release":
        return ab._releases([{"name": args[0]}])[0].name
    if how == "name":
        field, text = args
        if field == "network.name":
            return ab._networks([{"name": text}])[0].name
        if field == "filter.name":
            return ab._filter({"name": text}, detail=False).name
        return ab._filter({"indexers": [{"name": text}]}, detail=False).indexers[0]
    if how == "channel name":
        return ab._channel({"name": args[0]}).name
    if how == "push":
        action, client, rejection = args
        pushed = ab._push({"action": action, "client": client, "rejections": [rejection]})
        return [str(pushed.action), str(pushed.client), *pushed.rejections]
    assert how == "match"
    key, value = args
    assert isinstance(key, str)
    return str(ab._match_value(key, value))


def returned(corpus: list[Row], scenario: str) -> list[Answer]:
    with holding(masking_kinds.held(scenario)):
        return [answer(row) for row in corpus]


if __name__ == "__main__":
    masking_kinds.cli(KIND, rows(), returned)
