"""Numbered markers (#333, step 4c): what is the same value, what is not, what a stranger can write,
the cap of 16, the table, and the cut to length. The call, the threads and the service are in
``tests/test_service_markers.py``.

Yardsticks, in the words of the requirement: spellings of one value share a number and different
values never do (the rows below are written by hand, from RFC 4291 and RFC 5952 for addresses and
from the redactor's own reading of a host and an email); a number is never used again for another
value; text from outside that is written like a marker never reads as one; no sentinel ends in a
result.
"""

from __future__ import annotations

import random
import re
import sys
import threading
from collections.abc import Sequence
from contextlib import nullcontext

import pytest

from mcparr.kinds.common import text
from mcparr.safety import markers
from mcparr.safety.fence import fence, strip_invisible
from mcparr.safety.masker import MARKERS, Category, Declared, Literal, mask
from mcparr.safety.redact import HeldSecrets, holding

ANY = re.compile(
    r"\[REDACTED(?:-(?:IP|EMAIL|HOST|USER|TRACKER|NAME)-[1-9][0-9]*|-IP|-EMAIL|-URL)?\]"
)


def run(
    texts: Sequence[str],
    *,
    declared: Declared | None = None,
    held: HeldSecrets | None = None,
    table: markers.Table | None = None,
    cap: int = markers.CALL_CAP,
) -> list[str]:
    """``texts`` masked as a call masks them, then numbered at the end of the call."""
    table = table if table is not None else markers.Table()
    declared = declared if declared is not None else Declared()
    with markers.numbering(table) as call, holding(held) if held else nullcontext():
        masked = []
        for value in texts:
            out = mask(value, declared)
            masked.append(
                "[REDACTED]" if out is None else markers.mark_runs(value, out, declared, "svc")
            )
        finish = markers.Finisher(call, cap=cap)
        return [finish.rewrite(m) for m in masked]


def numbers(outs: Sequence[str]) -> list[tuple[str, int] | None]:
    """The marker each output holds, as (kind, number), None where it holds no numbered one."""
    found = [markers.MARKER.search(o) for o in outs]
    return [(m.group(1), int(m.group(2))) if m else None for m in found]


# --- the pattern ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "marker", ["[REDACTED-IP-1]", "[REDACTED-HOST-16]", "[REDACTED-USER-123456]"]
)
def test_a_marker_is_one_pattern(marker: str) -> None:
    assert markers.MARKER.fullmatch(marker)


@pytest.mark.parametrize(
    "text_",
    [
        "[REDACTED-IP-0]",
        "[REDACTED-IP-01]",
        "[redacted-ip-1]",
        "[REDACTED-IP-\uff11]",
        "[REDACTED-IP]",
        "[REDACTED-URL-1]",
        "[REDACTED-IP- 1]",
        "REDACTED-IP-1",
        "[REDACTED-IPS-1]",
    ],
)
def test_what_is_not_a_marker(text_: str) -> None:
    assert markers.MARKER.fullmatch(text_) is None


# --- spellings: the same value shares a number ---------------------------------------------------


@pytest.mark.parametrize(
    "spellings",
    [
        # IPv4: zeros before a part that reads the same in decimal and octal; a port; a login.
        ["192.0.2.1", "192.000.002.001", "192.0.2.1:8989", "up 192.0.2.1 down", "x:192.0.2.1/y"],
        # IPv6: case, zeros, compression, brackets, a port after the brackets.
        ["2001:db8::1", "2001:DB8:0:0:0:0:0:1", "[2001:db8::1]:443", "2001:0db8::0001"],
        # An IPv4-mapped IPv6 address is its IPv4 address.
        ["192.0.2.1", "::ffff:192.0.2.1"],
        # The address in a URL's login part is the address, and its user:password is not it.
        ["192.0.2.1", "http://user:fake-pass-0000@192.0.2.1:8989/path"],
        # A zone, URL-encoded or not, is one zone.
        ["2001:db8::1%eth0", "2001:db8::1%25eth0"],
        # Emails: case, and the encoded @.
        ["Bob@Example.com", "bob@example.com", "bob%40example.com", "BOB@EXAMPLE.COM"],
    ],
)
def test_spellings_of_one_value_share_a_number(spellings: list[str]) -> None:
    found = numbers(run(spellings))
    assert found[0] is not None
    assert set(found) == {found[0]}, found


