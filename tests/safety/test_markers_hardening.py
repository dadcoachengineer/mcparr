"""Numbered markers (#333, step 4c), the review's findings: a number never makes a text longer than
its limit, a value from outside never makes the numbering fail, and the rules the first tests
left out (the tag is keyed, a run is a value only if it was declared as one).

Yardsticks: the limit is the ``max_length`` the caller asked for, whatever the number; the text
without numbers is what the same call gives with no numbering at all (the same ``text()`` call,
outside ``numbering``), compared after each numbered marker is put back to its plain form.
"""

from __future__ import annotations

import random
import re

import pytest

from mcparr.kinds.common import text
from mcparr.safety import markers
from mcparr.safety.masker import Category, Declared, Literal
from mcparr.safety.redact import HeldSecrets, holding

INNER = re.compile(r"^<<untrusted:[^>]*>>|<</>>$|…\[truncated\]")


def unnumbered(done: str) -> str:
    """``done`` with each numbered marker put back to the plain marker it had (an address the
    redactor found reads ``[REDACTED-IP]``, an email ``[REDACTED-EMAIL]``)."""
    return markers.MARKER.sub(lambda m: f"[REDACTED-{m.group(1)}]", done)


def table_at(counter: int) -> markers.Table:
    """A table that has given ``counter`` numbers of each kind (a process that has run a while)."""
    table = markers.Table()
    for kind in markers.KINDS:
        table._next[kind] = counter
    return table


@pytest.mark.parametrize("counter", [0, 15, 83, 84, 193, 984, 1500, 99_983, 99_990])
@pytest.mark.parametrize("limit", [20, 30, 60])
def test_no_numbered_text_is_longer_than_its_limit_whatever_the_number(
    counter: int, limit: int
) -> None:
    """A text of ``lead`` letters and an address at the end, at each length that puts the address
    near the cut: with numbers, never longer than the limit, and cut where it is cut without."""
    gave = 0
    for lead in range(0, limit + 6):
        value = "x" * lead + " 192.0.2.7"
        plain = text("svc", "f", value, max_length=limit, declared=Declared())
        with markers.numbering(table_at(counter)) as call:
            shown = text("svc", "f", value, max_length=limit, declared=Declared())
            assert shown is not None
            done = markers.Finisher(call).rewrite(shown)
        assert plain is not None
        assert len(INNER.sub("", done)) <= limit, (lead, done)
        assert unnumbered(done) == plain, (lead, plain, done)
        gave += len(markers.MARKER.findall(done))
    widest = len(f"[REDACTED-IP-{'9' * len(str(counter + markers.CALL_CAP))}]")
    if widest + 2 <= limit:
        assert gave > 0  # numbers are given where there is room: the check is not vacuous


def test_a_number_is_given_while_it_fits_and_never_wider_than_the_room_reserved() -> None:
    """Room is reserved for the widest number the table can give in this call (its counter plus
    the 16 a call may add): a number past that, from another call that ran at the same time,
    keeps the plain marker."""
    table = table_at(98)  # numbers up to 98 + 16 = 114: three digits are reserved
    with markers.numbering(table) as call:
        shown = text("svc", "f", "a 192.0.2.7", max_length=30, declared=Declared())
        # Another call takes numbers until the next one is four digits wide.
        table._next["IP"] = 9_999
        assert shown is not None
        done = markers.Finisher(call).rewrite(shown)
    assert done == "<<untrusted:svc.f>>a [REDACTED-IP]<</>>"


# --- what a service can put in a text must not make the numbering fail ---------------------------


