"""Uptime Kuma: one read (R1), its API key as a Basic password, and monitors without URLs (R4)."""

from __future__ import annotations

import base64
import threading
from urllib.parse import quote

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds import kuma as km
from mcparr.kinds.kuma import KUMA, REQUESTS
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety import masker
from mcparr.safety.fence import TRUNCATION_MARKER
from mcparr.safety.masker import Category
from mcparr.safety.urls import host_literals, url_literals
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:3001"
METRICS = "/metrics"
SECRET_URL = "https://watcher:fake-password-0000@203.0.113.5/health?token=fake-token-0000"


def labels(
    name: str,
    kind: str,
    *,
    monitor_id: int | None,
    url: str = "https://example.com",
    host: str = "null",
    port: str = "null",
) -> str:
    head = f'monitor_id="{monitor_id}",' if monitor_id is not None else ""
    return (
        f'{{{head}monitor_name="{name}",monitor_type="{kind}",monitor_url="{url}",'
        f'monitor_hostname="{host}",monitor_port="{port}"}}'
    )


def metrics(*monitor_lines: str, version: str = "2.0.2") -> bytes:
    """Metrics as Kuma serves them: process metrics, the version, request histograms, monitors."""
    return "\n".join(
        [
            "# HELP process_cpu_user_seconds_total Total user CPU time spent in seconds.",
            "# TYPE process_cpu_user_seconds_total counter",
            "process_cpu_user_seconds_total 12.5",
            "# HELP app_version The service version by package.json",
            "# TYPE app_version gauge",
            f'app_version{{version="{version}",major="2",minor="0",patch="2"}} 1',
            "# TYPE http_request_duration_seconds histogram",
            'http_request_duration_seconds_bucket{le="0.1",code="200",route="/metrics",'
            'method="GET"} 4',
            "# HELP monitor_status Monitor Status (1 = UP, 0= DOWN, 2= PENDING, 3= MAINTENANCE)",
            "# TYPE monitor_status gauge",
            *monitor_lines,
            "",
        ]
    ).encode()


WEB = labels("Web site", "http", monitor_id=1, url=SECRET_URL)
NAS = labels("Storage", "ping", monitor_id=2, host="198.51.100.7")
PATCH = labels("Updates", "keyword", monitor_id=3)
WAIT = labels("Backups", "push", monitor_id=4)
FULL = metrics(
    f"monitor_status{WEB} 1",
    f"monitor_response_time{WEB} 132",
    f"monitor_cert_is_valid{WEB} 1",
    f"monitor_cert_days_remaining{WEB} 45",
    f"monitor_status{NAS} 0",
    f"monitor_response_time{NAS} 0.5",
    f"monitor_status{PATCH} 3",
    f"monitor_status{WAIT} 2",
)


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_only_the_metrics() -> None:
    assert [(r.method, r.path, dict(r.fixed_query), r.free_query) for r in REQUESTS.rules] == [
        ("GET", "/metrics", {}, frozenset())
    ]


@pytest.mark.parametrize(
    "target",
    [
        "/",
        "/socket.io/?EIO=4&transport=polling",  # the interface that can change monitors
        "/api/badge/1/status",
        "/api/status-page/heartbeat/main",
        "/api/push/fake-token-0000",  # a push monitor's heartbeat: a write
        "/api/entry-page",
        "/metrics?x=1",
        "/metrics/",
    ],
)
def test_any_other_request_is_refused(target: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_a_write_is_refused(method: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, f"{BASE}{METRICS}"))


def test_the_kind_is_registered_with_an_optional_key() -> None:
    assert KINDS["kuma"] is KUMA
    assert KUMA.schema.credential_parts == frozenset({"api_key"})
    assert KUMA.schema.required_parts == frozenset()
    assert [t.name for t in KUMA.tools] == ["kuma_status"]


def test_the_key_is_the_basic_password_with_no_user_name() -> None:
    sent = KUMA.headers({"api_key": "uk1_fake-key-0000"})
    assert sent == {"Authorization": "Basic " + base64.b64encode(b":uk1_fake-key-0000").decode()}
    assert KUMA.headers({}) == {}
    assert KUMA.headers({"api_key": ""}) == {}


async def test_the_tool_sends_one_request_with_the_key_in_the_header() -> None:
    _, context = await call(KUMA, "kuma_status", {METRICS: FULL})
    [sent] = context.sent
    assert (sent.method, sent.url.path, sent.url.query) == ("GET", METRICS, b"")
    assert sent.headers["Authorization"].startswith("Basic ")
    assert FAKE_KEY not in str(sent.url)