@pytest.mark.parametrize(
    "different",
    [
        ["192.0.2.1", "192.0.2.2", "192.0.2.10", "192.0.2.100"],
        # A zero before a part that decimal and octal read differently keeps its written form:
        # 010 is 10 to Python and 8 to a C library.
        ["192.0.2.010", "192.0.2.10", "192.0.2.8", "192.0.2.08"],
        # The same IPv6 address on two zones, or with none, is not one host.
        ["2001:db8::1%eth0", "2001:db8::1%eth1", "2001:db8::1"],
        # v4 and v6 addresses of one machine are two values.
        ["192.0.2.1", "2001:db8::c000:201"],
        ["bob@example.com", "bob+tag@example.com", "bob@example.org", "rob@example.com"],
        # An address in a login with an @ is an email: the marker is for the whole of it.
        ["192.0.2.1", "admin@192.0.2.1"],
    ],
)
def test_different_values_never_share_a_number(different: list[str]) -> None:
    found = numbers(run(different))
    assert None not in found
    assert len(set(found)) == len(found), found


def test_an_email_and_an_address_have_a_counter_each() -> None:
    found = numbers(run(["192.0.2.1", "bob@example.com"]))
    assert found == [("IP", 1), ("EMAIL", 1)]


def test_an_address_in_a_login_is_the_address_but_the_login_is_not_numbered() -> None:
    [out] = run(["http://user:fake-pass-0000@192.0.2.1:8989/path"])
    assert out == "http://[REDACTED]@[REDACTED-IP-1]:8989/path"


@pytest.mark.parametrize(
    ("value", "numbered"),
    [
        # The text holds a piece twice, so the output can be laid over it two ways: the run the
        # two ways disagree on keeps its plain marker; the sure one is numbered.
        (
            "192.0.2.1 " + "x@example.com.b" + "x@example.com" + "192.0.2.2",
            "[REDACTED-IP-1] [REDACTED-EMAIL]@example.com[REDACTED-IP]",
        ),
        # A marker the text holds is the text's: it stays as it is, and the address beside it
        # is numbered.
        ("[REDACTED-IP] 192.0.2.1", "[REDACTED-IP] [REDACTED-IP-1]"),
        ("192.0.2.1 [REDACTED-IP] 192.0.2.2", "[REDACTED-IP-1] [REDACTED-IP] [REDACTED-IP-2]"),
        # Two markers side by side hide one run: neither is numbered, and a run apart still is.
        ("192.0.2.1[REDACTED]  192.0.2.1 ", "[REDACTED-IP][REDACTED]  [REDACTED-IP-1] "),
        # The redactor writes a space beside the marker, which the text does not hold.
        ("Cookie:192.0.2.1", "Cookie: [REDACTED]"),
    ],
)
def test_a_run_that_is_not_one_value_in_one_place_keeps_its_plain_marker(
    value: str, numbered: str
) -> None:
    assert run([value]) == [numbered]


def test_digits_that_are_not_ascii_are_not_numbered() -> None:
    assert run(["\u0661٩٢.\u0660.٢.\u0661"]) == ["[REDACTED-IP]"]


DECLARED = Declared(
    (
        Literal("nas.example", Category.ADDRESS),
        Literal("straße.example", Category.ADDRESS),
        Literal("strasse.example", Category.ADDRESS),
        Literal("203.0.113.9", Category.ADDRESS),
        Literal("Alice", Category.USER_NAME),
    )
)


def test_a_host_name_in_any_case_with_a_closing_dot_encoded_or_not_is_one_value() -> None:
    outs = run(
        ["NAS.Example", "nas.EXAMPLE.", "nas%2Eexample", "nas&#46;example", "nas.example:8989"],
        declared=DECLARED,
    )
    assert numbers(outs) == [("HOST", 1)] * 5
    assert outs[1].endswith(".")  # the dot is the sentence's, left as it stands


def test_a_host_name_is_not_its_parent_or_its_spelling_in_another_alphabet() -> None:
    outs = run(
        ["www.nas.example", "nas.example", "straße.example", "strasse.example"], declared=DECLARED
    )
    # www. stays text, so the first two share a number; ß and ss are two names.
    assert numbers(outs) == [("HOST", 1), ("HOST", 1), ("HOST", 2), ("HOST", 3)]
    assert outs[0] == "www.[REDACTED-HOST-1]"


def test_a_declared_address_that_is_an_ip_shares_the_number_of_the_same_ip_elsewhere() -> None:
    outs = run(["203.0.113.9 up", "see 203.000.113.9", "[::ffff:203.0.113.9]"], declared=DECLARED)
    # Declared, it reads [REDACTED]; found by shape, [REDACTED-IP]: one value, one number.
    assert numbers(outs)[0] == numbers(outs)[1] == numbers(outs)[2] == ("IP", 1)


# --- a user name's marker ------------------------------------------------------------------------


