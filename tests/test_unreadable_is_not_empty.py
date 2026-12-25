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
from typing import Any, cast

import httpx
import markers_service as ms
import pytest
import test_kind_npm as npm_tests
import test_kind_npm_use as use_tests
import test_kind_tdarr as tdarr
from deluge_server import session_cookie
from kind_harness import LOGIN_OK, FakeContext, call, tool
from pydantic import BaseModel, ValidationError

from mcparr import download_code, left_out
from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.common import records
from mcparr.kinds.npm import NPM
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.tdarr import TDARR
from mcparr.outbound.client import ServiceError
from mcparr.tools.registry import ToolError, ToolOutput, ToolSpec, UnexpectedAnswer

pytestmark = pytest.mark.anyio

REFUSAL = "not in the expected shape"
# Another way a tool says that an answer is not the app's: Calibre-Web's search reads an OPDS feed.
REFUSALS = (REFUSAL, "not a JSON list", "not an OPDS feed")
# A tool of these is stopped before it reads a list: a container its administrator did not allow,
# an answer that is no JSON at all (Prometheus text, Threadfin's page).
NOT_REACHED = (
    "may not be read",
    "is not Prometheus metrics",
    "is not Threadfin's",
    "has no ingest folder set",  # Calibre-Web's ingest tool reads a folder, not an answer
)
NPM_TOKEN = "fake-header.fake-payload.fake-signature"
ODD_ROWS = [1, "two", None, {"records": 3}]
# A page in the form of the arrs' (``records``), none of whose records is an object.
ODD_PAGE: dict[str, Any] = {"records": [1, "two", None], "totalRecords": 3}
# The same, in the other forms a page takes: ``data`` and ``meta`` (Tracearr), ``results`` (Seerr).
ODD_DATA: dict[str, Any] = {"data": [1, "two", None], "meta": {}}
ODD_RESULTS: dict[str, Any] = {"results": [1, "two", None], "pageInfo": {"results": 3}}
WRONG_FORM: dict[str, Any] = {"records": "not a list", "data": 5, "items": {"a": 1}}


def logging_in(request: httpx.Request) -> httpx.Response | None:
    """The login an app takes, in its own form (Deluge's ``auth.login`` call, NPM's token), or
    None where the request is not a login."""
    try:
        body = json.loads(request.content) if request.content else None
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("method") == "auth.login":
        return httpx.Response(
            200,
            json={"id": body["id"], "result": True, "error": None},
            headers={"set-cookie": f"_session_id={session_cookie(1)}; Path=/"},
        )
    if request.method == "POST" and request.url.path == "/api/tokens":
        return httpx.Response(200, json={"token": NPM_TOKEN, "expires": "2099-01-01T00:00:00.000Z"})
    if request.url.path == "/api/v2/auth/login":  # qBittorrent
        return LOGIN_OK(request)
    return None


class Everything(dict[str, Any]):
    """Answers every path of the app with ``body``, but a login with one the app takes."""

    def __init__(self, body: object) -> None:
        super().__init__()
        self.body = body

    def get(self, key: str, default: Any = None) -> Any:
        def answer(request: httpx.Request) -> httpx.Response:
            return logging_in(request) or httpx.Response(200, json=self.body)

        return answer


def cases() -> Iterator[Any]:
    for kind in KINDS.values():
        if kind.request_list is None:
            continue  # read from files, not from an app's answer (Calibre-Web has both)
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


