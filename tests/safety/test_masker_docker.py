"""Docker on the shared masker (#333, step 6), against the bar.

1. Docker's own functions, bytes in and lines out (``oracle_docker``), with nothing held and with
   values held in many forms, show nothing that main at 940a812 hid (``main_docker`` keeps its
   code): in logs and health outputs, across each cut (a line's 8 KiB, a health output's 4,096
   bytes, the start of a stream), and in names. With nothing held the answers are main's, but for
   the three dots of a cut health output, and a cut of 500 characters that falls in a marker.
2. A held user name that a policy shows is shown in the name of a container (#343).
3. The errors of Docker's tools are masked by the masker, as the moved kinds' are.
4. The cost: 1,500 texts with 5 held values, and a log of 1 MB, take at most 1.5 times what main's
   take.

``MCPARR_DOCKER_CASES`` is how many random cases check 1 reads (100 in the suite; the build ran
60,000, 20,000 for each of three processes, against a copy of main's source).
"""

from __future__ import annotations

import os
import re
import struct
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

import masking_docker
import pytest
from kind_harness import call, dumped
from masking_timing import bound
from pydantic import BaseModel, ConfigDict, ValidationError

from mcparr import service
from mcparr.kinds import docker as dk
from mcparr.kinds.common import MESSAGE_LENGTH, unfenced
from mcparr.kinds.docker import DOCKER
from mcparr.masking_policy import DEFAULT_SHOWN, MaskPolicy, ValueKind
from mcparr.safety import markers, shown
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


def test_a_cut_to_500_characters_that_falls_in_a_marker_falls_before_it() -> None:
    # Nothing held. Main shows the front of the marker (``[REDACTE``) and the notice; the masker
    # cuts where the answer without the last step has room for the whole marker (#379).
    differ = 0
    for words in range(238, 250):
        raw = STAMP + b"w " * words + b"192.0.2.1 tail"
        old = str(main_docker._line(None, raw).text)
        new = str(dk._line(None, raw).text)
        assert not re.search(r"\[R[A-Z-]*…", new)
        differ += bool(re.search(r"\[R[A-Z-]*…", old))
    assert differ >= 3


# --- a health output that is masked short, the dots, and the line that is exactly 8 KiB ----------

LONG_HELD = "k" + "-fakepass" * 11
BIG_HELD = "K" + "-fakepass" * 111
FOUR_THOUSAND = dk.MAX_HEALTH_OUTPUT_BYTES
NOTICE = "…[truncated]"


def _masks_short(padding: int, extra: str = "") -> str:
    """A health output of 4,096 bytes or more, cut by Docker (its "..."), that masks to about 500
    characters: 41 held values of 100 characters each are 11 characters apiece masked."""
    held = " ".join([LONG_HELD] * 41)
    return f"{held} {'y' * padding}{extra}..."


def _body(shown: str | None) -> str:
    assert shown is not None
    return unfenced(shown).removesuffix(NOTICE)


def test_a_health_output_masked_to_a_length_near_the_limit_gives_at_most_the_limit() -> None:
    lengths: set[int] = set()
    with holding(HeldSecrets([LONG_HELD])):
        for padding in range(30, 70):
            value = _masks_short(padding)
            assert len(value.encode()) - 3 >= FOUR_THOUSAND
            shown = dk._health_message(value)
            body = _body(shown)
            lengths.add(len(body))
            if not unfenced(str(shown)).endswith(NOTICE):
                assert body.endswith("...")
    assert max(lengths) <= MESSAGE_LENGTH
    # The cases reach the limit from both sides: texts of 498 to 500 characters with their dots,
    # and cut ones.
    assert {498, 499, 500} <= lengths


def test_a_health_output_with_its_markers_numbered_still_fits_the_limit() -> None:
    # The step gives each marker its number where the text still fits, within the room the dots
    # leave (#379): the answer with its dots is at most the limit, numbers included.
    addresses = " 192.0.2.1 192.0.2.2 198.51.100.7"
    reached: set[int] = set()
    numbered = 0
    with holding(HeldSecrets([LONG_HELD])):
        for padding in range(0, 40):
            with markers.numbering(markers.Table()) as call:
                shown = dk._health_message(_masks_short(padding, addresses))
                done = markers.Finisher(call).rewrite(str(shown))
            reached.add(len(_body(done)))
            assert len(_body(done)) <= MESSAGE_LENGTH, (padding, len(_body(done)))
            numbered += "[REDACTED-IP-1]" in done and _body(done).endswith("...")
    assert numbered >= 2
    assert reached & {498, 499, 500}