# --- the probe -----------------------------------------------------------------------------------


def make_client(answer: httpx.MockTransport) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        KUMA.narrowed(KUMA.probe_requests),
        headers=KUMA.headers({"api_key": FAKE_KEY}),
        transport=answer,
    )


async def probe(response: httpx.Response) -> str | None:
    client = make_client(httpx.MockTransport(lambda _: response))
    assert KUMA.probe is not None
    try:
        return (await KUMA.probe(client)).version
    finally:
        await client.aclose()


async def test_the_probe_reports_the_version_kuma_reports() -> None:
    assert await probe(httpx.Response(200, content=FULL)) == "2.0.2"
    assert await probe(httpx.Response(200, content=metrics(version="1.23.16"))) == "1.23.16"
    assert await probe(httpx.Response(200, content=metrics(version="<b>x</b>"))) is None
    late = (
        f"# TYPE monitor_status gauge\nmonitor_status{WEB} 1\n"
        'app_version{version="2.0.1",major="2",minor="0",patch="1"} 1\n'
    ).encode()
    assert await probe(httpx.Response(200, content=late)) == "2.0.1"
    # Another exporter's metrics, with no app_version, are not Kuma's.
    other = b"# TYPE process_cpu_user_seconds_total counter\nprocess_cpu_user_seconds_total 1\n"
    with pytest.raises(ToolError, match="not Uptime Kuma's metrics"):
        await probe(httpx.Response(200, content=other))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, text="Unauthorized"),
        httpx.Response(200, content=b"<!DOCTYPE html><html>Uptime Kuma</html>"),
        httpx.Response(200, content=b"monitor_status 1\n"),  # no type or help line
        httpx.Response(200, content=b"# TYPE x gauge\n\xff\xfe"),
    ],
)
async def test_a_bad_probe_fails(response: httpx.Response) -> None:
    with pytest.raises((ToolError, ServiceError)):
        await probe(response)


# --- kuma_status -------------------------------------------------------------------------------


async def test_monitors_are_listed_down_first_without_urls_or_hosts() -> None:
    output, _ = await call(KUMA, "kuma_status", {METRICS: FULL})
    assert isinstance(output, km.Monitors)
    assert [(m.monitor_id, m.status, m.type) for m in output.monitors] == [
        (2, "down", "ping"),
        (4, "pending", "push"),
        (3, "maintenance", "keyword"),
        (1, "up", "http"),
    ]
    web = output.monitors[-1]
    assert web.name == "<<untrusted:kuma.monitor.name>>Web site<</>>"
    assert (web.response_time_ms, web.cert_valid, web.cert_days_remaining) == (132, True, 45)
    assert output.monitors[0].response_time_ms == 0.5
    assert output.counts.model_dump() == {
        "up": 1,
        "down": 1,
        "pending": 1,
        "maintenance": 1,
        "unknown": 0,
    }
    assert (output.total, output.returned, output.truncated) == (4, 4, False)
    out = dumped(output) + output.text()
    for leaked in (
        "fake-password-0000",
        "fake-token-0000",
        "203.0.113.5",
        "198.51.100.7",
        "example.com",
        "watcher",
        "monitor_url",
        "hostname",
    ):
        assert leaked not in out
    assert output.text().splitlines()[0] == (
        "kuma main: 1 up, 1 down, 1 pending, 1 in maintenance, 0 unknown"
    )


async def test_a_status_filter_and_a_limit() -> None:
    output, _ = await call(KUMA, "kuma_status", {METRICS: FULL}, {"status": "down"})
    assert isinstance(output, km.Monitors)
    assert [m.monitor_id for m in output.monitors] == [2]
    assert output.total == 1
    assert output.counts.up == 1  # the counts cover every monitor
    output, _ = await call(KUMA, "kuma_status", {METRICS: FULL}, {"limit": 2})
    assert isinstance(output, km.Monitors)
    assert (output.total, output.returned, output.truncated) == (4, 2, True)
    assert output.text().endswith("(showing 2 of 4)")


