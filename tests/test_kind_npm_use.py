"""``npm_certificates``: whether a host or stream still uses each certificate (#478).

The fixtures follow NPM's own answers for ``GET /api/nginx/certificates`` with ``expand`` (v2.17.1
``internal/certificate.js`` 655-684 and ``models/certificate.js``): each certificate carries the
hosts that use it, with every one of their columns. An NPM before v2.13.0 (v2.12.3 to v2.12.6 with
three kinds, v2.9.22 to v2.12.2 with none) answers an ``expand`` it does not allow with HTTP 500
(objection's ``allowGraph`` rejection through NPM's error handler), for the whole request.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from kind_harness import call, dumped, tool
from test_kind_npm import (
    CERTS,
    CREDENTIALS,
    LOGIN,
    PASSWORD,
    TOKEN,
    answers,
    context,
    fenced,
    host,
    paths,
    reply,
)

from mcparr import reasons
from mcparr.kinds import npm
from mcparr.kinds.npm import NPM, REQUESTS, CertificatesInput
from mcparr.outbound import client as outbound
from mcparr.outbound.rules import RequestNotAllowed, build_request
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:81"
FOUR = "proxy_hosts,redirection_hosts,dead_hosts,streams"
THREE = "proxy_hosts,redirection_hosts,dead_hosts"
SECRET = "fake-advanced-secret-0000"


def expansion(request: httpx.Request) -> str | None:
    wanted: str | None = request.url.params.get("expand")
    return wanted


def cert(
    identifier: int,
    *,
    proxy: list[Any] | None = None,
    redirection: list[Any] | None = None,
    dead: Any = None,
    streams: list[Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A certificate as NPM v2.17.1 lists it with all four lists expanded."""
    row: dict[str, Any] = {
        "id": identifier,
        "provider": "letsencrypt",
        "nice_name": f"cert{identifier}.example.com",
        "domain_names": [f"cert{identifier}.example.com"],
        "expires_on": "2027-02-01T00:00:00.000Z",
        "meta": {"certificate_key": SECRET},
        "proxy_hosts": proxy if proxy is not None else [],
        "redirection_hosts": redirection if redirection is not None else [],
        "dead_hosts": dead if dead is not None else [],
        "streams": streams if streams is not None else [],
    }
    row.update(extra)
    return row


def users(count: int, *, enabled: bool = True) -> list[dict[str, Any]]:
    """Hosts that use a certificate, each with a config that holds a secret."""
    return [
        host(
            n,
            [f"h{n}.example.com"],
            enabled=enabled,
            advanced_config=f"proxy_set_header Authorization 'Bearer {SECRET}';",
            locations=[{"path": "/x", "advanced_config": f"deny {SECRET};"}],
        )
        for n in range(1, count + 1)
    ]


async def read(rows: list[Any], **arguments: Any) -> dict[str, Any]:
    output, _ = await call(
        NPM,
        "npm_certificates",
        answers(**{CERTS: rows}),
        arguments=arguments,
        credentials=CREDENTIALS,
    )
    return output.model_dump(mode="json")


# --- the request ------------------------------------------------------------------------------


def test_the_use_reads_are_pinned_to_their_expansions() -> None:
    for rule, wanted in (("certificate_uses", FOUR), ("certificate_uses_v2_12", THREE)):
        request = build_request(REQUESTS, rule, BASE)
        assert request.url.path == "/api/nginx/certificates"
        assert request.url.params["expand"] == wanted
        assert dict(request.url.params) == {"expand": wanted}
        with pytest.raises((RequestNotAllowed, ValueError)):
            build_request(REQUESTS, rule, BASE, query={"expand": "owner"})
        with pytest.raises((RequestNotAllowed, ValueError)):
            build_request(REQUESTS, rule, BASE, query={"expand": wanted, "query": "x"})
    assert dict(build_request(REQUESTS, "certificates", BASE).url.params) == {}


