"""Docker's tools: blank log lines, ports once, health, ``since`` and ``contains`` (#477).

The log is served by a fake Docker that answers ``tail`` and ``since`` as the Engine does (moby
daemon/logger/loggerutils/logfile.go: the last ``tail`` lines first, then only those from the first
one at or after ``since``), so the requests a call makes are the ones counted here.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import call, tool
from pydantic import ValidationError
from test_kind_docker import ALLOWED, LIST, LOGS, frame, inspection, summary

from mcparr.kinds import docker as dk
from mcparr.kinds.docker import DOCKER, REQUESTS, LogsInput
from mcparr.outbound.client import ResponseTooLarge
from mcparr.safety import markers
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.tools.fit import fit, read_on_note
from mcparr.tools.registry import BadArguments

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("still_clocks")]

ANY_V4 = "0.0.0.0"  # noqa: S104 - what Docker writes for a port on every IPv4 address
FENCE = "<<untrusted:docker.log.line>>"
CLOSE = "<</>>"


def stamp(index: int) -> str:
    moment = datetime(2026, 12, 24, 6, 0, 0, tzinfo=UTC) + timedelta(minutes=index)
    return moment.isoformat().replace("+00:00", "Z")


class Engine:
    """A container's log, which answers ``tail`` and ``since`` and keeps the requests it saw."""

    def __init__(self, texts: list[str]) -> None:
        self.rows = [(stamp(i), text) for i, text in enumerate(texts)]
        self.tails: list[str] = []
        self.queries: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = dict(request.url.params)
        self.queries.append(query)
        self.tails.append(query["tail"])
        rows = self.rows if query["tail"] == "all" else self.rows[-int(query["tail"]) :]
        if "since" in query:
            floor = int(query["since"])
            rows = [r for r in rows if datetime.fromisoformat(r[0]).timestamp() >= floor]
        # One frame for each message, as Docker writes them.
        body = b"".join(frame(1, f"{when} {text}\n".encode()) for when, text in rows)
        return httpx.Response(200, content=body)


async def logs(
    texts: list[str], arguments: dict[str, Any] | None = None, *, engine: Engine | None = None
) -> tuple[dk.Logs, Engine]:
    engine = engine or Engine(texts)
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: engine},
        {"container": "web", **(arguments or {})},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    return output, engine


def shown(output: dk.Logs) -> list[str]:
    return [str(ln.text).removeprefix(FENCE).removesuffix(CLOSE) for ln in output.lines]


# --- blank lines ----------------------------------------------------------------------------------


async def test_blank_lines_are_left_out_counted_and_made_up_by_one_more_request() -> None:
    texts = [f"line {i}" if i % 2 else "" for i in range(400)]  # every other line is blank
    output, engine = await logs(texts, {"lines": 100})
    assert shown(output) == [f"line {i}" for i in range(201, 400, 2)]
    assert len(output.lines) == 100
    # 100 lines asked for, 50 of them blank: ask for 250, as the share says, and never a third.
    assert engine.tails == ["100", "250"]
    assert output.lines_read == 250
    assert output.blank_lines_left_out == 99  # from the oldest line returned on
    assert output.count_reached
    assert output.older_lines_unread
    assert "blank lines left out" in output.text()


async def test_a_log_with_no_blank_line_is_read_once_and_answers_as_before() -> None:
    texts = [f"line {i}" for i in range(300)]
    output, engine = await logs(texts, {"lines": 100})
    assert engine.tails == ["100"]
    assert output.blank_lines_left_out == 0
    assert output.count_reached
    assert output.text().startswith("docker main: the last 100 lines of web\n")
    assert "left out" not in output.text()


async def test_a_log_that_has_no_more_lines_is_not_asked_again() -> None:
    texts = ["", "one", "", "two"]
    output, engine = await logs(texts, {"lines": 100})
    assert engine.tails == ["100"]
    assert shown(output) == ["one", "two"]
    assert (output.blank_lines_left_out, output.lines_read) == (2, 4)
    assert not output.count_reached
    assert not output.older_lines_unread
    assert "the log has no more" in output.text()


async def test_the_second_request_stays_within_the_fixed_limit_and_says_the_count_is_short() -> (
    None
):
    texts = [("line" if i % 40 == 0 else "") for i in range(5000)]  # one line in forty has text
    output, engine = await logs(texts, {"lines": 100})
    assert engine.tails == ["100", str(dk.TAIL_LIMIT)]
    assert len(output.lines) == dk.TAIL_LIMIT // 40
    assert not output.count_reached
    assert output.older_lines_unread
    assert output.lines_read == dk.TAIL_LIMIT
    assert "older ones were not read" in output.text()


@pytest.mark.parametrize(
    "blank",
    ["", "   ", "\t", "\x1b\x07", "\u200b", " \u00a0 "[:1] * 2],
)
async def test_a_line_that_shows_nothing_is_blank(blank: str) -> None:
    output, _ = await logs(["one", blank, "two"], {"lines": 3})
    assert shown(output) == ["one", "two"]
    assert output.blank_lines_left_out == 1


@pytest.mark.parametrize("text", ["\x1b[0m", ".", "0", "[REDACTED]"])
async def test_a_line_that_shows_something_is_not_blank(text: str) -> None:
    output, _ = await logs(["one", text, "two"], {"lines": 3})
    assert len(output.lines) == 3
    assert output.blank_lines_left_out == 0


async def test_a_line_that_is_only_a_hidden_value_is_not_blank() -> None:
    secret = "Zq7-fake-password-0000"
    with holding(HeldSecrets([secret])):
        output, _ = await logs(["one", secret, "two"], {"lines": 3})
    assert shown(output) == ["one", "[REDACTED]", "two"]
    assert output.blank_lines_left_out == 0


# --- ports ----------------------------------------------------------------------------------------


def port(ip: str | None, private: int = 80, public: int | None = 8080) -> dict[str, Any]:
    found: dict[str, Any] = {"PrivatePort": private, "Type": "tcp"}
    if ip is not None:
        found["IP"] = ip
    if public is not None:
        found["PublicPort"] = public
    return found


