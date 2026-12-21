"""autobrr: its request list (R1), its tools' projections (R4, R5) and their arguments (R3)."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds import autobrr as ab
from mcparr.kinds.autobrr import AUTOBRR, MAX_NESTED, REQUESTS
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    REDACTED_HOST,
    HeldSecrets,
    holding,
    shows_more,
)
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:7474"
ZERO = "0001-01-01T00:00:00Z"

NETWORKS: list[dict[str, Any]] = [
    {
        "id": 1,
        "name": "Example Net",
        "enabled": True,
        "server": "irc.example.com",
        "port": 6697,
        "tls": True,
        "pass": "<redacted>",
        "nick": "fake-nick-0000",
        "auth": {"mechanism": "SASL_PLAIN", "account": "fake-account", "password": "<redacted>"},
        "invite_command": "PRIVMSG Bot !invite fake-irc-key-0000",
        "bouncer_addr": "bouncer.example.com:6697",
        "proxy": {"addr": "socks5://203.0.113.9:1080", "user": "fake-proxy-user"},
        "connected": True,
        "connected_since": "2026-12-16T07:00:00Z",
        "current_nick": "fake-nick-0000_",
        "connection_errors": [
            "dial tcp 203.0.113.8:6697: i/o timeout",
            "nick change loop: moved off nick fake-nick-0000_ (server says FAKE-NICK-0000 in use)",
            "TLS certificate verification failed: x509: certificate is valid for "
            "irc2.example.net, not irc.example.com",
            "NickServ auth failed for account fake-account",
            "invite failed: PRIVMSG Bot !invite fake-irc-key-0000",
        ],
        "healthy": True,
        "channels": [
            {
                "id": 3,
                "name": "#announce",
                "enabled": True,
                "password": "<redacted>",
                "state": "Monitoring",
                "monitoring": True,
                "monitoring_since": "2026-12-16T07:01:00Z",
                "last_announce": "2026-12-16T09:00:00Z",
                "connection_errors": ["kicked from #announce by Bot on irc.example.com"],
            }
        ],
    },
    {
        "id": 2,
        "name": "Idle Net",
        "enabled": False,
        "connected": False,
        "connected_since": ZERO,
        "healthy": False,
        "channels": [{"name": "#x", "last_announce": ZERO, "monitoring_since": ZERO}],
    },
]
FILTERS: list[dict[str, Any]] = [
    {
        "id": 5,
        "name": "TV 1080p",
        "enabled": True,
        "priority": 10,
        "actions_count": 2,
        "actions_enabled_count": 1,
        "indexers": [{"id": 1, "name": "Example Indexer", "identifier": "example"}],
    },
    {"id": 6, "name": "Music", "enabled": False, "priority": 0, "indexers": None},
]
FILTER: dict[str, Any] = {
    **FILTERS[0],
    "resolutions": ["1080p"],
    "sources": ["WEB-DL", "WEB"],
    "match_releases": "*Example*",
    "freeleech": True,
    "smart_episode": False,
    "max_size": "10GB",
    "min_seeders": 0,
    "delay": 5,
    "except_releases": "",
    "actions": [
        {
            "id": 1,
            "name": "Send to qBittorrent",
            "type": "QBITTORRENT",
            "enabled": True,
            "save_path": "/downloads/tv",
            "client_id": 4,
            "client": {
                "host": "http://192.0.2.20:8080",
                "username": "fake-user",
                "password": "fake-password-0000",
            },
        },
        {
            "name": "Run script",
            "type": "EXEC",
            "enabled": False,
            "exec_cmd": "/scripts/notify.sh",
            "exec_args": "--token fake-token-0000",
        },
    ],
    "external": [
        {
            "name": "check",
            "type": "WEBHOOK",
            "webhook_host": "http://198.51.100.4/hook?apikey=fake-api-key-5555",
            "webhook_headers": "Authorization=Bearer fake-bearer-0000",
        }
    ],
    "notifications": [{"name": "fake-notifier", "webhook": "https://hooks.example.com/x"}],
}
RELEASES: dict[str, Any] = {
    "count": 120,
    "next_cursor": 0,
    "data": [
        {
            "id": 77,
            "filter_status": "FILTER_APPROVED",
            "rejections": ["size above max, ask user@example.com"],
            "indexer": {"id": 1, "name": "Example Indexer", "identifier": "example"},
            "filter": "TV 1080p",
            "protocol": "torrent",
            "timestamp": "2026-12-16T09:00:00Z",
            "info_url": "https://tracker.example.com/t/1?passkey=fake-passkey-1111",
            "download_url": "https://tracker.example.com/dl/1?torrent_pass=fake-passkey-2222",
            "torrent_id": "fake-torrent-id-0000",
            "group_id": "fake-group-0000",
            "name": "Example.Show.S02E05.1080p.WEB-DL",
            "size": 2147483648,
            "uploader": "fake-uploader",
            "action_status": [
                {
                    "id": 1,
                    "status": "PUSH_REJECTED",
                    "action": "Send to qBittorrent",
                    "type": "QBITTORRENT",
                    "client": "qbit",
                    "filter": "TV 1080p",
                    "rejections": ["max active downloads reached"],
                    "timestamp": "2026-12-16T09:00:01Z",
                }
            ],
        }
    ],
}


def _before(text: str, secrets: list[str]) -> str | None:
    # f2c9936's error for ``text``, from the text with the values held marked (#311).
    return ab._error_as_before("network.error", ab._held_marked(text, ())[0], secrets)


async def test_the_request_list_is_exactly_these_reads() -> None:
    assert {(r.method, r.path) for r in REQUESTS.rules} == {
        ("GET", "/api/config"),
        ("GET", "/api/irc"),
        ("GET", "/api/filters"),
        ("GET", "/api/filters/{id:int}"),
        ("GET", "/api/release"),
    }
    assert KINDS["autobrr"] is AUTOBRR


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/filters/external/test"),  # a filter test
        ("POST", "/api/filters/5/duplicate"),
        ("PUT", "/api/filters/5/enabled"),
        ("GET", "/api/filters/5/notifications"),
        ("GET", "/api/filters/x"),
        ("POST", "/api/irc/network/1/cmd"),
        ("POST", "/api/irc/network/1/restart"),
        ("POST", "/api/irc/network/1/channel/announce/announce/process"),
        ("GET", "/api/irc/network/1/channel/announce/history"),
        ("POST", "/api/indexer/1/api/test"),
        ("POST", "/api/download_clients/test"),
        ("POST", "/api/release/77/actions/1/retry"),
        ("DELETE", "/api/release"),
        ("GET", "/api/release?offset=0&limit=5&q=example"),
        ("GET", "/api/release?offset=5&limit=5"),
        ("GET", "/api/keys"),
        ("GET", "/api/logs/files"),
        ("GET", "/api/irc/events"),
    ],
)
async def test_any_other_request_is_refused(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, BASE + path))


async def test_irc_shows_connection_state_and_never_servers_nicks_or_keys() -> None:
    output, context = await call(AUTOBRR, "autobrr_irc", {"/api/irc": NETWORKS})
    [sent] = context.sent
    assert sent.headers["X-API-Token"] == FAKE_KEY
    assert FAKE_KEY not in str(sent.url)
    first, second = output.model_dump()["networks"]
    assert first["name"] == "<<untrusted:autobrr.network.name>>Example Net<</>>"
    assert (first["connected"], first["healthy"]) == (True, True)
    assert first["connected_since"] == "2026-12-16T07:00:00Z"
    [channel] = first["channels"]
    assert (channel["state"], channel["last_announce"]) == ("Monitoring", "2026-12-16T09:00:00Z")
    assert first["errors"][0].startswith("<<untrusted:autobrr.network.error>>dial tcp ")
    assert "[REDACTED-HOST]" in first["errors"][2]
    assert channel["errors"] == [
        "<<untrusted:autobrr.channel.error>>kicked from #announce by [REDACTED] on [REDACTED]<</>>"
    ]
    # Go's zero time means never.
    assert second["connected_since"] is None
    assert second["channels"][0]["last_announce"] is None
    body = dumped(output)
    for leaked in (
        "irc.example.com",
        "fake-nick",
        "FAKE-NICK",
        "fake-account",
        "irc2.example.net",
        "fake-irc-key",
        "bouncer.example.com",
        "fake-proxy-user",
        "203.0.113.9",
        "203.0.113.8",
    ):
        assert leaked not in body, leaked
    for field in ("server", "port", "pass", "nick", "auth", "invite_command", "proxy", "password"):
        assert f'"{field}"' not in body, field


async def test_every_identifying_field_is_scrubbed_from_error_text() -> None:
    # Two networks, each with at most five errors, so that every error below is returned.
    first = {
        "name": "A",
        "server": "ircserver",
        "pass": "fakeacct-pw-77",
        "nick": "zed",
        "current_nick": "altnickname",
        "preferred_nick": "prefnickname",
        "invite_command": "BotX invite zed K3YSECRET9",
        "auth": {"account": "fakeacct", "password": "saslsecret"},
        "proxy": {
            "name": "proxylabel",
            "addr": "proxybox:1080",
            "user": "proxyuser",
            "pass": "pxp",
        },
        "connection_errors": [
            "invite rejected by BotX: bad key K3YSECRET9x",
            "server password fakeacct-pw-77 rejected by ircserver",
            "zed is taken; zedd, xzed and zed2 are free, now altnickname, wanted prefnickname",
            "SASL saslsecret refused for fakeacct",
            "proxy proxylabel is disabled; proxyuser:pxp at proxybox:1080 refused",
            "a sixth error is not returned",
        ],
    }
    second = {
        "name": "B",
        "nick": "someone",
        "bouncer_addr": "zncbox:5000",
        "invite_command": "PRIVMSG Other !invite someone,Third; NOTICE Fourth msg /msg invite",
        "connection_errors": [
            "bouncer zncbox:5000 unreachable",
            "no answer from Other or Third or Fourth",
            "invite via PRIVMSG, NOTICE, msg, /msg and !invite failed",
        ],
    }
    third = {
        "name": "C",
        "pass": "p+ss(1)[x",  # regular-expression characters
        "nick": "zed",
        "current_nick": "a.b",
        "preferred_nick": "abcd",
        "bouncer_addr": "",  # empty values are not secrets
        "invite_command": "go now",
        "auth": {"account": "", "password": "mypass-zed"},
        "connection_errors": [
            "server password p+ss(1)[x rejected; pxss1 ok",
            "nick a.b taken, axb free",
            "account mypass-zed; zed and 2zed",
            "abcdef wanted, a, b",
            "invite x go now y",
        ],
    }
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": [first, second, third]})
    a, b, c = (n["errors"] for n in output.model_dump()["networks"])
    fenced = "<<untrusted:autobrr.network.error>>{}<</>>".format
    assert a == [
        # The invite bot and key, also inside a longer word.
        fenced("invite rejected by [REDACTED]: bad key [REDACTED]x"),
        # A longer value before its parts: the password holds the account name.
        fenced("server password [REDACTED] rejected by [REDACTED]"),
        # A short value as a whole word, or as a nick with digits or "_" after it (#43), never
        # inside another word.
        fenced(
            "[REDACTED] is taken; zedd, xzed and [REDACTED]2 are free, now [REDACTED], wanted "
            "[REDACTED]"
        ),
        fenced("SASL [REDACTED] refused for [REDACTED]"),
        fenced("proxy [REDACTED] is disabled; [REDACTED]:[REDACTED] at [REDACTED] refused"),
    ]
    assert b == [
        fenced("bouncer [REDACTED] unreachable"),
        # Each bot of an invite command split on spaces, ";" and ",".
        fenced("no answer from [REDACTED] or [REDACTED] or [REDACTED]"),
        # The IRC verbs of an invite command stay readable.
        fenced("invite via PRIVMSG, NOTICE, msg, /msg and !invite failed"),
    ]
    assert c == [
        # Taken literally, not as a pattern.
        fenced("server password [REDACTED] rejected; pxss1 ok"),
        fenced("nick [REDACTED] taken, axb free"),
        # The password holding the nick goes first; a short value after a digit stays.
        fenced("account [REDACTED]; [REDACTED] and 2zed"),
        # Four characters and longer: also inside a word. Empty values change nothing.
        fenced("[REDACTED]ef wanted, a, b"),
        # The whole invite command, before its words.
        fenced("invite x [REDACTED] y"),
    ]


async def test_filters_list_names_priorities_and_indexers() -> None:
    output, context = await call(
        AUTOBRR, "autobrr_filters", {"/api/filters": FILTERS}, {"limit": 1}
    )
    assert [r.url.path for r in context.sent] == ["/api/filters"]
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (2, 1, True)
    [item] = data["items"]
    assert item["indexers"] == ["<<untrusted:autobrr.indexer.name>>Example Indexer<</>>"]
    assert (item["priority"], item["actions_count"], item["match"], item["actions"]) == (
        10,
        2,
        None,
        None,
    )


async def test_one_filter_shows_set_match_fields_and_action_names_only() -> None:
    output, context = await call(AUTOBRR, "autobrr_filters", {"/api/filters/5": FILTER}, {"id": 5})
    assert [r.url.path for r in context.sent] == ["/api/filters/5"]
    [item] = output.model_dump()["items"]
    match = item["match"]
    assert set(match) == {
        "resolutions",
        "sources",
        "match_releases",
        "freeleech",
        "max_size",
        "delay",
    }
    assert match["resolutions"] == ["<<untrusted:autobrr.filter.resolutions>>1080p<</>>"]
    assert (match["freeleech"], match["delay"]) == (True, 5)
    assert item["actions"] == [
        {
            "name": "<<untrusted:autobrr.action.name>>Send to qBittorrent<</>>",
            "type": "QBITTORRENT",
            "enabled": True,
        },
        {
            "name": "<<untrusted:autobrr.action.name>>Run script<</>>",
            "type": "EXEC",
            "enabled": False,
        },
    ]
    body = dumped(output)
    for leaked in (
        "fake-password",
        "fake-user",
        "192.0.2.20",
        "/downloads",
        "/scripts",
        "fake-token",
        "fake-api-key-5555",
        "198.51.100.4",
        "fake-bearer",
        "fake-notifier",
        "hooks.example.com",
    ):
        assert leaked not in body, leaked


async def test_a_secret_in_a_match_field_is_redacted() -> None:
    leaky = {**FILTER, "match_releases": "x apikey=fake-secret-9999 user@example.com"}
    output, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters/5": leaky}, {"id": 5})
    body = dumped(output)
    assert "fake-secret-9999" not in body
    assert "user@example.com" not in body


async def test_releases_show_outcomes_and_never_urls_or_ids() -> None:
    output, context = await call(
        AUTOBRR,
        "autobrr_releases",
        {"/api/release": RELEASES},
        {"limit": 5, "push_status": "rejected"},
    )
    assert dict(context.sent[0].url.params) == {
        "offset": "0",
        "limit": "5",
        "push_status": "PUSH_REJECTED",
    }
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (120, 1, True)
    [release] = data["items"]
    assert (
        release["name"] == "<<untrusted:autobrr.release.name>>Example.Show.S02E05.1080p.WEB-DL<</>>"
    )
    assert (release["filter_status"], release["size"]) == ("FILTER_APPROVED", 2147483648)
    assert release["rejections"] == [
        "<<untrusted:autobrr.release.rejection>>size above max, ask [REDACTED-EMAIL]<</>>"
    ]
    [push] = release["pushes"]
    assert (push["status"], push["type"]) == ("PUSH_REJECTED", "QBITTORRENT")
    assert push["client"] == "<<untrusted:autobrr.client.name>>qbit<</>>"
    assert push["rejections"] == [
        "<<untrusted:autobrr.push.rejection>>max active downloads reached<</>>"
    ]
    body = dumped(output)
    for leaked in (
        "tracker.example.com",
        "fake-passkey",
        "fake-torrent-id",
        "fake-group",
        "fake-uploader",
    ):
        assert leaked not in body, leaked


async def test_a_secret_is_removed_whole_before_the_redactor_runs() -> None:
    network = {
        "name": "E",
        "nick": "alice",
        "preferred_nick": "mail",
        "current_nick": "bo\u200bbby",
        "proxy": {"addr": "http://fakeuser:fakepw@proxy.example:8080"},
        "connection_errors": [
            "proxy http://fakeuser:fakepw@proxy.example:8080 refused",
            "ali\u200bce and a\u00adlice are taken",
            "write to user@example.com",
            "dial tcp irc.example.com:6697: i/o timeout",
            "bobby left",
        ],
    }
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": [network]})
    [result] = output.model_dump()["networks"]
    fenced = "<<untrusted:autobrr.network.error>>{}<</>>".format
    assert result["errors"] == [
        # A secret shaped like a URL goes whole, scheme and port with it.
        fenced("proxy [REDACTED] refused"),
        # An invisible character cannot split a secret.
        fenced("[REDACTED] and [REDACTED] are taken"),
        # A short secret does not cut into the redactor's own mark.
        fenced("write to [REDACTED-EMAIL]"),
        # A port number stays.
        fenced("dial tcp [REDACTED-HOST]:6697: i/o timeout"),
        # A secret with an invisible character in autobrr's own data is cleaned the same way.
        fenced("[REDACTED] left"),
    ]


@pytest.mark.parametrize(
    ("status", "sent"),
    [
        ("approved", "PUSH_APPROVED"),
        ("rejected", "PUSH_REJECTED"),
        ("error", "PUSH_ERROR"),
        ("pending", "PENDING"),
    ],
)
async def test_each_push_status_is_sent_as_autobrr_names_it(status: str, sent: str) -> None:
    _, context = await call(
        AUTOBRR, "autobrr_releases", {"/api/release": RELEASES}, {"push_status": status}
    )
    assert context.sent[0].url.params["push_status"] == sent


async def test_no_push_status_sends_none() -> None:
    _, context = await call(AUTOBRR, "autobrr_releases", {"/api/release": RELEASES})
    assert dict(context.sent[0].url.params) == {"offset": "0", "limit": "50"}


async def test_a_match_list_is_cut_at_fifty() -> None:
    long = {**FILTER, "resolutions": [f"r{i}" for i in range(60)]}
    output, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters/5": long}, {"id": 5})
    [item] = output.model_dump()["items"]
    assert len(item["match"]["resolutions"]) == 50


async def test_a_disabled_network_is_not_counted_unhealthy() -> None:
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": NETWORKS})
    assert (
        output.text().splitlines()[0] == "autobrr main: 2 of 2 IRC networks, 0 of these unhealthy"
    )


async def test_irc_is_paged_and_a_networks_channels_are_capped() -> None:
    # #43: networks come back a page at a time, and a network's channels are capped.
    channels = [{"name": f"#c{i}", "enabled": True} for i in range(MAX_NESTED + 1)]
    networks = [{"id": i, "name": f"N{i}", "channels": channels} for i in range(3)]
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": networks}, {"limit": 2})
    result = output.model_dump()
    assert (result["total"], result["returned"], result["truncated"]) == (3, 2, True)
    assert [n["id"] for n in result["networks"]] == [0, 1]
    first = result["networks"][0]
    assert len(first["channels"]) == MAX_NESTED
    assert (first["channels_total"], first["channels_truncated"]) == (MAX_NESTED + 1, True)
    assert f"({MAX_NESTED} of {MAX_NESTED + 1} channels)" in output.text()
    whole, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": networks[:1]})
    assert whole.model_dump()["truncated"] is False


async def test_a_filters_indexers_are_capped() -> None:
    indexers = [{"name": f"idx{i}"} for i in range(MAX_NESTED + 1)]
    output, _ = await call(
        AUTOBRR, "autobrr_filters", {"/api/filters": [{"id": 1, "name": "f", "indexers": indexers}]}
    )
    [result] = output.model_dump()["items"]
    assert len(result["indexers"]) == MAX_NESTED
    assert (result["indexers_total"], result["indexers_truncated"]) == (MAX_NESTED + 1, True)


async def test_blank_and_non_text_fields_are_not_secrets() -> None:
    network = {"name": "D", "pass": "   ", "nick": 7, "connection_errors": ["a   b"]}
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": [network]})
    [result] = output.model_dump()["networks"]
    assert result["errors"] == ["<<untrusted:autobrr.network.error>>a   b<</>>"]


async def test_odd_values_are_dropped() -> None:
    odd = {
        "count": "many",
        "data": [
            {
                "timestamp": "yesterday",
                "filter_status": "<script>",
                "rejections": "not a list",
                "indexer": "Example",
                "size": -1.5,
                "action_status": [
                    7,
                    {"status": "a b c d e f g h i j k l m n o p q r s t u v w x y z"},
                ],
            }
        ],
    }
    output, _ = await call(AUTOBRR, "autobrr_releases", {"/api/release": odd})
    data = output.model_dump()
    assert data["total"] == 1
    [release] = data["items"]
    for key in ("time", "filter_status", "indexer", "size"):
        assert release[key] is None, key
    assert release["rejections"] == []
    [push] = release["pushes"]
    assert push["status"] is None


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("autobrr_filters", {"id": 0}),
        ("autobrr_filters", {"id": "5"}),
        ("autobrr_filters", {"id": 5.5}),
        ("autobrr_releases", {"push_status": "PUSH_APPROVED"}),
        ("autobrr_releases", {"q": "example"}),
        ("autobrr_releases", {"limit": 501}),
    ],
)
async def test_bad_arguments_are_refused(name: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        tool(AUTOBRR, name).input_model.model_validate_json(json.dumps(arguments))


async def test_a_wrong_shape_is_a_tool_error() -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(AUTOBRR, "autobrr_irc", {"/api/irc": {"networks": []}})
    with pytest.raises(ToolError, match="expected shape"):
        await call(AUTOBRR, "autobrr_releases", {"/api/release": {"data": {}}})


async def test_the_probe_reads_the_version_from_config_only() -> None:
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200, json={"version": "v1.93.0", "host": "192.0.2.10", "config_dir": "/config"}
        )

    client = ServiceClient("main", BASE, REQUESTS, transport=httpx.MockTransport(handle))
    assert AUTOBRR.probe is not None
    probe = await AUTOBRR.probe(client)
    await client.aclose()
    assert probe.version == "v1.93.0"
    assert [r.url.path for r in sent] == ["/api/config"]


@pytest.mark.parametrize(
    ("written", "network"),
    [
        # A network's own secret inside a held value: masking it first would break the value up.
        ("fake-irc-pass-0000-extra", ["irc-pass-0000"]),
        # An invisible character inside a held value, as the app wrote it.
        ("fake-zero\u200bwidth-pass", []),
    ],
)
def test_a_held_value_goes_before_the_error_text_is_changed(
    written: str, network: list[str]
) -> None:
    # GHSA-g586-q6f4-wwfc
    with holding(HeldSecrets([written])):
        [error] = ab._errors("network.error", [f"auth failed: {written} rejected"], network)
    assert error == f"<<untrusted:autobrr.network.error>>auth failed: {REDACTED} rejected<</>>"


def test_a_host_and_a_network_secret_holding_a_held_value_are_masked_whole() -> None:
    errors = [
        "dial tcp: lookup jdoe.ddns.example: no such host",
        "NickServ rejected fakeuser01-Irc-Pw-777",
    ]
    with holding(HeldSecrets(["jdoe", "fakeuser01"])):
        # The account's own name is a network secret too, and held.
        found = ab._errors("network.error", errors, ["fakeuser01-Irc-Pw-777", "fakeuser01"])
    assert found == [
        "<<untrusted:autobrr.network.error>>dial tcp: lookup [REDACTED-HOST]: no such host<</>>",
        f"<<untrusted:autobrr.network.error>>NickServ rejected {REDACTED}<</>>",
    ]


def test_a_host_label_at_its_length_limit_holding_a_held_value_is_masked_whole() -> None:
    error = "dial tcp: lookup jdoe-" + "h" * 58 + ".ddns.example: no such host"
    expected = [
        "<<untrusted:autobrr.network.error>>dial tcp: lookup [REDACTED-HOST]: no such host<</>>"
    ]
    assert ab._errors("network.error", [error], []) == expected
    with holding(HeldSecrets(["jdoe"])):
        assert ab._errors("network.error", [error], []) == expected


def test_many_host_labels_with_held_values_cost_time_linear_in_their_number() -> None:
    # Were a label with a mark able to match two ways, a failed match would retry 2**n of them:
    # about 8 s for these 24 labels, against well under a millisecond.
    error = "dial tcp: lookup " + "x1fakeuser01." * 24 + "9: no such host"
    with holding(HeldSecrets(["fakeuser01"])):
        started = time.perf_counter()
        ab._errors("network.error", [error], [])
        assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    ("name", "masked"),
    [
        ("a-b.example.net", True),
        ("a.example.net", True),
        ("-ab.example.net", False),
        ("ab-.example.net", False),
    ],
)
def test_a_host_label_neither_starts_nor_ends_with_a_dash(name: str, masked: bool) -> None:
    [found] = ab._errors("network.error", [f"dial tcp: lookup {name}: no such host"], [])
    assert (REDACTED_HOST in found) is masked


async def test_a_short_nick_is_found_with_digits_after_it() -> None:
    # #43: an alternative nick adds digits (bob12); a "_" (bob_0, irc-go's retry) ends a word.
    network = {
        "name": "F",
        "nick": "bob",
        "connection_errors": ["bob_0 and bob12 and bob_ joined; bobcat, bob2x and xbob stayed"],
    }
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": [network]})
    [result] = output.model_dump()["networks"]
    assert result["errors"] == [
        "<<untrusted:autobrr.network.error>>[REDACTED]_0 and [REDACTED]12 and [REDACTED]_ "
        "joined; bobcat, bob2x and xbob stayed<</>>"
    ]


async def test_an_address_at_a_secret_host_is_masked_whole() -> None:
    # #43: the secret goes first, so the redactor no longer sees an address; its local part
    # goes with it.
    network = {
        "name": "G",
        "server": "irc.example.net",
        "connection_errors": [
            "mail ops+irc@irc.example.net, OPS@IRC.EXAMPLE.NET or ops@mail.irc.example.net"
        ],
    }
    output, _ = await call(AUTOBRR, "autobrr_irc", {"/api/irc": [network]})
    [result] = output.model_dump()["networks"]
    # The last one still reads as an address once the host is marked, so the redactor masks it
    # as one (#212).
    assert result["errors"] == [
        "<<untrusted:autobrr.network.error>>mail [REDACTED]@[REDACTED], [REDACTED]@[REDACTED] or "
        "[REDACTED-EMAIL]<</>>"
    ]


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        # Not a hex letter, which the redactor would mask before the address step reads it.
        ("g" * 400_000, "irc.example.net"),
        ("g.-" * 130_000, "irc.example.net"),
        ("-b1" * 200_000 + "x", "b1"),
        ("b" + "1" * 400_000 + "x", "b"),
        ("_" * 400_000 + "x", "_"),
        ("1_" * 200_000 + "x", "1_"),
    ],
)
def test_long_runs_cost_time_linear_in_their_length(text: str, secret: str) -> None:
    # #43: an address's local part or a short nick's digits, read once, not from every start.
    started = time.perf_counter()
    ab._errors("network.error", [text], [secret])
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    ("text", "secrets", "held"),
    [
        # A value overlapping itself, and one overlapping another, with a held value in the run.
        ("user:pw@" + "ab" * 40_000 + "@example.org", ["abab", "baba", "ababab"], ["ababa"]),
        (" ".join(["kqmvtr"] * 1_500), ["kqmv", "mvtr"], []),
        # Short values each a word only once the one before is masked.
        ("wxyzab12-" * 1_000, ["wxyz", "ab", "12"], []),
        # Values found across a marker, beside each other.
        ("D]ab" * 20_000, ["D]ab", "ab["], []),
        ("a]b[c" * 20_000, ["a]b[c", "]b[", "b[c]"], []),
        # A megabyte of values with many brackets, whose pieces are not looked for.
        ("]" * 20 + "a" + "[" * 20, ["]" * 20 + "a" + "[" * 20, "a]b[c", "]b["], []),
    ],
)
def test_overlapping_runs_cost_time_linear_in_their_length(
    text: str, secrets: list[str], held: list[str]
) -> None:
    # #311: each place is masked once, and a short value waits for one place, not every order.
    if len(text) < 100:
        text *= 1_000_000 // len(text)
    started = time.perf_counter()
    with holding(HeldSecrets(held)):
        ab._errors("network.error", [text], secrets)
    assert time.perf_counter() - started < 1.0


_OPEN = "<<untrusted:autobrr.network.error>>"
_WHOLE = f"{_OPEN}[REDACTED]<</>>"


def _padded(tail: str, size: int) -> str:
    # Words of no value and then ``tail``, to ``size`` characters: past the length limit, so
    # every error that masks it shows the same.
    return ("x " * size)[: size - len(tail)] + tail


# Six values of a length, each overlapping each other, and the run of each two: their 720 orders
# give as many texts.
_TIED = ["aaaaab", "bbbbab", "babaab", "babbab", "bbaaab", "baaaba"]
_TIED_RUNS = (
    "aaaaabbbbab aaaaababaab aaaaababbab aaaaabbaaab aaaaabaaaba bbbbabaab bbbbabbab bbbbabbaaab "
    "bbbbabaaaba babbabaab babaabbaaab baaababaab babbabbaaab baaababbab bbaaaba"
)


_INVALID = [f"inv{at:03d}word{'z' * (at % 30)}" for at in range(100)]
# The runs of each two of the first four.
_TIED4_RUNS = "aaaaabbbbab aaaaababaab aaaaababbab bbbbabaab bbbbabbab babbabaab"


@pytest.mark.parametrize(
    ("text", "secrets", "held"),
    [
        # Values in 720 orders, and 100 more not in the error: each is read for, but only those
        # that may be found are taken out (#317 review: 3.8 s).
        (_padded(f" {_TIED_RUNS}", 1_388), [*_TIED, *_INVALID], []),
        # The same with a form of a held value 0.4.1 did not hold, so the error is made twice,
        # once with only the forms it held, within one budget for the orders (#317 review: 2.4 s).
        (_padded(f" {_TIED_RUNS} pw\\u0026q9zz9w", 1_388), [*_TIED, *_INVALID], ["pw&q9zz9w"]),
        (_padded(f" {_TIED4_RUNS} pw\\u0026q9zz9w", 600), _TIED[:4], ["pw&q9zz9w"]),
        # Hundreds of values (9.9 s for 1,000 before), none of them in the error.
        (_padded("", 600), [f"v{at:03d}{'q' * (at % 7)}" for at in range(500)], []),
        (_padded("", 100_000), [f"v{at:03d}{'q' * (at % 7)}" for at in range(500)], []),
        # A megabyte of values sharing a long start with the text, none of them in it.
        ("b" * 1_000_000, ["b" * at + "q" for at in range(4, 36)], []),
        # Short values, each waiting for the one beside it, in a chain.
        ("ab12cd34ef56gh-" * 3_000, ["ab", "12", "cd", "34", "ef", "56", "gh"], []),
    ],
)
def test_many_values_cost_time_linear_in_their_number(
    text: str, secrets: list[str], held: list[str]
) -> None:
    started = time.perf_counter()
    with holding(HeldSecrets(held)):
        ab._errors("network.error", [text], secrets)
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(("size", "whole"), [(83_333, False), (83_334, True)])
def test_an_error_and_its_bound_read_the_orders_within_one_budget(size: int, whole: bool) -> None:
    # #311: with a form of a held value 0.4.1 did not hold in it, the error is made again with
    # only the forms it held (see _error), and both read their orders' texts from one budget:
    # three texts each, up to 500,000 characters in all. Without the held value, 83,334 is read.
    text = _padded(" auth wxyzab now pw\\u0026q9zz9w", size)
    with holding(HeldSecrets(["pw&q9zz9w"])):
        [found] = ab._errors("network.error", [text], ["wxyz", "yzab"])
    assert (found == _WHOLE) is whole
    assert found.startswith(f"{_OPEN}x x x") is not whole


@pytest.mark.parametrize(("size", "whole"), [(400, False), (401, True)])
def test_an_error_and_its_bound_take_the_values_out_within_one_budget(
    monkeypatch: pytest.MonkeyPatch, size: int, whole: bool
) -> None:
    # #311: as above, for what the step that takes the values out reads: 5! * 2! = 240 orders
    # twice, here up to 2 * 240 * 400 characters.
    monkeypatch.setattr(ab, "_TIE_SCRUB", 2 * 240 * 400)
    tied = [f"qwert{at}" for at in range(5)]
    text = _padded(f" auth wxyzab now {' '.join(tied)} pw\\u0026q9zz9w", size)
    with holding(HeldSecrets(["pw&q9zz9w"])):
        [found] = ab._errors("network.error", [text], [*tied, "wxyz", "yzab"])
    assert (found == _WHOLE) is whole
    assert found.startswith(f"{_OPEN}x x x") is not whole


@pytest.mark.parametrize("tail", [" ted", " uncated"])
def test_an_error_shows_no_text_past_where_its_bounds_were_cut(tail: str) -> None:
    # #311: the bounds of these values are cut at the length limit before the last word, and
    # the error, which masks each run as one marker, is not. The limit's marker spells the
    # word's letters, which the bounds do not show for it.
    text = "auth " + " ".join(["kbakbb"] * 40) + tail
    assert ab._errors("network.error", [text], ["kbak", "akbb"]) == [_WHOLE]


def test_values_with_more_pieces_than_are_looked_for_mask_the_error_whole() -> None:
    # #311: each piece of a value with a bracket is looked for in the whole text, so a value
    # with many brackets would read it as many times: past 32 pieces in the text, the error is
    # masked whole. One not in the text masks nothing, so it is not counted.
    forms = [f"p{at:02d}[R" for at in range(33)]
    text = "auth " + " ".join(f"p{at:02d}" for at in range(32)) + " now"
    pieces = ab._pieces(forms, text)
    assert pieces is not None
    assert len(pieces) == 32
    assert not ab._Masked(text, forms).whole
    assert ab._pieces(forms, f"{text} p32") is None
    assert ab._Masked(f"{text} p32", forms).whole
    found = ab._errors("network.error", [f"{text} p32"], forms)
    assert found == [_WHOLE]


def test_a_held_value_with_many_brackets_masks_only_errors_that_hold_its_pieces() -> None:
    # #311: a held value's pieces are looked for only where the text holds them.
    held = "]" * 33 + "a"
    with holding(HeldSecrets([held])):
        found = ab._errors("network.error", ["auth wxyzab now"], ["wxyz", "yzab"])
        assert found == ["<<untrusted:autobrr.network.error>>auth [REDACTED] now<</>>"]
        found = ab._errors("network.error", ["auth wxyzab ]]a ]]]a now"], ["wxyz", "yzab"])
        assert found == ["<<untrusted:autobrr.network.error>>auth [REDACTED] ]]a ]]]a now<</>>"]


@pytest.mark.parametrize(("pieces", "whole"), [(48, False), (51, True)])
def test_pieces_past_what_is_read_for_them_mask_the_error_whole(pieces: int, whole: bool) -> None:
    # #311: each piece not yet looked for reads the whole text, up to 50,000,000 characters.
    forms = [f"q{at:02d}[R" for at in range(pieces)]
    assert ab._Masked("x" * 1_000_000, forms).whole is whole


@pytest.mark.parametrize(
    ("text", "forms", "whole"),
    [
        # Each place a piece is found counts, masked or not: up to 1,000,000 of them, the last
        # here one not masked.
        ("b" * 999_999 + " b", ["bbbb", "b[R"], False),
        ("b" * 1_000_000 + " b", ["bbbb", "b[R"], True),
        # So does each place not all of which is masked, which is kept to be read again: up to
        # 100,000.
        ("b " * 100_000, ["b[R"], False),
        ("b " * 100_001, ["b[R"], True),
    ],
)
def test_a_piece_found_more_often_than_is_read_masks_the_error_whole(
    text: str, forms: list[str], whole: bool
) -> None:
    assert ab._Masked(text, forms).whole is whole


@pytest.mark.parametrize(("count", "whole"), [(100_000, False), (100_001, True)])
def test_short_values_waiting_more_often_than_are_read_mask_the_error_whole(
    count: int, whole: bool
) -> None:
    # #311: a short value that is not a word waits for the place beside it, each place kept to
    # be read again: up to 100,000 of them.
    assert ab._Masked("xab " * count, ["ab"]).whole is whole


@pytest.mark.parametrize(
    ("tied", "whole"),
    [
        # Two that overlap and four other values of their length: 6! = 720 orders.
        (["abcd", "efgh", "ijkl", "mnop"], False),
        # Two that overlap, and six values of another length: 2! * 6! = 1,440 orders.
        ([f"qwert{at}" for at in range(6)], True),
    ],
)
def test_values_in_more_orders_than_are_read_mask_the_error_whole(
    tied: list[str], whole: bool
) -> None:
    # #311: f2c9936, and these steps before, took values of the same length in a set's order;
    # one not found in the text masks nothing wherever it is, so only those found are taken in
    # every order, up to 720 orders.
    text = "auth wxyzab now " + " ".join(tied)
    [found] = ab._errors("network.error", [text], [*tied, "wxyz", "yzab", "absent"])
    masked = " ".join([REDACTED] * len(tied))
    assert found == (_WHOLE if whole else f"{_OPEN}auth [REDACTED] now {masked}<</>>")
    taken = ab._may_be_found(sorted([*tied, "wxyz", "yzab", "absent"], key=len), text)
    assert "absent" not in taken
    assert (ab._tie_groups(taken) is None) is whole


@pytest.mark.parametrize(("size", "whole"), [(33_333, False), (33_334, True)])
def test_bounds_past_what_the_values_step_reads_mask_the_error_whole(
    size: int, whole: bool
) -> None:
    # #311: five values of a length and two that overlap, all found, may have been taken out in
    # 5! * 2! = 240 orders, for each of which the step that takes them out reads the text: up to
    # 8,000,000 characters.
    tied = [f"qwert{at}" for at in range(5)]
    text = _padded(f" auth wxyzab now {' '.join(tied)}", size)
    [found] = ab._errors("network.error", [text], [*tied, "wxyz", "yzab"])
    assert (found == _WHOLE) is whole
    assert found.startswith(f"{_OPEN}x x x") is not whole


@pytest.mark.parametrize(("size", "whole"), [(1_000, False), (1_001, True)])
def test_bounds_read_up_to_what_the_steps_after_read_exactly(
    monkeypatch: pytest.MonkeyPatch, size: int, whole: bool
) -> None:
    # #311: values of two lengths, one order, whose one text the steps after read: up to the
    # cap itself, here made 1,000 characters.
    monkeypatch.setattr(ab, "_TIE_READ", 1_000)
    [found] = ab._errors("network.error", [_padded(" auth abcdeXY now", size)], ["abcde", "deXY"])
    assert (found == _WHOLE) is whole


@pytest.mark.parametrize(("size", "whole"), [(400, False), (401, True)])
def test_bounds_read_the_texts_with_a_value_marked_with_a_held_one(
    monkeypatch: pytest.MonkeyPatch, size: int, whole: bool
) -> None:
    # #311: "k2bc%" overlaps a form of the held value, so the error is read with it marked with
    # that value too: five texts for the two orders of "wxyz" and "yzab", and three more for the
    # error with only the forms 0.4.1 held (see _error), 406 characters each at 400. The cap is
    # made 8 * 406 characters.
    monkeypatch.setattr(ab, "_TIE_READ", 8 * 406)
    text = _padded(" auth wxyzab now k2bc%40c3k", size)
    with holding(HeldSecrets(["bc@c3k"])):
        [found] = ab._errors("network.error", [text], ["k2bc%", "wxyz", "yzab"])
    assert (found == _WHOLE) is whole
    assert found.startswith(f"{_OPEN}x x x") is not whole


@pytest.mark.parametrize(("count", "whole"), [(4, False), (5, True)])
def test_a_piece_found_as_often_as_is_read_at_a_masked_place_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, count: int, whole: bool
) -> None:
    # #311: "bb" and "zzzzz", pieces of the values beside a marker, found five times in all, at
    # places masked already, the cap here; one more masks the error whole. A piece at a place
    # masked already masks nothing more, so "xxxb" and "byyy" stay two markers.
    monkeypatch.setattr(ab, "_PIECES_FOUND", 5)
    text = "auth xxxbbyyy now " + "zzzzz " * count
    secrets = ["zzzzz[R", "bb[R", "byyy", "xxxb", "zzzzz"]
    [found] = ab._errors("network.error", [text], secrets)
    if whole:
        assert found == _WHOLE
    else:
        assert found == f"{_OPEN}auth [REDACTED][REDACTED] now {'[REDACTED] ' * count}<</>>"


@pytest.mark.parametrize(
    ("text", "secrets", "held"),
    [
        # These steps took the values out of the text with "k2bc%" marked with the held value:
        # read from the text without, their errors show the password after "&p=", and so would
        # this one.
        (
            "https://irc.example.net/?k=badb32k2bc%40c3kbadb32k2&p=pwusfjpQ",
            ["b32k2", "badb3", "k2bc%"],
            ["bc@c3k"],
        ),
        # Found at once, the value "2" shows after "%3A", where every order masked it: the
        # characters shown do not tell them apart, the values' forms do.
        ("2a2d3233a3%40pwxyyqyyxQ%3A2a2d3233a3", ["a2d323", "3233a3", "2"], []),
    ],
)
def test_values_found_at_once_are_bounded_by_each_orders_text_and_values(
    text: str, secrets: list[str], held: list[str]
) -> None:
    # #311 (from the #317 review).
    with holding(HeldSecrets(held)):
        assert ab._errors("network.error", [text], secrets) == [_WHOLE]


@pytest.mark.parametrize(("size", "whole"), [(125_000, False), (125_001, True)])
def test_bounds_read_up_to_the_values_step_cap_exactly(size: int, whole: bool) -> None:
    # #311: six pairs of values of a length, 2**6 = 64 orders, read up to 64 * 125,000 =
    # 8,000,000 characters. Only "wxyz" and "yzab" overlap, so the steps after read 3 texts.
    pairs = ["wxyz", "yzab", "qhost", "qport", "qnicka", "qnickb", "qaccnta", "qaccntb"]
    pairs += ["qpasswda", "qpasswdb", "qchannela", "qchannelb"]
    text = _padded(f" auth wxyzab now {' '.join(pairs[2:])}", size)
    [found] = ab._errors("network.error", [text], pairs)
    assert (found == _WHOLE) is whole
    assert found.startswith(f"{_OPEN}x x x") is not whole


@pytest.mark.parametrize(("size", "whole"), [(166_666, False), (166_667, True)])
def test_bounds_past_what_the_steps_after_read_mask_the_error_whole(size: int, whole: bool) -> None:
    # #311: two values that overlap give two texts in each order's step, f2c9936's and these
    # steps' own, which the steps after read, all but the first of f2c9936's (that error is
    # read anyway): three texts, up to 500,000 characters.
    text = _padded(" auth wxyzab now", size)
    [found] = ab._errors("network.error", [text], ["wxyz", "yzab"])
    assert (found == _WHOLE) is whole
    assert found.startswith(f"{_OPEN}x x x") is not whole


def test_values_are_read_for_only_where_they_may_be_found() -> None:
    # #311: a value not in the text in any case, without a bracket, and not in a marker masks
    # nothing in any order; one in a marker may be found in one another left.
    assert ab._may_be_found(["DACT", "absent", "wxyz"], "auth wxyzab now") == ["DACT", "wxyz"]
    assert ab._may_be_found(["\u00e9t\u00e9", "absent"], "auth \u00c9T\u00c9 now") == [
        "\u00e9t\u00e9"
    ]
    assert ab._pieces(["ab[R", "zz[R"], "auth ab \u00e9t\u00e9") == [(True, "ab")]
    assert ab._pieces(["ab[R", "ab[Rq"], "auth ab now") == [(True, "ab")]


def test_values_too_many_to_pair_quickly_are_found_at_once() -> None:
    # #311: whether values may touch is read for each two of them, which grow as the square of
    # their number (40 s for 2,000 before): past 64, they are found at once, which gives the
    # same text where they cannot touch.
    forms = [f"v{at:04d}q" for at in range(2_000)]
    text = " ".join(forms)
    assert ab._apart(text, forms[:64])
    started = time.perf_counter()
    assert not ab._apart(text, forms[:65])
    assert not ab._apart(text, forms)
    assert time.perf_counter() - started < 1.0
    assert ab._scrub(text, forms[:65]) == (" ".join([HELD_MARK] * 65 + forms[65:]), False)


def test_a_network_value_holding_a_held_value_is_found_beside_another_values_marker() -> None:
    # #311: read as it marks the held value, "abcfakeheld" is "abc" and the mark, which is a
    # marker once the values are taken out: so it is found where "abc" is beside another value's
    # marker, as taking the values out one after another found it.
    with holding(HeldSecrets(["fakeheld"])):
        found = ab._errors(
            "network.error", ["auth abcxyzxyzxyzxyzxyzxyz now"], ["abcfakeheld", "xyz" * 6]
        )
    assert found == ["<<untrusted:autobrr.network.error>>auth [REDACTED][REDACTED] now<</>>"]


def test_an_overlapping_error_with_a_held_value_is_bounded_by_each_steps_own_text() -> None:
    # #311: a network value that overlaps the held value is masked with it in one text and not
    # in the other. Taken out one after another in one order, these steps' own error, and
    # f2c9936's with that value masked with the held one, each read looser than f2c9936's (see
    # _looser), so that order masked the whole error; the values found at once are bounded by it.
    text = "user:pwnmzutQ@ckdbdkb2k%2Bkc2ckdbdkb@example.org"
    with holding(HeldSecrets(["2k+kc2"])):
        found = ab._errors("network.error", [text], ["kb2k%", "bdkb", "ckdb"])
    assert found == [_WHOLE]


def test_values_too_many_to_read_together_quickly_are_found_at_once_alike(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #311: values that cannot touch are taken out one after another, which any order gives
    # alike; where that is too long to tell, they are found at once, which gives the same text.
    text = "auth wxyz and yzab now"
    assert ab._apart(text, ["wxyz", "yzab"])
    quick = ab._scrub(text, ["wxyz", "yzab"])
    monkeypatch.setattr(ab, "_APART_READ", 0)
    assert not ab._apart(text, ["wxyz", "yzab"])
    assert ab._scrub(text, ["wxyz", "yzab"]) == quick


def test_a_short_value_of_digits_alone_is_not_found_at_the_start_of_a_port() -> None:
    # #43: digits after a short nick are allowed; after a value of digits they are a port's.
    [found] = ab._errors(
        "network.error", ["dial tcp irc.example.net:6697 refused; 66 left"], ["66"]
    )
    assert ":6697 refused; [REDACTED] left" in found


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        # The user name in a URL and a value after "=" are the redactor's to find, by the "@" and
        # the marker; the address step comes after it.
        ("https://alice:pw@irc.example.net/x", "https://[REDACTED]@[REDACTED]/x"),
        ("login ops@irc.example.net = hunter2xyz", "login [REDACTED]@[REDACTED] = [REDACTED]"),
    ],
)
def test_the_address_step_leaves_the_redactor_its_context(text: str, kept: str) -> None:
    [found] = ab._errors("network.error", [text], ["irc.example.net"])
    assert kept in found
    assert "alice" not in found
    assert "hunter2xyz" not in found


def test_an_address_at_a_held_value_is_masked_whole() -> None:
    # The held value is marked first, so the address step reads its mark, not the marker.
    with holding(HeldSecrets(["irc.example.net"])):
        [found] = ab._errors("network.error", ["mail ops@irc.example.net now"], [])
    assert "ops" not in found
    assert "[REDACTED]@[REDACTED] now" in found


@pytest.mark.parametrize(
    ("text", "secret", "kept", "gone"),
    [
        # #212: a removed value no longer splits a run the redactor masks whole.
        ("bob1_Xk9Qw8Rt2Lp5Mn3Zz rejected", "bob", "[REDACTED] rejected", "Xk9Qw8"),
        ("Bearer alice+bob12 rejected", "bob", "Bearer [REDACTED] rejected", "alice"),
        ("bobby_Xk9Qw8Rt2Lp5Mn3Zz rejected", "bobby", "[REDACTED] rejected", "Xk9Qw8"),
        # A value that starts partway into a label, and a percent-encoded "@".
        ("mail ops@xirc.example.net failed", "irc.example.net", "[REDACTED]@[REDACTED]", "ops"),
        ("mail ops%40irc.example.net failed", "irc.example.net", "[REDACTED][REDACTED]", "ops"),
    ],
)
def test_a_removed_value_leaves_no_fragment_of_the_run_around_it(
    text: str, secret: str, kept: str, gone: str
) -> None:
    [found] = ab._errors("network.error", [text], [secret])
    assert kept in found
    assert gone not in found
    assert "zqmcparr" not in found


@pytest.mark.parametrize(
    ("text", "at"),
    [("mail ops@xirc.example.net failed", "@"), ("mail ops%40irc.example.net failed", "")],
)
def test_an_address_partway_into_a_held_value_is_masked_whole(text: str, at: str) -> None:
    # #212: the same for a held value, which is marked before the address step reads the text.
    with holding(HeldSecrets(["irc.example.net"])):
        [found] = ab._errors("network.error", [text], [])
    assert "ops" not in found
    assert f"[REDACTED]{at}[REDACTED] failed" in found


@pytest.mark.parametrize(
    "text",
    [
        "o" * 400_000 + "%40irc.example.net",
        "o@" + "x" * 400_000 + "irc.example.net",
        "o@" + "x." * 200_000 + "irc.example.net",
        "%40" * 130_000 + "x",
    ],
)
def test_long_address_runs_cost_time_linear_in_their_length(text: str) -> None:
    # #43 and #212: the address step reads each run once, whatever the "@" or the label.
    started = time.perf_counter()
    ab._errors("network.error", [text], ["irc.example.net"])
    assert time.perf_counter() - started < 1.0


_HEX64 = "19e67263f05fe4de8a8634fc9be63f02c63818c9a88aae99fccd92f71ce69f68"


@pytest.mark.parametrize(
    ("text", "secrets", "held", "gone"),
    [
        # #212 review: a removed value's edge still ends a short value or a held one beside it.
        ("auth adminpwirc.example.net refused", ["irc.example.net"], ["adminpw"], "adminpw"),
        ("join bobirc.example.net refused", ["irc.example.net", "bob"], [], "bob"),
        ("login bobhunter22 refused", ["hunter22", "bob"], [], "bob"),
        # A hex run or an IPv6 address beside a removed value is still masked.
        ("key hunter22" + "deadbeef0123" * 4 + " end", ["hunter22"], [], "deadbeef"),
        ("key " + "DEADBEEF0123" * 4 + "hunter22 end", ["hunter22"], [], "DEADBEEF"),
        ("via 2001:db8::7@x refused", ["7"], [], "2001:db8"),
        ("addr hunter22fe80::1 end", ["hunter22"], [], "fe80"),
        # A "%40" in a local part before a plain "@".
        ("mail x%40y@irc.example.net failed", ["irc.example.net"], [], "x%40y"),
        # The local part of an address that runs into another the redactor masked whole.
        ("SASL ops@irc.example.net-alice@example.org", ["irc.example.net"], [], "ops@"),
        ("xirc@007-user@example.com", ["007"], [], "xirc"),
        # A value after "=" that follows a masked address.
        ("a.b@lab.alice.example.com=ALICE-xirc", ["alice"], [], "xirc"),
        # A Bearer value after a removed value, which runs into an "@" but no address.
        ("auth s3cretpwBearer abc123def456ghi@; failed", ["s3cretpw"], [], "abc123def456ghi"),
        # An address whose last label is longer than its limit is masked to the end of its run.
        (f"to ops@s3cretpw.example.org-{_HEX64}V7EKgtdvuMD6 failed", ["s3cretpw"], [], "MD6"),
        # The local part of an address that starts right after a removed value.
        ("ops@xirc.example.net0b37ec5f-u_1@irc.example.net-[", ["irc.example.net"], [], "u_1"),
        ("ops%40xirc.example.net0b37ec5f-u_1%40irc.example.net-[", ["irc.example.net"], [], "u_1"),
        # A header right after a removed value is masked to the end of the line (round 4).
        ("dial failed aliceCookie: sid=abc; remember=Zx81kq7Lm now", ["alice"], [], "Zx81kq7Lm"),
        ("dial failed aliceX-Api-Key: k9X2mQ7v Zp4R8sT1 now", ["alice"], [], "Zp4R8sT1"),
        (
            "dial failed aliceAuthorization: Digest username=bob, response=6629fae49393a053 now",
            ["alice"],
            [],
            "6629fae49393a053",
        ),
        # A Bearer value that ends at a removed value does not take in the next "Bearer".
        ("failed Bearer bob/Bearer abc123tokenXYZ rejected", ["bob"], [], "abc123tokenXYZ"),
        # Nor an address after it, which is masked whole.
        (
            "Bearer ab12cd34s3cretpwx-user@example.com-DAn93ybbxpYDFVEEPFrR-via now",
            ["s3cretpw"],
            [],
            "DAn93ybbxpYDFVEEPFrR",
        ),
        # A short held value right after a removed value is still a whole word (#212 review,
        # round 5).
        (
            "auth bobpw77RNQV7&!f6130ef3ops@lab.example.com failed",
            ["bobpw77"],
            ["rnqV7&!"],
            "RNQV7",
        ),
        # A host name that a removed value ran into, or that ends at a held value's mark, is
        # still masked (#212 review, round 6).
        (
            "FGLR8ICHMAGCQQSXZD8KBOfgLR8iChMagcqqSXzd8KBozA1y1eyJ7wQFFPiyd2.jbSiEvPmxa.rahFwZxPvUG",
            ["fgLR8iChMagcqqSXzd8KBo", "kv"],
            ["ZxPvUG", "khmjQ"],
            "ZxPvUG",
        ),
        (
            "https://caaa.example.com/announce?u=https://abc.example/abc&h2wlu.bdubzB"
            "Xe2eNKLsDUqVz6M0FnJYHgpXe2eNKLsDUqVz6M0FnJYHgpwyslrtm.yttsr.kfja"
            "Xe2eNKLsDUqVz6M0FnJYHgppassword = ",
            ["Xe2eNKLsDUqVz6M0FnJYHgp", "wyslrtm.yttsr.kfj"],
            ["wlu.bdu"],
            "wlu.bdu",
        ),
        (
            "dial tcp A-eyJW99pnrg79V.VzVVa0pdzg.eRxrdVLBROLHF.ESEKXC3y2BBOB1c2y0ycAC end",
            ["vlbrolhf.esekx"],
            [],
            "VzVVa0pdzg",
        ),
        # The second redaction takes the passes for a mark even where the first masked every
        # mark with the run around it (#212 review, round 6).
        ("usenick.007= user", ["007"], [], "user"),
        ("%40 ops@i.i=u_1%40ia.b@xi", ["i"], [], "1%40ia"),
        # Also an address whose second label starts with "-".
        (
            "Bearer ab12cd34s3cretpwx-user@lab.-y.example-DAn93ybbxpYDFVEEPFrR-via now",
            ["s3cretpw"],
            [],
            "DAn93",
        ),
        # A token right after a removed value.
        ("auth aliceeyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.c2lnbmF0dXJl x", ["alice"], [], "c2lnbmF0"),
        # The rest of an address chain after a masked address.
        ("SASL ops@lab.example.org.s3cretpw%-alice@example.com failed", ["s3cretpw"], [], "alice"),
        # A short held value glued to a domain's last label after a token: the passes for the
        # mark read the run so that it would show, so the error is what 0.4.1 gave (#212).
        ("eyJ7UNjgUEu.TdXvS72E.netpw01x@e.msS8h#n", ["netpw01"], ["sS8h#n"], "sS8h"),
        ("eyJ7UNjgUEu.TdXvS72E.[REDACTED]x@e.msS8h#n", [], ["sS8h#n"], "sS8h"),
        (
            "b198.51.100.7c1zaz1bea933f6b9a006f019b994782d4c84fc0b7518b0fe4897bf64c33y@e.m6697",
            ["1bea933f"],
            ["6697"],
            "6697",
        ),
    ],
)
def test_a_removed_value_still_ends_the_values_beside_it(
    text: str, secrets: list[str], held: list[str], gone: str
) -> None:
    with holding(HeldSecrets(held)):
        [found] = ab._errors("network.error", [text], secrets)
    assert gone not in found
    assert "zqmcparr" not in found


def test_an_error_that_would_show_a_value_0_4_1_hid_is_what_0_4_1_gave() -> None:
    # #212 review: the passes for the mark mask more of nearly every error, but where they would
    # show a held or a network value that f2c9936 hid, the error is f2c9936's, by construction.
    text = "eyJ7UNjgUEu.TdXvS72E.netpw01x@e.msS8h#n"
    with holding(HeldSecrets(["sS8h#n"])):
        found = ab._errors("network.error", [text], ["netpw01"])
        before = _before(text, ["netpw01"])
    assert found == [before]
    # As message() gives, no error for empty text.
    assert _before("", []) is None
    assert found == [
        "<<untrusted:autobrr.network.error>>[REDACTED][REDACTED][REDACTED-EMAIL]#n<</>>"
    ]


@pytest.mark.parametrize(
    ("text", "secrets", "held", "gone"),
    [
        # #212 review, round 8: the mark carries a glued key past the limit on a key's name.
        (
            "irc_network_connection_failed_sasl_plain_for_user_bob_password: hunter2",
            ["bob"],
            [],
            "hunter2",
        ),
        # The token pass takes "Authorization" or "Cookie" in with the run before it.
        (
            "bbCEcV.jnQCEN%29ca08aeac149ef89277e29a3aaee102347b82e065znS0z3Authorization:znSZNS",
            ["znS", "EcV.jnQCEN%"],
            [],
            "znSZNS",
        ),
        (
            "4S8J4dea1d0d70ced8053158b2369013y3B22BbA4S8jzCookie:xaxyyyAxAy",
            ["fa0b676", "4S8j"],
            [],
            "xaxyyyAxAy",
        ),
        (
            "3K0-alfailed_-ccab3490bdcdd5788c66363d963a158f2a660486Authorization:"
            "-4ff827a7db28370a9191b6e1773cc84-RLOCCYRUJB",
            ["3K0"],
            ["RLocC9yWqyrUjb"],
            "4ff827a7db28370a9191b6e1773cc84",
        ),
        # The address pass takes a "Bearer" in with a domain.
        (
            "b@2THQ2.0.2.4Bearer 7f6f4c0b995e16fec026aedca1f2e39",
            ["kmH6986VLW", "2THQ"],
            [],
            "7f6f4c0b9",
        ),
        # The host pass takes ".Authorization" in with a host name.
        (
            "5c13137166833956ad517d6a6c35d038026c73c258b2e34ae"
            ".%xT352q6xd@cmR_.Authorization:Bearer",
            ["%xT352q6xd@cmR_"],
            ["sQLmaGV1vZzum"],
            ":Bearer",
        ),
    ],
)
def test_an_error_shows_no_run_that_0_4_1_masked(
    text: str, secrets: list[str], held: list[str], gone: str
) -> None:
    # Where reading the run around a removed value whole would show a run that f2c9936 masked,
    # the error is f2c9936's.
    with holding(HeldSecrets(held)):
        [found] = ab._errors("network.error", [text], secrets)
        before = _before(text, sorted(secrets, key=len, reverse=True))
    assert gone not in found
    assert found == before


_GLUED_KEY = "opsbot_irc_example_net_registered_with_sasl_mechanism_plain_password"
_LONG_RUN = "bob1" + "a" * 55


@pytest.mark.parametrize(
    ("text", "secrets", "held", "gone"),
    [
        # #212 review, round 9: the mark is longer than the marker f2c9936 wrote, so a glued key
        # passes the limit on a key's name and its value would show, at any length and with
        # spaces in it.
        (f"{_GLUED_KEY} = Zq7 rejected", ["opsbot"], [], "Zq7"),
        (f"{_GLUED_KEY} = 'a b c'", ["opsbot"], [], "a b c"),
        (f"{_GLUED_KEY} = x9 x8 x7", ["opsbot"], [], "x9"),
        (f"{_GLUED_KEY}: admin; administrator", ["opsbot"], [], "admin;"),
        (
            "irc.example.net_sasl_plain_mechanism_configured_for_account_bouncer_api_key = k9 x",
            ["irc.example.net"],
            [],
            "k9",
        ),
        (f"{_LONG_RUN}password: abc", ["bob1"], [], "abc"),
        (f"{_LONG_RUN}Cookie: abc", ["bob1"], [], "abc"),
        (f"{_LONG_RUN}password: admin (administrator)", ["bob1"], [], "admin "),
        # User information after a glued network value.
        (
            "PASS eyJnvuYWCHS3D.rYYywtqgnn.JQviFz406341f8082b3a27f8f68a389fe20470db4"
            "irc://XD:0@h.example.com[REDACTED-EMAIL]",
            ["406341f8082b3a27f8f68a389fe20470db4"],
            [],
            "XD",
        ),
        # And from the same lists, which the passes mask as f2c9936 did or more.
        (
            "login failed for xirc.example.net_0123456789abcdef0123456789abcdef0123456789"
            "_api_token: k9z",
            ["xirc.example.net"],
            [],
            "k9z",
        ),
        (f"{_LONG_RUN}password = abc", ["bob1"], [], "abc"),
        (f"hunter22{'a' * 51}password = abc", [], ["hunter22"], "abc"),
        ("dial failed: opsbot0irc://op:x!hunter2@irc.example.net:6697", ["opsbot0"], [], "hunter2"),
        ("dial failed: opsbot0socks5://u:k$9@198.51.100.7:1080", ["opsbot0"], [], "k$9"),
    ],
)
def test_an_error_shows_no_word_more_often_than_0_4_1(
    text: str, secrets: list[str], held: list[str], gone: str
) -> None:
    with holding(HeldSecrets(held)):
        [found] = ab._errors("network.error", [text], secrets)
        before = _before(text, sorted(secrets, key=len, reverse=True))
    assert gone not in found
    field = "network.error"
    assert not shows_more(ab._unfenced(found, field), ab._unfenced(before, field))


def test_a_marker_the_app_wrote_is_no_gap_between_words() -> None:
    # #296: a marker the error held itself was read as one of MCParr's own, so its letters could
    # show where 0.4.1 masked them; 0.4.1's error is given.
    text = "eyJabcdefghij.abcdefghij.x[REDACTED]yAuthorization: [REDACTED-PW]"
    [found] = ab._errors("network.error", [text], [])
    assert "REDACTED-PW" not in found
    assert found == _before(text, [])


@pytest.mark.parametrize(
    ("text", "secrets", "held", "gone"),
    [
        # #212 review, round 10: a scheme right after a removed value starts no URL for f2c9936's
        # pass, so its user information, punctuation only, would show; the word check reads such
        # punctuation as a word, not as an edge.
        ("dial 1netsecret99http://:$$!!*~@h.example.com failed", ["netsecret99"], [], "$$!!*~"),
        ("dial 1netsecret99http://$$:!!@h.example.com failed", ["netsecret99"], [], "$$:!!"),
        (
            "dial tcp 7netsecret99socks5://~~:!$Pw9@h.example.com:1080 failed",
            ["netsecret99"],
            [],
            "~~:!$",
        ),
        (
            "\t-a%408XEj!huc8j0Qj*E&qyhttp://$$-Jsd%3Ae@h.example.com:6697bearer\t3n9,"
            "F6RYXjPE2DhF6RYXjPE2Dh",
            ["F6RYXjPE2Dh", "n9Tcc@8uUi", "8XEj!huc8j0Qj*E&qy"],
            ["TATAHAM%gV3j"],
            "$$-Jsd",
        ),
    ],
)
def test_user_information_of_punctuation_after_a_removed_value_is_masked(
    text: str, secrets: list[str], held: list[str], gone: str
) -> None:
    with holding(HeldSecrets(held)):
        [found] = ab._errors("network.error", [text], secrets)
    assert gone not in found
    assert "://[REDACTED]@" in found


_HEX_AFTER_HELD = "hunter2pass0123456789abcdef0123456789abcdef\u00a9 "


@pytest.mark.parametrize(
    ("text", "gone"),
    [
        # #212 review, round 11: a value made only of punctuation makes no word, so only the
        # count of characters sees it shown where f2c9936 masked it.
        (f"{_HEX_AFTER_HELD}1netsecret99Cookie: ;;==;;", ";;==;;"),
        (f"{_HEX_AFTER_HELD}1netsecret99http://-:(=)@h.example.com/", "-:(=)@"),
        (f"{_HEX_AFTER_HELD}1netsecret99Bearer ////////==", "////////=="),
        ("dial 1netsecret99http://:=-=:-.-@h.example.com failed", ":=-=:"),
    ],
)
def test_a_credential_of_punctuation_only_that_0_4_1_masked_is_not_shown(
    text: str, gone: str
) -> None:
    with holding(HeldSecrets(["hunter2pass"])):
        [found] = ab._errors("network.error", [text], ["netsecret99"])
        before = _before(text, ["netsecret99"])
    assert gone not in found
    assert found == before


def test_an_empty_error_is_none_with_the_word_check() -> None:
    assert ab._error("network.error", "", ["alice"]) is None


def test_a_lone_surrogate_in_a_network_value_raises_nothing() -> None:
    # #212 review, round 9: the value check builds a value's forms; one with a lone surrogate,
    # which no encoding writes, is read as the fence cleans it.
    for secrets in (["\ud800abc"], ["ab\udcffcd"], ["n1ck", "\udfff"]):
        for text in ("dial \ud800abc failed", "x ab\udcffcd y", "plain text"):
            [found] = ab._errors("network.error", [text], secrets)
            assert "\ud800" not in found
            assert "\udcff" not in found


def test_a_network_value_that_0_4_1_hid_is_not_shown() -> None:
    # #212 review, round 8: two network values glued in a percent-encoded run.
    text = "[REDACTED]=%2BmoNisFokwHgCcyc%AFN32%2BrUrKxm"
    found = ab._errors("network.error", [text], ["oNisFokwHgC", "FN32+rUrKxm"])
    assert found == ["<<untrusted:autobrr.network.error>>[REDACTED]=[REDACTED]<</>>"]


@pytest.mark.parametrize(
    ("secrets", "held"), [(["Fy1c7H3SK", "PV", "Grg"], []), (["Fy1c7H3SK"], ["PV"])]
)
def test_a_short_value_shown_once_decoded_is_not_shown(secrets: list[str], held: list[str]) -> None:
    # #212 review, round 8: "%50V" reads "PV", a network or a held value, as a word once the run
    # before it is masked; f2c9936 left it glued to that run. No run shows that f2c9936 did not,
    # so only the value check, on the text as written and percent-decoded, finds it.
    text = "574b5d689c0f8975fb1e74bf562294bbd74d4PV[REDACTED]CbpV%50V+z_c%40lab."
    with holding(HeldSecrets(held)):
        found = ab._errors("network.error", [text], secrets)
    assert found == [
        "<<untrusted:autobrr.network.error>>[REDACTED][REDACTED]CbpV%50V+z_c%40lab.<</>>"
    ]


def test_a_value_shorter_than_4_characters_is_shown_only_as_a_word() -> None:
    bob, bobo = ab._with_forms(["bob"]), ab._with_forms(["bobo"])
    assert ab._shown("<<untrusted:autobrr.network.error>>xbobx end<</>>", bob) == set()
    assert ab._shown("<<untrusted:autobrr.network.error>>x bob end<</>>", bob) == {"bob"}
    assert ab._shown("<<untrusted:autobrr.network.error>>xbobox<</>>", bobo) == {"bobo"}


def test_a_percent_encoded_value_is_shown_as_decoded() -> None:
    pv = ab._with_forms(["PV"])
    assert ab._shown("<<untrusted:autobrr.network.error>>x %50V y<</>>", pv) == {"PV"}


def test_a_percent_encoded_at_in_a_proxy_url_is_not_written_as_an_at() -> None:
    # #212 review, round 8: the local part's "%40" is masked with it, not written as "@", so the
    # URL's user information still ends at the "@" after it and is masked as f2c9936 masked it.
    text = "dWznvr.198.51.100.71b12C0xcsocks5://+%40b.jfss9uF9BHoBr3kwExj7.WPwhU2F9jbnuWJHX@"
    expected = (
        "<<untrusted:autobrr.network.error>>dWznvr.[REDACTED-IP]b12C0xcsocks5://[REDACTED]@<</>>"
    )
    assert ab._errors("network.error", [text], []) == [expected]
    assert ab._error_read_whole("network.error", text, [])[0] == expected


def test_an_error_the_mark_passes_mask_more_of_is_not_what_0_4_1_gave() -> None:
    # The check above gives f2c9936's error only where that hides a value this one shows.
    text = "dial A-eyJW99pnrg79V.VzVVa0pdzg.eRxrdVLBROLHF.ESEKXC3y2BBOB1c2y0ycAC end"
    [found] = ab._errors("network.error", [text], ["vlbrolhf.esekx"])
    before = _before(text, ["vlbrolhf.esekx"])
    fenced = "<<untrusted:autobrr.network.error>>dial [REDACTED-HOST][REDACTED]{} end<</>>"
    assert before == fenced.format("C3y2BBOB1c2y0ycAC")
    assert found == fenced.format("")


def test_the_local_part_step_masks_a_run_before_an_address_with_no_held_value() -> None:
    # #212: the local part before an "@" and a marker is masked from the last "@" before it too,
    # in any error, so a little more is masked than in 0.4.1 (which showed "u_1@" here).
    found = ab._errors("network.error", ["SASL u_1@ops@example.com failed"], ["zzz9"])
    assert found == [
        "<<untrusted:autobrr.network.error>>SASL [REDACTED]@[REDACTED-EMAIL] failed<</>>"
    ]


def test_a_value_that_is_part_of_the_mark_leaves_no_mark_letters() -> None:
    # #212 review: a network value matching letters of the held values' mark is removed before
    # any mark is written, so it cannot cut one.
    [found] = ab._errors("network.error", ["server irc.example.net"], ["irc.example.net", "held"])
    assert "zqmc" not in found
    assert "server [REDACTED]" in found


@pytest.mark.parametrize(
    ("name", "responses"),
    [("autobrr_irc", {"/api/irc": NETWORKS}), ("autobrr_releases", {"/api/release": RELEASES})],
)
async def test_errors_are_read_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, name: str, responses: dict[str, Any]
) -> None:
    # Each error is read twice against 0.4.1's held forms: a long one must not hold up the loop.
    seen: list[int] = []
    real = ab._error

    def error(field: str, value: str, secrets: list[str]) -> str | None:
        seen.append(threading.get_ident())
        return real(field, value, secrets)

    monkeypatch.setattr(ab, "_error", error)
    await call(AUTOBRR, name, responses)
    assert seen
    assert threading.get_ident() not in seen


# #311: network values that overlap in an error text, or one found in the marker another leaves,
# each with any held value glued to them. The first and the fourth are the two repros in #311,
# where 0.4.1 showed the password under some seeds and not others; the last three are the #317
# review's: a value found inside the marker (with "abcde" too, where main showed it at every seed)
# and values that read a held value MCParr holds more forms of than 0.4.1 did.
_OVERLAPPING_IN_ANY_SEED = (
    "import json; from mcparr.kinds import autobrr as ab;"
    "from mcparr.safety.redact import HeldSecrets, holding\n"
    "cases = [(['dm4b'], 'dial user:hunter2x@ppqvsdm4b@[2001:db8::1]; retry in 5s', "
    "['qvsd', 'ppqv']), (['jstrm'], 'user:hunter2x@ppqhdjstrm@irc.example.net; retry in 5s', "
    "['qhdj', 'ppqh']), (['p2mkmg8'], 'user:hunter2x@ppqfvp2mkmg8@example.org', "
    "['qfvp', 'ppqf']), ([], 'dial user:hunter2x@kcevzpqws@[2001:db8::1]', "
    "['kcevzpqw', 'cevzpqws']), ([], 'auth failed for abcd as dact', ['abcd', 'dact']), "
    "([], 'user:hunter2x@abcd.example.org', ['abcd', 'dact']), "
    "([], 'user:hunter2x@abcde.example.org', ['abcde', 'dact']), "
    "(['k3&2kk'], r'user:hunter2x@k3&2kk:k3\\u00262kkc2bd2adkbbbc.d22@example.org via x', "
    "['ba2', r'3\\u00262kkc2bd2adkbbbc.d22', r'k3&2kk:k3\\u00262kk']), "
    "([], 'pwteyysQ2b@cbdd', ['cbdd', 'cakb', '2b@c']), "
    "([], 'pwumhhrQbb2.kcbbd23a2kdk22c', ['bb2.kcb', 'bbd23a2', '2kdk22c']), "
    "([], 'wss://2001:db8:927d:a572:6661:908d::1.example.net:443/ closed', "
    "['a572:6661', '6661:908d']), "
    "([], 'https://alice:hunter2x@abcd.example.net/x', ['abcd', 'dact'])]\n"
    "found = []\n"
    "for held, text, secrets in cases:\n"
    "    with holding(HeldSecrets(held)):\n"
    "        found.append(ab._errors('network.error', [text], secrets))\n"
    "print(json.dumps(found))"
)


def test_overlapping_values_of_the_same_length_are_masked_alike_under_any_hash_seed() -> None:
    # #311: the values were tried in the order of a set, so which part of one showed (and with it
    # the password before the "@") changed with PYTHONHASHSEED from one process to the next. They
    # are now found at once, with no marker written until the end, so none is found in one.
    expected = [
        [
            "<<untrusted:autobrr.network.error>>dial user:[REDACTED]@[REDACTED]@[[REDACTED-IP]];"
            " retry in 5s<</>>"
        ],
        ["<<untrusted:autobrr.network.error>>user:[REDACTED]@[REDACTED-EMAIL]; retry in 5s<</>>"],
        ["<<untrusted:autobrr.network.error>>user:[REDACTED]@[REDACTED-EMAIL]<</>>"],
        ["<<untrusted:autobrr.network.error>>dial user:[REDACTED]@[REDACTED]@[[REDACTED-IP]]<</>>"],
        ["<<untrusted:autobrr.network.error>>auth failed for [REDACTED] as [REDACTED]<</>>"],
        ["<<untrusted:autobrr.network.error>>user:[REDACTED-EMAIL]<</>>"],
        ["<<untrusted:autobrr.network.error>>user:[REDACTED-EMAIL]<</>>"],
        # With only the forms of the held value 0.4.1 held, the values overlap, and taken out
        # one after another in some order these steps hid more than found at once: that bound
        # masks the whole error.
        ["<<untrusted:autobrr.network.error>>[REDACTED]<</>>"],
        # The run shows what some order of the values hid: the password, or the "::" an
        # address's marker took. So the whole error is masked.
        ["<<untrusted:autobrr.network.error>>[REDACTED]<</>>"],
        ["<<untrusted:autobrr.network.error>>[REDACTED]<</>>"],
        ["<<untrusted:autobrr.network.error>>[REDACTED]<</>>"],
        # Taken in a fixed order, the values give the same steps after them in any seed.
        ["<<untrusted:autobrr.network.error>>https://[REDACTED]@[REDACTED-HOST]/x<</>>"],
    ]
    for seed in ("0", "1", "2", "3", "4", "5", "6", "7"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        done = subprocess.run(
            [sys.executable, "-c", _OVERLAPPING_IN_ANY_SEED],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
        assert "hunter2x" not in done.stdout, f"PYTHONHASHSEED={seed}"
        assert json.loads(done.stdout) == expected, f"PYTHONHASHSEED={seed}"


@pytest.mark.parametrize(
    ("secrets", "run"),
    [
        (["wxyz", "yzab"], "wxyzab"),
        (["yzab", "wxyz"], "wxyzab"),
        (["yzab", "abcd"], "yzabcd"),
        (["abcd", "cdef", "efgh"], "abcdefgh"),
        (["kqmv", "mvtr"], "KQMVTR"),
        (["kqmvt", "qmvtr"], "kqmvtr"),
        (["kqmvt", "vtrsx"], "kqmvtrsx"),
        (["abab"], "ababab"),
        (["abcd", "bcde", "cdef", "defg", "efgh"], "abcdefgh"),
        (["abab", "baba"], "ab" * 60),
    ],
)
def test_overlapping_network_values_are_masked_as_one_run(secrets: list[str], run: str) -> None:
    # #311: in whichever fixed order the values are tried, one masked first left the part of the
    # other outside it showing (or a value overlapping itself, its own last part). Found at once,
    # however many there are, they are one run.
    found = ab._errors("network.error", [f"auth failed for {run} now"], secrets)
    assert found == ["<<untrusted:autobrr.network.error>>auth failed for [REDACTED] now<</>>"]


def test_a_held_value_overlapping_network_values_that_overlap_is_masked_with_them() -> None:
    # #311: a held value shorter than 8 characters is found only as a word, which it is not when
    # glued to network values; overlapping a run of them that overlap, it is masked with the run.
    with holding(HeldSecrets(["trzz9"])):
        found = ab._errors("network.error", ["auth failed for kqmvtrzz9 now"], ["kqmv", "mvtr"])
    assert found == ["<<untrusted:autobrr.network.error>>auth failed for [REDACTED] now<</>>"]


def test_a_password_before_overlapping_values_is_masked_in_any_order() -> None:
    # #311: masked as one run, the overlapping values leave the address's local part for its step.
    # The steps before gave either "hunter2x@k[REDACTED]" or "[REDACTED]@[REDACTED]s", by order;
    # this error shows nothing either hides.
    text = "dial user:hunter2x@kcevzpqws@[2001:db8::1]; retry in 5s"
    found = ab._errors("network.error", [text], ["kcevzpqw", "cevzpqws"])
    assert found == [
        "<<untrusted:autobrr.network.error>>dial user:[REDACTED]@[REDACTED]@[[REDACTED-IP]];"
        " retry in 5s<</>>"
    ]


@pytest.mark.parametrize(
    ("text", "secrets", "expected"),
    [
        # A short value starting inside the run: as a word only once the run is a marker.
        (
            "sasl: account b33kk2k password x",
            ["33kk2", "b33kk", "2k"],
            "sasl: account [REDACTED] password x",
        ),
        ("X2CZZ33X", ["2czz33", "x2czz3", "3x"], "[REDACTED]"),
        # The word before the run is none of the values, and f2c9936 showed it in every order;
        # but in one these steps, taking the values out one after another, masked it with the
        # run, which the mark let the redactor read whole.
        ("pwnyhqmQ2a22daaa2b", ["a22d", "2a22daa", "aaa2b"], "[REDACTED]"),
        # A port after the run is a word of its own, and shown as in any order before.
        (
            "failed to connect to abcdefgh:6697: i/o timeout",
            ["abcdef", "cdefgh"],
            "failed to connect to [REDACTED]:6697: i/o timeout",
        ),
        # A short value glued to one masked is masked with it, as a marker there would make it a
        # word; so is the address's local part before the run.
        (
            "dial user:x@32mas@[2001:db8::1]; retry in 5s",
            ["2mas", "32m"],
            "dial user:[REDACTED]@[REDACTED]@[[REDACTED-IP]]; retry in 5s",
        ),
        # The run shows the "::" that one order masked as an address: so it is masked whole.
        (
            "proxyconnect tcp: dial tcp http://alice:pw70w3h8Q@2001:db8:665c:7a18:f889:9808::1"
            ".example.net:3128: refused",
            ["7a18:f889", "f889:9808"],
            "[REDACTED]",
        ),
        # A short value starting with no edge before it is not one, so it is not masked; but in
        # one order these steps masked the word before the run with it, as above.
        ("pwxpjwsQ2c33cbc2k", ["2c3", "3cbc2k", "33cbc2"], "[REDACTED]"),
    ],
)
def test_an_overlapping_run_shows_nothing_the_steps_before_hid_in_any_order(
    text: str, secrets: list[str], expected: str
) -> None:
    # #317 review: the run masks every value that touches it, so the error shows no part of one
    # that taking them out one after another masked, in any order.
    found = ab._errors("network.error", [text], secrets)
    assert found == [f"<<untrusted:autobrr.network.error>>{expected}<</>>"]


@pytest.mark.parametrize(
    ("text", "secrets"),
    [
        # Every order before masked the run after "Bearer" with the word after it.
        (
            "Bearer k3a3ckx3d2xb2k c222d3b3yb2pwzqyqxzQ",
            ["a3ck", "k3a3", "ckx3", "2xb2", "3ckx", "222d3", "2d3b3", "d3b3y"],
        ),
        # Every order before masked the password before the "@" as an address's.
        (
            "pwqyyxyQ@kkbb@3dca233.example.org@kkbb@3dca233.example.org",
            ["3dca233", "ple.org", "3.examp", "MPLE.OR"],
        ),
        # One of the two orders before masked each address whole, as a host name.
        ("192.0.2.194 192.0.2.194", [".0.2.19", "0.2.194"]),
    ],
)
def test_an_overlapping_run_shows_nothing_these_steps_hid_in_any_order(
    text: str, secrets: list[str]
) -> None:
    # #317 review: taken out one after another, the values left text that the steps after them
    # read whole (a run with a mark, an address beside a marker) and masked. Found at once, the
    # error shows a part of what an order hid, so the whole error is masked.
    assert ab._errors("network.error", [text], secrets) == [_WHOLE]


def test_an_overlapping_error_that_shows_what_f2c9936_hid_is_masked_whole() -> None:
    # #311: masked as one run, the address's last group no longer reads as an address, and so
    # shows the "::1" f2c9936's error masked as one; that error shows a part of a value another
    # order hid, so the whole error is masked.
    text = (
        "GET https://irc.example.net/2001:DB8:65BA:B7EB:84D8:32A0::1?pass=2001:DB8:65BA:B7EB:"
        "84D8:32A0::1 failed"
    )
    found = ab._errors("network.error", [text], ["b7eb:84d8", "84d8:32a0"])
    assert found == ["<<untrusted:autobrr.network.error>>[REDACTED]<</>>"]


def test_a_long_overlapping_error_cut_inside_a_marker_is_not_masked_whole() -> None:
    # #311: masked as one run, each value is a marker shorter than the steps before left, so more
    # fit before the length limit, which cuts one where f2c9936's error cut text: the marker's
    # letters are no more shown, and are left out.
    text = "Bearer " + " ".join(["kbakbb"] * 120)
    [found] = ab._errors("network.error", [text], ["kbak", "akbb"])
    assert found.startswith("<<untrusted:autobrr.network.error>>Bearer [REDACTED] [REDACTED] ")
    assert found.endswith("[REDACTED] …[truncated]<</>>")
    assert "kb" not in found


def test_an_overlapping_error_that_shows_text_past_f2c9936s_cut_is_masked_whole() -> None:
    # #311: f2c9936's error is cut inside a marker, whose letters it does not show either, so
    # the "RE" this error shows past that cut is more than that error shows.
    text = "x" * 26 + " " + " ".join(["kbakbb RE"] * 30)
    found = ab._errors("network.error", [text], ["kbak", "akbb"])
    assert found == ["<<untrusted:autobrr.network.error>>[REDACTED]<</>>"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # A marker the limit cut is left out, as the other error may cut it elsewhere.
        ("auth [RED…[truncated]<</>>", "auth …[truncated]<</>>"),
        ("auth [REDACTED-E…[truncated]<</>>", "auth …[truncated]<</>>"),
        # Not the text's own bracket, which both show alike.
        ("dial tcp [2001:db…[truncated]<</>>", "dial tcp [2001:db…[truncated]<</>>"),
        ("auth [REDACTED] now<</>>", "auth [REDACTED] now<</>>"),
    ],
)
def test_only_a_marker_the_length_limit_cut_is_left_out(error: str, expected: str) -> None:
    assert ab._uncut(error) == expected
    assert ab._uncut(None) is None


def test_a_value_found_only_across_a_marker_is_bounded_in_every_order() -> None:
    # #311: "D]ab" is not in the text, but taken out after "wxyz" it is found across that
    # value's marker; one that is in no form of the text masks nothing in any order, so it is
    # left out.
    assert ab._may_be_found(["wxyz", "D]ab"], "auth wxyzab now") == ["wxyz", "D]ab"]
    assert ab._may_be_found(["wxyz", "qqqq"], "auth wxyzab now") == ["wxyz"]


def test_an_error_with_a_held_value_in_a_network_value_looser_than_before_is_masked_whole() -> None:
    # #134: masked with the held value, the network value still shows more than f2c9936's error
    # did, so neither is given.
    text = "c2>bb:c2\\u003ebbkaa2b3kdcdb33d2bd/ab2pwpzxjrQ"
    secrets = ["32d", "c2>bb:c2\\u003ebb", "3ebbkaa2b3kdcdb33d2bd/ab2"]
    with holding(HeldSecrets(["c2>bb"])):
        found = ab._errors("network.error", [text], secrets)
    assert found == ["<<untrusted:autobrr.network.error>>[REDACTED]<</>>"]


def test_a_user_name_in_an_overlapping_error_given_is_noted() -> None:
    # #300: a watched user name the error masks is noted.
    held = HeldSecrets(["fakeuser9"], watch=["fakeuser9"])
    with holding(held):
        found = ab._errors(
            "network.error", ["auth failed for kqmvtr as fakeuser9"], ["kqmv", "mvtr"]
        )
    assert found == [
        "<<untrusted:autobrr.network.error>>auth failed for [REDACTED] as [REDACTED]<</>>"
    ]
    assert held.seen == {"fakeuser9"}


def test_values_that_overlap_only_ignoring_case_are_masked_as_one_run() -> None:
    # #311: the Kelvin sign and "k" are the same letter ignoring case, though their upper cases
    # differ, so the two values overlap.
    found = ab._errors("network.error", ["auth failed for xyzkuvw now"], ["xyz\u212a", "kuvw"])
    assert found == ["<<untrusted:autobrr.network.error>>auth failed for [REDACTED] now<</>>"]


@pytest.mark.parametrize(
    ("text", "secrets", "expected"),
    [
        # Values that touch, end to start, do not overlap; each is masked as before.
        (
            "sasl: PLAIN auth failed: account accdbuyk password x",
            ["buyk", "accd"],
            "sasl: PLAIN auth failed: account [REDACTED][REDACTED] password x",
        ),
        # A piece of a value with a bracket, masked already, is found in no order either.
        (
            "sasl: PLAIN auth failed: account abcdefgh password x",
            ["abcd", "efgh", "cdef[RE"],
            "sasl: PLAIN auth failed: account [REDACTED][REDACTED] password x",
        ),
        # A short value in them, masked already, is found in no order: they are two markers.
        (
            "sasl: PLAIN auth failed: account accdbuyk password x",
            ["dbu", "buyk", "accd"],
            "sasl: PLAIN auth failed: account [REDACTED][REDACTED] password x",
        ),
    ],
)
def test_values_found_side_by_side_are_masked_as_before(
    text: str, secrets: list[str], expected: str
) -> None:
    # #311: only values that overlap are masked as one run, so values side by side are two.
    found = ab._errors("network.error", [text], secrets)
    assert found == [f"<<untrusted:autobrr.network.error>>{expected}<</>>"]


def test_values_that_overlap_in_a_held_value_found_in_more_forms_are_masked() -> None:
    # #311: the values held 0.4.1 found fewer forms of (#134) left these two overlapping in the
    # error those forms give, which bounds this one; both are found at once there too.
    with holding(HeldSecrets(["pw&q9zz9w"])):
        found = ab._errors("network.error", ["auth failed: pw%26q9zz9w"], ["q9zz", "9zz9"])
    assert found == ["<<untrusted:autobrr.network.error>>auth failed: [REDACTED]<</>>"]


@pytest.mark.parametrize("forms", [["wxyz", "ab", "12"], ["12", "ab", "wxyz"]])
def test_a_short_value_is_masked_once_the_place_beside_it_is(forms: list[str]) -> None:
    # #311: "ab" is a word only once "wxyz" is masked, and "12" only once "ab" is: taken out one
    # after another, "12" showed where it came before "ab". Grown to a fixed point, both are
    # masked in any order; each is a value of its own, so three markers.
    assert ab._masked_at_once("wxyzab12-x", forms) == "[REDACTED][REDACTED][REDACTED]-x"
    assert ab._masked_at_once("qwxyzab12-x", forms) == "q[REDACTED][REDACTED][REDACTED]-x"
    # With nothing masked beside them, neither is a word.
    assert ab._masked_at_once("qab12-x", forms) == "qab12-x"


@pytest.mark.parametrize(
    ("text", "secrets", "expected"),
    [
        # A value of digits is a word once the place after it is masked.
        ("auth 12abcd now", ["12", "abcd"], "auth [REDACTED][REDACTED] now"),
        # A nick is, with its digits after it, once the place after those is.
        ("auth ab12wxyz now", ["ab", "wxyz"], "auth [REDACTED]12[REDACTED] now"),
        ("auth ab12wxyzq now", ["ab", "wxyzq"], "auth [REDACTED]12[REDACTED] now"),
        ("auth ab12qwxyz now", ["ab", "wxyz"], "auth ab12q[REDACTED] now"),
    ],
)
def test_a_short_value_waits_for_the_place_after_it(
    text: str, secrets: list[str], expected: str
) -> None:
    # #311: as for the place before, in any order.
    assert ab._masked_at_once(text, secrets) == expected
    assert ab._masked_at_once(text, secrets[::-1]) == expected


def test_a_value_written_across_a_marker_masks_what_is_beside_it() -> None:
    # #311: taken out after "wxyz", "D]ab" was found across the end of its marker and masked the
    # "ab" after it. No marker is written until the end, so what of it is after the "]" is masked
    # where it starts right after a masked place.
    assert ab._masked_at_once("auth wxyzab now", ["wxyz", "D]ab"]) == (
        "auth [REDACTED][REDACTED] now"
    )
    assert ab._masked_at_once("auth qqqqab now", ["wxyz", "D]ab"]) == "auth qqqqab now"
    # And so is what is before a "[" it ends with.
    assert ab._masked_at_once("auth wxabqqqqq now", ["wxab[", "qqqqq"]) == (
        "auth [REDACTED][REDACTED] now"
    )


@pytest.mark.parametrize(
    ("text", "secrets", "expected"),
    [
        ("auth abcdefgh now", ["abcdefgh", "cdef"], "auth [REDACTED] now"),
        ("auth wxyzab now", ["wxyz", "ab"], "auth [REDACTED][REDACTED] now"),
        ("auth wxyzabc now", ["wxyz", "abc"], "auth [REDACTED][REDACTED] now"),
        ("auth 12abcd now", ["12", "abcd"], "auth [REDACTED][REDACTED] now"),
        ("auth 123abcd now", ["123", "abcd"], "auth [REDACTED][REDACTED] now"),
        ("auth 12345_6 now", ["123", "45_6"], "auth [REDACTED][REDACTED] now"),
        ("auth 1234_x now", ["12", "34_x"], "auth [REDACTED][REDACTED] now"),
        ("auth ab12wxyz now", ["ab", "wxyz"], "auth [REDACTED]12[REDACTED] now"),
        ("auth abc12wxyz now", ["abc", "wxyz"], "auth [REDACTED]12[REDACTED] now"),
        ("auth abcdefgh now", ["abcdef", "cdefgh"], "auth [REDACTED] now"),
        (
            "auth b__a._b_-a now",
            ["-a", "b_", "a._"],
            "auth [REDACTED]_[REDACTED][REDACTED][REDACTED] now",
        ),
        (
            "auth 7[REDACTED]b_b-_a",
            ["b_b", ".11@.@", "-_a", ".@:"],
            "auth 7[REDACTED][REDACTED][REDACTED]",
        ),
    ],
)
def test_values_that_touch_are_masked_alike_in_any_order_they_come_in(
    text: str, secrets: list[str], expected: str
) -> None:
    # #311: one inside another, one a word only once the other is masked (3 characters long
    # too), or the two overlapping: where values may touch, they are not taken out one after
    # another, which the order changes.
    found = {
        ab._scrub(text, list(order))[0].replace(HELD_MARK, REDACTED)
        for order in itertools.permutations(secrets)
    }
    assert found == {expected}


@pytest.mark.parametrize(
    ("text", "secrets", "held", "expected"),
    [
        # A held value a value cuts: 0.4.1 showed "w12".
        ("auth xxabcpw12 now", ["xxabcp"], ["pw12"], "auth [REDACTED] now"),
        # A held value written across the marker: 0.4.1 wrote "[REDACTE[REDACTED]".
        ("auth wxyzabcdefg now", ["wxyz"], ["D]abcdefg"], "auth [REDACTED][REDACTED] now"),
    ],
)
def test_a_held_value_a_value_cuts_is_masked_with_it(
    text: str, secrets: list[str], held: list[str], expected: str
) -> None:
    with holding(HeldSecrets(held)):
        found = ab._errors("network.error", [text], secrets)
    assert found == [f"<<untrusted:autobrr.network.error>>{expected}<</>>"]


@pytest.mark.parametrize(
    ("text", "secrets", "held"),
    [
        # A held value of 8 characters or more is found anywhere, not only as a word.
        ("auth xxab\ncd efghz now", ["xxab"], ["ab cd efgh"]),
        # So is a form of a shorter one that long ("a b\u0026cd" for "a b&cd").
        ("auth qxxa\nb\\u0026cdz now", ["qxxa"], ["a b&cd"]),
    ],
)
def test_a_held_value_a_line_break_split_is_masked_with_the_run_that_cuts_it(
    text: str, secrets: list[str], held: list[str]
) -> None:
    # #311: the held values are masked before line breaks become spaces, so one with a space
    # written across a line break is whole only in the text the network values are found in.
    # Found anywhere, it is masked with the value that cuts it; 0.4.1 showed the rest of it.
    with holding(HeldSecrets(held)):
        found = ab._errors("network.error", [text], secrets)
    assert found == ["<<untrusted:autobrr.network.error>>auth [REDACTED]z now<</>>"]


def test_a_value_in_a_held_values_mark_is_masked_with_the_mark() -> None:
    # #311: taken out after a held value was marked, "dact" was found in the mark and the marker
    # written inside it; masked with the mark, it is one marker.
    assert ab._masked_at_once(f"auth {REDACTED} now", ["dact"]) == f"auth {REDACTED} now"
    assert ab._masked_at_once(f"auth {REDACTED}xy now", ["D]xy"]) == f"auth {REDACTED} now"


def test_a_held_value_or_token_the_run_cuts_is_masked_with_it() -> None:
    # #311: the steps after the values find a held value, or a token after a marker, only whole;
    # where the run cuts one, its part outside is masked with it, as one order before masked it.
    held = HeldSecrets(["pw12"], watch=["pw12"])
    with holding(held):
        found = ab._errors("network.error", ["auth xxabcpw12 now"], ["xxabc", "bcpw"])
    assert found == ["<<untrusted:autobrr.network.error>>auth [REDACTED] now<</>>"]
    assert held.seen == {"pw12"}
    # Not where it is no word: the steps after would not find it either.
    with holding(HeldSecrets(["pw12"])):
        found = ab._errors("network.error", ["auth xxabcpw12z now"], ["xxabc", "bcpw"])
    assert found == ["<<untrusted:autobrr.network.error>>auth [REDACTED]12z now<</>>"]
    token = "eyJhbGciOiJIUzI1.eyJzdWIiOiIx.c2lnbmF0dXJl"
    found = ab._errors("network.error", [f"auth wxyz{token} now"], ["wxyz", "zeyJ"])
    assert found == ["<<untrusted:autobrr.network.error>>auth [REDACTED] now<</>>"]
    # A token after a held value's mark, too.
    with holding(HeldSecrets(["hunter2xyz"])):
        found = ab._errors("network.error", [f"auth hunter2xyz{token} now"], ["c2lnbmF0"])
    assert found == ["<<untrusted:autobrr.network.error>>auth [REDACTED][REDACTED] now<</>>"]


def test_a_short_value_right_after_a_masked_one_is_still_found() -> None:
    # #311: the values are still removed one after another once the overlapping runs are masked,
    # so a short one found only beside the marker is not shown, and the error is not one that falls
    # back to what 0.4.1 gave for showing it.
    text = "auth failed for netpw0101bob2 now"
    found, _ = ab._error_read_whole("network.error", text, ["netpw0101", "bob"])
    assert (
        found == "<<untrusted:autobrr.network.error>>auth failed for [REDACTED][REDACTED]2 now<</>>"
    )
