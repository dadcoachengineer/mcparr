"""A credential in a form body (SABnzbd's ``apikey``): a kind declares it, the client adds it, no
tool code handles it, and it goes nowhere else (PRD rules R1 and R4)."""

from __future__ import annotations

import dataclasses

import httpx
import pytest

from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import (
    BodyKind,
    RequestList,
    RequestNotAllowed,
    RequestRule,
    build_request,
)
from mcparr.web.tools import rule_view

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8080"
KEY = "fake-api-key-0000"

LIST = RequestList(
    kind="fakesab",
    rules=(
        RequestRule(
            "queue",
            "POST",
            "/api",
            body=BodyKind.FORM,
            fixed_body={"mode": "queue", "output": "json"},
            free_body=frozenset({"limit"}),
            auth_body=True,
        ),
        RequestRule(
            "version",
            "POST",
            "/api",
            body=BodyKind.FORM,
            fixed_body={"mode": "version", "output": "json"},
        ),
    ),
    auth_body=frozenset({"apikey"}),
)


def form(fields: dict[str, str], query: str = "") -> httpx.Request:
    return httpx.Request(
        "POST",
        f"{BASE}/api{query}",
        content=str(httpx.QueryParams(fields)).encode(),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


def test_the_key_is_in_the_form_body_of_a_rule_that_takes_it_and_nowhere_else() -> None:
    request = build_request(LIST, "queue", BASE, body={"limit": 5}, auth={"apikey": KEY})
    assert request.url.query == b""
    assert KEY not in str(request.url)
    assert httpx.QueryParams(request.content.decode()) == httpx.QueryParams(
        {"mode": "queue", "output": "json", "limit": "5", "apikey": KEY}
    )
    assert LIST.match(request).name == "queue"


def test_a_key_a_rule_does_not_take_is_refused_when_matching_and_building() -> None:
    sent = form({"mode": "version", "output": "json", "apikey": KEY})
    with pytest.raises(RequestNotAllowed):
        LIST.match(sent)
    with pytest.raises(ValueError, match="does not take a credential"):
        build_request(LIST, "version", BASE, auth={"apikey": KEY})
    # And the same body without the key is the rule's own.
    assert LIST.match(form({"mode": "version", "output": "json"})).name == "version"


def test_the_key_is_optional_on_the_wire_so_an_instance_without_one_still_matches() -> None:
    assert LIST.match(form({"mode": "queue", "output": "json"})).name == "queue"
    assert build_request(LIST, "queue", BASE, auth={}).content == b"mode=queue&output=json"


@pytest.mark.parametrize(
    "fields",
    [
        {"mode": "queue", "output": "json", "apikey": KEY, "name": "x"},
        {"mode": "queue", "output": "json", "api_key": KEY},
        {"mode": "queue", "output": "json", "APIKEY": KEY},
        {"mode": "queue", "output": "xml", "apikey": KEY},
        {"mode": "delete", "output": "json", "apikey": KEY},
        {"output": "json", "apikey": KEY},
    ],
)
def test_nothing_else_is_taken_beside_the_key(fields: dict[str, str]) -> None:
    with pytest.raises(RequestNotAllowed):
        LIST.match(form(fields))


def test_the_key_twice_or_in_the_query_or_as_json_is_refused() -> None:
    body = f"mode=queue&output=json&apikey={KEY}&apikey=other".encode()
    twice = httpx.Request(
        "POST",
        f"{BASE}/api",
        content=body,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    with pytest.raises(RequestNotAllowed):
        LIST.match(twice)
    with pytest.raises(RequestNotAllowed):
        LIST.match(form({"mode": "queue", "output": "json"}, query=f"?apikey={KEY}"))
    as_json = httpx.Request(
        "POST",
        f"{BASE}/api",
        content=f'{{"mode":"queue","output":"json","apikey":"{KEY}"}}'.encode(),
        headers={"content-type": "application/json"},
    )
    with pytest.raises(RequestNotAllowed):
        LIST.match(as_json)


def test_a_tool_cannot_give_the_key_or_another_name_as_an_argument() -> None:
    with pytest.raises(ValueError, match="does not take"):
        build_request(LIST, "queue", BASE, body={"apikey": "stolen"})
    with pytest.raises(ValueError, match="does not take a credential"):
        build_request(LIST, "queue", BASE, auth={"password": KEY})


def test_a_list_cannot_reuse_the_credential_name_or_take_one_it_lacks() -> None:
    for kwargs in (
        {"fixed_body": {"apikey": "x"}},
        {"free_body": frozenset({"apikey"})},
    ):
        rule = RequestRule("r", "POST", "/a", body=BodyKind.FORM, **kwargs)
        with pytest.raises(ValueError, match="credential body key"):
            RequestList("k", (rule,), auth_body=frozenset({"apikey"}))
    with pytest.raises(ValueError, match="the list lacks"):
        RequestList("k", (RequestRule("r", "POST", "/a", body=BodyKind.FORM, auth_body=True),))
    for body in (BodyKind.JSON, BodyKind.NONE):
        with pytest.raises(ValueError, match="needs a form body"):
            RequestRule("r", "POST", "/a", body=body, auth_body=True)


def test_the_rule_view_shows_the_credential_field_only_on_a_rule_that_takes_it() -> None:
    queue = rule_view("fakesab", LIST.rule("queue"), frozenset(), LIST.auth_body)
    version = rule_view("fakesab", LIST.rule("version"), frozenset(), LIST.auth_body)
    assert queue["auth_body"] == ["apikey"]
    assert version["auth_body"] == []


# --- the client ----------------------------------------------------------------------------------


def client(sent: list[httpx.Request], **kwargs: object) -> ServiceClient:
    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"status": True})

    return ServiceClient(
        "main",
        BASE,
        LIST,
        transport=httpx.MockTransport(answer),
        **kwargs,  # type: ignore[arg-type]
    )


async def test_the_client_adds_the_key_to_a_rule_that_takes_it_and_to_no_other() -> None:
    sent: list[httpx.Request] = []
    c = client(sent, body_credentials={"apikey": KEY})
    await c.send("queue", body={"limit": 2})
    await c.send("version")
    await c.aclose()
    assert httpx.QueryParams(sent[0].content.decode())["apikey"] == KEY
    assert httpx.QueryParams(sent[0].content.decode())["limit"] == "2"
    assert sent[1].content == b"mode=version&output=json"
    assert all(KEY not in str(r.url) and not r.url.query for r in sent)
    assert all("apikey" not in r.headers for r in sent)


async def test_a_client_with_no_key_sends_the_rule_as_it_is() -> None:
    sent: list[httpx.Request] = []
    c = client(sent)
    await c.send("queue")
    await c.aclose()
    assert sent[0].content == b"mode=queue&output=json"


async def test_a_name_the_list_does_not_declare_is_never_sent() -> None:
    sent: list[httpx.Request] = []
    c = client(sent, body_credentials={"apikey": KEY, "password": "other"})
    with pytest.raises(ValueError, match="does not take a credential"):
        await c.send("queue")
    await c.aclose()
    assert sent == []


def test_the_list_keeps_its_credential_names_when_narrowed() -> None:
    narrowed = dataclasses.replace(LIST, rules=(LIST.rule("queue"),))
    assert narrowed.auth_body == frozenset({"apikey"})
    assert narrowed.match(form({"mode": "queue", "output": "json", "apikey": KEY})).name == "queue"
