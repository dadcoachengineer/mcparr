"""An error that holds an app's text keeps every mark of it (R5), or leaves the details out and
says so (#651). Nothing is hidden less for it."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
from fake_transmission import PASSWORD, USER, FakeTransmission
from hypothesis import given
from hypothesis import strategies as st
from mcp import Client
from safety.hyp_gen import tuned
from test_transmission_service import serve

from mcparr.kinds.common import message as app_message
from mcparr.kinds.common import text as app_text
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.service import _error_result
from mcparr.writes.confirm import LEFT_OUT

MARK = re.compile(r"<<untrusted:[^<>]*>>|<</>>")
HELD = "fake-held-key-4444"
BROKEN = "Then: <<untrusted:sonarr.title>>Secret: x<</>>."
FIRST = "sonarr_set_monitored: Sonarr refused the change (HTTP 400). It was sent once."
HEADING = "Set monitored (sonarr_set_monitored) on instance main."
CHANGE = "Change: monitored from yes to no."
# Titles whose fenced form the masker takes the end mark of, and titles that it does not.
SWALLOWING = [
    "Secret: Example",
    "Secret: Invasion (2023)",
    "Password: Swordfish",
    "token=abc",
    "Cookie: A Love Story",
    "Set-Cookie: session=fake-cookie-0000",
    "Authorization: Bearer fake-bearer-0000",
    "X-Api-Key: fake-api-key-0000",
    "api_key=",
]
PLAIN = [
    "The Made-Up Lighthouse (2019)",
    "Tokyo Secrets",
    "Law & Order <UK>",
    "Am\u00e9lie \u2014 2001 [Director's Cut]",
    "Show http://example.com/?token=",
    "secret=<</>>",
    "<<untrusted:sonarr.title>>Secret: X<</>>",
    "Show 192.0.2.44",
    "password a<</>>",
    HELD,
    f"password={HELD}",
]


def failed(title: str, *, path: str | None = "Made Up (2019)") -> tuple[str, str]:
    """The text of a failed change about ``title``, as the change code builds it, and what of it
    stands for the title."""
    fenced = app_text("sonarr", "title", title) or "(no title)"
    target = fenced
    if path is not None:
        target = f"{fenced}, path ending {app_text('sonarr', 'path', path)}"
    return "\n".join([FIRST, HEADING, f"Target: {target}.", CHANGE]), fenced


def answered(message: str, held: HeldSecrets | None = None) -> str:
    result = _error_result(message, held or HeldSecrets([HELD]), "sonarr", tool=NAME)
    (content,) = result.content
    assert isinstance(content, types.TextContent)
    return content.text


NAME = "sonarr_set_monitored"


def whole(text: str) -> None:
    """Each mark of ``text`` is whole, and each opening has its end on the same line."""
    for line in text.split("\n"):
        marks = MARK.findall(line)
        assert len(marks) % 2 == 0, text
        assert all(mark != "<</>>" for mark in marks[::2]), text
        assert all(mark == "<</>>" for mark in marks[1::2]), text
        rest = MARK.sub("", line)
        assert "<<" not in rest, text
        assert ">>" not in rest, text


def check(message: str, answer: str) -> None:
    """The marks of ``answer`` are those of ``message``, or the details are left out, said."""
    whole(answer)
    if MARK.findall(answer) != MARK.findall(message):
        assert MARK.findall(answer) == [], answer
        assert answer.endswith(LEFT_OUT), answer
        assert answer.startswith(FIRST), answer


@pytest.mark.parametrize("path", [None, "Made Up (2019)"])
@pytest.mark.parametrize("title", [*SWALLOWING, *PLAIN])
def test_the_error_of_a_failed_change_keeps_its_marks(title: str, path: str | None) -> None:
    with holding(HeldSecrets([HELD])):
        message, _ = failed(title, path=path)
    answer = answered(message)
    check(message, answer)
    assert HELD not in answer


@pytest.mark.parametrize("title", ["Secret: Example", "token=abc", "api_key="])
def test_the_details_stay_where_each_part_can_be_masked_alone(title: str) -> None:
    message, fenced = failed(title)
    answer = answered(message)
    assert answer == message
    assert fenced in answer


def test_the_details_are_left_out_where_the_whole_hid_more_than_the_parts() -> None:
    # "Cookie:" hides to the end of its line: the path after it was hidden, and stays so.
    message, _ = failed("Cookie: A Love Story", path="Made Up (2019)")
    assert answered(message) == f"{FIRST}\n{HEADING}\n{CHANGE}\n{LEFT_OUT}"


@pytest.mark.parametrize(
    "message",
    [
        # A value that MCParr holds, split by the marks.
        "{tool}: refused.\nTarget: fake-held-<<untrusted:sonarr.title>>key-4444<</>>.",
        "{tool}: refused.\nTarget: <<untrusted:sonarr.title>>fake-held-<</>>key-4444.",
        "{tool}: refused <<untrusted:sonarr.a>>fake-held-<</>><<untrusted:sonarr.b>>key-4444<</>>",
        # A secret whose name is outside the marks, and one split over two of them.
        "{tool}: refused.\nTarget: password=<<untrusted:sonarr.title>>Hunter2pw<</>>.",
        "{tool}: refused.\nTarget: <<untrusted:sonarr.a>>password=<</>>"
        "<<untrusted:sonarr.b>>Hunter2pw<</>>.",
    ],
)
def test_a_value_split_across_a_mark_stays_hidden(message: str) -> None:
    # The second line's end mark is lost to whole masking, so the parts are looked at.
    message = f"{message.format(tool=NAME)}\n{BROKEN}"
    answer = answered(message)
    assert answer.endswith(LEFT_OUT), answer
    whole(answer)
    for piece in ("key-4444", "fake-held", "Hunter2pw"):
        assert piece not in answer


def test_a_held_value_that_stands_in_a_mark_leaves_the_details_out() -> None:
    message = f"{NAME}: refused.\nTarget: <<untrusted:sonarr.title>>Secret: x<</>>, kept."
    assert answered(message) == message.replace("Secret: x", "Secret: [REDACTED]")
    answer = answered(message, HeldSecrets(["sonarr.title"]))
    assert "sonarr.title" not in answer
    assert answer == f"{NAME}: refused.\n{LEFT_OUT}"


def test_an_error_of_one_line_keeps_the_cause_before_the_app_text() -> None:
    message = (
        f"{NAME}: refused the request: <<untrusted:sonarr.result>>Cookie: x<</>>"
        " and <<untrusted:sonarr.other>>next<</>>"
    )
    assert answered(message) == f"{NAME}: refused the request:\n{LEFT_OUT}"


_PIECES = [
    *("Secret:", "Password:", "token=", "api_key=", "Cookie:", "Authorization:", "Bearer"),
    *("Basic", "user:", "@192.0.2.1", "http://example.com/", "?apikey=", "&", "<", ">", "<</>>"),
    *("<<untrusted:sonarr.title>>", '"', "'", "{", "}", "[", "]", "\\", " ", "%3D", "=", ":"),
    *("Hunter2pw", "Show", "(2023)", "\n", HELD, HELD[:9], HELD[9:]),
]
_TEXTS = st.lists(st.sampled_from(_PIECES), min_size=1, max_size=8).map("".join)


@tuned(400)
@given(_TEXTS, st.one_of(st.none(), _TEXTS))
def test_any_title_keeps_its_marks_or_is_left_out(title: str, path: str | None) -> None:
    held = HeldSecrets([HELD])
    with holding(held):
        message, _ = failed(title, path=path)
    answer = answered(message, held)
    check(message, answer)
    assert HELD not in answer
    # Nothing is shown that the app's text, masked for its fence, did not show already.
    for piece in ("Hunter2pw", HELD):
        assert piece not in answer or piece in message


@tuned(300)
@given(_TEXTS)
def test_any_refusal_of_a_read_keeps_its_marks_or_is_left_out(said: str) -> None:
    fenced = app_message("transmission", "result", said)
    tool = "transmission_torrents"
    start = f"{tool}: transmission instance 'main': Transmission refused the request:"
    message = f"{start} {fenced}"
    result = _error_result(message, HeldSecrets([HELD]), "transmission", tool=tool)
    (content,) = result.content
    assert isinstance(content, types.TextContent)
    whole(content.text)
    if MARK.findall(content.text) != MARK.findall(message):
        assert content.text == f"{start}\n{LEFT_OUT}"


@pytest.mark.anyio
@pytest.mark.parametrize("said", [*SWALLOWING, "Secret: x"])
async def test_a_read_that_the_app_refuses_keeps_the_marks_of_its_words(
    tmp_path: Path, said: str
) -> None:
    fake = FakeTransmission([], users=(USER, PASSWORD))

    def refuses(request: httpx.Request) -> httpx.Response:
        answer = fake(request)
        if answer.status_code != 200:
            return answer
        return httpx.Response(200, json={"result": said, "arguments": {}})

    service = serve(tmp_path, httpx.MockTransport(refuses))
    info = types.Implementation(name="test", version="1")
    async with Client(service.server, mode="legacy", client_info=info) as client:
        result: Any = await client.call_tool("transmission_torrents", {"instance": "main"})
    assert result.is_error
    text = result.content[0].text
    whole(text)
    assert "<<untrusted:transmission.result>>" in text, text


def test_the_details_are_left_out_where_an_open_quote_hid_the_end_mark() -> None:
    # As one text the quote has no end and hides the mark; alone, the title shows the word.
    message, fenced = failed("{'token='user:", path=None)
    assert "user" in fenced
    answer = answered(message)
    assert "user:" not in answer
    assert answer == f"{FIRST}\n{HEADING}\n{CHANGE}\n{LEFT_OUT}"


def test_an_error_whose_marks_survive_is_masked_as_one_text() -> None:
    # Without its marks "password: kept" would hide a word, which is no reason to change it.
    message = f"{NAME}: refused.\nTarget: <<untrusted:sonarr.title>>password<</>>: kept."
    assert answered(message) == message


@pytest.mark.parametrize("field", [0, 1, 2])
def test_the_app_text_of_every_field_is_held_against_the_whole(field: int) -> None:
    said = ["one", "two", "three"]
    said[field] = "{'token='user:"
    lines = [f"Target: {app_text('sonarr', 'value', one)}." for one in said]
    answer = answered("\n".join([FIRST, *lines]))
    assert answer == f"{FIRST}\n{LEFT_OUT}"


def test_what_is_left_of_an_error_is_masked_too() -> None:
    held = HeldSecrets(["main"])
    with holding(held):
        message, _ = failed("Cookie: A Love Story")
    answer = answered(message, held)
    assert answer.endswith(LEFT_OUT), answer
    assert "on instance [REDACTED]." in answer
    assert "main" not in answer


def test_mcparr_own_names_stay_where_the_parts_are_masked_alone() -> None:
    # A login that is the kind's name: MCParr's own word stays, in the parts and in the whole
    # text they are held against.
    tool = "transmission_torrents"
    fenced = app_message("transmission", "result", "Secret: x")
    message = f"{tool}: transmission instance 'main': the app refused the request: {fenced}"
    at = message.index("transmission instance")
    result = _error_result(
        message,
        HeldSecrets(["transmission"], user_names=["transmission"]),
        "transmission",
        tool=tool,
        own=[(at, at + len("transmission"))],
    )
    (content,) = result.content
    assert isinstance(content, types.TextContent)
    assert content.text == message
