"""An answer that cannot be read is an error, never an empty list (#540).

Every tool of every kind is given answers that are JSON but not what the app sends: a list of
odd rows, and an object where a list belongs. Nothing here names a tool, so a tool added later is
held to it. A tool of a list result either refuses, or shows what it could read: never no rows.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import markers_service as ms
import pytest
from kind_harness import FakeContext, call, tool
from pydantic import BaseModel, ValidationError

from mcparr import download_code, left_out
from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.tdarr import TDARR
from mcparr.outbound.client import ServiceError
from mcparr.tools.registry import ToolError, ToolOutput, ToolSpec, UnexpectedAnswer

pytestmark = pytest.mark.anyio

REFUSAL = "not in the expected shape"
# A tool of these is stopped before it reads the list: the app's login (a session this test does
# not make), a container its administrator did not allow, an answer that is no JSON at all.
NOT_REACHED = (
    "unexpected login answer",
    "may not be read",
    "is not Prometheus metrics",
    "is not Threadfin's",
)
ODD_ROWS = [1, "two", None, {"records": 3}]
WRONG_FORM: dict[str, Any] = {"records": "not a list", "data": 5, "items": {"a": 1}}


def GOOD_LOGIN(request: httpx.Request) -> httpx.Response:
    """A login every kind takes: the session as a cookie, and as the token of a JSON answer."""
    return httpx.Response(
        200,
        json={"result": True, "token": "fake-token-0000", "expires": "2099-01-01T00:00:00.000Z"},
        headers=[
            ("set-cookie", "SID=fake-session-0000; HttpOnly"),
            ("set-cookie", "_session_id=fake-session-0000; HttpOnly"),
        ],
    )


class Everything(dict[str, Any]):
    """Answers every path of the app with ``body``, but the login with a good answer."""

    def __init__(self, body: object, login: str | None) -> None:
        super().__init__()
        self.body, self.login = body, login

    def get(self, key: str, default: Any = None) -> Any:
        return GOOD_LOGIN if key == self.login else self.body


def cases() -> Iterator[Any]:
    for kind in KINDS.values():
        if kind.paths is not None:
            continue  # read from files, not from an app's answer
        for spec in kind.tools:
            yield pytest.param(kind, spec, id=spec.name)


GUESSES: tuple[Any, ...] = (
    "x",
    "1",
    1,
    1234,
    "tt0000001",
    "0123456789abcdef0123456789abcdef",
    "abcdef0123456789abcdef0123456789abcdef01",
    "/a/b.mkv",
)


def arguments_of(spec: ToolSpec) -> list[BaseModel]:
    """The tool's inputs: with only what it needs, and with each optional argument alone besides
    (a tool that reads one way by an id and another by a title takes both), each given the first
    of GUESSES that its input model takes."""
    schema = spec.input_model.model_json_schema()
    required = list(schema.get("required", []))
    optional = [n for n in schema.get("properties", {}) if n not in required and n != "instance"]
    found: list[BaseModel] = []
    for extra in [None, *optional]:
        names = [*required, *([extra] if extra else [])]
        for values in itertools.product(GUESSES, repeat=len(names)):
            try:
                given = dict(zip(names, values, strict=True))
                found.append(spec.input_model.model_validate_json(json.dumps(given)))
            except ValidationError:
                continue
            break
    return found


def login_path(kind: ServiceKind) -> str | None:
    if kind.login is None or kind.request_list is None:
        return None
    return next(r for r in kind.request_list.rules if r.name == kind.login.rule).path


async def run(
    kind: ServiceKind, spec: ToolSpec, parsed: BaseModel, body: object
) -> tuple[Any, int] | str:
    """What the tool gave for ``body`` and how many rows it said it left out; or, as a text, the
    reason it refused."""
    context = FakeContext(kind, tool(kind, spec.name), Everything(body, login_path(kind)))
    with download_code.deriving(bytes(range(32))), left_out.counting() as count:
        try:
            return await spec.run(context, parsed), count.rows
        except (ToolError, ServiceError, httpx.HTTPError) as error:
            return str(error)


def lists_of(output: Any, spec: ToolSpec) -> list[list[Any]]:
    if spec.output_model.items_field is None:
        return []
    return [getattr(output, spec.output_model.items_field)]


@pytest.mark.parametrize(("kind", "spec"), list(cases()))
@pytest.mark.parametrize("body", [ODD_ROWS, WRONG_FORM], ids=["odd rows", "wrong form"])
async def test_a_tool_refuses_an_answer_it_cannot_read_or_shows_no_empty_list(
    kind: ServiceKind, spec: ToolSpec, body: object
) -> None:
    inputs = arguments_of(spec)
    assert inputs, f"no arguments that {spec.name}'s input model takes were found"
    stopped: list[str] = []
    for parsed in inputs:
        done = await run(kind, spec, parsed, body)
        if isinstance(done, str):
            if any(why in done for why in NOT_REACHED):
                stopped.append(done)
                continue
            assert REFUSAL in done or "not a JSON list" in done, (
                f"{spec.name} {parsed!r} refused, but not as an answer of the wrong shape: {done}"
            )
            continue
        for rows in lists_of(done[0], spec):
            assert rows, f"{spec.name} {parsed!r} answered with an empty list for {body!r}"
    if len(stopped) == len(inputs):
        pytest.skip(f"stopped before it read the answer: {stopped[0]}")


# --- what a tool does with an answer that holds some rows it can read ---------------------------

SERIES = {"id": 7, "title": "Example Show", "tvdbId": 1}
EPISODE = {"id": 11, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 1, "title": "Pilot"}
CALENDAR = "/api/v3/calendar"


async def counted(
    kind: ServiceKind, name: str, answers: dict[str, Any], arguments: dict[str, Any] | None = None
) -> tuple[ToolOutput, int]:
    with left_out.counting() as count:
        output, _ = await call(kind, name, answers, arguments)
    return output, count.rows


async def test_one_odd_row_among_good_ones_is_left_out_and_counted() -> None:
    output, rows = await counted(SONARR, "sonarr_calendar", {CALENDAR: [EPISODE, 1, "two", {}]})
    assert len(output.model_dump()["items"]) == 1
    assert rows == 3


async def test_an_empty_list_from_the_app_is_an_empty_list() -> None:
    output, rows = await counted(SONARR, "sonarr_calendar", {CALENDAR: []})
    assert output.model_dump()["items"] == []
    assert rows == 0


async def test_a_list_of_rows_none_of_which_can_be_read_is_refused() -> None:
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        await call(SONARR, "sonarr_calendar", {CALENDAR: ODD_ROWS})


async def test_a_streamed_list_counts_what_it_leaves_out_and_refuses_when_none_is_a_row() -> None:
    answers: dict[str, Any] = {"/api/v3/series": [SERIES, 5, None]}
    output, rows = await counted(SONARR, "sonarr_item", answers, {"title": "example"})
    assert [s["id"] for s in output.model_dump()["items"]] == [7]
    assert rows == 2
    with pytest.raises(ServiceError, match="not in the expected shape"):
        await call(SONARR, "sonarr_item", {"/api/v3/series": ODD_ROWS}, {"title": "example"})
    empty, none = await counted(SONARR, "sonarr_item", {"/api/v3/series": []}, {"title": "x"})
    assert (empty.model_dump()["items"], none) == ([], 0)


async def test_a_streamed_torrent_list_is_read_the_same_way() -> None:
    info, categories = "/api/v2/torrents/info", "/api/v2/torrents/categories"
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        await call(QBITTORRENT, "qbittorrent_categories", {categories: {}, info: ODD_ROWS})
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        await call(QBITTORRENT, "qbittorrent_torrents", {info: ODD_ROWS})
    output, rows = await counted(
        QBITTORRENT,
        "qbittorrent_torrents",
        {info: [{"hash": "a" * 40, "name": "n"}, 3], "/api/v2/torrents/count": b"2"},
    )
    assert len(output.model_dump()["items"]) == 1
    assert rows == 1


async def test_an_object_without_what_the_app_always_sends_is_refused() -> None:
    for answer in ({}, {"records": 1}, {"items": {"a": 1}}):
        with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
            await call(QBITTORRENT, "qbittorrent_transfer", {"/api/v2/transfer/info": answer})
        with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
            await call(SEERR, "seerr_request_counts", {"/api/v1/request/count": answer})
        with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
            await call(TDARR, "tdarr_nodes", {"/api/v2/get-nodes": {"a": answer}})
    nodes, _ = await call(TDARR, "tdarr_nodes", {"/api/v2/get-nodes": {}})
    assert nodes.model_dump()["nodes"] == []


def test_the_line_for_the_front_of_a_result_says_how_many_rows_were_left_out() -> None:
    assert left_out.line(left_out.Count()) is None
    assert left_out.line(left_out.Count(rows=1)).startswith("Left out: 1 row ")  # type: ignore[union-attr]
    assert left_out.line(left_out.Count(rows=3)).startswith("Left out: 3 rows ")  # type: ignore[union-attr]


async def test_the_result_a_client_gets_says_how_many_rows_were_left_out(tmp_path: Path) -> None:
    from test_service_shown import make

    service = make(tmp_path)
    plain = await ms.call(service, ms.Case(texts=["a"]), http=False)
    assert "Left out" not in ms.text_of(plain)
    result = await ms.call(service, ms.Case(texts=["a"], left_out=2), http=False)
    assert ms.text_of(result).startswith("Left out: 2 rows of the app's answer could not be read")
    assert not result.is_error