def test_a_declared_user_name_in_any_case_has_a_number_of_its_own() -> None:
    outs = run(["ALICE alice Alice", "alice@home.example", "alice@home"], declared=DECLARED)
    assert outs[0] == "[REDACTED-USER-1] [REDACTED-USER-1] [REDACTED-USER-1]"
    # An email that holds the name is an email, whole, as it is without numbers; where the rest
    # is no email, the name is a name.
    assert outs[1] == "[REDACTED-EMAIL-1]"
    assert outs[2] == "[REDACTED-USER-1]@home"


def test_a_value_that_is_a_user_name_and_a_credential_keeps_the_credentials_marker() -> None:
    both = Declared((Literal("alice", Category.USER_NAME), Literal("alice", Category.CREDENTIAL)))
    assert run(["alice"], declared=both) == ["[REDACTED]"]
    held = HeldSecrets(("alice",), user_names=())
    assert run(
        ["alice"], declared=Declared((Literal("alice", Category.USER_NAME),)), held=held
    ) == ["[REDACTED]"]


def test_a_held_user_name_is_numbered_and_a_held_credential_beside_it_is_not() -> None:
    held = HeldSecrets(("carol", "carol-pass-0000"), user_names=("carol",))
    outs = run(["carol said carol-pass-0000", "carol-pass-0000carol"], held=held)
    assert outs[0] == "[REDACTED-USER-1] said [REDACTED]"
    # A user name touching a credential is one run of two kinds: the credentials' marker.
    assert "USER" not in outs[1]


def test_a_value_numbered_as_a_user_name_is_dropped_when_it_becomes_a_credential() -> None:
    table = markers.Table()
    run(["alice"], declared=DECLARED, table=table)
    assert table.lookup("USER", 1) is not None
    assert table.drop_equal(["ALICE"]) == 1
    assert table.lookup("USER", 1) is None
    # It is a credential now: the masker does not give it a user name's marker.
    cred = Declared((Literal("alice", Category.CREDENTIAL),))
    assert run(["alice"], declared=cred, table=table) == ["[REDACTED]"]


# --- text from outside that is written like a marker ---------------------------------------------

LOOKALIKES = [
    "[REDACTED-IP-1]",
    "[redacted-ip-1]",
    "[Redacted-Email-12]",
    "[REDACTED-HOST-3]",
    "[REDACTED-USER-2]",
    "[REDACTED-IP~01234567]",
    "[REDACTED-IP~0123ABCD]",
    "[REDACTED-IP~0123456789abcdef]",
    "[REDACTED-IP-\uff11]",  # a full-width digit
    "[RED\u200bACTED-IP-1]",  # a zero-width space
    "[REDACTED\ufeff-IP-1\u2060]",  # a byte order mark and a word joiner
    "[R\u00adE\u034fD\u3164ACTED-USER-1]",  # a soft hyphen, a joiner, a Hangul filler
    "[REDACTED-IP\x00-1]",
]


@pytest.mark.parametrize("fake", LOOKALIKES)
def test_text_written_like_a_marker_reads_as_text(fake: str) -> None:
    table = markers.Table()
    with markers.numbering(table) as call:
        out = markers.Finisher(call).rewrite(f"before {fake} after")
    assert markers.MARKER.search(strip_invisible(out)) is None
    assert markers.SENTINEL.search(strip_invisible(out)) is None
    assert out.startswith("before (")
    assert out.endswith(") after")
    assert table.sizes() == dict.fromkeys(markers.KINDS, 0)


def test_a_genuine_marker_beside_a_fake_one_is_still_numbered() -> None:
    [out] = run(["192.0.2.1 [REDACTED-IP-7] 192.0.2.1"])
    assert out == "[REDACTED-IP-1] (REDACTED-IP-7) [REDACTED-IP-1]"


def test_a_sentinel_the_call_did_not_write_is_text() -> None:
    table = markers.Table()
    with markers.numbering(table) as call:
        guess = markers.Finisher(call).rewrite("[REDACTED-IP~00000000]")
    assert guess == "(REDACTED-IP~00000000)"


def test_a_marker_split_by_an_invisible_character_is_not_taken_for_a_sentinel() -> None:
    table = markers.Table()
    with markers.numbering(table) as call:
        [out] = [markers.mark_runs("192.0.2.1", "[REDACTED-IP]", Declared(), "svc")]
        token = out.split("~")[1].removesuffix("]")
        forged = out[:5] + "\u200b" + out[5:]
        assert markers.SENTINEL.search(forged) is None
        read = markers.Finisher(call).rewrite(forged + out)
    assert read.endswith("[REDACTED-IP-1]")
    assert read.startswith("(")
    assert markers.SENTINEL.search(strip_invisible(read)) is None
    assert token  # the copy of a real tag with an invisible character in it is text, not a marker


