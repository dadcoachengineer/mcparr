"""Reading on through a list that is cut (#574, #573): every entry once, none twice, none skipped.

Each list here has several hundred made-up entries. A call asks for the most it may (500), the
server cuts the answer to what a client takes (``fit``, as ``service.py`` does), and the next call
asks with the ``offset`` that the sentence of the cut gives, until the answer says it is not cut.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

import httpx
import pytest
from kind_harness import call, tool
from test_kind_docker import ALLOWED, LIST, LOGS, inspection, summary
from test_kind_docker_logs_and_ports import Engine, shown
from test_kind_kuma import METRICS, labels, metrics
from test_kind_npm import ACCESS_LISTS as ACCESS
from test_kind_npm import CERTS, CREDENTIALS, HOSTS, LISTS, answers, host

from mcparr.kinds import docker as dk
from mcparr.kinds import qbittorrent as qb
from mcparr.kinds.autobrr import AUTOBRR, Releases
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.docker import DOCKER
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.npm import NPM
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.tautulli import TAUTULLI
from mcparr.service import MAX_RESULT_BYTES, _answer_size
from mcparr.tools.fit import fit, read_on_note
from mcparr.tools.registry import ToolOutput

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("still_clocks")]

MANY = 700  # more than a call may ask for, so that the last page is not the first


def cut(output: ToolOutput, kind: ServiceKind, name: str, arguments: dict[str, Any]) -> Any:
    """``output`` as the server gives it: cut to the size a client takes, if it is over."""
    spec = tool(kind, name)
    structured = output.model_dump(mode="json")
    if _answer_size(output, structured, None) <= MAX_RESULT_BYTES:
        return output, None
    fitted = fit(
        output,
        spec.input_model.model_validate_json(json.dumps(arguments)),
        _answer_size,
        MAX_RESULT_BYTES,
    )
    assert fitted is not None, f"{name}: not even one entry fits"
    assert _answer_size(fitted.output, fitted.structured, fitted.note) <= MAX_RESULT_BYTES
    return fitted.output, fitted.note


async def read_on(
    kind: ServiceKind,
    name: str,
    answers: Mapping[str, Any],
    given: Mapping[str, Any],
    who: Callable[[Any], Any],
    *,
    cap: int = 60,
    **more: Any,
) -> tuple[list[Any], int]:
    """Every entry of a list, read page after page the way the answer says (``offset=N``), and how
    many pages that took. ``who`` names an entry of the structured answer."""
    seen: list[Any] = []
    offset = 0
    for page in range(1, cap + 1):
        arguments = {**given, "offset": offset, "limit": 500}
        output, _ = await call(kind, name, answers, arguments, **more)
        output, note = cut(output, kind, name, arguments)
        rows = output.model_dump(mode="json")[output.items_field or output.cut_field]
        assert rows, f"{name}: a page with no entry at offset {offset}"
        seen.extend(who(row) for row in rows)
        if not output.truncated:
            assert note is None or "offset=" not in note
            return seen, page
        assert note is not None, f"{name}: cut by its own limit, so the next offset is the sum"
        found = re.search(r"offset=(\d+)", note)
        assert found, f"{name}: the sentence of the cut gives no offset: {note}"
        assert int(found[1]) == offset + len(rows), (name, note)
        offset = int(found[1])
    raise AssertionError(f"{name}: the pages did not end")


def once(seen: list[Any], expected: list[Any]) -> None:
    assert len(seen) == len(set(seen)), "an entry came twice"
    assert seen == expected


# --- qBittorrent ----------------------------------------------------------------------------------

INFO = "/api/v2/torrents/info"
COUNT = "/api/v2/torrents/count"


def torrent(n: int, **extra: Any) -> dict[str, Any]:
    return {
        "name": f"Example.Show.S01E{n:04d}.1080p.WEB-DL.x264-GROUP",
        "hash": f"{n:040x}",
        "category": "tv" if n % 3 else "movies",
        "state": "stalledUP",
        "progress": 1,
        "ratio": 1.5,
        "size": 1_000_000_000 + n,
        "seeding_time": 86_400,
        "added_on": 1_765_000_000 - n * 60,  # newest first, as qBittorrent sorts them
        "completion_on": 1_765_003_600 - n * 60,
        "last_activity": 1_765_090_000,
        "tracker": "https://tracker.example.org/announce",
        "private": True,
        "max_ratio": 1.0 if n % 2 else -1,  # odd ones are past their goal (ratio 1.5)
        "max_seeding_time": -1,
        "max_inactive_seeding_time": -1,
        **extra,
    }


def qbit_answers(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def info(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        found = [r for r in rows if "category" not in params or r["category"] == params["category"]]
        limit = int(params.get("limit", "0"))
        return httpx.Response(200, json=found[:limit] if limit else found)

    return {INFO: info, COUNT: str(len(rows)).encode()}


def code_of(row: dict[str, Any]) -> str:
    return str(row["download"])


async def test_qbittorrent_torrents_are_read_on_to_the_end_once_each() -> None:
    rows = [torrent(n) for n in range(MANY)]
    seen, pages = await read_on(
        QBITTORRENT, "qbittorrent_torrents", qbit_answers(rows), {}, code_of
    )
    assert pages >= 5, "the pages were not cut: the test proves nothing"
    assert len(seen) == MANY
    once(seen, [*seen])
    # In the app's order: the same codes, newest first, as a call for the whole list gives them.
    whole, _ = await call(QBITTORRENT, "qbittorrent_torrents", qbit_answers(rows), {"limit": 500})
    assert seen[:500] == [t.download for t in whole.items]  # type: ignore[attr-defined]


async def test_qbittorrent_torrents_in_one_category_are_read_on_to_the_end_once_each() -> None:
    rows = [torrent(n) for n in range(MANY)]
    seen, _ = await read_on(
        QBITTORRENT, "qbittorrent_torrents", qbit_answers(rows), {"category": "tv"}, code_of
    )
    assert len(seen) == len([r for r in rows if r["category"] == "tv"])
    once(seen, [*seen])


async def test_qbittorrent_torrents_past_their_goal_are_read_on_once_each() -> None:
    rows = [torrent(n) for n in range(MANY)]
    seen, _ = await read_on(
        QBITTORRENT, "qbittorrent_torrents", qbit_answers(rows), {"past_goal": True}, code_of
    )
    assert len(seen) == MANY // 2
    once(seen, [*seen])


async def test_a_page_from_the_middle_is_that_part_of_the_whole_list_with_its_total() -> None:
    rows = [torrent(n) for n in range(MANY)]
    answers = qbit_answers(rows)
    whole, _ = await call(QBITTORRENT, "qbittorrent_torrents", answers, {"limit": 500})
    middle, context = await call(
        QBITTORRENT, "qbittorrent_torrents", answers, {"limit": 30, "offset": 200}
    )
    assert isinstance(whole, qb.Torrents)
    assert isinstance(middle, qb.Torrents)
    assert [t.download for t in middle.items] == [t.download for t in whole.items[200:230]]
    assert (middle.total, middle.returned, middle.truncated) == (MANY, 30, True)
    # qBittorrent is asked for the whole list: its own offset is not sent (docs/services.md).
    assert all("offset" not in dict(r.url.params) for r in context.sent)


async def test_an_offset_past_the_end_gives_no_torrent_and_never_the_first_page() -> None:
    # qBittorrent's own offset starts again at the first torrent past the end (5.1.2): MCParr's
    # does not.
    rows = [torrent(n) for n in range(40)]
    for offset in (40, 41, 900):
        output, context = await call(
            QBITTORRENT, "qbittorrent_torrents", qbit_answers(rows), {"offset": offset}
        )
        assert output.items == []  # type: ignore[attr-defined]
        assert output.truncated is False  # type: ignore[attr-defined]
        assert all("offset" not in dict(r.url.params) for r in context.sent)


# --- Uptime Kuma ----------------------------------------------------------------------------------


def kuma_body(count: int) -> bytes:
    lines = []
    for n in range(count):
        named = labels(f"Monitor {n:04d}", "http", monitor_id=n + 1)
        lines.append(f"monitor_status{named} {[1, 1, 0, 2, 3][n % 5]}")
        lines.append(f"monitor_response_time{named} {10 + n}")
    return metrics(*lines)


async def test_kuma_monitors_are_read_on_to_the_end_once_each() -> None:
    seen, pages = await read_on(
        KUMA, "kuma_status", {METRICS: kuma_body(MANY)}, {}, lambda m: m["monitor_id"]
    )
    assert pages >= 2
    once(seen, sorted(seen, key=lambda _: 0))
    assert sorted(seen) == list(range(1, MANY + 1))


async def test_kuma_monitors_of_one_status_are_read_on_once_each_and_none_missed() -> None:
    seen, _ = await read_on(
        KUMA, "kuma_status", {METRICS: kuma_body(MANY)}, {"status": "up"}, lambda m: m["monitor_id"]
    )
    assert len(seen) == len(set(seen)) == MANY * 2 // 5
    assert all((n - 1) % 5 in (0, 1) for n in seen)


# --- Tautulli -------------------------------------------------------------------------------------


def play(n: int) -> dict[str, Any]:
    return {
        "reference_id": n,
        "row_id": n,
        "date": 1_765_900_800 - n * 600,
        "started": 1_765_900_800 - n * 600,
        "stopped": 1_765_900_800 - n * 600 + 3000,
        "duration": 2100,
        "play_duration": 2100,
        "paused_counter": 0,
        "user_id": 7,
        "user": "example-user",
        "friendly_name": "Example Viewer",
        "platform": "Roku",
        "product": "Plex for Roku",
        "player": "Living Room",
        "location": "lan",
        "media_type": "movie",
        "rating_key": n,
        "full_title": f"Example Film {n:04d}",
        "title": f"Example Film {n:04d}",
        "year": 2020,
        "percent_complete": 96,
        "watched_status": 1,
        "transcode_decision": "direct play",
    }


def tautulli_answers(count: int) -> dict[str, Any]:
    def api(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert params["cmd"] == "get_history"
        start, length = int(params["start"]), int(params["length"])
        rows = [play(n) for n in range(count)]
        body = {"draw": 1, "recordsTotal": count, "recordsFiltered": count}
        data = {"response": {"result": "success", "data": {**body, "data": rows[start:][:length]}}}
        return httpx.Response(200, json=data)

    return {"/api/v2": api}


def film(row: dict[str, Any]) -> int:
    found = re.search(r"Example Film (\d{4})", row["title"])
    assert found
    return int(found[1])


async def test_tautulli_history_is_read_on_to_the_end_once_each() -> None:
    seen, pages = await read_on(
        TAUTULLI, "tautulli_history", tautulli_answers(MANY), {"media_type": "movie"}, film
    )
    assert pages >= 5
    once(seen, list(range(MANY)))


# --- autobrr --------------------------------------------------------------------------------------


def release(n: int) -> dict[str, Any]:
    return {
        "id": 10_000 - n,
        "filter_status": "FILTER_APPROVED",
        "rejections": [],
        "indexer": {"id": 1, "name": "Example Indexer", "identifier": "example"},
        "filter": "TV 1080p",
        "protocol": "torrent",
        "timestamp": "2026-12-16T09:00:00Z",
        "name": f"Example.Show.S02E{n:04d}.1080p.WEB-DL",
        "size": 2_147_483_648,
        "action_status": [
            {
                "id": 1,
                "status": "PUSH_APPROVED",
                "action": "Send to qBittorrent",
                "type": "QBITTORRENT",
                "client": "qbit",
                "filter": "TV 1080p",
                "rejections": [],
                "timestamp": "2026-12-16T09:00:01Z",
            }
        ],
    }


def autobrr_answers(count: int, pushed_twice: int = 0) -> dict[str, Any]:
    """A real autobrr's way: its ``count`` is 0 for a page with no release, and with a push status
    it counts pushes (``pushed_twice`` of the releases have two)."""

    def releases(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        start, limit = int(params["offset"]), int(params["limit"])
        rows = [release(n) for n in range(count)]
        page = rows[start:][:limit]
        counted = count + (pushed_twice if "push_status" in params else 0)
        return httpx.Response(
            200, json={"count": counted if page else 0, "next_cursor": 0, "data": page}
        )

    return {"/api/release": releases}


async def test_autobrr_releases_are_read_on_to_the_end_once_each() -> None:
    seen, pages = await read_on(
        AUTOBRR, "autobrr_releases", autobrr_answers(MANY), {}, lambda r: r["id"]
    )
    assert pages >= 5
    once(seen, [10_000 - n for n in range(MANY)])


# --- docker_logs ----------------------------------------------------------------------------------


def long_log(count: int, width: int = 600) -> list[str]:
    return [f"{n:04d} " + "x" * width for n in range(count)]


async def logs(
    texts: list[str], arguments: dict[str, Any], engine: Engine | None = None
) -> tuple[dk.Logs, Engine]:
    engine = engine or Engine(texts)
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: engine},
        {"container": "web", **arguments},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    return output, engine


@pytest.mark.parametrize("lines", [100, 500])
async def test_the_lines_shown_and_the_lines_said_to_be_missing_are_the_lines_asked_for(
    lines: int,
) -> None:
    """Long lines: Docker is asked for ``lines``, and the server cuts them once, to what a client
    takes. One number says how many are left out, the same in the text and in ``notes``."""
    output, _ = await logs(long_log(900), {"lines": lines})
    assert len(output.lines) == lines  # the tool leaves nothing out: one cut, and it is counted
    cut_output, note = cut(output, DOCKER, "docker_logs", {"container": "web", "lines": lines})
    assert note is not None
    shown_lines = len(cut_output.lines)
    assert 0 < shown_lines < lines
    said = re.match(r"(\d+) older lines not shown", note)
    assert said
    assert shown_lines + int(said[1]) == lines
    # A container's log knows only what it read: no number of older lines is claimed beyond it.
    assert "follow in all" not in note
    structured = cut_output.model_dump(mode="json")
    assert structured["notes"][0] == note  # in notes, where Claude Code reads it
    assert note in result_text_of(cut_output)  # and in the text, where the desktop app does
    # It is the one number: no other count of lines left out stands in the answer.
    assert len(re.findall(r"\d+ (?:more |older )?(?:older )?lines? (?:cut|not shown)", note)) == 1


def result_text_of(output: ToolOutput) -> str:
    from mcparr.tools.registry import result_text

    return result_text(output, output.model_dump(mode="json"), cut_note_of(output))


def cut_note_of(output: ToolOutput) -> str:
    notes = output.notes or []
    return notes[0] if notes else ""


async def test_a_log_is_read_on_to_its_end_once_each_line() -> None:
    texts = long_log(900)
    seen: list[str] = []
    offset = 0
    for _ in range(40):
        arguments = {"container": "web", "lines": 500, "offset": offset}
        output, _ = await logs(texts, arguments)
        output, note = cut(output, DOCKER, "docker_logs", arguments)
        page = [text[:4] for text in shown(output)]
        assert page, f"nothing at offset {offset}"
        seen = [*page, *seen]  # older lines go before
        if not output.truncated and output.next_offset is None:
            break
        if output.truncated:
            assert note is not None
            found = re.search(r"offset=(\d+)", note)
            assert found
            offset = int(found[1])
            assert offset == output.next_offset
        else:
            assert output.next_offset is not None
            offset = output.next_offset
    else:
        raise AssertionError("the pages did not end")
    assert seen == [f"{n:04d}" for n in range(900)]


async def test_a_log_read_on_with_contains_gives_each_match_once() -> None:
    texts = [("match " if n % 3 == 0 else "other ") + f"{n:04d} " + "x" * 600 for n in range(900)]
    found: list[str] = []
    offset = 0
    for _ in range(40):
        arguments = {"container": "web", "lines": 500, "contains": "match", "offset": offset}
        output, _ = await logs(texts, arguments)
        output, note = cut(output, DOCKER, "docker_logs", arguments)
        found = [text.split()[1] for text in shown(output)] + found
        if output.truncated:
            assert note is not None
            offset = int(re.search(r"offset=(\d+)", note)[1])  # type: ignore[index]
        elif output.next_offset is not None:
            offset = output.next_offset
        else:
            break
    else:
        raise AssertionError("the pages did not end")
    assert found == [f"{n:04d}" for n in range(0, 900, 3)]


async def test_offset_skips_the_newest_lines_and_asks_docker_for_them_too() -> None:
    texts = [f"line {n}" for n in range(300)]
    output, engine = await logs(texts, {"lines": 20, "offset": 50})
    assert [t.split()[1] for t in shown(output)] == [str(n) for n in range(230, 250)]
    assert engine.tails == ["70"]
    assert output.offset == 50
    assert output.next_offset == 70
    assert "after the newest 50" in output.text()


async def test_offset_counts_lines_that_show_something_not_blank_ones() -> None:
    texts = [f"line {n}" if n % 2 else "" for n in range(400)]
    output, _ = await logs(texts, {"lines": 10, "offset": 5})
    assert [t.split()[1] for t in shown(output)] == [str(n) for n in range(371, 391, 2)]


async def test_a_log_has_no_next_offset_at_its_oldest_line() -> None:
    output, _ = await logs([f"line {n}" for n in range(30)], {"lines": 20, "offset": 10})
    assert len(output.lines) == 20
    # Docker gave all 30 it was asked for: it may hold more, and the next page finds none.
    assert output.next_offset == 30
    output, _ = await logs([f"line {n}" for n in range(30)], {"lines": 20, "offset": 25})
    assert len(output.lines) == 5
    assert output.next_offset is None  # it gave fewer than asked for: that was its end


async def test_the_log_is_read_back_no_further_than_docker_is_asked_for() -> None:
    texts = [f"line {n}" for n in range(3000)]
    output, engine = await logs(texts, {"lines": 500, "offset": 1999})
    assert engine.tails == [str(dk.TAIL_LIMIT)]
    assert len(output.lines) == 1
    assert output.next_offset is None
    said = f"MCParr reads at most the last {dk.TAIL_LIMIT} lines, and older ones may exist"
    assert said in output.text()
    assert any(said in note for note in output.own_notes())


async def test_the_reach_is_not_said_of_a_log_that_was_read_to_its_first_line() -> None:
    texts = [f"line {n}" for n in range(1700)]
    output, engine = await logs(texts, {"lines": 500, "offset": 1600})
    assert engine.tails == [str(dk.TAIL_LIMIT)]  # as far as MCParr asks, and the log is shorter
    assert [t.split()[1] for t in shown(output)] == [str(n) for n in range(100)]
    assert output.next_offset is None
    assert "may exist" not in output.text()
    assert not any("may exist" in note for note in output.own_notes())


async def test_the_reach_is_not_said_where_the_log_can_be_read_on_or_has_ended() -> None:
    output, _ = await logs([f"line {n}" for n in range(3000)], {"lines": 100, "offset": 10})
    assert output.next_offset == 110
    assert "may exist" not in output.text()
    output, _ = await logs([f"line {n}" for n in range(30)], {"lines": 100})
    assert output.next_offset is None
    assert "may exist" not in output.text()


async def test_a_match_keeps_its_place_through_a_rebuild_of_the_result_before_the_cut() -> None:
    """The server may rebuild a result from its fields (``_cleaned_output``) before it cuts it:
    the places of matching lines, which are not one after another, must be in them."""
    texts = [f"{n:04d} {'match' if n % 3 == 0 else 'other'} " + "x" * 600 for n in range(900)]
    arguments = {"lines": 500, "contains": "match"}
    output, _ = await logs(texts, arguments)
    rebuilt = dk.Logs.model_validate_json(json.dumps(output.model_dump(mode="json")))
    spec = tool(DOCKER, "docker_logs")
    model = spec.input_model.model_validate_json(json.dumps({**arguments, "container": "web"}))
    a = fit(output, model, _answer_size, MAX_RESULT_BYTES)
    b = fit(rebuilt, model, _answer_size, MAX_RESULT_BYTES)
    assert a is not None
    assert b is not None
    assert a.count == b.count < len(output.lines)
    assert isinstance(a.output, dk.Logs)
    assert isinstance(b.output, dk.Logs)
    assert a.output.next_offset == b.output.next_offset
    # The newest match stands 2 lines from the newest read, each older one 3 more: the oldest kept
    # stood at 2 + 3 * (kept - 1), so the next page
    # starts just past it.
    assert b.output.next_offset == 3 * (b.count - 1) + 3
    assert [n.text for n in b.output.lines] == [n.text for n in a.output.lines]


def test_offset_is_a_whole_number_inside_what_docker_may_be_asked_for() -> None:
    schema = tool(DOCKER, "docker_logs").input_schema["properties"]["offset"]
    assert (schema["minimum"], schema["maximum"]) == (0, dk.TAIL_LIMIT - 1)


async def test_the_request_is_the_same_as_before_for_a_call_with_no_offset() -> None:
    _, engine = await logs([f"line {n}" for n in range(300)], {"lines": 100})
    assert [q["tail"] for q in engine.queries] == ["100"]
    assert all(set(q) == {"stdout", "stderr", "timestamps", "tail"} for q in engine.queries)
    # Docker's `until` is not asked for: it is applied after `tail`, so it cannot read further back.
    [rule] = [r for r in dk.REQUESTS.rules if r.name == "logs"]
    assert rule.free_query == frozenset({"tail", "since"})


# --- the lists that MCParr holds whole ------------------------------------------------------------


async def test_docker_containers_are_read_on_to_the_end_once_each() -> None:
    rows = [summary(f"container-{n:04d}", "running" if n % 2 else "exited") for n in range(MANY)]
    seen, pages = await read_on(
        DOCKER, "docker_containers", {LIST: rows}, {}, lambda c: c["name"], options=ALLOWED
    )
    assert pages >= 2
    once(seen, sorted(seen))  # by name, as the whole list is
    assert len(seen) == MANY


async def test_npm_proxy_hosts_are_read_on_to_the_end_once_each() -> None:
    rows = [host(n + 1, [f"site-{n:04d}.example.com"]) for n in range(MANY)]
    seen, pages = await read_on(
        NPM,
        "npm_proxy_hosts",
        answers(**{HOSTS: rows}),
        {},
        lambda h: h["id"],
        credentials=CREDENTIALS,
    )
    assert pages >= 2
    once(seen, list(range(1, MANY + 1)))


async def test_npm_certificates_and_access_lists_are_read_on_to_the_end_once_each() -> None:
    from test_kind_npm import CERTIFICATES

    certificates = [
        {**CERTIFICATES[0], "id": n + 1, "nice_name": f"cert-{n:04d}"} for n in range(MANY)
    ]
    seen, _ = await read_on(
        NPM,
        "npm_certificates",
        answers(**{CERTS: certificates}),
        {},
        lambda c: c["id"],
        credentials=CREDENTIALS,
    )
    assert len(seen) == len(set(seen)) == MANY
    lists = [{**ACCESS[0], "id": n + 1, "name": f"list-{n:04d}"} for n in range(MANY)]
    seen, _ = await read_on(
        NPM,
        "npm_access_lists",
        answers(**{LISTS: lists}),
        {},
        lambda a: a["id"],
        credentials=CREDENTIALS,
    )
    assert len(seen) == len(set(seen)) == MANY


# --- an offset past the end, and positions that must line up -----------------------------------


async def beyond(
    kind: ServiceKind, name: str, answered: Mapping[str, Any], **more: Any
) -> dict[str, Any]:
    """The answer to a page that starts far past the end of a list of 10, 5 asked for."""
    output, _ = await call(kind, name, answered, {"offset": 100, "limit": 5}, **more)
    structured: dict[str, Any] = output.model_dump(mode="json")
    assert structured[output.items_field or output.cut_field or ""] == []
    return structured


async def test_a_page_past_the_end_keeps_the_total_the_app_gave_and_is_not_cut() -> None:
    page = await beyond(TAUTULLI, "tautulli_history", tautulli_answers(10))
    assert (page["total"], page["returned"], page["truncated"]) == (10, 0, False)
    page = await beyond(AUTOBRR, "autobrr_releases", autobrr_answers(10))
    # autobrr's own count for a page past the end is 0, which is not the number of releases.
    assert (page["total"], page["returned"], page["truncated"]) == (None, 0, False)
    page = await beyond(KUMA, "kuma_status", {METRICS: kuma_body(10)})
    assert (page["total"], page["returned"], page["truncated"]) == (10, 0, False)
    rows = [summary(f"c{n}", "running") for n in range(10)]
    page = await beyond(DOCKER, "docker_containers", {LIST: rows}, options=ALLOWED)
    assert (page["total"], page["returned"], page["truncated"]) == (10, 0, False)
    hosts = [host(n + 1, [f"h{n}.example.com"]) for n in range(10)]
    page = await beyond(NPM, "npm_proxy_hosts", answers(**{HOSTS: hosts}), credentials=CREDENTIALS)
    assert (page["total"], page["returned"], page["truncated"]) == (10, 0, False)
    from test_kind_npm import CERTIFICATES
    from test_kind_prowlarr import INDEXERS, STATUS

    certificates = [{**CERTIFICATES[0], "id": n + 1} for n in range(10)]
    page = await beyond(
        NPM, "npm_certificates", answers(**{CERTS: certificates}), credentials=CREDENTIALS
    )
    assert (page["total"], page["returned"], page["truncated"]) == (10, 0, False)
    lists = [{**ACCESS[0], "id": n + 1} for n in range(10)]
    page = await beyond(NPM, "npm_access_lists", answers(**{LISTS: lists}), credentials=CREDENTIALS)
    assert (page["total"], page["returned"], page["truncated"]) == (10, 0, False)
    from mcparr.kinds.prowlarr import PROWLARR

    page = await beyond(
        PROWLARR,
        "prowlarr_indexers",
        {
            "/api/v1/indexer": [{**INDEXERS[0], "id": n + 1} for n in range(10)],
            "/api/v1/indexerstatus": STATUS,
        },
    )
    assert (page["total"], page["returned"], page["truncated"]) == (10, 0, False)


async def test_a_page_of_proxy_hosts_after_the_first_gives_each_host_its_own_upstream() -> None:
    rows = [host(n + 1, [f"h{n}.example.com"], forward_host=f"app-{n}.internal") for n in range(30)]
    output, _ = await call(
        NPM,
        "npm_proxy_hosts",
        answers(**{HOSTS: rows}),
        {"offset": 20, "limit": 5},
        credentials=CREDENTIALS,
    )
    shown_hosts = output.model_dump(mode="json")["hosts"]
    assert [h["id"] for h in shown_hosts] == [21, 22, 23, 24, 25]
    for entry in shown_hosts:
        assert f"app-{entry['id'] - 1}.internal" in entry["forward_host"]


# --- autobrr's total (#579) ---------------------------------------------------------------


async def releases_page(count: int, pushed_twice: int, **arguments: Any) -> dict[str, Any]:
    output, _ = await call(
        AUTOBRR, "autobrr_releases", autobrr_answers(count, pushed_twice), arguments
    )
    assert "None" not in output.text()
    page: dict[str, Any] = output.model_dump(mode="json")
    return page


async def test_the_total_of_releases_is_autobrrs_count_only_where_it_is_the_releases() -> None:
    page = await releases_page(209, 0, limit=50)
    assert (page["total"], page["returned"], page["truncated"]) == (209, 50, True)
    page = await releases_page(209, 0, limit=50, offset=200)
    assert (page["total"], page["returned"], page["truncated"]) == (209, 9, False)
    page = await releases_page(209, 0, limit=50, offset=300)  # past the end: autobrr says 0
    assert (page["total"], page["returned"], page["truncated"]) == (None, 0, False)
    page = await releases_page(0, 0, limit=50)
    assert (page["total"], page["returned"], page["truncated"]) == (0, 0, False)


async def test_with_a_push_status_the_total_is_known_only_from_a_short_page() -> None:
    # 90 releases, 10 of them with two pushes: autobrr counts 100.
    page = await releases_page(90, 10, limit=50, push_status="approved")
    assert (page["total"], page["returned"], page["truncated"]) == (None, 50, True)
    page = await releases_page(90, 10, limit=50, offset=50, push_status="approved")
    assert (page["total"], page["returned"], page["truncated"]) == (90, 40, False)
    page = await releases_page(90, 10, limit=50, offset=500, push_status="approved")
    assert (page["total"], page["returned"], page["truncated"]) == (None, 0, False)


async def test_a_full_page_with_a_push_status_says_the_next_may_be_empty() -> None:
    spec = tool(AUTOBRR, "autobrr_releases")
    seen: list[int] = []
    hints: list[str] = []
    offset = 0
    while True:
        arguments = {"push_status": "approved", "limit": 30, "offset": offset}
        output, _ = await call(AUTOBRR, "autobrr_releases", autobrr_answers(90, 10), arguments)
        assert isinstance(output, Releases)
        seen.extend(item.id for item in output.items if item.id is not None)
        hint = read_on_note(output, spec.input_model.model_validate_json(json.dumps(arguments)))
        if hint is None:
            break
        hints.append(hint)
        offset += 30
    # 90 releases in pages of 30: the third page is full, so it says the next may be empty, and
    # the fourth is empty and names nothing.
    assert sorted(seen) == [10_000 - n for n in range(89, -1, -1)]
    assert hints == [
        "Ask with offset=30 to read on; the next page may be empty.",
        "Ask with offset=60 to read on; the next page may be empty.",
        "Ask with offset=90 to read on; the next page may be empty.",
    ]
    assert offset == 90


# --- docker_logs and the hint to read on (#580) ------------------------------------------------


def hint_for(output: ToolOutput, arguments: dict[str, Any]) -> str | None:
    model = tool(DOCKER, "docker_logs").input_model.model_validate_json(
        json.dumps({**arguments, "container": "web"})
    )
    return read_on_note(output, model)


async def test_a_page_of_a_log_ended_by_lines_names_the_next_offset() -> None:
    arguments = {"lines": 100}
    output, _ = await logs([f"line {n}" for n in range(300)], arguments)
    assert (
        hint_for(output, arguments)
        == "Ask with offset=100 to read on; an empty page means the log ended."
    )
    arguments = {"lines": 100, "offset": 100}
    output, _ = await logs([f"line {n}" for n in range(300)], arguments)
    assert (
        hint_for(output, arguments)
        == "Ask with offset=200 to read on; an empty page means the log ended."
    )


async def test_the_last_page_of_a_log_names_none() -> None:
    arguments = {"lines": 100, "offset": 250}
    output, _ = await logs([f"line {n}" for n in range(300)], arguments)
    assert hint_for(output, arguments) is None


async def test_a_log_that_reached_its_limit_has_its_own_sentence_and_no_hint() -> None:
    arguments = {"lines": 500, "offset": 1999}
    output, _ = await logs([f"line {n}" for n in range(3000)], arguments)
    assert hint_for(output, arguments) is None
    assert "may exist" in output.text()


async def test_no_sentence_of_the_log_names_an_offset_of_its_own() -> None:
    """The one sentence that names it is the shared one, so it is never said twice, and an app's
    text (a log line that says ``offset=50``) cannot hide it."""
    arguments = {"lines": 50, "contains": "line"}
    output, _ = await logs([f"line offset=50 {n}" for n in range(300)], arguments)
    assert "ask with offset" not in output.text()
    assert not any("offset" in note for note in output.own_notes())
    assert (
        hint_for(output, arguments)
        == "Ask with offset=50 to read on; the next page may hold no match."
    )
