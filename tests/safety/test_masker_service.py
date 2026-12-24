"""Error results, labels and Activity on the shared masker (#333, step 3, PR 5), against the bar.

1. Realistic text is as main (``2f77ffa``) returned it, with and without held values, under every
   hash seed, but for the differences below, which each mask more and fall in a kind the working
   definition allows. Main's own functions are kept in ``main_service.py`` and give the snapshot.
2. No place shows what main hides: not the corpus, and not random texts. A held credential in
   each encoding of bar 2 never shows, in an error, a label, a client name or an Activity entry.
3. Line breaks stay in an error. A cut (a label's 64 characters, Activity's 2,000) never splits a
   marker.
4. autobrr keeps its errors as they were (Tdarr and Docker moved: steps 5 and 6).
5. What the assistant reads and what MCParr writes down are masked apart, each from the text as
   it came, so that a setting can reach the first and not the second (step 4).
6. The cost: 1,500 calls with 5 held values take at most 1.5 times what main's take.
"""

from __future__ import annotations

import base64
import html
import json
import math
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import main_service
import pytest
import service_corpus
from pydantic import BaseModel, ConfigDict, ValidationError

from mcparr import service
from mcparr.kinds import KINDS
from mcparr.safety import masker
from mcparr.safety.fence import clean_text
from mcparr.safety.masker import MARKERS
from mcparr.safety.redact import (
    REDACTED,
    HeldSecrets,
    holding,
    redact,
    shows_other,
    unstepped,
)
from safety.test_masker import SEEDS, encoded

SNAPSHOT = json.loads(service_corpus.SNAPSHOT.read_text(encoding="utf-8"))
MODES = service_corpus.MODES
PLACES = ("error", "label", "client", "arguments")
FALLBACK_SHAPES = ("sid_1=abc123", "Bearer abcdef123!2001:db8::1")


@pytest.fixture(scope="module")
def seeded() -> dict[str, Any]:
    """What a process gives under each hash seed, all run at once."""
    script = str(Path(service_corpus.__file__))
    runs = {
        seed: subprocess.Popen(
            [sys.executable, script],
            env={**os.environ, "PYTHONHASHSEED": seed},
            stdout=subprocess.PIPE,
            text=True,
        )
        for seed in SEEDS
    }
    out: dict[str, Any] = {}
    for seed, run in runs.items():
        stdout, _ = run.communicate(timeout=600)
        assert run.returncode == 0, seed
        out[seed] = json.loads(stdout)
    return out


def _main(mode: str) -> dict[str, list[str]]:
    """What main's own functions give for the corpus."""
    held = service_corpus.held_for(mode)
    rows = SNAPSHOT["rows"]
    out = {
        "error": [main_service.error_text(held, r) for r in rows["error"]],
        "label": [main_service.held_label(held, r) for r in rows["label"]],
        "client": [main_service.held_label(held, r) or "unknown" for r in rows["client"]],
        "arguments": [main_service.activity_arguments(held, r) for r in rows["arguments"]],
    }
    if mode == "none":
        out["short"] = [main_service.label(r) for r in rows["short"]]
    return out


def test_the_snapshot_is_main_s() -> None:
    assert SNAPSHOT["commit"] == service_corpus.COMMIT
    assert SNAPSHOT["held"] == list(service_corpus.HELD)
    assert SNAPSHOT["user_names"] == list(service_corpus.USER_NAMES)
    assert SNAPSHOT["rows"] == json.loads(json.dumps(service_corpus.rows()))
    assert sum(len(v) for v in SNAPSHOT["rows"].values()) > 1_500


@pytest.mark.parametrize("mode", MODES)
def test_the_kept_copy_of_main_gives_the_snapshot(mode: str) -> None:
    """The yardstick below is main's code: it returns what main returned for every row."""
    assert _main(mode) == SNAPSHOT["returned"][mode]


@pytest.mark.parametrize("seed", SEEDS)
def test_every_hash_seed_gives_the_same_output(seed: str, seeded: dict[str, Any]) -> None:
    assert seeded[seed] == seeded[SEEDS[0]]
    assert seeded[seed] == {mode: service_corpus.returned(mode) for mode in MODES}


# --- 1. realistic text is as main returned it, but for allowed differences ---

_SQUASH_IGNORED = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\u00ad\ufeff"))


