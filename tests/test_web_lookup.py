"""The Lookup page (#333, 4h): what a numbered marker stands for.

The bar, in the owner's words: a credential is never stored or shown (also not a login, nor a user
name that is also held as a credential); only a person logged in sees the page and the MCP bearer
token never reaches it; the numbers are in memory only, with limits; a marker is found typed or
pasted, with or without brackets, in a sentence; an unknown number says why.

Most tests call a real tool of a fake kind through ``McpService._call_tool`` and read the page
through the whole port; one runs a real server process with two MCP sessions.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import socket
import subprocess
import sys
import time
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import Any

import httpx
import markers_service as ms
import pytest
import yaml

from mcparr.cli import tool_names, web_state
from mcparr.credentials import new_mcp_token, open_credential_file, save_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.masking_policy import capabilities
from mcparr.runtime import load_runtime
from mcparr.safety import markers
from mcparr.safety.masker import Category, Literal
from mcparr.service import McpService
from mcparr.web import auth, lookup
from mcparr.web.api import SESSION_COOKIE, WebState, build_api

pytestmark = pytest.mark.anyio

TESTS = Path(__file__).parent
ORIGIN = "http://localhost:9797"
PASSWORD = "fake-password-0000"

# One value of every numbered kind, declared as the fake kind declares them.
VALUES = {
    "IP": ("192.0.2.7", None),
    "HOST": ("nas.example", Category.ADDRESS),
    "EMAIL": ("pat@example.com", Category.EMAIL),
    "USER": ("alice", Category.USER_NAME),
    "TRACKER": ("Example Tracker", Category.TRACKER_NAME),
    "NAME": ("Pat Example", Category.DISPLAY_NAME),
    "DEVICE": ("Example Living Room TV", Category.DEVICE_NAME),
}
KEPT = {
    "IP": "192.0.2.7",
    "HOST": "nas.example",
    "EMAIL": "pat@example.com",
    "USER": "alice",
    "TRACKER": "Example Tracker",
    "NAME": "Pat Example",
    "DEVICE": "Example Living Room TV",
}


def case_of(kinds: Collection[str] = tuple(VALUES)) -> ms.Case:
    return ms.Case(
        texts=[f"{VALUES[k][0]} is up" for k in kinds],
        declared=[Literal(VALUES[k][0], cat) for k in kinds if (cat := VALUES[k][1]) is not None],
    )


class Lab:
    """A fake kind's service and the interface in front of it, in one data directory."""

    def __init__(
        self, data_dir: Path, masking: dict[str, str] | None = None, table_cap: int | None = None
    ) -> None:
        config: dict[str, Any] = {
            "server": {"http_transport": {"enabled": True}},
            "instances": [{"kind": ms.KIND, "name": "main"}],
        }
        if masking is not None:
            config["masking"] = {"services": {ms.KIND: masking}}
        (data_dir / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        self.data_dir = data_dir
        self.token, credentials = new_mcp_token(open_credential_file(data_dir, create=True))
        save_credential_file(data_dir, credentials)
        runtime = load_runtime(
            data_dir,
            kinds={k: v.schema for k, v in ms.KINDS.items()},
            tools=tool_names(ms.KINDS),
            env={},
            masking=capabilities(ms.KINDS),
        )
        self.db = Database(data_dir / "mcparr.db")
        self.health = Health()
        self.service = McpService(runtime=runtime, kinds=ms.KINDS, db=self.db, health=self.health)
        if table_cap is not None:
            self.service.markers = markers.Table(cap=table_cap)
        self.state = WebState(
            db=self.db,
            data_dir=data_dir,
            health=self.health,
            markers=lambda: self.service.markers,
            credentials=self.service.held_credentials,
            kinds=ms.KINDS,
            tools=tool_names(ms.KINDS),
        )
        self.app = HttpApp(self.service.server, lambda: runtime, build_api(self.state))
        auth.create_admin(self.db, data_dir, "admin", PASSWORD)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://localhost:9797",
            headers={"origin": ORIGIN},
        )

    async def call(self, case: ms.Case) -> str:
        """What the assistant reads: the result's text and structured content, joined."""
        result = await ms.call(self.service, case)
        return json.dumps(result.structured_content) + "\n" + ms.text_of(result)


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


async def signed_in(c: httpx.AsyncClient) -> dict[str, str]:
    """Log in; the headers a change needs."""
    response = await c.post("/api/v1/login", json={"username": "admin", "password": PASSWORD})
    assert response.status_code == 200
    return {"x-csrf-token": response.json()["csrf_token"]}


async def ask(c: httpx.AsyncClient, headers: dict[str, str], text: str) -> dict[str, Any]:
    response = await c.post("/api/v1/lookup", json={"text": text}, headers=headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def markers_in(text: str) -> list[str]:
    """The numbered markers of ``text``, each once, in order."""
    return list(dict.fromkeys(m.group(0) for m in markers.MARKER.finditer(text)))


# --- reading a question ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed",
    [
        "[REDACTED-IP-3]",
        "REDACTED-IP-3",
        "[redacted-ip-3]",
        "  [REDACTED-IP-3]  ",
        "IP-3",
        "ip 3",
        "ip3",
        "[IP-3]",
        "[REDACTED-IP-3] refuses connections",
        "The assistant said that [REDACTED-IP-3] refuses connections on 8989.",
        "[REDACTED-IP-3].",
        "(see [REDACTED-IP-3], again)",
        "[RED\u200bACTED-IP-3]",  # a zero-width space from a chat client
        "[REDACTED\u2011IP\u20113]",  # non-breaking hyphens
        "[REDACTED\u2013IP\u20133]",  # en dashes
        "\uff3bREDACTED-IP-3\uff3d",  # full-width brackets
        "[REDACTED_IP_3]",
        "[REDACTED IP 3]",
        "[ REDACTED-IP-3 ]",
        "line one\n[REDACTED-IP-3]\nline three",
    ],
)
def test_a_marker_is_found_as_it_is_typed_or_pasted(typed: str) -> None:
    assert lookup.read(typed).markers == (("IP", 3),)


