"""Four rare forms of a credential, for the last step of the redactor (#366).

Each rule here only replaces shown text by a marker (see ``redact._last_step``), over what the
redactor's passes gave, so it shows no character that they hide. The rules are narrow on purpose:
the risk of a rule is the harmless text it hides, so each one asks for the shape of a credential,
not only for a word near it. What each leaves out is stated where it is written.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from typing import Final

__all__ = ["apply", "replaced"]

_MARKER: Final = "[REDACTED]"
_LOGIN_MARKER: Final = "[REDACTED-EMAIL]"
_MARK: Final = r"\[REDACTED(?:-(?:IP|EMAIL|HOST))?\]"

# 1. A password named in a sentence. English only: another language has its own word, its own
# verb and its own word order (Passwort ist, contraseña es, mot de passe est), and a list of them
# would be a guess for each. The word after the verb, or after a colon, is masked when it has the
# shape of a password (see _is_password_shaped); a word that is not one ("required", "wrong",
# "changed", "at least 8 characters") has none and stays.
_PROSE: Final = re.compile(
    r"(?<![A-Za-z0-9_])(?i:password|passphrase|passcode|pwd)[ \t]{1,8}"
    r"(?:(?i:(?:(?:is|was|has[ \t]{1,8}been)[ \t]{1,8})?(?:set|reset|changed|updated)[ \t]{1,8}to"
    r"|is|was|are|will[ \t]{1,8}be)"
    r"(?:[ \t]{0,8}:)?|:)[ \t]{1,8}[\"'`]?"
)
_VALUE_END: Final = ".,;:)]}\"'`"
_DOTTED_PART: Final = re.compile(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*")
_FILE_NAME: Final = re.compile(
    r"[A-Za-z0-9_.-]+\.(?=[A-Za-z0-9]{1,5}\Z)[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*"
)
_RELEASE_PART: Final = re.compile(
    r"(?i)(?:^|[._-])(?:s\d{1,2}e\d{1,3}|(?:480|576|720|1080|2160)p|(?:19|20)\d\d)(?:[._-]|$)"
)
# A letter and a digit in one word (``Tr0ub4dor``), where the words of a value are split at ``-_.``.
# Digits that stand as a word of their own (``Min.8-chars``) are a phrase, not a password.
_MIXED_WORD: Final = re.compile(r"(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]+")
_DRIVE_PATH: Final = re.compile(r"[A-Za-z]:\\")
_EMAIL_SHAPE: Final = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_IDENTIFIER_PATH: Final = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_MARK_RE: Final = re.compile(_MARK)
_MARK_LENGTH: Final = len("[REDACTED-EMAIL]")
_MARK_END: Final = re.compile(rf"{_MARK}\Z")
_PLACEHOLDER: Final = re.compile(r"(?i)\$\{?\w+\}?|<[^>]*>|\*+|x{4,}|\.{3,}")


def _is_password_shaped(value: str) -> bool:
    """8 to 128 printable ASCII characters, at least three of the four kinds (lower case, upper
    case, digit, other), and either a word that holds a letter and a digit, or an other that is
    not the last character. Not a placeholder, a path, a URL, an address, a dotted name, a file
    name or a release name. A marker in the value (a held value that a pass found in it) is one
    other character, but as long as a password has to be, so that the rest of the password is
    masked with it however short the rest is."""
    if _PLACEHOLDER.fullmatch(value):
        return False
    value, marks = _MARK_RE.subn("#", value)
    if (
        len(value) + 7 * marks < 8
        or len(value) > 128
        or not value.isascii()
        or not value.isprintable()
    ):
        return False
    lower = any(c.islower() for c in value)
    upper = any(c.isupper() for c in value)
    digit = any(c.isdigit() for c in value)
    other = any(not c.isalnum() for c in value)
    inner = any(not c.isalnum() and c not in "-_." for c in value[:-1])
    if lower + upper + digit + other < 3 or not (_MIXED_WORD.search(value) or inner):
        return False
    if (
        _DRIVE_PATH.match(value)
        or value[0] in "/~.\\"
        or "://" in value
        or "(" in value
        or ")" in value
    ):
        return False
    if _EMAIL_SHAPE.fullmatch(value) or _IDENTIFIER_PATH.fullmatch(value):
        return False
    if _DOTTED_PART.fullmatch(value) and value.count(".") >= 2:
        return False
    return not (_FILE_NAME.fullmatch(value) or _RELEASE_PART.search(value))


def _ends_marker(text: str, start: int, stop: int) -> bool:
    """Whether the ``]`` at ``stop - 1`` closes a marker that begins after ``start``."""
    first = max(start, stop - _MARK_LENGTH)
    return text[stop - 1] == "]" and _MARK_END.search(text, first, stop) is not None


def _prose_passwords(text: str) -> Iterator[tuple[int, int, str]]:
    for hit in _PROSE.finditer(text):
        end = start = hit.end()
        limit = min(len(text), start + 130)
        while end < limit and not text[end].isspace():
            end += 1
        if end - start > 129:
            continue
        stop = end
        while stop > start and text[stop - 1] in _VALUE_END and not _ends_marker(text, start, stop):
            stop -= 1
        if _is_password_shaped(text[start:stop]):
            yield start, stop, _MARKER


# 2. An AWS access key ID: one of the prefixes of IAM's unique IDs (AWS documentation, "Understand
# unique ID prefixes": ABIA, ACCA, AGPA, AIDA, AIPA, AKIA, ANPA, ANVA, APKA, AROA, ASCA, ASIA) and
# 16 capitals or digits, as a word of its own. The two prefixes of the preview release (AWPA, AWPO)
# are left out.
_AWS_KEY_ID: Final = re.compile(
    r"(?<![A-Za-z0-9])(?:A(?:BIA|CCA|GPA|IDA|IPA|KIA|NPA|NVA|PKA|ROA|SCA|SIA))[A-Z0-9]{16}(?![A-Za-z0-9])"
)

# 3. A login whose "@" is written twice encoded (``%2540``): what the passes mask for ``%40``, its
# password and its host, here as a marker. Same start and same password characters as the last
# step's rule for ``%40`` (redact._BEFORE_HOST).
_AFTER_LINE: Final = (
    r"(?<!:[0-9])(?<!:[0-9]{2})(?<!:[0-9]{3})(?<!:[0-9]{4})(?<!:[0-9]{5})(?<!:[0-9]{6})"
)
_LOGIN_START: Final = rf"((?<!pkg){_AFTER_LINE}:(?![/\\]|[0-9A-Fa-f.]{{1,16}}/))"
_LOGIN_CHAR: Final = r"[^\s\"'`@:,;&=|<>()\[\]{}]"
_DOUBLE_HOST: Final = (
    r"(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}"
    r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
    r"|(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?:(?:\.\d{1,3}){3})?(?![0-9A-Za-z:])"
    r"|\[?\[REDACTED(?:-IP)?\]\]?"
    r"|(?:[A-Za-z0-9-]{1,63}\.){1,8}(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9-]{1,63}"
    r"(?![A-Za-z0-9_@-]|%40|%2540|\.[A-Za-z0-9-])"
    r"|(?i:localhost)(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
    r"|(?=[0-9_-]{0,62}[A-Za-z])[A-Za-z0-9][A-Za-z0-9_-]{0,62}(?=:\d{1,5}(?![A-Za-z0-9])))"
)
# An ``&`` is a part of the password here: a next parameter has a ``=``, at which this ends.
_PASSWORD: Final = rf"(?:{_LOGIN_CHAR}|{_MARK}|&(?:amp;|#38;)?){{1,256}}"
# Where autobrr's passes took ``2540example.com`` for a host, the text is ``%[REDACTED-HOST]``, and
# where the pass for an address took ``2540::1`` for one, it is ``%[REDACTED-IP]``: read as the
# same login only where the password holds a letter and a digit (``ab:90%`` is a percentage, as
# redact._BEFORE_MARKED_HOST also leaves it).
_MARKED_HOST: Final = (
    rf"(?=[^\s%]{{0,256}}[A-Za-z])(?=[^\s%]{{0,256}}[0-9]){_PASSWORD}%\[REDACTED-(?:HOST|IP)\]"
)
_DOUBLE_ENCODED_LOGIN: Final = re.compile(
    rf"{_LOGIN_START}(?:{_PASSWORD}%2540{_DOUBLE_HOST}|{_MARKED_HOST})"
)

# 4. qBittorrent's session cookie, named for its port (``QBT_SID_8080``), with an ``&`` in what is
# glued to it (``QBT_SID_8080=x&user=y``): the passes mask it with no ``&`` after it, or by a name
# of a held value. All that is glued to it goes, to a space, a comma or a semicolon: an ``&`` can
# be written in many ways (``&amp;``, ``%26``), and nothing says where the cookie ends.
_SESSION_COOKIE: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])qbt_sid_[0-9]{1,5}[ \t]{0,8}(?:[=:]|%3D)[ \t]{0,8}((?!&|%26)[^\s,;]*)"
)
_AMPERSAND: Final = re.compile(r"(?i)&|%26")
_REFERENCE: Final = re.compile(
    r"&(?:[A-Za-z][A-Za-z0-9]{1,31}|#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6})\Z"
)
_GLUED: Final = re.compile(r"[^\s,;]*")
_COOKIE_END: Final = "\"'`)]}>.:"


def replaced(text: str, at: int, edits: Iterable[tuple[int, int, str]]) -> tuple[str, int]:
    """``text`` with each edit (a run of it and what stands for it, in order), and where the place
    ``at`` is then: after the new text, where it was inside a run."""
    parts: list[str] = []
    done, moved = 0, at
    for start, end, new in edits:
        parts += [text[done:start], new]
        done = end
        if start < at:
            moved += len(new) - (min(end, at) - start)
    return "".join(parts) + text[done:] if parts else text, moved


def _logins(text: str) -> Iterator[tuple[int, int, str]]:
    # What starts the password stays, and the password is the marker.
    for match in _DOUBLE_ENCODED_LOGIN.finditer(text):
        yield match.end(1), match.end(), _LOGIN_MARKER


def _cookies(text: str) -> Iterator[tuple[int, int, str]]:
    done = 0
    for match in _SESSION_COOKIE.finditer(text):
        if match.start() < done:
            continue
        # An HTML reference ends in a semicolon (``&amp;user=x``), which is not the text's own.
        end = match.end()
        while text[end : end + 1] == ";" and _REFERENCE.search(
            text, max(match.start(1), end - 40), end
        ):
            glued = _GLUED.match(text, end + 1)
            end = glued.end() if glued else end + 1
        if not _AMPERSAND.search(text, match.start(1), end):
            continue
        while text[end - 1] in _COOKIE_END and not _ends_marker(text, match.start(1), end):
            end -= 1
        yield match.start(), end, _MARKER
        done = end


def _whole(pattern: re.Pattern[str], text: str) -> Iterator[tuple[int, int, str]]:
    for match in pattern.finditer(text):
        yield match.start(), match.end(), _MARKER


def apply(body: str, at: int | None = None) -> tuple[str, int]:
    """``body`` with the four rules, and where the place ``at`` of ``body`` is in the result (the
    end of it where there is none), as the last step moves it (see ``redact.last_step_within``)."""
    at = len(body) if at is None else at
    if any(sign in body for sign in ("%2540", "%[REDACTED-HOST]", "%[REDACTED-IP]")):
        body, at = replaced(body, at, _logins(body))
    if _AMPERSAND.search(body):
        body, at = replaced(body, at, _cookies(body))
    body, at = replaced(body, at, _whole(_AWS_KEY_ID, body))
    return replaced(body, at, _prose_passwords(body))
