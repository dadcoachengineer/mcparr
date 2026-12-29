"""Value-shape redaction of free text (PRD rule R4).

Structured results are projected by allowlist; this redactor is the backstop for free text (log
lines, error bodies). It replaces, in this order:

0. during a tool call, the values of the credentials MCParr holds (:class:`HeldSecrets`): a
   credential that an app writes back, such as a password in its log of a failed login, has no
   shape to match. They are removed before anything else, and before the text is cut, each found
   as written and with the characters a fence removes taken out (#167);

1. credential-bearing headers (``Authorization``, ``Cookie``, ``X-Api-Key``, ``X-Plex-Token`` and
   similar), in ``Name: value`` form and in double- or single-quoted key forms;
2. user information in a URL (``scheme://user:password@``);
3. whole tracker URLs: any URL whose text holds ``announce`` or ``scrape``, plain or
   percent-encoded (as in a magnet link's ``tr=`` parameter), up to 2048 characters past it; a
   URL that is the value of one of its parameters
   (``…/announce?next=https://…``), however deep, is masked with it last, after step 10, so the
   passes in between read it as they would any other URL (#4);
4. JSON Web Tokens;
5. secret parameters: a name that ends in ``apikey``, ``token``, ``passkey``, ``password`` and
   similar (so ``MY_API_KEY`` and ``SONARR__AUTH__APIKEY`` count), followed by ``=``, ``:`` or
   their percent-encoded forms, in query strings, ``name=value`` text and quoted key forms, an
   authorization scheme word before the value (``token=Bearer x``) included, and a quoted value
   that JSON wrote with escapes (``password=\\"x y\\"``, one level deeper in JSON in JSON) or that
   never closes, read by :mod:`mcparr.safety.quoted_values`;
6. bearer credentials anywhere (``Bearer x``), when the value looks like a credential (a digit, a
   symbol between letters, base64 padding, or 24 or more letters), so prose such as "Bearer
   authentication failed" is left intact;
7. email addresses;
8. IPv6 (IPv4-mapped included) and IPv4 addresses (an IPv4 address is four whole numbers from 0
   to 255 with no further ``.digit`` part on either side, so a version such as ``4.0.20.3014`` is
   left intact);
9. long hexadecimal runs (32 or more) and random-looking token runs (20 or more letters and
   digits, mixing upper case, lower case and digits, changing class on at least a third of the
   characters, so a release name such as ``Spider-Man-No-Way-Home-2021-1080p`` is left intact; and
   the codec and group at its end, ``x265-Group``, where the group is under 20 characters: see
   :mod:`mcparr.safety.release_tail`).
10. a value after a marker and an ``=`` (``[REDACTED] = x``), which a scheme word that took a
    key's name as its value leaves behind.

Every pattern is bounded or possessive, or (a long hex or token run) a run whose start a
lookbehind pins, so redaction takes time linear in the input, and input longer than
``max_length`` is cut first. It over-redacts rather than under-redacts: it is a backstop, not a
parser. Known gaps, which structured projection (not this redactor) must cover:

- an unquoted number as a JSON credential value;
- a credential in its own argv element (``"--apikey", "x"``);
- names it does not know (``pass``, ``--password x``);
- an unkeyed ``Bearer`` value of letters only, under 24, with no padding;
- values holding spaces or ``& ; , #`` when unquoted;
- double-encoded URLs, short base64 and PEM bodies;
- a passkey in a URL that is not an announce URL, unless it is hex or random-looking, or is a run
  of 16 or more letters and digits in the path of a download, RSS or torrent link that does not
  read as words (see :mod:`mcparr.safety.links` for what is left);
- more than 2048 characters before a tracker URL's ``announce``: not found as one, though its
  parts are still redacted by shape; and a token cut by the bound 2048 characters after it, whose
  tail is left when too short for its shape;
- a credential key at a tracker URL's own end whose value is quoted, holds a backslash or starts
  with ``>`` (``…/announce?password="x"``): the key is masked with the URL and the value is not,
  since the quote may as well end the string the URL is in; an unquoted value is masked (#216),
  also when a key before the URL masked the URL;
- with ``keep_marks`` (text a kind redacts again later), a URL nested in a tracker URL, or a value
  after a key at a tracker URL's end, which is then not masked with it.
"""

from __future__ import annotations

import bisect
import ipaddress
import itertools
import json
import re
import string
import threading
import unicodedata
import weakref
from array import array
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Final
from urllib.parse import quote, quote_plus

from mcparr.safety import encoded, rare_forms
from mcparr.safety.fence import (
    MARKUP_ESCAPES,
    _cut,
    clean_text,
    strip_invisible,
    strip_invisible_map,
)
from mcparr.safety.links import HELD_MARK as HELD_MARK
from mcparr.safety.links import hide_download_links
from mcparr.safety.logins import hide_logins
from mcparr.safety.quoted_values import quoted_spans
from mcparr.safety.rare_forms import replaced as _replaced
from mcparr.safety.release_tail import Tails

REDACTED: Final = "[REDACTED]"
REDACTED_URL: Final = "[REDACTED-URL]"
REDACTED_EMAIL: Final = "[REDACTED-EMAIL]"
REDACTED_IP: Final = "[REDACTED-IP]"
# autobrr's marker for a host name (kinds.autobrr), here with the others so shows_more knows it.
REDACTED_HOST: Final = "[REDACTED-HOST]"
TRUNCATED: Final = "…[truncated before redaction]"
DEFAULT_MAX_LENGTH: Final = 65536
# What a held value is replaced by while service text is still being redacted: letters only, so the
# shape patterns read the text around it as they would the value, and mask that shape whole, unless
# the value supplied something the shape depends on (such as an "@", digits, mixed case, hex, the
# start of a JWT, a boundary, or length; some limits have room for one mark, see mark_room). Then
# the rest of the shape may be left, never the value. :func:`redact` turns it into the marker last.
# Defined in :mod:`mcparr.safety.links`, which the rules for links read it from too.


def mark_room(chars: str, least: int, most: int) -> str:
    """A regex repeat of ``[chars]``, ``least`` to ``most`` long, with room for one held value's
    mark: a part that holds a mark may be as much longer as the mark is, so a part within its
    limit as written is within it with the mark in place of a held value. A part with no mark
    keeps its limit. ``chars`` is a character class's body, and must take in the mark's letters.
    The two cases exclude each other, so a repeated part has one way to match, not two."""
    return _room(f"[{chars}]", least, most)


def _room(atom: str, least: int, most: int) -> str:
    """:func:`mark_room` for a repeat of ``atom``, a group that matches one part of a value (a
    character, or an escape) and takes in the mark's letters (#134)."""
    mark_ahead = rf"{atom}{{0,{most}}}{HELD_MARK}"
    return (
        rf"(?:(?={mark_ahead}){atom}{{{least},{most + len(HELD_MARK)}}}"
        rf"|(?!{mark_ahead}){atom}{{{least},{most}}})"
    )


_HEADER_NAMES: Final = (
    r"authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-plex-token|x-auth-token|"
    r"x-emby-authorization|x-emby-token|x-mediabrowser-token"
)
# A credential parameter is any name ending in one of these, so prefixes such as MY_ or
# SONARR__AUTH__ are covered.
_CREDENTIAL_SUFFIXES: Final = (
    r"api[_-]?key|api[_-]?token|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|"
    r"pass[_-]?key|auth[_-]?key|torrent[_-]?pass|password|passwd|pwd|secret|"
    r"session[_-]?id|sess[_-]?id|sid|cookie|key|auth|authorization|activation[_-]?bytes"
)
# A scheme word before a credential (``token=Bearer x``) is part of the value. Bearer, Basic and
# ApiKey always carry one value. Digest, Token and MediaBrowser may carry parameters instead
# (``MediaBrowser Token="x"``): when a ``key=`` follows one of them, the same pass redacts that
# key on its own. A key's ``=`` is followed by a quote, letter or digit, so base64 padding is not
# a key. Spaces and tabs only: a scheme word never ends a line.
_AUTH_SCHEME: Final = (
    r"(?:(?:bearer|basic|apikey)[ \t]{1,64}"
    r"|(?:digest|token|mediabrowser)[ \t]{1,64}"
    r"(?![A-Za-z0-9_.-]{1,64}[ \t]{0,8}=[\"'A-Za-z0-9]))?"
)
_NAME_CHARS: Final = r"A-Za-z0-9_.-"
_SEP: Final = r"(?:\s{0,8}(?:[=:]|%3[DdAa])\s{0,8})"
_QUOTED_VALUE: Final = r"""(?:"(?:[^"\\\n]|\\.){0,4096}"|'(?:[^'\\\n]|\\.){0,4096}')"""
_PLAIN_VALUE: Final = r"""(?:[^\s&;,"'#%]|%(?!26|3[Bb])[0-9A-Fa-f]{2}){1,4096}"""
# The same with room for a held value's mark (see mark_room), for every pass but f2c9936's (#134).
_QUOTED_VALUE_WIDE: Final = (
    rf"""(?:"{_room(r'(?:[^"\\\n]|\\.)', 0, 4096)}"|'{_room(r"(?:[^'\\\n]|\\.)", 0, 4096)}')"""
)
_PLAIN_VALUE_WIDE: Final = _room(r"""(?:[^\s&;,"'#%]|%(?!26|3[Bb])[0-9A-Fa-f]{2})""", 1, 4096)
# And qBittorrent's session cookie, named for its port since 5.2 (``QBT_SID_8080``).
_CREDENTIAL_SUFFIXES_WIDE: Final = rf"{_CREDENTIAL_SUFFIXES}|sid_[0-9]{{1,5}}"

_HEADER_KEYED: Final = re.compile(
    rf"""(?i)((["'])(?:{_HEADER_NAMES})\2\s{{0,8}}:\s{{0,8}}){_QUOTED_VALUE}"""
)
_HEADER_PLAIN: Final = re.compile(
    rf"(?i)(?<![{_NAME_CHARS}])((?:{_HEADER_NAMES})\s{{0,8}}:)[^\r\n]{{1,8192}}"
)
# On text that holds a held value's mark (see redact): also right after the mark, which is an edge
# as the marker it becomes is (#212).
_HEADER_PLAIN_MARKED: Final = re.compile(
    rf"(?i)(?:(?<![{_NAME_CHARS}])|(?<={HELD_MARK}))"
    rf"((?:{_HEADER_NAMES})\s{{0,8}}:)[^\r\n]{{1,8192}}"
)
_URL_USERINFO: Final = re.compile(
    rf"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{{0,31}}://){mark_room(r'^/\s@', 1, 256)}@"
)
# On text that holds a held value's mark: also a scheme right after the mark, which is an edge as
# the marker it becomes is (#212).
_URL_USERINFO_MARKED: Final = re.compile(
    rf"(?i)(?:(?<![a-z0-9+.-])|(?<={HELD_MARK}))"
    rf"([a-z][a-z0-9+.-]{{0,31}}://){mark_room(r'^/\s@', 1, 256)}@"
)
# A tracker URL's span ends before the next URL's scheme, so in a joined list (``,``, ``;``, ``|``,
# a magnet's ``&tr=``) each URL is matched on its own and none is swallowed by the one before.
_SCHEME: Final = r"(?:https?|udp|wss?)"
_URL_CHAR: Final = rf"""(?:(?!{_SCHEME}://)[^\s"'<>])"""
_URL_CHAR_ENCODED: Final = rf"""(?:(?!{_SCHEME}%3A%2F%2F)[^\s"'<>&])"""
_TRACKER_URL: Final = re.compile(
    rf"(?i){_SCHEME}://{_URL_CHAR}{{0,2048}}?(?:announce|scrape){_URL_CHAR}{{0,2048}}"
)
_TRACKER_URL_ENCODED: Final = re.compile(
    rf"(?i){_SCHEME}%3A%2F%2F{_URL_CHAR_ENCODED}{{0,2048}}?(?:announce|scrape)"
    rf"{_URL_CHAR_ENCODED}{{0,2048}}"
)
# A URL that is the value of a tracker URL's query parameter (``…/announce?next=https://…``) is
# masked with it (#4), but only after every other pass, the value after a marker included: a
# tracker URL's span still ends before the nested URL's scheme, so the passes read the nested URL
# as they did, and masking it afterwards can only hide more. Not with ``keep_marks``, whose text is
# redacted again later: masking would take from that pass what it reads (a key in the nested URL,
# before a value after it), so there the marker is only closed. Such a span's marker ends in _OPEN
# in place of its "]" until then: the same length, and read alike by every pattern. Input cannot
# hold _OPEN: a private-use character, which strip_invisible removes first. A pass that took part
# of an open marker leaves its _OPEN, which is closed as "]", as the marker's own "]" would be.
#
# A span that ends on a credential key and its separator (``…/announce?password=``, ``token:``,
# ``auth=Bearer``) took the key, so the key passes never see the value after it, which the span
# stops before when it starts with a space, a quote or ``<`` (#216). Its marker ends in a key
# character, and the value after it is masked at the same point as a nested URL, for the same
# reasons: _OPEN_KEY after an ``=``, where a nested URL may also follow, as after _OPEN, and
# _OPEN_VALUE after a ``:`` or a scheme word, where only a value is read. A pass that masks a value
# ending in a key character (a key before the tracker URL, or a nested URL) keeps that character
# at its own marker's end, so the value after it is still masked.
_OPEN: Final = "\ue000"
_OPEN_KEY: Final = "\ue001"
_OPEN_VALUE: Final = "\ue002"
_NESTS: Final = _OPEN + _OPEN_KEY
_KEYS: Final = _OPEN_KEY + _OPEN_VALUE
_MARKER_START: Final = re.escape(REDACTED_URL[:-1])
_NESTED_PART: Final = (
    rf"(?:{_SCHEME}://{_URL_CHAR}*+|{_SCHEME}%3A%2F%2F{_URL_CHAR_ENCODED}*+"
    rf"|{_MARKER_START}[\]{_NESTS}{_OPEN_VALUE}])"
)
_NESTED: Final = re.compile(
    rf"(?i){_MARKER_START}[{_NESTS}]{_NESTED_PART}"
    rf"(?:(?:(?<==)|(?<=%3D)|(?<=[{_NESTS}])){_NESTED_PART})*+"
)
# The key at a span's end: a credential name, its separator, and a scheme word that may start its
# value. Searched for in the span's last characters only.
_KEY_AT_END: Final = re.compile(
    rf"(?i)(?<![{_NAME_CHARS}])[{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES})"
    r"(?:[=:]|%3[DdAa])(?:bearer|basic|apikey|digest|token|mediabrowser)?\Z"
)
_KEY_TAIL: Final = 96
# The value after such a marker's key character: an unquoted value, after spaces or tabs, as the
# key passes take one, without a backslash. A quote or a backslash there is as likely a string's
# end or escape as a value (``"…/announce?passkey=","next":…``), and masking it would break the
# text's structure, so a quoted value there is left (see the known gaps). Nor is a value one that
# starts with ``>`` (a tag's end), the next tracker URL's open marker or the truncation notice; a
# value that starts with what another pass masked (an address, a held value) is taken whole.
_KEY_VALUE: Final = re.compile(
    rf"(?i)[{_KEYS}]([ \t]{{0,8}}){_AUTH_SCHEME}"
    rf"(?!>|{_MARKER_START}[{_NESTS}{_OPEN_VALUE}]|{re.escape(TRUNCATED)})"
    rf"""(?:[^\s&;,"'#%\\{_NESTS}{_OPEN_VALUE}]|%(?!26|3[Bb])[0-9A-Fa-f]{{2}}){{1,4096}}"""
)


