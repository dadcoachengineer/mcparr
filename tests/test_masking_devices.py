"""#535: a device's name is a kind of value of its own, hidden by default, in the sessions and
histories of Plex, Jellyfin, Emby, Tautulli and Tracearr. What each app has is read from its
fixtures; the hiding itself is run for each tool in ``test_masking_names.py``."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

import pytest
from kind_harness import Answer, call
from masking_names_cases import CASES, NameCase

from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.plex import PLEX
from mcparr.kinds.tracearr import TRACEARR
from mcparr.masking_policy import DEFAULT_SHOWN, MaskPolicy, ValueKind, capabilities, resolve
from mcparr.safety import shown

pytestmark = pytest.mark.anyio

APPS = {"plex", "jellyfin", "emby", "tautulli", "tracearr"}
DEVICE_CASES = [c for c in CASES if c.name_kind is ValueKind.DEVICE_NAME]


def test_the_kind_is_not_shown_by_default() -> None:
    assert ValueKind.DEVICE_NAME not in DEFAULT_SHOWN


def test_exactly_the_five_apps_offer_it() -> None:
    assert {n for n, k in KINDS.items() if ValueKind.DEVICE_NAME in k.values} == APPS
    assert {c.service for c in DEVICE_CASES} == APPS


def test_a_config_without_it_hides_it_and_a_setting_shows_it_for_one_app() -> None:
    kinds = capabilities(KINDS)
    raws: tuple[object, ...] = (None, {"services": {}}, {"services": {"plex": {"address": "show"}}})
    for raw in raws:
        policy = resolve(raw, kinds).policy
        assert all(ValueKind.DEVICE_NAME not in policy.shown_for(n) for n in KINDS)
    policy = resolve({"services": {"plex": {"device_name": "show"}}}, kinds).policy
    assert ValueKind.DEVICE_NAME in policy.shown_for("plex")
    assert ValueKind.DEVICE_NAME not in policy.shown_for("emby")


def test_an_app_without_it_has_no_setting_for_it() -> None:
    report = resolve({"services": {"sonarr": {"device_name": "show"}}}, capabilities(KINDS)).reports
    assert [r.problem.value for r in report] == ["not_had"]


@pytest.mark.parametrize("case", DEVICE_CASES, ids=lambda c: c.tool)
async def test_the_tool_returns_the_name_in_a_field_called_device(case: NameCase) -> None:
    output, _ = await call(case.kind, case.tool, case.answers(case.value), case.arguments or {})
    rows = [*getattr(output, "sessions", []), *getattr(output, "items", [])]
    assert rows
    assert case.value in (rows[0].device or "")


# --- hidden in its own field only: a player reports "Chrome" or "TV" as its name ---------------


def _plex(word: str) -> Mapping[str, Answer]:
    meta = {
        "ratingKey": "1",
        "type": "movie",
        "title": f"A {word} story",
        "User": {"id": "1", "title": "viewer"},
        "Player": {"state": "playing", "product": word, "platform": word, "title": word},
    }
    return {"/status/sessions": {"MediaContainer": {"size": 1, "Metadata": [meta]}}}


def _jellyfin(word: str) -> Mapping[str, Answer]:
    playing = {
        "UserName": "viewer",
        "Client": word,
        "DeviceName": word,
        "NowPlayingItem": {"Id": "a" * 32, "Type": "Movie", "Name": f"A {word} story"},
        "PlayState": {"IsPaused": False},
    }
    return {"/Sessions": [playing]}


def _tracearr(word: str) -> Mapping[str, Answer]:
    stream = {
        "username": "viewer",
        "player": word,
        "product": word,
        "platform": word,
        "media_title": f"A {word} story",
        "media_type": "movie",
        "state": "playing",
        "progress_ms": 40,
        "duration_ms": 100,
    }
    return {"/api/v2/public/streams": {"data": [stream], "summary": {"total": 1}}}


ORDINARY = [
    (PLEX, "plex_sessions", _plex),
    (JELLYFIN, "jellyfin_sessions", _jellyfin),
    (TRACEARR, "tracearr_streams", _tracearr),
]


@pytest.mark.parametrize("word", ["Chrome", "TV", "Roku", "a"])
@pytest.mark.parametrize(
    ("kind", "tool", "answers"), ORDINARY, ids=["plex", "jellyfin", "tracearr"]
)
async def test_a_device_named_like_an_ordinary_word_is_hidden_there_and_nowhere_else(
    kind: ServiceKind, tool: str, answers: Callable[[str], Mapping[str, Answer]], word: str
) -> None:
    offered = kind.values
    hiding = MaskPolicy({kind.name: DEFAULT_SHOWN & offered}, {kind.name: offered})
    with shown.calling(hiding, kind.name):
        output, _ = await call(kind, tool, answers(word), {})
    row = output.model_dump(mode="json")["sessions"][0]
    assert row["device"].endswith(">>[REDACTED]<</>>")
    assert f"A {word} story" in json.dumps(row) or f"A {word} story" in output.text()
    for field in ("product", "platform"):
        if field in row and row[field] is not None:
            assert word in row[field]
    revealing = MaskPolicy(
        {kind.name: (DEFAULT_SHOWN | {ValueKind.DEVICE_NAME}) & offered}, {kind.name: offered}
    )
    with shown.calling(revealing, kind.name):
        output, _ = await call(kind, tool, answers(word), {})
    assert word in output.model_dump(mode="json")["sessions"][0]["device"]


def test_the_page_names_the_kind_in_its_own_words() -> None:
    from mcparr.web.masking import VALUES, default_state

    info = VALUES[ValueKind.DEVICE_NAME]
    assert info.title == "Device names"
    assert info.what == "device names"
    assert "reports" in info.covers
    assert default_state(ValueKind.DEVICE_NAME) == "mask"
    assert set(VALUES) == set(ValueKind) - {ValueKind.CREDENTIAL}


def test_a_device_name_is_normalized_as_a_name_is() -> None:
    from mcparr.safety import markers

    assert "DEVICE" in markers.KINDS
    assert markers.normalize("DEVICE", "  Living ROOM tv ") == markers.normalize_name(
        "  Living ROOM tv "
    )
    assert markers.normalize("DEVICE", "Living Room TV") == "living room tv"
    assert markers.normalize("DEVICE", "a\nb") is None
    assert markers.normalize("DEVICE", "x" * 400) is None


def test_the_name_is_cut_to_its_length_and_an_empty_one_is_left_alone() -> None:
    from mcparr.kinds.common import device_text, text

    hiding = MaskPolicy({"plex": DEFAULT_SHOWN & PLEX.values}, {"plex": PLEX.values})
    with shown.calling(hiding, "plex"):
        long = device_text("plex", "device", "Example Room " * 20, max_length=30)
        assert long is not None
        assert len(long) < 120
        assert "Example Room Example Room Example" not in long
        for empty in ("", "   ", None):
            assert device_text("plex", "device", empty) == text("plex", "device", empty)


def test_a_name_that_is_shown_is_cut_to_its_length_too() -> None:
    from mcparr.kinds.common import device_text

    showing = MaskPolicy({"plex": PLEX.values}, {"plex": PLEX.values})
    with shown.calling(showing, "plex"):
        long = device_text("plex", "device", "Example Room " * 20, max_length=30)
        assert long is not None
        assert "Example Room" in long
        assert "[truncated]" in long
        assert len(long) < 90