@pytest.mark.parametrize(
    "expand",
    [
        "owner",
        "proxy_hosts",
        "streams",
        "proxy_hosts,streams",
        "owner,proxy_hosts,redirection_hosts,dead_hosts,streams",
        "streams,proxy_hosts,redirection_hosts,dead_hosts",
        "proxy_hosts,redirection_hosts,dead_hosts,streams,owner",
        "proxy_hosts.certificate",
        "",
    ],
)
def test_no_other_expansion_is_on_the_list(expand: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(
            httpx.Request("GET", f"{BASE}/api/nginx/certificates", params={"expand": expand})
        )


def test_the_certificate_tool_holds_the_three_reads_and_no_other() -> None:
    spec = tool(NPM, "npm_certificates")
    assert spec.requests == ("certificate_uses", "certificate_uses_v2_12", "certificates")
    assert spec.input_model is CertificatesInput
    assert {r.name for r in NPM.narrowed(spec.requests).rules} == {"login", *spec.requests}


# --- used, unused and unknown -----------------------------------------------------------------


async def test_a_certificate_with_no_host_of_any_kind_is_unused() -> None:
    data = await read([cert(1)])
    [shown] = data["certificates"]
    assert (shown["usage"], shown["disabled_hosts"]) == ("unused", 0)
    assert [shown[k] for k in ("proxy_hosts", "redirection_hosts", "dead_hosts", "streams")] == [
        0,
        0,
        0,
        0,
    ]
    assert (data["unused"], data["unknown"]) == (1, 0)


async def test_each_kind_of_host_counts_and_any_one_makes_a_certificate_used() -> None:
    rows = [
        cert(1, proxy=users(2), redirection=[{"id": 1}], dead=[{"id": 1}, {"id": 2}, {"id": 3}]),
        cert(2, streams=[{"id": 1, "enabled": True}]),
        cert(3, redirection=[{"id": 4}]),
        cert(4, dead=[{"id": 5}]),
        cert(5, proxy=users(1)),
    ]
    by_id = {c["id"]: c for c in (await read(rows))["certificates"]}
    counts = ("proxy_hosts", "redirection_hosts", "dead_hosts", "streams")
    assert [by_id[1][k] for k in counts] == [2, 1, 3, 0]
    assert [by_id[2][k] for k in counts] == [0, 0, 0, 1]
    assert [by_id[3][k] for k in counts] == [0, 1, 0, 0]
    assert [by_id[4][k] for k in counts] == [0, 0, 1, 0]
    assert [by_id[5][k] for k in counts] == [1, 0, 0, 0]
    assert {i: c["usage"] for i, c in by_id.items()} == dict.fromkeys(range(1, 6), "used")


async def test_a_switched_off_host_still_uses_its_certificate_and_is_counted() -> None:
    off = users(2, enabled=False)
    rows = [
        cert(1, proxy=off),
        cert(2, proxy=users(1), streams=[{"id": 1, "enabled": False}, {"id": 2, "enabled": True}]),
        cert(3, dead=[{"id": 1, "enabled": "no"}, {"id": 2}]),
    ]
    by_id = {c["id"]: c for c in (await read(rows))["certificates"]}
    assert (by_id[1]["usage"], by_id[1]["proxy_hosts"], by_id[1]["disabled_hosts"]) == (
        "used",
        2,
        2,
    )
    assert (by_id[2]["usage"], by_id[2]["disabled_hosts"]) == ("used", 1)
    # Only a flag that is false says off: odd or missing values are not counted as off.
    assert (by_id[3]["usage"], by_id[3]["dead_hosts"], by_id[3]["disabled_hosts"]) == ("used", 2, 0)


async def test_a_kind_the_answer_does_not_hold_is_unknown_and_never_unused() -> None:
    no_streams = cert(1)
    del no_streams["streams"]
    not_a_list = cert(2, dead={"id": 1})
    nothing = cert(3)
    for kind in ("proxy_hosts", "redirection_hosts", "dead_hosts", "streams"):
        del nothing[kind]
    by_id = {c["id"]: c for c in (await read([no_streams, not_a_list, nothing]))["certificates"]}
    assert by_id[1]["usage"] == "unknown"
    assert (by_id[1]["streams"], by_id[1]["proxy_hosts"]) == (None, 0)
    assert (by_id[2]["usage"], by_id[2]["dead_hosts"]) == ("unknown", None)
    assert by_id[3]["usage"] == "unknown"
    assert by_id[3]["disabled_hosts"] is None
    # A kind that was read and has a host makes it used, whatever another kind says.
    used = cert(4, proxy=users(1))
    del used["streams"]
    [shown] = (await read([used]))["certificates"]
    assert (shown["usage"], shown["streams"]) == ("used", None)


async def test_the_text_says_how_each_certificate_is_used() -> None:
    rows = [
        cert(1, proxy=users(2), streams=[{"id": 1}]),
        cert(2),
        cert(3, nice_name="odd"),
    ]
    del rows[2]["dead_hosts"]
    output, _ = await call(
        NPM, "npm_certificates", answers(**{CERTS: rows}), credentials=CREDENTIALS
    )
    text = output.text()
    assert "used by 2 proxy hosts, 1 streams" in text
    assert ", unused" in text
    assert ", use unknown" in text
    assert "1 unused, 1 with use unknown" in text


# --- the filter and the totals ----------------------------------------------------------------


def mixed() -> list[Any]:
    rows = [cert(i, proxy=users(1)) for i in range(1, 4)]
    rows += [cert(i) for i in range(4, 9)]
    unknown = cert(9)
    del unknown["streams"]
    return [*rows, unknown]


async def test_the_unused_total_counts_every_certificate_read_whatever_is_shown() -> None:
    data = await read(mixed(), limit=2)
    assert (data["total"], data["returned"], data["truncated"]) == (9, 2, True)
    assert (data["unused"], data["unknown"]) == (5, 1)


async def test_only_unused_keeps_the_unused_and_counts_them_as_the_total() -> None:
    data = await read(mixed(), only_unused=True)
    assert sorted(c["id"] for c in data["certificates"]) == [4, 5, 6, 7, 8]
    assert {c["usage"] for c in data["certificates"]} == {"unused"}
    assert (data["total"], data["returned"], data["truncated"]) == (5, 5, False)
    # The unknown one is not among them, and the totals still say it is there.
    assert (data["unused"], data["unknown"]) == (5, 1)
    cut = await read(mixed(), only_unused=True, limit=2)
    assert (cut["total"], cut["returned"], cut["truncated"]) == (5, 2, True)


async def test_without_the_filter_every_certificate_is_listed() -> None:
    data = await read(mixed(), only_unused=False)
    assert (data["total"], data["returned"]) == (9, 9)


async def test_the_filter_is_a_yes_or_no_and_nothing_else() -> None:
    model = tool(NPM, "npm_certificates").input_model
    assert model.model_validate_json("{}").only_unused is False  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="only_unused"):
        model.model_validate_json('{"only_unused": "maybe"}')
    with pytest.raises(ValueError, match="extra"):
        model.model_validate_json('{"unused": true}')


