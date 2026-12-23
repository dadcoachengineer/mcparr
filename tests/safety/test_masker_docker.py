"""Docker on the shared masker (#333, step 6), against the bar.

1. Docker's own functions, bytes in and lines out (``oracle_docker``), with nothing held and with
   values held in many forms, show nothing that main at 940a812 hid (``main_docker`` keeps its
   code): in logs and health outputs, across each cut (a line's 8 KiB, a health output's 4,096
   bytes, the start of a stream), and in names. With nothing held the answers are main's.
2. A held user name that a policy shows is shown in the name of a container (#343).
3. The errors of Docker's tools are masked by the masker, as the moved kinds' are.
4. The cost: 1,500 texts with 5 held values, and a log of 1 MB, take at most 1.5 times what main's
   take.

``MCPARR_DOCKER_CASES`` is how many random cases check 1 reads (100 in the suite; the build ran
60,000, 20,000 for each of three processes, against a copy of main's source).
"""

from __future__ import annotations

import os
import struct
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

import masking_docker
import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from mcparr import service
from mcparr.kinds import docker as dk
from mcparr.kinds.common import unfenced
from mcparr.safety.masker import Category, Declared, mask
from mcparr.safety.redact import HeldSecrets, holding
from safety import main_docker, oracle_docker

COUNT = int(os.environ.get("MCPARR_DOCKER_CASES", "100"))
SEED = 20261223


@pytest.fixture(scope="module")
def tally() -> Counter[tuple[str, str, str]]:
    found: Counter[tuple[str, str, str]] = Counter()
    for case in [*oracle_docker.cases(SEED, COUNT), *oracle_docker.sweep()]:
        old = oracle_docker.answers(case, main_docker)
        new = oracle_docker.answers(case)
        for scenario in oracle_docker.SCENARIOS:
            found[
                (case["kind"], scenario, oracle_docker.compare(old[scenario], new[scenario]))
            ] += 1
    return found


def test_docker_shows_nothing_that_main_hid(tally: Counter[tuple[str, str, str]]) -> None:
    assert {k for k in tally if k[2] in ("shows more", "shape")} == set()
    # Where main fell back to one marker for a line, the yardstick is the forms of the credentials.
    assert {k for k in tally if k[2] == "a credential in clear"} == set()
    assert sum(tally.values()) >= 2 * COUNT + 2 * len(oracle_docker.sweep())


def test_with_nothing_held_docker_gives_what_main_gave(
    tally: Counter[tuple[str, str, str]],
) -> None:
    # "dots": the three dots after a cut health output, which main read as the value of a
    # ``password=`` before them and hid.
    assert {k[2] for k in tally if k[1] == "none"} <= {"same", "dots"}


def test_the_cases_reach_each_cut_and_each_kind_of_answer(
    tally: Counter[tuple[str, str, str]],
) -> None:
    kinds = {k[0] for k in tally}
    assert kinds == {"log", "health", "names"}
    cases = oracle_docker.cases(SEED, COUNT)
    logs = [bytes.fromhex(c["content"]) for c in cases if c["kind"] == "log"]
    assert sum(len(raw) > dk.MAX_LINE_BYTES for raw in logs) > 20
    cut = [c for c in cases if c["kind"] == "health" and len(c["value"]) >= 4096]
    assert len(cut) > 20
    # Where values are held, the shared masker hides more than main did, and on every kind.
    assert {k[0] for k in tally if k[1] == "held" and k[2] == "hides more"} == kinds


# --- the first line of a stream, and a line the cut is in ---------------------------------------

STAMP = b"2026-12-16T10:00:00Z "
PASSWORD = "hunter2x"


def _frame(payload: bytes) -> bytes:
    return struct.pack(">BxxxI", 1, len(payload)) + payload


def _line_cut_in(token: str, *, first: bool) -> bytes:
    said = b" OPDS Login failed for user "
    run = b"0123456789abcdef" * dk.MAX_LINE_BYTES
    head = STAMP + run[: dk.MAX_LINE_BYTES - len(STAMP) - len(said) - 9] + said
    before = b"" if first else STAMP + b"an older line\n"
    return _frame(before + head + token.encode() + b'"\n')


def test_a_line_cut_inside_a_word_loses_the_word_while_values_are_held() -> None:
    # Base64 of ``admin:hunter2x``: the cut is after 9 characters, where no part of the value has
    # begun, but the run is one a held value is part of.
    token = "YWRtaW46aHVudGVyMng="
    content = _frame(STAMP + b"an older line\n") + _line_cut_in(token, first=False)
    with holding(HeldSecrets([PASSWORD])):
        held = dk.parse_logs(content, False, 10)[-1]
    unheld = dk.parse_logs(content, False, 10)[-1]
    assert token[:9] in str(unheld.text)
    assert token[:3] not in str(held.text)
    assert str(held.text).endswith("failed for user <</>>")