def _tracker_url(match: re.Match[str]) -> str:
    """A tracker URL's marker: open when the URL ends at a parameter's ``=`` (a nested URL may
    follow) or at a credential key (its value follows); :func:`_close_nested` closes it."""
    url = match.group(0)
    nests = url.endswith("=") or url[-3:].upper() == "%3D"
    key = _KEY_AT_END.search(url[-_KEY_TAIL:])
    if key is not None and not _NOT_SECRET.search(key.group(0)):
        return REDACTED_URL[:-1] + (_OPEN_KEY if nests else _OPEN_VALUE)
    if nests:
        return REDACTED_URL[:-1] + _OPEN
    return REDACTED_URL


def _marker(masked: str, marker: str) -> str:
    """``marker`` for text ``masked``: ending in its key character when ``masked`` ends in one,
    so the value after it is still masked (see _OPEN_KEY)."""
    return marker[:-1] + masked[-1] if masked and masked[-1] in _KEYS else marker


def _close_nested(text: str, *, mask: bool = True) -> str:
    """``text`` with each URL nested in a tracker URL, and each value after a key at a tracker
    URL's end, masked with it (with ``mask``), and every marker closed."""
    if not any(open_ in text for open_ in _NESTS + _OPEN_VALUE):
        return text
    if mask:
        text = _NESTED.sub(lambda match: _marker(match.group(0), REDACTED_URL), text)
        text = _KEY_VALUE.sub(lambda match: "]" + match.group(1) + REDACTED, text)
    return text.translate({ord(open_): "]" for open_ in _NESTS + _OPEN_VALUE})


_JWT: Final = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}"
    r"\.[A-Za-z0-9_-]{0,4096}"
)
# Also right after a held value's mark, which is an edge as the marker it becomes is, masked with
# the mark and the run the mark ends, as the token pass would mask that run (#284).
_JWT_AT_MARK: Final = re.compile(
    rf"(?<![A-Za-z0-9_-])(?:[A-Za-z0-9_-]{{0,4096}}?{HELD_MARK})?"
    r"eyJ[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{0,4096}"
)
# The same shape, for a kind that finds one where _JWT would not (#212).
JWT_SHAPE: Final = (
    r"eyJ[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}"
    r"\.[A-Za-z0-9_-]{0,4096}"
)
# Names that end like a credential but hold an identifier (Plex's ratingKey, Tautulli's
# session_key) or nothing secret at all.
_NOT_SECRET: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:rating[_-]?key|session[_-]?key|hot[_-]?key|monkey|primary[_-]?key|"
    r"sort[_-]?key|parent[_-]?rating[_-]?key|grandparent[_-]?rating[_-]?key)[\"']?\s*(?:[=:]|%3[DdAa])"
)
_SECRET_KEYED: Final = re.compile(
    rf"""(?i)((["'])[{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES})\2{_SEP}){_QUOTED_VALUE}"""
)
_SECRET_PARAM: Final = re.compile(
    rf"""(?i)(?<![{_NAME_CHARS}])([{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES}){_SEP})"""
    rf"""{_AUTH_SCHEME}(?:{_QUOTED_VALUE}|{_PLAIN_VALUE})"""
)
# The same two, with room for a mark and qBittorrent's cookie name: for every pass but f2c9936's.
# Unquoted, that cookie is masked with its name (``QBT_SID_8080=x``), first: f2c9936 showed it
# whole, and the name left on its own would be a word that output did not show (see shows_more).
_SESSION_COOKIE: Final = re.compile(
    rf"(?i)(?<![{_NAME_CHARS}])qbt_sid_[0-9]{{1,5}}{_SEP}"
    rf"(?:{_QUOTED_VALUE_WIDE}|{_PLAIN_VALUE_WIDE})"
)
_SECRET_KEYED_WIDE: Final = re.compile(
    rf"""(?i)((["'])[{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES_WIDE})\2{_SEP})"""
    rf"{_QUOTED_VALUE_WIDE}"
)
_SECRET_PARAM_WIDE: Final = re.compile(
    rf"""(?i)(?<![{_NAME_CHARS}])([{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES_WIDE}){_SEP})"""
    rf"""{_AUTH_SCHEME}(?:{_QUOTED_VALUE_WIDE}|{_PLAIN_VALUE_WIDE})"""
)
# A quoted value that JSON wrote with escapes (``password=\"x y\"``, and three backslashes before
# each quote in a JSON text that is an argument), or that never closes: the key passes above read a
# quote as ``"`` or ``'`` and took the backslash for the value, leaving the rest showing. Each
# prefix is a credential's name and separator, with a lookahead for the quote; quoted_values reads
# the value, to its closing quote of the same depth or to where its string or line ends (#386). The
# three are the unkeyed, the keyed and the header forms. The older passes and the later ones share
# it (see _UNMARKED_PASSES), so the older output hides these too, and no pick shows them.
_QUOTE_AHEAD: Final = r"""(?=\\*["'])"""
_ESCAPED_PREFIXES: Final = (
    re.compile(
        rf"(?i)(?<![{_NAME_CHARS}])([{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES_WIDE}){_SEP}"
        rf"{_AUTH_SCHEME}){_QUOTE_AHEAD}"
    ),
    re.compile(
        rf"""(?i)(?<!\\)((\\*["'])[{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES_WIDE})\2{_SEP})"""
        rf"{_QUOTE_AHEAD}"
    ),
    re.compile(
        rf"""(?i)(?<!\\)((\\*["'])(?:{_HEADER_NAMES})\2\s{{0,8}}:\s{{0,8}}){_QUOTE_AHEAD}"""
    ),
)


_GLUED: Final = re.compile(r"""[^\s&;,"'#%=:]{0,4096}[=:]|\\""")


def _escaped_quotes(text: str) -> str:
    """``text`` with each quoted value that follows a credential's name, and that the passes would
    leave in part (escaped quotes, a quote that never closes), taken into a marker. Nothing else
    changes, so the passes after it give the answer they gave. The note of a cut is no part of a
    value: one that never closes ends before it."""
    if '"' not in text and "'" not in text:
        return text
    body = text.removesuffix(TRUNCATED)
    spans = quoted_spans(
        body,
        _ESCAPED_PREFIXES,
        lambda prefix: _NOT_SECRET.search(prefix.replace("\\", "")) is not None,
    )
    if not spans:
        return text
    parts: list[str] = []
    last = 0
    for start, end in spans:
        marker = _marker(text[start:end], REDACTED)
        # A name or a backslash glued to the end of the value (``"x"\\nX-Plex-Token='y'``) would
        # be read with the marker as the value by a pass after this one, and the key's own value
        # would show: a space keeps them apart.
        glued = end < len(body) and _GLUED.match(body, end) is not None
        parts += (text[last:start], marker, " " if glued else "")
        last = end
    parts.append(text[last:])
    return "".join(parts)


# A bearer credential anywhere in text, keyed or not. Unkeyed, the word "bearer" is also plain
# English ("Bearer authentication failed"), so the value must look like a credential: a digit, a
# symbol between letters, base64 padding, or 24 or more letters.
_BEARER_LOOKS: Final = (
    r"(?=[A-Za-z._~+/=-]{0,4096}[0-9]"
    r"|[A-Za-z0-9]{1,4096}[._~+/]{1,64}[A-Za-z0-9]"
    r"|[A-Za-z0-9+/]{7,4096}={1,3}(?![A-Za-z0-9_~+/=-])"
    r"|[A-Za-z]{24}"
    # A held value's mark: the value it stands in for was taken as a credential already; not in
    # a value that runs into an "@", an email address the email pattern masks whole.
    rf"|(?![A-Za-z0-9._~+/=-]{{0,4096}}+@)[A-Za-z0-9._~+/=-]{{0,4096}}{HELD_MARK})"
)
_BEARER: Final = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])(bearer[ \t]{{1,64}}){_BEARER_LOOKS}[A-Za-z0-9._~+/=-]{{8,4096}}"
)
# A character of a bearer value, which also goes on through a "!" or "$" that a token may hold
# (#285); not through one that starts the local part of an address the email pass masks whole.
# The value has room for a held value's mark (#134).
_BEARER_CHAR: Final = r"(?:[A-Za-z0-9._~+/=-]|[!$](?![A-Za-z0-9._%+-]{1,64}+@))"
_BEARER_WHOLE: Final = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])(bearer[ \t]{{1,64}}){_BEARER_LOOKS}{_room(_BEARER_CHAR, 8, 4096)}"
)
# The passes from here to the after-marker ones that end in _MARKED or _AT_MARK run only on text
# that holds a held value's mark (see redact), in place of the one of the same name, or after it.
_BEARER_AFTER_MARK: Final = r"[._~+/=-]{0,64}bearer[ \t]{1,64}+(?!=)"
# The start of an address the email pass masks, local part and all.
_INTO_ADDRESS: Final = r"[A-Za-z0-9._%+-]{1,64}+@[A-Za-z0-9-]{1,63}+\.[A-Za-z0-9-]"
# A value that runs into a mark ends there, as it would at the marker the mark becomes, if a
# "Bearer" follows it, which starts a value of its own (not one that starts with "=", see
# _BEARER_AT_MARK), or if the rest runs into an email address, which the email pass then masks
# whole (#212).
_BEARER_VALUE: Final = rf"{_BEARER_LOOKS}" + _room(
    rf"(?:(?!(?<={HELD_MARK})(?:{_BEARER_AFTER_MARK}|{_INTO_ADDRESS})){_BEARER_CHAR})", 8, 4096
)
_BEARER_MARKED: Final = re.compile(rf"(?i)(?<![A-Za-z0-9_-])(bearer[ \t]{{1,64}}){_BEARER_VALUE}")
# Run after _BEARER_MARKED, on what it left: a "Bearer" right after a held value's mark, which is
# an edge as the marker it becomes is (#212). So it can only remove more. Not one whose value runs
# into an address the email pattern masks whole, which runs after it and would otherwise read the
# marker.
_BEARER_AT_MARK: Final = re.compile(
    rf"(?i)(?<={HELD_MARK})"
    r"(?!bearer[ \t]{1,64}[A-Za-z0-9._~+/=-]{0,4096}+@[A-Za-z0-9-]++\.[A-Za-z0-9-])"
    # Not before an "=", which the after-marker pass reads with the run before it masked.
    rf"(bearer[ \t]{{1,64}}+)(?!=){_BEARER_VALUE}"
)
# Run last, on text every other pass has redacted: a value after a marker and an "=" is redacted
# too. A scheme word can take a key's name as its value (in ``auth=Token token = x`` the value is
# ``token``), leaving the key's own value after the marker. Since this pass only replaces text in
# what the others left, it can only remove more.
_AFTER_MARKER: Final = re.compile(
    # A marker that masked a tracker URL ending in a key keeps its key character (see _OPEN_KEY).
    rf"({re.escape(REDACTED[:-1])}[\]{_KEYS}][ \t]{{0,8}}=[ \t]{{0,8}})"
    rf"(?:{_QUOTED_VALUE}|{_PLAIN_VALUE})"
)
# The same, with a plain value that stops before a tracker URL's open marker, which _close_nested
# then masks whole, so no value here can take it in (#212, #288): on every text but f2c9936's.
_PLAIN_VALUE_TO_OPEN: Final = (
    rf"(?:(?!{_MARKER_START}[{_NESTS}{_OPEN_VALUE}])"
    rf"""(?:[^\s&;,"'#%]|%(?!26|3[Bb])[0-9A-Fa-f]{{2}})){{1,4096}}"""
)
_AFTER_MARKER_TO_OPEN: Final = re.compile(
    rf"({re.escape(REDACTED[:-1])}[\]{_KEYS}][ \t]{{0,8}}=[ \t]{{0,8}})"
    rf"(?:{_QUOTED_VALUE}|{_PLAIN_VALUE_TO_OPEN})"
)
# Then after a marker that names what it masked ("[REDACTED-EMAIL] = ..."), on what the pass
# above left, so it cannot take a marker that pass reads as its own value first (#212). A marker
# with an "=" after it is a value alone, so that pass, run again, still reads the "=" and the
# value after it.
_AFTER_NAMED_MARKER: Final = re.compile(
    rf"({re.escape(REDACTED[:-1])}-[A-Z]{{1,8}}[\]{_KEYS}][ \t]{{0,8}}=[ \t]{{0,8}})"
    rf"(?:{re.escape(REDACTED[:-1])}(?:-[A-Z]{{1,8}})?\](?=[ \t]{{0,8}}=)"
    rf"|{_QUOTED_VALUE}|{_PLAIN_VALUE_TO_OPEN})"
)
# Last, a value after any marker's "=" that a pass above took as part of an earlier value: the
# marker is read in the text as it was, so a value taken before it does not hide it (#212). Not
# a marker that is the value alone, but one with more of the value after it, which it would hide.
_AFTER_TAKEN_MARKER: Final = re.compile(
    rf"(?<=\])([ \t]{{0,8}}=[ \t]{{0,8}})"
    rf"""(?!{re.escape(REDACTED[:-1])}(?:-[A-Z]{{1,8}})?\](?![^\s&;,"'#%=]))"""
    rf"(?:{_QUOTED_VALUE}|{_PLAIN_VALUE_TO_OPEN})"
)

# What shows_more reads as a gap between words: each of MCParr's own markers, and a held value's
# mark. Not a marker an app wrote itself, which is text like any other (#296).
_WORD_GAP: Final = re.compile(
    "|".join(
        re.escape(gap)
        for gap in (REDACTED, REDACTED_URL, REDACTED_EMAIL, REDACTED_IP, REDACTED_HOST, HELD_MARK)
    )
)
# The punctuation at a word's ends that only joins it to the text around it ("/Bearer" is
# "Bearer"): what separates a URL's, an address's, a key's or a list's parts, and brackets and
# quotes. Never a letter or digit, nor a character a value may be made of ("$", "!", "*", "~",
# "^", "#", "&", "+", "|", "_", "%" and the rest).
_WORD_EDGE: Final = "/:@.,;()[]<>\"'=-?`{}"