def test_a_real_numbered_marker_is_found_by_the_pattern_the_lookup_page_will_use() -> None:
    [out] = run(["192.0.2.1"])
    assert markers.MARKER.fullmatch(out)


# --- the cap of 16 -------------------------------------------------------------------------------


def addresses(count: int) -> list[str]:
    return [f"198.51.100.{n}" for n in range(1, count + 1)]


def test_the_seventeenth_address_of_a_call_keeps_the_plain_marker() -> None:
    outs = run([" ".join(addresses(20))])
    marks = ANY.findall(outs[0])
    assert marks[:16] == [f"[REDACTED-IP-{n}]" for n in range(1, 17)]
    assert marks[16:] == ["[REDACTED-IP]"] * 4


def test_the_cap_counts_a_value_the_table_knows() -> None:
    table = markers.Table()
    run([" ".join(addresses(20))], table=table)  # all 20 known now, in another call
    outs = run([" ".join(reversed(addresses(20)))], table=table)
    marks = ANY.findall(outs[0])
    assert sum(m != "[REDACTED-IP]" for m in marks) == 16
    assert marks[16:] == ["[REDACTED-IP]"] * 4


def test_the_cap_is_for_each_kind() -> None:
    emails = " ".join(f"user{n}@example.com" for n in range(1, 21))
    [out] = run([f"{' '.join(addresses(16))} {emails}"])
    assert len(markers.MARKER.findall(out)) == 32
    assert out.count("[REDACTED-EMAIL]") == 4


def test_a_value_seen_again_in_a_call_costs_nothing() -> None:
    [out] = run([" ".join(addresses(16) * 3)])
    assert "[REDACTED-IP]" not in out


def test_the_cap_is_the_same_for_the_text_the_structured_data_and_an_error() -> None:
    table = markers.Table()
    with markers.numbering(table) as call:
        parts = [mask(f"a {ip}", Declared()) or "" for ip in addresses(20)]
        sentinel = [
            markers.mark_runs(f"a {ip}", p, Declared(), "svc")
            for ip, p in zip(addresses(20), parts, strict=True)
        ]
        finish = markers.Finisher(call)
        structured = finish.tree({"first": sentinel[:10], "second": {"more": sentinel[10:]}})
        error = finish.rewrite(" ".join(sentinel))
    flat = [s for s in structured["first"]] + structured["second"]["more"]
    assert sum(s != "a [REDACTED-IP]" for s in flat) == 16
    # The error comes after the structured part and holds the same 20: the same numbers.
    assert error.count("[REDACTED-IP]") == 4
    assert markers.MARKER.findall(error)[:3] == [("IP", "1"), ("IP", "2"), ("IP", "3")]


# --- the table -----------------------------------------------------------------------------------


def test_a_number_is_never_given_to_a_second_value_also_after_the_table_was_full() -> None:
    table = markers.Table(cap=256)
    owner: dict[int, str] = {}
    last = 0
    for n in range(10_000):
        key = f"host-{n % 3000}"
        number = table.number("HOST", key)
        assert owner.setdefault(number, key) == key  # a number names one value only
        last = max(last, number)
    assert table.evicted > 0
    assert table.sizes()["HOST"] == 256
    assert max(owner) == last
    assert len(owner) > 256


def test_the_value_seen_longest_ago_leaves_first_and_comes_back_under_a_new_number() -> None:
    table = markers.Table(cap=3)
    first = [table.number("IP", k) for k in ("a", "b", "c")]
    table.number("IP", "a")  # a was seen again: b is the oldest now
    table.number("IP", "d")
    assert table.lookup("IP", first[1]) is None
    assert table.lookup("IP", first[0]) is not None
    assert table.number("IP", "b") > 4


