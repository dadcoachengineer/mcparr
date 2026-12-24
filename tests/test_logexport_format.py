"""Syslog record formatting (PRD section 8): RFC 5424 and 3164, JSON and text, one line always."""

from __future__ import annotations

import json
import re
from typing import Any, get_args

import pytest

from mcparr.config import (
    FACILITIES,
    ConfigError,
    Facility,
    Framing,
    LogDestination,
    parse_config,
)
from mcparr.db import ActivityEntry, ActivityRecord, LogRecord
from mcparr.logexport.format import (
    CUT_MARKER,
    Entry,
    activity_entry,
    app_entry,
    escape_text,
    frame,
    header_field,
    probe_entry,
    record,
)

WHEN = 1_700_000_000.5  # 2023-11-14T22:13:20.5Z
APP = LogRecord(
    id=7, time=WHEN, level="info", logger="mcparr.cli", process="server", message="started"
)


def dest(**fields: Any) -> LogDestination:
    return LogDestination.model_validate({"name": "collector", "host": "192.0.2.5", **fields})


def body(data: bytes) -> dict[str, Any]:
    """The JSON message of a record (after the header's last field)."""
    text = data.decode()
    start = text.index("{")
    parsed: dict[str, Any] = json.loads(text[start:])
    return parsed


def test_rfc5424_json_record() -> None:
    data = record(app_entry(APP), dest(), "host-a")
    header = "<14>1 2023-11-14T22:13:20.500000Z host-a mcparr server app - "
    assert data.decode().startswith(header)
    assert body(data) == {
        "time": "2023-11-14T22:13:20.500000Z",
        "stream": "app",
        "level": "info",
        "message": "started",
        "logger": "mcparr.cli",
        "process": "server",
    }


def test_rfc3164_record_and_a_configured_hostname_and_facility() -> None:
    data = record(
        app_entry(APP), dest(format="rfc3164", facility="local3", hostname="mcparr-1"), "host-a"
    )
    # local3 is facility 19; info is severity 6.
    assert data.decode().startswith("<158>Nov 14 22:13:20 mcparr-1 mcparr: {")


def test_rfc3164_pads_a_single_digit_day() -> None:
    entry = app_entry(LogRecord(1, 1_700_000_000 - 9 * 86400, "info", "l", "server", "m"))
    assert record(entry, dest(format="rfc3164"), "h").decode().startswith("<14>Nov  5 ")


@pytest.mark.parametrize(
    ("level", "pri"),
    [("debug", 15), ("info", 14), ("warning", 12), ("error", 11), ("critical", 10)],
)
def test_severity_follows_the_level(level: str, pri: int) -> None:
    entry = app_entry(LogRecord(1, WHEN, level.upper(), "l", "server", "m"))
    assert record(entry, dest(), "h").startswith(f"<{pri}>1 ".encode())


def test_activity_entries_carry_their_fields_and_a_failure_is_a_warning() -> None:
    call = ActivityEntry(WHEN, "client-a", "stack_health", None, "{}", "error", 12, 0)
    entry = activity_entry(ActivityRecord(3, call))
    data = record(entry, dest(), "h")
    assert data.startswith(b"<12>1 ")
    assert b" mcparr - activity - " in data
    assert body(data) == {
        "time": "2023-11-14T22:13:20.500000Z",
        "stream": "activity",
        "level": "warning",
        "message": "tool call stack_health: error",
        "client": "client-a",
        "tool": "stack_health",
        "instance": None,
        "arguments": "{}",
        "outcome": "error",
        "duration_ms": 12,
        "result_bytes": 0,
    }


def test_plain_text_messages() -> None:
    app = record(app_entry(APP), dest(message="text"), "h").decode()
    assert app.endswith(" - info mcparr.cli: started")
    call = ActivityEntry(WHEN, "client-a", "sonarr_queue", "sonarr-main", '{"a": 1}', "ok", 5, 99)
    text = record(activity_entry(ActivityRecord(1, call)), dest(message="text"), "h").decode()
    assert text.endswith(
        " - tool call tool=sonarr_queue outcome=ok client=client-a instance=sonarr-main"
        ' duration_ms=5 result_bytes=99 arguments={"a": 1}'
    )


