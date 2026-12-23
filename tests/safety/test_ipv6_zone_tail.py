"""The rest of a key after the zone of an IPv6 address in a login (#380).

The pass for ``login@address`` reads a ``%zone`` of 32 characters at most. A key that ``%40`` or
``%3A`` joins to such an address (``user@2001:db8::15%40`` and 40 hex digits) was read as a zone
up to that limit, and what was left of the key showed. Now a zone that its limit cut takes in the
rest of the word, unless an address, a port, another login or a parameter follows it. What a real
zone (``eth0``, ``br-lan``, ``%25eth0`` in a URL) and a bare address do is as before.

All values are fake; addresses are documentation ones. ``zone_tail_main_a2efbae.json`` holds the
output of a2efbae, which has the last step, for 402 texts: what the function gives now shows no
character that it shows.
"""

from __future__ import annotations

import base64
import json
import random
import re
from pathlib import Path

import pytest

from mcparr.kinds import autobrr
from mcparr.kinds.common import message, text, unfenced
from mcparr.safety.masker import Declared, mask
from mcparr.safety.redact import redact

E = "[REDACTED-EMAIL]"
KEY = "0123456789abcdef0123456789abcdef01234567"
DATA = Path(__file__).parent / "data"
_MARKER = re.compile(r"\[REDACTED(?:-[A-Z]+)?\]")


def _outputs(value: str) -> list[str]:
    return [
        redact(value),
        unfenced(text("s", "f", value)),
        unfenced(message("s", "f", value)),
        mask(value, Declared(())) or "",
        autobrr._errors("error", [value])[0]
        .removeprefix("<<untrusted:autobrr.error>>")
        .removesuffix("<</>>"),
    ]


@pytest.mark.parametrize("joint", ["%40", "%3A", "%3a", "%253A", "%2540"])
@pytest.mark.parametrize("length", [30, 31, 32, 33, 38, 40, 64])
@pytest.mark.parametrize("host", ["2001:db8::15", "2001:db8::1", "[2001:db8::15]"])
def test_the_rest_of_a_key_is_masked_with_the_login(joint: str, length: int, host: str) -> None:
    key = (KEY * 2)[:length]
    value = f"user@{host}{joint}{key}"
    for output in _outputs(value):
        assert output.removeprefix(E) in ("", "%[REDACTED]")


@pytest.mark.parametrize("joint", ["%40", "%3A", "%3a"])
@pytest.mark.parametrize("host", ["2001:db8::15", "[2001:db8::15]"])
@pytest.mark.parametrize("size", [15, 16, 20, 24, 32, 48, 96])
def test_a_base64_key_is_masked_to_its_end(joint: str, host: str, size: int) -> None:
    # Its "/" and "+" ended the zone, and the padding was no part of it.
    rng = random.Random(size)  # noqa: S311 - made-up keys
    for _ in range(40):
        key = base64.b64encode(rng.randbytes(size)).decode()
        for output in _outputs(f"see user@{host}{joint}{key} now"):
            shown = output.removeprefix(f"see {E}").removesuffix(" now")
            assert shown.removeprefix("%[REDACTED]").strip("=") == "", (key, output)


def test_the_text_after_a_base64_key_reads() -> None:
    key = "ab+c/" * 6
    for tail in (", next", "; next", ". next", "&x=1", '" next', " next", ") next"):
        assert redact(f"user@2001:db8::15%40{key}x=={tail}") == f"{E}{tail}"
    # A word that is too short for a key, and an encoded port with a path.
    assert redact("user@2001:db8::15%3A8080/api/x") == f"{E}/api/x"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        (f"user@2001:db8::15%40{KEY[:38]}", E),
        (f"user@2001:db8::15%40{KEY}", E),
        (f"user@2001:db8::15%3A{KEY}", E),
        (f"login admin@2001:db8::15%3A{KEY} refused", f"login {E} refused"),
        (f"admin:p4ss@2001:db8::1%40{KEY}\n", f"admin:{E}\n"),
        (f"see user@2001:db8::15%40{KEY}.", f"see {E}."),
        (f"user@2001:db8::15%40{KEY}, next", f"{E}, next"),
        # A key that ends in a mark that a key may end in.
        (f"user@2001:db8::15%40{'a' * 33}-", E),
        (f"user@2001:db8::15%40{'a' * 33}_ x", f"{E} x"),
        # A key that a bare address or an IPv4 host takes as before.
        (f"2001:db8::15%40{KEY}", "[REDACTED-IP]%[REDACTED]"),
        (f"user@192.0.2.1%40{KEY}", f"{E}%[REDACTED]"),
        # What a zone is: as before.
        ("user@[2001:db8::1%eth0]", E),
        ("user@2001:db8::1%eth0 ok", f"{E} ok"),
        ("user@2001:db8::1%br-lan.", f"{E}."),
        ("user@[2001:db8::1%25eth0]:8080", f"{E}:8080"),
        ("user@2001:db8::1%25eth0/x", f"{E}/x"),
        ("user@2001:db8::15%40abc123 x", f"{E} x"),
        # No zone: the word after the address is not taken in.
        ("user@2001:db8::15-backup", f"{E}-backup"),
        ("user@2001:db8::15_x1 ok", f"{E}_x1 ok"),
        ("user@[2001:db8::15]-abc", f"{E}-abc"),
        ("user@2001:db8::15~tilde", f"{E}~tilde"),
        # A zone of 32 characters or fewer ends at its last letter or digit.
        (f"user@2001:db8::15%{'e' * 31}-", f"{E}-"),
    ],
)
def test_a_zone_that_is_cut_takes_in_the_rest_of_the_word(value: str, now: str) -> None:
    assert redact(value) == now


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # Not a zone: the word after the address is read as it was.
        (f"user@2001:db8::15-{KEY}", f"{E}-[REDACTED]"),
        (
            f"user@2001:db8::15.{KEY}",
            "user@2001:db8::15.[REDACTED]",
        ),
        # A zone that a key fills, and what goes on with the key after it: left as it was.
        (f"user@2001:db8::15%40{KEY}[x]", f"{E}ef01234567[x]"),
        (f"user@2001:db8::15%40{KEY}=1", f"{E}ef01234567=1"),
        (f"user@2001:db8::15%40{KEY}%40x", f"{E}ef01234567%40x"),
        (f"user@2001:db8::15%40{KEY}:8080", f"{E}ef01234567:8080"),
        (
            f"user@2001:db8::15%40{KEY}+svc-sonarr@2001:db8::15%25eth0",
            f"{E}ef01234567+svc-sonarr@[REDACTED-IP]",
        ),
    ],
)
def test_what_is_not_the_rest_of_a_key_is_as_on_a2efbae(value: str, now: str) -> None:
    assert redact(value) == now


def test_no_text_that_a2efbae_hides_shows() -> None:
    rows = json.loads((DATA / "zone_tail_main_a2efbae.json").read_text("utf-8"))
    assert len(rows) >= 400
    changed = 0
    for source, was in rows:
        now = redact(source)
        if now == was or was.endswith("[truncated]"):
            continue
        changed += 1
        rest = iter(_MARKER.sub("", was))
        assert all(char in rest for char in _MARKER.sub("", now)), (source, was, now)
    assert changed >= 100