def _squash(text: str) -> str:
    """``text`` with its references, percent escapes and JSON escapes read, the characters a
    fence drops gone and its case folded: the form in which a held value is looked for here, by
    this test's own reader."""
    for _ in range(3):
        text = urllib.parse.unquote(html.unescape(text))
        text = re.sub(r"\\+u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
        text = text.replace("\\/", "/").replace("\\\\", "\\")
    return text.translate(_SQUASH_IGNORED).casefold()


LONG_VALUES = (
    service_corpus.KEY,
    service_corpus.PASSWORD,
    service_corpus.SYMBOLS,
    service_corpus.ACCENTED,
)
FALLBACK = "a pass that falls back to older output is masked by words (PR 2 of step 3)"
CREDENTIAL = "a held credential in a form main did not look for: it showed it (bar 2)"
CUT = "main's cut split a marker (``[REDAC``) or a value it did not mask; the new cut moves back"
SHAPE = (
    "a shape the redactor stops early after a held value: main hid its pieces apart, it is one run"
)
USER_NAME = "a held user name beside an address: the address is masked whole, not left as @host"
CASE = "a held credential of 4 to 7 characters in another case (the owner's rule, bar 2)"
WORD = "a held credential of 4 to 7 characters inside a longer word (the owner's rule, bar 2)"


def _kind(row: Any, main: str, now: str) -> str | None:
    """The kind of difference from main, among those the working definition allows, that
    explains ``now``; None if none does."""
    written = json.dumps(row) if not isinstance(row, str) else row
    if any(shape in written for shape in FALLBACK_SHAPES):
        return FALLBACK
    if re.search(r"\[[A-Z-]*$", main) and not re.search(r"\[[A-Z-]*$", now):
        return CUT
    if len(main) > len(now) and main.startswith(now):
        return CUT
    if "[REDACTED-IP]%[REDACTED]" in main and "%" not in now:
        return SHAPE
    if re.search(r"\[REDACTED\]@[a-z.]+", main) and "]@" not in now:
        return USER_NAME
    seen, kept = _squash(main), _squash(now)
    for value in LONG_VALUES:
        folded = _squash(value)
        if any(
            folded[i : i + 3] in seen and folded[i : i + 3] not in kept
            for i in range(len(folded) - 2)
        ):
            return CREDENTIAL
    for short in service_corpus.SHORT:
        if short in seen and short not in kept:
            return WORD if re.search(rf"\w{short}|{short}\w", seen) else CASE
    return None


# Each kind and the rows of the corpus it explains, per place, with and without held values.
EXPECTED: dict[str, dict[str, int]] = {
    "none/error": {FALLBACK: 18},
    "none/label": {FALLBACK: 2},
    "none/client": {},
    "none/arguments": {FALLBACK: 10},
    "none/short": {FALLBACK: 2},
    "held/error": {FALLBACK: 18, CREDENTIAL: 54, CASE: 68, WORD: 29, USER_NAME: 9, SHAPE: 1},
    "held/label": {FALLBACK: 2, CREDENTIAL: 9, CUT: 10, CASE: 7, WORD: 5, USER_NAME: 1, SHAPE: 1},
    "held/client": {CREDENTIAL: 5, SHAPE: 1, CASE: 1, USER_NAME: 1},
    "held/arguments": {
        FALLBACK: 10,
        CREDENTIAL: 18,
        CUT: 10,
        CASE: 18,
        WORD: 1,
        USER_NAME: 3,
        SHAPE: 2,
    },
}


@pytest.mark.parametrize("mode", MODES)
def test_the_corpus_is_as_main_returned_it_but_for_the_listed_kinds(mode: str) -> None:
    now = service_corpus.returned(mode)
    for place, outputs in SNAPSHOT["returned"][mode].items():
        kinds: Counter[str] = Counter()
        for row, main, new in zip(SNAPSHOT["rows"][place], outputs, now[place], strict=True):
            if new == main:
                continue
            kind = _kind(row, main, new)
            assert kind is not None, (place, row, main, new)
            kinds[kind] += 1
        assert dict(kinds) == EXPECTED[f"{mode}/{place}"], (mode, place)


@pytest.mark.parametrize("mode", MODES)
def test_no_place_shows_what_main_hides_in_the_corpus(mode: str) -> None:
    """For each row: no more than main's own output without its cut, and no more than the same
    with the values 0.4.1 held (the bound the move replaces, #134)."""
    held = service_corpus.held_for(mode)
    now = service_corpus.returned(mode)
    rows = SNAPSHOT["rows"]
    uncut: dict[str, Callable[[HeldSecrets, Any], str]] = {
        "error": main_service.error_text,
        "label": lambda h, r: main_service.held_label(h, r, cut=False),
        "client": lambda h, r: main_service.held_label(h, r, cut=False) or "unknown",
        "arguments": lambda h, r: main_service.activity_arguments(h, r, cut=False),
    }
    for place, make in uncut.items():
        for row, new in zip(rows[place], now[place], strict=True):
            assert not shows_other(new, make(held, row)), (place, row, new)
            assert not shows_other(new, make(held.as_before, row)), (place, row, new)


# --- 2. random texts, and every encoding of a held credential ---

COUNT = 500


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("seed", [101, 102])
def test_random_texts_show_nothing_main_hides(mode: str, seed: int) -> None:
    held = service_corpus.held_for(mode)
    texts = service_corpus.random_texts(seed, COUNT)
    for text in texts:
        error = service._error_result(text, held).content[0]
        assert not shows_other(str(getattr(error, "text", "")), main_service.error_text(held, text))
        assert not shows_other(
            service._held_label(held, text), main_service.held_label(held, text, cut=False)
        )
    for arguments in service_corpus.random_arguments(seed, COUNT):
        assert not shows_other(
            service._activity_arguments(held, arguments),
            main_service.activity_arguments(held, arguments, cut=False),
        )


_SYMBOLS = "S3cr3t&P@ss/word+=2024!"


@pytest.mark.parametrize(
    "text",
    [
        # Main hid the whole for what its cut to 64 characters left, and shows a part of it uncut.
        "jsmith2001:db8::15<S3cr3t%2526P%2540ss%252Fword%252B%253D2024%2521<",
        "YWRtaW4=>Unauthorized,fake-pass-1111<jsmith%"
        + base64.b64encode(base64.b64encode(b"fake-pass-1111")).decode()
        + "%admin\t",
    ],
)
def test_a_label_main_hid_whole_as_cut_is_hidden_whole(text: str) -> None:
    held = HeldSecrets(
        [_SYMBOLS, "fake-pass-1111", "jsmith", "admin"], user_names=["jsmith", "admin"]
    )
    assert main_service.held_label(held, text) == REDACTED
    assert main_service.held_label(held, text, cut=False) != REDACTED
    assert service._held_label(held, text) == REDACTED


def test_the_step_shows_nothing_beside_a_value_that_it_hid_in_main_s_answer() -> None:
    text = (
        "83\u2060596>76452:53645?\U0001f3ac@ZmFrZS1wYXNzLTExMTE=@example.com\r\n"
        "Movies for Everyon\ufe0fe;Admin|YWRtaW(S3cr3t&P@ss/word+=2024!'"
    )
    held = service_corpus.wide_held()
    assert not shows_other(_error_text(held, text), main_service.error_text(held, text))


@pytest.mark.parametrize(
    ("place", "now"),
    [
        ("ZmFrZeKAi2tleS0yMjIyLVh5Wjc4OQ===", "[REDACTED]"),
        (
            "45663?movies<b1Ab9AeA9FBBebdb71C75F8=S3CR3T&P@SS/WORD+=2024!: C97E9FA@",
            "45663?[REDACTED]<[REDACTED] C97E9FA@",
        ),
    ],
)
def test_the_place_of_an_error_hides_what_main_hid_as_it_redacted_first(
    place: str, now: str
) -> None:
    # Main made the place's label before it removed the held values: what that hides beyond the
    # other order (a mark that Base64 or a name leaves) stays hidden.
    with holding(service_corpus.wide_held()):
        assert service._for_place(place) == now
        assert service._for_assistant(place) != now


def test_a_client_can_not_write_the_sign_for_a_text_that_goes_whole() -> None:
    held = service_corpus.wide_held()
    whole = [
        text
        for text in service_corpus.random_texts(201, 600)
        if main_service.error_text(held, text) == REDACTED
    ]
    assert len(whole) > 20
    for text in whole:
        marked = f"{text} {service._WHOLE}"
        if main_service.error_text(held, marked) == REDACTED:
            assert _error_text(held, marked) == REDACTED


WIDE_SEEDS = (201, 202, 203)
WIDE_COUNT = 600


def _error_text(held: HeldSecrets, message: str) -> str:
    return str(getattr(service._error_result(message, held).content[0], "text", ""))


def _place_of(error: ValidationError, held: HeldSecrets) -> str:
    message = service._validation_message(error, held)
    return message.removeprefix("invalid arguments: ").removesuffix(
        ": Extra inputs are not permitted"
    )


def _answers(place: str, held: HeldSecrets, row: Any) -> tuple[str, str, str]:
    """What ``place`` returns for ``row``, what main's code returned for it (with the cut and the
    bound on how far it read taken out, and the last step it had), and the same with the values
    0.4.1 held and no last step."""
    if place == "error":
        new = _error_text(held, row)
        main: Callable[[HeldSecrets], str] = lambda h: main_service.error_text(h, row)  # noqa: E731
    elif place == "label":
        new = service._held_label(held, row)
        main = lambda h: main_service.held_label(h, row, cut=False)  # noqa: E731
    elif place == "client":
        new = service._client_name(service_corpus.client_context(row), held)
        main = lambda h: main_service.held_label(h, row, cut=False) or "unknown"  # noqa: E731
    elif place == "name in an error":
        new = service._error_label(held, row)
        main = lambda h: main_service.held_label(h, row, cut=False)  # noqa: E731
    elif place == "place of a validation error":
        # Main made the label with no value held and removed them from the whole message.
        new = _place_of(_invalid(row), held)
        main = lambda h: main_service.error_text(  # noqa: E731
            h, main_service.label(row, cut=False)
        )
    else:
        new = service._activity_arguments(held, row)
        main = lambda h: main_service.activity_arguments(h, row, cut=False)  # noqa: E731
    with unstepped():
        before = main(held.as_before)
    return new, main(held), before


WIDE_PLACES = (
    "error",
    "label",
    "client",
    "name in an error",
    "place of a validation error",
    "arguments",
)


@pytest.mark.parametrize("place", WIDE_PLACES)
@pytest.mark.parametrize("seed", WIDE_SEEDS)
def test_texts_with_held_values_written_again_show_nothing_main_hides(
    place: str, seed: int
) -> None:
    """The random texts hold each held value as :func:`service_corpus.written` writes it: in
    Base64, glued to an address, as JSON inside JSON, between tabs, and a password with every
    character a written form changes, and a key with an invisible character in it. Where main's
    answer hid more than this shows, main hid the text whole (``[REDACTED]``) or a piece of it
    that its own forms hid, and so must this."""
    held = service_corpus.wide_held()
    if place == "arguments":
        rows: list[Any] = list(service_corpus.random_arguments(seed, WIDE_COUNT))
        rows += [{"q": text} for text in service_corpus.WIDE_FOUND]
    else:
        rows = [t for t in service_corpus.random_texts(seed, WIDE_COUNT) if t]
        rows += service_corpus.WIDE_FOUND
    for row in rows:
        new, main, before = _answers(place, held, row)
        assert not shows_other(new, main), (place, row, new, main)
        assert not shows_other(new, before), (place, row, new, before)


@pytest.mark.parametrize("place", WIDE_PLACES)
def test_each_held_value_written_again_shows_nothing_main_hides(place: str) -> None:
    """Every held value, user names alone included, in each form that follows from writing it
    again, alone and after an address and a Base64 form of the password (the texts the random
    ones found), in every place."""
    held = service_corpus.wide_held()
    glue = "base64@example.com"
    for value in service_corpus.WIDE_HELD:
        for form in service_corpus.written(value):
            for text in (form, f"{glue} {form}", f"{form} {glue}", f"it said {form}\tand ended"):
                row: Any = {"q": text} if place == "arguments" else text
                new, main, before = _answers(place, held, row)
                assert not shows_other(new, main), (place, text, new, main)
                assert not shows_other(new, before), (place, text, new, before)


def _values() -> list[str]:
    """The credentials: a value held only as a user name keeps main's matching until the
    per-service toggle lands (the owner's rule on #333)."""
    return [v for v in service_corpus.HELD if v not in service_corpus.USER_NAMES]


@pytest.mark.parametrize("value", _values())
def test_a_held_credential_in_every_encoding_shows_in_no_place(value: str) -> None:
    held = service_corpus.held_for("held")
    for form in encoded(value):
        text = f"it said {form} and ended"
        error = service._error_result(f"plex_sessions: bad value {form}", held).content[0]
        shown = {
            "error": str(getattr(error, "text", "")),
            "label": service._held_label(held, text),
            "client": service._client_name(service_corpus.client_context(text), held),
            "arguments": service._activity_arguments(held, {"q": text, form: 1}),
        }
        for place, masked in shown.items():
            if place == "arguments" and "\\" in form:
                # Activity's text is the arguments as JSON, so a backslash in a value is written
                # twice there: a value written as JSON escapes is escaped again. Main shows it,
                # and so does the masker: it shows no more than main does.
                main = main_service.activity_arguments(held, {"q": text, form: 1}, cut=False)
                assert not shows_other(masked, main), (form, masked)
                continue
            assert form not in masked, (place, form, masked)
            assert REDACTED in masked, (place, form, masked)


# --- 3. line breaks and cuts ---

_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/app/sync.py", line 3, in go\n'
    f"    raise ValueError('bad token {service_corpus.KEY}')\n"
    f"ValueError: bad token {service_corpus.KEY}\r\n"
    "Request to nas.example.net failed at 192.0.2.15\n"
    "X-Plex-Token:abc123def456\r\n"
)