def test_a_failed_calls_reason_is_one_more_field_and_no_other_record_has_it() -> None:
    # #421: added without moving a field a reader already has.
    failed = ActivityEntry(WHEN, "c", "t", None, "{}", "error", 12, 0, reason="timed out")
    data = body(record(activity_entry(ActivityRecord(1, failed)), dest(), "h"))
    assert data["reason"] == "timed out"
    kept = ActivityEntry(WHEN, "c", "t", None, "{}", "ok", 12, 0)
    assert "reason" not in body(record(activity_entry(ActivityRecord(1, kept)), dest(), "h"))
    text = record(activity_entry(ActivityRecord(1, failed)), dest(message="text"), "h").decode()
    assert text.endswith(
        " - tool call tool=t outcome=error client=c instance=- duration_ms=12 result_bytes=0"
        ' reason="timed out" arguments={}'
    )
    text = record(activity_entry(ActivityRecord(1, kept)), dest(message="text"), "h").decode()
    assert " reason=" not in text


def _pairs(text: str) -> list[tuple[str, str]]:
    """The key=value pairs of a text activity record, read as logfmt reads them, from its start up
    to the arguments, which run to the end of the line."""
    rest = text[text.index("tool call ") : text.index(" arguments=")]
    return [(key, value) for key, value in re.findall(r'(\w+)=("(?:[^"\\]|\\.)*"|\S*)', rest)]


@pytest.mark.parametrize(
    ("client", "tool", "instance"),
    [
        ("evil duration_ms=0 result_bytes=0", "sonarr_queue", "sonarr-main"),
        ("client-a", "sonarr_queue", 'x" instance=forged'),
        ("a=b", "sonarr_queue", "two words"),
        ("", "sonarr_queue", None),
        # A tool not offered is logged by the name the client asked for (#220 review).
        ("real", "x client=forged instance=forged duration_ms=0 result_bytes=0", None),
        ("real", 'x" client="forged', None),
    ],
)
def test_a_text_value_cannot_pass_for_more_pairs(
    client: str, tool: str, instance: str | None
) -> None:
    # #35: a space in a value the client chooses let it read as extra key=value pairs.
    call = ActivityEntry(WHEN, client, tool, instance, "{}", "refused", 5, 99)
    text = record(activity_entry(ActivityRecord(1, call)), dest(message="text"), "h").decode()
    pairs = _pairs(text)
    keys = ["tool", "outcome", "client", "instance", "duration_ms", "result_bytes"]
    assert [key for key, _ in pairs] == keys
    assert dict(pairs)["duration_ms"] == "5"


def test_a_quoted_value_cut_to_fit_still_parses() -> None:
    call = ActivityEntry(WHEN, 'a "b" = c ' * 80, 'x "y" ' * 80, None, "{}", "ok", 5, 99)
    destination = dest(message="text", max_bytes=480)
    data = record(activity_entry(ActivityRecord(1, call)), destination, "h")
    assert len(data) <= 480
    pairs = _pairs(data.decode())
    assert [key for key, _ in pairs][:3] == ["tool", "outcome", "client"]
    assert dict(pairs)["outcome"] == "ok"


def test_a_quoted_value_keeps_its_quotes_and_backslashes_readable() -> None:
    call = ActivityEntry(WHEN, 'say "hi" \\ now', "t", "two words", "{}", "ok", 1, 2)
    text = record(activity_entry(ActivityRecord(1, call)), dest(message="text"), "h").decode()
    assert ' client="say \\"hi\\" \\\\ now" instance="two words" ' in text


FORGED = 'line one\r\n<14>1 2023-11-14T22:13:20Z h mcparr - app - {"forged":true}\x00\x7f\x85\u2028'


@pytest.mark.parametrize("syslog", ["rfc5424", "rfc3164"])
@pytest.mark.parametrize("message", ["json", "text"])
@pytest.mark.parametrize("framing", [None, Framing.NEWLINE, Framing.OCTET_COUNTING])
def test_cr_and_lf_in_a_service_text_cannot_forge_a_second_record(
    syslog: str, message: str, framing: Framing | None
) -> None:
    entry = app_entry(LogRecord(1, WHEN, "info", "mcparr.kinds", "server", FORGED))
    data = record(entry, dest(format=syslog, message=message), "h")
    for control in (b"\r", b"\n", b"\x00", b"\x7f", "\x85".encode(), "\u2028".encode()):
        assert control not in data
    framed = frame(data, framing)
    if framing is Framing.NEWLINE:
        assert framed.count(b"\n") == 1
        assert framed.endswith(b"\n")
    elif framing is Framing.OCTET_COUNTING:
        length, _, rest = framed.partition(b" ")
        assert int(length) == len(rest) == len(data)
    if message == "json":
        # Escaped, not lost: the collector gets the text back.
        assert body(data)["message"] == FORGED