async def ports_of(*entries: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    listed = [summary("web", "running", Ports=list(entries))]
    output, _ = await call(DOCKER, "docker_containers", {LIST: listed})
    assert isinstance(output, dk.Containers)
    dump = json.dumps(output.model_dump())
    return [p.model_dump() for p in output.containers[0].ports], dump + output.text()


async def test_the_ipv4_and_ipv6_binding_of_one_port_are_one_entry() -> None:
    ports, _ = await ports_of(port(ANY_V4), port("::"))
    assert ports == [{"private": 80, "public": 8080, "protocol": "tcp", "scope": "all"}]


@pytest.mark.parametrize(
    ("entries", "scope"),
    [
        ([port(ANY_V4), port(ANY_V4)], "all"),
        ([port("::ffff:0.0.0.0"), port("::")], "all"),
        ([port("127.0.0.1"), port("::1")], "loopback"),
        ([port("::ffff:127.0.0.1"), port("127.0.0.2")], "loopback"),
        ([port("192.0.2.10"), port("192.0.2.10")], "specific"),
        ([port("::ffff:192.0.2.10"), port("192.0.2.10")], "specific"),
        ([port("2001:db8::1"), port("2001:0db8:0:0:0:0:0:1")], "specific"),
        ([port(None)], "specific"),
        ([port("not an address")], "specific"),
        # Several kinds in one entry: the widest.
        ([port("127.0.0.1"), port("192.0.2.10")], "specific"),
        ([port("127.0.0.1"), port(ANY_V4)], "all"),
        ([port("192.0.2.10"), port("::"), port("127.0.0.1")], "all"),
    ],
)
async def test_a_port_has_the_scope_of_its_widest_binding(entries: list[Any], scope: str) -> None:
    ports, _ = await ports_of(*entries)
    assert [(p["public"], p["scope"]) for p in ports] == [(8080, scope)]


async def test_a_port_on_several_host_addresses_is_one_entry_and_names_none() -> None:
    ports, out = await ports_of(
        port("192.0.2.10"), port("127.0.0.1"), port("2001:db8::1"), port("198.51.100.7")
    )
    assert [(p["private"], p["public"], p["scope"]) for p in ports] == [(80, 8080, "specific")]
    for hidden in ("192.0.2.10", "127.0.0.1", "2001:db8::1", "198.51.100.7"):
        assert hidden not in out


async def test_ports_that_differ_in_the_published_port_or_the_protocol_stay_apart() -> None:
    udp = port("127.0.0.1") | {"Type": "udp"}
    ports, _ = await ports_of(
        port(ANY_V4), port("::"), port(ANY_V4, public=8081), udp, port(None, public=None)
    )
    assert [(p["private"], p["public"], p["protocol"], p["scope"]) for p in ports] == [
        (80, None, "tcp", None),
        (80, 8080, "tcp", "all"),
        (80, 8081, "tcp", "all"),
        (80, 8080, "udp", "loopback"),
    ]


async def test_the_cap_on_ports_counts_each_port_once() -> None:
    entries = [
        port(ip, private=1000 + n, public=2000 + n) for n in range(60) for ip in (ANY_V4, "::")
    ]
    ports, _ = await ports_of(*entries)
    assert len(ports) == dk.MAX_PORTS
    assert ports[-1]["private"] == 1000 + dk.MAX_PORTS - 1


# --- health ---------------------------------------------------------------------------------------


async def health_of(**extra: Any) -> str | None:
    output, _ = await call(
        DOCKER, "docker_containers", {LIST: [summary("web", "running", **extra)]}
    )
    assert isinstance(output, dk.Containers)
    return output.containers[0].health


@pytest.mark.parametrize(
    ("state", "status", "health"),
    [
        # moby container/state.go State.String and Health.String, v27.5.1 and docker-v29.10.2.
        ("running", "Up 3 hours (healthy)", "healthy"),
        ("running", "Up 2 minutes (unhealthy)", "unhealthy"),
        ("running", "Up 5 seconds (health: starting)", "starting"),
        ("running", "Up About an hour (healthy)", "healthy"),
        ("running", "Up Less than a second (health: starting)", "starting"),
        ("running", "Up 3 hours", "none"),
        ("running", "Up 3 days", "none"),
        ("paused", "Up 3 hours (Paused)", None),
        ("restarting", "Restarting (1) 5 seconds ago", None),
        ("exited", "Exited (1) 2 hours ago", "none"),
        ("created", "Created", "none"),
        ("dead", "Dead", "none"),
        # Not Docker's text: no answer rather than a guess.
        ("running", "Up 3 hours (healthy) (healthy)", None),
        ("running", "Up 3 hours (health: ok)", None),
        ("running", "healthy", None),
        ("running", None, None),
    ],
)
async def test_health_is_read_from_the_status_text(
    state: str, status: str | None, health: str | None
) -> None:
    assert await health_of(State=state, Status=status) == health


@pytest.mark.parametrize("own", ["none", "starting", "healthy", "unhealthy"])
async def test_health_is_read_from_its_own_field_where_the_api_has_it(own: str) -> None:
    # Added in API 1.52; it wins over the text, and covers a paused container.
    assert (
        await health_of(State="paused", Status="Up 3 hours (Paused)", Health={"Status": own}) == own
    )
    assert await health_of(State="running", Status="Up 3 hours", Health={"Status": own}) == own


@pytest.mark.parametrize("own", [{"Status": "fine"}, {"Status": 3}, {}, "healthy"])
async def test_a_health_field_that_is_not_docker_s_is_unknown(own: Any) -> None:
    got = await health_of(State="running", Status="Up 3 hours (healthy)", Health=own)
    assert got == (None if isinstance(own, dict) else "healthy")


def test_the_description_points_to_docker_container_for_the_restart_count() -> None:
    tool = next(t for t in DOCKER.tools if t.name == "docker_containers")
    assert "docker_container has it" in tool.description
    assert "restart" in tool.description


# --- since ----------------------------------------------------------------------------------------

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
EPOCH = int(NOW.timestamp())


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("90s", EPOCH - 90),
        ("30m", EPOCH - 1800),
        ("2h", EPOCH - 7200),
        ("1d", EPOCH - 86400),
        ("1w", EPOCH - 604800),
        ("1h30m", EPOCH - 5400),
        ("366d", EPOCH - 366 * 86400),
        ("2026-12-24T06:00:00Z", EPOCH - 6 * 3600),
        ("2026-12-24t06:00:00z", EPOCH - 6 * 3600),
        ("2026-12-24 06:00:00Z", EPOCH - 6 * 3600),
        ("2026-12-24T01:00:00-05:00", EPOCH - 6 * 3600),
        ("2026-12-24T06:00:00.9Z", EPOCH - 6 * 3600),
        ("2026-12-24T12:00:00Z", EPOCH),
    ],
)
def test_since_is_a_duration_or_a_time_in_whole_seconds(value: str, seconds: int) -> None:
    assert dk.since_seconds(value, NOW) == seconds


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0s",
        "0d",
        "367d",
        "99999d",
        "1h1h1h1h1h1h1h",
        "-5m",
        "5",
        "5 m",
        "1.5h",
        "1y",
        "h",
        "1700000000",
        "yesterday",
        "now",
        "06:00",
        "2026-12-24",
        "2026-12-24T06:00:00",
        "2026-12-24T06:00:00+0100",
        "2026-13-24T06:00:00Z",
        "2026-12-24T25:00:00Z",
        "2026-12-24T12:00:01Z",
        "2027-01-01T00:00:00Z",
        "1969-12-31T23:59:59Z",
        "1970-01-01T00:00:00Z",
        "0001-01-01T00:00:00Z",
        "9999-12-31T23:59:59Z",
        "2026-12-24T06:00:00Z&follow=true",
        "1h\n",
        "1h ",
        "1h&until=1",
        "\uff11h",
        "2026-12-24T06:00:00Z\n",
    ],
)
def test_a_since_that_is_not_one_is_refused(value: str) -> None:
    with pytest.raises(BadArguments):
        dk.since_seconds(value, NOW)


