"""The streamed JSON array reader: the same elements as a whole parse, however the bytes arrive."""

from __future__ import annotations

import json
import time
import tracemalloc
from typing import Any

import pytest

from mcparr.outbound.jsonarray import ArrayReader, NotAnArray

# Strings that hold brackets, braces, commas, escaped quotes and multi-byte characters, nested
# values, numbers, literals and empty containers, with whitespace between everything.
DOCUMENT = (
    ' [ {"a": "x]},[\\"y", "b": [1, 2, {"c": "é—𝄞"}]} , 12345 ,"s\\u00e9\\n" ,'
    ' null,true , false, -1.5e3, [ ] , { } , [["]"]] ]\n'
).encode()


def read(chunks: list[bytes], **kwargs: Any) -> list[Any]:
    seen: list[Any] = []
    reader = ArrayReader(seen.append, **kwargs)
    for chunk in chunks:
        reader.feed(chunk)
    reader.close()
    return seen


def test_the_elements_are_those_of_a_whole_parse_at_every_split() -> None:
    expected = json.loads(DOCUMENT)
    assert read([DOCUMENT]) == expected
    for at in range(len(DOCUMENT) + 1):
        assert read([DOCUMENT[:at], DOCUMENT[at:]]) == expected, at


def test_the_elements_are_those_of_a_whole_parse_byte_by_byte() -> None:
    assert read([DOCUMENT[i : i + 1] for i in range(len(DOCUMENT))]) == json.loads(DOCUMENT)


def test_a_number_at_the_end_of_a_chunk_waits_for_its_digits() -> None:
    assert read([b"[12", b"34, 5", b"6]"]) == [1234, 56]


@pytest.mark.parametrize("document", [b"[]", b"  [ ]  ", b"[\n]"])
def test_an_empty_array_has_no_elements(document: bytes) -> None:
    assert read([document]) == []


@pytest.mark.parametrize(
    "document",
    [
        b"",
        b"   ",
        b"{}",
        b'"text"',
        b"[1,",
        b"[1",
        b"[1 2]",
        b"[1,]",
        b"[,1]",
        b"[1]]",
        b"[1] x",
        b"[1][2]",
        b'["open]',
        b"[\xff]",
        b'["\xc3"]',
        b'["\xc3',
    ],
)
def test_anything_but_one_array_is_refused(document: bytes) -> None:
    with pytest.raises(NotAnArray):
        read([document])


def test_an_element_longer_than_the_limit_is_refused() -> None:
    assert read([b'["' + b"x" * 90 + b'"]'], max_element_chars=100) == ["x" * 90]
    with pytest.raises(NotAnArray, match="too long"):
        read([b'["' + b"x" * 200 + b'"]'], max_element_chars=100)


def test_an_unfinished_element_longer_than_the_limit_is_refused_before_it_ends() -> None:
    reader = ArrayReader(lambda _: None, max_element_chars=100)
    reader.feed(b'["' + b"x" * 50)
    with pytest.raises(NotAnArray, match="too long"):
        reader.feed(b"x" * 60)


def test_only_the_unread_part_is_kept_between_chunks() -> None:
    # A hundred short elements, together far over the element limit: each is dropped once read.
    element = b'"' + b"x" * 40 + b'"'
    seen = read([b"[", *([element + b","] * 100), b"1]"], max_element_chars=100)
    assert len(seen) == 101


def test_an_error_from_the_callback_passes_through() -> None:
    def refuse(_: Any) -> None:
        raise LookupError("refused")

    with pytest.raises(LookupError):
        ArrayReader(refuse).feed(b"[1,")


def test_memory_stays_near_one_element_however_long_the_array() -> None:
    element = {"title": "Film", "overview": "o" * 3000}
    body = json.dumps([element] * 2000).encode()  # about 6 MiB
    chunks = [body[at : at + 65536] for at in range(0, len(body), 65536)]
    count = 0

    def take(_: Any) -> None:
        nonlocal count
        count += 1

    tracemalloc.start()
    try:
        reader = ArrayReader(take)
        for chunk in chunks:
            reader.feed(chunk)
        reader.close()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert count == 2000
    assert peak < 1024 * 1024


@pytest.mark.parametrize(
    "document",
    [
        b"[" + b"9" * 5000 + b"]",  # past Python's integer digit limit
        b"[" * 100_000 + b"]" * 100_000,  # past its recursion limit
    ],
)
def test_an_element_the_decoder_cannot_read_is_refused(document: bytes) -> None:
    with pytest.raises(NotAnArray, match="cannot be read"):
        read([document])


def test_a_byte_order_mark_is_dropped_as_a_whole_parse_drops_it() -> None:
    document = b"\xef\xbb\xbf" + DOCUMENT
    assert read([document]) == json.loads(document)
    assert read([document[:1], document[1:2], document[2:]]) == json.loads(document)


@pytest.mark.timing
def test_a_long_element_in_small_pieces_costs_time_in_proportion_to_its_length() -> None:
    # Each piece is not a new full decode of everything so far: this would take minutes then.
    element = b'{"text": "' + b"x" * 900_000 + b'"}'
    document = b"[" + element + b"]"
    started = time.perf_counter()
    assert len(read([document[at : at + 64] for at in range(0, len(document), 64)])) == 1
    assert (
        len(read([document[at : at + 1] for at in range(0, 200_000)] + [document[200_000:]])) == 1
    )
    assert time.perf_counter() - started < 5


# --- an array inside an object (``within``), as a JSON-RPC answer holds it