def test_a_line_cut_between_words_keeps_its_last_word() -> None:
    said = b" last"
    run = b"0123456789abcdef" * dk.MAX_LINE_BYTES
    line = STAMP + run[: dk.MAX_LINE_BYTES - len(STAMP) - len(said)] + said + b" and more\n"
    content = _frame(STAMP + b"an older line\n" + line)
    with holding(HeldSecrets([PASSWORD])):
        shown = dk.parse_logs(content, False, 10)[-1]
    assert str(shown.text).endswith("[REDACTED] last<</>>")


def test_a_line_cut_between_the_words_of_a_value_loses_the_start_of_the_value() -> None:
    # The cut is where a word ends, so no word is dropped, but a held pass phrase has begun.
    phrase = "correct horse battery"
    said = b" Login failed for user "
    run = b"0123456789abcdef" * dk.MAX_LINE_BYTES
    head = STAMP + run[: dk.MAX_LINE_BYTES - len(STAMP) - len(said) - len("correct horse")] + said
    content = _frame(STAMP + b"an older line\n" + head + phrase.encode() + b"\n")
    with holding(HeldSecrets([phrase])):
        shown = dk.parse_logs(content, False, 10)[-1]
    assert str(shown.text).endswith(
        "failed for user [REDACTED]<</>>".replace("failed", "Login failed")
    )
    assert "correct" not in str(shown.text)


# --- names and the digest -----------------------------------------------------------------------


def test_names_give_what_they_gave_with_nothing_held() -> None:
    for row in masking_docker.NAMES + masking_docker.NETWORKS + masking_docker.IMAGES:
        assert dk._name("/" + row) == main_docker._name("/" + row)
    assert [dk._image(i) for i in masking_docker.IMAGES] == [
        main_docker._image(i) for i in masking_docker.IMAGES
    ]
    digest = "ghcr.io/example/app@sha256:" + "ab" * 32
    assert dk._image(digest)[1] == "sha256:" + "ab" * 32


# --- #343: a held user name that a policy shows ---------------------------------------------------


def test_a_container_named_after_a_held_user_name_is_hidden_unless_a_policy_shows_user_names() -> (
    None
):
    held = HeldSecrets(["mcparr"], user_names=["mcparr"])
    with holding(held):
        assert unfenced(dk._name("/mcparr")) == "[REDACTED]"
        shown = mask("mcparr-proxy", Declared(), shown=frozenset({Category.USER_NAME}))
        hidden = mask("mcparr-proxy", Declared())
    assert shown == "mcparr-proxy"
    assert hidden == "[REDACTED]-proxy"


# --- the errors of Docker's tools -----------------------------------------------------------------


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    limit: int = 1


def test_the_errors_of_docker_s_tools_are_masked_by_the_masker() -> None:
    assert "docker" not in service._REDACTOR_KINDS
    held = HeldSecrets([PASSWORD])
    text = "docker_logs: docker instance 'Bearer abcdef123!2001:db8::1': unreachable (hunter2x)"
    old = service._error_result(text, held, "tdarr").content[0]
    new = service._error_result(text, held, "docker").content[0]
    assert getattr(new, "text", None) == getattr(
        service._error_result(text, held, "radarr").content[0], "text", None
    )
    assert getattr(new, "text", None) != getattr(old, "text", None)
    with pytest.raises(ValidationError) as error:
        _Arguments.model_validate({"Bearer abcdef123!2001:db8::1": 1})
    place = service._validation_message(error.value, "docker", held)
    assert place == service._validation_message(error.value, "radarr", held)


# --- the cost -----------------------------------------------------------------------------------

VALUES = ("fake-api-key-0000", "fake-password-0000", "hunter2x", "plexuser", "ab12cd34ef56ab12")


def _best(run: Callable[[], object], times: int = 3) -> float:
    found = []
    for _ in range(times):
        start = time.perf_counter()
        run()
        found.append(time.perf_counter() - start)
    return min(found)


@pytest.mark.timing
def test_1500_texts_with_five_held_values_take_at_most_one_and_a_half_times_main() -> None:
    lines = masking_docker.LINES
    texts = [f"{lines[n % len(lines)][:300]} #{n}" for n in range(1500)]

    def run(module: Any) -> Callable[[], object]:
        def work() -> None:
            with holding(HeldSecrets(VALUES, user_names=("plexuser",))):
                for line in texts:
                    module.message("docker", "log.line", line)

        return work

    assert _best(run(dk)) <= 1.5 * _best(run(main_docker))


@pytest.mark.timing
def test_a_log_of_one_megabyte_takes_at_most_one_and_a_half_times_main() -> None:
    line = (
        b"2026-12-16T10:00:00.000000000Z [Info] Request from 192.0.2.50 for user plexuser "
        b"with key fake-api-key-0000 failed: connection refused by tracker.example.net\n"
    )
    content = _frame(line * (1_000_000 // len(line) + 1))
    assert len(content) > 1_000_000

    def run(module: Any) -> Callable[[], object]:
        def work() -> None:
            with holding(HeldSecrets(VALUES, user_names=("plexuser",))):
                assert len(module.parse_logs(content, False, 500)) == 500

        return work

    assert _best(run(dk)) <= 1.5 * _best(run(main_docker))