async def test_since_goes_into_the_request_as_whole_seconds_beside_tail() -> None:
    now = int(datetime.now(UTC).timestamp())
    output, engine = await logs([f"line {i}" for i in range(10)], {"since": "1h", "lines": 7})
    [query] = engine.queries
    assert set(query) == {"stdout", "stderr", "timestamps", "tail", "since"}
    assert query["tail"] == str(dk.TAIL_LIMIT)  # cut to `lines` afterwards, and said
    assert query["since"].isdigit()
    assert abs(int(query["since"]) - (now - 3600)) <= 5
    assert output.since is not None
    assert output.since.endswith("Z")
    assert "since " in output.text()


async def test_without_since_none_is_sent() -> None:
    _, engine = await logs(["one"])
    assert set(engine.queries[0]) == {"stdout", "stderr", "timestamps", "tail"}


async def test_since_filters_the_last_lines_as_docker_does() -> None:
    # 10 lines, one a minute from 06:00. tail=4 takes 06:06 to 06:09, and since 06:08 keeps two.
    output, engine = await logs(
        [f"line {i}" for i in range(10)], {"since": "2026-12-24T06:08:00Z", "lines": 4}
    )
    assert shown(output) == ["line 8", "line 9"]
    assert output.since == "2026-12-24T06:08:00Z"
    assert not output.count_reached  # fewer than 4 since that time
    assert not output.older_lines_unread
    assert not output.reach_limited
    assert "since 2026-12-24T06:08:00Z" in output.text()
    assert "the log has no more" in output.text()
    assert "looked back" not in output.text()
    assert engine.tails == [str(dk.TAIL_LIMIT)]


async def test_since_asks_for_the_most_at_once_and_cuts_to_lines_and_says_so() -> None:
    texts = [f"line {i}" if i % 2 else "" for i in range(200)]
    output, engine = await logs(texts, {"since": "2026-12-24T06:00:00Z", "lines": 50})
    assert engine.tails == [str(dk.TAIL_LIMIT)]  # asked for at once: no second request
    assert [q["since"] for q in engine.queries] == [
        str(int(datetime(2026, 12, 24, 6, tzinfo=UTC).timestamp()))
    ]
    assert len(output.lines) == 50
    assert output.older_lines_cut == 50  # 100 lines with text were read, 50 of them cut
    assert output.reach_limited
    assert output.looked_back_to == output.lines[0].time
    assert (
        output.text()
        .split("\n")[1]
        .endswith(
            f"(looked back to 2026-12-24 {output.looked_back_to[11:16]} only, "  # type: ignore[index]
            "50 older lines cut)"
        )
    )


async def test_a_since_that_is_reached_says_nothing_of_how_far_back_it_looked() -> None:
    texts = [f"line {i}" for i in range(400)]  # one a minute from 06:00
    since = stamp(350)
    output, _ = await logs(texts, {"since": since, "lines": 100})
    assert len(output.lines) == 50
    assert (output.older_lines_cut, output.reach_limited) == (0, False)
    assert output.looked_back_to == since
    assert "looked back" not in output.text()


async def test_hourly_lines_since_seven_days_say_how_far_back_the_lines_reach() -> None:
    now = datetime.now(UTC)
    texts = [f"hourly {i}" for i in range(24 * 10)]
    engine = Engine(texts)
    for i, row in enumerate(engine.rows):  # the last line is an hour old, the rest hourly
        engine.rows[i] = ((now - timedelta(hours=len(texts) - i)).isoformat(), row[1])
    engine.rows[3] = (engine.rows[3][0], "daily job ran")
    output, _ = await logs(
        texts, {"since": "7d", "contains": "daily job", "lines": 100}, engine=engine
    )
    assert output.lines == []  # the job is 9 days old, and the answer says how far it looked
    assert output.reach_limited
    assert output.lines_searched == 100
    first = output.text().split("\n")[1]
    assert "looked back to " in first
    assert "raise lines (max 500)" in first or "older lines cut" in first


async def test_contains_with_lines_all_read_says_nothing_of_reach() -> None:
    output, _ = await logs(["a", "b needle", "c"], {"contains": "needle", "lines": 100})
    assert (output.reach_limited, output.older_lines_unread) == (False, False)
    assert "looked back" not in output.text()


async def test_contains_with_older_lines_unread_says_how_far_back_it_looked() -> None:
    output, engine = await logs([f"line {i}" for i in range(300)], {"contains": "x", "lines": 50})
    assert engine.tails == ["50"]
    assert output.reach_limited
    assert output.looked_back_to == stamp(250)
    assert "looked back to 2026-12-24 10:10 only" in output.text()
    assert "offset=" not in output.text()  # the sentence that names it is the shared one
    assert output.next_offset == 50


async def test_raising_lines_is_never_advised_at_the_most_lines() -> None:
    output, _ = await logs([f"line {i}" for i in range(900)], {"contains": "x", "lines": 500})
    assert output.reach_limited
    assert "raise lines" not in output.text()
    assert output.next_offset == 500
    short, _ = await logs([f"line {i}" for i in range(900)], {"contains": "x", "lines": 50})
    assert short.next_offset == 50
    assert "raise lines" not in short.text()  # offset reads on, which says more than raising


async def test_without_since_or_contains_the_reach_is_not_said() -> None:
    output, _ = await logs([f"line {i}" for i in range(300)], {"lines": 50})
    assert output.older_lines_unread
    assert not output.reach_limited
    assert "looked back" not in output.text()