# An address's "@" may be written ``%40``, as in a URL's user info (#338), and the host after it
# may be an IPv6 address (#335). The local part is 64 characters at most, as ever, but up to 256
# right after a ``:``, where it is a password (``name:password@host``), as long as a URL's user
# info reads (#335).
_LOCAL: Final = r"A-Za-z0-9._%+-"
_AT: Final = r"(?:@|%40)"
_LOCAL_PART: Final = (
    rf"(?:(?<=:)({mark_room(_LOCAL, 1, 256)})|(?<![{_LOCAL}])({mark_room(_LOCAL, 1, 64)}))"
)
_HOST_NAME: Final = (
    rf"{mark_room('A-Za-z0-9-', 1, 63)}(?:\.{mark_room('A-Za-z0-9-', 1, 63)}){{1,8}}"
)
_EMAIL: Final = re.compile(rf"{_LOCAL_PART}(@|%40){_HOST_NAME}")
_EMAIL_MARKED: Final = re.compile(
    rf"{_LOCAL_PART}(@|%40){_HOST_NAME}"
    # A last label longer than its limit is masked to its end, with the run it ends in, so no
    # tail of it is left for a later pass to read too short (#212). Any other address ends as is.
    r"(?:(?=[A-Za-z0-9-])[A-Za-z0-9_.:%+@-]*+)?"
)
# The password of ``name:password@host`` where the host is a held value's mark alone (a held host,
# written with or without brackets): masked with the host, in both pass sets, so the one for
# marked text does not show more than the other (#335). Run after the email pass, which reads a
# host of more labels, and a mark that goes on into another address. Only after a ``:``, so a
# user name alone before a held host (``name@host``) shows as it did.
_USERINFO_HELD_HOST: Final = re.compile(
    rf"(?<=:)({mark_room(_LOCAL, 1, 256)}){_AT}"
    rf"\[?(?=[A-Za-z0-9-]{{0,63}}{HELD_MARK})[A-Za-z0-9-]++\]?+"
)
# Then the rest of a run that goes on from a masked address into another address ("a@b.example
# MARK-c@d.example", where a mark let the first take in the second's local part): masked with it,
# so no part of the second is left (#212).
_AFTER_EMAIL: Final = re.compile(
    rf"(?<={re.escape(REDACTED_EMAIL)})"
    r"(?=(?:[A-Za-z0-9._+-]|%(?!40))*+(?:@|%40))[A-Za-z0-9_.:%+@-]++"
)
# A zone is an interface's name, which may hold punctuation (``br-lan``, ``eth0.100``, ``wlan0_1``,
# and ``%25`` for its ``%`` in a URL) but does not end in it: a full stop after one ends a sentence.
_V6_ZONE_TEXT: Final = r"%[0-9A-Za-z](?:[0-9A-Za-z._~-]{0,30}[0-9A-Za-z])?"
# In the pass for an address, such a zone is read whole where a ``]`` closes it
# (``[2001:db8::1%br-lan]``, #359). A bare address keeps the zone of letters and digits it had: the
# word after it is not known to belong to it.
_V6_ZONE_BRACKETED: Final = rf"(?:{_V6_ZONE_TEXT}(?=\])|%[0-9A-Za-z]{{1,16}})?"
# What may follow an address: nothing that goes on a name, a group or a number, or one ``:`` that
# ends the run (``dial 2001:db8::1: refused``), that is, one with no hex digit or ``:`` after it
# (``2001:db8::1:8080`` is an address, read whole) (#359). Not after a colon the address took in
# itself: ``Dead::Beef::Run`` is a name, whose ``::`` is no end of a run.
_V6_AFTER: Final = r"(?:(?![0-9A-Za-z:]|\.\d)|(?<!:)(?=:(?![0-9A-Fa-f:])))"
_IPV6: Final = re.compile(
    r"(?:(?<![0-9A-Za-z:.])|(?<=%40))("
    r"(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}"
    r"|(?:[0-9A-Fa-f]{0,4}:){2,6}\d{1,3}(?:\.\d{1,3}){3}"
    rf"){_V6_ZONE_BRACKETED}{_V6_AFTER}"
)
_IPV6_CORE: Final = (
    r"(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}"
    r"|(?:[0-9A-Fa-f]{0,4}:){2,6}\d{1,3}(?:\.\d{1,3}){3}"
)
# A user name and password before an IPv6 address, bracketed or bare, as the email pass reads one
# before a host name: the address ends the match, and it is one only if it is (``a@12:30:45`` is
# not). The match is replaced as a whole, so no part of the password shows (#335, #338, #339).
_EMAIL_V6: Final = re.compile(
    rf"(?:(?<=:)({mark_room(_LOCAL, 1, 256)})|(?<![{_LOCAL}])({mark_room(_LOCAL, 1, 64)})){_AT}"
)
# What an IPv6 address is made of, as far as one can be written (45 characters, and one more to
# see what follows it), and the most colons in one (``1:2:3:4:5:6:7::``), so that the ends of it
# that are tried, and the work for each place, are bounded.
_V6_RUN: Final = re.compile(r"[0-9A-Fa-f:.]{1,46}")
_V6_START: Final = re.compile(r"\[?[0-9A-Fa-f]{0,4}:")
_V6_ZONE: Final = re.compile(_V6_ZONE_TEXT)
# ``%40`` and ``%3A`` are an ``@`` and a ``:``, and begin no interface's name. A key that one of
# them joined to an address (``user@2001:db8::15%40`` and 40 hex digits) was read as a zone up to
# the zone's 32 characters, or to the first ``/`` or ``+`` in it, and what was left of it showed
# (#380). So a word after one of them, of as many characters as the token pass reads as a key on,
# goes with the login to its end, a port or a name glued to it too. After the padding of a Base64
# key goes the next word, which the pass for a secret's name reads as the value after a ``=``. Any
# other word after a ``%`` is a key if it is longer than a zone can be. To take in the start of
# what follows could show the rest of that: this reading is one more output, given only where it
# shows nothing that the one without it hides (see :func:`with_joined_keys`).
_KEY_CHAR: Final = r"[^\s&\"'`<>,;()\[\]{}]"
_V6_JOINED: Final = re.compile(
    rf"%(?:(?:25)?(?:40|3[Aa]){_KEY_CHAR}{{20,}}|[0-9A-Za-z_~-]{{33,}})"
    rf"(?:(?<==)[ \t]{{1,8}}{_KEY_CHAR}+)?(?<![.:])"
)
# Where the second reading can differ at all: such a word after what an address can end in, so not
# after ``http`` in an encoded URL (``http%3A%2F%2F``).
# It begins with the ``%``, so that a text without one costs nothing.
_V6_JOINED_THERE: Final = re.compile(_V6_JOINED.pattern.replace("%", r"%(?<=[0-9A-Fa-f:.\]]%)", 1))
_READ_JOINED: Final[ContextVar[bool]] = ContextVar("mcparr_read_joined", default=False)
_V6_COLONS: Final = 8
_HEX_COLONS: Final = re.compile(r"[0-9A-Fa-f:]{0,45}$")
# Run after the token-like pass, on what it left: an address beside a held value's mark, which is
# an edge as the marker it becomes is (#212). The runs around the mark were judged whole first,
# so the mark cannot split one, and this pass can only remove more (see _ipv6_at_mark).
_IPV6_AT_MARK: Final = re.compile(
    rf"(?:(?<![0-9A-Za-z:.])|(?<={HELD_MARK}))({_IPV6_CORE}){_V6_ZONE_BRACKETED}"
    rf"(?:{_V6_AFTER}|(?={HELD_MARK}))"
)
_IPV4: Final = re.compile(r"(?:(?<!\d)(?<!\d\.)|(?<=%40))(\d{1,3}(?:\.\d{1,3}){3})(?!\.?\d)")
_LONG_HEX: Final = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{32,}(?![0-9A-Za-z])")
_HEX_RUN: Final = re.compile(r"[0-9A-Fa-f]{32,}")
_TOKEN_LIKE: Final = re.compile(r"(?<![0-9A-Za-z_-])[0-9A-Za-z_-]{20,}(?![0-9A-Za-z_-])")


def _secret(match: re.Match[str]) -> str:
    if _NOT_SECRET.search(match.group(1)):
        return match.group(0)
    return match.group(1) + _marker(match.group(0), REDACTED)


def _after_marker(match: re.Match[str]) -> str:
    return match.group(1) + _marker(match.group(0), REDACTED)


def _after_taken_marker(match: re.Match[str]) -> str:
    if not match.string.endswith(REDACTED, 0, match.start()):
        return match.group(0)
    return _after_marker(match)


def _ipv6(match: re.Match[str]) -> str:
    candidate = match.group(1)
    if candidate.strip(":") == "":
        return match.group(0)
    if _is_ipv6(candidate):
        return REDACTED_IP
    # The run ends in the colon that ends the sentence (``dial 2001:db8::1: refused``) (#359).
    if candidate.endswith(":") and _is_ipv6(candidate[:-1]):
        return REDACTED_IP + match.group(0)[len(candidate) - 1 :]
    return match.group(0)


def ipv6_end(text: str, start: int) -> int | None:
    """Where the IPv6 address at ``text[start:]`` ends, or None where none starts there. The
    address is written bare or in brackets, with an optional ``%zone``. Of a run of hex digits,
    colons and dots, it is the longest prefix that ends at a group's edge, is followed by nothing
    that goes on a name or a number, and that :mod:`ipaddress` reads as an address: a colon or a
    dot that ends a sentence, a port and a service name after it are left out (``2001:db8::1:22``
    is an address, ``2001:db8::1:65535`` is the address and a port). Bounded: a run of 46
    characters, and at most 12 ends of it."""
    bracket = text.startswith("[", start)
    begin = start + 1 if bracket else start
    run = _V6_RUN.match(text, begin)
    if run is None:
        return None
    body = run.group(0)
    if bracket:
        ends = [len(body)]
    else:
        stripped = body.rstrip(":.")
        edges = {
            len(body),
            len(body.rstrip(".")),
            len(stripped),
            *[i for i, char in enumerate(body) if char == ":"][: _V6_COLONS + 1],
        }
        ends = sorted(edges, reverse=True)
    for length in ends:
        if not _is_ipv6(body[:length]):
            continue
        end = begin + length
        zone = _V6_ZONE.match(text, end)
        after = zone.end() if zone else end
        if bracket:
            if text.startswith("]", after):
                return _joined_end(text, after + 1)
            continue
        following = text[end : end + 1]
        if following.isascii() and following.isalnum():
            continue
        return max(after, _joined_end(text, end))
    return None


def _joined_end(text: str, end: int) -> int:
    """Where the key ends that a ``%`` joins to the address that ends at ``end`` (see _V6_JOINED),
    while that is read; or ``end``."""
    joined = _V6_JOINED.match(text, end) if _READ_JOINED.get() else None
    return joined.end() if joined else end


def _ends_an_address(match: re.Match[str], local: str) -> bool:
    # The local part is the end of an address (``1:2:3:4:5:6:7:8@...``): left to the pass for it.
    lead = _HEX_COLONS.search(match.string, max(0, match.start() - 45), match.start())
    if lead is None or not lead.group(0).endswith(":"):
        return False
    # The local part, or the hex digits it starts with, ends it (``...:7:8.ops@host``).
    last = re.match(r"[0-9A-Fa-f]{1,4}(?![0-9A-Za-z])", local)
    return last is not None and _is_ipv6(lead.group(0) + last.group(0))


def _email(match: re.Match[str]) -> str:
    # An address written with ``%40`` that is the end of an IPv6 address and what follows it is
    # not one: the IPv6 pass reads it.
    if match.group(3) == "%40" and _ends_an_address(match, match.group(1) or match.group(2)):
        return match.group(0)
    return REDACTED_EMAIL


def _userinfo_held_host(match: re.Match[str]) -> str:
    return match.group(0) if _ends_an_address(match, match.group(1)) else REDACTED_EMAIL


def _email_v6(text: str) -> str:
    """``text`` with each ``login@address`` or ``login%40address`` that ends in an IPv6 address
    (see :func:`ipv6_end`) replaced by the email marker, whole, and what follows the address
    left as it is."""
    out: list[str] = []
    done = 0
    for match in _EMAIL_V6.finditer(text):
        # No login is known to start inside the address before it and not be skipped below: this
        # keeps the text from being written twice if one ever does.
        if match.start() < done:
            continue
        if _V6_START.match(text, match.end()) is None:
            continue
        # First what needs no look at the text after it: that can be read to the end of a long word
        # (see _V6_JOINED), and only a login that is replaced takes that word out of the way.
        if _ends_an_address(match, match.group(1) or match.group(2)):
            continue
        end = ipv6_end(text, match.end())
        if end is None:
            continue
        out += (text[done : match.start()], REDACTED_EMAIL)
        done = end
    return "".join(out) + text[done:] if out else text


def _is_ipv6(candidate: str) -> bool:
    try:
        ipaddress.IPv6Address(candidate)
    except ValueError:
        return False
    return True


# A Tracearr API key: ``trr_pub_`` and 43 characters of letters, digits, ``_`` and ``-``. Found by
# that prefix, with 20 or more characters after it, and what follows as far as the run goes; or
# with any number where the text was cut (#444).
_TRR_KEY: Final = re.compile(
    r"(?<![A-Za-z0-9])trr_pub_(?:[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]*(?=" + re.escape(TRUNCATED) + "))"
)


# One of MCParr's own bearer tokens: ``mcp_``, then an id of 8 lower-case letters and digits or
# the word ``default``, then ``_`` and 43 characters of letters, digits, ``_`` and ``-``. Found by
# that prefix as the Tracearr key is, with 20 or more characters after it, or with any number where
# the text was cut (#464). A ``default`` made by an older release is 43 plain characters with no
# prefix, so it is not told apart here.
#
# The edge before a named one is any character but a letter or digit, or a percent escape
# (``%20``, ``%3D``): the escape's last character is a digit or letter, and a value right after it
# is still a value. ``mcp_default_`` needs no edge: it is found also with letters glued before it,
# such as the ``n`` of a ``\n`` written out, where the other passes miss it more often than they
# miss a bare run (the word ``default`` makes it look less random).
#
# The run of 20 or more must hold a capital letter or a ``-``, which a file name such as
# ``mcp_settings_backup_20241201_final.json`` or ``mcp_default_settings_backup.json`` does not: a
# made token lacks both with probability ``(37/64)**43``, about 6 in 10**11 by calculation; none
# of 100,000 made-up values did, in the tests. The run is taken whole and then looked at: a
# look-ahead from each ``mcp_`` in a long run took time that grew with the square of its length.
_EDGE: Final = r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))"
_MCP_TOKEN: Final = re.compile(
    r"(?:mcp_default_|"
    + _EDGE
    + r"mcp_[a-z0-9]{8}_)([A-Za-z0-9_-]*+)|"
    + _EDGE
    + r"mcp_[a-z0-9]{0,8}(?="
    + re.escape(TRUNCATED)
    + ")"
)
_CAPITAL_OR_DASH: Final = re.compile(r"[A-Z-]")


def _mcp_token(match: re.Match[str]) -> str:
    run = match.group(1)
    # No run: the text was cut inside the prefix.
    if run is None or match.string.startswith(TRUNCATED, match.end()):
        return REDACTED
    return REDACTED if len(run) >= 20 and _CAPITAL_OR_DASH.search(run) else match.group(0)


def _mcp_tokens(text: str) -> str:
    return _MCP_TOKEN.sub(_mcp_token, text)


def _prefixed_keys(text: str) -> str:
    if "trr_pub_" in text:
        text = _TRR_KEY.sub(REDACTED, text)
    return _mcp_tokens(text) if "mcp_" in text else text