async def test_at_most_two_thousand_certificates_are_read_and_the_unused_total_says_so() -> None:
    rows = [cert(i) for i in range(1, 2_051)]
    data = await read(rows, limit=5)
    assert (data["total"], data["unread"], data["unused"]) == (2_050, 50, 2_000)


# --- an NPM that does not know the expansions ------------------------------------------------


def older(allowed: str | None) -> Any:
    """The route of an NPM that allows ``allowed`` as ``expand`` and answers HTTP 500 to any other
    (objection's rejection with no ``status``, which NPM's handler sends as 500), a plain list
    without one."""
    asked: list[str | None] = []

    def route(request: httpx.Request) -> httpx.Response:
        wanted = expansion(request)
        asked.append(wanted)
        if wanted is not None and wanted != allowed:
            return reply({"error": {"code": 500, "message": "Internal Error"}}, 500)
        if wanted is None:
            return reply([{k: v for k, v in c.items() if k not in _KINDS} for c in ROWS])
        return reply([{**c, "streams": None} if allowed == THREE else c for c in ROWS])

    route.asked = asked  # type: ignore[attr-defined]
    return route


_KINDS = ("proxy_hosts", "redirection_hosts", "dead_hosts", "streams")
ROWS = [cert(1, proxy=users(1)), cert(2)]


async def test_a_current_npm_is_asked_once_for_all_four() -> None:
    route = older(FOUR)
    _, ctx = await call(NPM, "npm_certificates", answers(**{CERTS: route}), credentials=CREDENTIALS)
    assert route.asked == [FOUR]
    assert paths(ctx.sent) == [LOGIN, CERTS]


async def test_an_npm_with_three_lists_is_asked_again_for_those_and_streams_are_unknown() -> None:
    route = older(THREE)
    output, ctx = await call(
        NPM, "npm_certificates", answers(**{CERTS: route}), credentials=CREDENTIALS
    )
    assert route.asked == [FOUR, THREE]
    # One login serves both reads.
    assert paths(ctx.sent) == [LOGIN, CERTS, CERTS]
    by_id = {c["id"]: c for c in output.model_dump(mode="json")["certificates"]}
    assert by_id[1]["usage"] == "used"
    # Nothing uses it among the three, and the fourth is not known: unknown, never unused.
    assert (by_id[2]["usage"], by_id[2]["streams"]) == ("unknown", None)
    assert by_id[2]["proxy_hosts"] == 0


async def test_an_npm_with_no_expansion_still_lists_its_certificates_with_use_unknown() -> None:
    route = older(None)
    output, ctx = await call(
        NPM, "npm_certificates", answers(**{CERTS: route}), credentials=CREDENTIALS
    )
    assert route.asked == [FOUR, THREE, None]
    assert [expansion(r) for r in ctx.sent[1:]] == [FOUR, THREE, None]
    data = output.model_dump(mode="json")
    assert [c["usage"] for c in data["certificates"]] == ["unknown", "unknown"]
    assert [c["proxy_hosts"] for c in data["certificates"]] == [None, None]
    assert (data["total"], data["unused"], data["unknown"]) == (2, 0, 2)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 502])