def test_four_threads_on_one_table_give_no_number_to_two_values() -> None:
    table = markers.Table(cap=64)
    given: list[tuple[int, str]] = []
    lock = threading.Lock()

    def work(seed: int) -> None:
        rng = random.Random(seed)  # noqa: S311 - test data
        for _ in range(400):
            key = f"h{rng.randrange(150)}"
            number = table.number("HOST", key)
            with lock:
                given.append((number, key))

    threads = [threading.Thread(target=work, args=(s,)) for s in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    owners: dict[int, set[str]] = {}
    for number, key in given:
        owners.setdefault(number, set()).add(key)
    assert all(len(keys) == 1 for keys in owners.values())


def test_the_table_keeps_the_services_the_value_and_when_it_was_seen_and_shows_none_of_it() -> None:
    clock = iter([100.0, 200.0, 300.0])
    table = markers.Table(clock=lambda: next(clock))
    n = table.number("IP", "192.0.2.1", ["plex"])
    table.number("IP", "192.0.2.1", ["kuma"])
    assert table.lookup("IP", n) == ("192.0.2.1", frozenset({"plex", "kuma"}), 200.0)
    assert "192.0.2.1" not in repr(table)
    assert "192.0.2.1" not in repr(table._entries["IP"]["192.0.2.1"])


def test_a_credential_that_equals_a_value_in_the_table_removes_it() -> None:
    table = markers.Table()
    outs = run(["192.0.2.1 nas.example bob@example.com"], table=table, declared=DECLARED)
    assert numbers(outs) == [("IP", 1)]
    assert table.drop_equal(["192.000.002.001", "BOB@example.com", "unrelated"]) == 2
    assert table.sizes()["IP"] == 0
    assert table.sizes()["EMAIL"] == 0
    assert table.sizes()["HOST"] == 1


def test_a_table_of_the_default_size_is_a_few_megabytes() -> None:
    import tracemalloc

    tracemalloc.start()
    table = markers.Table()
    before = tracemalloc.get_traced_memory()[0]
    for kind in markers.KINDS:
        for n in range(markers.TABLE_CAP):
            table.number(kind, f"203.0.113.{n % 256}-{n:06d}", ["svc"])
    used = tracemalloc.get_traced_memory()[0] - before
    tracemalloc.stop()
    assert all(size == markers.TABLE_CAP for size in table.sizes().values())
    assert used < 2_500_000 * len(markers.KINDS), used


# --- normalizing, one function at a time --------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("192.0.2.1", "192.0.2.1"),
        ("192.000.002.001", "192.0.2.1"),
        ("192.0.2.010", "lz:192.0.2.010"),
        ("0.0.0.0", "0.0.0.0"),  # noqa: S104 - a value
        ("[2001:DB8::1]", "2001:db8::1"),
        ("::ffff:192.0.2.1", "192.0.2.1"),
        ("2001:db8::1%25eth0", "2001:db8::1%eth0"),
        ("256.0.0.1", None),
        ("1.2.3", None),
        ("\u0661.٢.٣.٤", None),
        ("2001:db8::1%", "2001:db8::1"),
        ("not an address", None),
        ("192.0.2.1%eth0", None),
    ],
)
def test_normalize_ip(raw: str, key: str | None) -> None:
    assert markers.normalize_ip(raw) == key


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("NAS.Example.", "nas.example"),
        ("\uff4e\uff41\uff53.example", "nas.example"),
        ("straße.example", "straße.example"),
        (".", None),
        ("a" * 400, None),
    ],
)
def test_normalize_host(raw: str, key: str | None) -> None:
    assert markers.normalize_host(raw) == key


def test_normalize_email_and_user() -> None:
    assert markers.normalize_email("Bob%40Example.COM") == "bob@example.com"
    assert markers.normalize_email("no-at-sign") is None
    assert markers.normalize_user("\uff21\uff2c\uff29\uff23\uff25") == "alice"
    assert markers.normalize_user("") is None


# --- the cut to length ---------------------------------------------------------------------------


def _whole(out: str) -> bool:
    """Every ``[REDACTED`` in ``out`` starts a complete marker."""
    return all(ANY.match(out, m.start()) for m in re.finditer(r"\[REDACTED", out))


@pytest.mark.parametrize("limit", [7, 20, 33, 47, 80])
def test_a_cut_never_splits_a_marker_at_any_position_before_or_after_the_numbers(
    limit: int,
) -> None:
    table = markers.Table()
    for lead in range(0, 90):
        value = "x" * lead + " 192.0.2.1 and 192.0.2.2 and bob@example.com " + "y" * 40
        with markers.numbering(table) as call:
            fenced = text("svc", "field", value, max_length=limit, declared=Declared())
            assert fenced is not None
            assert markers.SENTINEL.search(fenced) is None or _whole_sentinels(fenced)
            out = markers.Finisher(call).rewrite(fenced)
        assert _whole(out), out


def _whole_sentinels(out: str) -> bool:
    return all(
        markers.SENTINEL.match(out, m.start())
        for m in re.finditer(r"\[REDACTED-(?:IP|EMAIL|HOST|USER|TRACKER|NAME)~", out)
    )