def _link_logins(text: str) -> str:
    """The user name and the password in the path of a stream link, and a user name beside a
    password in a query, hidden (#476)."""
    return hide_logins(text, REDACTED, TRUNCATED)


def _download_links(text: str) -> str:
    """A key in the path of a download, RSS or torrent link, hidden (#444)."""
    return hide_download_links(text, REDACTED, TRUNCATED)


def _ipv6_at_mark(match: re.Match[str]) -> str:
    # Only an address with a mark on one side: any other was read by the first pass already.
    text, start, end = match.string, match.start(), match.end()
    if text.endswith(HELD_MARK, 0, start) or text.startswith(HELD_MARK, end):
        return _ipv6(match)
    return match.group(0)


def _ipv4(match: re.Match[str]) -> str:
    if all(int(part) <= 255 for part in match.group(1).split(".")):
        return REDACTED_IP
    return match.group(0)


def _char_class(char: str) -> int:
    if char.isdigit():
        return 0
    return 1 if char.isupper() else 2


def _looks_random(run: str) -> bool:
    if not (
        any(c.isupper() for c in run)
        and any(c.islower() for c in run)
        and any(c.isdigit() for c in run)
    ):
        return False
    changes = sum(
        1
        for a, b in itertools.pairwise(run)
        if a.isalnum() and b.isalnum() and _char_class(a) != _char_class(b)
    )
    return changes * 3 >= len(run)


def _token_pass(text: str) -> str:
    """The token pass over ``text``: a run that looks random is hidden, but for the tail of a
    release name (#383)."""
    tails = Tails(text, is_credential_name)
    return _TOKEN_LIKE.sub(lambda match: _token_like(match, tails), text)


def _token_pass_marked(text: str) -> str:
    tails = Tails(text, is_credential_name)
    return _TOKEN_LIKE.sub(lambda match: _token_like_marked(match, tails), text)


def _tail_of(match: re.Match[str], tails: Tails) -> bool:
    """Whether a run that looks random is the tail of a release name (see ``release_tail``), asked
    of no run that the pass would show."""
    return tails.is_tail(match.start(), match.end())


def _token_like(match: re.Match[str], tails: Tails | None = None) -> str:
    # A held value's mark is letters, which would make a run look less random than the text it
    # stands in for: the run is judged without the marks, and each part beside a mark on its own,
    # each of them without a "-" or "_" at its ends (what joined a part to the value).
    run = match.group(0)
    if HELD_MARK not in run:
        if not _looks_random(run):
            return run
        return run if tails is not None and _tail_of(match, tails) else REDACTED
    parts = [run.replace(HELD_MARK, ""), *run.split(HELD_MARK)]
    return REDACTED if any(_looks_random(part.strip("_-")) for part in parts) else run


def _token_like_marked(match: re.Match[str], tails: Tails | None = None) -> str:
    # As _token_like, and a part beside a mark holding a long hex run is taken as random too, so
    # the whole run is masked, not just the hex beside the mark (#212).
    run = match.group(0)
    if HELD_MARK not in run:
        return _token_like(match, tails)
    parts = [run.replace(HELD_MARK, ""), *run.split(HELD_MARK)]
    random = any(_looks_random(p.strip("_-")) or _HEX_RUN.search(p) for p in parts[1:])
    return REDACTED if random or _looks_random(parts[0].strip("_-")) else run


# A held value shorter than this is matched only as a whole word, so a short password does not
# cut ordinary words apart; a longer one is matched wherever it appears.
_WHOLE_WORD_BELOW: Final = 8

_ASCII_ALNUM: Final = frozenset(string.ascii_letters + string.digits)
# The percent-encodings an app may write a value in (#134): the characters besides ASCII letters
# and digits each leaves as they are, and whether it writes a space as "+". Each is held with
# upper-case hex and with lower-case hex.
_PERCENT_STYLES: Final = (
    # RFC 3986's unreserved characters, as Python's quote(safe="") keeps them.
    ("-_.~", False),
    # Python's quote(), which keeps "/" too.
    ("-_.~/", False),
    # Python's quote_plus(safe="") and Go's url.QueryEscape (go1.23.0 src/net/url/url.go,
    # shouldEscape with encodeQueryComponent).
    ("-_.~", True),
    # Go's url.PathEscape (the same file, encodePathSegment), which keeps "$&+:=@".
    ("-_.~$&+:=@", False),
    # JavaScript's encodeURIComponent (ECMA-262: uriUnreserved, "-_.!~*'()").
    ("-_.!~*'()", False),
    # .NET's WebUtility.UrlEncode, in upper-case hex, and HttpUtility.UrlEncode, in lower-case hex
    # (dotnet/runtime v8.0.0: WebUtility.cs and HttpEncoderUtility.cs, IsUrlSafeChar).
    ("-_.!*()", True),
)
_UPPER_HEX: Final = re.compile(r"%[0-9A-F]{2}")
# Go's encoding/json writes "<", ">", "&", U+2028 and U+2029 as escapes in lower-case hex, and
# any other character as Python does with ensure_ascii off (go1.23.0 encode.go, appendString).
_GO_JSON: Final = str.maketrans(
    {"<": "\\u003c", ">": "\\u003e", "&": "\\u0026", "\u2028": "\\u2028", "\u2029": "\\u2029"}
)
# .NET's System.Text.Json by default (dotnet/runtime v8.0.0: DefaultJavaScriptEncoder.cs, and
# AllowedBmpCodePointsBitmap.ForbidHtmlCharacters) writes these short escapes, and every other
# character outside printable ASCII, and each of _DOTNET_ESCAPED, as a \u escape in upper-case hex
# (HexConverter's default): a character past U+FFFF as its surrogate pair.
_DOTNET_SHORT: Final = {
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
    "\\": "\\\\",
}
_DOTNET_ESCAPED: Final = frozenset("<>&'\"+`")
# Markup escapes: the fence's; Python's html.escape; Go's html.EscapeString (go1.23.0
# src/html/escape.go); .NET's WebUtility.HtmlEncode (v8.0.0 WebUtility.cs), which also writes the
# characters from 160 to 255 as decimal entities.
_MARKUP: Final = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
_ENTITIES: Final = (
    MARKUP_ESCAPES,
    str.maketrans({**_MARKUP, '"': "&quot;", "'": "&#x27;"}),
    str.maketrans({**_MARKUP, '"': "&#34;", "'": "&#39;"}),
    str.maketrans(
        {**_MARKUP, '"': "&quot;", "'": "&#39;", **{chr(c): f"&#{c};" for c in range(160, 256)}}
    ),
)


def _percent(text: str, safe: str, plus: bool) -> str:
    """``text`` percent-encoded as UTF-8, with upper-case hex, keeping ASCII letters, digits and
    ``safe``, and a space as "+" with ``plus``. A lone surrogate raises UnicodeEncodeError, as
    :func:`urllib.parse.quote` does."""
    shown: list[str] = []
    for byte in text.encode():
        char = chr(byte)
        if char in _ASCII_ALNUM or (byte < 128 and char in safe):
            shown.append(char)
        elif plus and char == " ":
            shown.append("+")
        else:
            shown.append(f"%{byte:02X}")
    return "".join(shown)


def _lower_hex(text: str) -> str:
    return _UPPER_HEX.sub(lambda match: match.group(0).lower(), text)


def _dotnet_json(text: str) -> str:
    shown: list[str] = []
    for char in text:
        if char in _DOTNET_SHORT:
            shown.append(_DOTNET_SHORT[char])
        elif " " <= char <= "~" and char not in _DOTNET_ESCAPED:
            shown.append(char)
        else:
            units = char.encode("utf-16-be")
            shown.extend(f"\\u{units[i]:02X}{units[i + 1]:02X}" for i in range(0, len(units), 2))
    return "".join(shown)


def _forms(value: str) -> set[str]:
    """``value`` as an app or MCParr may write it: as is, in Unicode's composed and decomposed
    forms, JSON-escaped (as Python, Go and .NET write JSON), percent-encoded (as Python, Go,
    JavaScript and .NET do, with either case of hex, and twice), each with the markup escapes of
    the fence, Python, Go and .NET, and each in upper and lower case (a hex key shown in
    capitals). Each also as it reads once the redactor or a fence has cleaned it, so a value
    holding a character either removes, or a line break, is still found in text cleaned the
    same way (#167)."""
    cleaned = {value, strip_invisible(value), clean_text(value)}
    bases = cleaned | {unicodedata.normalize(f, b) for b in cleaned for f in ("NFC", "NFD")}
    written: set[str] = set()
    for base in bases:
        unescaped = json.dumps(base, ensure_ascii=False)[1:-1]
        written |= {
            base,
            json.dumps(base)[1:-1],
            unescaped,
            unescaped.translate(_GO_JSON),
            _dotnet_json(base),
        }
        for safe, plus in _PERCENT_STYLES:
            encoded = _percent(base, safe, plus)
            written |= {encoded, _lower_hex(encoded)}
        once = _percent(base, "-_.~", False)
        for twice in (_percent(once, "-_.~", False), _percent(_lower_hex(once), "-_.~", False)):
            written |= {twice, _lower_hex(twice)}
    escaped = written | {form.translate(table) for form in written for table in _ENTITIES}
    return {f for form in escaped for f in (form, form.upper(), form.lower()) if f}


def written_forms(value: str) -> frozenset[str]:
    """``value`` in every form a held value is found in (see :class:`HeldSecrets`): for a value
    an adapter declares to the shared masker (:mod:`mcparr.safety.masker`). A value with a lone
    surrogate, which no encoding writes, is also taken as a fence cleans it, so this never
    raises (#333)."""
    try:
        return frozenset(_forms(value))
    except UnicodeEncodeError:
        return frozenset({value, *_forms(clean_text(value))})


# A whole parameter name that the secret-parameter passes take as a credential's.
_CREDENTIAL_NAME: Final = re.compile(rf"(?i)[{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES_WIDE})")


def is_credential_name(name: str) -> bool:
    """Whether ``name``, a parameter's name, is one whose value the redactor masks as a
    credential's (``apikey``, ``MY_TOKEN``, ``passkey``), and not one of the names that end like
    one but hold nothing secret (``ratingKey``) (#333)."""
    return _CREDENTIAL_NAME.fullmatch(name) is not None and not _NOT_SECRET.search(f"{name}=")


def _forms_as_before(value: str) -> set[str]:
    """``value``'s forms as f2c9936 held them: as is, JSON-escaped, percent-encoded as Python
    does, each with the fence's markup escapes, and each in upper and lower case, also once
    cleaned. What the bound for a text is found with (see :func:`redact`) (#134)."""
    written = {
        form
        for base in {value, strip_invisible(value), clean_text(value)}
        for form in (
            base,
            json.dumps(base)[1:-1],
            json.dumps(base, ensure_ascii=False)[1:-1],
            quote(base, safe=""),
            quote(base),
            quote_plus(base, safe=""),
        )
    }
    escaped = written | {form.translate(MARKUP_ESCAPES) for form in written}
    return {f for form in escaped for f in (form, form.upper(), form.lower()) if f}


_ALNUM_RUN: Final = re.compile(r"[A-Za-z0-9]+")


def _key(value: str, forms: Iterable[str]) -> str:
    """The longest run of ASCII letters and digits in ``value`` that every one of ``forms``
    holds, in any case, case-folded; "" if none does."""
    folded = [f.casefold() for f in forms]
    runs = sorted({run.casefold() for run in _ALNUM_RUN.findall(value)}, key=len, reverse=True)
    return next((run for run in runs if all(run in f for f in folded)), "")


# What a decoder writes for bytes it cannot read, as a cut inside a character leaves them.
_UNREADABLE: Final = "\ufffd"


def _masked(text: str, spans: Iterable[tuple[int, int]], marker: str = REDACTED) -> str:
    """``text`` with each run of overlapping or touching ``spans`` replaced by one marker."""
    shown: list[str] = []
    done = 0
    for start, end in sorted(spans):
        if end <= done:
            continue
        if start > done or not shown:
            shown.append(text[done:start])
            shown.append(marker)
        done = end
    shown.append(text[done:])
    return "".join(shown)


_View = tuple[str, array[int] | None]


class _Kept:
    """The views of the last four texts a tool call read (see :func:`_views`)."""

    def __init__(self) -> None:
        self.views: tuple[tuple[str, list[_View]], ...] = ()


# A call reads the same text several times over (found, noted, scrubbed): within a tool call
# (see holding), the views of the last four texts this long or longer are kept, not made again
# each time, and are let go when the call ends (#134). A shorter one costs little to read again,
# and would push a long one out.
_KEPT: ContextVar[_Kept | None] = ContextVar("mcparr_kept_views", default=None)
_KEPT_FROM: Final = 1024


def _views(text: str) -> list[_View]:
    """``text`` as it is, and with the characters a fence removes taken out, if it holds any,
    with where each of its characters stands in ``text``."""
    kept = _KEPT.get() if len(text) >= _KEPT_FROM else None
    if kept is not None:
        for read, found in kept.views:
            if read is text or (len(read) == len(text) and read == text):
                return found
    stripped = strip_invisible_map(text)
    views: list[_View] = [(text, None)] if stripped is None else [(text, None), stripped]
    if kept is not None:
        kept.views = ((text, views), *kept.views[:3])
    return views


def _span(at: array[int] | None, start: int, end: int) -> tuple[int, int]:
    """A span of a view of a text (see _views) as a span of the text."""
    return (start, end) if at is None else (at[start], at[end - 1] + 1)


def _with_overlapping(
    spans: list[tuple[int, int]], others: Iterable[tuple[int, int]]
) -> list[tuple[int, int]]:
    """``spans``, and each of ``others`` that overlaps one of them, or one taken in so: one pass
    over them all in order, keeping each run of overlapping ones that holds one of ``spans``."""
    taken: list[tuple[int, int]] = []
    run: list[tuple[int, int]] = []
    held, reach = False, 0
    every = sorted([(s, e, True) for s, e in spans] + [(s, e, False) for s, e in others])
    for start, end, own in every:
        if run and start < reach:
            run.append((start, end))
            held, reach = held or own, max(reach, end)
            continue
        if held:
            taken += run
        run, held, reach = [(start, end)], own, end
    if held:
        taken += run
    return taken


# The most searches a HeldSecrets keeps compiled for the held forms text was found to hold.
_KEPT_SEARCHES: Final = 256


