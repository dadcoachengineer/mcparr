"""Random texts of one to three logins, glued and apart (#357).

Each login is a name, ``:`` or ``::``, a password, ``@`` or ``%40``, and a host, and after it
what a log puts there. The parts are built from hex runs, words, digits, marks, ``:``, ``::``,
``@``, ``%40``, dots, ports and MCParr's own markers, so a name or a password holds all of them
too. ``texts(seed, count)`` gives the same list on every run. Addresses are documentation ones.
"""

from __future__ import annotations

import random

HEX = "0123456789abcdefABCDEF"
LETTERS = HEX + "ghijklmnopqrstuvwxyzGHIJKLMNOPQRSTUVWXYZ"
MARKS = list("!$#*~^?+-_.%/\\()[]{}<>,;&=|'\"` ")
GLUES = ["", "", "", " ", ",", "@", "%40", ":", "::", "!", "x", "/", ".", "'", "; ", "\n"]
MARKERS = ["[REDACTED]", "[REDACTED-EMAIL]", "[REDACTED-IP]"]
ADDRESSES = [
    "2001:db8::1",
    "2001:db8::",
    "2001:db8:0:1:2:3:4:5",
    "::ffff:192.0.2.1",
    "2001:db8::192.0.2.1",
    "2001:0db8:0000:0000:0000:0000:0000:0001",
    "2001:db8::a:b",
]
ZONES = ["", "", "%br-lan", "%eth0", "%25br-lan"]
NAMES = ["db.example.com", "nas.example.com", "irc.example.net", "a.b.c.example.org", "x.y"]
NAMES += ["1.0.0", "v1.2.3", "example.com", "192.0.2.1.nip.example"]
WORDS = ["localhost", "postgres", "db1", "rabbitmq", "nas", "pg_db", "sha256", "md5", "LOCALHOST"]
PORTS = ["", "", "", ":5432", ":65535", ":8080", ":123456", ":0", ":6697"]
AFTER = ["", "", "", ":", ": refused", ".", ",", "/", "/path?x=1", " failed", "'", '"', ")", "]"]
AFTER += [">", ";", "abc-def", "!", "@", "%40"]
NETWORKS = ["192.0.2", "198.51.100", "203.0.113"]


def _hex(rng: random.Random) -> str:
    return "".join(rng.choice(HEX) for _ in range(rng.randint(1, 5)))


def _part(rng: random.Random, wide: bool = True) -> str:
    kind = rng.random()
    if kind < 0.25:
        return _hex(rng)
    if kind < 0.4:
        return "".join(rng.choice(LETTERS + "0123456789") for _ in range(rng.randint(1, 8)))
    if kind < 0.6 and wide:
        return rng.choice(MARKS)
    if kind < 0.7:
        return rng.choice([":", "::", ":"])
    if kind < 0.8:
        return rng.choice(["@", "%40", "%40", "@"]) if wide else "."
    if kind < 0.85:
        return rng.choice(MARKERS)
    if kind < 0.9:
        return rng.choice([".", "-", "_", "+"])
    return str(rng.randint(0, 99999))


def _name(rng: random.Random) -> str:
    if rng.random() < 0.3:
        return rng.choice(["user", "svc-ab", "abc", "Z9svc", "dead", "fe", "a", "pg", "jsmith"])
    return "".join(_part(rng) for _ in range(rng.randint(1, 4)))


def _password(rng: random.Random) -> str:
    return "".join(_part(rng) for _ in range(rng.randint(1, 8)))


def _v6(rng: random.Random) -> str:
    address = rng.choice(ADDRESSES)
    if rng.random() < 0.3:
        address = "2001:db8:" + "".join(_part(rng, False) for _ in range(rng.randint(1, 4)))
    return address + rng.choice(ZONES)


def _ipv4(rng: random.Random) -> str:
    return f"{rng.choice(NETWORKS)}.{rng.randint(0, 300)}"


def _host(rng: random.Random) -> str:
    kind = rng.random()
    if kind < 0.3:
        return rng.choice(NAMES) + rng.choice(PORTS)
    if kind < 0.4:
        return _ipv4(rng) + rng.choice(PORTS)
    if kind < 0.55:
        return rng.choice(WORDS) + rng.choice(PORTS)
    if kind < 0.7:
        return _v6(rng) + rng.choice(["", "", ":"])
    if kind < 0.85:
        return "[" + _v6(rng) + "]" + rng.choice(PORTS)
    return "".join(_part(rng) for _ in range(rng.randint(1, 5)))


def _login(rng: random.Random) -> str:
    sep = rng.choice([":", ":", "::", ":"])
    at = rng.choice(["@", "@", "%40"])
    return _name(rng) + sep + _password(rng) + at + _host(rng) + rng.choice(AFTER)


def _text(rng: random.Random) -> str:
    out = ""
    if rng.random() < 0.15:
        out += rng.choice(["https://", "ssh://", "key=", "dial tcp ", "mysql://"])
    count = rng.choice([1, 1, 2, 2, 3])
    for index in range(count):
        out += _login(rng)
        if index < count - 1:
            out += rng.choice(GLUES)
    return out


def texts(seed: int, count: int) -> list[str]:
    """``count`` texts for ``seed``, the same on every run."""
    rng = random.Random(seed)  # noqa: S311
    return [_text(rng) for _ in range(count)]