def test_each_kind_is_found_and_a_marker_said_twice_is_asked_once() -> None:
    text = " ".join(f"[REDACTED-{k}-{n}]" for n, k in enumerate(markers.KINDS, 1))
    parsed = lookup.read(f"{text} [REDACTED-IP-1] and again [redacted-ip-1]")
    assert parsed.markers == tuple((k, n) for n, k in enumerate(markers.KINDS, 1))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "hello",
        "the IP is 192.0.2.7",
        "user 3 times",  # a kind and a number inside a sentence is not a marker
        "[REDACTED]",
        "[REDACTED-IP]",
        "[REDACTED-IP-]",
        "[REDACTED-IP-x]",
        "[REDACTED-FILE-3]",
        "[REDACTED-IP-1234567890]",  # more digits than a number can have
        "[REDACTED-IP~0123abcd]",
    ],
)
def test_text_that_holds_no_numbered_marker_gives_none(text: str) -> None:
    assert lookup.read(text).markers == ()


def test_a_plain_marker_and_the_form_inside_a_call_are_told_apart() -> None:
    assert lookup.read("[REDACTED-IP]").plain is True
    assert lookup.read("[REDACTED]").plain is True
    assert lookup.read("[REDACTED-IP~0123abcd]").internal is True
    assert lookup.read("[REDACTED-IP-3]").plain is False


def test_a_question_looks_up_at_most_twenty_markers_and_says_how_many_it_left_out() -> None:
    text = " ".join(f"[REDACTED-IP-{n}]" for n in range(1, 26))
    parsed = lookup.read(text)
    assert len(parsed.markers) == lookup.MAX_MARKERS == 20
    assert parsed.more == 5


# --- a value of every kind, with the setting on mask and on show --------------------------------


async def test_a_value_of_every_kind_is_found_by_its_marker_when_the_setting_masks_it(
    tmp_path: Path,
) -> None:
    lab = Lab(tmp_path, {"tracker_name": "mask", "display_name": "mask"})
    read = await lab.call(case_of())
    found = markers_in(read)
    assert sorted({m.split("-")[1] for m in found}) == sorted(markers.KINDS)
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, read.replace("\n", " "))
    by_kind = {r["kind"]: r for r in answer["results"]}
    assert set(by_kind) == set(markers.KINDS)
    for kind, result in by_kind.items():
        assert result["status"] == "found", kind
        assert result["value"] == KEPT[kind]
        assert result["services"] == [ms.KIND]
        assert result["given_by"] == result["last_seen_by"] == "fakenum_read"
        assert result["marker"] in found
        assert 0 < time.time() - result["given_at"] < 60


async def test_a_value_of_every_kind_is_in_no_number_when_the_setting_shows_it(
    tmp_path: Path,
) -> None:
    shown = {
        k: "show"
        for k in ("address", "email", "user_name", "tracker_name", "display_name", "device_name")
    }
    lab = Lab(tmp_path, shown)
    read = await lab.call(case_of())
    assert markers_in(read) == []
    for kind, (value, _) in VALUES.items():
        assert value in read, kind
    assert lab.service.markers.sizes() == dict.fromkeys(markers.KINDS, 0)
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, "[REDACTED-IP-1] [REDACTED-NAME-1]")
    assert [r["status"] for r in answer["results"]] == ["never", "never"]
    assert "192.0.2.7" not in json.dumps(answer)


async def test_the_default_settings_number_what_they_mask_and_not_what_they_show(
    lab: Lab,
) -> None:
    read = await lab.call(case_of())
    kinds = {m.split("-")[1] for m in markers_in(read)}
    # tracker and person names are shown by default: no number, and nothing to look up. A
    # device's name is hidden by default, and has a number.
    assert kinds == {"IP", "HOST", "EMAIL", "USER", "DEVICE"}
    assert "Example Tracker" in read
    assert "Pat Example" in read
    assert "Example Living Room TV" not in read


# --- a credential is never stored and never shown -----------------------------------------------


async def test_a_user_name_that_is_also_a_credential_gets_no_number_and_is_never_shown(
    lab: Lab,
) -> None:
    case = ms.Case(
        texts=["alice and carol"],
        declared=[
            Literal("alice", Category.USER_NAME),
            Literal("alice", Category.CREDENTIAL),
            Literal("carol", Category.USER_NAME),
        ],
    )
    read = await lab.call(case)
    assert "alice" not in read
    assert markers_in(read) == ["[REDACTED-USER-1]"]
    assert [e.value for e in lab.service.markers._entries["USER"].values()] == ["carol"]


async def test_a_value_that_becomes_a_credential_is_forgotten_when_a_person_looks(
    lab: Lab,
) -> None:
    await lab.call(case_of(["USER", "IP", "HOST", "EMAIL"]))
    async with lab.client() as c:
        headers = await signed_in(c)
        question = "[REDACTED-USER-1] [REDACTED-IP-1] [REDACTED-HOST-1]"
        before = await ask(c, headers, question)
        assert [r["status"] for r in before["results"]] == ["found"] * 3
        # The table is not told (no reload ran): the page checks again on its own.
        lab.state.credentials = lambda: ["ALICE", "192.000.002.007"]
        after = await ask(c, headers, question)
        lab.state.credentials = lambda: []
        later = await ask(c, headers, question)
    assert [r["status"] for r in after["results"]] == ["gone", "gone", "found"]
    assert all("value" not in r for r in after["results"] if r["status"] == "gone")
    dumped = json.dumps(after).lower()
    assert "alice" not in dumped
    assert "192.0.2.7" not in dumped
    # Forgotten for good: a credential that is let go does not bring the entry back.
    assert [r["status"] for r in later["results"]] == ["gone", "gone", "found"]