class HeldSecrets:
    """The values of the credentials MCParr holds, removed from everything it sends back
    (GHSA-g586-q6f4-wwfc). Not their shape: the values themselves, whatever they look like.

    ``watch`` names values to note when found: :attr:`seen` gathers each one found (#300).
    ``user_names`` names values held only as a user name, for any instance, enabled or disabled,
    never as a password, a key or any other part: the shared masker finds those as this class
    does, and every other value as a credential (#333)."""

    def __init__(
        self,
        values: Iterable[str],
        *,
        watch: Iterable[str] = (),
        user_names: Iterable[str] = (),
        forms: Callable[[str], set[str]] = _forms,
    ) -> None:
        self.values = tuple(v for v in values if v)
        self.watch = frozenset(watch) & frozenset(self.values)
        self.user_names = frozenset(user_names) & frozenset(self.values)
        self.seen: set[str] = set()
        # A form is matched only as a whole word when it and the value it comes from are both
        # short: a long value cleaned down to a short form is still matched anywhere.
        self._anywhere: dict[str, bool] = {}
        self._watched: dict[str, set[str]] = {}
        # Each value's forms are looked for only in text that holds its key, in any case: the
        # longest run of ASCII letters and digits every form holds, which no encoding here
        # changes. A value with none is looked for in every text (#134).
        by_key: dict[str, set[str]] = {}
        keyless: set[str] = set()
        for v in self.values:
            written = forms(v)
            for f in written:
                self._anywhere[f] = self._anywhere.get(f, False) or len(v) >= _WHOLE_WORD_BELOW
                if v in self.watch:
                    self._watched.setdefault(f, set()).add(v)
            key = _key(v, written)
            (by_key.setdefault(key, set()) if key else keyless).update(written)
        ordered = sorted(self._anywhere, key=lambda f: (-len(f), f))
        self._forms = tuple(ordered)

        def longest_first(forms: Iterable[str]) -> tuple[str, ...]:
            return tuple(sorted(forms, key=lambda f: (-len(f), f)))

        # Under each key, the forms as each reads in any case: one look for the forms that differ
        # only in case, and only then for each (#134).
        self._by_key: dict[str, dict[str, tuple[str, ...]]] = {}
        for key, under in by_key.items():
            folds: dict[str, set[str]] = {}
            for f in under:
                folds.setdefault(f.casefold(), set()).add(f)
            self._by_key[key] = {fold: longest_first(same) for fold, same in folds.items()}
        self._keyless = longest_first(keyless)
        self.longest = len(ordered[0]) if ordered else 0
        # The same forms as they read inside JSON text, for a quick look at a whole answer.
        self._in_json = tuple(
            dict.fromkeys(
                json.dumps(f, ensure_ascii=ascii_only)[1:-1]
                for f in ordered
                for ascii_only in (True, False)
            )
        )
        self._searches: dict[tuple[str, ...], re.Pattern[str]] = {}
        self._as_before = self if forms is _forms_as_before else None
        self._credentials: HeldSecrets | None = None
        self._added: frozenset[str] | None = None

    @property
    def credentials(self) -> HeldSecrets:
        """These values but the ones held only as a user name: what a result is checked for when
        the operator shows user names (#333). ``self`` where there are none."""
        if not self.user_names:
            return self
        if self._credentials is None:
            self._credentials = HeldSecrets(
                (v for v in self.values if v not in self.user_names), watch=self.watch
            )
        return self._credentials

    @property
    def as_before(self) -> HeldSecrets:
        """These values, found only in the forms f2c9936 found them in: for the bound (#134)."""
        if self._as_before is None:
            self._as_before = HeldSecrets(self.values, forms=_forms_as_before)
        return self._as_before

    @property
    def added(self) -> frozenset[str]:
        """The forms held that f2c9936 did not hold (#134)."""
        if self._added is None:
            self._added = frozenset(self._forms) - frozenset(self.as_before._forms)
        return self._added

    def adds_to_before(self, text: str) -> bool:
        """Whether ``text`` holds a form of a held value that f2c9936 did not hold, as written
        or with the characters a fence removes taken out: only such text is scrubbed otherwise
        than it was then (#134)."""
        added = self.added
        views = _views(text)
        return (
            bool(added) and any(f in added for view, _ in views for f in self._present(view))
        ) or any(encoded.holds(view, self) for view, _ in views)

    def __bool__(self) -> bool:
        return bool(self._forms)

    def _present(self, text: str) -> tuple[str, ...]:
        """The forms ``text`` holds, longest first: a quick look, before any pattern is run, at
        only the forms of the values whose key ``text`` holds (#134)."""
        folded = text.casefold()
        found = {
            f
            for key, folds in self._by_key.items()
            if key in folded
            for fold, forms in folds.items()
            if fold in folded
            for f in forms
            if f in text
        }
        found.update(f for f in self._keyless if f in text)
        return tuple(sorted(found, key=lambda f: (-len(f), f)))

    def _search(self, forms: tuple[str, ...]) -> re.Pattern[str]:
        """A pattern that finds ``forms`` at every place one starts, overlapping ones included,
        the longest at each place."""
        search = self._searches.get(forms)
        if search is None:
            alternatives = "|".join(
                re.escape(f)
                if self._anywhere[f] or len(f) >= _WHOLE_WORD_BELOW
                else rf"(?<![^\W_]){re.escape(f)}(?![^\W_])"
                for f in forms
            )
            search = re.compile(f"(?=({alternatives}))")
            if len(self._searches) >= _KEPT_SEARCHES:
                self._searches.clear()
            self._searches[forms] = search
        return search

    def _found(
        self, text: str, start: int = 0, end: int | None = None, *, note: bool = True
    ) -> list[tuple[int, int]]:
        """:meth:`_plain`, and the runs of Base64 that hold a held value (see :mod:`encoded`)."""
        found = encoded.held_in(text, self, start, end, note=note)
        if _BOUND.get() is not None and any(f.encoded for f in found):
            _differs()
        return [(f.start, f.end) for f in found]

    def _plain(
        self, text: str, start: int = 0, end: int | None = None, *, note: bool = True
    ) -> list[tuple[int, int]]:
        """Where each held value in ``text[start:end]`` is, overlapping ones included, so a value
        written over the end of another is found too, and :func:`_masked` hides them together.
        The search runs in C over the forms ``text`` holds alone, so a run of one character a
        held value is made of takes one step a character, whatever the number of values (#134);
        a lookbehind still sees the text before ``start``. A watched value found is noted in
        :attr:`seen`, with ``note``."""
        end = len(text) if end is None else end
        forms = self._present(text[start:end])
        if not forms:
            return []
        if _BOUND.get() is not None and not self.added.isdisjoint(forms):
            _differs()
        spans = [match.span(1) for match in self._search(forms).finditer(text, start, end)]
        if note and self._watched:
            for s, e in spans:
                self._noted(self._watched.get(text[s:e], ()))
        return spans

    def _noted(self, names: Iterable[str]) -> None:
        """Note ``names`` in :attr:`seen`: or, within a bound for these values (see _noting), in
        that bound's own set, for it to note only where what it gives shows them (#300)."""
        gathering = _NOTED.get()
        if gathering is not None and gathering[0] is self:
            gathering[1].update(names)
        else:
            self.seen.update(names)

    def note_values(self, names: Iterable[str]) -> None:
        """Note each of ``names``, watched values another search found (the shared masker's,
        :mod:`mcparr.safety.masker`), as a search here notes one (see :attr:`seen`) (#333)."""
        self._noted(set(names) & self.watch)

    def _spans(self, text: str, *, note: bool = True) -> list[tuple[int, int]]:
        """Every held value in ``text``, found as it is and with the characters a fence removes
        taken out (#167)."""
        spans: list[tuple[int, int]] = []
        for view, at in _views(text):
            found = self._found(view, note=note)
            spans += found if at is None else [(at[s], at[e - 1] + 1) for s, e in found]
        return spans

    def crosses(self, text: str, *points: int) -> bool:
        """Whether a held value in ``text`` has one of ``points`` (indexes into it) inside it,
        not at its edge: a value that a cut there would split."""
        if not self:
            return False
        return any(a < p < b for a, b in self._spans(text, note=False) for p in points)

    def extent(self, text: str, start: int = 0, end: int = 0) -> tuple[int, int]:
        """How much of ``text`` the held values cover, as the number of runs and their total
        length, not counting a value wholly inside ``text[start:end]`` (MCParr's own constant).
        What :meth:`scrub_outside` would hide, measured: for comparing two texts."""
        spans = sorted(
            s for s in self._spans(text, note=False) if not (start <= s[0] and s[1] <= end)
        )
        runs = covered = done = 0
        for a, b in spans:
            if b <= done:
                continue
            if a >= done:
                runs += 1
            covered += b - max(a, done)
            done = b
        return runs, covered

    def scrub_outside(self, text: str, start: int, end: int) -> str:
        """``text`` with every held value replaced by the marker, except one that lies wholly
        inside ``text[start:end]``: MCParr's own constant text there. A value that reaches out of
        that part is hidden, the part of it inside as well."""
        if not self:
            return text
        spans = [s for s in self._spans(text) if not (start <= s[0] and s[1] <= end)]
        return _masked(text, spans) if spans else text

    def scrub(
        self,
        text: str,
        marker: str = REDACTED,
        *,
        also: Iterable[re.Pattern[str]] = (),
        note: bool = True,
    ) -> str:
        """``text`` with every held value replaced by ``marker``: found in ``text`` as it is, and
        in ``text`` with the characters a fence removes taken out, so such a character inside a
        value, or between two values that overlap, hides no part of either (#167). Every value
        found either way is hidden, with any that overlap it, under one marker. So is each match
        of an ``also`` pattern that overlaps a held value, found either way (#134). Without
        ``note``, a watched value found is not noted: for text read but not returned (#300)."""
        if not self:
            return text
        spans = self._spans(text, note=note)
        patterns = list(also)
        if spans and patterns:
            others = [
                _span(at, *match.span())
                for view, at in _views(text)
                for pattern in patterns
                for match in pattern.finditer(view)
                if match.end() > match.start()
            ]
            joined = _with_overlapping(spans, others)
            if len(joined) > len(spans):
                _differs()
            spans = joined
        return _masked(text, spans, marker) if spans else text

    def cut(self, text: str, limit: int, marker: str = REDACTED, *, hidden: bool = True) -> str:
        """``text`` cut to ``limit`` characters, except that a held value the cut would split is
        replaced whole by the marker: no first part of it is left at the cut. A value is found as
        written, and with the characters a fence removes taken out (#134); without ``hidden``,
        only as written, as f2c9936 found it."""
        if len(text) <= limit or not self:
            return text[:limit]
        # With none of those characters, only a value that starts less than its length before
        # the cut can cross it, so only that much of the text is searched.
        # With them taken out, a value that starts before the cut starts before it there too and
        # ends less than its length after it, so that text is searched only so far.
        # What is found here is not noted (see seen): the redactor finds what is kept again.
        views = _views(text) if hidden else []
        removed = sorted(
            span
            for view, at in views[1:]
            for s, e in self._found(view, 0, min(len(view), limit + self.longest), note=False)
            if (span := _span(at, s, e))[0] < limit
        )
        # The furthest any of them, to each one, reaches: the first to reach past a cut is the
        # one crossing it that starts first, if it starts before the cut.
        reach = list(itertools.accumulate((e for _, e in removed), max))
        cut = limit
        while True:
            start, end = max(0, cut - self.longest + 1), cut + self.longest
            crossing = [s for s, e in self._found(text, start, end, note=False) if s < cut < e]
            first = bisect.bisect_right(reach, cut)
            if first < len(removed) and removed[first][0] < cut:
                crossing.append(removed[first][0])
            if not crossing:
                break
            cut = min(crossing)  # and again, for a value that overlaps the one that crossed
        return text[:cut] + marker if cut < limit else text[:limit]

    def _head(self, view: str, least: int) -> int:
        """How much of ``view``'s start, ``least`` characters or longer after any U+FFFD, is
        the end of a held value; 0 if none is."""
        # A cut inside a character of the value leaves its bytes as U+FFFD before the rest.
        rest = view.lstrip(_UNREADABLE)
        if len(rest) < least:
            return 0
        head, size = rest[:least], 0
        for form in self._forms:
            at = form.find(head, 1)
            while at != -1:
                if len(form) - at > size and rest.startswith(form[at:]):
                    size = len(form) - at
                at = form.find(head, at + 1)
        return len(view) - len(rest) + size if size else 0

    def _tail(self, view: str, least: int) -> int:
        """How much of ``view``'s end, before any U+FFFD, is the start of a held value, from
        where it starts; ``len(view)`` if none is."""
        # A cut inside a character of the value leaves its bytes as U+FFFD after the start.
        rest = view.rstrip(_UNREADABLE)
        if len(rest) < least:
            return len(view)
        tail, size = rest[-least:], 0
        for form in self._forms:
            at = form.find(tail)
            while at != -1:
                if size < at + least < len(form) and rest.endswith(form[: at + least]):
                    size = at + least
                at = form.find(tail, at + 1)
        return len(rest) - size if size else len(view)

    def trim_start(
        self, text: str, *, least: int, marker: str = REDACTED, hidden: bool = True
    ) -> str:
        """``text`` with every held value removed, and a first part, ``least`` characters or
        longer, that is the end of a held value: what is left of a value when text was cut, out
        of sight, before it began. Both are found in ``text`` as it is, and with the characters
        a fence removes taken out (#134), and hidden together, so a value inside another (a user
        name in a password) hides no part of the outer one. Without ``hidden``, they are found
        only as written, as f2c9936 found them."""
        if not self:
            return text
        views = _views(text) if hidden else [(text, None)]
        spans = [_span(at, s, e) for view, at in views for s, e in self._found(view)]
        for view, at in views:
            if end := max(self._head(view, least), encoded.edge(view, self, least) or 0):
                spans.append((0, _span(at, 0, end)[1]))
        return _masked(text, spans, marker)

    def trim_end(
        self, text: str, *, least: int, marker: str = REDACTED, hidden: bool = True
    ) -> str:
        """``text`` with every held value removed, and a last part, ``least`` characters or
        longer, that is the start of a held value: what is left of a value when text was cut,
        out of sight, after it ended. Found and hidden as :meth:`trim_start` does."""
        if not self:
            return text
        views = _views(text) if hidden else [(text, None)]
        spans = [_span(at, s, e) for view, at in views for s, e in self._found(view)]
        for view, at in views:
            start = self._tail(view, least)
            if (run := encoded.edge(view, self, least, end=True)) is not None:
                start = min(start, run)
            if start < len(view):
                spans.append((_span(at, start, len(view))[0], len(text)))
        return _masked(text, spans, marker)

    def watches(self, text: str) -> bool:
        """Whether a watched value may be in ``text``, as written or with the characters a fence
        removes taken out: a quick check before :meth:`note`."""
        return any(f in view for view, _ in _views(text) for f in self._watched)

    def note(self, text: str) -> None:
        """Note each watched value in ``text`` (see :attr:`seen`), hiding nothing: for text a
        kind keeps from what it scrubbed whole, without noting (#300)."""
        if self._watched:
            self._spans(text)

    def spans(self, text: str) -> list[tuple[int, int]]:
        """Where each held value in ``text`` is, as :meth:`scrub` finds it, without noting it."""
        return self._spans(text, note=False) if self else []

    def appears_in(self, dumped: str) -> bool:
        """Whether a held value may appear in ``dumped``, a JSON text: a quick check before a
        result is cleaned (``service.clean_result``)."""
        return any(form in dumped for form in self._in_json) or encoded.holds(dumped, self)

    def scrub_json(self, value: object) -> object:
        """``value``, a JSON value, with every string scrubbed, keys included. A tool's result is
        cleaned by its schema instead (``service.clean_result``), which keeps MCParr's own text."""
        if isinstance(value, str):
            return self.scrub(value)
        if isinstance(value, list):
            return [self.scrub_json(v) for v in value]
        if isinstance(value, dict):
            return {
                self.scrub(k) if isinstance(k, str) else k: self.scrub_json(v)
                for k, v in value.items()
            }
        return value