def test_an_error_keeps_its_line_breaks_as_main_does() -> None:
    held = HeldSecrets([service_corpus.KEY])
    error = service._error_result(_TRACEBACK, held).content[0]
    shown = str(getattr(error, "text", ""))
    assert shown == main_service.error_text(held, _TRACEBACK)
    assert shown.count("\n") == _TRACEBACK.count("\n")
    assert "\r\n" in shown
    assert service_corpus.KEY not in shown
    assert "X-Plex-Token: [REDACTED]\r\n" in shown


def test_a_label_and_an_activity_entry_stay_on_one_line() -> None:
    held = service_corpus.held_for("held")
    assert "\n" not in service._held_label(held, _TRACEBACK)
    assert "\n" not in service._activity_arguments(held, {"q": _TRACEBACK})


def _marks_whole(text: str) -> bool:
    """Whether every ``[`` of ``text`` starts a whole marker of the masker."""
    return "[" not in re.sub("|".join(re.escape(mark) for mark in MARKERS), "", text)


@pytest.mark.parametrize("form", [service_corpus.KEY, "192.0.2.15", "jane@example.com"])
def test_a_label_is_cut_before_a_marker_it_would_split(form: str) -> None:
    held = service_corpus.held_for("held")
    for start in range(service.MAX_LABEL_LENGTH - 25, service.MAX_LABEL_LENGTH + 2):
        label = service._held_label(held, "w" * start + form + " end")
        assert len(label) <= service.MAX_LABEL_LENGTH
        assert _marks_whole(label), (start, label)
        assert form[:6] not in label, (start, label)