async def test_a_value_that_holds_a_credential_or_a_short_one_as_a_word_is_forgotten(
    lab: Lab,
) -> None:
    table = lab.service.markers
    host = table.number("HOST", "supersecret1.nas.example", ["fakenum"])
    name = table.number("NAME", "pat example", ["fakenum"])
    other = table.number("NAME", "patricia", ["fakenum"])
    async with lab.client() as c:
        headers = await signed_in(c)
        lab.state.credentials = lambda: ["SuperSecret1", "pat"]
        answer = await ask(c, headers, f"[REDACTED-HOST-{host}] [REDACTED-NAME-{name}]")
        second = await ask(c, headers, f"[REDACTED-NAME-{other}]")
    # 4 or more characters anywhere, a shorter one as a word: "pat" is a word of "pat example"
    # and not of "patricia".
    assert [r["status"] for r in answer["results"]] == ["gone", "gone"]
    assert second["results"][0]["status"] == "found"
    assert "supersecret1" not in json.dumps(answer).lower()


async def test_a_credential_the_service_holds_ends_a_number_at_the_next_hold(lab: Lab) -> None:
    await lab.call(case_of(["USER"]))
    assert lab.service.markers.lookup("USER", 1) is not None
    lab.service.hold_tested("main", ["ALICE-login"])  # not equal: stays
    assert lab.service.markers.lookup("USER", 1) is not None
    lab.service.hold_tested("main", ["Alice"])
    assert lab.service.markers.lookup("USER", 1) is None


# --- only a person logged in; the bearer token never reaches it ---------------------------------


def bearer_forms(token: str) -> list[dict[str, str]]:
    basic = base64.b64encode(f"admin:{token}".encode()).decode()
    return [
        {"authorization": f"Bearer {token}"},
        {"authorization": f"bearer {token}"},
        {"authorization": f"BEARER {token}"},
        {"authorization": f"Bearer  {token}"},
        {"authorization": token},
        {"authorization": f"Basic {basic}"},
        {"authorization": f"Token {token}"},
        {"x-api-key": token},
        {"x-csrf-token": token},
        {"cookie": f"{SESSION_COOKIE}={token}"},
        {"cookie": f"Authorization=Bearer {token}"},
        {"authorization": f"Bearer {token}", "x-forwarded-authorization": f"Bearer {token}"},
    ]


async def test_no_route_of_the_page_answers_without_a_session_or_with_the_bearer_token(
    lab: Lab,
) -> None:
    await lab.call(case_of())
    forms = [{}, *bearer_forms(lab.token)]
    seen: list[tuple[str, int]] = []
    async with lab.client() as c:
        for extra in forms:
            for method, path, body in [
                ("GET", "/api/v1/lookup", None),
                ("POST", "/api/v1/lookup", {"text": "[REDACTED-IP-1]"}),
                ("POST", "/api/v1/lookup", {"text": "[REDACTED-USER-1]"}),
                ("GET", "/api/v1/lookup?text=[REDACTED-IP-1]", None),
            ]:
                response = await c.request(method, path, json=body, headers=extra)
                seen.append((f"{method} {path} {sorted(extra)}", response.status_code))
                assert "192.0.2.7" not in response.text
                assert "alice" not in response.text
                assert "nas.example" not in response.text
    assert [s for s in seen if s[1] != 401] == []
    assert len(seen) == len(forms) * 4


async def test_the_bearer_token_adds_nothing_to_a_session_and_takes_nothing_from_it(
    lab: Lab,
) -> None:
    await lab.call(case_of(["IP"]))
    async with lab.client() as c:
        headers = await signed_in(c)
        for extra in bearer_forms(lab.token)[:3]:
            answer = await c.post(
                "/api/v1/lookup", json={"text": "IP-1"}, headers={**headers, **extra}
            )
            assert answer.status_code == 200
            assert answer.json()["results"][0]["value"] == "192.0.2.7"
        await c.post("/api/v1/logout", headers=headers)
        assert (
            await c.post("/api/v1/lookup", json={"text": "IP-1"}, headers=headers)
        ).status_code == 401


async def test_the_mcp_endpoint_has_no_tool_that_returns_a_value_of_the_table(lab: Lab) -> None:
    names = {spec.name for spec in lab.service.offered()} - {"stack_health"}
    assert names == {"fakenum_read"}
    assert not any("lookup" in n or "marker" in n for n in names)


async def test_a_change_needs_the_csrf_token_and_an_origin(lab: Lab) -> None:
    await lab.call(case_of(["IP"]))
    async with lab.client() as c:
        headers = await signed_in(c)
        no_csrf = await c.post("/api/v1/lookup", json={"text": "IP-1"})
        wrong = await c.post("/api/v1/lookup", json={"text": "IP-1"}, headers={"x-csrf-token": "x"})
        no_origin = await c.post(
            "/api/v1/lookup", json={"text": "IP-1"}, headers={**headers, "origin": ""}
        )
        no_origin_at_all = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=lab.app), base_url="http://localhost:9797"
        )
        async with no_origin_at_all as bare:
            bare.cookies.update(c.cookies)
            missing = await bare.post("/api/v1/lookup", json={"text": "IP-1"}, headers=headers)
    assert (no_csrf.status_code, wrong.status_code, missing.status_code) == (403, 403, 403)
    assert no_origin.status_code in (200, 403)
    for response in (no_csrf, wrong, missing):
        assert "192.0.2.7" not in response.text