def test_the_cut_is_made_on_the_longer_form_so_the_numbered_text_is_never_longer() -> None:
    table = markers.Table()
    value = "ab " + " ".join(f"192.0.2.{n}" for n in range(1, 9)) + " end"
    with markers.numbering(table) as call:
        fenced = text("svc", "field", value, max_length=100, declared=Declared())
        assert fenced is not None
        longer = len(fenced)
        out = markers.Finisher(call).rewrite(fenced)
    assert len(out) <= longer
    # The same text with no numbering is as main cuts it: the longer form shows less of the text.
    plain = text("svc", "field", value, max_length=100, declared=Declared())
    assert plain is not None
    assert len(plain) <= len(out) + 8 * 17


def test_fence_never_splits_a_pattern_it_is_given() -> None:
    value = "a" * 10 + "[REDACTED-IP~01234567]" + "b" * 10
    for limit in range(1, len(value)):
        out = fence("svc", "f", value, max_length=limit, whole=(*MARKERS, markers.MARKER_FORMS))
        assert "[REDACTED-IP~" not in out or "[REDACTED-IP~01234567]" in out, (limit, out)


def test_a_number_never_makes_a_marker_longer_than_the_sentinel() -> None:
    sentinel = len("[REDACTED-EMAIL~01234567]")
    biggest = f"[REDACTED-EMAIL-{10**7}]"
    assert len(biggest) <= sentinel
    table = markers.Table()
    for _ in range(3):
        table.number("EMAIL", f"x{_}@example.com")
    table._next["EMAIL"] = 10**20  # a counter that would make the marker longer
    with markers.numbering(table) as call:
        token = call.token("EMAIL", "a@example.com", "[REDACTED-EMAIL]", "svc")
        out = markers.Finisher(call).rewrite(f"[REDACTED-EMAIL~{token}]")
    assert out == "[REDACTED-EMAIL]"


# --- no sentinel ends in a result ----------------------------------------------------------------

PIECES = [
    "192.0.2.1", "192.0.2.2:8989", "2001:db8::1", "[2001:db8::2]:80", "::ffff:192.0.2.1",
    "bob@example.com", "Bob%40Example.com", "http://u:fake-pass-0000@192.0.2.9/x", "nas.example",
    "NAS.Example.", "alice", "ALICE", "[REDACTED-IP-3]", "[redacted-email-1]",
    "[REDACTED-IP~0123456789abcdef]", "[REDACTED-IP]", "[REDACTED]", "[REDACTED-IP\u200b-1]", " ",
    "  ", "\n", "x", "token=fake-token-0000", "Cookie:abc", "%40", "&#46;", "\u200b", "~",
]  # fmt: skip


def test_no_sentinel_ends_in_10000_fuzzed_results() -> None:
    rng = random.Random(333)  # noqa: S311 - test data
    table = markers.Table(cap=64)
    declared = DECLARED
    held = HeldSecrets(("fake-pass-0000", "carol"), user_names=("carol",))
    seen: set[str] = set()
    for _ in range(10_000):
        texts = [
            "".join(rng.choices(PIECES, k=rng.randrange(1, 14))) for _ in range(rng.randrange(1, 4))
        ]
        outs = run(texts, declared=declared, held=held, table=table, cap=rng.choice([1, 4, 16]))
        for out in outs:
            assert not re.search(r"~[0-9a-f]{8}\]", strip_invisible(out)), out
            assert markers.SENTINEL.search(out) is None
            for marker in markers.MARKER.finditer(out):
                seen.add(marker.group(0))
    assert len(seen) > 20  # the fuzz reached numbered markers, not only plain ones


def test_no_text_from_outside_reads_as_a_marker_where_nothing_is_masked() -> None:
    rng = random.Random(7)  # noqa: S311 - test data
    fakes = [
        p for p in PIECES if "REDACTED" in p.upper() and p not in ("[REDACTED-IP]", "[REDACTED]")
    ] + LOOKALIKES
    for _ in range(2_000):
        value = "".join(rng.choices([*fakes, " ", "x", "-", "[", "]"], k=rng.randrange(1, 10)))
        [out] = run([value])
        assert markers.MARKER.search(strip_invisible(out)) is None, (value, out)