@pytest.mark.parametrize("form", [service_corpus.KEY, "192.0.2.15", "jane@example.com"])
def test_an_activity_entry_is_cut_before_a_marker_it_would_split(form: str) -> None:
    held = service_corpus.held_for("held")
    for start in range(service.MAX_ACTIVITY_ARGUMENTS - 40, service.MAX_ACTIVITY_ARGUMENTS):
        shown = service._activity_arguments(held, {"q": "w" * start + " " + form + " end"})
        assert len(shown) <= service.MAX_ACTIVITY_ARGUMENTS
        assert _marks_whole(shown), (start, shown[-40:])
        assert form[:6] not in shown, (start, shown[-40:])


def test_main_split_a_marker_where_the_new_cut_does_not() -> None:
    held = service_corpus.held_for("held")
    text = "w" * 60 + service_corpus.KEY
    assert service._held_label(held, text) == "w" * 60
    assert main_service.held_label(held, text) == "w" * 60 + "[RED"


# --- 4. autobrr keeps its errors; Tdarr and Docker have moved ---


@pytest.mark.parametrize("kind", ["autobrr"])
@pytest.mark.parametrize("mode", MODES)
def test_the_errors_of_the_kinds_not_yet_moved_are_main_s_byte_for_byte(
    kind: str, mode: str
) -> None:
    held = service_corpus.held_for(mode)
    for row, main in zip(
        SNAPSHOT["rows"]["error"], SNAPSHOT["returned"][mode]["error"], strict=True
    ):
        error = service._error_result(row, held, kind).content[0]
        assert getattr(error, "text", None) == main, row