# --- the question: what is refused, and what an error says --------------------------------------


async def test_a_refusal_never_repeats_the_question(lab: Lab) -> None:
    await lab.call(case_of(["IP"]))
    secret = "hunter2-0192.0.2.7"
    async with lab.client() as c:
        headers = await signed_in(c)
        refused = [
            await c.post("/api/v1/lookup", json={"text": secret * 3000}, headers=headers),
            await c.post("/api/v1/lookup", json={"text": 5, "also": secret}, headers=headers),
            await c.post("/api/v1/lookup", json={"words": secret}, headers=headers),
            await c.post("/api/v1/lookup", content=secret, headers=headers),
            await c.post(
                "/api/v1/lookup",
                content=json.dumps({"text": secret}),
                headers={**headers, "content-type": "text/plain"},
            ),
            await c.post("/api/v1/lookup", json=[secret], headers=headers),
        ]
    assert [r.status_code for r in refused] == [400, 400, 400, 415, 415, 400]
    assert all(secret not in r.text for r in refused)


async def test_a_question_of_the_largest_size_is_answered(lab: Lab) -> None:
    async with lab.client() as c:
        headers = await signed_in(c)
        text = "[REDACTED-IP-1] " + "x" * (lookup.MAX_TEXT - 16)
        answer = await ask(c, headers, text)
        assert answer["results"][0]["status"] == "never"
        too_long = await c.post("/api/v1/lookup", json={"text": text + "x"}, headers=headers)
    assert too_long.status_code == 400


async def test_an_empty_table_and_a_process_with_no_numbers_say_so(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    lab.state.markers = lambda: None
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, "[REDACTED-IP-1]")
        page = (await c.get("/api/v1/lookup")).json()
    assert answer["available"] is False
    assert answer["results"] == []
    assert page["available"] is False
    assert page["started_at"] is None


# --- why a number is not known: never given, forgotten, a restart ------------------------------


async def test_a_number_never_given_a_number_forgotten_and_a_restart_each_say_why(
    tmp_path: Path,
) -> None:
    lab = Lab(tmp_path, table_cap=2)
    table = lab.service.markers
    for last in (1, 2, 3):
        table.number("IP", f"192.0.2.{last}", ["fakenum"], "fakenum_read")
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(
            c, headers, "[REDACTED-IP-1] [REDACTED-IP-2] [REDACTED-IP-9] [REDACTED-HOST-1]"
        )
        statuses = {r["marker"]: r["status"] for r in answer["results"]}
        assert statuses == {
            "[REDACTED-IP-1]": "gone",  # given by this run, pushed out of a table of two
            "[REDACTED-IP-2]": "found",
            "[REDACTED-IP-9]": "never",
            "[REDACTED-HOST-1]": "never",
        }
        assert answer["given"]["IP"] == 3
        assert answer["limits"]["per_kind"] == markers.TABLE_CAP
        # A restart: a new table. The number 2 is not known, and the page says since when.
        before = answer["started_at"]
        lab.service.markers = markers.Table(started=before + 100)
        after = await ask(c, headers, "[REDACTED-IP-2]")
    assert after["results"][0]["status"] == "never"
    assert after["started_at"] == before + 100


async def test_the_page_reads_the_table_a_reload_builds_and_not_the_old_one(tmp_path: Path) -> None:
    """A reload that cannot clean the table builds a new one, whose numbers go on. The page
    asks the service for its table at each request: a number of the old table, shown as it was,
    would be a number of nobody."""
    lab = Lab(tmp_path)
    built = web_state(lab.service, lab.db, tmp_path, lab.health, ms.KINDS, {})
    old = lab.service.markers
    assert built.markers() is old
    assert old.number("IP", "192.0.2.9", ["fakenum"]) == 1
    async with lab.client() as c:
        headers = await signed_in(c)
        before = await ask(c, headers, "[REDACTED-IP-1]")
        assert before["results"][0]["status"] == "found"
        assert before["results"][0]["value"] == "192.0.2.9"
        lab.service._stop_numbering()
        lab.service._hold_for_log()
        assert lab.service.markers is not old
        assert built.markers() is lab.service.markers
        after = await ask(c, headers, "[REDACTED-IP-1]")
    assert after["results"][0]["status"] == "before"
    assert "value" not in after["results"][0]
    assert after["counts"]["IP"] == 0
    assert after["given"]["IP"] == 1


