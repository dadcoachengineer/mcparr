"""Each case of ``masking_apply_cases`` reaches its output through the masker (#333, 4b)."""

from __future__ import annotations

import pytest
from kind_harness import call, dumped
from masking_apply_case import Case
from masking_apply_cases import CASES

from mcparr.safety.redact import HeldSecrets, holding

pytestmark = pytest.mark.anyio

SERVICES = {
    "sonarr",
    "radarr",
    "lidarr",
    "prowlarr",
    "bazarr",
    "recyclarr",
    "plex",
    "jellyfin",
    "emby",
    "tautulli",
    "seerr",
    "maintainerr",
    "kometa",
    "readmeabook",
    "calibreweb",
    "openaudible",
    "qbitmanage",
    "kuma",
    "qbittorrent",
    "npm",
    "docker",
}
HOSTILE = "srv 192.0.2.50 mail amy@example.com user jsmith key Zq9-fake-key-0000 path /mnt/media/tv"


def test_there_is_a_case_for_each_of_the_services_and_two_for_tdarr() -> None:
    assert sorted(case.service for case in CASES) == sorted([*SERVICES, "tdarr", "tdarr"])


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.service)
async def test_a_free_text_field_is_masked(case: Case) -> None:
    held = HeldSecrets(("Zq9-fake-key-0000", "jsmith"), user_names=("jsmith",))
    answers = case.answers(HOSTILE)
    with holding(held):
        output, _ = await call(
            case.kind,
            case.tool,
            answers,
            case.arguments,
            files=case.files,
            others=case.others,
            options=case.options,
        )
    shown = dumped(output)
    assert "[REDACTED-IP]" in shown
    assert "[REDACTED-EMAIL]" in shown
    for leaked in ("192.0.2.50", "amy@example.com", "Zq9-fake-key-0000"):
        assert leaked not in shown
