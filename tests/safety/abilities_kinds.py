"""Prototypes of the calls Docker and autobrr will make to the shared masker, to hold against what
their code gives today (#333, steps 6 and 7).

A prototype is a test helper: it calls :func:`mcparr.kinds.common.text` with the abilities a move
needs (``then``, ``anywhere``, ``digits_after``, ``edge``) and none of the kind's own masking. It
changes no kind. ``autobrr_today`` and ``docker_today`` are what the kinds' code returns now.

Texts are made from a seed and are the same on every run. All values are fake; addresses and
domains are documentation ones.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any

import masking_autobrr
import masking_kinds

from mcparr.kinds import autobrr as ab
from mcparr.kinds.common import MESSAGE_LENGTH, text, unfenced
from mcparr.safety.masker import Category, Declared, Literal
from mcparr.safety.redact import HELD_MARK, REDACTED, REDACTED_HOST, shows_other

# --- autobrr ---------------------------------------------------------------------------------

NICK_FIELDS = ("nick", "current_nick", "preferred_nick")
ADDRESS_FIELDS = ("server", "bouncer_addr")


def _flags(value: str, *, anywhere: bool, digits: bool) -> dict[str, bool]:
    """What autobrr's own rule gives a network value: found anywhere from 4 characters; under 4,
    as a word, and with digits after it (but not for a value of digits alone)."""
    return {
        "anywhere": anywhere and 4 <= len(value) < 8,
        "digits_after": digits and len(value) < 4,
    }


def network_literals(
    network: dict[str, Any], *, anywhere: bool = True, digits: bool = True
) -> tuple[Literal, ...]:
    """The values of one IRC network, as the autobrr kind will declare them: a category for each
    field and, from the abilities, how each is found."""
    found: list[Literal] = []

    def add(value: object, category: Category) -> None:
        if isinstance(value, str) and value.strip():
            flags = _flags(value, anywhere=anywhere, digits=digits)
            found.append(Literal(value, category, **flags))

    for field in NICK_FIELDS:
        add(network.get(field), Category.IRC_NICK)
    for field in ADDRESS_FIELDS:
        add(network.get(field), Category.ADDRESS)
    add(network.get("pass"), Category.CREDENTIAL)
    invite = network.get("invite_command")
    if isinstance(invite, str):
        for word in ab._INVITE_SPLIT.split(invite):
            if word.casefold() not in ab._IRC_VERBS:
                add(word, Category.CREDENTIAL)
    auth, proxy = network.get("auth"), network.get("proxy")
    if isinstance(auth, dict):
        add(auth.get("account"), Category.IRC_NICK)
        add(auth.get("password"), Category.CREDENTIAL)
    if isinstance(proxy, dict):
        add(proxy.get("addr"), Category.ADDRESS)
        add(proxy.get("user"), Category.USER_NAME)
        add(proxy.get("pass"), Category.CREDENTIAL)
        add(proxy.get("name"), Category.ADDRESS)
    return tuple(found)


def host_pass(value: str) -> str:
    """The kind's own pass: what looks like a host name, and the local part of an address at a
    value already hidden, are replaced by markers. It runs on the masker's answer, in which a
    marker stands where autobrr's own passes read a mark: a host name is read through one, as it
    always was (``edge.[REDACTED].example`` is one host name)."""
    marked = value.replace(REDACTED, HELD_MARK)
    marked = ab._LOCAL_PART.sub(ab._LOCAL_PART_MASK, marked)
    marked = ab._LOCAL_PART_ENCODED.sub(ab._LOCAL_PART_ENCODED_MASK, marked)
    marked = marked.replace(REDACTED, HELD_MARK)
    host = ab._HOST_MARKED if HELD_MARK in marked else ab._HOST
    return host.sub(REDACTED_HOST, marked).replace(HELD_MARK, REDACTED)


def autobrr_proto(
    field: str,
    value: str,
    network: dict[str, Any],
    *,
    then: bool = True,
    anywhere: bool = True,
    digits: bool = True,
) -> str | None:
    """The error as the shared masker gives it, with the abilities asked for."""
    declared = Declared(network_literals(network, anywhere=anywhere, digits=digits))
    return text(
        ab.KIND,
        field,
        value,
        max_length=MESSAGE_LENGTH,
        declared=declared,
        then=host_pass if then else None,
    )


def autobrr_today(field: str, value: str, network: dict[str, Any]) -> str | None:
    errors = ab._errors(field, [value], ab._secrets(network))
    return errors[0] if errors else None


# --- what shows more -------------------------------------------------------------------------


def shows_more_than(proto: str | None, today: str | None) -> bool:
    """Whether the prototype shows a character or a piece that today's code hides."""
    return shows_other(unfenced(proto), unfenced(today))