async def test_a_save_that_applies_at_once_and_builds_a_new_table_is_read_by_the_page(
    tmp_path: Path,
) -> None:
    """A save asks the reloader to apply it before it answers, and a reload that cannot clean the
    table builds a new one (#408). The page reads the table the service has when it is asked, so a
    number of the old table is never shown as a value after the save (#333)."""
    lab = Lab(tmp_path)
    old = lab.service.markers
    assert old.number("IP", "192.0.2.9", ["fakenum"]) == 1

    async def apply(seconds: float) -> bool:
        lab.service._stop_numbering()
        lab.service._hold_for_log()
        return True

    lab.state.apply = apply
    async with lab.client() as c:
        headers = await signed_in(c)
        assert (await ask(c, headers, "[REDACTED-IP-1]"))["results"][0]["status"] == "found"
        url = "/api/v1/settings/masking"
        current = (await c.get(url)).json()
        saved = await c.put(
            url,
            json={"revision": current["revision"], "services": {ms.KIND: {"address": "show"}}},
            headers=headers,
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["applied"] is True
        assert lab.service.markers is not old
        after = await ask(c, headers, "[REDACTED-IP-1]")
    assert after["results"][0]["status"] == "before"  # a number of the table before, not shown
    assert "value" not in after["results"][0]


async def test_a_number_pushed_out_is_never_given_to_another_value(tmp_path: Path) -> None:
    lab = Lab(tmp_path, table_cap=2)
    table = lab.service.markers
    first = table.number("IP", "192.0.2.1", ["fakenum"])
    table.number("IP", "192.0.2.2", ["fakenum"])
    table.number("IP", "192.0.2.3", ["fakenum"])
    again = table.number("IP", "192.0.2.1", ["fakenum"])
    assert again not in (first, 2, 3)
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, f"[REDACTED-IP-{first}]")
    assert answer["results"][0]["status"] == "gone"
    assert "value" not in answer["results"][0]


async def test_a_value_longer_than_the_limit_is_not_stored(lab: Lab) -> None:
    long_host = "h" * 330 + ".example"
    case = ms.Case(texts=[long_host], declared=[Literal(long_host, Category.ADDRESS)])
    read = await lab.call(case)
    assert markers_in(read) == []
    assert lab.service.markers.sizes()["HOST"] == 0


# --- two sessions, two values --------------------------------------------------------------------


async def test_two_values_with_one_number_in_two_chats_show_when_and_by_which_tool(
    lab: Lab,
) -> None:
    clock = [1_000.0]
    lab.service.markers = markers.Table(clock=lambda: clock[0], started=1_000.0)
    clock[0] = 1_100.0
    await lab.call(ms.Case(texts=["192.0.2.1 192.0.2.2"]))
    clock[0] = 1_900.0
    await lab.call(ms.Case(texts=["192.0.2.2 192.0.2.3"]))
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, "[REDACTED-IP-1] [REDACTED-IP-2] [REDACTED-IP-3]")
    one, two, three = answer["results"]
    # A number is one value for the whole run, whichever chat asks.
    assert [one["value"], two["value"], three["value"]] == ["192.0.2.1", "192.0.2.2", "192.0.2.3"]
    assert (two["given_at"], two["last_seen"]) == (1_100.0, 1_900.0)
    assert (three["given_at"], three["last_seen"]) == (1_900.0, 1_900.0)
    assert one["last_seen"] == 1_100.0
    assert two["given_by"] == two["last_seen_by"] == "fakenum_read"
    assert answer["started_at"] == 1_000.0


# --- memory only; nothing leaves it -----------------------------------------------------------


async def test_a_value_is_in_no_file_no_database_row_no_log_line_no_activity_and_no_later_result(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    lab = Lab(tmp_path, {"tracker_name": "mask", "display_name": "mask"})
    caplog.set_level(logging.DEBUG)
    read = await lab.call(case_of())
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, read.replace("\n", " "))
        await c.post("/api/v1/lookup", json={"text": "x" * 2001}, headers=headers)
        await c.get("/api/v1/activity", headers=headers)
        await c.get("/api/v1/system/logs", headers=headers)
    values = [r["value"] for r in answer["results"]]
    assert len(values) == 7
    assert all(v not in read.lower() for v in values)
    haystacks = [caplog.text.lower(), repr(lab.service.markers).lower(), repr(lab.state).lower()]
    for entry in lab.db.recent_activity():
        haystacks.append(repr(entry).lower())
    for path in tmp_path.rglob("*"):
        if path.is_file():
            haystacks.append(path.read_bytes().decode("latin-1").lower())
    haystacks.append(" ".join(m.message for m in lab.health.messages()).lower())
    for value in values:
        for hay in haystacks:
            assert value not in hay, value
    # What the database holds of a call is its masked arguments and counts, no value.
    with lab.db._connect() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        dump = " ".join(
            str(row)
            for table in tables
            for row in conn.execute(f'SELECT * FROM "{table}"')  # noqa: S608 - the tables' names
        )
    assert not any(v in dump.lower() for v in values)
    # A second call reads the same plain markers and still not a value.
    again = (await lab.call(case_of())).lower()
    assert not any(v in again for v in values)


def test_a_table_is_never_written_by_the_page_and_the_page_holds_no_copy_of_it() -> None:
    source = Path(lookup.__file__).read_text(encoding="utf-8")
    for word in ("open(", ".write", "sqlite", "pickle", "json.dump", "logging", "print("):
        assert word not in source, word
    entry = markers.Table().find("IP", 1)
    assert entry is None


def test_what_the_table_hands_out_is_a_copy() -> None:
    table = markers.Table()
    number = table.number("USER", "alice", ["svc"], "tool")
    found = table.find("USER", number)
    assert found is not None
    found.services.add("changed")
    found.value = "changed"
    again = table.find("USER", number)
    assert again is not None
    assert again.value == "alice"
    assert again.services == {"svc"}
    assert (again.given_by, again.seen_by) == ("tool", "tool")
    assert repr(again) == f"Entry(number={number})"


# --- fuzz: no answer ever holds a credential -----------------------------------------------------