@pytest.mark.parametrize("arguments", [{"status": "paused"}, {"limit": 0}, {"limit": 501}])
async def test_bad_arguments_are_refused(arguments: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await call(KUMA, "kuma_status", {METRICS: FULL}, arguments)


async def test_kuma_1_monitors_have_no_id() -> None:
    old = labels("Web site", "http", monitor_id=None)
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{old} 1")})
    assert isinstance(output, km.Monitors)
    [monitor] = output.monitors
    assert (monitor.monitor_id, monitor.status) == (None, "up")


async def test_escaped_label_values_are_read_and_fenced() -> None:
    odd = labels('Say \\"hi\\" \\\\ there\\nnext', "http", monitor_id=7)
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{odd} 1")})
    assert isinstance(output, km.Monitors)
    [monitor] = output.monitors
    assert monitor.name == '<<untrusted:kuma.monitor.name>>Say "hi" \\ there next<</>>'


async def test_two_monitors_with_one_name_stay_two() -> None:
    first = labels("Same", "http", monitor_id=1)
    second = labels("Same", "http", monitor_id=2)
    body = metrics(f"monitor_status{first} 1", f"monitor_status{second} 0")
    output, _ = await call(KUMA, "kuma_status", {METRICS: body})
    assert isinstance(output, km.Monitors)
    assert [(m.monitor_id, m.status) for m in output.monitors] == [(2, "down"), (1, "up")]
    assert output.counts.model_dump() == {
        "up": 1,
        "down": 1,
        "pending": 0,
        "maintenance": 0,
        "unknown": 0,
    }


async def test_odd_samples_are_unknown_or_ignored() -> None:
    cert_only = labels("Cert only", "http", monitor_id=1)
    weird = labels("Weird", "http", monitor_id=2)
    body = metrics(
        f"monitor_cert_days_remaining{cert_only} 12.5",
        f"monitor_cert_is_valid{cert_only} 7",
        f"monitor_status{weird} 9",
        f"monitor_response_time{weird} -1",
        f"monitor_response_time{weird} NaN",
        'monitor_status{monitor_type="http"} 1',  # no name: not a monitor
        'monitor_status{monitor_name="Dup",monitor_name="Dup"} 1',  # a repeated label
        'monitor_status{monitor_name="Broken} 1',  # an unclosed value
        'monitor_status{monitor_name="Words"} up',  # not a number
        'monitor_status{monitor_id="x1",monitor_name="Lettered id"} 1',
        'monitor_status{monitor_id="\u00b2",monitor_name="Superscript id"} 1',
        'monitor_response_time{monitor_id="\u00b2",monitor_name="Superscript id"} +Inf',
        "monitor_status 1",
        "not a sample line at all",
    )
    output, _ = await call(KUMA, "kuma_status", {METRICS: body})
    assert isinstance(output, km.Monitors)
    got = {m.name: m for m in output.monitors}
    assert set(got) == {
        "<<untrusted:kuma.monitor.name>>Cert only<</>>",
        "<<untrusted:kuma.monitor.name>>Weird<</>>",
        "<<untrusted:kuma.monitor.name>>Lettered id<</>>",
        "<<untrusted:kuma.monitor.name>>Superscript id<</>>",
    }
    superscript = got["<<untrusted:kuma.monitor.name>>Superscript id<</>>"]
    assert (superscript.monitor_id, superscript.response_time_ms) == (None, None)
    cert = got["<<untrusted:kuma.monitor.name>>Cert only<</>>"]
    assert (cert.status, cert.cert_valid, cert.cert_days_remaining) == ("unknown", None, None)
    weird_one = got["<<untrusted:kuma.monitor.name>>Weird<</>>"]
    assert (weird_one.status, weird_one.response_time_ms) == ("unknown", None)
    assert got["<<untrusted:kuma.monitor.name>>Lettered id<</>>"].monitor_id is None
    assert output.counts.unknown == 2


async def test_a_sample_with_a_timestamp_and_crlf_endings() -> None:
    line = f"monitor_status{labels('Timed', 'http', monitor_id=1)} 0 1765880000000\r"
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(line)})
    assert isinstance(output, km.Monitors)
    assert [m.status for m in output.monitors] == ["down"]


async def test_no_monitors() -> None:
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics()})
    assert isinstance(output, km.Monitors)
    assert (output.total, output.monitors) == (0, [])


@pytest.mark.parametrize(
    "body", [b"<html>login</html>", b"\xff\xfe\x00", b"", b"monitor_status 1\n"]
)
async def test_an_answer_that_is_not_metrics_fails_closed(body: bytes) -> None:
    with pytest.raises(ToolError, match="not Prometheus metrics"):
        await call(KUMA, "kuma_status", {METRICS: body})


