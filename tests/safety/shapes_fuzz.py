"""Seeded texts of addresses, emails, user information, keys, tokens and held values next to each
other, and the oracle that judges two outputs of the redactor for one (#335, step 3 of #333).

The rule: no character that the redactor of 91c1a08 hides may show now. A character counts as
hidden by an output only if it is hidden in every way the output can be laid over the text (see
``test_masker_redactor.lay_over``).

``python tests/safety/shapes_fuzz.py SEED COUNT OUT.json`` writes what ``redact`` gives for
``texts(SEED, COUNT)``, with :data:`HELD` held: run it in a checkout of 91c1a08 for the committed
snapshot, ``data/redact_shapes_fuzz_91c1a08.json``. All values are fake.
"""

from __future__ import annotations

import json
import random
import sys
from collections.abc import Iterator

from mcparr.safety.redact import HeldSecrets, holding, redact

HELD = ["hunter2x", "nas", "192.0.2.1", "2001:db8::1", "jsmith", "irc.example.net", "Tok3nValue9"]

_V4 = ["192.0.2.1", "192.0.2.77", "198.51.100.7", "203.0.113.200", "300.1.1.1"]
_V6 = ["2001:db8::1", "[2001:db8::1]", "2001:db8:1::a", "[2001:db8:1::a]", "2001:db8::192.0.2.1"]
_NOT_V6 = ["12:30:45", "aa:bb:cc:dd:ee:ff", "1:2:3:4:5:6:7:8", "std::vector", "16:9", "::", "1.2.3"]
_HOSTS = ["irc.example.net", "nas.example.com", "nas", "a.b.example", "192.0.2.1.nip.example"]
_LOGINS = ["user", "jsmith", "john.smith@example.com", "ab", "x" * 70, "Release.Name.2160p"]
_PASSWORDS = ["hunter2x", "Tok3nValue9", "p%21ss", "a" * 40, "q" * 100, "Zq7xW9pLmN2vB4"]
_AT = ["@", "%40", "@", "@"]
_AFTER = ["", "", "", ":6697", "/", "/path", ".", ":", ": refused", ",", ")", "]"]
_KEYS = ["password=", "token=", "apikey: ", "Bearer ", "remote=", "server=", "key=", "sid_1="]
_GLUE = ["", " ", " ", ":", "@", "%40", "/", "=", ".", "-", "&", ",", "]", "[", "_"]
_MARKERS = ["[REDACTED]", "[REDACTED-EMAIL]", "[REDACTED-IP]", "[RED", "ACTED]"]


def _address(rng: random.Random) -> str:
    return rng.choice(_V4 + _V6 + _V6 + _NOT_V6 + _HOSTS)


def _piece(rng: random.Random) -> str:
    kind = rng.randrange(12)
    if kind == 0:
        return _address(rng)
    if kind == 1:
        return rng.choice(["john.smith@example.com", "x%40example.org", "ops@irc.example.net"])
    if kind in (2, 3, 4):
        scheme = rng.choice(["", "", "https://", "http://", "ssh://"])
        key = rng.choice(["", "", rng.choice(_KEYS)])
        login = rng.choice(_LOGINS)
        password = rng.choice(_PASSWORDS)
        host = _address(rng)
        return f"{key}{scheme}{login}:{password}{rng.choice(_AT)}{host}{rng.choice(_AFTER)}"
    if kind == 5:
        return rng.choice(_LOGINS) + rng.choice(_AT) + _address(rng) + rng.choice(_AFTER)
    if kind == 6:
        return rng.choice(_KEYS) + rng.choice(_PASSWORDS + HELD + _V4)
    if kind == 7:
        return rng.choice(HELD) * rng.choice([1, 1, 2])
    if kind == 8:
        return "".join(rng.choice("abcdef0123456789") for _ in range(rng.choice([8, 32, 40])))
    if kind == 9:
        return rng.choice(_MARKERS)
    if kind == 10:
        return "a" * rng.choice([30, 64, 65, 80, 200, 257]) + rng.choice(_AT) + _address(rng)
    return rng.choice(["dial", "mail", "to", "from", "connect", "refused", "login"])


def texts(seed: int, count: int) -> Iterator[str]:
    rng = random.Random(seed)  # noqa: S311 - seeded texts, not secrets
    for _ in range(count):
        parts = [_piece(rng) for _ in range(rng.randrange(1, 6))]
        yield "".join(part + rng.choice(_GLUE) for part in parts).rstrip()


def outputs(seed: int, count: int) -> dict[str, str]:
    held = HeldSecrets(HELD)
    with holding(held):
        return {text: redact(text, max_length=10_000) for text in texts(seed, count)}


if __name__ == "__main__":
    seed, count, out = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(outputs(seed, count), handle, ensure_ascii=False)