async def test_the_read_limit_is_said_where_raising_lines_cannot_help() -> None:
    texts = [""] * 4000 + ["only line"]
    output, engine = await logs(texts, {"contains": "only", "lines": 500})
    assert engine.tails == ["500", str(dk.TAIL_LIMIT)]
    assert output.reach_limited
    assert output.lines_asked == dk.TAIL_LIMIT
    assert f"Docker's last {dk.TAIL_LIMIT} lines were read" in output.text().split("\n")[1]


async def test_a_line_docker_split_counts_as_the_messages_it_was() -> None:
    # Two messages for one line (a part with no newline, then its end), and a third: Docker gave
    # the 3 it was asked for in the second request, and may hold older ones, though only 2 lines
    # were built, and the count of lines alone would say it had no more.
    parts = [
        frame(1, f"{stamp(0)} first part ".encode()),
        frame(1, b"and the end\n"),
        frame(1, f"{stamp(1)} next\n".encode()),
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"".join(parts[: int(request.url.params["tail"])]))

    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: answer},
        {"container": "web", "lines": 2},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    assert (len(output.lines), output.lines_read, output.lines_asked) == (2, 2, 3)
    assert output.older_lines_unread


@pytest.mark.parametrize("tty", [True, False])
def test_messages_are_frames_or_lines_or_16_kib_parts(tty: bool) -> None:
    if tty:
        assert dk._messages(b"a\nb\n", True) == 2
        assert dk._messages(b"a\nb", True) == 2
        assert dk._messages(b"", True) == 0
        assert dk._messages(b"x" * (3 * dk.PARTIAL_BYTES), True) == 3
    else:
        assert dk._messages(frame(1, b"a\nb\n") + frame(2, b"c"), False) == 2
        assert dk._messages(b"", False) == 0


@pytest.mark.parametrize(
    "bad", ["until", "yesterday", "5", "1h&follow=true", "2999-01-01T00:00:00Z", "367d"]
)
async def test_a_bad_since_fails_before_any_request(bad: str) -> None:
    engine = Engine(["one"])
    seen: list[str] = []

    def inspected(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=inspection())

    with pytest.raises((BadArguments, ValidationError)):
        await call(
            DOCKER,
            "docker_logs",
            {"/containers/web/json": inspected, LOGS: engine},
            {"container": "web", "since": bad},
            options=ALLOWED,
        )
    assert seen == []
    assert engine.queries == []


def test_the_request_list_allows_since_and_nothing_more() -> None:
    base = "http://192.0.2.10:2375/containers/web/logs?stdout=true&stderr=true&timestamps=true"
    REQUESTS.match(httpx.Request("GET", f"{base}&tail=5&since=1766556000"))
    for extra in ("until=1", "follow=true", "details=true", "since=1&since=2&x=1"):
        with pytest.raises(Exception, match="not on the request list"):
            REQUESTS.match(httpx.Request("GET", f"{base}&tail=5&{extra}"))


# --- contains -------------------------------------------------------------------------------------

SECRET = "Zq7-fake-password-0000"
CONTAINS_LOG = [
    "[Info] Sync started",
    "[Error] Login failed for user mcparr from 192.0.2.50",
    "[Info] Fetch <GetTorrents> done",
    "[Warn] Disk at 91% & rising",
    "",
    f"[Error] Bad password {SECRET}",
    "[Info] Sync finished",
]


async def found(arguments: dict[str, Any], texts: list[str] | None = None) -> dk.Logs:
    output, _ = await logs(texts or CONTAINS_LOG, {"lines": 100, **arguments})
    return output


@pytest.mark.parametrize(
    ("needle", "expected"),
    [
        ("sync", ["[Info] Sync started", "[Info] Sync FINISHED".replace("FINISHED", "finished")]),
        ("SYNC STARTED", ["[Info] Sync started"]),
        ("<gettorrents>", ["[Info] Fetch &lt;GetTorrents&gt; done"]),
        ("& rising", ["[Warn] Disk at 91% &amp; rising"]),
        ("91%", ["[Warn] Disk at 91% &amp; rising"]),
        ("nothing like it", []),
        ("[REDACTED]", ["[Error] Bad password [REDACTED]"]),
        ("[redacted-ip]", ["[Error] Login failed for user mcparr from [REDACTED-IP]"]),
    ],
)
async def test_contains_is_a_plain_text_in_any_letter_case_over_the_text_as_shown(
    needle: str, expected: list[str]
) -> None:
    with holding(HeldSecrets([SECRET])):
        output = await found({"contains": needle})
    assert shown(output) == expected
    assert output.lines_searched == 6  # the blank line is not searched
    assert output.blank_lines_left_out == 1


async def test_contains_is_not_a_pattern() -> None:
    for needle in (".*", "^\\[Info", "(Sync|Fetch)", "[A-Z]+", "\\d"):
        assert (await found({"contains": needle})).lines == []


async def test_without_contains_nothing_is_searched() -> None:
    output = await found({})
    assert output.lines_searched is None
    assert len(output.lines) == 6


async def test_contains_searches_the_lines_read_and_says_how_many() -> None:
    texts = [f"line {i} {'needle' if i == 3 else ''}".strip() for i in range(300)]
    output = await found({"contains": "needle", "lines": 50}, texts)
    assert output.lines == []  # line 3 is not among the last 50
    assert output.lines_searched == 50
    assert "of 50 searched" in output.text()
    output = await found({"contains": "needle", "lines": 500}, texts)
    assert [ln.text for ln in output.lines] == [f"{FENCE}line 3 needle{CLOSE}"]
    assert output.lines_searched == 300


async def test_contains_changes_no_request() -> None:
    texts = [f"line {i}" if i % 2 else "" for i in range(400)]
    with_search, engine_a = await logs(texts, {"lines": 100, "contains": "line 3"})
    without, engine_b = await logs(texts, {"lines": 100})
    assert engine_a.queries == engine_b.queries
    assert (with_search.lines_read, with_search.blank_lines_left_out) == (
        without.lines_read,
        without.blank_lines_left_out,
    )
    assert with_search.lines_searched == len(without.lines)


async def test_the_cut_notice_and_a_marker_s_number_are_not_searched() -> None:
    long = "x" * 600
    output = await found({"contains": "truncated"}, [long, "a truncated line"])
    assert shown(output) == ["a truncated line"]
    texts = ["from 192.0.2.50", "from 198.51.100.7"]
    with markers.numbering(markers.Table()):
        output, _ = await logs(texts, {"contains": "[redacted-ip]"})
        both = [ln.text for ln in output.lines]
        assert len(both) == 2
        for needle in ("~", "[redacted-ip~", "-1]"):
            none, _ = await logs(texts, {"contains": needle})
            assert none.lines == []