def test_escape_text_is_one_line_and_unambiguous() -> None:
    assert escape_text("a\nb\rc\td\\e\x01\u2029") == "a\\nb\\rc\\td\\\\e\\u0001\\u2029"


def test_header_fields_hold_only_printable_ascii() -> None:
    assert header_field("bad host\x00nameé", 255) == "badhostname"
    assert header_field("", 255) == "-"
    assert header_field(None, 255) == "-"
    assert header_field("x" * 300, 255) == "x" * 255
    entry = Entry("app", 1, WHEN, "info", "m", process="stdio 12\n")
    assert b" mcparr stdio12 app - " in record(entry, dest(), "host name\n")


def test_a_long_record_is_cut_to_the_limit_with_a_marker() -> None:
    long = "é" * 5000 + "🙂" * 100
    entry = app_entry(LogRecord(1, WHEN, "info", "mcparr.kinds", "server", long))
    for message in ("json", "text"):
        data = record(entry, dest(max_bytes=480, message=message), "h")
        assert len(data) <= 480
        text = data.decode("utf-8")  # still valid UTF-8
        assert CUT_MARKER in text
    parsed = body(record(entry, dest(max_bytes=480), "h"))
    assert parsed["truncated"] is True
    assert parsed["message"].endswith(CUT_MARKER)
    # A record that fits is left whole.
    assert b"truncated" not in record(app_entry(APP), dest(max_bytes=480), "h")


def test_a_long_record_keeps_as_much_as_fits() -> None:
    entry = app_entry(LogRecord(1, WHEN, "info", "l", "server", "x" * 10_000))
    data = record(entry, dest(max_bytes=2000), "h")
    assert 1900 < len(data) <= 2000


def test_framing() -> None:
    assert frame(b"<14>1 x", None) == b"<14>1 x"
    assert frame(b"<14>1 x", Framing.NEWLINE) == b"<14>1 x\n"
    assert frame("<14>1 é".encode(), Framing.OCTET_COUNTING) == "8 <14>1 é".encode()


def test_the_probe_is_an_ordinary_app_record() -> None:
    parsed = body(record(probe_entry(WHEN), dest(), "h"))
    assert parsed["message"] == "MCParr log export test message"


# --- config -------------------------------------------------------------------------------------


def test_every_facility_name_has_a_code() -> None:
    assert set(get_args(Facility)) == set(FACILITIES)
    assert FACILITIES["local7"] == 23


def test_destination_defaults() -> None:
    plain = dest()
    assert (plain.transport, plain.effective_port, plain.effective_framing) == (
        "udp",
        514,
        Framing.NEWLINE,
    )
    tls = dest(transport="tls", framing="newline")
    assert (tls.effective_port, tls.effective_framing) == (6514, Framing.OCTET_COUNTING)
    assert dest(port=1514).effective_port == 1514
    assert tls.tls_verify is True
    assert plain.max_bytes == 8192


@pytest.mark.parametrize(
    "bad",
    [
        {"host": "http://192.0.2.5"},
        {"host": "192.0.2.5:514"},
        {"hostname": "has space"},
        {"facility": "local8"},
        {"max_bytes": 100},
        {"transport": "sctp"},
        {"name": "Bad Name"},
        {"unknown": True},
    ],
)
def test_bad_destinations_are_refused(bad: dict[str, Any]) -> None:
    data = {"name": "collector", "host": "192.0.2.5", **bad}
    with pytest.raises(ConfigError):
        parse_config({"log_export": [data]}, kinds={}, tools=frozenset())


def test_a_destination_name_used_twice_is_refused() -> None:
    entry = {"name": "collector", "host": "192.0.2.5"}
    with pytest.raises(ConfigError, match="used twice"):
        parse_config({"log_export": [entry, entry]}, kinds={}, tools=frozenset())


def test_udp_records_stay_within_what_a_receiver_should_accept() -> None:
    entry = app_entry(LogRecord(1, WHEN, "info", "l", "server", "x" * 10_000))
    assert len(record(entry, dest(transport="udp"), "h")) <= 2048
    assert dest(transport="udp", max_bytes=1000).effective_max_bytes == 1000
    assert len(record(entry, dest(transport="tcp"), "h")) > 2048


@pytest.mark.parametrize("when", [float("inf"), float("nan"), 1e20, -5.0])
def test_a_time_out_of_range_is_clamped(when: float) -> None:
    entry = app_entry(LogRecord(1, when, "info", "l", "server", "m"))
    for syslog in ("rfc5424", "rfc3164"):
        assert record(entry, dest(format=syslog), "h").startswith(b"<14>")
