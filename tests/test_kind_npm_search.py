"""``npm_proxy_hosts`` matches ``search`` itself, on the names it shows, and sends it nowhere.

A text that matches only what MCParr hides (an address, a held user name, a kind the operator
hides) must be answered as a text that matches nowhere, byte for byte.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from kind_harness import call
from pydantic import ValidationError

from mcparr.kinds.npm import NPM, REQUESTS, HostsInput
from mcparr.masking_policy import MaskPolicy, ValueKind
from mcparr.outbound.rules import RequestNotAllowed, build_request
from mcparr.safety import shown as shown_module
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.tools.fit import page_note
from mcparr.tools.registry import ToolOutput, result_text

pytestmark = pytest.mark.anyio

HOSTS = "/api/nginx/proxy-hosts"
BASE = "http://192.0.2.10:81"
CREDENTIALS = {"username": "reader@example.com", "password": "fake-password-0000"}
LOGGED_IN = {"token": "fake-header.fake-payload.fake-signature", "expires": "2026-12-23T10:00:00Z"}
NOWHERE = "zzz-matches-nothing"


def host(identifier: int, names: list[str]) -> dict[str, Any]:
    return {
        "id": identifier,
        "domain_names": names,
        "forward_host": "app",
        "forward_port": 8080,
        "forward_scheme": "http",
        "enabled": True,
        "locations": [],
        "advanced_config": "",
    }


async def search(
    rows: list[dict[str, Any]], text: str | None, **arguments: Any
) -> tuple[ToolOutput, list[httpx.Request]]:
    given = dict(arguments)
    if text is not None:
        given["search"] = text
    output, ctx = await call(
        NPM,
        "npm_proxy_hosts",
        {"/api/tokens": lambda _: httpx.Response(200, json=LOGGED_IN), HOSTS: rows},
        arguments=given,
        credentials=CREDENTIALS,
    )
    return output, ctx.sent


def same(left: ToolOutput, right: ToolOutput) -> None:
    assert left.model_dump_json() == right.model_dump_json()
    assert left.text() == right.text()
    assert left.own_notes() == right.own_notes()


def names(output: ToolOutput) -> list[str]:
    return [n for h in output.model_dump()["hosts"] for n in h["domain_names"]]


async def test_the_search_is_never_sent() -> None:
    _, sent = await search([host(1, ["tv.example.com"])], "tv.example.com")
    assert [r.url.path for r in sent] == ["/api/tokens", HOSTS]
    assert sent[1].url.query == b""


def test_the_request_rule_takes_no_query() -> None:
    assert build_request(REQUESTS, "proxy_hosts", BASE).url.query == b""
    with pytest.raises((RequestNotAllowed, ValueError)):
        build_request(REQUESTS, "proxy_hosts", BASE, query={"query": "x"})


ROWS = [host(1, ["192.0.2.77"]), host(2, ["tv.example.com"]), host(3, ["wiki.example.com"])]


@pytest.mark.parametrize("guess", ["192.0.2.7", "2.77", "192", "192.0.2.77", "192_0_2_77", "0.2"])
async def test_a_text_that_matches_only_a_hidden_address_is_a_text_that_matches_nowhere(
    guess: str,
) -> None:
    found, _ = await search(ROWS, guess)
    nothing, _ = await search(ROWS, NOWHERE)
    same(found, nothing)
    assert names(found) == []


async def test_the_same_holds_beyond_the_rows_read() -> None:
    rows = [host(i, [f"h{i}.example.com"]) for i in range(1, 2_101)]
    rows[0] = host(1, ["192.0.2.77"])
    found, _ = await search(rows, "192.0.2")
    nothing, _ = await search(rows, NOWHERE)
    same(found, nothing)
    assert found.model_dump()["unread"] == 100


async def test_a_text_that_matches_only_a_held_user_name_matches_nowhere() -> None:
    rows = [host(1, ["fake-user-0000.example.com"]), host(2, ["tv.example.com"])]
    with holding(HeldSecrets(["fake-user-0000"], user_names=["fake-user-0000"])):
        found, _ = await search(rows, "fake-user")
        whole, _ = await search(rows, "FAKE-USER-0000")
        nothing, _ = await search(rows, NOWHERE)
        shown, _ = await search(rows, ".example.com")
    same(found, nothing)
    same(whole, nothing)
    assert len(names(shown)) == 2


async def test_a_kind_the_operator_hides_is_searched_as_hidden() -> None:
    rows = [host(1, ["192.0.2.77"]), host(2, ["tv.example.com"])]
    hidden = MaskPolicy({"npm": frozenset()}, {"npm": NPM.values})
    with shown_module.calling(hidden, "npm"):
        found, _ = await search(rows, "192.0.2")
        nothing, _ = await search(rows, NOWHERE)
    same(found, nothing)
    shows = MaskPolicy({"npm": frozenset({ValueKind.ADDRESS})}, {"npm": NPM.values})
    with shown_module.calling(shows, "npm"):
        found, _ = await search(rows, "192.0.2")
    assert len(names(found)) == 1
    assert "192.0.2.77" in names(found)[0]


async def test_a_text_that_matches_the_marker_finds_the_host_that_shows_it() -> None:
    found, _ = await search(ROWS, "redacted")
    assert [h["id"] for h in found.model_dump()["hosts"]] == [1]


async def test_part_of_a_name_in_any_case_finds_it() -> None:
    found, _ = await search(ROWS, "WIKI.Exam")
    assert [h["id"] for h in found.model_dump()["hosts"]] == [3]
    assert found.model_dump()["total"] == 1


async def test_a_percent_and_an_underscore_stand_for_themselves() -> None:
    rows = [host(1, ["my-host.example.com"]), host(2, ["my_host.example.com"])]
    assert [h["id"] for h in (await search(rows, "my_host"))[0].model_dump()["hosts"]] == [2]
    assert (await search(rows, "my%host"))[0].model_dump()["total"] == 0
    assert (await search(rows, "%"))[0].model_dump()["total"] == 0
    assert (await search(rows, "m_-host"))[0].model_dump()["total"] == 0
    assert HostsInput.model_validate({"search": "50%"}).search == "50%"
    assert HostsInput.model_validate({"search": "a\\b"}).search == "a\\b"
    with pytest.raises(ValidationError):
        HostsInput.model_validate({"search": "a\nb"})


async def test_a_search_pages_over_the_hosts_it_found() -> None:
    rows = [host(i, [f"tv{i}.example.com" if i % 2 else f"x{i}.example.com"]) for i in range(1, 15)]
    first, _ = await search(rows, "tv", limit=3)
    data = first.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (7, 3, True)
    assert [h["id"] for h in data["hosts"]] == [1, 3, 5]
    assert "(showing 3 of 7)" in first.text()
    assert first.resume_offset(HostsInput(search="tv", limit=3)) == 3
    last, _ = await search(rows, "tv", limit=3, offset=6)
    data = last.model_dump()
    assert ([h["id"] for h in data["hosts"]], data["truncated"]) == ([13], False)
    assert last.resume_offset(HostsInput(search="tv", limit=3, offset=6)) is None
    past, _ = await search(rows, "tv", offset=50)
    assert past.model_dump()["hosts"] == []


async def test_a_search_over_a_list_past_the_rows_read_does_not_say_not_found() -> None:
    rows = [host(i, [f"h{i}.example.com"]) for i in range(1, 2_101)]
    found, _ = await search(rows, "h2.example")
    data = found.model_dump()
    assert (data["total"], data["unread"], data["searched"]) == (1, 100, True)
    said = "(NPM has 100 more rows than the 2,000 read, which the search did not look in)"
    assert found.text().splitlines()[-1] == said
    assert found.own_notes() == [said]
    late, _ = await search(rows, "h2050.example")
    assert (late.model_dump()["total"], late.model_dump()["unread"]) == (0, 100)
    assert late.text().splitlines()[-1] == said
    inside, _ = await search(rows, "example", limit=500, offset=1_900)
    assert inside.model_dump()["total"] == 2_000
    assert inside.model_dump()["returned"] == 100
    assert inside.resume_offset(HostsInput(search="example", limit=500, offset=1_900)) is None


async def test_a_list_with_no_search_is_as_before() -> None:
    rows = [host(i, [f"h{i}.example.com"]) for i in range(1, 8)]
    output, _ = await search(rows, None, limit=3)
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (7, 3, True)
    assert "searched" not in data


async def test_a_search_with_unread_rows_can_still_be_read_on() -> None:
    rows = [
        host(i, [f"tv{i}.example.com" if i <= 60 else f"h{i}.example.com"]) for i in range(1, 2_101)
    ]
    found, _ = await search(rows, "tv", limit=5)
    assert (found.model_dump()["total"], found.model_dump()["unread"]) == (60, 100)
    assert found.resume_offset(HostsInput(search="tv", limit=5)) == 5


async def test_a_search_with_no_match_says_so_and_how_many_hosts_were_searched() -> None:
    output, _ = await search(ROWS, NOWHERE)
    assert output.text().splitlines() == ["npm main: no proxy host matches the search (3 searched)"]
    assert output.model_dump()["hosts_searched"] == 3
    assert NOWHERE not in output.text() + output.model_dump_json()


async def test_the_hosts_searched_are_the_hosts_read_and_no_search_says_nothing_of_them() -> None:
    rows = [host(i, [f"h{i}.example.com"]) for i in range(1, 2_101)]
    output, _ = await search(rows, NOWHERE)
    assert output.model_dump()["hosts_searched"] == 2_000
    found, _ = await search(rows, "h7.example")
    assert found.model_dump()["hosts_searched"] == 2_000
    assert found.text().splitlines()[0] == "npm main: 1 of 1 proxy hosts"
    plain, _ = await search(rows, None)
    assert "hosts_searched" not in plain.model_dump()


async def test_a_list_with_no_host_and_no_search_is_as_before() -> None:
    output, _ = await search([], None)
    assert output.text() == "npm main: 0 of 0 proxy hosts"


@pytest.mark.parametrize("page", [{}, {"offset": 3}, {"limit": 1}, {"offset": 3, "limit": 1}])
@pytest.mark.parametrize(
    "guess",
    [
        "192.0.2.77",  # a hidden address, whole and in part
        "0.2.7",
        "fake-user-0000",  # a held user name
        "fake-held-secret",  # a held secret, in a domain name
        "fake-secret-upstream",  # held, in the upstream only
        "203.0",  # in an upstream's address
    ],
)
async def test_a_hidden_match_and_no_match_are_the_same_bytes_in_all_that_is_sent(
    guess: str, page: dict[str, int]
) -> None:
    rows: list[Any] = [
        host(1, ["192.0.2.77"]),
        host(2, ["fake-user-0000.example.com"]),
        host(3, ["fake-held-secret-0000.example.com"]),
        {**host(4, ["tv.example.com"]), "forward_host": "fake-secret-upstream-0000"},
        {**host(5, ["wiki.example.com"]), "forward_host": "203.0.113.5"},
        "a row that is none",
    ]
    held = HeldSecrets(
        ["fake-user-0000", "fake-held-secret-0000", "fake-secret-upstream-0000"],
        user_names=["fake-user-0000"],
    )

    async def sent(text: str) -> bytes:
        output, _ = await search(rows, text, **page)
        structured = output.model_dump(mode="json")
        note = page_note(output, HostsInput.model_validate({"search": text, **page}))
        block = result_text(output, structured, note)
        return (block + "\0" + json.dumps(structured)).encode()

    with holding(held):
        assert await sent(guess) == await sent(NOWHERE)