# The point of the search: what is hidden is not found, in whole or in pieces, and nothing in the
# answer (lines, counts, times) tells whether it is there. Two logs that read the same once masked
# are searched: one holds a value that is hidden, the other has the marker that stands for it.
HIDDEN = [
    (SECRET, "[REDACTED]", HeldSecrets([SECRET])),
    ("192.0.2.50", "[REDACTED-IP]", None),
    ("198.51.100.7", "[REDACTED-IP]", None),
]


def pieces(value: str) -> list[str]:
    return sorted({value[i : i + n] for n in range(1, 9) for i in range(len(value) - n + 1)})


def world(text: str, held: HeldSecrets | None) -> Callable[[dict[str, Any]], Any]:
    texts = ["start", f"user logged in from {text} ok", "", "end"]

    async def run(arguments: dict[str, Any]) -> tuple[dk.Logs, list[dict[str, str]]]:
        if held is None:
            output, engine = await logs(texts, arguments)
        else:
            with holding(held):
                output, engine = await logs(texts, arguments)
        return output, engine.queries

    return run


@pytest.mark.parametrize(("value", "marker", "held"), HIDDEN)
async def test_a_hidden_value_is_not_found_whole_or_in_pieces_and_nothing_tells_it_is_there(
    value: str, marker: str, held: HeldSecrets | None
) -> None:
    hidden = world(value, held)
    plain = world(marker, None)
    tried = [value, value.lower(), value.upper(), *pieces(value)]
    for needle in tried:
        a, asked_a = await hidden({"contains": needle, "lines": 100})
        b, asked_b = await plain({"contains": needle, "lines": 100})
        assert asked_a == asked_b, needle
        # The same answer, whole: lines, texts, counts, times, and the text a person reads.
        assert a.model_dump() == b.model_dump(), needle
        assert a.text() == b.text(), needle
        # And a piece of the value finds a line only where the text shown holds the piece.
        for line in a.lines:
            assert needle.casefold() in str(line.text).casefold()
        assert all(value not in str(ln.text) for ln in a.lines)


async def test_a_hidden_value_searched_for_whole_finds_nothing_in_a_log_that_holds_it() -> None:
    output, _ = await logs(
        ["login by hunter2-fake-password"], {"contains": "hunter2-fake-password", "lines": 5}
    )
    # Not held, so shown: what is shown can be found.
    assert len(output.lines) == 1
    with holding(HeldSecrets(["hunter2-fake-password"])):
        hidden, _ = await logs(
            ["login by hunter2-fake-password"], {"contains": "hunter2-fake-password", "lines": 5}
        )
    assert hidden.lines == []
    assert hidden.lines_searched == 1


@pytest.mark.parametrize("bad", ["2999-01-01T00:00:00Z", "367d", "0s"])
async def test_a_since_the_pattern_lets_through_is_refused_by_the_check(bad: str) -> None:
    engine = Engine(["one"])
    with pytest.raises(BadArguments):
        await logs(["one"], {"since": bad}, engine=engine)
    assert engine.queries == []


def test_the_schema_gives_since_a_pattern_and_contains_the_free_text_mark() -> None:
    schema = dk.LogsInput.model_json_schema()["properties"]
    assert "pattern" in str(schema["since"])
    assert schema["contains"]["x-mcparr-free-text"] is True
    assert schema["contains"]["anyOf"][0]["maxLength"] == 100


def line_of(text: str) -> dk.LogLine:
    return dk.LogLine(time=None, stream=None, text=f"{FENCE}{text}{CLOSE}")


def test_a_sentinel_is_searched_as_the_marker_it_is_written_for() -> None:
    # The forms the numbering writes (mcparr.safety.markers.SENTINEL): ``~`` for a kind's own
    # marker, ``^`` where the marker is ``[REDACTED]``, as ``USER`` is.
    text = "a [REDACTED-USER^0123abcd] b [REDACTED-IP~89abcdef] c [REDACTED-EMAIL~00ffee11]"
    assert dk._searchable(line_of(text)) == "a [redacted] b [redacted-ip] c [redacted-email]"
    assert "0123abcd" not in dk._searchable(line_of(text))


async def test_a_numbered_user_marker_is_found_as_redacted_and_never_by_its_hex() -> None:
    texts = ["from 192.0.2.50 and 198.51.100.7"]
    with markers.numbering(markers.Table()):
        found, _ = await logs(texts, {"contains": "[redacted-ip]"})
        assert len(found.lines) == 1
        for needle in ("0123abcd", "^", "~"):
            none, _ = await logs(texts, {"contains": needle})
            assert none.lines == []


async def test_at_the_most_lines_of_the_longest_text_the_answer_fits_a_client() -> None:
    from mcparr.service import MAX_RESULT_BYTES, _answer_size

    # 500 lines, each a long run of characters that JSON writes as six: the worst case for size.
    texts = [("\u2603" * 400 + f" {i}") for i in range(600)]
    output, _ = await logs(texts, {"lines": dk.MAX_LINES})
    assert len(output.lines) == dk.MAX_LINES  # the tool cuts nothing: the server does, once
    fitted = fit(output, LogsInput(container="web"), _answer_size, MAX_RESULT_BYTES)
    assert fitted is not None
    assert fitted.structured["truncated"] is True
    assert 0 < fitted.count < dk.MAX_LINES
    assert _answer_size(fitted.output, fitted.structured, fitted.note) <= MAX_RESULT_BYTES


# --- exclude --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("unwanted", "left"),
    [
        ("sync", 2),
        ("SYNC STARTED", 1),
        ("<gettorrents>", 1),
        ("& rising", 1),
        ("[REDACTED]", 1),
        ("[redacted-ip]", 1),
        ("nothing like it", 0),
        (".*", 0),
        ("^\\[Info", 0),
        ("(Sync|Fetch)", 0),
    ],
)
async def test_exclude_leaves_out_a_plain_text_in_any_case_over_the_text_as_shown(
    unwanted: str, left: int
) -> None:
    with holding(HeldSecrets([SECRET])):
        every = shown(await found({}))
        output = await found({"exclude": unwanted})
    needle = unwanted.casefold()
    expected = [
        t
        for t in every
        if needle
        not in t.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").casefold()
    ]
    assert shown(output) == expected
    assert (output.lines_excluded, len(expected)) == (left, 6 - left)
    assert output.lines_searched is None  # that is contains' own count
    assert output.blank_lines_left_out == 1
    said = "line that holds" if left == 1 else "lines that hold"
    assert f"{left} {said} the `exclude` text left out" in output.text()
    assert output.text().splitlines()[0] == f"docker main: {6 - left} lines of web"