async def test_only_an_http_500_is_answered_with_a_smaller_read(status: int) -> None:
    ctx = context(
        "npm_certificates", answers(**{CERTS: lambda _: reply({"error": {"code": status}}, status)})
    )
    with pytest.raises((ToolError, outbound.ServiceError)):
        await tool(NPM, "npm_certificates").run(ctx, CertificatesInput())
    assert paths(ctx.sent) == [LOGIN, CERTS]


async def test_a_500_that_stays_a_500_is_an_error_after_the_three_reads() -> None:
    ctx = context(
        "npm_certificates", answers(**{CERTS: lambda _: reply({"error": "Internal Error"}, 500)})
    )
    with pytest.raises(outbound.ServiceError) as raised:
        await tool(NPM, "npm_certificates").run(ctx, CertificatesInput())
    assert paths(ctx.sent) == [LOGIN, CERTS, CERTS, CERTS]
    assert raised.value.status == 500
    assert reasons.of(raised.value) == reasons.APP_ERROR


async def test_a_refused_account_gets_the_same_words_as_before_for_each_read() -> None:
    ctx = context(
        "npm_certificates",
        answers(**{CERTS: lambda _: reply({"error": {"message": "Permission Denied"}}, 403)}),
    )
    with pytest.raises(ToolError) as raised:
        await tool(NPM, "npm_certificates").run(ctx, CertificatesInput())
    assert "View permission" in str(raised.value)
    assert reasons.of(raised.value) == reasons.REFUSED


async def test_a_token_that_ended_is_dropped_and_the_read_is_not_repeated() -> None:
    ctx = context(
        "npm_certificates",
        answers(**{CERTS: lambda _: reply({"error": {"message": "Token has expired"}}, 400)}),
    )
    with pytest.raises(ToolError, match="refused the session") as raised:
        await tool(NPM, "npm_certificates").run(ctx, CertificatesInput())
    assert paths(ctx.sent) == [LOGIN, CERTS]
    assert reasons.of(raised.value) == reasons.REFUSED


# --- nothing of a host is kept, returned or logged -------------------------------------------


async def test_no_part_of_a_hosts_config_or_any_other_column_is_returned() -> None:
    rows = [cert(1, proxy=users(3), redirection=users(1), dead=users(1), streams=users(1))]
    output, _ = await call(
        NPM, "npm_certificates", answers(**{CERTS: rows}), credentials=CREDENTIALS
    )
    shown = dumped(output) + output.text()
    for leak in (SECRET, "Authorization", "advanced_config", "proxy_set_header", "locations"):
        assert leak not in shown
    assert set(output.model_dump(mode="json")["certificates"][0]) == {
        "id",
        "nice_name",
        "domain_names",
        "provider",
        "expires_on",
        "days_until_expiry",
        "expired",
        "usage",
        "proxy_hosts",
        "redirection_hosts",
        "dead_hosts",
        "streams",
        "disabled_hosts",
    }


async def test_nothing_of_a_host_reaches_the_log_or_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    rows = [cert(1, proxy=users(2))]
    await read(rows)
    # An answer cut off in the middle of a host's config is an error that holds none of it.
    body = json.dumps([cert(1, proxy=users(5))]).encode()
    ctx = context(
        "npm_certificates", answers(**{CERTS: lambda _: httpx.Response(200, content=body[:-300])})
    )
    with pytest.raises(outbound.ServiceError) as raised:
        await tool(NPM, "npm_certificates").run(ctx, CertificatesInput())
    assert reasons.of(raised.value) == reasons.UNEXPECTED_ANSWER
    text = caplog.text + str(raised.value) + repr(raised.value)
    for leak in (SECRET, TOKEN, PASSWORD, "Authorization"):
        assert leak not in text


async def test_each_certificate_is_reduced_as_it_arrives() -> None:
    """A host's columns are read, counted and dropped: ``_kept`` holds no list and no text."""
    row = cert(7, proxy=users(4, enabled=False), streams=[{"id": 1, "enabled": True}])
    kept = npm._kept(row)
    assert kept["counts"] == {
        "proxy_hosts": 4,
        "redirection_hosts": 0,
        "dead_hosts": 0,
        "streams": 1,
    }
    assert kept["off"] == 4
    assert SECRET not in json.dumps(kept)
    assert set(kept) == {
        "id",
        "nice_name",
        "domain_names",
        "provider",
        "expires_on",
        "counts",
        "off",
    }