_HELD: ContextVar[HeldSecrets | None] = ContextVar("mcparr_held_secrets", default=None)


@contextmanager
def holding(held: HeldSecrets) -> Iterator[None]:
    """Within this block (a tool call, and the tasks and threads it starts), :func:`redact` also
    removes ``held``'s values."""
    token = _HELD.set(held)
    kept = _KEPT.set(_Kept()) if _KEPT.get() is None else None
    try:
        yield
    finally:
        if kept is not None:
            _KEPT.reset(kept)
        _HELD.reset(token)


_MARKED: ContextVar[bool] = ContextVar("mcparr_marked", default=False)


@contextmanager
def marked() -> Iterator[None]:
    """Within this block, :func:`redact` takes its passes for a held value's mark even on text
    with none left: for text a kind redacted with ``keep_marks`` while it held a mark, which that
    pass may have masked with the run around it (#212)."""
    token = _MARKED.set(True)
    try:
        yield
    finally:
        _MARKED.reset(token)


# The values the running configuration holds, for text this process writes outside a tool call:
# its own log (#134). The service sets it at start and on every reload.
_PROCESS_HELD: HeldSecrets | None = None


def hold_for_process(held: HeldSecrets) -> None:
    """Make ``held`` the values MCParr's own log removes outside a tool call (see
    :func:`holding_for_log`)."""
    global _PROCESS_HELD
    _PROCESS_HELD = held


@contextmanager
def holding_also(values: Iterable[str]) -> Iterator[None]:
    """Within this block, ``values`` are held as well as the process's own (#134): credentials
    typed into the interface's Test, sent before they are saved and so before they are held."""
    base = _PROCESS_HELD.values if _PROCESS_HELD is not None else ()
    with holding(HeldSecrets([*base, *values])):
        yield


def process_held() -> HeldSecrets | None:
    """The values this process's own log removes outside a tool call (see
    :func:`hold_for_process`); None before the first is set."""
    return _PROCESS_HELD


# What ``holding_for_log`` worked out for a call's set: the process's set it was worked out for
# (held weakly) and the union, or None where the call's set holds every value of the process's.
# The entry goes with the call's set, and neither set is kept alive by it: a record is masked
# with no work beyond one lookup, and a value that is no longer held is not kept here.
_BOTH: Final[weakref.WeakKeyDictionary[HeldSecrets, tuple[weakref.ref[HeldSecrets], object]]] = (
    weakref.WeakKeyDictionary()
)
_BOTH_LOCK: Final = threading.Lock()
_NONE: Final = object()


def _both(current: HeldSecrets, process: HeldSecrets) -> HeldSecrets:
    """``current``'s and ``process``'s values together. A value is kept apart as a user name only
    where every set that holds it holds it so (see :class:`HeldSecrets`)."""
    values = dict.fromkeys([*current.values, *process.values])
    names = {
        v
        for v in values
        if (v not in current.values or v in current.user_names)
        and (v not in process.values or v in process.user_names)
    }
    return HeldSecrets(values, watch=current.watch | process.watch, user_names=names)


def held_union(first: HeldSecrets, second: HeldSecrets) -> HeldSecrets:
    """``first`` where it holds every value of ``second``; else both sets together (see
    :func:`_both`). For a call that ends holding more than it began with, or other values, as a
    session id taken during it, or a key a save replaced: its text is checked for what it was
    given at its start and what is held at its end."""
    if set(second.values) <= set(first.values):
        return first
    return _both(first, second)


def _held_together(current: HeldSecrets, process: HeldSecrets) -> HeldSecrets | None:
    """The set for a log line written in a call that holds ``current`` while the process holds
    ``process``, or None where ``current`` has every value of the process's (the same one as
    ``current`` hides). Worked out once for the pair."""
    kept = _BOTH.get(current)
    if kept is not None and kept[0]() is process:
        return None if kept[1] is _NONE else kept[1]  # type: ignore[return-value]
    both = None if set(process.values) <= set(current.values) else _both(current, process)
    with _BOTH_LOCK:
        _BOTH[current] = (weakref.ref(process), _NONE if both is None else both)
    return both


@contextmanager
def holding_for_log() -> Iterator[None]:
    """Within this block, what MCParr's own log writes has the values of the call or Test that is
    running and those of the process together (#134). A call holds the values it had at its
    start: a token a login gives during it is in the process's set at once and not in the call's,
    so a library's record of the call's failure could show it. With no call, the process's own."""
    current, process = _HELD.get(), _PROCESS_HELD
    if process is None or current is process:
        yield
    elif current is None:
        with holding(process):
            yield
    elif (both := _held_together(current, process)) is None:
        yield
    else:
        with holding(both):
            try:
                yield
            finally:
                current.seen |= both.seen


def without_held(text: str) -> str:
    """``text`` with every held value removed: the values of the call or Test that is running
    and those of the process together, as :func:`holding_for_log` has them, so a value taken
    during it (a session id the app gave in its first answer) is hidden too. For the answer of
    a Test, which a kind masked with the values held when it began."""
    with holding_for_log():
        held = _HELD.get() or _PROCESS_HELD
        return held.scrub(text) if held is not None else text


def held_margin() -> int:
    """During a tool call, the length of the longest form of a held value; otherwise 0. Text
    read this far past a cut holds any value the cut would split."""
    held = _HELD.get()
    return encoded.margin(held) if held is not None else 0


def cut_held(text: str, limit: int) -> str:
    """``text[:limit]``, for service text cut before it is redacted: during a tool call, a held
    value the cut would split is replaced whole (see :meth:`HeldSecrets.cut`)."""
    held = _HELD.get()
    if held is None:
        return text[:limit]
    if held.as_before is held:
        return held.cut(text, limit, HELD_MARK, hidden=False)
    if _BOUND.get() is not None:
        cut = held.cut(text, limit, HELD_MARK)
        if cut != held.as_before.cut(text, limit, HELD_MARK, hidden=False):
            _differs()
        return cut
    before = held.as_before.cut(text, limit, HELD_MARK, hidden=False)
    with _noting(held) as noted:
        cut = held.cut(text, limit, HELD_MARK)
    return _bounded(held, cut, before, noted)


def current_held() -> HeldSecrets | None:
    """During a tool call, the values held (see :func:`holding`); otherwise None."""
    return _HELD.get()


def held_values() -> tuple[str, ...]:
    """During a tool call, the values held (see :func:`holding`)."""
    held = _HELD.get()
    return held.values if held is not None else ()


def value_forms(value: str) -> frozenset[str]:
    """``value`` as an app, MCParr or a fence may write it (see HeldSecrets), in lower case. A
    value with a lone surrogate, which no encoding writes, is also taken as a fence cleans it
    (without the surrogate), so this never raises."""
    try:
        forms = _forms(value)
    except UnicodeEncodeError:
        forms = {value, *_forms(clean_text(value))}
    return frozenset(form.lower() for form in forms)


def note_held(text: str) -> None:
    """During a tool call, note each watched held value in ``text`` (see
    :meth:`HeldSecrets.note`), when one may be there."""
    held = _HELD.get()
    if held is not None and held.watches(text):
        held.note(text)


def holds_held(text: str) -> bool:
    """During a tool call, whether a form of a held value may be in ``text``, as written or
    with the characters a fence removes taken out: where none is, no part of ``text`` holds one
    either, and scrubbing it changes nothing."""
    held = _HELD.get()
    return held is not None and any(
        held._present(view) or encoded.holds(view, held) for view, _ in _views(text)
    )


def watches_held(text: str) -> bool:
    """During a tool call, whether a watched held value may be in ``text``."""
    held = _HELD.get()
    return held is not None and held.watches(text)


def held_spans(text: str) -> list[tuple[int, int]]:
    """During a tool call, where each held value in ``text`` is (see :meth:`HeldSecrets.spans`)."""
    held = _HELD.get()
    return held.spans(text) if held is not None else []


def scrub_held(text: str, *, also: Iterable[re.Pattern[str]] = (), note: bool = True) -> str:
    """During a tool call, ``text`` with every held value replaced by the marker: for service
    text that is rewritten (paths shortened, characters removed) before :func:`redact` sees it,
    so no rewrite can break up a value first. Each match of an ``also`` pattern that overlaps a
    held value is replaced with it, and ``note`` is as for :meth:`HeldSecrets.scrub`."""
    held = _HELD.get()
    if held is None:
        return text
    if held.as_before is held:
        # f2c9936 hid no match of another pattern with a held value (#134).
        also = ()
    if _BOUND.get() is not None or not held.adds_to_before(text):
        return held.scrub(text, HELD_MARK, also=also, note=note)
    with _noting(held) as noted:
        scrubbed = held.scrub(text, HELD_MARK, also=also, note=note)
    return _bounded(held, scrubbed, held.as_before.scrub(text, HELD_MARK), noted)


def trim_held(text: str, *, start: bool = False, end: bool = False, least: int = 1) -> str:
    """During a tool call, ``text`` without a part of a held value, ``least`` characters or
    longer, at an edge where someone else cut it (see :meth:`HeldSecrets.trim_start`)."""
    held = _HELD.get()
    if held is None:
        return text

    def trimmed(held: HeldSecrets, *, hidden: bool) -> str:
        cut = held.trim_start(text, least=least, marker=HELD_MARK, hidden=hidden) if start else text
        return held.trim_end(cut, least=least, marker=HELD_MARK, hidden=hidden) if end else cut

    if held.as_before is held:
        return trimmed(held, hidden=False)
    if _BOUND.get() is not None:
        marked = trimmed(held, hidden=True)
        if marked != trimmed(held.as_before, hidden=False):
            _differs()
        return marked
    with _noting(held) as noted:
        marked = trimmed(held, hidden=True)
    return _bounded(held, marked, trimmed(held.as_before, hidden=False), noted)


def _bounded(held: HeldSecrets, marked: str, before: str, noted: set[str]) -> str:
    """``marked``, service text with held values marked in it, for :func:`redact` to read later:
    or, where it would then show more than ``before``, the same text as f2c9936 marked it, would
    with this redactor's passes, one mark for the whole text (see :func:`redact`), and the user
    names ``noted`` in marking it are let go, as none is shown (#134, #300)."""
    if marked != before:
        with holding(held.as_before):
            bound = _redact_main(before)
        # Read only to compare: what it notes is noted when the text given is redacted, as far
        # as the caller shows it (a Tdarr line's folders are dropped first) (#331).
        with _noting(held):
            shown = _redact_main(marked)
        if shows_other(shown, bound):
            return HELD_MARK
    held._noted(noted)
    return marked


# Within a bound (see _noting), the values held and the user names they noted there, kept from
# HeldSecrets.seen until the bound gives what it found them in: a bound that masks its whole
# output lets them go, and the names another call notes meanwhile are its own (#300).
_NOTED: ContextVar[tuple[HeldSecrets, set[str]] | None] = ContextVar("mcparr_noted", default=None)


@contextmanager
def _noting(held: HeldSecrets) -> Iterator[set[str]]:
    """Within this block, the user names ``held`` notes are gathered in the set given, not in
    :attr:`HeldSecrets.seen`; the bound notes them there (``held._noted``) where it shows them."""
    noted: set[str] = set()
    token = _NOTED.set((held, noted))
    try:
        yield noted
    finally:
        _NOTED.reset(token)


# Within :func:`bounded`, a flag that a step may have given otherwise than it did at f2c9936: a
# held value's search found a form f2c9936 did not hold, a cut or a trim gave otherwise than with
# only those forms, as written, or a match of an ``also`` pattern was hidden with a held value.
_BOUND: ContextVar[list[bool] | None] = ContextVar("mcparr_bound", default=None)


def _differs() -> None:
    """Within :func:`bounded`, flag that a step may have given otherwise than at f2c9936."""
    saw = _BOUND.get()
    if saw is not None:
        saw[0] = True


def bounded[T](
    held: HeldSecrets,
    make: Callable[[HeldSecrets], T],
    fallback: T,
    *,
    before: Callable[[HeldSecrets], T] | None = None,
    shows: Callable[[T, T], bool] | None = None,
) -> T:
    """``make(held)``, what one of MCParr's outputs is with ``held``'s values removed: or, where
    its search for them found a form f2c9936 did not hold and the output shows a character or a
    piece (see :func:`shows_other`; ``shows`` compares instead) that the same output with only
    the forms f2c9936 held does not (``before``, or ``make``, given ``held.as_before``),
    ``fallback``, and the user names noted on the way are let go. The bound is taken at the
    output, end to end, so no step after the values are marked (a split, a cut, a pass that a
    mark keeps from masking what is beside it) shows what f2c9936's output hid (#134). Within it,
    each step runs without a bound of its own."""
    if not (held.added or encoded.enabled(held)) or _BOUND.get() is not None:
        return make(held)
    # The pick is made as on main, with no last step anywhere in it; if the step would change
    # the answer picked, ``make`` runs once more with it (#379).
    stepping = _LAST_STEP.get()
    saw, note = [False], [False]
    tokens = _BOUND.set(saw), _STEP_NOTE.set(note)
    try:
        with unstepped(), _noting(held) as noted:
            made = make(held)
    finally:
        _STEP_NOTE.reset(tokens[1])
        _BOUND.reset(tokens[0])
    if saw[0]:
        with unstepped():
            bound = (before or make)(held.as_before)
        if (shows or _shows_text)(made, bound):
            return fallback
    held._noted(noted)
    if not stepping or not note[0]:
        return made
    # No pick is needed again: with the step ``make`` shows a part of what it showed, as a cut to
    # length falls where it did (see last_step_within).
    token = _BOUND.set([False])
    try:
        with _noting(held):
            return make(held)
    finally:
        _BOUND.reset(token)


def held_bounded[T](
    make: Callable[[], T],
    fallback: T,
    *,
    shows: Callable[[T, T], bool] | None = None,
) -> T:
    """During a tool call, :func:`bounded` for a kind's ``make``, which reads the values held
    from the call (see :func:`holding`); else ``make()``."""
    held = _HELD.get()
    if held is None:
        return make()

    def made(using: HeldSecrets) -> T:
        if using is held:
            return make()
        with holding(using):
            return make()

    return bounded(held, made, fallback, shows=shows)


def _shows_text(text: object, before: object) -> bool:
    return shows_other(_text(text), _text(before))


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _clear_of_marks(text: str, limit: int) -> str:
    """``text[:limit]``, but a held value's mark the cut would split is kept whole."""
    start = text.find(HELD_MARK, max(0, limit - len(HELD_MARK) + 1), limit + len(HELD_MARK))
    if start == -1 or start >= limit:
        return text[:limit]
    return text[: start + len(HELD_MARK)]


