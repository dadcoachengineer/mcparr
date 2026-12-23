"""A step of the setting that fails leaves the default's answer, and one warning (#333, 4b)."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from mcparr.kinds.common import use_masker
from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.safety import shown
from mcparr.safety.masker import mask_text
from mcparr.safety.redact import HeldSecrets, holding

use_masker("plex")
OFFERED = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK, V.FILE_PATH, V.TRACKER_NAME})
GOOD = MaskPolicy({"plex": OFFERED - {V.FILE_PATH}}, {"plex": OFFERED})
TEXT = "read /mnt/My Movies/Film (2021)/Film.mkv for 192.0.2.7 and me@example.com"
LOGGER = "mcparr.safety.shown"


class _Raises(MaskPolicy):
    def shown_for(self, service: str) -> frozenset[V]:
        raise RuntimeError("no policy")


@dataclass
class _Case:
    name: str
    policy: Any


CASES = [_Case("raises", _Raises()), _Case("missing", None)]


def _default(text: str) -> str:
    with holding(HeldSecrets(["movies"])):
        return mask_text(text) or "[REDACTED]"


@pytest.fixture(autouse=True)
def _records(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_a_policy_that_fails_gives_the_defaults_answer_and_one_warning(
    case: _Case, caplog: pytest.LogCaptureFixture
) -> None:
    with holding(HeldSecrets(["movies"])), shown.calling(case.policy, "plex"):
        got = [shown.seen("plex", TEXT, None, lambda: mask_text(TEXT)) for _ in range(5)]
        assert shown.kinds_line() is None
        assert shown.hides(V.TRACKER_NAME) is False
        assert shown.fixed("192.0.2.1") is None
        held = HeldSecrets(["movies"])
        assert shown.checked_for(held) is held or shown.checked_for(held) == held
        shown.declare(V.TRACKER_NAME, ["x"])
    assert got == [_default(TEXT)] * 5
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_the_record_of_a_policy_that_fails_has_no_kinds_and_a_warning(
    case: _Case, caplog: pytest.LogCaptureFixture
) -> None:
    assert shown.kinds_recorded(case.policy, "plex") is None
    assert len(_warnings(caplog)) == 1


def test_a_setting_that_cannot_be_read_leaves_the_strict_side(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*_: object, **__: object) -> object:
        raise RuntimeError("boom")

    held = HeldSecrets(["fake-pass-1111", "jsmith"], user_names=["jsmith"])
    with shown.calling(GOOD, "plex"):
        monkeypatch.setattr(shown, "current_setting", boom)
        assert "jsmith" not in shown.checked_for(held).scrub("jsmith fake-pass-1111", "#")
        assert shown.fixed("192.0.2.1") is None
        assert shown.fixed("com.plexapp.agents.imdb") is None
    assert len(_warnings(caplog)) == 1


def test_values_that_cannot_be_declared_do_not_fail_the_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def values() -> Iterator[object]:
        yield "alpha.tracker.test"
        raise RuntimeError("boom")

    hidden = MaskPolicy({"plex": OFFERED - {V.TRACKER_NAME}}, {"plex": OFFERED})
    with shown.calling(hidden, "plex"):
        shown.declare(V.TRACKER_NAME, values())
        assert shown.declared_names() is None
    assert len(_warnings(caplog)) == 1


@pytest.mark.timing
@pytest.mark.parametrize(
    "part", ["/d/192.0.2.5/x/192.0.2.6/y ", "/a/b amy@example.com /c/d ", "/a b/movies/c "]
)
def test_the_time_for_paths_beside_hidden_values_is_linear(part: str) -> None:
    def best(count: int) -> float:
        raw = part * count
        body = re.sub(r"192\.0\.2\.\d|movies", "[REDACTED]", raw).replace(
            "amy@example.com", "[REDACTED-EMAIL]"
        )
        times = []
        for _ in range(3):
            start = time.perf_counter()
            shown.hide_paths_at(body, len(body), raw)
            times.append(time.perf_counter() - start)
        return min(times)

    small, large = best(1_000), best(8_000)
    # Eight times the paths: linear is about 8, and a square would be 64.
    assert large < 24 * max(small, 0.002), (small, large)


def test_a_step_that_fails_gives_the_default_answer_with_the_paths_hidden(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*_: object, **__: object) -> object:
        raise RuntimeError("boom")

    monkeypatch.setattr(shown, "_written_back", boom)
    policy = MaskPolicy({"plex": OFFERED - {V.FILE_PATH, V.EMAIL}}, {"plex": OFFERED})
    with holding(HeldSecrets(["movies"])), shown.calling(policy, "plex"):
        got = [shown.seen("plex", TEXT, None, lambda: mask_text(TEXT)) for _ in range(4)]
    for answer in got:
        assert answer is not None
        assert "Film" not in answer, answer
        assert "192.0.2.7" not in answer
        assert "me@example.com" not in answer
    assert len(_warnings(caplog)) == 1  # one for the call, and not one for each text of it


def test_a_path_finder_that_fails_gives_the_defaults_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*_: object, **__: object) -> object:
        raise ZeroDivisionError

    monkeypatch.setattr(shown, "hide_paths_at", boom)
    with holding(HeldSecrets([])), shown.calling(GOOD, "plex"):
        got = shown.seen("plex", TEXT, None, lambda: mask_text(TEXT))
    assert got == _default_plain(TEXT)
    assert len(_warnings(caplog)) == 1


def _default_plain(text: str) -> str | None:
    with holding(HeldSecrets([])):
        return mask_text(text)


def test_a_failure_of_the_masking_itself_is_not_hidden() -> None:
    def make() -> str:
        raise RuntimeError("the masker failed")

    with shown.calling(GOOD, "plex"), pytest.raises(RuntimeError, match="the masker failed"):
        shown.seen("plex", TEXT, None, make)
