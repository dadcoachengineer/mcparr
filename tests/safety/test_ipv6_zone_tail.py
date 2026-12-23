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
import time
from pathlib import Path

import pytest

from mcparr.kinds import autobrr
from mcparr.kinds.common import message, text, unfenced
from mcparr.safety import redact as redactor
from mcparr.safety.masker import Declared, mask
from mcparr.safety.redact import HeldSecrets, holding, redact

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
            assert shown.removeprefix("%[REDACTED]").strip("=") in ("", " now"), (key, output)


def test_the_text_after_a_base64_key_reads() -> None:
    key = "ab+c/" * 6
    for tail in (", next", "; next", ". next", "&x=1", '" next', ") next"):
        assert redact(f"(user@2001:db8::15%40{key}x{tail}") == f"({E}{tail}"
    # The word after the padding is hidden, as main hides it.
    assert redact(f"user@2001:db8::15%40{key}x== next word") == f"{E} word"


def test_a_text_that_the_masker_hides_whole_shows_nothing_with_a_key_in_it() -> None:
    value = "hunter2x00+a0_bb~user@2540::1%40dP1X2ChrbFRe==::1@Tr0ub4dor&3xyz:8080"
    with holding(HeldSecrets(("hunter2x",))):
        assert mask(value, Declared(())) == "[REDACTED]"
    value = (
        "user@::1%3aGxIA1kY3WmU=QBT_SID_8080=user@2001:db8::192.0.2.1%253A36f68jzI/0Mbirfs2dWnBNc="
    )
    assert mask(value, Declared(())) == E


@pytest.mark.parametrize(
    "value",
    [
        f'admin:pw@2001:db8::1%2540{KEY[:33]}&pwd updated to Pa55w0rd; QBT_SID_8080="abc"&x',
        f'user@2001:db8::1%40{KEY}&password is Pa55w0rd1! then QBT_SID_8080="abc"&x',
    ],
)
def test_the_name_of_a_password_after_a_key_is_not_hidden_with_the_key(value: str) -> None:
    # The two readings disagree on the end of the key, and "&pwd" is glued to it. The masker that
    # hid what they disagree on hid that name, by which the last step finds the password.
    for output in _outputs(value):
        assert "Pa55w0rd" not in output
    with holding(HeldSecrets(("fake-apikey-0000-AbC123",))):
        assert "Pa55w0rd" not in (mask(f"fake-apikey-0000-AbC123 {value}", Declared(())) or "")


@pytest.mark.parametrize(
    ("value", "readings"),
    [
        ("GET /api?url=http%3A%2F%2Fnas.example.com%2Fdata%2Fmedia%2Ffilms HTTP/1.1", 1),
        ("user@example.com%40abcdefghijklmnopqrstuvwxyz", 1),
        (f"user@2001:db8::15%40{KEY}", 2),
        (f"user@[2001:db8::15]%3A{KEY}", 2),
    ],
)
def test_only_a_word_after_an_address_costs_a_second_reading(value: str, readings: int) -> None:
    made: list[str] = []

    def make() -> str:
        made.append("")
        return ""

    redactor.with_joined_keys(value, make, lambda answer: answer)
    assert len(made) == readings


@pytest.mark.parametrize(
    "hidden", ["\u200b", "\u00ad", "\u2060", "\ufeff", "\u202e", "\x00", "\x07"]
)
@pytest.mark.parametrize("joint", ["%40", "%3A"])
def test_an_invisible_character_before_the_key_changes_nothing(hidden: str, joint: str) -> None:
    for place in (f"{hidden}{joint}", f"%{hidden}{joint[1:]}", f"{joint}{hidden}"):
        value = f"admin@2001:db8::1{place}{KEY}&x=1"
        assert redact(value) == f"{E}&x=1"
        assert unfenced(text("s", "f", value)).removesuffix("&x=1").removesuffix("&amp;x=1") == E


def test_a_reading_within_a_reading_makes_no_third() -> None:
    value = f"user@2001:db8::15%40{KEY}"
    made: list[str] = []

    def make() -> str:
        made.append("")
        return ""

    def shown(answer: str) -> str:
        return answer

    redactor.with_joined_keys(value, lambda: redactor.with_joined_keys(value, make, shown), shown)
    assert len(made) == 3  # two in the first reading, one in the second