ENVELOPE = (
    b'{\n"version" : "1.1",\n"id" : 7,\n"meta" : {"a": [1, {"result": [9]}], "b": "]}"},\n'
    b'"result" : [ {"a": "x]},[\\"y"} , 12, "s\\u00e9", [ ], { } ],\n"after" : [1, 2]\n}\n'
)


def test_the_array_of_a_member_is_read_at_every_split_and_the_rest_is_skipped() -> None:
    expected = [{"a": 'x]},["y'}, 12, "sé", [], {}]
    assert read([ENVELOPE], within="result") == expected
    for at in range(len(ENVELOPE) + 1):
        assert read([ENVELOPE[:at], ENVELOPE[at:]], within="result") == expected, at
    assert read([ENVELOPE[i : i + 1] for i in range(len(ENVELOPE))], within="result") == expected


@pytest.mark.parametrize(
    "document",
    [
        b"[1]",  # an array where an object stands
        b"{}",  # no member of that name
        b'{"version": "1.1"}',
        b'{"error": {"code": 1, "message": "no"}}',
        b'{"result": null}',  # not an array
        b'{"result": {"a": 1}}',
        b'{"result": [1], "result": [2]}',  # twice
        b'{"result": [1]',  # ends early
        b'{"result": [1,',
        b'{"result": [1]} x',
        b'{"result": [1]} {}',
        b'{"result" [1]}',
        b"{result: [1]}",
        b'{"version": "1.1" "result": [1]}',
        b'{"version": "1.1", }',
    ],
)
def test_an_answer_that_is_not_an_object_with_one_array_of_that_name_is_refused(
    document: bytes,
) -> None:
    with pytest.raises(NotAnArray):
        read([document], within="result")


def test_a_member_before_the_array_is_no_longer_than_an_element_may_be() -> None:
    document = b'{"note": "' + b"x" * 200 + b'", "result": [1]}'
    reader = ArrayReader(lambda _: None, max_element_chars=100, within="result")
    with pytest.raises(NotAnArray):
        reader.feed(document)


def test_a_reader_without_within_still_refuses_an_object() -> None:
    with pytest.raises(NotAnArray):
        read([b'{"result": [1]}'])


# What each wrong shape of an answer ends in: rows only where the array is the one member, else an
# error at the end, and never a silent empty list. A string that holds `"result":[` is not a member.
THE_RIGHT_ROWS = [
    (b'{"note":"\\"result\\":[9,9]","result":[1]}', [1]),
    (b'{"x":{"result":[9]},"result":[1]}', [1]),
    (b'{"result":[]}', []),
]
NEVER_AN_EMPTY_LIST = [
    b'{"version":"1.1","results":[1,2]}',
    b'{"result":null,"result":[2]}',
    b'{"result":null}',
    b'{"result":{"a":1}}',
    b'{"result":"x"}',
    b'{"version":"1.1","error":{"code":1}}',
    b'{"version":"1.1","result":[{"ID":1},{"ID"',
    b'{"result":[',
    b'{"version":"1.1","res',
    b'{"note":"\\"result\\":[9,9]"}',
    b'{"x":{"result":[9]}}',
]


def _read_in_pieces(document: bytes, size: int) -> list[Any]:
    got: list[Any] = []
    reader = ArrayReader(got.append, max_element_chars=1000, within="result")
    for start in range(0, len(document), size):
        reader.feed(document[start : start + size])
    reader.close()
    return got


@pytest.mark.parametrize("size", [1, 3, 1000])
@pytest.mark.parametrize(("document", "rows"), THE_RIGHT_ROWS)
def test_a_string_or_a_nested_object_that_says_result_is_not_the_member(
    document: bytes, rows: list[Any], size: int
) -> None:
    assert _read_in_pieces(document, size) == rows


@pytest.mark.parametrize("size", [1, 3, 1000])
@pytest.mark.parametrize("document", NEVER_AN_EMPTY_LIST)
def test_a_wrong_member_a_null_an_error_or_a_cut_answer_is_an_error_not_an_empty_list(
    document: bytes, size: int
) -> None:
    with pytest.raises(NotAnArray):
        _read_in_pieces(document, size)


def test_a_member_that_comes_twice_is_an_error_after_the_first_rows() -> None:
    got: list[Any] = []
    reader = ArrayReader(got.append, max_element_chars=1000, within="result")
    with pytest.raises(NotAnArray):
        reader.feed(b'{"result":[1],"result":[2]}')
    assert got == [1]


@pytest.mark.parametrize("size", [1, 5, 1000])
def test_a_member_asked_to_be_kept_is_given_by_name_and_the_others_are_not(size: int) -> None:
    document = b'{"version":"1.1","error":{"code":401,"name":"x"},"other":[7],"result":[1,2]}'
    got: list[Any] = []
    kept: dict[str, Any] = {}
    reader = ArrayReader(
        got.append, max_element_chars=1000, within="result", keep=("error",), kept=kept
    )
    for start in range(0, len(document), size):
        reader.feed(document[start : start + size])
    reader.close()
    assert got == [1, 2]
    assert kept == {"error": {"code": 401, "name": "x"}}


def test_an_error_in_place_of_the_array_is_kept_and_the_answer_still_fails() -> None:
    kept: dict[str, Any] = {}
    reader = ArrayReader(
        lambda element: None, max_element_chars=1000, within="result", keep=("error",), kept=kept
    )
    reader.feed(b'{"version":"1.1","error":{"code":7}}')
    with pytest.raises(NotAnArray):
        reader.close()
    assert kept == {"error": {"code": 7}}