async def test_no_answer_holds_a_credential_whatever_is_asked_and_held(lab: Lab) -> None:
    rng = random.Random(7)  # noqa: S311 - test data
    pool = [
        "nas.example",
        "alice",
        "pat@example.com",
        "192.0.2.7",
        "Example Tracker",
        "Pat Example",
    ]
    async with lab.client() as c:
        headers = await signed_in(c)
        for _ in range(60):
            table = lab.service.markers = markers.Table()
            numbers = [
                ("HOST", table.number("HOST", "nas.example", ["fakenum"])),
                ("USER", table.number("USER", "alice", ["fakenum"])),
                ("EMAIL", table.number("EMAIL", "pat@example.com", ["fakenum"])),
                ("IP", table.number("IP", "192.0.2.7", ["fakenum"])),
                ("TRACKER", table.number("TRACKER", "example tracker", ["fakenum"])),
                ("NAME", table.number("NAME", "pat example", ["fakenum"])),
            ]
            held = rng.sample(pool, rng.randint(1, 3))
            spelled = [rng.choice([v, v.upper(), v.lower()]) for v in held]
            lab.state.credentials = spelled.copy
            question = " ".join(f"[REDACTED-{k}-{n}]" for k, n in rng.sample(numbers, 4))
            answer = await ask(c, headers, question)
            dumped = json.dumps(answer).lower()
            for secret in held:
                assert secret.lower() not in dumped, (secret, question)


# --- a real server process, two MCP sessions -------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[str, Path, str]]:
    """A server process of the fake kind: its URL, its data directory and the MCP token."""
    port = _free_port()
    config = {
        "server": {
            "bind": "127.0.0.1",
            "port": port,
            "allowed_hosts": ["127.0.0.1"],
            "allowed_origins": [f"http://127.0.0.1:{port}"],
            "http_transport": {"enabled": True},
        },
        "instances": [{"kind": ms.KIND, "name": "main"}],
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    token, credentials = new_mcp_token(open_credential_file(tmp_path, create=True))
    save_credential_file(tmp_path, credentials)
    auth.create_admin(Database(tmp_path / "mcparr.db"), tmp_path, "admin", PASSWORD)
    (tmp_path / "case.json").write_text(json.dumps({"texts": [], "declared": []}), encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, str(TESTS / "markers_server.py"), str(tmp_path)],
        env={**os.environ, "PYTHONPATH": f"{TESTS}:{os.environ.get('PYTHONPATH', '')}"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if process.poll() is not None:
                    raise AssertionError(
                        process.stderr.read().decode() if process.stderr else ""
                    ) from None
                time.sleep(0.1)
        yield f"http://127.0.0.1:{port}", tmp_path, token
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover - a server that does not stop
            process.kill()
        if process.stderr:
            process.stderr.close()


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "chat", "version": "1"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


class Session:
    """One assistant's MCP session over HTTP, as a client opens it."""

    def __init__(self, base: str, token: str) -> None:
        self.client = httpx.AsyncClient(base_url=base, timeout=30)
        self.headers = {**MCP_HEADERS, "authorization": f"Bearer {token}"}

    async def open(self) -> None:
        started = await self.client.post("/mcp", json=INITIALIZE, headers=self.headers)
        assert started.status_code == 200, started.text
        self.headers["mcp-session-id"] = started.headers["mcp-session-id"]
        sent = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert (await self.client.post("/mcp", json=sent, headers=self.headers)).status_code == 202

    async def read(self) -> str:
        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "fakenum_read", "arguments": {}},
        }
        response = await self.client.post("/mcp", json=call, headers=self.headers)
        assert response.status_code == 200, response.text
        return response.text


async def test_a_real_server_gives_two_mcp_sessions_one_number_for_a_value_and_the_page_knows_it(
    server: tuple[str, Path, str],
) -> None:
    base, data_dir, token = server
    case = data_dir / "case.json"

    def set_case(texts: list[str], declared: list[tuple[str, str]]) -> None:
        case.write_text(json.dumps({"texts": texts, "declared": declared}), encoding="utf-8")

    a, b = Session(base, token), Session(base, token)
    async with a.client, b.client:
        await a.open()
        await b.open()
        set_case(
            ["db 192.0.2.1 and 192.0.2.2 for alice", "tracker Example Tracker"],
            [("alice", "user_name"), ("Example Tracker", "tracker_name")],
        )
        first = await a.read()
        set_case(["db 192.0.2.2 and 192.0.2.3 for alice"], [("alice", "user_name")])
        second = await b.read()
        for value in ("192.0.2.1", "192.0.2.2", "alice"):
            assert value not in first + second
        # the page, through the real socket, with a login
        async with httpx.AsyncClient(base_url=base, headers={"origin": base}, timeout=30) as web:
            logged = await web.post(
                "/api/v1/login", json={"username": "admin", "password": PASSWORD}
            )
            assert logged.status_code == 200
            h = {"x-csrf-token": logged.json()["csrf_token"]}
            answer = await ask(
                web,
                h,
                "[REDACTED-IP-1] [REDACTED-IP-2] [REDACTED-IP-3] [REDACTED-USER-1] [REDACTED-IP-4]",
            )
            got = {r["marker"]: r for r in answer["results"]}
            # session b's 192.0.2.2 is session a's number, and 192.0.2.3 is the next.
            assert got["[REDACTED-IP-1]"]["value"] == "192.0.2.1"
            assert got["[REDACTED-IP-2]"]["value"] == "192.0.2.2"
            assert got["[REDACTED-IP-3]"]["value"] == "192.0.2.3"
            assert got["[REDACTED-USER-1]"]["value"] == "alice"
            assert got["[REDACTED-IP-4]"]["status"] == "never"
            assert got["[REDACTED-IP-2]"]["given_by"] == "fakenum_read"
            assert got["[REDACTED-IP-2]"]["last_seen"] >= got["[REDACTED-IP-2]"]["given_at"]
            # the assistant's token opens nothing of the page, over the real socket too
            for extra in bearer_forms(token):
                assert (
                    await web.post("/api/v1/lookup", json={"text": "IP-1"}, headers=extra)
                ).status_code in (401, 403)
            fresh = httpx.AsyncClient(base_url=base, headers={"origin": base})
            async with fresh:
                for extra in bearer_forms(token):
                    response = await fresh.post(
                        "/api/v1/lookup", json={"text": "IP-1"}, headers=extra
                    )
                    assert response.status_code == 401
                    assert "192.0.2.1" not in response.text
    # nothing of a value reached the server's files or database
    for path in data_dir.rglob("*"):
        if path.is_file() and path.name != "case.json":
            raw = path.read_bytes().decode("latin-1")
            for value in ("192.0.2.1", "192.0.2.2", "192.0.2.3", "alice"):
                assert value not in raw, (path.name, value)
            assert "Example Tracker" not in raw, path.name