async def run(
    kind: ServiceKind, spec: ToolSpec, parsed: BaseModel, body: object
) -> tuple[Any, int] | str:
    """What the tool gave for ``body`` and how many rows it said it left out; or, as a text, the
    reason it refused."""
    # The container that the guesses name is allowed, or docker_logs would be stopped before it
    # read anything.
    options = {"log_containers": ["x"]} if kind.name == "docker" else None
    context = FakeContext(kind, tool(kind, spec.name), Everything(body), options=options)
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
@pytest.mark.parametrize(
    "body",
    [ODD_ROWS, WRONG_FORM, ODD_PAGE, ODD_DATA, ODD_RESULTS],
    ids=["odd rows", "wrong form", "odd page", "odd data", "odd results"],
)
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
            assert any(why in done for why in REFUSALS), (
                f"{spec.name} {parsed!r} refused, but not as an answer of the wrong shape: {done}"
            )
            continue
        for rows in lists_of(done[0], spec):
            assert rows, f"{spec.name} {parsed!r} answered with an empty list for {body!r}"
    if len(stopped) == len(inputs):
        pytest.skip(f"stopped before it read the answer: {stopped[0]}")


# An answer that is an object but not the app's: no tool may take it for the app's own answer.
UNRELATED: list[Any] = [{}, {"message": "hello"}]
# What an app's own answer may be, as `{}`: Tdarr's `get-nodes` with no node connected.
OWN_EMPTY = {("tdarr_nodes", "{}")}


@pytest.mark.parametrize(("kind", "spec"), list(cases()))
@pytest.mark.parametrize("body", UNRELATED, ids=["empty object", "unrelated object"])
async def test_an_object_that_is_not_the_apps_is_refused_not_read_as_nothing(
    kind: ServiceKind, spec: ToolSpec, body: object
) -> None:
    inputs = arguments_of(spec)
    stopped: list[str] = []
    for parsed in inputs:
        done = await run(kind, spec, parsed, body)
        if isinstance(done, str):
            if any(why in done for why in NOT_REACHED):
                stopped.append(done)
                continue
            assert any(why in done for why in REFUSALS), (
                f"{spec.name} {parsed!r} refused, but not as an answer of the wrong shape: {done}"
            )
            continue
        assert (spec.name, json.dumps(body)) in OWN_EMPTY, (
            f"{spec.name} {parsed!r} read {body!r} as an answer: {done[0].text()}"
        )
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
    assert plain.structured_content is not None
    assert "left_out" not in plain.structured_content
    result = await ms.call(service, ms.Case(texts=["a"], left_out=2), http=False)
    assert ms.text_of(result).startswith("Left out: 2 rows of the app's answer could not be read")
    assert not result.is_error
    assert result.structured_content is not None
    assert result.structured_content["left_out"] == 2


# --- each rule that could be taken out unnoticed -----------------------------------------------


def test_a_page_of_records_none_of_which_is_an_object_is_refused_and_odd_ones_are_counted() -> None:
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        records(ODD_PAGE, "sonarr", "main")
    with left_out.counting() as count:
        rows, total = records({"records": [{"id": 1}, 2, "x"], "totalRecords": 9}, "sonarr", "tv")
    assert (rows, total, count.rows) == ([{"id": 1}], 9, 2)
    with left_out.counting() as count:
        assert records({"records": [], "totalRecords": 0}, "sonarr", "tv") == ([], 0)
    assert count.rows == 0


async def test_storage_rows_need_a_path() -> None:
    disks = "/api/v3/diskspace"
    folders = "/api/v3/rootfolder"
    good = {"path": "/", "totalSpace": 100, "freeSpace": 40}
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        await call(SONARR, "sonarr_storage", {disks: ODD_ROWS, folders: []})
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        await call(SONARR, "sonarr_storage", {disks: [good], folders: [1, {"x": 1}]})
    output, rows = await counted(SONARR, "sonarr_storage", {disks: [good, 7], folders: []})
    assert len(output.model_dump()["disks"]) == 1
    assert rows == 1


async def test_prowlarr_indexers_need_an_id() -> None:
    answers: dict[str, Any] = {"/api/v1/indexerstatus": []}
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        await call(PROWLARR, "prowlarr_indexers", {**answers, "/api/v1/indexer": ODD_ROWS})
    one = {"id": 3, "name": "Example", "enable": True, "priority": 25}
    listed = {**answers, "/api/v1/indexer": [one, "x"]}
    output, rows = await counted(PROWLARR, "prowlarr_indexers", listed)
    assert len(output.model_dump()["items"]) == 1
    assert rows == 1