def redact(text: str, *, max_length: int = DEFAULT_MAX_LENGTH, keep_marks: bool = False) -> str:
    """Return ``text`` with every secret-shaped value, and every held one, replaced by a marker.
    With ``keep_marks``, a held value keeps its mark (see HELD_MARK), for a kind's own pattern to
    read after this; the text must then pass :func:`redact` again, which turns it into the
    marker. The answer is what the passes give, every pick among their outputs made, and then the
    last step (see :func:`last_step`) over it, so it shows no character that the answer without
    the step hides; a text kept for another pass has no step."""
    answer = _redact_main(text, max_length=max_length, keep_marks=keep_marks)
    return answer if keep_marks else last_step(answer)


def with_joined_keys[T](text: str, make: Callable[[], T], shown: Callable[[T], str | None]) -> T:
    """What ``make`` gives for ``text``; or, where a key may be joined to an IPv6 address, what it
    gives with that key read (see _V6_JOINED), if ``shown`` of that shows nothing that ``shown`` of
    the first hides (#380). Both are whole answers, each made of the outputs of one reading: what
    the two disagree on says nothing about a secret, and a caller that hid it could hide the name
    by which the last step finds a password. The last step reads such names too, so the answers
    are compared without it and with it."""
    first = make()
    before = shown(first)
    if before is None or _READ_JOINED.get() or "%" not in text:
        return first
    # As the passes read it: an invisible character parts no address from a key.
    if _V6_JOINED_THERE.search(strip_invisible(text)) is None:
        return first
    token = _READ_JOINED.set(True)
    try:
        joined = make()
    finally:
        _READ_JOINED.reset(token)
    after = shown(joined)
    if after is None or shows_other(after, before) or shows_other(stepped(after), stepped(before)):
        return first
    return joined


def _redact_main(
    text: str, *, max_length: int = DEFAULT_MAX_LENGTH, keep_marks: bool = False
) -> str:
    """:func:`redact` without the last step: what main gives, to the pick among its outputs, or
    that with a joined key read (see :func:`with_joined_keys`)."""
    return with_joined_keys(
        text,
        lambda: _redact_once(text, max_length=max_length, keep_marks=keep_marks),
        lambda answer: answer,
    )


def _redact_once(text: str, *, max_length: int, keep_marks: bool) -> str:
    # f2c9936 held fewer forms of a value. A mark where one held since stands can keep a pass
    # from masking the text beside it, where the form was left and that text masked: where this
    # output shows more than the same passes give with those forms alone, which show no more than
    # f2c9936 did (see above), the whole text is masked, never that output given, which shows the
    # form (#134). Within a bound taken at a kind's output (see bounded), that one bounds it.
    held = _HELD.get()
    if held is None or _BOUND.get() is not None or not held.adds_to_before(text):
        return _redacted(text, max_length=max_length, keep_marks=keep_marks)
    with _noting(held) as noted:
        shown = _redacted(text, max_length=max_length, keep_marks=keep_marks)
    with holding(held.as_before):
        # One reading, with no joined key read: a joined reading is given only where it shows
        # nothing that this one hides (see with_joined_keys), so what is found against this bound
        # for the joined answer would be found for the first, and the other way only hides more.
        bound = _redacted(text, max_length=max_length, keep_marks=keep_marks)
    if shows_other(shown, bound):
        return REDACTED
    held._noted(noted)
    return shown


def _redacted(text: str, *, max_length: int, keep_marks: bool) -> str:
    """:func:`redact` with the held values' forms of now (#134)."""
    return _outputs(text, max_length=max_length, keep_marks=keep_marks)[0]


def _outputs(text: str, *, max_length: int, keep_marks: bool) -> tuple[str, tuple[str, ...], bool]:
    """What :func:`redact` gives for ``text``, every output the passes gave on the way, and
    whether it gives an older pass set's output where a fix since masks more (#333). The outputs
    are the one given first, then each other that differs, which can hide what it does not."""
    text = _prepared(text, max_length)
    # f2c9936's output for the same text is the bound for every text: where an output shows a
    # word, or a character, more often than that one (see shows_more), that one is given (#212).
    # The fixes since (#134, #284, #285, #288) mask more, but a value read further can take in the
    # start of what a later pass masked whole.
    before, plain = _redact_both(text, keep_marks=keep_marks)
    given, weaker = plain, False
    if plain is not before and plain != before and shows_more(plain, before):
        given, weaker = before, True
    # Text with no held value's mark, here or from a kind's step before, ends here; the passes
    # added for the mark run only where there is one, or was one (see marked) (#212).
    if HELD_MARK not in text and not _MARKED.get():
        return given, _distinct(given, before, plain), weaker
    # The mark lets the passes read a run whole, which masks more, but it can also carry a key or
    # a value past the limit of a pattern that masked it then: where this output shows more than
    # the one above, that one is given, so this one shows no more than f2c9936's either (#212).
    found = _redact_marked(text, keep_marks=keep_marks)
    if shows_more(found, given):
        return given, _distinct(given, before, plain, found), True
    return found, _distinct(found, before, plain), weaker


# The last step (#357, #364): over what the passes above give, which it only ever takes shown text
# out of, for a marker, or widens a marker, so it shows no character that they hide. It reads the
# output, in which a marker has taken the place of what it hid.
_MARK: Final = r"\[REDACTED(?:-(?:IP|EMAIL|HOST))?\]"
_NEXT_PARAMETER: Final = (
    r"&(?!(?:Bearer |Basic |Authorization)|[^\s&=;,\"'#]{1,128}(?:=|%3[Dd])"
    r"|(?:amp|lt|gt|quot|apos|nbsp|#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6});)"
)
# After a secret's name and the marker for its value, what follows an ``&`` that starts no next
# parameter and no HTML reference is more of the value (``password=Tr0ub4dor&3xyz``) (#364).
_AMPERSAND_AFTER: Final = re.compile(r"\[REDACTED\](?=&)|(?=&)")
_SEP_BEFORE: Final = re.compile(r"(?:[=:]|%3[DdAa])\s{0,8}\Z")
_NAME_FULL: Final = re.compile(rf"(?i)[{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES_WIDE})")
_NAME_SET: Final = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
_VALUE_TAIL: Final = re.compile(
    rf"(?i)(?:{_NEXT_PARAMETER}(?:{_MARK}|[^\s&;,\"'#%]|%(?!26|3[Bb]))*)+"
)
_SEP_REACH: Final = 20  # what a separator and its white space take, at most
_NAME_REACH: Final = 140  # more than a name of 64 characters and its suffix can take
# A password is what is between the ``:`` of a login and the marker for the address that followed
# it, which masked the part of it an address's local part may hold (``user:hunter2x![...]``) (#357).
_LOGIN_CHAR: Final = r"[^\s\"'`@:,;&=|<>()\[\]{}]"
# A ``:`` that follows a line number (``main.py:42:``, ``main.py:42:7:``): no password starts there.
_AFTER_LINE: Final = (
    r"(?<!:[0-9])(?<!:[0-9]{2})(?<!:[0-9]{3})(?<!:[0-9]{4})(?<!:[0-9]{5})(?<!:[0-9]{6})"
)
# Where a login's password starts, kept as it is: after the ``:`` (not of a package URL or a line
# number, and not a path or an address and a path), or after the marker for an address that its
# name ended in.
_LOGIN_START_FORMS: Final = (
    rf"(?<!pkg){_AFTER_LINE}:(?![/\\]|[0-9A-Fa-f.]{{1,16}}/)|\[REDACTED-IP\](?![/\\])"
)
_LOGIN_START: Final = rf"({_LOGIN_START_FORMS})"
_BEFORE_ADDRESS: Final = re.compile(
    rf"{_LOGIN_START}(?:{_LOGIN_CHAR}|{_MARK}){{0,256}}\[REDACTED-EMAIL\]"
)
# ``localhost``, or one word with a port of 1 to 5 digits, which no pass reads as an address: the
# password before it is masked with it, and the port stays. Not the name of a hash before a port.
_BEFORE_WORD_HOST: Final = re.compile(
    rf"{_LOGIN_START}(?:{_LOGIN_CHAR}|{_MARK}){{1,256}}{_AT}"
    r"(?:(?i:localhost)(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
    r"|(?!(?i:sha-?\d|md\d|blake))(?=[0-9_-]{0,62}[A-Za-z])[A-Za-z0-9][A-Za-z0-9_-]{0,62}"
    r"(?=:\d{1,5}(?![A-Za-z0-9])))"
)
# One word with no dot and no port (``user:Zq9xK3mV@nas``), a host that a cut ends (``@192``,
# ``@irc``) or nothing after the ``@`` is the form of ordinary text as often as of a login (a
# label and its value, a release, a package and its version, a digest), so the password must look
# like one (#562). On 204 made-up lines of ordinary text any password changed 112 and this shape 4,
# and of 38 logins it hid 26. The 12 it leaves have 7 characters or fewer, one kind of character,
# or a dot. The shape: 8 to 256 characters with no dot (a dot ends a word in a title or a
# version), a letter, and a digit or a mark that no word is written with (a held value's mark
# counts as both). The word is no digest's name or an interface's alias (``eth0@if5``), and no
# digest follows it. A host that another pass made a mark of is not read.
_BARE_LOGIN_CHAR: Final = r"[^\s\"'`@:,;&=|<>()\[\]{}.]"
_BARE_PASSWORD: Final = rf"(?:{_BARE_LOGIN_CHAR}|{_MARK})"
_BEFORE_BARE_HOST: Final = re.compile(
    rf"({_LOGIN_START_FORMS}|%3[Aa](?!%2[Ff]|%5[Cc]))"
    rf"(?={_BARE_PASSWORD}{{8,256}}{_AT})"
    rf"(?={_BARE_PASSWORD}{{0,256}}?(?:[A-Za-z]|{_MARK}))"
    rf"(?={_BARE_PASSWORD}{{0,256}}?(?:[0-9!#$%^*?~\\]|{_MARK}))"
    rf"{_BARE_PASSWORD}{{8,256}}{_AT}"
    r"(?:(?!(?i:sha-?\d|md\d|blake)|if[0-9]++(?![A-Za-z0-9_-]))"
    r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}"
    r"(?![A-Za-z0-9_@-]|:(?:[0-9A-Fa-f]{16}|\[REDACTED\]))"
    r"|\Z)"
)
# A password that ends in a mark an address's local part cannot hold (``user:hunter2x!@host``) has
# no local part for the passes above: they read no address, and show it, and the host. The host is a
# name with a dot that ends in a letter.
_BEFORE_HOST: Final = re.compile(
    rf"{_LOGIN_START}(?:{_LOGIN_CHAR}|{_MARK}){{0,255}}"
    r"[^A-Za-z0-9._%+\-\s\"'`@:,;&=|<>()\[\]{}]"
    rf"{_AT}(?:[A-Za-z0-9-]{{1,63}}\.){{1,8}}(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9-]{{1,63}}"
    r"(?![A-Za-z0-9_@-]|%40|\.[A-Za-z0-9-])"
)
# The same where the host is what the passes made a marker (a held host, or an address): no pass
# reads an address there, so a password with any mark an email's local part cannot hold shows, also
# where a part of it is a marker (a held value in it). A held host may be the end of a name
# (``my-[REDACTED]``), and autobrr takes the ``40`` of a ``%40`` for the start of one.
_BEFORE_MARKED_HOST: Final = re.compile(
    rf"{_LOGIN_START}"
    rf"(?=(?:{_MARK}|[A-Za-z0-9._%+\-]){{0,256}}[^A-Za-z0-9._%+\-\s\"'`@:,;&=|<>()\[\]{{}}])"
    rf"(?:{_LOGIN_CHAR}|{_MARK}){{1,256}}(?:{_AT}|%(?=\[REDACTED-HOST\]))"
    r"(?:[A-Za-z0-9-]{1,62}-)?\[?\[REDACTED(?:-IP|-HOST)?\]\]?"
)
_MARKERS: Final = (REDACTED, REDACTED_URL, REDACTED_EMAIL, REDACTED_IP, REDACTED_HOST)
_LAST_STEP: Final[ContextVar[bool]] = ContextVar("mcparr_last_step", default=True)


# Within :func:`bounded`, where the last step would change an answer given with it off.
_STEP_NOTE: ContextVar[list[bool] | None] = ContextVar("mcparr_step_note", default=None)


@contextmanager
def unstepped() -> Iterator[None]:
    """Within this block the answers are those of the passes alone, with no last step. Every pick
    among outputs (a bound, a fallback) is made here, as it is on main, and the step is applied to
    the answer picked, so it can change no pick (#379)."""
    token = _LAST_STEP.set(False)
    try:
        yield
    finally:
        _LAST_STEP.reset(token)


def last_step(text: str) -> str:
    """``text`` with the last step (see :func:`_last_step`), the final operation on an answer:
    it only takes shown text into a marker, so nothing main hides is shown by it. Within
    :func:`unstepped` it gives ``text``, and notes for :func:`bounded` if it would change it."""
    if _LAST_STEP.get():
        return _last_step(text)
    note = _STEP_NOTE.get()
    if note is not None and not note[0] and _last_step(text) != text:
        note[0] = True
    return text


def last_step_at(answer: str, limit: int, whole: Collection[str] = ()) -> tuple[str, int, bool]:
    """``answer`` with the last step, where the cut to ``limit`` characters falls in it, and
    whether it was cut: the cut falls where ``answer`` itself would be cut (at the start of one
    of ``whole`` that the cut would split). What the step hides takes less room than it did, so a
    cut of the stepped text would show text that the cut of ``answer`` left out: that no pick
    among outputs has seen, or that an earlier cut has split so that no pass knows it. The text
    to show is the first ``at`` characters of the stepped answer: a part of ``answer`` as cut,
    whatever was done to the text before (#379)."""
    cut = len(answer) > limit
    at = _cut(answer, limit, whole) if cut else len(answer)
    if last_step(answer) == answer:
        return answer, at, cut
    stepped, at = _stepped(answer, at)
    if at > limit:  # a marker can be longer than what it hides
        return stepped, _cut(stepped[:at], limit, _MARKERS), True
    return stepped, at, cut


def last_step_within(answer: str, limit: int, whole: Collection[str] = ()) -> tuple[str, bool]:
    """:func:`last_step_at`, as the text to show and whether it was cut (#379)."""
    stepped, at, cut = last_step_at(answer, limit, whole)
    return stepped[:at], cut


def redact_within(text: str, limit: int) -> tuple[str, bool]:
    """:func:`redact`, cut to ``limit`` characters (see :func:`last_step_within`)."""
    return last_step_within(_redact_main(text), limit)


# Where :func:`before_last_step` collects the answers that :func:`with_last_step` gives the step.
_PRE_STEP: ContextVar[list[str] | None] = ContextVar("mcparr_pre_step", default=None)


@contextmanager
def before_last_step() -> Iterator[list[str]]:
    """Within this block, each answer that :func:`with_last_step` puts the last step over (not one
    inside another's unstepped answer) is also added to the list given, as it was before the step:
    for a caller that must tell what a pass hid from what the step added to it (#333)."""
    found: list[str] = []
    token = _PRE_STEP.set(found)
    try:
        yield found
    finally:
        _PRE_STEP.reset(token)


def with_last_step(make: Callable[[], str | None]) -> str | None:
    """``make()`` without the step inside, and the step over its answer: for a function that
    picks among outputs of its own (the shared masker)."""
    with unstepped():
        answer = make()
    if answer is not None and _LAST_STEP.get() and (found := _PRE_STEP.get()) is not None:
        found.append(answer)
    return None if answer is None else last_step(answer)