async def test_a_secret_in_a_monitor_name_is_redacted() -> None:
    named = labels(
        "Check https://watcher:fake-password-0000@203.0.113.5/?apikey=fake-token-0000",
        "http",
        monitor_id=9,
    )
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{named} 1")})
    out = dumped(output) + output.text()
    assert "fake-password-0000" not in out
    assert "fake-token-0000" not in out


async def test_ids_and_days_out_of_range_are_unknown_and_a_repeat_is_ignored() -> None:
    long_id = labels("Long id", "http", monitor_id=12345678901)
    body = metrics(
        f"monitor_status{long_id} 1",
        f"monitor_cert_days_remaining{long_id} 1e300",
        f"monitor_status{WEB} 0",
        f"monitor_status{WEB} 1",
        f"monitor_cert_days_remaining{WEB} -3",
        f"monitor_cert_days_remaining{NAS} 36501",
        f"monitor_status{NAS} 1",
    )
    output, _ = await call(KUMA, "kuma_status", {METRICS: body})
    assert isinstance(output, km.Monitors)
    got = {m.name: m for m in output.monitors}
    long = got["<<untrusted:kuma.monitor.name>>Long id<</>>"]
    assert (long.monitor_id, long.cert_days_remaining) == (None, None)
    web = got["<<untrusted:kuma.monitor.name>>Web site<</>>"]
    assert (web.status, web.cert_days_remaining) == ("down", -3)
    assert got["<<untrusted:kuma.monitor.name>>Storage<</>>"].cert_days_remaining is None


async def test_a_long_monitor_name_is_cut_at_200_characters() -> None:
    long_name = labels("web " * 100, "http", monitor_id=7)
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{long_name} 1")})
    assert isinstance(output, km.Monitors)
    (shown,) = [m.name for m in output.monitors]
    assert shown is not None
    body = shown.removeprefix("<<untrusted:kuma.monitor.name>>").removesuffix("<</>>")
    assert body.startswith("web " * 50)
    assert len(body.removesuffix(TRUNCATION_MARKER)) == 200
    assert body.endswith(TRUNCATION_MARKER)


async def test_the_metrics_are_parsed_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    parsed_on: list[int] = []
    real = km._samples

    def spy(content: bytes) -> list[km.Sample]:
        parsed_on.append(threading.get_ident())
        return real(content)

    monkeypatch.setattr(km, "_samples", spy)
    await call(KUMA, "kuma_status", {METRICS: FULL})
    assert parsed_on
    assert loop_thread not in parsed_on


# --- the shared masker (#333) --------------------------------------------------------------------


async def test_a_monitor_url_s_credentials_are_masked_in_every_monitor_s_name() -> None:
    # The URL is on a monitor the status filter leaves out: what it holds is still masked in the
    # name of the monitor shown.
    url = "https://probe7:fake%40pass-0002@edge.example.com:8443/ping?apikey=fake-key-0003&q=status"
    named = labels(
        "probe7 edge.example.com fake@pass-0002 fake%40pass-0002 fake-key-0003 status",
        "http",
        monitor_id=2,
    )
    body = metrics(
        f"monitor_status{labels('Edge', 'http', monitor_id=1, url=url)} 1",
        f"monitor_status{named} 0",
    )
    output, _ = await call(KUMA, "kuma_status", {METRICS: body}, {"status": "down"})
    assert isinstance(output, km.Monitors)
    [monitor] = output.monitors
    # The user name and the host name are declared (step 4g); a query value under no
    # credential's name is shown, as before.
    assert monitor.name == (
        "<<untrusted:kuma.monitor.name>>[REDACTED] [REDACTED] [REDACTED] [REDACTED] "
        "[REDACTED] status<</>>"
    )