def test_the_marker_pass_costs_at_most_35_percent_of_the_mask_on_1500_texts() -> None:
    import time

    rng = random.Random(3)  # noqa: S311 - test data
    words = ["Movie", "Episode", "Backup", "Ping", "web", "edge", "probe", "status", "down", "up"]

    def sample() -> str:
        parts = [rng.choice(words) for _ in range(rng.randrange(2, 6))]
        parts.insert(rng.randrange(len(parts)), f"192.0.2.{rng.randrange(1, 250)}")
        parts.insert(
            rng.randrange(len(parts)),
            f"198.51.100.{rng.randrange(1, 250)}:{rng.randrange(80, 9000)}",
        )
        return " ".join(parts)

    texts = [sample() for _ in range(1500)]
    declared = Declared()
    ratios = []
    for _ in range(7):
        start = time.process_time()
        masked = [mask(t, declared) or "" for t in texts]
        masking = time.process_time() - start
        with markers.numbering(markers.Table()):
            start = time.process_time()
            for t, m in zip(texts, masked, strict=True):
                markers.mark_runs(t, m, declared, "svc")
            marking = time.process_time() - start
        ratios.append(marking / masking)
    # Under coverage the tracer taxes each line, and the two passes unevenly: the bar is for a
    # plain run (measured 0.18 to 0.26), and a traced one only has to be in the same order.
    limit = (
        0.35
        if sys.gettrace() is None and not sys.monitoring.get_tool(sys.monitoring.COVERAGE_ID)
        else 1.0
    )
    assert min(ratios) <= limit, ratios


def test_a_key_of_structured_data_that_is_written_like_a_marker_reads_as_text() -> None:
    table = markers.Table()
    with markers.numbering(table) as call:
        out = markers.Finisher(call).tree(
            {"[REDACTED-IP-1]": ["[REDACTED-HOST-2]", {"k": 1}], "n": None}
        )
    assert out == {"(REDACTED-IP-1)": ["(REDACTED-HOST-2)", {"k": 1}], "n": None}


def test_two_values_with_one_tag_in_a_call_keep_two_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(markers.Table, "tag", lambda self, kind, key, plain: "00000000")
    outs = run(["192.0.2.1 192.0.2.2 192.0.2.1"])
    assert outs == ["[REDACTED-IP-1] [REDACTED-IP-2] [REDACTED-IP-1]"]


def test_a_value_that_is_declared_as_two_numbered_kinds_keeps_the_plain_marker() -> None:
    both = Declared((Literal("nas", Category.ADDRESS), Literal("nas", Category.USER_NAME)))
    assert run(["nas"], declared=both) == ["[REDACTED]"]
    alone = Declared((Literal("nas", Category.USER_NAME),))
    assert run(["nas"], declared=alone) == ["[REDACTED-USER-1]"]


# --- what is stored is exactly one value of its kind (#379)


def _stored(table: markers.Table) -> list[str]:
    return [entry.value for kind in markers.KINDS for entry in table._entries[kind].values()]


@pytest.mark.parametrize(
    "text",
    [
        "user:hunter2x!tail@192.0.2.1",  # a login the last step puts in one marker
        "pw:bob@example.com",
        "hunter2x!tail@db.example.com",
        "app:hunter2x@postgres:5432",
        "bob@example.com:5432",
        "a@b@c.example",
        "bob smith@example.com",
        "bob@[REDACTED-IP]",
    ],
)
def test_a_login_or_a_longer_text_is_not_an_email_and_has_no_number(text: str) -> None:
    assert markers.normalize_email(text) is None


def test_a_login_in_a_marker_is_written_plain_and_stored_nowhere() -> None:
    table = markers.Table()
    with markers.numbering(table) as call:
        out = text("sonarr", "msg", "x user:hunter2x!tail@192.0.2.1 y bob@example.com z")
        assert out is not None
        done = markers.Finisher(call).rewrite(out)
    assert "hunter2x" not in done
    assert "[REDACTED-EMAIL-1]" in done  # bob's address, the only one numbered
    assert done.count("[REDACTED-EMAIL]") == 1  # the login's marker stays plain
    assert _stored(table) == ["bob@example.com"]


@pytest.mark.parametrize(
    ("raw", "kind", "key"),
    [
        ("bob@example.com", "EMAIL", "bob@example.com"),
        ("192.0.2.5", "IP", "192.0.2.5"),
        ("nas.example.net", "HOST", "nas.example.net"),
        ("bob", "USER", "bob"),
    ],
)
def test_one_plain_value_of_each_kind_is_kept(raw: str, kind: str, key: str) -> None:
    assert markers.normalize(kind, raw) == key


@pytest.mark.parametrize(
    ("kind", "raw"),
    [
        ("HOST", "user:pw@nas.example.net"),
        ("HOST", "a b.example"),
        ("HOST", "nas.example.net:80"),
        ("IP", "192.0.2.5:80"),
        ("IP", "pw:192.0.2.5"),
        ("USER", "bob [REDACTED]"),
    ],
)
def test_text_of_more_than_one_value_has_no_key(kind: str, raw: str) -> None:
    assert markers.normalize(kind, raw) is None


# --- a number moves no cut and pushes nothing over a limit (#379) ---

_GIVEN = re.compile(r"\[REDACTED-(?:IP|EMAIL|HOST|USER)-[1-9][0-9]*\]")