def test_an_empty_or_invisible_credential_withholds_nothing() -> None:
    assert lookup.holds_credential("USER", "alice", ["", "\u200b", "bob"]) is False
    assert lookup.holds_credential("USER", "alice", ["", "alice"]) is True


def test_the_table_forgets_one_number_and_no_other() -> None:
    table = markers.Table()
    one = table.number("IP", "192.0.2.1")
    two = table.number("IP", "192.0.2.2")
    assert table.forget("IP", one) is True
    assert table.forget("IP", one) is False
    assert table.forget("NOPE", one) is False
    assert table.find("IP", one) is None
    assert table.find("IP", two) is not None
    # forgotten for good: the value comes back under a number of its own
    assert table.number("IP", "192.0.2.1") == 3
    assert table.counter("IP") == 3


@pytest.mark.parametrize(
    ("written", "literal", "shown"),
    [
        ("Pat Example", "Pat Example", "Pat Example"),
        ("PAT%20EXAMPLE", "PAT EXAMPLE", "PAT EXAMPLE"),
        ("Pat&#32;Example", "Pat Example", "Pat Example"),
        ("Pat\u200b Example", "Pat Example", "Pat Example"),
        ("Pat <b>Example</b>", "Pat <b>Example</b>", "pat <b>example</b>"),  # never markup
    ],
)
async def test_a_value_is_shown_as_it_was_first_written_decoded_and_never_as_markup(
    lab: Lab, written: str, literal: str, shown: str
) -> None:
    await lab.call(
        ms.Case(texts=[f"{written} up"], declared=[Literal(literal, Category.USER_NAME)])
    )
    await lab.call(
        ms.Case(texts=["pat example up"], declared=[Literal("pat example", Category.USER_NAME)])
    )
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, "[REDACTED-USER-1]")
    assert answer["results"][0]["value"] == shown


async def test_an_address_and_a_host_keep_their_standard_and_written_forms(lab: Lab) -> None:
    case = ms.Case(
        texts=["192.000.002.007 and Nas.Example. up"],
        declared=[Literal("Nas.Example", Category.ADDRESS)],
    )
    await lab.call(case)
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, "[REDACTED-IP-1] [REDACTED-HOST-1]")
    assert [r["value"] for r in answer["results"]] == ["192.0.2.7", "Nas.Example"]


# --- a stranger's marker gets no answer: in a sentence only the exact form counts ---------------


@pytest.mark.parametrize(
    "stranger",
    [
        "(REDACTED-IP-1)",  # how the Finisher makes a stranger's marker read as text
        "REDACTED-IP-1",
        "REDACTED-IP-01",
        "[REDACTED-IP-01]",
        "[redacted-ip-1]",
        "[REDACTED_IP_1]",
        "IP-1",
        "ip 1",
        "\uff3bREDACTED-IP-1\uff3d",
        "[REDACTED\u2013IP\u20131]",
        "[RED\u200bACTED-IP-1]",
    ],
)
def test_in_a_sentence_a_form_that_is_not_ours_is_not_looked_up_and_is_said_to_be_foreign(
    stranger: str,
) -> None:
    parsed = lookup.read(f"torrent name: {stranger} and more words")
    assert parsed.markers == ()
    assert parsed.foreign is True
    # and beside a real one, only the real one counts
    both = lookup.read(f"[REDACTED-IP-2] and {stranger}")
    assert both.markers == (("IP", 2),)
    assert both.foreign is True


def test_a_sentence_with_only_the_exact_form_is_not_foreign() -> None:
    parsed = lookup.read("[REDACTED-IP-2] refuses [REDACTED-HOST-10] twice, [REDACTED-IP-2]")
    assert parsed.markers == (("IP", 2), ("HOST", 10))
    assert parsed.foreign is False


@pytest.mark.parametrize(
    "typed", ["IP-1 IP-2", "ip 1, ip 2", "[REDACTED-IP-1]\n[REDACTED-IP-2]", "IP-1;IP-2"]
)
def test_two_or_more_markers_alone_in_a_question_are_all_found(typed: str) -> None:
    parsed = lookup.read(typed)
    assert parsed.markers == (("IP", 1), ("IP", 2))
    assert parsed.foreign is False


@pytest.mark.parametrize("typed", ["xREDACTED-IP-3", "xIP-3", "IP-3x", "IP-03", "aREDACTED-IP-3"])
def test_a_marker_glued_to_letters_or_with_a_leading_zero_is_none(typed: str) -> None:
    assert lookup.read(typed).markers == ()


@pytest.mark.timing
def test_a_long_run_of_spaces_is_read_in_linear_time() -> None:
    for text in (
        "REDACTED" + " " * 31_000,
        "[" + " " * 31_000 + "REDACTED-IP",
        "IP" + " " * 31_000,
    ):
        began = time.perf_counter()
        lookup.read(text)
        assert time.perf_counter() - began < 0.5