async def test_a_user_name_that_is_a_common_word_is_masked_in_any_case() -> None:
    url = "http://admin:fake-admin-pass-0004@203.0.113.30/"
    named = labels("Router admin page", "http", monitor_id=1, url=url)
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{named} 1")})
    assert isinstance(output, km.Monitors)
    assert [m.name for m in output.monitors] == [
        "<<untrusted:kuma.monitor.name>>Router [REDACTED] page<</>>"
    ]


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        # A password holding what a URL parser takes as the end of the host.
        ("https://u0:abc#def123@192.0.2.1/", "abc#def123"),
        ("https://u0:pa/ss1234@192.0.2.1/", "pa/ss1234"),
        ("https://u0:pa?ss1234@host.example/", "pa?ss1234"),
        # A URL a parser refuses whole.
        ("https://u0:fakepass99@[::1/", "fakepass99"),
        ("https://u0:fakepass99@[2001:db8::1]:8443/x", "fakepass99"),
        # Parameters split by ";", and in the fragment.
        ("https://host.example/x?a=1;token=fake-tok-0005", "fake-tok-0005"),
        ("https://host.example/#/view?token=fake-tok-0006&b=2", "fake-tok-0006"),
        ("https://host.example/x#apikey=fake-tok-0007", "fake-tok-0007"),
        # An "@" in the query, which ends no userinfo.
        ("https://host.example/x?token=fake-tok-0008&mail=ops@example.org", "fake-tok-0008"),
    ],
)
async def test_a_credential_is_read_from_a_url_a_parser_misreads(url: str, secret: str) -> None:
    named = labels(f"Check {secret} now", "http", monitor_id=1, url=url)
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{named} 1")})
    assert isinstance(output, km.Monitors)
    assert [m.name for m in output.monitors] == [
        "<<untrusted:kuma.monitor.name>>Check [REDACTED] now<</>>"
    ]


# URLs whose password the last "@" a host follows does not end, whose host is not ASCII, that
# end their host at "\\", or that hold another URL in a parameter (#333).
_URL_SHAPES = [
    (
        "https://watcher:fake-pw-0001@203.0.113.5/health?email=ops@example.org",
        ["fake-pw-0001"],
    ),
    ("https://ci:fake-pw-0002@registry.example.com/v2/@scope/pkg", ["fake-pw-0002"]),
    ("https://bot:fake-pw-0003@social.example/@alice", ["fake-pw-0003"]),
    # Percent-encoded in Latin-1: read so too, as well as UTF-8.
    ("https://u:fake%E9pass-01@203.0.113.5/", ["fake\u00e9pass-01"]),
    ("https://host.example/?apikey=fake%E9key-0003", ["fake\u00e9key-0003"]),
    ("https://host.example/?token=fake%C3%A9tok-0004", ["fake\u00e9tok-0004"]),
    # A secret that holds U+FFFD, escaped as valid UTF-8 or written, is read in UTF-8 too.
    ("https://u:fake%EF%BF%BDpass-04@203.0.113.5/", ["fake\ufffdpass-04"]),
    ("https://u:fake\ufffd%C3%A9pass-01@203.0.113.5/", ["fake\ufffd\u00e9pass-01"]),
    ("https://host.example/?token=fake%EF%BF%BDtok-0015", ["fake\ufffdtok-0015"]),
    ("https://host.example/?token=fake\ufffd%C3%A9tok-0016", ["fake\ufffd\u00e9tok-0016"]),
    # Either "@" may end the userinfo: the password up to each is declared.
    ("https://u:fake-pw@x/0030@203.0.113.5/", ["fake-pw@x/0030"]),
    ("https://u:fake-pw-0004@b\u00fccher.example/", ["fake-pw-0004"]),
    ("https://u:fake-pw-0005@host%2Eexample/", ["fake-pw-0005"]),
    ("https://u:fake-pw-0010@host.example\\path", ["fake-pw-0010"]),
    ("https://example.com/login?next=https://u2:fake-pw-0011@inner.example/", ["fake-pw-0011"]),
    (
        "https://example.com/login?next=https%3A%2F%2Fu2%3Afake-pw-0012%40inner.example%2F",
        ["fake-pw-0012"],
    ),
    (
        "https://example.com/#next=https://u2:fake-pw-0013@inner.example/?token=fake-tok-0014",
        ["fake-pw-0013", "fake-tok-0014"],
    ),
]


@pytest.mark.parametrize(("url", "secrets"), _URL_SHAPES)
def test_each_password_a_url_may_hold_is_declared(url: str, secrets: list[str]) -> None:
    declared = {literal.value for literal in url_literals(url)}
    assert set(secrets) <= declared
    # U+FFFD is declared only where a secret holds one: written, or escaped as valid UTF-8.
    assert all(v in secrets or "\ufffd" in url for v in declared if "\ufffd" in v)
    assert all(literal.category is Category.CREDENTIAL for literal in url_literals(url))