def _is_secret_name_before(text: str, pos: int) -> bool:
    """Whether a secret's name and its separator end at ``pos``."""
    head = text[max(0, pos - _SEP_REACH) : pos]
    if (sep := _SEP_BEFORE.search(head)) is None:
        return False
    end = pos - len(head) + sep.start()
    start = end
    while start > 0 and text[start - 1].isspace() and end - start < 8:
        start -= 1
    end = start
    while start > 0 and text[start - 1] in _NAME_SET and end - start <= _NAME_REACH:
        start -= 1
    return _NAME_FULL.fullmatch(text, start, end) is not None


def _widened(text: str) -> Iterator[tuple[int, int, str]]:
    """Where a secret's marker, or the place of a value of nothing, that an ``&`` follows, takes
    in what the value goes on with (see ``_NEXT_PARAMETER``)."""
    done = 0
    for hit in _AMPERSAND_AFTER.finditer(text):
        if hit.start() < done or not _is_secret_name_before(text, hit.start()):
            continue
        if (tail := _VALUE_TAIL.match(text, hit.end())) is None:
            continue
        yield hit.start(), tail.end(), REDACTED
        done = tail.end()


def _logins(
    pattern: re.Pattern[str], text: str, marker: str = REDACTED_EMAIL
) -> Iterator[tuple[int, int, str]]:
    # What starts the password stays, and the password is the marker.
    for match in pattern.finditer(text):
        yield match.end(1), match.end(), marker


def _last_step(text: str) -> str:
    """``text`` with the last step: where a secret's value goes on after an ``&`` the marker
    stops at, the marker takes it in; and a password before the marker for an address, or before
    ``localhost`` or one word with a port, is in the marker. A notice of a cut at the end is
    never taken in. Then the four rare forms of ``rare_forms`` (#366)."""
    return _stepped(text, len(text))[0]


def _stepped(text: str, at: int) -> tuple[str, int]:
    """:func:`_last_step`, and where the place ``at`` of ``text`` is in it."""
    body = text.removesuffix(TRUNCATED)
    notice = text[len(body) :]
    if "&" in body:
        body, at = _replaced(body, at, _widened(body))
    if REDACTED_EMAIL in body:
        body, at = _replaced(body, at, _logins(_BEFORE_ADDRESS, body))
    if "@" in body or "%40" in body or "%[REDACTED-HOST]" in body:
        for pattern in (_BEFORE_HOST, _BEFORE_MARKED_HOST, _BEFORE_WORD_HOST):
            body, at = _replaced(body, at, _logins(pattern, body))
        # A word is no address a number may stand for, and what the shape reads is a password: the
        # marker of a credential, which numbering leaves as it is and stores nowhere (#562).
        body, at = _replaced(body, at, _logins(_BEFORE_BARE_HOST, body, REDACTED))
    body, at = rare_forms.apply(body, at)
    return body + notice, at


def stepped(text: str) -> str:
    """``text`` with the last step, within :func:`unstepped` too: for a caller that asks what the
    step would hide, and shows no part of the answer."""
    return _last_step(text)


def _distinct(given: str, *others: str) -> tuple[str, ...]:
    return (given, *dict.fromkeys(other for other in others if other != given))


def redact_strict(text: str) -> str | None:
    """:func:`redact`'s shape passes for text the shared masker marked (see
    :mod:`mcparr.safety.masker`), each value it found already replaced by the held value's mark,
    which they turn into the marker last. None where :func:`redact` would give the output of an
    older set of passes, which can show what a fix since masks (#333): the caller masks the words
    the outputs disagree on instead (see :func:`redact_strict_outputs`). Held values are not
    looked for again, so none is found inside a mark."""
    given, _, weaker = _strict_outputs(text)
    return None if weaker else given


def redact_strict_outputs(text: str) -> tuple[tuple[str, ...], bool]:
    """Every output the shape passes gave for the text :func:`redact_strict` is given: the one
    :func:`redact` gives first, then each other that differs, f2c9936's among them; and whether
    :func:`redact_strict` gives None. A caller can then mask what they disagree on, and show
    nothing that any of them hides (#333)."""
    _, outputs, weaker = _strict_outputs(text)
    return outputs, weaker


def _strict_outputs(text: str) -> tuple[str, tuple[str, ...], bool]:
    token = _HELD.set(None)
    try:
        return _outputs(text, max_length=DEFAULT_MAX_LENGTH, keep_marks=False)
    finally:
        _HELD.reset(token)


def shows_more(text: str, before: str) -> bool:
    """Whether ``text`` shows a word, or a character, more times than ``before`` does. Each of
    MCParr's own markers and each held value's mark is read as whitespace (as ``str.split`` reads
    whitespace, Unicode's included); a marker an app wrote itself is not. A word is a run of
    characters with no whitespace in it, less the characters of ``/:@.,;()[]<>"'=-?`{}`` at its
    ends, and every word left with any character counts, at any length (``$$!!*~`` too). A
    character is any one that is not whitespace, so punctuation that makes no word is counted too.
    Words are compared whole, so ``False`` means every word and every character ``text`` shows is
    shown at least as many times in ``before``."""
    shown = _words(before)
    if any(count > shown[word] for word, count in _words(text).items()):
        return True
    return bool(_characters(text) - _characters(before))


def shows_other(text: str, before: str) -> bool:
    """Whether ``text`` shows a character more times than ``before`` does, or a piece that
    ``before`` does not show: a run of characters between whitespace and markers (read as
    :func:`shows_more` reads them) that is not part of ``before``. Not a word more often: a held
    value's mark where ``before`` showed the value splits a word ``before`` shows whole, which
    shows no more of it (#134)."""
    if text == before:
        return False
    if _characters(text) - _characters(before):
        return True
    # A piece is looked for between the markers of ``before`` too, not inside one: first among
    # its own pieces, at once, and only then in the whole text.
    gaps = _WORD_GAP.sub(" ", before)
    own = set(gaps.split())
    return any(piece not in own and piece not in gaps for piece in _WORD_GAP.sub(" ", text).split())


def _characters(text: str) -> Counter[str]:
    counts = Counter(_WORD_GAP.sub(" ", text))
    for char in [char for char in counts if char.isspace()]:
        del counts[char]
    return counts


def _words(text: str) -> Counter[str]:
    words = (word.strip(_WORD_EDGE) for word in _WORD_GAP.sub(" ", text).split())
    return Counter(word for word in words if word)


def _redact_marked(text: str, *, keep_marks: bool) -> str:
    # The passes for text that holds a held value's mark, or held one (see marked) (#212).
    text = _HEADER_KEYED.sub(rf"\1{REDACTED}", text)
    text = _HEADER_PLAIN_MARKED.sub(rf"\1 {REDACTED}", text)
    text = _URL_USERINFO_MARKED.sub(rf"\1{REDACTED}@", text)
    text = _TRACKER_URL.sub(_tracker_url, text)
    text = _TRACKER_URL_ENCODED.sub(_tracker_url, text)
    text = _JWT_AT_MARK.sub(REDACTED, text)
    text = _SESSION_COOKIE.sub(REDACTED, text)
    text = _escaped_quotes(text)
    text = _SECRET_KEYED_WIDE.sub(_secret, text)
    text = _SECRET_PARAM_WIDE.sub(_secret, text)
    text = _BEARER_MARKED.sub(rf"\1{REDACTED}", text)
    text = _BEARER_AT_MARK.sub(rf"\1{REDACTED}", text)
    text = _EMAIL_MARKED.sub(_email, text)
    text = _email_v6(text)
    text = _USERINFO_HELD_HOST.sub(_userinfo_held_host, text)
    text = _AFTER_EMAIL.sub("", text)
    text = _IPV6.sub(_ipv6, text)
    text = _IPV4.sub(_ipv4, text)
    text = _prefixed_keys(text)
    text = _LONG_HEX.sub(REDACTED, text)
    text = _token_pass_marked(text)
    text = _download_links(text)
    text = _link_logins(text)
    text = _IPV6_AT_MARK.sub(_ipv6_at_mark, text)
    if keep_marks:
        return _close_nested(text, mask=False)
    # Every held value's mark, here or from a kind's own step before (see HELD_MARK), and only now.
    text = text.replace(HELD_MARK, REDACTED)
    text = _AFTER_MARKER_TO_OPEN.sub(_after_marker, text)
    text = _AFTER_NAMED_MARKER.sub(_after_marker, text)
    text = _AFTER_MARKER_TO_OPEN.sub(_after_marker, text)
    return _close_nested(_AFTER_TAKEN_MARKER.sub(_after_taken_marker, text))


def redact_as_before(
    text: str, *, max_length: int = DEFAULT_MAX_LENGTH, keep_marks: bool = False
) -> str:
    """:func:`redact` as it was at f2c9936, held values found in the forms it found them in: for
    a kind that checks its own output against what that version showed (#212, #134). Text a
    held value was already marked in, in a form f2c9936 did not hold, keeps that mark."""
    held = _HELD.get()
    with holding(held.as_before) if held is not None else nullcontext():
        prepared = _prepared(text, max_length)
    return _redact_unmarked(prepared, keep_marks=keep_marks, as_before=True)


def _prepared(text: str, max_length: int) -> str:
    # Held values first, found as written and as a fence would show them (see HeldSecrets.scrub),
    # then the text as a fence would show it, so a character the fence drops hides no secret's
    # shape either (#167). Line breaks stay, so a log record keeps its lines; text bound for a
    # fence comes here as the one line the fence makes of it (kinds.common.text).
    held = _HELD.get()
    if held is not None:
        text = held.scrub(text, HELD_MARK)
    text = strip_invisible(text)
    if len(text) > max_length:
        text = _clear_of_marks(text, max_length) + TRUNCATED
    return text


# A pass: text in, text out.
_Pass = Callable[[str], str]


def _sub(pattern: re.Pattern[str], replace: str | Callable[[re.Match[str]], str]) -> _Pass:
    return lambda text: pattern.sub(replace, text)


def _unchanged(text: str) -> str:
    return text


# redact()'s passes for text with no held value's mark, in order, in pairs: f2c9936's, and the
# same with the fixes since (#134, #284, #285, #288). These the two share.
_SAME: Final[tuple[_Pass, ...]] = (
    _sub(_HEADER_KEYED, rf"\1{REDACTED}"),
    _sub(_HEADER_PLAIN, rf"\1 {REDACTED}"),
    _sub(_URL_USERINFO, rf"\1{REDACTED}@"),
    _sub(_TRACKER_URL, _tracker_url),
    _sub(_TRACKER_URL_ENCODED, _tracker_url),
)
_TAIL: Final[tuple[_Pass, ...]] = (
    _sub(_EMAIL, _email),
    _email_v6,
    _sub(_USERINFO_HELD_HOST, _userinfo_held_host),
    _sub(_IPV6, _ipv6),
    _sub(_IPV4, _ipv4),
    _prefixed_keys,
    _sub(_LONG_HEX, REDACTED),
    _token_pass,
    _download_links,
    _link_logins,
)
# Each pair also with the words without which its two passes give the same text, found in the
# text folded as an IGNORECASE pattern reads it (see _folded): passes only ever take text out and
# put markers in, so no pass writes such a word where the text had none.
_UNMARKED_PASSES: Final[tuple[tuple[_Pass, _Pass, tuple[str, ...]], ...]] = (
    *((shared, shared, ()) for shared in _SAME),
    (_sub(_JWT, REDACTED), _sub(_JWT_AT_MARK, REDACTED), (HELD_MARK,)),
    (_unchanged, _sub(_SESSION_COOKIE, REDACTED), ("qbt_sid_",)),
    (_escaped_quotes, _escaped_quotes, ()),
    (_sub(_SECRET_KEYED, _secret), _sub(_SECRET_KEYED_WIDE, _secret), ("sid_", HELD_MARK)),
    (_sub(_SECRET_PARAM, _secret), _sub(_SECRET_PARAM_WIDE, _secret), ("sid_", HELD_MARK)),
    (_sub(_BEARER, rf"\1{REDACTED}"), _sub(_BEARER_WHOLE, rf"\1{REDACTED}"), ("bearer",)),
    *((shared, shared, ()) for shared in _TAIL),
)


def case_folded(text: str) -> str:
    """``text`` case-folded as :func:`_folded` folds it: a match an IGNORECASE pattern finds is
    in this as its pattern's literal text, folded the same way, is (#333)."""
    return _folded(text)


def _folded(text: str) -> str:
    """``text`` case-folded, with the dotted and dotless ``i`` an IGNORECASE pattern also reads as
    ``i``: a word an IGNORECASE pattern finds in ``text`` is in this as the word is spelled."""
    return text.casefold().replace("i\u0307", "i").replace("\u0131", "i")


def _redact_unmarked(text: str, *, keep_marks: bool, as_before: bool = False) -> str:
    """:func:`redact`'s passes for text with no held value's mark: f2c9936's, with the fixes
    since (#134, #284, #285, #288), or with ``as_before`` exactly as they were then, the bound for
    every text and :func:`redact_as_before`."""
    if not as_before:
        return _redact_both(text, keep_marks=keep_marks)[1]
    for before, _, _ in _UNMARKED_PASSES:
        text = before(text)
    return _unmarked_end(text, keep_marks=keep_marks, as_before=True)


def _redact_both(text: str, *, keep_marks: bool) -> tuple[str, str]:
    """:func:`_redact_unmarked` as before and with the fixes, the two run side by side: while
    their texts are the same, a pass whose two forms give the same text runs once, so text the
    fixes cannot change costs about what one run does."""
    folded = _folded(text)
    before = fixed = text
    for before_pass, fixed_pass, words in _UNMARKED_PASSES:
        if before is fixed and (
            before_pass is fixed_pass or not any(word in folded for word in words)
        ):
            before = fixed = before_pass(before)
            continue
        before, fixed = before_pass(before), fixed_pass(fixed)
        if before == fixed:
            fixed = before
    if before is not fixed:
        return (
            _unmarked_end(before, keep_marks=keep_marks, as_before=True),
            _unmarked_end(fixed, keep_marks=keep_marks, as_before=False),
        )
    # The two passes after a marker differ only where a tracker URL's marker is still open, which
    # the fixed one stops a value before.
    if keep_marks or not any(open_ in before for open_ in _NESTS + _OPEN_VALUE):
        end = _unmarked_end(before, keep_marks=keep_marks, as_before=True)
        return end, end
    return (
        _unmarked_end(before, keep_marks=keep_marks, as_before=True),
        _unmarked_end(fixed, keep_marks=keep_marks, as_before=False),
    )


def _unmarked_end(text: str, *, keep_marks: bool, as_before: bool) -> str:
    if keep_marks:
        return _close_nested(text, mask=False)
    # Every held value's mark, here or from a kind's own step before (see HELD_MARK), and only now.
    text = text.replace(HELD_MARK, REDACTED)
    after_marker = _AFTER_MARKER if as_before else _AFTER_MARKER_TO_OPEN
    return _close_nested(after_marker.sub(_after_marker, text))