@pytest.mark.parametrize("digits", [4_299, 4_300, 5_000, 100_000])
def test_a_part_of_an_address_with_thousands_of_digits_is_no_address_and_raises_nothing(
    digits: int,
) -> None:
    big = "1" * digits
    assert markers.normalize_ip(f"{big}.1.1.1") is None
    assert markers.normalize_ip(f"1.{big}.1.1") is None
    assert markers.normalize_ip(f"0{big}.1.1.1") is None
    if digits > 5_000:
        return  # text() reads only so much of a text before it masks it
    value = f"seen at 192.0.2.5 and {big}.1.1.1 and 192.0.2.6"
    with markers.numbering(markers.Table()) as call:
        out = text("svc", "f", value, max_length=200_000, declared=Declared())
        assert out is not None
        done = markers.Finisher(call).rewrite(out)
    assert "[REDACTED-IP-1]" in done
    assert "[REDACTED-IP-2]" in done


def test_each_part_of_the_address_reader_stands_without_the_other() -> None:
    """``int`` of a part is guarded by the part's own check, and the key of an address is bounded
    by the length cap: a part of 400 zeros and a 9 would be a key of 400 characters."""
    assert markers._ipv4_key("1" * 5_000 + ".1.1.1") is None
    assert str(markers._ipv4_key("0" * 5_000 + "192.0.2.1")).startswith("lz:")
    assert markers.normalize_ip("0" * 400 + "9.1.1.1") is None
    assert markers.normalize_ip("0" * 100 + "9.1.1.1") == "lz:" + "0" * 100 + "9.1.1.1"


def test_a_lone_surrogate_in_a_value_is_numbered_and_raises_nothing() -> None:
    """``encode()`` of a value from a service: a lone surrogate (a JSON ``\\ud800``) is no error."""
    table = markers.Table()
    assert len(table.tag("USER", "bob\ud800", "[REDACTED]")) == 8
    declared = Declared((Literal("bob\ud800", Category.USER_NAME),))
    with markers.numbering(table) as call:
        out = text("svc", "f", "user bob\ud800 here", max_length=100, declared=declared)
        assert out is not None
        done = markers.Finisher(call).rewrite(out)
    assert "[REDACTED-USER-1]" in done


@pytest.mark.parametrize(
    "raw",
    ["%" * 200_000, "&#" + "9" * 5_000 + ";", "[" * 100_000, "a%" + "ff%" * 50_000, ":" * 100_000],
)
def test_normalizing_a_value_of_any_size_or_shape_raises_nothing(raw: str) -> None:
    for kind in markers.KINDS:
        markers.normalize(kind, raw)
    markers.Table().drop_equal([raw])


# --- rules the first tests left out ----------------------------------------------------------


def test_the_tag_of_a_value_is_keyed_to_the_process() -> None:
    """With a key every process makes for itself, one value has a tag in one process that tells
    nothing about its tag in another: a constant key would give the same tag everywhere, and a
    client that tries a guess at an address could confirm it offline."""
    tags = {markers.Table().tag("IP", "192.0.2.5", "[REDACTED-IP]") for _ in range(8)}
    assert len(tags) == 8
    one = markers.Table()
    assert one.tag("IP", "192.0.2.5", "[REDACTED-IP]") == one.tag(
        "IP", "192.0.2.5", "[REDACTED-IP]"
    )
    assert one.tag("IP", "192.0.2.5", "[REDACTED-IP]") != one.tag(
        "IP", "192.0.2.6", "[REDACTED-IP]"
    )


def test_a_declared_run_is_numbered_only_as_the_value_that_was_declared() -> None:
    """A run the masker marked with its own marker is read back as the text it covers. That text
    is the declared value in a spelling the masker finds; it is numbered as the declared value
    only if the two are one value. Here the declared value is written with a percent sign in it,
    which no host name has, so it is no host name and the run stays plain: it must not take the
    number of the real host name that its decoded spelling is."""
    declared = Declared((Literal("nas%2Eexample", Category.ADDRESS),))
    table = markers.Table()
    with markers.numbering(table) as call:
        out = text("svc", "f", "see nas%2Eexample now", max_length=100, declared=declared)
        assert out is not None
        done = markers.Finisher(call).rewrite(out)
    assert done == "<<untrusted:svc.f>>see [REDACTED] now<</>>"
    assert table.sizes() == {"IP": 0, "EMAIL": 0, "HOST": 0, "USER": 0}


