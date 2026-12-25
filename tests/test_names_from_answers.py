"""A name from one answer works in the next tool (#505): through the service, as a client calls."""

from __future__ import annotations

import json
import struct
import time
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.runtime import load_runtime
from mcparr.safety.fence import fence
from mcparr.safety.unfence import unfence, unfence_arguments
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

RADARR = "http://192.0.2.10:7878"
QBIT = "http://192.0.2.11:8080"
DOCKER = "http://192.0.2.12:2375"
KEY = "fake-api-key-0000"
TITLE = "Tom & Jerry <Director's Cut>"


def movie(title: str) -> dict[str, Any]:
    return {"id": 1, "title": title, "sortTitle": title.lower(), "year": 2021, "monitored": True}


def frame(payload: bytes) -> bytes:
    return struct.pack(">BxxxI", 1, len(payload)) + payload


class Net:
    def __init__(self) -> None:
        self.sent: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        path = request.url.path
        if request.url.host == "192.0.2.10" and path == "/api/v3/movie":
            return httpx.Response(200, json=[movie(TITLE), movie("Other Film")])
        if request.url.host == "192.0.2.11":
            return httpx.Response(200, json=[])
        if request.url.host == "192.0.2.12" and path.endswith("/json"):
            return httpx.Response(
                200, json={"Id": "a" * 64, "Name": "/web", "Config": {"Tty": False}}
            )
        if request.url.host == "192.0.2.12" and path.endswith("/logs"):
            lines = [b"2026-12-16T10:00:00Z saved Tom & Jerry\n", b"2026-12-16T10:00:01Z other\n"]
            return httpx.Response(200, content=b"".join(frame(line) for line in lines))
        return httpx.Response(404)