@pytest.mark.parametrize(("url", "secrets"), _URL_SHAPES)
async def test_each_password_a_url_may_hold_is_masked_in_a_name(
    url: str, secrets: list[str]
) -> None:
    said = " and ".join(secrets)
    named = labels(f"Check {said} now", "http", monitor_id=1, url=url.replace("\\", "\\\\"))
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{named} 1")})
    assert isinstance(output, km.Monitors)
    masked = " and ".join(["[REDACTED]"] * len(secrets))
    assert [m.name for m in output.monitors] == [
        f"<<untrusted:kuma.monitor.name>>Check {masked} now<</>>"
    ]


@pytest.mark.parametrize(
    "url",
    ["https://u:fake%FFpass-05@203.0.113.5/", "https://host.example/?token=fake%C3tok-0017"],
)
def test_a_decoding_that_is_no_text_is_not_declared(url: str) -> None:
    declared = {literal.value for literal in url_literals(url)}
    assert declared
    assert not any("\ufffd" in value for value in declared)


@pytest.mark.parametrize(
    "url",
    [
        "https://host.example/?token=%C2%ADhealth",
        "https://host.example/?token=\u200b\u200b\u200bab",
        "https://host.example/?token=%E2%80%8Btrue",
    ],
)
def test_a_parameter_s_value_is_judged_without_its_invisible_characters(url: str) -> None:
    assert list(url_literals(url)) == []


def test_a_url_nested_past_four_deep_is_not_read() -> None:
    # Each one percent-encoded in the next: as written, each is a parameter of the outer one.
    url = "https://u:fake-pw-0020@inner.example/"
    for _ in range(4):
        url = f"https://example.com/?next={quote(url, safe='')}"
    assert {lit.value for lit in url_literals(url)} == {"fake-pw-0020"}
    assert list(url_literals(f"https://example.com/?next={quote(url, safe='')}")) == []


async def test_a_flag_or_a_short_value_under_a_credential_s_name_is_not_declared() -> None:
    url = (
        "https://example.com/?token=abc&apikey=true&secret=Health&password=null&api_key=NO"
        "&auth_token=yes&access_token=False&secret_key=none"
    )
    assert list(url_literals(url)) == []
    named = labels("Check abc true Health null NO yes False none", "http", monitor_id=1, url=url)
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{named} 1")})
    assert isinstance(output, km.Monitors)
    assert [m.name for m in output.monitors] == [
        "<<untrusted:kuma.monitor.name>>Check abc true Health null NO yes False none<</>>"
    ]


async def test_the_fixture_url_s_credentials_are_masked_in_a_name() -> None:
    named = labels("watcher fake-password-0000 fake-token-0000", "http", monitor_id=9)
    body = metrics(f"monitor_status{WEB} 1", f"monitor_status{named} 1")
    output, _ = await call(KUMA, "kuma_status", {METRICS: body})
    assert isinstance(output, km.Monitors)
    names = [m.name for m in output.monitors]
    assert "<<untrusted:kuma.monitor.name>>[REDACTED] [REDACTED] [REDACTED]<</>>" in names


@pytest.mark.parametrize(
    "url",
    [
        "null",
        "",
        "host.example/?token=x9y8",  # no scheme
        "https://example.com/?=x&token",
        "https://admin@example.com/",  # a user name and no password
        "https://example.com/?q=Web",  # a value under no credential's name
    ],
)
async def test_a_url_with_nothing_to_declare_masks_nothing(url: str) -> None:
    named = labels("Web site token x x9y8", "http", monitor_id=1, url=url)
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{named} 1")})
    assert isinstance(output, km.Monitors)
    assert [m.name for m in output.monitors] == [
        "<<untrusted:kuma.monitor.name>>Web site token x x9y8<</>>"
    ]


async def test_a_long_name_is_cut_before_a_marker_never_inside_it() -> None:
    long_name = labels("Sonarr " * 27 + "at 192.0.2.10 is down", "http", monitor_id=7)
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{long_name} 1")})
    assert isinstance(output, km.Monitors)
    assert [m.name for m in output.monitors] == [
        f"<<untrusted:kuma.monitor.name>>{'Sonarr ' * 27}at {TRUNCATION_MARKER}<</>>"
    ]