@pytest.mark.parametrize("held", [False, True])
def test_a_number_moves_no_cut_and_pushes_no_text_over_its_limit(held: bool) -> None:
    from safety import oracle_kinds

    secrets = HeldSecrets(["hunter2x"], user_names=["jsmith"]) if held else None
    texts = [
        " ".join(f"192.0.2.{n} bob{n}@example.com jsmith" for n in range(1, 30)),
        "user:hunter2x!tail@192.0.2.1 " + " ".join(f"198.51.100.{n}" for n in range(1, 40)),
        *oracle_kinds.cut_texts(9, 30),
    ]
    numbered = 0
    for value in texts:
        for limit in (20, 33, 64, 80, 120, 300):
            with holding(secrets) if secrets else nullcontext():
                plain = text(oracle_kinds.MOVED, "f", value, max_length=limit)
                table = markers.Table()
                with markers.numbering(table) as call:
                    shown = text(oracle_kinds.MOVED, "f", value, max_length=limit)
                    assert shown is not None
                    done = markers.Finisher(call).rewrite(shown)
            assert plain is not None
            inner = re.sub(r"^<<untrusted:[^>]*>>|<</>>$|…\[truncated\]", "", done)
            numbered += len(_GIVEN.findall(done))
            assert len(inner) <= limit, (limit, value, done)
            assert _unnumbered(done) == plain, (limit, value, plain, done)
    assert numbered > 10


def _unnumbered(done: str) -> str:
    """``done`` with each number taken out of its marker: the text without numbering."""
    return re.sub(
        r"\[REDACTED-(IP|EMAIL|HOST|USER)-[1-9][0-9]*\]",
        lambda m: "[REDACTED]" if m.group(1) == "USER" else f"[REDACTED-{m.group(1)}]",
        done,
    )


# --- a tracker's name and a person's name have numbers too ---------------------------------------

NAMES = Declared(
    (
        Literal("Example Tracker", Category.TRACKER_NAME),
        Literal("tracker.example.org", Category.TRACKER_NAME),
        Literal("Pat Example", Category.DISPLAY_NAME),
        Literal("Sam Example", Category.DISPLAY_NAME),
    )
)


def test_a_tracker_name_and_a_person_name_are_numbered_by_value() -> None:
    outs = run(
        ["EXAMPLE TRACKER up", "tracker.example.org", "pat example", "Sam Example", "Pat Example"],
        declared=NAMES,
    )
    assert numbers(outs) == [
        ("TRACKER", 1),
        ("TRACKER", 2),
        ("NAME", 1),
        ("NAME", 2),
        ("NAME", 1),
    ]
    assert outs[0] == "[REDACTED-TRACKER-1] up"


def test_the_kinds_of_names_keep_their_own_counters_and_a_credential_is_not_one() -> None:
    both = Declared(
        (
            Literal("shared-name", Category.TRACKER_NAME),
            Literal("shared-name", Category.CREDENTIAL),
            Literal("Pat Example", Category.DISPLAY_NAME),
        )
    )
    outs = run(["shared-name", "Pat Example"], declared=both)
    assert outs == ["[REDACTED]", "[REDACTED-NAME-1]"]


def test_a_name_is_dropped_from_the_table_when_it_becomes_a_credential() -> None:
    table = markers.Table()
    run(["Pat Example", "Example Tracker"], declared=NAMES, table=table)
    assert table.drop_equal(["pat example", "EXAMPLE TRACKER"]) == 2
    assert table.sizes()["NAME"] == table.sizes()["TRACKER"] == 0


def test_the_cap_of_a_kind_of_name_is_16_and_the_rest_keep_the_plain_marker() -> None:
    names = [f"Person {n}" for n in range(18)]
    declared = Declared(tuple(Literal(n, Category.DISPLAY_NAME) for n in names))
    outs = run(names, declared=declared)
    assert [o for o in outs if o == "[REDACTED]"] == ["[REDACTED]", "[REDACTED]"]
    assert outs[15] == "[REDACTED-NAME-16]"


@pytest.mark.parametrize("text", ["", "a\nb", "has [REDACTED-IP] in it", "x" * 400, "tab\there"])
def test_a_text_that_is_not_one_plain_name_is_not_stored(text: str) -> None:
    assert markers.normalize_name(text) is None


def test_a_name_is_not_numbered_where_a_cut_would_not_leave_room() -> None:
    declared = Declared((Literal("Pat Example", Category.DISPLAY_NAME),))
    out = text("svc", "f", "Pat Example", declared=declared, max_length=len("[REDACTED]"))
    assert out is not None
    assert "NAME" not in out