def serve(tmp_path: Path) -> tuple[McpService, Net]:
    config = {
        "instances": [
            {
                "kind": "radarr",
                "name": "films",
                "url": RADARR,
                "credential": {"api_key": {"env": "ARR_KEY"}},
            },
            {
                "kind": "qbittorrent",
                "name": "dl",
                "url": QBIT,
                "credential": {"api_key": {"env": "QB_KEY"}},
            },
            {
                "kind": "docker",
                "name": "socket",
                "url": DOCKER,
                "options": {"log_containers": ["web"]},
            },
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_KEY": KEY, "QB_KEY": KEY},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_KEY", RADARR)
    db.confirm_binding("env:QB_KEY", QBIT)
    net = Net()
    service = McpService(
        runtime=runtime, kinds=KINDS, db=db, health=Health(), transport=httpx.MockTransport(net)
    )
    return service, net


async def call(service: McpService, tool: str, arguments: dict[str, Any]) -> types.CallToolResult:
    async with Client(
        service.server, mode="legacy", client_info=types.Implementation(name="t", version="1")
    ) as client:
        return await client.call_tool(tool, arguments)


def shown(title: str = TITLE) -> str:
    """The title as MCParr writes it into an answer."""
    return fence("radarr", "movie.title", title)


# --- the function


def test_the_fence_is_undone_as_it_was_written() -> None:
    written = shown()
    assert written == "<<untrusted:radarr.movie.title>>Tom &amp; Jerry &lt;Director's Cut&gt;<</>>"
    assert unfence(written) == TITLE
    assert unfence("Tom &amp; Jerry &lt;Director's Cut&gt;") == TITLE
    assert unfence(TITLE) == TITLE


@pytest.mark.parametrize(
    "text", ["&", "<", ">", "&amp;", "&lt;", "<<untrusted:a.b>>", "a<</>>b", "&&&"]
)
def test_a_fence_round_trips_for_any_text(text: str) -> None:
    assert unfence(fence("svc", "field", text)) == text


def test_the_escapes_are_undone_once_not_twice() -> None:
    assert unfence("&amp;lt;") == "&lt;"
    assert unfence("&amp;amp;") == "&amp;"
    assert unfence(unfence(fence("s", "f", "&lt;"))) == "<"  # twice is the caller's doing


def test_only_a_whole_fence_loses_its_marks() -> None:
    assert (
        unfence("<<untrusted:radarr.movie.title>>no end")
        == "<<untrusted:radarr.movie.title>>no end"
    )
    assert unfence("only an end<</>>") == "only an end<</>>"
    assert unfence("<<untrusted:Bad Label>>x<</>>") == "<<untrusted:Bad Label>>x<</>>"


def test_what_the_fence_cannot_give_back_stays_as_it_came() -> None:
    cut = fence("s", "f", "x" * 20, max_length=5)
    assert unfence(cut) == "xxxxx…[truncated]"
    assert unfence(fence("s", "f", "a\nb")) == "a b"
    assert unfence(fence("s", "f", "a\u200bb")) == "ab"
    assert unfence("[REDACTED-HOST-1] &amp; x") == "[REDACTED-HOST-1] & x"


# --- the arguments


def test_only_a_free_text_argument_is_changed() -> None:
    radarr = next(t for t in KINDS["radarr"].tools if t.name == "radarr_item")
    got = unfence_arguments(radarr.input_model, {"instance": "a&amp;b", "title": "A &amp; B"})
    assert got == {"instance": "a&amp;b", "title": "A & B"}


def test_a_value_set_is_never_loosened() -> None:
    history = next(t for t in KINDS["radarr"].tools if t.name == "radarr_history")
    assert unfence_arguments(history.input_model, {"event": "&amp;"}) == {"event": "&amp;"}


def test_a_pattern_must_take_both_forms() -> None:
    logs = next(t for t in KINDS["docker"].tools if t.name == "docker_logs")
    # The container's pattern takes neither form of an ampersand: nothing is let through.
    assert unfence_arguments(logs.input_model, {"container": "a&amp;b"}) == {"container": "a&amp;b"}
    # A pattern that takes everything but control characters takes both.
    torrents = next(t for t in KINDS["qbittorrent"].tools if t.name == "qbittorrent_torrents")
    assert unfence_arguments(torrents.input_model, {"category": "tv &amp; film"}) == {
        "category": "tv & film"
    }


def test_a_value_the_pattern_refused_stays_refused() -> None:
    from mcparr.safety import unfence as module

    schema = {"type": "string", "pattern": "^[^&]+$"}
    # As it came it is fine, the result would be refused: it is kept as it came.
    assert module._unfenced("a&amp;b", schema, {}) == "a&amp;b"
    refused = {"type": "string", "pattern": "^[^;]+$"}
    # As it came it holds a semicolon the pattern refuses: unfencing cannot rescue it.
    assert module._unfenced("a&amp;b", refused, {}) == "a&amp;b"


# --- through the service


async def test_stack_find_finds_a_title_as_it_was_shown(tmp_path: Path) -> None:
    service, _ = serve(tmp_path)
    for given in (shown(), "Tom &amp; Jerry", "Tom & Jerry", shown("Tom & Jerry")):
        result = await call(service, "stack_find", {"title": given})
        assert not result.is_error, given
        assert "Jerry" in json.dumps(result.structured_content), given
        assert "Other Film" not in json.dumps(result.structured_content), given


async def test_radarr_item_finds_a_title_as_it_was_shown(tmp_path: Path) -> None:
    service, _ = serve(tmp_path)
    for given in (shown(), "Tom &amp; Jerry &lt;Director's Cut&gt;"):
        result = await call(service, "radarr_item", {"title": given})
        assert not result.is_error
        assert "Jerry" in json.dumps(result.structured_content)


async def test_a_category_reaches_the_app_as_it_was_written(tmp_path: Path) -> None:
    service, net = serve(tmp_path)
    result = await call(service, "qbittorrent_torrents", {"category": "tv &amp; film"})
    assert not result.is_error
    sent = [r for r in net.sent if r.url.host == "192.0.2.11" and "category" in r.url.params]
    assert sent[0].url.params["category"] == "tv & film"


async def test_docker_contains_finds_a_line_as_it_was_shown(tmp_path: Path) -> None:
    service, _ = serve(tmp_path)
    result = await call(
        service, "docker_logs", {"container": "web", "contains": "saved Tom &amp; Jerry"}
    )
    assert not result.is_error
    text = json.dumps(result.structured_content)
    assert "saved Tom" in text
    assert "other" not in text


async def test_activity_keeps_the_argument_as_it_came(tmp_path: Path) -> None:
    service, _ = serve(tmp_path)
    await call(service, "radarr_item", {"title": "Tom &amp; Jerry"})
    [entry] = service._db.recent_activity(5)
    assert "Tom &amp; Jerry" in entry.arguments
    assert "Tom & Jerry" not in entry.arguments


async def test_a_bad_argument_is_still_refused_after_unfencing(tmp_path: Path) -> None:
    service, _ = serve(tmp_path)
    # Only a fence: nothing is left, and a title needs a character.
    result = await call(service, "radarr_item", {"title": "<<untrusted:radarr.movie.title>><</>>"})
    assert result.is_error
    too_long = "&amp;" * 200
    result = await call(service, "radarr_item", {"title": too_long + "x" * 200})
    assert result.is_error


def test_a_list_of_names_is_unfenced_item_by_item() -> None:
    from mcparr.safety import unfence as module

    schema = {"type": "array", "items": {"type": "string"}}
    assert module._walk(["a &amp; b", "c"], schema, {}) == ["a & b", "c"]
    fixed = {"type": "array", "items": {"type": "string", "enum": ["a&amp;b"]}}
    assert module._walk(["a&amp;b"], fixed, {}) == ["a&amp;b"]


# --- a whole mark is removed even where the pattern refuses its marks (#505 review)


async def test_a_container_name_as_shown_is_found(tmp_path: Path) -> None:
    service, _ = serve(tmp_path)
    result = await call(
        service, "docker_logs", {"container": fence("docker", "container.name", "web")}
    )
    assert not result.is_error, result


def test_a_container_id_and_a_file_name_as_shown_are_unfenced() -> None:
    container = next(t for t in KINDS["docker"].tools if t.name == "docker_container")
    shown_id = fence("docker", "container.id", "0123456789ab")
    assert unfence_arguments(container.input_model, {"container": shown_id}) == {
        "container": "0123456789ab"
    }
    tdarr = next(t for t in KINDS["tdarr"].tools if t.name == "tdarr_file")
    path = fence("tdarr", "file.path", "/media/films/A &B.mkv")
    got = unfence_arguments(tdarr.input_model, {"file_path": path})
    assert got == {"file_path": "/media/films/A &B.mkv"}


def test_what_a_pattern_refuses_is_still_refused_after_a_fence_is_removed() -> None:
    # The result is validated as if it had been typed: nothing is let through that typing it
    # would not let through.
    logs = next(t for t in KINDS["docker"].tools if t.name == "docker_logs")
    shown_bad = fence("docker", "container.name", "../etc")
    got = unfence_arguments(logs.input_model, {"container": shown_bad})
    assert got == {"container": "../etc"}
    with pytest.raises(ValueError, match="String should match pattern"):
        logs.input_model.model_validate_json(json.dumps(got))


def test_a_text_longer_than_any_name_is_not_read() -> None:
    long = fence("radarr", "movie.title", "x") + "&amp;" * 20_000
    assert unfence(long) == long


@pytest.mark.timing
def test_unclosed_marks_cost_in_proportion_to_their_number() -> None:
    from mcparr.safety import unfence as module

    def cost(count: int) -> float:
        text = "<<untrusted:a.b>>" * count
        best = float("inf")
        for _ in range(3):
            started = time.perf_counter()
            module._FENCE.sub(lambda found: found.group(1), text)
            best = min(best, time.perf_counter() - started)
        return best

    small, large = cost(4_000), cost(16_000)
    # Four times the marks: a straight line is about 4 times the time, a square is 16 times.
    assert large < max(small, 0.005) * 9


def test_a_download_code_with_fence_marks_around_it_works() -> None:
    # The `download` field of an answer is MCParr's own code and is not fenced, but a client that
    # wraps it anyway is read like a container's name; what is not a code stays refused.
    from mcparr import download_code

    tool = next(t for t in KINDS["qbittorrent"].tools if t.name == "qbittorrent_torrents")
    code = download_code.PREFIX + "a" * download_code.LENGTH
    assert download_code.is_code(code)
    wrapped = fence("qbittorrent", "torrent.download", code)
    got = unfence_arguments(tool.input_model, {"download": wrapped})
    assert got == {"download": code}
    assert tool.input_model.model_validate_json(json.dumps(got)).download == code  # type: ignore[attr-defined]
    bad = unfence_arguments(
        tool.input_model, {"download": fence("qbittorrent", "torrent.download", "dl-x")}
    )
    with pytest.raises(ValueError, match="not a download code"):
        tool.input_model.model_validate_json(json.dumps(bad))