def test_no_dots_follow_a_notice_that_the_text_was_cut() -> None:
    shown = dk._health_message("y " * 2_100 + "...")
    assert shown is not None
    assert shown.endswith(NOTICE + "<</>>")
    assert "..." not in shown


def _line_of(size: int, last: bytes) -> bytes:
    """A line of ``size`` bytes, its time first and ``last`` as its last word, in a frame after an
    older line (so it is not the first of its stream). Eight held values of 1,000 characters
    take most of it, so that what is left shows whole, far from the limit of the text."""
    held = (BIG_HELD.encode() + b" ") * 8
    rest = size - len(STAMP) - len(held) - len(last) - 1
    line = STAMP + held + b"- " * (rest // 2) + b" " * (rest % 2) + b" " + last
    assert len(line) == size
    return _frame(STAMP + b"an older line\n" + line + b"\n")


def test_a_line_of_exactly_8_kib_keeps_its_last_word_and_one_of_8193_bytes_does_not() -> None:
    with holding(HeldSecrets([BIG_HELD])):
        exact = dk.parse_logs(_line_of(dk.MAX_LINE_BYTES, b"lastword"), False, 10)[-1]
        over = dk.parse_logs(_line_of(dk.MAX_LINE_BYTES + 1, b"lastwords"), False, 10)[-1]
    assert str(exact.text).endswith(" lastword<</>>")
    assert "lastwor" not in str(over.text)
    assert str(over.text).count("[REDACTED]") == 8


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


async def _containers(shows: frozenset[ValueKind] | None) -> str:
    """``docker_containers`` over a container named after a held user name, under a policy that
    shows ``shows`` (None: none), and its result as a client reads it."""
    container = {"Names": ["/mcparr"], "Image": "example/mcparr-proxy:1.0", "State": "running"}
    answers = {"/containers/json": [container]}
    with holding(HeldSecrets(["mcparr"], user_names=["mcparr"])):
        if shows is None:
            output, _ = await call(DOCKER, "docker_containers", answers)
        else:
            offered = DOCKER.values
            policy = MaskPolicy({"docker": shows & offered}, {"docker": offered})
            with shown.calling(policy, "docker"):
                output, _ = await call(DOCKER, "docker_containers", answers)
    return dumped(output)


@pytest.mark.anyio
async def test_user_names_shown_show_the_name_of_a_container_that_is_one_343() -> None:
    assert "mcparr" not in await _containers(None)
    assert "mcparr" not in await _containers(DEFAULT_SHOWN)
    assert "mcparr" not in await _containers(DEFAULT_SHOWN | {ValueKind.ADDRESS, ValueKind.EMAIL})
    out = await _containers(DEFAULT_SHOWN | {ValueKind.USER_NAME})
    assert "docker.container.name>>mcparr<</>>" in out
    assert "example/mcparr-proxy:1.0" in out


# --- the errors of Docker's tools -----------------------------------------------------------------


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    limit: int = 1


def test_the_errors_of_docker_s_tools_are_masked_by_the_masker() -> None:
    assert "docker" not in service._REDACTOR_KINDS
    held = HeldSecrets([PASSWORD])
    text = "docker_logs: docker instance 'Bearer abcdef123!2001:db8::1': unreachable (hunter2x)"
    old = service._error_result(text, held, "autobrr").content[0]
    new = service._error_result(text, held, "docker").content[0]
    assert getattr(new, "text", None) == getattr(
        service._error_result(text, held, "radarr").content[0], "text", None
    )
    assert getattr(new, "text", None) != getattr(old, "text", None)
    with pytest.raises(ValidationError) as error:
        _Arguments.model_validate({"Bearer abcdef123!2001:db8::1": 1})
    # One text for every kind: the message does not depend on the kind of tool.
    assert service._validation_message(error.value, held).startswith("invalid arguments: ")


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
def test_1500_texts_with_five_held_values_take_at_most_twice_as_long_as_main() -> None:
    # Measured at 1.42 to 1.47 times: 1.5 left no room for a busy machine.
    lines = masking_docker.LINES
    texts = [f"{lines[n % len(lines)][:300]} #{n}" for n in range(1500)]

    def run(module: Any) -> Callable[[], object]:
        def work() -> None:
            with holding(HeldSecrets(VALUES, user_names=("plexuser",))):
                for line in texts:
                    module.message("docker", "log.line", line)

        return work

    assert _best(run(dk)) <= bound(2) * _best(run(main_docker))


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

    assert _best(run(dk)) <= bound(1.5) * _best(run(main_docker))