def test_description_says_a_live_monitor_can_be_missing_after_a_restart() -> None:
    """Kuma sets a monitor's metrics only at a heartbeat, in memory: after a restart a live monitor
    is absent until its next one, so a drop between reads is not a pause or a recovery (#341)."""
    (tool,) = KUMA.tools
    assert "after Kuma restarts" in tool.description
    assert "next heartbeat" in tool.description
    assert "after Kuma restarts" in (km.Monitors.model_fields["counts"].description or "")


# --- a monitor's host and the user name of its URL (#333, step 4g) -----------------------------


async def _names(*monitors: tuple[str, str, str]) -> list[str | None]:
    """The names a call returns for monitors given as (name, URL, hostname label)."""
    lines = [
        f"monitor_status{labels(name, 'http', monitor_id=i, url=url, host=host)} 1"
        for i, (name, url, host) in enumerate(monitors, 1)
    ]
    output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(*lines)}, {"limit": 500})
    assert isinstance(output, km.Monitors)
    by_id = {m.monitor_id: m.name for m in output.monitors}
    return [by_id[i] for i in range(1, len(monitors) + 1)]


def _fenced(text: str) -> str:
    return f"<<untrusted:kuma.monitor.name>>{text}<</>>"


@pytest.mark.parametrize(
    ("host", "name", "masked"),
    [
        ("nas.example.com", "NAS (Nas.Example.Com:443)", "NAS ([REDACTED]:443)"),
        ("pve01", "pve01 is down", "[REDACTED] is down"),
        ("media-01", "Media-01 ping", "[REDACTED] ping"),
        ("nas_2", "NAS_2", "[REDACTED]"),
        ("xn--bcher-kva.example", "xn--bcher-kva.example up", "[REDACTED] up"),
        ("b%C3%BCcher.example", "b\u00fccher.example up", "[REDACTED] up"),
    ],
)
async def test_a_monitor_s_host_is_masked_in_every_monitor_s_name(
    host: str, name: str, masked: str
) -> None:
    # In the hostname label, and as the host of the URL, whatever stands before it: each in a call
    # of its own, so that one does not declare it for the other.
    [by_label] = await _names((name, "null", host))
    [by_url] = await _names((name, f"https://user9:fake-pw-0001@{host}:8443/x", "null"))
    [other] = await _names(("Other", "null", "null"))
    assert by_label == by_url == _fenced(masked)
    assert other == _fenced("Other")


@pytest.mark.parametrize("host", ["plex", "nas", "movies", "Jellyfin", "localhost", "null", ""])
async def test_a_host_that_is_one_plain_word_hides_no_name(host: str) -> None:
    # It is the name a monitor goes by: declaring it would hide every name that holds the word.
    names = ["Plex", "NAS", "Movies", "movies server", "jellyfin", "localhost check"]
    got = await _names(*((n, f"http://{host}:8096/", host) for n in names))
    assert got == [_fenced(n) for n in names]


async def test_an_address_the_shape_passes_hide_keeps_their_own_marker() -> None:
    # Declared, it would read [REDACTED] and not [REDACTED-IP], and no setting could show it.
    names = ["Ping 2001:db8::53", "NAS 203.0.113.5:8080"]
    got = await _names(
        (names[0], "null", "2001:db8::53"), (names[1], "http://203.0.113.5:8080/", "203.0.113.5")
    )
    assert got == [_fenced("Ping [REDACTED-IP]"), _fenced("NAS [REDACTED-IP]:8080")]


@pytest.mark.parametrize(
    ("url", "name", "masked"),
    [
        (
            "http://watcher:fake-pw-0001@192.0.2.1/",
            "Watcher WATCHER watcher",
            "[REDACTED] [REDACTED] [REDACTED]",
        ),
        ("http://watcher@192.0.2.1/", "watcher up", "[REDACTED] up"),
        ("http://wat%63her:fake-pw-0001@192.0.2.1/", "watcher up", "[REDACTED] up"),
        ("http://plex:fake-pw-0001@192.0.2.1/", "Plex", "[REDACTED]"),
        ("http://ci:fake-pw-0001@192.0.2.1/", "ci pipeline", "ci pipeline"),
        ("http://192.0.2.1/watcher@x.example/", "watcher", "watcher"),
        ("http://h/p/watcher@x.example/", "h/p/watcher", "h/p/watcher"),
        ("http://192.0.2.1/?next=http://deep7:fake-pw-0002@x.example/", "deep7", "[REDACTED]"),
    ],
)
async def test_the_user_name_of_a_monitor_s_url_is_masked_as_a_whole_word(
    url: str, name: str, masked: str
) -> None:
    [got] = await _names((name, url, "null"))
    assert got == _fenced(masked)
    # Not part of a longer word.
    [longer] = await _names(("watchers watcher1", "http://watcher:fake-pw-0001@192.0.2.1/", "null"))
    assert longer == _fenced("watchers watcher1")