# --- texts -----------------------------------------------------------------------------------

_LABELS = ("irc", "ircd", "relay", "edge", "bnc2", "mail", "jdoe", "ddns", "tracker", "show")
_TLDS = ("example", "org", "net", "com", "test")
_NEIGHBOURS = ("", "", "", " ", "_", "-", ".", ":", "/", "\u00e9", "\u0661", "\u200b", "x", "7")
_WORDS = (
    "failed",
    "refused",
    "dial",
    "tcp",
    "lookup",
    "no such host",
    "Nickname",
    "ERROR :",
    "for",
)
_RELEASES = ("Show.Name", "Show.Name.S01E02.720p.WEB-DL-GRP", "A.B", "v1.2.3", "e.g.")


def _host(rng: random.Random) -> str:
    labels = [rng.choice(_LABELS) for _ in range(rng.randrange(1, 4))]
    return ".".join([*labels, rng.choice(_TLDS)])


def _case(rng: random.Random, value: str) -> str:
    return rng.choice((value, value.upper(), value.lower(), value.title()))


def _network_piece(rng: random.Random, network: dict[str, Any]) -> str:
    values = [
        v
        for v in (
            network.get("server"),
            network.get("nick"),
            (network.get("auth") or {}).get("account"),
            (network.get("auth") or {}).get("password"),
            network.get("pass"),
            network.get("bouncer_addr"),
        )
        if isinstance(v, str) and v
    ]
    value = _case(rng, rng.choice(values))
    digits = rng.choice(("", "", "1", "12", "007", "_", "_0", "x", "12x", "\u0661", "-2"))
    return rng.choice(_NEIGHBOURS) + value + digits + rng.choice(_NEIGHBOURS)


def autobrr_texts(seed: int, count: int) -> Iterator[tuple[int, str]]:
    """``(network index, text)``: errors of every shape the rules above care for, made of the
    network's own values with digits and other characters beside them, host names, release names,
    the held keys in the forms an app writes them, and addresses."""
    rng = random.Random(seed)  # noqa: S311
    networks = masking_autobrr.NETWORKS
    keys = masking_kinds.KEYS
    for _ in range(count):
        index = rng.randrange(len(networks))
        pieces: list[str] = []
        for _ in range(rng.randrange(2, 8)):
            kind = rng.random()
            if kind < 0.35:
                pieces.append(_network_piece(rng, networks[index]))
            elif kind < 0.5:
                pieces.append(_host(rng))
            elif kind < 0.55:
                pieces.append(rng.choice(_RELEASES))
            elif kind < 0.65:
                pieces.append(_key_form(rng, rng.choice(keys)))
            elif kind < 0.7:
                pieces.append(rng.choice(("192.0.2.10", "198.51.100.9:1080", "2001:db8::7")))
            elif kind < 0.75:
                pieces.append(f"{rng.choice(('ops', 'bob', 'jdoe'))}@{_host(rng)}")
            elif kind < 0.8:
                pieces.append(rng.choice(("[REDACTED]", "[REDACTED-HOST]", "[REDACTED-IP]")))
            else:
                pieces.append(rng.choice(_WORDS))
        yield index, " ".join(pieces)


def _key_form(rng: random.Random, key: str) -> str:
    forms = (
        key,
        key.upper(),
        key.replace("-", "%2D"),
        key.replace("-", "&#45;"),
        key.replace("-", "\\u002d"),
        key[:6] + "\u200b" + key[6:],
        key.replace("-", "&#x2d;"),
    )
    return rng.choice(forms)