async def test_a_long_paste_is_read_whole_up_to_the_limit_and_refused_above_it(lab: Lab) -> None:
    await lab.call(case_of(["IP"]))
    chat = "word " * 5_000 + "[REDACTED-IP-1] " + "word " * 1_000
    assert 20_000 < len(chat) < lookup.MAX_TEXT
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, chat)
        assert answer["results"][0]["value"] == "192.0.2.7"
        assert answer["limits"]["text"] == lookup.MAX_TEXT
        refused = await c.post(
            "/api/v1/lookup", json={"text": "x" * (lookup.MAX_TEXT + 1)}, headers=headers
        )
    assert refused.status_code == 400
    assert str(lookup.MAX_TEXT) in refused.json()["error"]


async def test_the_answer_says_when_a_sentence_held_a_foreign_form(lab: Lab) -> None:
    await lab.call(case_of(["IP"]))
    async with lab.client() as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, "name (REDACTED-IP-1) and REDACTED-IP-1")
    assert answer["results"] == []
    assert answer["foreign"] is True


# --- a missing check against the credentials fails closed ---------------------------------------


async def test_a_page_with_no_check_against_the_credentials_answers_nothing(lab: Lab) -> None:
    await lab.call(case_of(["IP"]))
    lab.state.credentials = None
    async with lab.client() as c:
        headers = await signed_in(c)
        response = await c.post("/api/v1/lookup", json={"text": "IP-1"}, headers=headers)
    assert response.status_code == 503
    assert "192.0.2.7" not in response.text


async def test_a_check_that_fails_closes_the_page_too(lab: Lab) -> None:
    await lab.call(case_of(["IP"]))

    def broken() -> list[str]:
        raise RuntimeError("192.0.2.7")

    lab.state.credentials = broken
    async with lab.client() as c:
        headers = await signed_in(c)
        response = await c.post("/api/v1/lookup", json={"text": "IP-1"}, headers=headers)
    assert response.status_code == 503
    assert "192.0.2.7" not in response.text


async def test_the_state_the_server_builds_checks_the_credentials_the_service_holds(
    lab: Lab,
) -> None:
    """Through ``cli.web_state``, which ``serve_http`` calls: a value that equals a credential
    held now is not shown, though the table was never told (the wiring, not the page's logic)."""
    from mcparr import cli

    state = cli.web_state(lab.service, lab.db, lab.data_dir, lab.health, ms.KINDS, {})
    assert state.credentials is not None
    assert (
        "web_state("
        in Path(cli.__file__).read_text(encoding="utf-8").split("async def serve_http")[1]
    )
    lab.service.hold_tested("main", ["Alice-Login"])
    lab.service.markers.number("USER", "alice-login", ["fakenum"])  # numbered after it was held
    app = HttpApp(lab.service.server, lambda: lab.service.runtime, build_api(state))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost:9797",
        headers={"origin": ORIGIN},
    ) as c:
        headers = await signed_in(c)
        answer = await ask(c, headers, "[REDACTED-USER-1]")
    assert answer["results"][0]["status"] == "gone"
    assert "alice-login" not in json.dumps(answer).lower()


# --- the value as first written: what the checks in written_form are for ------------------------


@pytest.mark.parametrize(
    ("kind", "key", "run", "shown"),
    [
        ("HOST", "nas.example", "Nas.Example.", "Nas.Example"),
        (
            "HOST",
            "nas.example",
            "Nas.Example:8080",
            "nas.example",
        ),  # not one plain value of the key
        ("HOST", "nas.example", "Other.Example", "nas.example"),
        ("USER", "pat\x85x", "PAT\x85X", "pat\x85x"),  # a control character
        ("USER", "pat <b>", "PAT <B>", "pat <b>"),  # markup
        ("USER", "pat & co", "PAT &amp; CO", "pat & co"),
        ("NAME", "pat example", "PAT%20EXAMPLE", "PAT EXAMPLE"),
        ("IP", "192.0.2.7", "192.000.002.007", "192.0.2.7"),
    ],
)
def test_the_written_form_is_one_plain_value_of_the_key_or_the_key(
    kind: str, key: str, run: str, shown: str
) -> None:
    assert markers.written_form(kind, key, run) == shown


def test_a_value_with_letters_of_another_script_is_marked() -> None:
    assert lookup.mixed_script("HOST", "p\u0430ypal.example") is True  # Cyrillic a
    assert lookup.mixed_script("NAME", "Pat \u0430bc") is True
    assert lookup.mixed_script("HOST", "nas.example") is False
    assert lookup.mixed_script("NAME", "\u041f\u0430\u0432\u0435\u043b") is False  # all Cyrillic
    assert lookup.mixed_script("HOST", "\u043f\u0430\u0432\u0435\u043b.example") is True
    assert lookup.mixed_script("NAME", "Jos\u00e9") is False


@pytest.mark.parametrize(
    "sentence", ["a zip 3 file", "the equip 5 unit", "hip-2 and chip 7", "USERS 4"]
)
def test_a_kind_word_inside_another_word_is_not_taken_for_a_foreign_marker(sentence: str) -> None:
    parsed = lookup.read(sentence)
    assert parsed.markers == ()
    assert parsed.foreign is False


@pytest.mark.parametrize(
    "typed", ["[REDACTED   -   IP   -   3]", "[  REDACTED-IP-3  ]", "ip\t\t3", "\n\n IP-3 \n"]
)
def test_runs_of_white_space_in_a_typed_marker_are_read_as_one(typed: str) -> None:
    assert lookup.read(typed).markers == (("IP", 3),)