def test_an_answer_that_the_masker_cannot_give_is_never_replaced_or_taken() -> None:
    # None: the caller hides the whole text. The masker gives it for this one, as on main.
    value = (
        "user@2001:db8::15%2540JEj78Q1anTGM4BwIAWXhvzEKyQMxBlmR6IWKQBT_SID_8080="
        "Tr0ub4dor&3xyzpassword=[REDACTED]"
    )
    assert mask(value, Declared(())) is None
    answers: list[str | None] = [None, "shown"]
    assert redactor.with_joined_keys(value, lambda: answers.pop(0), lambda made: made) is None
    answers = ["shown", None]
    assert redactor.with_joined_keys(value, lambda: answers.pop(0), lambda made: made) == "shown"


def test_the_two_readings_are_compared_before_the_last_step_too() -> None:
    value = (
        "eth0[REDACTED]u%40%2540user@example.com:089f8b17d4e764aauser@[2001:db8::1%eth0]%256VXlYHIfCSQ"
        "-t0uFcV_Efio4LkXqcX83egKOvqwAkBNTpW5NIx8OY8mJaYCOp6VPBPl1MqCONuQwryQ=AKIAIOSFODNN7EXAMPLE"
    )
    assert redact(value) == f"eth0[REDACTED]{E}:{E}%[REDACTED]=[REDACTED]"


def test_the_wider_reading_is_given_only_where_it_shows_nothing_more() -> None:
    # Main read "==)CQYJcX89wGI=" as a name with a value, and hid it.
    key = "rAEe76zahdasAKb6XkqODyU=="
    value = f"user@[2001:db8::1%eth0]%40{key})CQYJcX89wGI="
    assert "CQYJcX89wGI" not in redact(value)
    first = redactor._redact_once(value, max_length=1000, keep_marks=False)
    assert redactor._redact_main(value) == first
    # The last step hides "&url" as the value of "token", which this reading takes in.
    value = "alice.b@1:2:3:4:5:6:7:8%254141BF99E57E4F463EEDABF0B2F39Ftoken:&url x"
    assert "url" not in redact(value)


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
        # What is glued to the key goes with it.
        (f"user@2001:db8::15%40{KEY}[x]", f"{E}[x]"),
        (f"user@2001:db8::15%40{KEY}=1 x", f"{E} x"),
        (f"user@2001:db8::15%40{KEY}%40x", E),
        (f"user@2001:db8::15%40{KEY}:8080/x y", f"{E} y"),
        (f"user@2001:db8::15%40{KEY}+svc-sonarr@2001:db8::15%25eth0", E),
        # A joint that is encoded twice, with a key that has padding.
        ("(user@::1%253A_1E9OOdE6yTO8PxYDqU=)", f"({E})"),
        # A word that is too long for a zone, with no "%40" before it.
        (f"user@2001:db8::15%{KEY}", E),
        (f"user@2001:db8::15%{'e' * 32}-", E),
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
        # A real zone and a path, however long.
        (
            "user@2001:db8::1%25eth0/media/films/Some.Movie.2024/x",
            f"{E}/media/films/Some.Movie.2024/x",
        ),
        ("user@2001:db8::15%3A8080/api/x", f"{E}/api/x"),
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


@pytest.mark.timing
@pytest.mark.parametrize(
    "part",
    [
        # A login that ends an address is left as it is: what follows it may be read once only.
        "::1%40",
        "::1@::1%40:",
        "u@::1%40",
        "%40",
        f"u@::1%{'e' * 33}",
        f"u@::1%40{'a' * 30}== ",
        "u@::1%40" + ":" * 30,
    ],
)
def test_the_time_is_linear_in_the_length(part: str) -> None:
    def best(line: str) -> float:
        times = []
        for _ in range(3):
            start = time.perf_counter()
            redact(line, max_length=len(line) + 1)
            times.append(time.perf_counter() - start)
        return min(times)

    small, large = best(part * (5_000 // len(part))), best(part * (40_000 // len(part)))
    # Eight times the text: linear is about 8, and a square would be 64.
    assert large < 24 * max(small, 0.002), (small, large)
