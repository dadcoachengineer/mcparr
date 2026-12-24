"""#535: a device's name is a kind of value of its own, hidden by default, in the sessions and
histories of Plex, Jellyfin, Emby, Tautulli and Tracearr. What each app has is read from its
fixtures; the hiding itself is run for each tool in ``test_masking_names.py``."""

from __future__ import annotations

import pytest
from kind_harness import call
from masking_names_cases import CASES, NameCase

from mcparr.kinds import KINDS
from mcparr.masking_policy import DEFAULT_SHOWN, ValueKind, capabilities, resolve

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
