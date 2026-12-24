"""A hidden device name has a numbered marker over HTTP, one number for each name, in every app
(#535), and a plain one over stdio."""

from __future__ import annotations

import json

import pytest
import test_kind_emby as emby_tests
import test_kind_jellyfin as jellyfin_tests
import test_kind_tracearr as tracearr_tests
from kind_harness import call

from mcparr.kinds.base import ServiceKind
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.tracearr import TRACEARR
from mcparr.masking_policy import DEFAULT_SHOWN, MaskPolicy
from mcparr.safety import markers, shown
from mcparr.safety.redact import HeldSecrets, holding

pytestmark = pytest.mark.anyio

SHARED = "Example's Living Room TV"
OTHER = "Example's Spare Room TV"


async def _read(kind: ServiceKind, tool: str, answers: object, table: markers.Table | None) -> str:
    """The answer of ``tool`` with device names hidden, as the client reads it: over HTTP where
    ``table`` is given, as stdio gives it otherwise."""
    hiding = MaskPolicy({kind.name: DEFAULT_SHOWN & kind.values}, {kind.name: kind.values})
    with holding(HeldSecrets([])), shown.calling(hiding, kind.name):
        if table is None:
            output, _ = await call(kind, tool, answers)  # type: ignore[arg-type]
            return json.dumps(output.model_dump(mode="json"))
        with markers.numbering(table) as numbering:
            output, _ = await call(kind, tool, answers)  # type: ignore[arg-type]
            return markers.Finisher(numbering).rewrite(json.dumps(output.model_dump(mode="json")))


def _calls() -> list[tuple[ServiceKind, str, object]]:
    return [
        (JELLYFIN, "jellyfin_sessions", jellyfin_tests.answers()),
        (EMBY, "emby_sessions", emby_tests.answers()),
        (TRACEARR, "tracearr_streams", tracearr_tests.ALL_ANSWERS),
    ]


async def test_one_name_in_two_apps_has_one_number_and_two_names_have_two() -> None:
    table = markers.Table()
    reads = [await _read(k, t, a, table) for k, t, a in _calls()]
    jellyfin, emby, tracearr = reads
    for read in reads:
        assert SHARED not in read
        assert OTHER not in read
        assert "REDACTED-DEVICE-" in read
    assert "[REDACTED-DEVICE-1]" in jellyfin
    assert "[REDACTED-DEVICE-1]" in emby
    assert "[REDACTED-DEVICE-2]" in tracearr
    assert "[REDACTED-DEVICE-2]" not in jellyfin


async def test_over_stdio_a_hidden_device_name_reads_plain() -> None:
    for kind, tool, answers in _calls():
        read = await _read(kind, tool, answers, None)
        assert SHARED not in read
        assert OTHER not in read
        assert "REDACTED-DEVICE" not in read
        assert "[REDACTED]" in read
