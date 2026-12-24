"""Whether a piece of custom nginx configuration holds access rules, and nothing else about it.

Nginx Proxy Manager lets a proxy host (and each of its custom locations) carry its own nginx text
(``advanced_config``), which can hold secrets. :func:`access_rules` reads it only to answer one
question and returns one of three fixed words: :data:`RULES`, :data:`NO_RULES` or :data:`UNKNOWN`.
It never returns, logs or raises with any part of the text.

The reading follows nginx's own tokenizer (``ngx_conf_read_token`` in ``src/core/ngx_conf_file.c``,
nginx 1.27.3, BSD-2-Clause, read 2026-12-24; MCParr copies none of its code):

- White space is a space, tab, CR or LF. A ``#`` starts a comment only where a word could start,
  and runs to the end of the line; inside a word (``a#b``) it is a plain character.
- A word starts with a double or single quote and ends at the matching one; a backslash takes the
  next character whatever it is. After the closing quote only white space, ``;``, ``{`` or ``)``
  may follow. An unquoted word ends at white space, ``;`` or ``{``, but not at the ``{`` of a
  ``${`` variable; a ``}`` ends a block only where a word could start.
- A directive is its words up to ``;``, or up to ``{`` for a block. A directive may span lines.

Names are compared in lower case, though nginx itself is case-sensitive: a rule written ``DENY`` is
reported as a rule. The values ``all`` and ``off`` count only as written in lower case, as nginx
compares them (``src/http/modules/ngx_http_access_module.c`` 317, ``ngx_http_auth_basic_module.c``
118, ``ngx_http_auth_request_module.c`` 375), so ``allow ALL`` is a rule and not a no-op.

Access rules are ``allow``, ``deny``, ``auth_basic``, ``auth_request`` and ``satisfy``, wherever
they stand (also inside a ``location`` or ``limit_except`` block), except the two that switch
nothing on: ``allow all`` and ``auth_basic off`` or ``auth_request off`` (one word each, as
written). What the text can't show is :data:`UNKNOWN`: an ``include`` (another file), a Lua, njs or
Perl directive, a ``return`` of a 4xx status or of a value that is not a number (so ``if`` blocks
that can answer 403), and text that is not valid nginx or is too long. Rules found win over
anything unknown. The cost is linear in the length: each character is read once, and a
quoted word that never ends costs one pass to the end.
"""

from __future__ import annotations

import re
from typing import Final, Literal

RULES: Final = "rules"
NO_RULES: Final = "no_rules"
UNKNOWN: Final = "unknown"
Verdict = Literal["rules", "no_rules", "unknown"]

# The longest text read: a longer one is unknown, so a crafted answer cannot cost more time than
# its size already did.
MAX_CHARS: Final = 4 * 1024 * 1024
# The words of a directive kept: its name, and the two that the checks below look at.
_KEPT: Final = 3

# White space and comments, between words. Possessive, so a long run is one step.
_SKIP: Final = re.compile(r"(?>[ \t\r\n]+|#[^\n]*)*+")
_DOUBLE: Final = re.compile(r'"((?:[^"\\]|\\.)*+)"', re.DOTALL)
_SINGLE: Final = re.compile(r"'((?:[^'\\]|\\.)*+)'", re.DOTALL)
# An unquoted word: an escape takes any next character, ``$`` and the ``{`` of ``${``, or any
# character that does not end a word.
_WORD: Final = re.compile(r"(?:\\.|\$\{*|[^ \t\r\n;{\\$])++", re.DOTALL)
_ESCAPES: Final = re.compile(r"\\(.)", re.DOTALL)
_UNESCAPED: Final = {"t": "\t", "r": "\r", "n": "\n"}

_RULE_NAMES: Final = frozenset({"allow", "deny", "auth_basic", "auth_request", "satisfy"})
_OFF_NAMES: Final = frozenset({"auth_basic", "auth_request"})
_OPAQUE_NAMES: Final = frozenset({"perl", "perl_set", "perl_require", "perl_modules"})
_STATUS: Final = re.compile(r"[0-9]{1,3}")


class _Malformed(ValueError):
    """The text is not nginx syntax. It carries no text."""