def test_the_error_of_a_kind_that_has_moved_is_the_masker_s() -> None:
    held = service_corpus.held_for("none")
    text = "radarr_queue: radarr instance 'Bearer abcdef123!2001:db8::1': unreachable"
    old = service._error_result(text, held, "autobrr").content[0]
    new = service._error_result(text, held, "radarr").content[0]
    assert getattr(old, "text", None) == main_service.error_text(held, text)
    assert getattr(new, "text", None) != getattr(old, "text", None)


def test_the_errors_and_validation_labels_of_tdarr_are_the_masker_s() -> None:
    held = service_corpus.held_for("held")
    text = "radarr_queue: radarr instance 'Bearer abcdef123!2001:db8::1': unreachable"
    assert service._error_result(text, held, "tdarr") == service._error_result(text, held, "radarr")
    error = _invalid("Bearer abcdef123!2001:db8::1")
    assert service._validation_message(error, held).startswith("invalid arguments: ")


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    limit: int = 1


def _invalid(key: str) -> ValidationError:
    try:
        _Arguments.model_validate({key: 1})
    except ValidationError as error:
        return error
    raise AssertionError("valid")


def test_a_validation_error_names_its_place_as_the_masker_masks_it() -> None:
    """The place is MCParr's text about what the client sent, masked the same for every kind
    (the kinds not yet moved keep the redactor for the service's text only)."""
    held = service_corpus.held_for("held")
    error = _invalid("Bearer abcdef123!2001:db8::1")
    assert service._validation_message(error, held).startswith(
        "invalid arguments: Bearer [REDACTED]: "
    )


_WHOLE = "userFake%26Key%3c1%3e@example.com"  # main hid this whole, with the key held


def test_an_error_hidden_whole_keeps_the_masked_name_of_its_tool_and_a_cause_mcparr_wrote() -> None:
    # A held value can be a part of the tool's name (``radarr``): the name is masked as any is.
    held = HeldSecrets(["Fake&Key<1>", "radarr"])
    message = f"radarr_queue: {_WHOLE}"
    assert main_service.error_text(held, message) == REDACTED

    def shown(kind: str | None, cause: str | None, tool: str | None = "radarr_queue") -> str:
        result = service._error_result(message, held, kind, tool=tool, cause=cause)
        return str(getattr(result.content[0], "text", ""))

    # The cause is kept where MCParr wrote it, and the marker stands where text of an app is.
    assert shown("radarr", None) == f"{REDACTED}_queue: {REDACTED}"
    assert shown("radarr", "timed out") == f"{REDACTED}_queue: timed out"
    # No tool given, or a kind not yet moved: main's answer, the marker alone.
    assert shown("radarr", None, tool=None) == REDACTED
    assert shown("autobrr", "timed out") == REDACTED
    assert shown(None, None, tool=None) == REDACTED