# --- numbers against none, on random texts -------------------------------------------------------

_ANY_MARKER = re.compile(r"\[REDACTED(?:-(?:IP|EMAIL|HOST|USER)(?:-[1-9][0-9]*)?)?\]")
_PIECES = [
    "192.0.2.1", "192.0.2.50", "198.51.100.7:8989", "2001:db8::1", "[2001:db8::2]:80",
    "nas.example",
    "NAS.Example.", "bob@example.com", "carol@example.org", "alice", "ALICE", "fake-secret-0000",
    "http://u:fake-pass-0000@192.0.2.9/x", "Cookie:abc", "x", "xx", "title", " ", " ", "  ", "\n",
    "-", "(", ")", ",", "é", "\u200b", "[REDACTED-IP]", "[REDACTED]", "token=fake-token-0000",
]  # fmt: skip
_DECLARED = Declared(
    (
        Literal("nas.example", Category.ADDRESS),
        Literal("192.0.2.50", Category.ADDRESS),
        Literal("bob@example.com", Category.EMAIL),
        Literal("alice", Category.USER_NAME),
        Literal("fake-secret-0000", Category.CREDENTIAL),
    )
)
# A table that has given 0, 8, 98, 998 and 9,998 numbers: the next ones have 1 to 5 digits.
_COUNTERS = [0, 8, 98, 998, 9_998]


def _same_but_for_numbers(plain: str, done: str) -> bool:
    """``done`` is ``plain`` with numbers: the text between markers is equal, there are as many
    markers, and a marker with a number stands where ``plain`` has a marker of its own kind or a
    ``[REDACTED]`` (a number never turns an address into an email)."""
    between_plain, between_done = _ANY_MARKER.split(plain), _ANY_MARKER.split(done)
    if between_plain != between_done:
        return False
    for was, now in zip(_ANY_MARKER.findall(plain), _ANY_MARKER.findall(done), strict=True):
        kind = re.fullmatch(r"\[REDACTED-(IP|EMAIL|HOST|USER)(?:-[1-9][0-9]*)?\]", now)
        if was == now:
            continue
        if kind is None or was not in ("[REDACTED]", f"[REDACTED-{kind.group(1)}]"):
            return False
    return True


def compare_random(count: int, seed: int) -> tuple[int, int]:
    """``count`` random texts, each masked and cut to a small limit with numbers (one call, a
    table at a random counter) and without. Every text must hold: the text without numbers is the
    text with numbers once each numbered marker is put back (:func:`_same_but_for_numbers`), no text
    is over its limit, no sentinel is left. Returns how many texts and how many numbered markers
    were seen."""
    rng = random.Random(seed)  # noqa: S311 - test data
    held = HeldSecrets(("fake-pass-0000", "fake-token-0000"), user_names=())
    seen = given = 0
    for _ in range(count):
        value = "".join(rng.choices(_PIECES, k=rng.randrange(1, 12)))
        limit = rng.choice([3, 8, 13, 14, 15, 20, 25, 30, 40, 60, 200])
        with holding(held):
            plain = text("svc", "f", value, max_length=limit, declared=_DECLARED)
            with markers.numbering(table_at(rng.choice(_COUNTERS))) as call:
                shown = text("svc", "f", value, max_length=limit, declared=_DECLARED)
                done = markers.Finisher(call).rewrite(shown) if shown is not None else None
        assert (plain is None) == (done is None)
        if plain is None or done is None:
            continue
        seen += 1
        given += len(markers.MARKER.findall(done))
        assert markers.SENTINEL.search(done) is None, (value, done)
        assert len(INNER.sub("", done)) <= limit, (limit, value, done)
        assert _same_but_for_numbers(plain, done), (limit, value, plain, done)
    return seen, given


def test_2000_random_texts_are_the_same_with_and_without_numbers_and_within_their_limit() -> None:
    seen, given = compare_random(2_000, seed=4242)
    assert seen > 1_500
    assert given > 200  # numbers were given: the comparison is not between two texts with none