# --- size -------------------------------------------------------------------------------------


def long_config(kilobytes: int) -> str:
    line = f"proxy_set_header X-Token '{SECRET}'; # " + "c" * 40 + "\n"
    return line * (kilobytes * 1024 // len(line))


def big_hosts(count: int, kilobytes: int) -> list[dict[str, Any]]:
    config = long_config(kilobytes)
    return [host(n, [f"h{n}.example.com"], advanced_config=config) for n in range(count)]


async def test_two_hundred_certificates_with_two_hundred_long_configs_are_read_and_counted() -> (
    None
):
    # 200 certificates with a 20 KB host each: an answer of about 5 MB.
    spread = [cert(i, proxy=big_hosts(1, 20)) for i in range(1, 201)]
    data = await read(spread, limit=200)
    assert (data["returned"], data["unused"]) == (200, 0)
    assert {c["proxy_hosts"] for c in data["certificates"]} == {1}
    # And the 200 hosts on one certificate: that certificate alone is an element of 4 MB, past the
    # 1 MiB that a list element is read to by default.
    crowded = [cert(1, proxy=big_hosts(200, 20)), *(cert(i) for i in range(2, 201))]
    data = await read(crowded, limit=200)
    first = next(c for c in data["certificates"] if c["id"] == 1)
    assert (first["usage"], first["proxy_hosts"]) == ("used", 200)
    assert (data["returned"], data["unused"]) == (200, 199)
    # What comes back does not grow with the hosts' configs.
    assert len(json.dumps(data)) < 100_000
    assert SECRET not in json.dumps(data)


async def test_a_certificate_past_the_element_limit_is_an_unexpected_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(npm, "MAX_CERTIFICATE_CHARS", 10_000)
    rows = [cert(1, proxy=big_hosts(3, 8))]
    ctx = context("npm_certificates", answers(**{CERTS: rows}))
    with pytest.raises(outbound.ServiceError) as raised:
        await tool(NPM, "npm_certificates").run(ctx, CertificatesInput())
    assert reasons.of(raised.value) == reasons.UNEXPECTED_ANSWER
    assert SECRET not in str(raised.value)


async def test_an_answer_past_the_streamed_limit_is_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(outbound, "MAX_STREAMED_BYTES", 50_000)
    rows = [cert(i, proxy=big_hosts(1, 8)) for i in range(1, 21)]
    ctx = context("npm_certificates", answers(**{CERTS: rows}))
    with pytest.raises(outbound.ResponseTooLarge) as raised:
        await tool(NPM, "npm_certificates").run(ctx, CertificatesInput())
    assert reasons.of(raised.value) == reasons.TOO_LARGE
    # A too large answer is not a reason to ask for less: it is one request.
    assert paths(ctx.sent) == [LOGIN, CERTS]


async def test_odd_certificate_rows_are_skipped_as_before() -> None:
    rows: list[Any] = [
        cert(1, nice_name=["x"], provider=5, expires_on=7, domain_names="x"),
        "not a row",
        None,
        cert(0),
        cert(True),  # not a number: no id
    ]
    data = await read(rows)
    assert data["total"] == 5
    ids = sorted(c["id"] or 0 for c in data["certificates"])
    assert ids == [0, 0, 1]
    odd = next(c for c in data["certificates"] if c["id"] == 1)
    assert (odd["nice_name"], odd["provider"], odd["domain_names"]) == (None, None, [])


async def test_a_long_name_is_not_kept_or_shown() -> None:
    rows = [cert(1, nice_name="n" * 2_000, domain_names=["d" * 2_000, "ok.example.com"])]
    [shown] = (await read(rows))["certificates"]
    assert shown["nice_name"] is None
    assert shown["domain_names"] == [fenced("certificate.domain", "ok.example.com")]


async def test_what_is_kept_of_two_hundred_big_certificates_is_small() -> None:
    """The callback keeps a few hundred bytes of each certificate, whatever its hosts hold."""

    class Streams:
        session_value = f"Bearer {TOKEN}"

        async def send_each(self, rule: str, take: Any, **_: Any) -> None:
            for i in range(1, 201):
                take(cert(i, proxy=big_hosts(5, 20)))

    kept, seen, tokens = await npm._attempt(Streams(), "certificate_uses")  # type: ignore[arg-type]
    assert (len(kept), seen, tokens) == (200, 200, (TOKEN,))
    assert len(json.dumps(kept)) < 200 * 600
    assert SECRET not in json.dumps(kept)