async def test_without_exclude_the_answer_says_nothing_of_it() -> None:
    output = await found({"contains": "sync"})
    assert "lines_excluded" not in output.model_dump()
    assert "exclude" not in output.text()


async def test_exclude_beside_contains_counts_the_matches_it_left_out() -> None:
    output = await found({"contains": "sync", "exclude": "finished"})
    assert shown(output) == ["[Info] Sync started"]
    assert (output.lines_excluded, output.lines_searched) == (1, 5)
    assert output.text().splitlines()[0] == "docker main: 1 matching lines of web, of 5 searched"
    nothing = await found({"contains": "sync", "exclude": "sync"})
    assert (nothing.lines, nothing.lines_excluded, nothing.lines_searched) == ([], 2, 4)


@pytest.mark.parametrize("beside", [{}, {"contains": "line"}])
async def test_exclude_asks_once_for_all_docker_is_asked_for_whatever_its_text(
    beside: dict[str, Any],
) -> None:
    texts = [f"line {i}" if i % 2 else "" for i in range(400)]
    for unwanted in ("line 3", "line", "nothing like it"):
        _, engine = await logs(texts, {"lines": 100, "exclude": unwanted, **beside})
        assert engine.tails == ["2000"], unwanted
    # Without it, what was asked before is asked: the blank lines' second request too.
    _, engine = await logs(texts, {"lines": 100, **beside})
    assert engine.tails == ["100", "250"]


async def test_a_marker_s_number_and_the_cut_notice_are_not_left_out_by() -> None:
    long = "x" * 600
    output = await found({"exclude": "truncated"}, [long, "a truncated line"])
    assert output.lines_excluded == 1
    texts = ["from 192.0.2.50", "from 198.51.100.7", "plain"]
    with markers.numbering(markers.Table()):
        output, _ = await logs(texts, {"exclude": "[redacted-ip]"})
        assert (shown(output), output.lines_excluded) == (["plain"], 2)
        for needle in ("~", "[redacted-ip~", "-1]"):
            none, _ = await logs(texts, {"exclude": needle})
            assert none.lines_excluded == 0


ARGUMENTS_WITH_EXCLUDE: list[dict[str, Any]] = [
    {"lines": 100},
    {"lines": 100, "contains": "user"},
    {"lines": 100, "contains": "o"},
    {"lines": 1, "offset": 1},
    {"lines": 2, "offset": 1, "contains": "logged"},
    {"lines": 100, "since": "2026-12-24T06:01:00Z"},
    {"lines": 2, "offset": 1, "since": "2026-12-24T06:01:00Z", "contains": "e"},
]


@pytest.mark.parametrize("beside", ARGUMENTS_WITH_EXCLUDE)
@pytest.mark.parametrize(("value", "marker", "held"), HIDDEN)
async def test_nothing_of_a_hidden_value_can_be_found_out_by_what_exclude_leaves_out(
    value: str, marker: str, held: HeldSecrets | None, beside: dict[str, Any]
) -> None:
    """The answer, its count of lines left out included, is that of a log that only ever held the
    marker: whatever is asked, the hidden value plays no part in it."""
    hidden = world(value, held)
    plain = world(marker, None)
    tried = [value, value.lower(), value.upper(), *pieces(value)]
    for needle in [*tried, marker, marker.lower()]:
        a, asked_a = await hidden({**beside, "exclude": needle})
        b, asked_b = await plain({**beside, "exclude": needle})
        # The same requests too: how far back a call reads tells nothing of the value.
        assert asked_a == asked_b, needle
        assert a.model_dump() == b.model_dump(), needle
        assert a.text() == b.text(), needle


async def test_reading_on_with_exclude_skips_no_line_and_repeats_none() -> None:
    texts = [
        "" if i % 7 == 0 else f"progress {i}" if 20 <= i < 60 or i % 3 == 0 else f"kept {i:03d}"
        for i in range(120)
    ]
    seen: list[str] = []
    sizes: list[int] = []
    excluded = 0
    offset: int | None = 0
    for _ in range(len(texts)):
        if offset is None:
            break
        output, _ = await logs(texts, {"lines": 10, "offset": offset, "exclude": "PROGRESS"})
        seen = [*shown(output), *seen]
        sizes.append(len(output.lines))
        excluded += output.lines_excluded or 0
        offset = output.next_offset
    assert offset is None
    assert seen == [t for t in texts if t.startswith("kept")]
    assert excluded == sum(t.startswith("progress") for t in texts)
    assert sizes[:-1] == [10] * (len(sizes) - 1)  # every page but the oldest is full


@pytest.mark.parametrize(
    "beside",
    [
        {},
        {"contains": "kept"},
        {"contains": "0"},
        {"since": "2026-12-24T06:00:00Z"},
        {"since": "2026-12-24T06:00:00Z", "contains": "kept"},
    ],
)
async def test_a_page_cut_for_size_with_exclude_is_read_on_from_the_right_line(
    beside: dict[str, Any],
) -> None:
    texts = [f"progress {i}" if i % 3 else f"kept {i:03d}" for i in range(90)]
    asked: dict[str, Any] = {"lines": 30, "exclude": "progress", **beside}
    seen: list[str] = []
    offset: int | None = 0
    for _ in range(len(texts)):
        if offset is None:
            break
        arguments = {**asked, "offset": offset}
        output, _ = await logs(texts, arguments)
        spec = tool(DOCKER, "docker_logs")
        fitted = fit(
            output,
            spec.input_model.model_validate({"container": "web", **arguments}),
            lambda out, structured, note: len(structured["lines"]) * 100,
            300,
        )
        if fitted is not None and len(output.lines) > 3:
            assert isinstance(fitted.output, dk.Logs)
            output = fitted.output
        seen = [*shown(output), *seen]
        offset = output.next_offset
    assert offset is None
    assert seen == [t for t in texts if t.startswith("kept") and beside.get("contains", "") in t]