def test_the_kinds_not_yet_moved_are_kinds() -> None:
    kinds = {spec.service for spec in _registered_tools()}
    assert kinds >= service._REDACTOR_KINDS


def _registered_tools() -> list[Any]:
    return [tool for kind in KINDS.values() for tool in kind.tools]


# --- 5. the assistant's text and the record's are masked apart ---


@pytest.fixture
def held() -> HeldSecrets:
    return service_corpus.held_for("held")


def test_the_assistant_s_text_is_masked_by_its_own_function(
    monkeypatch: pytest.MonkeyPatch, held: HeldSecrets
) -> None:
    monkeypatch.setattr(service, "_for_assistant", lambda text, **_: "<assistant>")
    assert getattr(service._error_result("failed", held).content[0], "text", None) == "<assistant>"
    assert service._error_label(held, "a name") == "<assistant>"
    assert service._validation_message(_invalid("x"), held).count("<assistant>") == 1
    # The records are not the assistant's.
    assert service._held_label(held, "a name") == "a name"
    assert service._activity_arguments(held, {"q": "a name"}) == '{"q": "a name"}'
    assert service._client_name(service_corpus.client_context("a client"), held) == "a client"


def test_the_record_s_text_is_masked_by_its_own_function(
    monkeypatch: pytest.MonkeyPatch, held: HeldSecrets
) -> None:
    monkeypatch.setattr(service, "_for_record", lambda text, **_: "<record>")
    assert service._held_label(held, "a name") == "<record>"
    assert service._activity_arguments(held, {"q": "a name"}) == "<record>"
    assert service._client_name(service_corpus.client_context("a client"), held) == "<record>"
    # The assistant's are not the record's.
    assert getattr(service._error_result("failed", held).content[0], "text", None) == "failed"
    assert service._error_label(held, "a name") == "a name"


def test_each_call_of_the_masker_is_given_the_text_as_it_came(
    monkeypatch: pytest.MonkeyPatch, held: HeldSecrets
) -> None:
    """No text is masked once and the result masked again for the other reader."""
    given: list[str] = []
    real = masker.mask_text_found

    def spy(text: str, **kwargs: Any) -> tuple[str | None, bool]:
        given.append(text)
        return real(text, **kwargs)

    monkeypatch.setattr(service, "mask_text_found", spy)
    name = f"no_such_tool {service_corpus.KEY}"
    service._held_label(held, name)
    service._error_label(held, name)
    service._error_result(f"no tool named {name!r}", held)
    service._activity_arguments(held, {"q": name})
    assert given == [
        name,
        name,
        f"no tool named {name!r}",
        service._arguments_text({"q": name}),
    ]
    assert not any(REDACTED in text for text in given)


# --- 6. the cost ---

_TITLES = (
    "The Lost Harbor (2021)",
    "no enabled instance named 'movies'",
    "radarr_queue: radarr instance 'movies': request failed (HTTP 502)",
    "Request to http://indexer.example.net/api failed: connection refused (HTTP 503) at 192.0.2.15",
    "Unable to import: no files found at /data/media/Movies/Example (2019)",
)
_FIVE = [*service_corpus.HELD[:3], "S3cr3t&P@ss/word+=2024!", "fk-apikey-8Qw2LmZp7XtR4vWc"]


def _timed(call: Callable[[HeldSecrets, str], object], values: list[str] = _FIVE) -> float:
    held = HeldSecrets(values)  # a held set starts cold, as after a reload
    start = time.perf_counter()
    for n in range(1_500):
        call(held, f"{_TITLES[n % len(_TITLES)]} {n}")
    return time.perf_counter() - start


@pytest.mark.timing
@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            lambda h, t: main_service.error_text(h, t),
            lambda h, t: service._error_result(t, h),
        ),
        (
            lambda h, t: main_service.held_label(h, t),
            lambda h, t: service._held_label(h, t),
        ),
        (
            lambda h, t: main_service.activity_arguments(h, {"instance": "movies", "q": t}),
            lambda h, t: service._activity_arguments(h, {"instance": "movies", "q": t}),
        ),
    ],
    ids=["error", "label", "arguments"],
)
@pytest.mark.parametrize("values", [_FIVE, []], ids=["5 held values", "nothing held"])
def test_1500_calls_cost_at_most_twice_main_when_no_text_holds_a_value(
    old: Callable[[HeldSecrets, str], object],
    new: Callable[[HeldSecrets, str], object],
    values: list[str],
) -> None:
    # What is added is the same for every text: 0.01 ms a call here, and 0.05 on GitHub's machines,
    # where it was 1.6 times. In turns, so a busy moment of the machine meets both.
    before = after = math.inf
    for _ in range(8):
        before, after = min(before, _timed(old, values)), min(after, _timed(new, values))
        if after <= 2 * before:
            break
    assert after <= 2 * before, (before, after)


