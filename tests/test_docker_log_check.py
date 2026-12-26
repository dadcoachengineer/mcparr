"""The log check (#480): what MCParr would hide in a container's recent log, as counts only.

Each test sends fixture lines through the same path ``docker_logs`` reads them by."""

from __future__ import annotations

import json
from typing import Any

import pytest
from kind_harness import FakeContext, tool
from test_kind_docker import MUXED, frame, inspection

from mcparr.kinds import common
from mcparr.kinds import docker as dk
from mcparr.kinds import docker_check as check
from mcparr.kinds.docker import DOCKER
from mcparr.kinds.docker_check import Counts, check_log, count_markers
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.tools.registry import BadArguments, NotFound

pytestmark = pytest.mark.anyio

STAMP = "2026-12-25T10:00:00Z "


def log(*lines: str) -> bytes:
    return b"".join(frame(1, (STAMP + line + "\n").encode()) for line in lines)


def context(
    content: bytes, name: str = "web", options: dict[str, Any] | None = None
) -> FakeContext:
    spec = tool(DOCKER, "docker_logs")
    return FakeContext(
        DOCKER,
        spec,
        {f"/containers/{name}/json": inspection(name), f"/containers/{name}/logs": content},
        options={"log_containers": ["web"]} if options is None else options,
    )


async def counted(*lines: str, **kw: Any) -> Counts:
    found = await check_log(context(log(*lines), **kw), "main", "web")
    return found.counts


# Each marker, and the pass of the redactor that writes it: one line each. What the table says a
# row is, is what these lines show.
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("GET https://example.org/api/v3/series?page=1 200", Counts()),
        ("see www.example.org/path and nas.example.org ok", Counts()),
        ("plain line 1.2.3 nothing", Counts()),
        ("t https://tracker.example.net/abc/announce?x=1", Counts(tracker_links=1)),
        (
            "tr=https%3A%2F%2Ftracker.example.net%2Fannounce%3Fpasskey%3Dabcdef1234567890",
            Counts(tracker_links=1),
        ),
        ("fetch http://admin:hunter2pass@example.org/feed", Counts(links_with_login=1)),
        ("fetch http://admin@example.org/feed", Counts(links_with_login=1)),
        ("mail alice@example.org sent", Counts(emails=1)),
        ("from 192.0.2.44 and 2001:db8::1", Counts(addresses=2)),
        ("https://example.org/api?apikey=abcdef1234567890abcd", Counts(other_values=1)),
        ("Authorization: Bearer abcdef1234567890abcdef", Counts(other_values=1)),
        ("Cookie: session=abcdef1234; other=1", Counts(other_values=1)),
        ("password=hunter2 failed", Counts(other_values=1)),
        ("hash 0123456789abcdef0123456789abcdef0123", Counts(other_values=1)),
        ("dl https://example.org/download/aB3dE5gH7jK9mN1p/file.torrent", Counts(other_values=1)),
        (
            "ftp://bob:pw@192.0.2.5/x",
            Counts(links_with_login=1, addresses=1),
        ),
    ],
)
async def test_each_marker_is_counted_as_what_it_is(line: str, expected: Counts) -> None:
    assert await counted(line) == expected


async def test_a_link_that_is_left_as_it_is_is_not_counted_as_a_link() -> None:
    assert await counted("a https://example.org/x and https://example.net/y") == Counts()


async def test_the_text_of_a_marker_the_log_holds_is_not_a_finding() -> None:
    assert await counted("literal [REDACTED] and [REDACTED-IP] and [REDACTED-URL] here") == Counts()
    assert await counted("literal [REDACTED] and from 192.0.2.44") == Counts(addresses=1)
    # Text that reads like a sentinel of the numbering is no marker either.
    assert await counted("x [REDACTED-IP~0123abcd] y [REDACTED-EMAIL^89abcdef]") == Counts()


async def test_a_finding_is_not_cancelled_by_a_marker_the_log_holds() -> None:
    # The first line's own text beyond the 8 KiB a line is read to, and a hidden password in it.
    long_line = "password=hunter2 " + "x" * 9000 + " [REDACTED]"
    found = await counted(long_line, "plain [REDACTED] text", "password=hunter3")
    assert found == Counts(other_values=2)
    # Own markers on the same line as a finding, more of them than there are findings.
    assert await counted("[REDACTED] [REDACTED] [REDACTED] password=hunter2") == Counts(
        other_values=1
    )


async def test_a_marker_inside_a_value_is_a_value_the_masker_hides() -> None:
    assert await counted("token=abc[REDACTED]def ok") == Counts(other_values=1)


