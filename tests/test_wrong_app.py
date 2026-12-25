"""An instance set up with another app's address and key is not ok (#560): the status answer names
the app (Sonarr, Radarr, Lidarr, Prowlarr: ``appName``; Jellyfin: ``ProductName``), and a name of
another app that this knows is refused in one sentence. A missing or unknown name is accepted."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from mcparr import reasons
from mcparr.kinds import KINDS
from mcparr.kinds.common import other_app
from mcparr.outbound.client import ServiceClient

pytestmark = pytest.mark.anyio

ARRS = ("sonarr", "radarr", "lidarr", "prowlarr")
NAMES = {"sonarr": "Sonarr", "radarr": "Radarr", "lidarr": "Lidarr", "prowlarr": "Prowlarr"}


async def probed(kind: str, status: dict[str, Any]) -> Any:
    spec = KINDS[kind]

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=status)

    client = ServiceClient(
        "main",
        "http://192.0.2.10:8989",
        spec.narrowed(spec.probe_requests),
        headers=spec.headers({"api_key": "fake-api-key-1111"}),
        transport=httpx.MockTransport(answer),
    )
    assert spec.probe is not None
    try:
        return await spec.probe(client)
    finally:
        await client.aclose()


@pytest.mark.parametrize("own", ARRS)
@pytest.mark.parametrize("other", ARRS)
async def test_an_arr_that_says_it_is_another_one_is_refused(own: str, other: str) -> None:
    result = await probed(own, {"version": "4.0.1.0", "appName": NAMES[other]})
    if own == other:
        assert (result.problem, result.version) == (None, "4.0.1.0")
        return
    assert (
        result.problem == f"this is {NAMES[other]}, not {NAMES[own]}: check the address and the key"
    )
    assert result.reason == reasons.UNEXPECTED_ANSWER
    assert result.version is None


@pytest.mark.parametrize("name", ["SONARR", "sonarr", " Sonarr "])
async def test_the_name_is_compared_without_regard_to_case(name: str) -> None:
    assert (await probed("radarr", {"version": "5.0.0", "appName": name})).problem is not None


@pytest.mark.parametrize("name", [None, "", "Whisparr", "Sonarr-fork", 7, ["Sonarr"]])
async def test_a_missing_or_unknown_name_is_accepted_as_before(name: object) -> None:
    status: dict[str, Any] = {"version": "5.0.0"}
    if name is not None:
        status["appName"] = name
    result = await probed("radarr", status)
    assert (result.problem, result.version) == (None, "5.0.0")


async def test_an_emby_instance_that_answers_with_jellyfins_name_is_refused() -> None:
    answers = {"Version": "10.11.3", "Id": "a" * 32, "ProductName": "Jellyfin Server"}
    result = await probed("emby", answers)
    assert result.problem == "this is Jellyfin, not Emby: check the address and the key"
    assert result.reason == reasons.UNEXPECTED_ANSWER


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("name", [None, "", "Jellyfin Server", "Some Fork"])
async def test_a_media_server_with_its_own_or_no_name_is_accepted(
    kind: str, name: str | None
) -> None:
    if kind == "emby" and name == "Jellyfin Server":
        pytest.skip("that is the refused case")
    answers = {"Version": "10.11.3", "Id": "a" * 32}
    if name is not None:
        answers["ProductName"] = name
    assert (await probed(kind, answers)).problem is None


async def test_a_jellyfin_instance_that_says_it_is_emby_is_refused() -> None:
    answers = {"Version": "4.8.0", "Id": "a" * 32, "ProductName": "Emby Server"}
    assert (await probed("jellyfin", answers)).problem == (
        "this is Emby, not Jellyfin: check the address and the key"
    )


def test_a_kind_that_does_not_name_itself_is_never_refused() -> None:
    assert other_app("Sonarr", "plex") is None