async def test_exclude_reads_back_until_as_many_lines_as_asked_for_are_left() -> None:
    texts = [f"kept {i:03d}" for i in range(80)] + [f"progress {i}" for i in range(1_800)]
    output, engine = await logs(texts, {"lines": 50, "exclude": "progress"})
    assert shown(output) == [f"kept {i:03d}" for i in range(30, 80)]
    assert (output.lines_excluded, output.lines_read, output.next_offset) == (1_800, 1_880, 1_850)
    assert output.count_reached
    assert not output.reach_limited
    assert engine.tails == ["2000"]
    assert (
        "1800 lines that hold the `exclude` text left out, of the 1850 lines looked at"
        in output.text()
    )


async def test_a_log_that_starts_within_the_lines_read_says_it_has_no_more() -> None:
    output, _ = await logs(
        ["kept one"] + [f"progress {i}" for i in range(300)], {"lines": 50, "exclude": "progress"}
    )
    assert (shown(output), output.lines_excluded) == (["kept one"], 300)
    assert (output.older_lines_unread, output.reach_limited, output.next_offset) == (
        False,
        False,
        None,
    )
    assert "fewer lines than asked for: the log has no more" in output.text()


async def test_the_most_lines_docker_is_asked_for_is_said_as_the_end() -> None:
    texts = ["kept old"] + [f"progress {i}" for i in range(2_100)]
    output, _ = await logs(texts, {"lines": 50, "exclude": "progress"})
    assert (output.lines, output.lines_excluded, output.lines_read) == ([], 2_000, 2_000)
    assert (output.older_lines_unread, output.reach_limited, output.next_offset) == (
        True,
        True,
        None,
    )
    assert output.looked_back_to == stamp(101)  # the oldest line looked at, though left out
    said = output.text()
    assert "Docker's last 2000 lines were read" in said
    assert "fewer lines than asked for: older ones were not read" in said
    assert "MCParr reads at most the last 2000 lines, and older ones may exist" in said


async def test_a_page_of_only_excluded_lines_after_an_offset_is_not_past_the_end() -> None:
    texts = [f"progress {i}" for i in range(30)] + ["kept"]
    output, _ = await logs(texts, {"lines": 5, "offset": 1, "exclude": "progress"})
    assert (output.lines, output.lines_excluded, output.lines_held) == ([], 30, None)


async def test_a_page_after_an_exclude_page_may_show_no_line() -> None:
    texts = [f"progress {i}" for i in range(40)] + [f"kept {i}" for i in range(10)]
    arguments = {"lines": 10, "exclude": "progress"}
    output, _ = await logs(texts, arguments)
    assert (len(output.lines), output.next_offset, output.older_lines_cut) == (10, 10, 40)
    asked = tool(DOCKER, "docker_logs").input_model.model_validate(
        {"container": "web", **arguments}
    )
    assert read_on_note(output, asked) == (
        "Ask with offset=10 to read on; the next page may show no line."
    )


async def test_lines_too_long_to_read_far_back_are_read_as_without_exclude() -> None:
    texts = [f"kept {i:04d} " + "x " * 5_000 for i in range(1_800)]
    texts[-2] = "progress " + "x " * 5_000
    output, engine = await logs(texts, {"lines": 5, "exclude": "progress"})
    assert engine.tails == ["2000", "5"]
    assert output.read_back_too_large
    assert [t[:9] for t in shown(output)] == ["kept 1795", "kept 1796", "kept 1797", "kept 1799"]
    assert (output.lines_excluded, output.next_offset) == (1, 5)  # reading on goes on
    assert "more than MCParr reads at once" in output.text()
    older, _ = await logs(texts, {"lines": 5, "offset": 5, "exclude": "progress"})
    assert [t[:9] for t in shown(older)][-1] == "kept 1794"
    # Without exclude nothing is said of it, and a since reads as before.
    plain, _ = await logs(texts, {"lines": 5})
    assert "read_back_too_large" not in plain.model_dump()
    with pytest.raises(ResponseTooLarge):
        await logs(texts, {"lines": 5, "exclude": "progress", "since": "2026-12-24T06:00:00Z"})


def test_exclude_is_free_text_of_a_bounded_length() -> None:
    schema = dk.LogsInput.model_json_schema()["properties"]["exclude"]
    assert schema["x-mcparr-free-text"] is True
    assert schema["anyOf"][0] == {"maxLength": 100, "minLength": 1, "type": "string"}
    for bad in ("", "x" * 101, ["a"]):
        with pytest.raises(ValidationError):
            dk.LogsInput.model_validate({"container": "web", "exclude": bad})