async def test_a_value_held_by_mcparr_is_counted_and_never_returned() -> None:
    value = "held-value-for-the-check-0000"
    with holding(HeldSecrets([value])):
        found = await check_log(context(log(f"x {value} y", f"{value} again")), "main", "web")
    assert found.counts == Counts(other_values=2)
    assert value not in repr(found)


async def test_it_counts_by_the_very_path_docker_logs_reads_by() -> None:
    lines = [
        "GET https://example.org/x 200",
        "http://admin:hunter2pass@example.org/f",
        "mail a@example.org from 192.0.2.4 token aB3dE5gH7jK9mN1pQ3sT5vX7zA9",
        "t https://tracker.example.net/announce?k=1",
        "",
        "Cookie: a=b",
    ]
    content = log(*lines)
    ctx = context(content)
    found = await check_log(ctx, "main", "web")
    # The tool, on the same bytes: its lines are the ones the check counted.
    from kind_harness import call

    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), "/containers/web/logs": content},
        {"container": "web", "lines": 500},
        options={"log_containers": ["web"]},
    )
    assert isinstance(output, dk.Logs)
    from_the_tool = sum((count_markers(common.as_read(ln.text)) for ln in output.lines), Counts())
    assert found.counts == from_the_tool
    assert found.counts == Counts(
        tracker_links=1, links_with_login=1, emails=1, addresses=1, other_values=2
    )
    assert found.lines_read == len(output.lines)


async def test_the_masking_the_check_counts_is_the_masking_the_tool_does() -> None:
    # If the tool's line masking changes, so must the counts: the check has no masking of its own.
    import inspect

    source = inspect.getsource(check)
    for banned in ("redact(", "mask_text", "fence(", "Masker"):
        assert banned not in source


async def test_it_sends_the_two_reads_docker_logs_sends_and_no_others() -> None:
    ctx = context(MUXED)
    await check_log(ctx, "main", "web")
    assert [(r.method, r.url.path) for r in ctx.sent] == [
        ("GET", "/containers/web/json"),
        ("GET", "/containers/web/logs"),
    ]
    assert dict(ctx.sent[1].url.params) == {
        "stdout": "true",
        "stderr": "true",
        "timestamps": "true",
        "tail": "500",
    }


async def test_a_container_that_is_not_ticked_is_read_while_one_condition_allows_it() -> None:
    found = await check_log(context(log("a@example.org"), options={}), "main", "web")
    assert found.listed is False
    assert found.counts == Counts(emails=1)
    ticked = await check_log(context(log("a@example.org")), "main", "web")
    assert ticked.listed is True


async def test_with_the_condition_off_an_unticked_container_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(check, "CHECK_UNTICKED", False)
    ctx = context(log("a@example.org"), options={})
    with pytest.raises(BadArguments):
        await check_log(ctx, "main", "web")
    assert ctx.sent == []
    assert (await check_log(context(log("a@example.org")), "main", "web")).listed is True


async def test_an_id_that_resolves_to_another_container_is_refused() -> None:
    ctx = context(log("x"))
    ctx._answers = {"/containers/web/json": inspection("other"), "/containers/web/logs": b""}
    with pytest.raises(NotFound):
        await check_log(ctx, "main", "web")
    assert [r.url.path for r in ctx.sent] == ["/containers/web/json"]


@pytest.mark.parametrize("name", ["", "-web", "../info", "a/b", "web?x=1", "w" * 129])
async def test_a_name_that_is_not_a_docker_name_sends_nothing(name: str) -> None:
    ctx = context(log("x"))
    with pytest.raises(BadArguments):
        await check_log(ctx, "main", name)
    assert ctx.sent == []


async def test_the_answer_is_integers_and_a_flag_only() -> None:
    canary = "canary-line-text-0000"
    found = await check_log(
        context(log(f"{canary} mail a@example.org", "x https://u:p@example.org")), "main", "web"
    )
    assert canary not in repr(found)
    assert json.dumps(found.counts.__dict__)
    assert set(vars(found)) == {
        "lines_read",
        "lines_asked",
        "lines_checked",
        "lines_available",
        "counts",
        "already_hidden",
        "listed",
        "stopped",
    }


async def test_blank_lines_are_not_lines_read() -> None:
    found = await check_log(context(log("one", "", "   ", "two")), "main", "web")
    assert found.lines_read == 2
    assert found.lines_asked == 500