def _value(raw: str) -> str:
    """A word as nginx stores it: ``\\t``, ``\\r`` and ``\\n`` are the characters, and a backslash
    before a quote or a backslash is dropped."""

    def one(match: re.Match[str]) -> str:
        char = match.group(1)
        return _UNESCAPED.get(char, char if char in "\"'\\" else match.group())

    return _ESCAPES.sub(one, raw) if "\\" in raw else raw


def _opaque(name: str) -> bool:
    """A directive that runs code the text can't show: Lua (``access_by_lua_block``,
    ``lua_*``), njs (``js_*``) or Perl."""
    return "lua" in name or name.startswith("js_") or name in _OPAQUE_NAMES


def _classify(args: list[str], count: int) -> Verdict | None:
    """What one directive says: rules, unknown, or None for a directive that is neither."""
    name = args[0].lower()
    if name in _RULE_NAMES:
        if name == "allow" and count == 2 and args[1] == "all":
            return None
        if name in _OFF_NAMES and count == 2 and args[1] == "off":
            return None
        return RULES
    if name == "include" or _opaque(name):
        return UNKNOWN
    if name == "return" and count >= 2:
        status = args[1]
        # A 4xx status (also 444) or a value that is not a number, such as a variable.
        if not _STATUS.fullmatch(status) or 400 <= int(status) <= 499:
            return UNKNOWN
    return None


def _scan(text: str) -> Verdict:
    """The verdict for ``text``; raises :class:`_Malformed` where it is not nginx syntax."""
    position, end = 0, len(text)
    args: list[str] = []
    count = 0
    unknown = False
    # Whether a block opened is Lua (or similar) code, whose inside is not nginx syntax.
    depth = 0
    while True:
        position = _SKIP.match(text, position).end()  # type: ignore[union-attr]
        if position >= end:
            break
        char = text[position]
        if char in ";{":
            if count == 0:
                raise _Malformed
            verdict = _classify(args, count)
            if verdict == RULES:
                return RULES
            unknown = unknown or verdict == UNKNOWN
            if char == "{":
                depth += 1
                if verdict == UNKNOWN and _opaque(args[0].lower()):
                    # Code, not configuration: nothing after it is read.
                    return UNKNOWN
            args, count = [], 0
            position += 1
            continue
        if char == "}":
            if count or depth == 0:
                raise _Malformed
            depth -= 1
            position += 1
            continue
        if char in "\"'":
            quoted = (_DOUBLE if char == '"' else _SINGLE).match(text, position)
            if quoted is None:
                raise _Malformed
            word, position = quoted.group(1), quoted.end()
            # Only white space, ``;``, ``{`` or ``)`` may follow a closing quote.
            if position < end and text[position] not in " \t\r\n;{)":
                raise _Malformed
        else:
            found = _WORD.match(text, position)
            if found is None:
                raise _Malformed
            word, position = found.group(), found.end()
        count += 1
        if count <= _KEPT:
            args.append(_value(word))
    if count or depth:
        raise _Malformed
    return UNKNOWN if unknown else NO_RULES


def access_rules(config: object) -> Verdict:
    """Whether ``config`` (a host's or a location's ``advanced_config``) holds access rules:
    :data:`RULES`, :data:`NO_RULES`, or :data:`UNKNOWN` for anything that is not text, is too long,
    is not nginx syntax, or holds what can't be read from the text (see the module's text)."""
    if not isinstance(config, str) or len(config) > MAX_CHARS:
        return UNKNOWN
    try:
        return _scan(config)
    except _Malformed:
        return UNKNOWN


# The text read in one call, all hosts and locations together.
MAX_TOTAL_CHARS: Final = 8 * 1024 * 1024


class Budget:
    """How much configuration text one call reads: a host past it is :data:`UNKNOWN`, so the time
    of a call is bounded by this and not by how many hosts a crafted answer holds."""

    def __init__(self, chars: int | None = None) -> None:
        self._left = MAX_TOTAL_CHARS if chars is None else chars

    def rules(self, config: object) -> Verdict:
        if isinstance(config, str):
            if len(config) > self._left:
                return UNKNOWN
            self._left -= len(config)
        return access_rules(config)
