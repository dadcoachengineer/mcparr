"""An answer that is not the app's is never ``ok`` (#506), for the probe of every kind."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind
from mcparr.outbound.client import ServiceClient
from mcparr.tools.stack import NOT_THE_APPS, ProbeResult, run_probe

pytestmark = pytest.mark.anyio

# What another service at the address, or a proxy's page, might answer with status 200.
WRONG: dict[str, tuple[str, bytes]] = {
    "a list": ("application/json", b'[1, "two", null, {}]'),
    "an empty object": ("application/json", b"{}"),
    "a string": ("application/json", b'"text"'),
    "null": ("application/json", b"null"),
    "a html page": ("text/html", b"<html><body>Sign in</body></html>"),
    "a bare OK": ("text/plain", b"OK"),
    "an empty body": ("text/plain", b""),
    "an object with other keys": ("application/json", b'{"records": 3, "items": []}'),
}
PROBED = sorted(name for name, kind in KINDS.items() if kind.probe is not None)


def client_for(
    kind: ServiceKind, handler: Callable[[httpx.Request], httpx.Response]
) -> ServiceClient:
    parts = kind.schema.alternative_parts
    names = min(parts, key=len) if parts else kind.schema.credential_parts
    credentials = {name: "fake-value-0000" for name in names}
    return ServiceClient(
        "main",
        "http://192.0.2.10:8080",
        kind.narrowed(set(kind.probe_requests) | set(kind.warning_requests)),
        headers=kind.headers(credentials) if credentials else {},
        transport=httpx.MockTransport(handler),
    )


async def probed(name: str, content_type: str, body: bytes) -> ProbeResult:
    kind = KINDS[name]

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    return await run_probe(kind, client_for(kind, handler), "main", warnings=True)


def test_the_registry_has_probed_kinds() -> None:
    assert len(PROBED) > 20
    assert {"sonarr", "qbittorrent", "maintainerr", "docker"} <= set(PROBED)


@pytest.mark.parametrize("name", PROBED)
@pytest.mark.parametrize("wrong", sorted(WRONG))
async def test_no_probe_says_ok_for_an_answer_that_is_not_the_apps(name: str, wrong: str) -> None:
    content_type, body = WRONG[wrong]
    result = await probed(name, content_type, body)
    assert result.state != "ok", f"{name} says ok for {wrong}"
    assert result.version is None


@pytest.mark.parametrize("name", PROBED)
async def test_a_wrong_answer_is_said_in_the_words_the_tools_use(name: str) -> None:
    result = await probed(name, "application/json", b'[1, "two", null, {}]')
    # Some kinds sign in first or ask a second request: whatever it is, it is an error with a
    # word of its own, and when it is the shape it is the tools' words.
    assert result.state in {"error", "unreachable"}
    assert result.reason is not None
    if result.reason == "unexpected answer":
        assert result.detail == NOT_THE_APPS
        assert "login page" in result.detail


@pytest.mark.parametrize("name", ["sonarr", "radarr", "prowlarr", "lidarr"])
async def test_a_health_entry_that_is_not_the_apps_is_no_warning(name: str) -> None:
    kind = KINDS[name]
    assert kind.warnings is not None

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                1,
                "two",
                None,
                {"records": 3},
                {"type": "warning"},
                {"message": "x"},
                {"type": 3, "message": "x"},
            ],
        )

    found = await kind.warnings(client_for(kind, handler))
    assert found == []


async def test_a_real_health_entry_still_counts() -> None:
    kind = KINDS["sonarr"]
    assert kind.warnings is not None
    entries = [
        {"source": "IndexerCheck", "type": "warning", "message": "No indexers"},
        {"source": "DiskCheck", "type": "error", "message": "Disk full"},
        {"source": "Fine", "type": "ok", "message": "All fine"},
    ]

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=entries)

    found = await kind.warnings(client_for(kind, handler))
    assert [(w.level, w.source) for w in found] == [
        ("warning", "IndexerCheck"),
        ("error", "DiskCheck"),
    ]


async def test_a_bazarr_issue_that_is_not_the_apps_is_no_warning() -> None:
    kind = KINDS["bazarr"]
    assert kind.warnings is not None

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"data": [1, {}, {"object": "x"}, {"object": "/tv", "issue": "unreachable"}]}
        )

    found = await kind.warnings(client_for(kind, handler))
    assert [(w.source, w.text) for w in found] == [("/tv", "unreachable")]


# --- the other side: a real app is never called broken for how it writes its version or answers


@pytest.mark.parametrize("name", ["qbittorrent", "maintainerr"])
@pytest.mark.parametrize(
    "version", ["5.3.0.1", "v4.6.7", "4.6.7rc1", "v5.4.0alpha1", "0.0.0", "5.0.2+custom build 7"]
)
async def test_a_version_that_starts_with_a_number_is_accepted_whatever_follows(
    name: str, version: str
) -> None:
    result = await probed(name, "text/plain", version.encode())
    assert result.state == "ok", result


@pytest.mark.parametrize("name", ["qbittorrent", "maintainerr"])
@pytest.mark.parametrize(
    "version",
    ["nightly", "develop", "", "OK", "<html>5.0</html>", "v", "42", "v7", "404 page not found"],
)
async def test_text_that_does_not_start_with_a_number_is_not_these_apps(
    name: str, version: str
) -> None:
    # Both apps build their version text from a number (QBT_VERSION, npm_package_version).
    assert (await probed(name, "text/plain", version.encode())).state == "error"


async def test_sabnzbd_accepts_a_branch_name_as_its_version() -> None:
    kind = KINDS["sabnzbd"]
    for version in ("4.0.0", "5.3.0-dev", "my-branch", "develop"):

        def handler(_: httpx.Request, version: str = version) -> httpx.Response:
            return httpx.Response(200, json={"version": version})

        result = await run_probe(kind, client_for(kind, handler), "main")
        assert result.state == "ok", version


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("mousehole", {"lastMamContactResult": "ok"}),
        # Never made contact: v0.5.0 and v0.6.0 `classify(undefined)` is "pending", always sent.
        ("mousehole", {"lastMamContactResult": "pending"}),
        ("mousehole", {"ok": True, "isOnline": True}),  # v0.4.0 and before
        ("readmeabook", {"version": "v1.4.0"}),
        ("readmeabook", {"fullVersion": "1.4.0", "version": "v1.4.0", "success": True}),
        ("nzbget", {"version": "1.1", "result": "24.5"}),
        ("nzbget", {"version": "1.1", "result": "testing-r2145"}),
        ("emby", {"ServerName": "x", "Version": "4.8.0.0", "Id": "abc"}),
        ("jellyfin", {"Id": "abc"}),
        ("tdarr", {"status": "good", "version": "2.87.01"}),
    ],
)
async def test_the_answers_of_older_and_odd_builds_still_pass_the_key_check(
    name: str, body: dict[str, object]
) -> None:
    # One body answers every request of the probe: it holds what each of them needs.
    both: dict[str, object] = {"requests": []} if name == "readmeabook" else {}
    content = json.dumps({**body, **both}).encode()
    result = await probed(name, "application/json", content)
    assert result.state == "ok", result