async def test_nginx_proxy_manager_lists_need_an_id() -> None:
    for tool_name, path in (
        ("npm_proxy_hosts", npm_tests.HOSTS),
        ("npm_access_lists", npm_tests.LISTS),
    ):
        answers = npm_tests.answers(**{path: ODD_ROWS})
        with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
            await call(NPM, tool_name, answers, credentials=npm_tests.CREDENTIALS)
    one = npm_tests.PROXY_HOSTS[0]
    with left_out.counting() as count:
        output, _ = await call(
            NPM,
            "npm_proxy_hosts",
            npm_tests.answers(**{npm_tests.HOSTS: [one, 5, {"x": 1}]}),
            credentials=npm_tests.CREDENTIALS,
        )
    assert len(output.model_dump()["hosts"]) == 1
    assert count.rows == 2


async def test_nginx_proxy_manager_certificates_count_what_is_not_a_row() -> None:
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        await call(
            NPM,
            "npm_certificates",
            npm_tests.answers(**{npm_tests.CERTS: ODD_ROWS}),
            credentials=npm_tests.CREDENTIALS,
        )
    with left_out.counting() as count:
        await call(
            NPM,
            "npm_certificates",
            npm_tests.answers(**{npm_tests.CERTS: [use_tests.cert(1), "x", None]}),
            credentials=npm_tests.CREDENTIALS,
        )
    assert count.rows == 2


async def test_deluge_torrents_need_members_that_are_torrents() -> None:
    from mcparr.kinds.deluge import _cut

    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        _cut({"a" * 40: 1, "b" * 40: {"records": 3}}, "main")
    with left_out.counting() as count:
        kept = _cut({"a" * 40: {"name": "n", "time_added": 5}, "b" * 40: 7}, "main")
    assert len(kept) == 1
    assert count.rows == 1
    assert _cut({}, "main") == []


async def test_tdarr_report_names_in_no_form_are_refused_and_odd_ones_counted() -> None:
    tdarr_job = {"footprint_id": "fp-show-2"}
    with pytest.raises(UnexpectedAnswer, match="not in the expected shape"):
        await call(TDARR, "tdarr_job", tdarr.failed_answers(**{tdarr.REPORTS: ODD_ROWS}), tdarr_job)
    names = [*cast("list[Any]", tdarr.REPORT_NAMES["fp-show-2"]), 5, None]
    with left_out.counting() as count:
        await call(TDARR, "tdarr_job", tdarr.failed_answers(**{tdarr.REPORTS: names}), tdarr_job)
    assert count.rows >= 3  # the two odd ones, and the names that are not in Tdarr's form
    with left_out.counting() as count:
        output, _ = await call(
            TDARR, "tdarr_job", tdarr.failed_answers(**{tdarr.REPORTS: []}), tdarr_job
        )
    assert (output.model_dump()["jobs"], count.rows) == ([], 0)


# --- the stack tools share one count with the tools they read through ------------------------


async def test_stack_health_counts_the_checks_it_could_not_read() -> None:
    from test_stack_health_warnings import check, health, sonarr

    with left_out.counting() as count:
        output, _ = await health("sonarr", sonarr([check("sonarr", "Indexers are down"), 5, "x"]))
    assert count.rows == 2
    assert output.instances


async def test_stack_find_counts_the_library_rows_it_could_not_read() -> None:
    from test_stack_find import SERIES as LIBRARY
    from test_stack_find import run as find

    answers = {"/api/v3/series": [*LIBRARY, 5]}
    with left_out.counting() as count:
        output, _ = await find({"title": "expanse"}, son=(SONARR, answers))
    assert output.matches
    assert count.rows == 1
