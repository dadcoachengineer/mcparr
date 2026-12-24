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
from dataclasses import replace
from typing import Any

import masking_autobrr
import masking_kinds
from autobrr_before import error_as_before

from mcparr.kinds import autobrr as ab
from mcparr.kinds.common import MESSAGE_LENGTH, text, unfenced
from mcparr.safety.masker import Declared
from mcparr.safety.redact import shows_other

# --- autobrr ---------------------------------------------------------------------------------


def ablated(network: dict[str, Any], *, anywhere: bool, digits: bool) -> Declared:
    """The values of one IRC network as the kind declares them, with the rule for a value inside
    a word (``anywhere``) or for digits after a value (``digits``) taken away where asked."""
    found = ab._declared(network).literals
    return Declared(
        tuple(
            replace(
                lit,
                anywhere=lit.anywhere and anywhere,
                digits_after=lit.digits_after and digits,
            )
            for lit in found
        )
    )


def autobrr_proto(
    field: str,
    value: str,
    network: dict[str, Any],
    *,
    then: bool = True,
    anywhere: bool = True,
    digits: bool = True,
) -> str | None:
    """The error as the kind gives it, with the abilities asked for: the same call, and with an
    ability off, what it would show without it."""
    declared = ablated(network, anywhere=anywhere, digits=digits)
    return text(
        ab.KIND,
        field,
        value,
        max_length=MESSAGE_LENGTH,
        declared=declared,
        then=ab._after(declared)(value) if then else None,
    )


def autobrr_today(field: str, value: str, network: dict[str, Any]) -> str | None:
    """What the kind gave before it moved (the 0.4.1 passes, kept in ``autobrr_before``)."""
    values = sorted({lit.value for lit in ab._declared(network).literals})
    return error_as_before(field, value, values)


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