@pytest.mark.parametrize(
    ("arguments", "masked"),
    [
        ({"lines": 50, "exclude": "nothing like it"}, 51),  # one older line, to see there is one
        ({"lines": 50, "exclude": "progress"}, 101),
        ({"lines": 50, "offset": 10, "exclude": "progress"}, 111),
    ],
)
async def test_with_exclude_only_the_lines_looked_at_are_masked(
    arguments: dict[str, Any], masked: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Masking is what a call costs: the 2,000 lines Docker is asked for are not all masked."""
    seen: list[bytes] = []
    real = dk._line

    def counting(stream: Any, raw: bytes, **kwargs: Any) -> dk.LogLine:
        seen.append(raw)
        return real(stream, raw, **kwargs)

    monkeypatch.setattr(dk, "_line", counting)
    texts = [f"progress {i}" if i % 2 else f"kept {i}" for i in range(2_000)]
    output, _ = await logs(texts, arguments)
    assert len(output.lines) == 50
    assert len(seen) == len(set(seen)) == masked
    assert output.lines_read == 2_000


async def test_lines_older_than_an_exclude_window_that_are_all_blank_are_not_read_on_to() -> None:
    texts = [""] * 30 + [f"kept {i}" for i in range(10)]
    output, _ = await logs(texts, {"lines": 10, "exclude": "progress"})
    assert (len(output.lines), output.older_lines_cut, output.next_offset) == (10, 0, None)
    output, _ = await logs(["older", *texts], {"lines": 10, "exclude": "progress"})
    assert (output.older_lines_cut, output.next_offset) == (31, 10)


async def test_a_line_looked_at_twice_is_masked_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page past the end looks at every line to skip it, and again to count the blank ones."""
    seen: list[bytes] = []
    real = dk._line

    def counting(stream: Any, raw: bytes, **kwargs: Any) -> dk.LogLine:
        seen.append(raw)
        return real(stream, raw, **kwargs)

    monkeypatch.setattr(dk, "_line", counting)
    texts = ["", *(f"kept {i}" for i in range(100))]
    output, _ = await logs(texts, {"lines": 10, "offset": 500, "exclude": "progress"})
    assert (output.lines_held, output.blank_lines_read) == (100, 1)
    assert len(seen) == 101


async def test_the_lines_left_out_are_counted_among_the_lines_looked_at() -> None:
    """Far more of the log holds the text than the call looked at: the count says of what."""
    texts = [f"progress {i}" for i in range(1_500)] + [f"kept {i}" for i in range(297)]
    texts += [f"progress late {i}" for i in range(3)]
    output, _ = await logs(texts, {"lines": 100, "exclude": "progress"})
    assert (output.lines_excluded, output.lines_looked_at, output.lines_read) == (3, 103, 1_800)
    assert "3 lines that hold the `exclude` text left out, of the 103 lines looked at" in (
        output.text()
    )
    plain, _ = await logs(texts, {"lines": 100})
    assert "lines_looked_at" not in plain.model_dump()


async def test_one_line_looked_at_is_said_in_the_singular() -> None:
    output, _ = await logs(["progress 1"], {"exclude": "progress"})
    assert "1 line that holds the `exclude` text left out, of the 1 line looked at" in output.text()


# --- where the masking runs -----------------------------------------------------------------------

LONG = [f"kept {i:04d} " + "x " * 5_000 for i in range(1_800)]
BLANKS = ["" if i % 2 else f"line {i}" for i in range(400)]
SHORT = [f"progress {i}" if i % 2 else f"kept {i}" for i in range(400)]
SINCE = "2026-12-24T06:00:00Z"


@pytest.mark.parametrize(
    ("texts", "arguments", "tty"),
    [
        (SHORT, {}, False),
        (BLANKS, {"lines": 100}, False),  # the blank lines' second request
        (SHORT, {"since": SINCE}, False),
        (SHORT, {"contains": "kept"}, False),
        (SHORT, {"exclude": "progress"}, False),
        (SHORT, {"exclude": "progress", "since": SINCE, "contains": "kept", "offset": 3}, False),
        (SHORT, {"exclude": "progress", "offset": 1_000}, False),
        (LONG, {"lines": 500, "offset": 1_000, "exclude": "nomatch"}, False),  # too large
        (LONG, {"lines": 500, "offset": 1_000, "exclude": "nomatch"}, True),
        ([*LONG[:-600], *[""] * 600], {"lines": 500, "exclude": "nomatch"}, False),
        (SHORT, {"exclude": "progress"}, True),
    ],
)
async def test_no_line_is_masked_on_the_event_loop_on_any_path(
    texts: list[str], arguments: dict[str, Any], tty: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_loop: list[bool] = []
    loop_thread = threading.get_ident()
    real = dk._line

    def watched(stream: Any, raw: bytes, **kwargs: Any) -> dk.LogLine:
        on_loop.append(threading.get_ident() == loop_thread)
        return real(stream, raw, **kwargs)

    monkeypatch.setattr(dk, "_line", watched)
    await run_log(texts, arguments, tty=tty)
    assert on_loop
    assert not any(on_loop)


async def run_log(
    texts: list[str], arguments: dict[str, Any], *, tty: bool
) -> tuple[dk.Logs, Engine]:
    engine = TtyEngine(texts) if tty else Engine(texts)
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(tty=tty), LOGS: engine},
        {"container": "web", **arguments},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    return output, engine


class TtyEngine(Engine):
    """A container with a TTY: the lines with their times, and no frames."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        content = super().__call__(request).content
        return httpx.Response(200, content=b"".join(part for _, part in dk.frames(content)))


@pytest.mark.parametrize("tty", [False, True])
async def test_the_read_as_without_exclude_is_what_a_call_without_it_reads(tty: bool) -> None:
    """Lines too long to read far back, with and without a TTY: the same requests after the one
    that was too large, the same lines, and reading on goes on."""
    texts = list(LONG)
    texts[-2] = "progress " + "x " * 5_000
    output, engine = await run_log(texts, {"lines": 5, "exclude": "progress"}, tty=tty)
    assert engine.tails == ["2000", "5"]
    assert output.read_back_too_large
    assert [t[:9] for t in shown(output)] == ["kept 1795", "kept 1796", "kept 1797", "kept 1799"]
    assert (output.lines_excluded, output.lines_looked_at, output.next_offset) == (1, 5, 5)
    older, _ = await run_log(texts, {"lines": 5, "offset": 5, "exclude": "progress"}, tty=tty)
    assert [t[:9] for t in shown(older)] == [f"kept {n}" for n in range(1790, 1795)]


@pytest.mark.parametrize("tty", [False, True])
async def test_the_read_as_without_exclude_asks_again_for_blank_lines_too(tty: bool) -> None:
    texts = [*LONG[:-20], *["" if i % 2 else f"line {i}" for i in range(20)]]
    output, engine = await run_log(texts, {"lines": 10, "exclude": "nomatch"}, tty=tty)
    _, plain = await run_log(texts, {"lines": 10}, tty=tty)
    assert engine.tails == ["2000", *plain.tails]
    assert len(plain.tails) == 2
    assert len(output.lines) == 10


@pytest.mark.parametrize("arguments", [{"exclude": "nomatch"}, {"since": SINCE}])
async def test_a_cancelled_call_stops_masking_and_frees_its_thread(
    arguments: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two calls that would mask for 20 s each are cancelled; a third, waiting for a thread, is
    cancelled too, and a small call after them is not kept waiting."""
    real = dk._line
    started_on: list[bytes] = []

    def slow(stream: Any, raw: bytes, **kwargs: Any) -> dk.LogLine:
        started_on.append(raw)
        time.sleep(0.01)
        return real(stream, raw, **kwargs)

    monkeypatch.setattr(dk, "_line", slow)
    texts = [f"line {i}" for i in range(2_000)]
    every = {"lines": 500, "offset": 1_400, **arguments}
    began = time.perf_counter()
    async with anyio.create_task_group() as group:
        for _ in range(3):
            group.start_soon(run_log_quietly, texts, every)
        await anyio.sleep(0.3)
        assert dk.POOL.statistics().borrowed_tokens == 2
        assert dk.POOL.statistics().tasks_waiting == 1
        group.cancel_scope.cancel()
    assert time.perf_counter() - began < 3
    done = len(started_on)
    small, _ = await run_log(["one"], {}, tty=False)
    assert shown(small) == ["one"]
    assert time.perf_counter() - began < 4
    assert len(started_on) == done + 1  # no thread went on masking


async def run_log_quietly(texts: list[str], arguments: dict[str, Any]) -> None:
    await run_log(texts, arguments, tty=False)