def _timed_with_a_hit(call: Callable[[HeldSecrets, str], object]) -> float:
    held = HeldSecrets(_FIVE)
    start = time.perf_counter()
    for n in range(1_500):
        call(held, f"Login failed for {_FIVE[0]} at 192.0.2.15 try {n}")
    return time.perf_counter() - start


@pytest.mark.timing
@pytest.mark.parametrize(
    ("old", "new"),
    [
        (lambda h, t: main_service.error_text(h, t), lambda h, t: service._error_result(t, h)),
        (lambda h, t: main_service.held_label(h, t), lambda h, t: service._held_label(h, t)),
        (
            lambda h, t: main_service.activity_arguments(h, {"instance": "movies", "q": t}),
            lambda h, t: service._activity_arguments(h, {"instance": "movies", "q": t}),
        ),
    ],
    ids=["error", "label", "arguments"],
)
def test_1500_calls_whose_text_holds_a_held_value_cost_at_most_8_times_main(
    old: Callable[[HeldSecrets, str], object], new: Callable[[HeldSecrets, str], object]
) -> None:
    """Measured at 5.7 (error), 5.6 (label) and 4.7 (arguments), or 0.2 to 0.3 ms a call: the
    masker reads the text with its values marked and with nothing marked, and main's order is laid
    over the answer as a bound. The bar is above that, so that the cost cannot grow unseen."""
    before = min(_timed_with_a_hit(old) for _ in range(4))
    after = min(_timed_with_a_hit(new) for _ in range(4))
    assert after <= 8 * before, (before, after)


@pytest.mark.timing
def test_a_long_text_is_read_whole_where_it_could_show_a_value_and_cut_where_it_cannot() -> None:
    held = service_corpus.held_for("held")
    text = "word " * 400_000 + service_corpus.KEY
    start = time.perf_counter()
    shown = service._activity_arguments(held, {"q": text})
    error = service._error_result(text, held).content[0]
    assert time.perf_counter() - start < 5
    assert service_corpus.KEY not in shown
    assert service_corpus.KEY not in str(getattr(error, "text", ""))
    assert len(shown) <= service.MAX_ACTIVITY_ARGUMENTS


def test_the_user_name_found_in_a_label_or_an_error_is_noted() -> None:
    for make in (
        lambda h: service._held_label(h, "jsmith"),
        lambda h: service._error_result("no instance 'admin'", h),
        lambda h: service._activity_arguments(h, {"q": "jsmith"}),
    ):
        held = service_corpus.held_for("held")
        make(held)
        assert held.seen, make
        assert held.seen <= set(service_corpus.USER_NAMES)


def test_nothing_held_masks_as_the_redactor_does_on_realistic_text() -> None:
    with holding(HeldSecrets(())):
        for row in service_corpus.errors():
            if any(shape in row for shape in FALLBACK_SHAPES):
                continue
            assert getattr(
                service._error_result(row).content[0], "text", None
            ) == main_service.error_text(None, row)


@pytest.mark.parametrize("dropped", ["\u200b", "\u00ad", "\u2060"])
def test_a_user_name_after_a_character_the_fence_drops_is_masked_as_main_masks_it(
    dropped: str,
) -> None:
    """The label is masked as the client wrote it and cleaned after: the character the fence
    drops still ends the word before the name, so a short user name is one whole word."""
    held = service_corpus.held_for("held")
    text = f"S3cr3{dropped}admin<and{dropped}jsmith"
    shown = service._held_label(held, text)
    assert shown == main_service.held_label(held, text)
    assert "admin" not in shown
    assert "jsmith" not in shown


def test_the_front_of_a_held_value_never_shows_in_the_place_of_a_validation_error() -> None:
    """Main cut each part of the place at 64 characters before any masking, which left the front
    of a value showing (``fake-apik``). Masked whole and cut after, none shows, for every kind."""
    held = service_corpus.held_for("held")
    for padding in range(50, 64):
        error = _invalid("w" * padding + service_corpus.KEY)
        shown = service._validation_message(error, held)
        assert "fake" not in shown, (padding, shown)
        assert shown.startswith("invalid arguments: ")
    assert "wfake" in main_service.label("w" * 60 + service_corpus.KEY)