async def test_the_masking_stops_at_its_time_newest_first_and_the_thread_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    real = dk._line
    calls: list[float] = []
    seen_threads: set[int] = set()

    def slow(stream: Any, raw: bytes, **kw: Any) -> Any:
        seen_threads.add(threading.get_ident())
        time.sleep(0.05)
        calls.append(time.monotonic())
        return real(stream, raw, **kw)

    monkeypatch.setattr("mcparr.kinds.docker_check._line", slow)
    lines = [f"line {i}" for i in range(199)] + ["last a@example.org"]
    started = time.monotonic()
    found = await check_log(context(log(*lines)), "main", "web", seconds=0.3)
    took = time.monotonic() - started
    assert found.stopped == "time"
    assert found.lines_available == 200
    assert 0 < found.lines_checked < 200
    assert found.lines_read == found.lines_checked
    # Newest first: the one line with something in it is the newest, and was reached.
    assert found.counts.emails == 1
    assert took < 2.0
    # No thread goes on: nothing is masked after the answer.
    done = len(calls)
    time.sleep(0.3)
    assert len(calls) == done


async def test_a_log_over_the_byte_budget_stops_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(check, "CHECK_BYTES", 1000)
    found = await check_log(context(log(*["x" * 100] * 50)), "main", "web")
    assert found.stopped == "size"
    assert 0 < found.lines_checked < 15
    assert found.lines_available == 50


async def test_a_check_that_reaches_the_oldest_line_says_it_did() -> None:
    found = await check_log(context(log("a", "b")), "main", "web")
    assert found.stopped is None
    assert found.lines_checked == found.lines_available == 2


async def test_a_log_that_already_hides_a_value_says_so_apart_from_the_counts() -> None:
    found = await check_log(
        context(log("app says [REDACTED] here", "and [REDACTED-IP] and a@example.org")),
        "main",
        "web",
    )
    assert found.already_hidden == 2
    assert found.counts == Counts(emails=1)


INVISIBLE = ["\u200b", "\u200d", "\x00", "\x01", "\x7f", "\u202e", "\u2066", "\ufe0f", "\ufeff"]


@pytest.mark.parametrize("hidden", INVISIBLE)
async def test_a_marker_written_with_an_invisible_character_is_not_a_finding(hidden: str) -> None:
    broken = f"[REDA{hidden}CTED]"
    assert await counted(f"x {broken} y") == Counts()
    assert await counted(f"a ://{broken}@host b") == Counts()
    assert (
        await counted(f"[RED{hidden}ACTED-IP] [REDACTED-EM{hidden}AIL] [REDACTED-URL{hidden}]")
        == Counts()
    )
    assert (
        await counted(f"[REDACTED-IP~{hidden}0123abcd] [REDACTED-EMAIL^8{hidden}9abcdef]")
        == Counts()
    )
    # What the log writes is counted apart from the findings, in the form the fence leaves it.
    found = await check_log(context(log(f"x {broken} y")), "main", "web")
    # A variation selector the fence keeps leaves the text a different one: not a marker at all.
    assert found.already_hidden == (0 if hidden == "\ufe0f" else 1)
    assert found.counts == Counts()


async def test_a_real_finding_next_to_an_invisible_marker_is_still_counted() -> None:
    assert await counted("[REDA\u200bCTED] password=hunter2") == Counts(other_values=1)
    assert await counted("[REDA\u200bCTED] from 192.0.2.44") == Counts(addresses=1)


async def test_a_marker_over_the_cut_of_a_long_line_is_not_a_finding() -> None:
    for pad in range(8185, 8195):
        line = "q" * pad + " [REDACTED] [REDACTED-IP] tail"
        assert await counted(line) == Counts()


async def test_a_marker_the_log_writes_in_the_form_a_page_escapes_is_not_a_finding() -> None:
    assert await counted("x &#91;REDACTED] y &lbrack;REDACTED-IP] z") == Counts()
    assert await counted("x %5BREDACTED%5D y") == Counts()
    assert await counted("x \\u005bREDACTED] y") == Counts()


@pytest.mark.parametrize("seed", range(6))
async def test_random_text_without_a_secret_gives_no_count_at_all(seed: int) -> None:
    import random

    pieces = [
        "[REDACTED]",
        "[REDACTED-IP]",
        "[REDACTED-URL]",
        "[REDACTED-EMAIL]",
        "[REDACTED-HOST]",
        "[REDACTED-IP~0123abcd]",
        "[REDACTED-EMAIL^89abcdef]",
        "[REDA",
        "CTED]",
        "[",
        "]",
        "@",
        "q",
        "zz",
        " ",
        *INVISIBLE,
    ]
    rng = random.Random(seed)  # noqa: S311 - a test's text, no secret
    lines = ["".join(rng.choices(pieces, k=rng.randint(0, 14))) for _ in range(400)]
    found = await check_log(context(log(*lines)), "main", "web")
    assert found.counts == Counts()