async def test_what_the_settings_show_is_shown_and_no_more() -> None:
    from mcparr.masking_policy import MaskPolicy
    from mcparr.masking_policy import ValueKind as V
    from mcparr.safety import shown

    url = "https://watcher:fake-pw-0001@nas.example.com/"
    name = "watcher at nas.example.com"
    lines = (f"monitor_status{labels(name, 'http', monitor_id=1, url=url)} 1",)
    expected = {
        frozenset(): "[REDACTED] at [REDACTED]",
        frozenset({V.ADDRESS}): "[REDACTED] at nas.example.com",
        frozenset({V.USER_NAME}): "watcher at [REDACTED]",
        frozenset({V.ADDRESS, V.USER_NAME}): name,
    }
    for kinds, masked in expected.items():
        policy = MaskPolicy({"kuma": kinds}, {"kuma": KUMA.values})
        with shown.calling(policy, "kuma"):
            output, _ = await call(KUMA, "kuma_status", {METRICS: metrics(*lines)})
        assert isinstance(output, km.Monitors)
        assert output.monitors[0].name == _fenced(masked), kinds


def test_a_url_declares_its_user_name_and_host_only_when_asked() -> None:
    url = "https://watcher:fake-pw-0001@nas.example.com:8443/x"
    plain = set(url_literals(url))
    assert plain == {masker.Literal("fake-pw-0001", Category.CREDENTIAL)}
    asked = set(url_literals(url, users=True, hosts=True))
    assert asked - plain == {
        masker.Literal("watcher", Category.USER_NAME),
        masker.Literal("nas.example.com", Category.ADDRESS),
    }
    assert set(url_literals(url, users=True)) - plain == {
        masker.Literal("watcher", Category.USER_NAME)
    }


@pytest.mark.parametrize(
    ("host", "declared"),
    [
        ("nas.example.com:8443", {"nas.example.com"}),
        ("[2001:db8::53]:8443", set()),  # the shape passes hide it
        ("g::5", {"g::5"}),  # two colons: no port to cut
        ("pve01.", {"pve01"}),
        ("Plex", set()),
        ("plex.", set()),
        (
            "b%C3%BCcher.example",
            {"b%C3%BCcher.example", "b\u00fccher.example", "b\u00c3\u00bccher.example"},
        ),
        ("", set()),
        ("  nas.example.com ", {"nas.example.com"}),
    ],
)
def test_a_host_label_is_declared_without_its_port_or_when_it_names_a_machine(
    host: str, declared: set[str]
) -> None:
    assert {lit.value for lit in host_literals(host)} == declared
    assert all(lit.category is Category.ADDRESS for lit in host_literals(host))


# --- a push monitor that is down (#452) -----------------------------------------------------------


async def test_a_down_push_monitor_is_said_to_have_two_possible_causes_once() -> None:
    first = labels("Disk job", "push", monitor_id=5)
    second = labels("Arr job", "push", monitor_id=6)
    body = metrics(f"monitor_status{first} 0", f"monitor_status{second} 0")
    output, _ = await call(KUMA, "kuma_status", {METRICS: body})
    assert output.text().count(km.PUSH_DOWN_NOTE) == 1
    assert "reported a problem or when it stopped reporting" in km.PUSH_DOWN_NOTE
    assert "apps' own tools" in km.PUSH_DOWN_NOTE


@pytest.mark.parametrize("body", [FULL, metrics(f"monitor_status{WAIT} 1")])
async def test_no_note_without_a_down_push_monitor(body: bytes) -> None:
    # Storage in FULL is down, but it is a ping monitor; Backups is a push monitor that is up.
    output, _ = await call(KUMA, "kuma_status", {METRICS: body})
    assert km.PUSH_DOWN_NOTE not in output.text()
    assert output.model_dump()["note"] is None


def test_the_description_says_what_a_down_push_monitor_and_a_group_mean() -> None:
    description = KUMA.tools[0].description
    assert "reported a problem or stopped reporting" in description
    assert "group is down because a monitor in it is" in description