@pytest.mark.parametrize("index", range(len(service_corpus.FOUND_TEXTS)))
def test_a_text_where_the_masker_alone_showed_what_main_hid_is_masked_as_main_masks_it(
    index: int,
) -> None:
    held = service_corpus.held_for("held")
    text = service_corpus.FOUND_TEXTS[index]
    error = service._error_result(text, held).content[0]
    shown = str(getattr(error, "text", ""))
    assert not shows_other(shown, main_service.error_text(held, text))
    assert not shows_other(
        service._held_label(held, text), main_service.held_label(held, text, cut=False)
    )
    arguments = {"q": text}
    assert not shows_other(
        service._activity_arguments(held, arguments),
        main_service.activity_arguments(held, arguments, cut=False),
    )


@pytest.mark.parametrize("index", range(len(service_corpus.FOUND_ARGUMENTS)))
def test_arguments_where_the_masker_alone_showed_what_main_hid_are_masked_as_main_masks_them(
    index: int,
) -> None:
    held = service_corpus.held_for("held")
    arguments = service_corpus.FOUND_ARGUMENTS[index]
    assert not shows_other(
        service._activity_arguments(held, arguments),
        main_service.activity_arguments(held, arguments, cut=False),
    )


def test_a_held_value_in_nfd_references_after_invisible_characters_shows_nothing_of_itself() -> (
    None
):
    held = HeldSecrets(["caf\u00e9-pass-0001"])
    nfd = unicodedata.normalize("NFD", "caf\u00e9-pass-0001")
    references = "".join(f"&#{ord(c)};" for c in nfd)
    for padding in (0, 55, 61, 63, 64, 70):
        text = "\u200b" * 10_000 + "x" * padding + references + " tail"
        label = service._held_label(held, text)
        assert "pass" not in label, (padding, label)
        assert "&#" not in label, (padding, label)


_STEP_ROWS = (
    "x fake-apikey-0000-AbC123 user:hunter2x!tail@192.0.2.1 end",
    "password=a&b then Tr0ub4dor&3x",
    "key fake-apikey-0000-AbC123 user:hunter2x@localhost app:hunter2x@postgres:5432",
)


@pytest.mark.parametrize("text", _STEP_ROWS)
def test_the_bound_is_made_without_the_last_step_and_the_step_goes_over_its_answer(
    text: str,
) -> None:
    """#379: a text with a held value and a shape the last step widens is masked as main masks
    it, the step included, in an error and in a label, and a cut (Activity) falls where it falls
    without the step, so no cut leaves the front of a password that the step hides."""
    held = HeldSecrets(["fake-apikey-0000-AbC123", "Tr0ub4dor&3x"])
    with holding(held):
        assert service._masked(text, lines=True) == main_service.error_text(held, text)
        for limit in range(1, len(text)):
            cut = service._masked(text, lines=True, max_length=limit)
            assert "hunter2x" not in cut, (limit, cut)
            assert "a&b" not in cut, (limit, cut)


_CUT_HELD = ["hunter2x", "S3cr3t", "Tr0ub4dor", "&knwP", "knwP", "a&b!c"]


@pytest.mark.parametrize("held_on", [False, True])
def test_a_cut_after_the_step_shows_nothing_main_hides(held_on: bool) -> None:
    """#379: a long login first, then words, then a piece a pick masks, around the cut of a label
    (64) and of Activity (2,000). The masker's picks are made on the whole text and the step
    comes before the cut, so what the cut reaches is what the redactor's answer to the whole
    text hides too: nothing shown that it hides, and no held value more often."""
    from safety import oracle_kinds  # the cut texts of the last step's own tests

    held = HeldSecrets(_CUT_HELD) if held_on else HeldSecrets([])
    for text in oracle_kinds.cut_texts(7, 150):
        whole = redact(clean_text(held.scrub(text)))
        for limit in (64, 300, 2000):
            with holding(held):
                new = service._masked(text, lines=False, max_length=limit)
            assert not shows_other(new, whole), (limit, text, new, whole)
            for value in _CUT_HELD:
                assert new.count(value) <= whole.count(value), (limit, text, new)


@pytest.mark.parametrize("lines", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "irc.example.net:hun$ter@2001:db8::1",
        "password=Tr0ub4dor&b irc.example.net:hun$ter@2001:db8::1",
    ],
)
def test_the_bound_of_main_is_made_with_no_last_step(text: str, lines: bool) -> None:
    """#379: ``_before`` is the answer main's order gives, which the picks compare with: made with
    the step on, it hides more than main's picks did, and the whole text goes (``[REDACTED]`` and
    nothing else) where main, and this, give the login its marker."""
    from safety import oracle_kinds

    held = HeldSecrets(oracle_kinds.HELD, user_names=["jsmith"])
    with holding(held):
        shown = service._masked(text, lines=lines)
    assert shown == main_service.error_text(held, text)
    assert shown.endswith("[REDACTED]:[REDACTED-EMAIL]")
