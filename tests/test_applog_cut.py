"""A record is cut once, says so once, and is never lost to the cut (#333).

The log keeps a record's masked text up to 65,536 characters (``LOG_MAX_LENGTH``), or up to where
the redactor stops reading it, whichever is first, and ends it with ``…[truncated]``. The redactor
reads 65,536 characters of the text with each held value counted as a mark of 14 characters, and
a mark is never split. Where the record is cut, no marker is split and the redactor's own notice
is not written. The yardstick for what must stay hidden is the redactor's own answer
(``redact_for_log``), for what a record may lose, only a cut: it is never written whole as
``[REDACTED]`` for lying across the limit.
"""

from __future__ import annotations

import base64

import pytest
from held_log import redact_for_log
from test_applog_masker import KEY, PASSWORD

from mcparr.safety import masker as masker_module
from mcparr.safety import redact
from mcparr.safety.masker import LOG_MAX_LENGTH, mask_for_log
from mcparr.safety.redact import HeldSecrets, redact_strict_outputs
from mcparr.safety.redact import redact as redact_text

NOTICE = "…[truncated]"
MARK_LENGTH = 14  # a held value's mark, in the text the redactor cuts (HELD_MARK)


@pytest.fixture(autouse=True)
def _held() -> None:
    redact.hold_for_process(HeldSecrets([KEY, PASSWORD, "hunter2x"]))


def model(text: str) -> str:
    """What the log must write for ``text`` (filler, one ``KEY`` and filler after it), worked out
    from the rule alone: the redactor reads 65,536 characters with the key counted as 14, a mark
    it cuts is kept whole; the masked text is cut at 65,536, before a marker it would split."""
    start = text.index(KEY)
    end = start + len(KEY)
    reach = 65536
    if start < reach < start + MARK_LENGTH:
        reach = start + MARK_LENGTH
    read = start + MARK_LENGTH
    after = text[end : end + max(0, reach - read)]
    body = text[:start] + "[REDACTED]" + after
    cut = len(text) > end + len(after)
    if len(body) > LOG_MAX_LENGTH:
        body, cut = body[: start if start < LOG_MAX_LENGTH < start + 10 else LOG_MAX_LENGTH], True
    if cut:  # and without the word the cut is in
        body = body[: body.rindex(" ") + 1]
    return body + (NOTICE if cut else "")


@pytest.mark.parametrize(
    "pad",
    [
        65400,
        65468,
        65480,
        65500,
        65520,
        65524,
        65526,
        65528,
        65530,
        65532,
        65534,
        65536,
        65540,
        65600,
    ],
)
def test_a_key_across_the_limit_gives_one_cut_and_one_notice_whatever_the_pad(pad: int) -> None:
    text = "a " * (pad // 2) + KEY + " b" * 40000
    assert mask_for_log(text) == model(text)


def test_the_limit_is_the_documented_one() -> None:
    assert LOG_MAX_LENGTH == 65536


def test_a_marker_that_the_cut_would_split_is_left_out_whole() -> None:
    # Each ``1.2.3.4 `` is ``[REDACTED-IP] ``, 14 characters: 4,681 of them are 65,534, and the
    # next marker would end at 65,548.
    assert mask_for_log("1.2.3.4 " * 20000) == "[REDACTED-IP] " * 4681 + NOTICE


def test_the_cut_falls_at_the_limit_in_plain_text_after_markers() -> None:
    head = "[REDACTED-IP] " * 4000  # 56,000 characters
    out = mask_for_log("1.2.3.4 " * 4000 + "ab " * 30000)
    assert out == head + "ab " * ((LOG_MAX_LENGTH - len(head)) // 3) + NOTICE
    assert LOG_MAX_LENGTH - 3 < len(out) - len(NOTICE) <= LOG_MAX_LENGTH


def test_the_last_step_shortens_the_text_and_the_cut_falls_where_it_does_without_it() -> None:
    # ``svc:hun#ter2x@192.0.2.7`` is ``svc:hun#[REDACTED-EMAIL]`` (25 characters with the space)
    # and the last step takes the ``hun#`` into the marker (21). The cut of the text without the
    # step falls after 2,621 whole units and 8 characters of the next, before its marker (65,533):
    # that is where the stepped text ends, and no unit beyond it shows.
    unit = "svc:hun#ter2x@192.0.2.7 "
    out = mask_for_log(unit * 5000)
    stepped = "svc:[REDACTED-EMAIL] "
    reached = out.removesuffix(NOTICE)
    assert reached.startswith(stepped * 2000)
    assert "hun#" not in out
    assert len(reached) < LOG_MAX_LENGTH
    assert reached == stepped * (len(reached) // len(stepped)) + stepped[: len(reached) % 21]


def test_the_notice_of_the_redactor_is_never_written_nor_cut_through() -> None:
    for pad in range(65460, 65520, 4):
        out = mask_for_log("a " * (pad // 2) + KEY + " b" * 40000)
        assert out.count("…[tr") == 1
        assert out.endswith(NOTICE)
        assert "before redaction" not in out


FORMS = {
    "plain": KEY,
    "upper": KEY.upper(),
    "html": KEY.replace("-", "&#45;"),
    "percent": KEY.replace("-", "%2D"),
    "zero width": "fk-apikey-8Qw2\u200bLmZp7XtR4vWc",
    "unicode escape": KEY.replace("-", "\\u002d"),
    "base64": base64.b64encode(KEY.encode()).decode(),
    "login, IPv4": f"svc:{PASSWORD}@192.0.2.5",
    "login, IPv6": f"svc:{PASSWORD}@[2001:db8::5]",
    "login with the key, IPv4": f"svc:{KEY}@192.0.2.5",
    "login with the key, IPv6": f"svc:{KEY}@[2001:db8::5]",
    "header": f"X-Api-Key: {KEY}",
    "url": f"http://svc.example/api?apikey={KEY}&x=1",
}
# The pads that failed at 17011d3 (a record of 70,000 characters), and some around them.
PADS = [65400, 65500, 65509, 65512, 65517, 65530, 65536]


@pytest.mark.parametrize("pad", PADS)
@pytest.mark.parametrize("form", list(FORMS))
def test_no_form_across_the_limit_loses_the_record_or_shows(form: str, pad: int) -> None:
    text = "queue " * (pad // 6) + " " * (pad % 6) + FORMS[form] + " queue" * 3000
    out = mask_for_log(text)
    whole = redact_for_log(text) == "[REDACTED]"
    if not whole:
        assert len(out) > 65000
    for secret in (KEY, KEY.upper(), PASSWORD, FORMS["base64"], "8Qw2LmZp"):
        assert secret not in out
    for start in range(0, len(PASSWORD) - 5):
        assert PASSWORD[start : start + 6] not in out
    assert out.count("…[tr") <= 1
    assert "before redaction" not in out
    assert len(out) <= LOG_MAX_LENGTH + len(NOTICE)
    assert out.endswith(NOTICE) or len(text) <= LOG_MAX_LENGTH or out.endswith("[REDACTED]")


TOKEN = "HpFr7FGG1YwQ4D55DwKU6JUD"
LINES = (
    "GET /api/v3/series 200 in 12 ms\n",
    "worker 3 finished job 8841: ok; ",
    "a b c d e f ",
)


@pytest.mark.parametrize("line", LINES)
@pytest.mark.parametrize("over", range(-2, 8))
def test_a_secret_that_ends_at_the_limit_costs_the_record_its_end_only(
    line: str, over: int
) -> None:
    # What is left of the secret at the cut can be laid over the record in two places, so the
    # record is cut before it. With a held value too, as only then the outputs are laid over it.
    last = f'{{"token":"{TOKEN}"}}'
    text = (line * (67000 // len(line)))[: 65536 + over - len(last)] + last + line * 40
    text = text[:30000] + f"?k={KEY} " + text[30000 + len(f"?k={KEY} ") :]
    out = mask_for_log(text)
    assert 65300 < len(out) <= 65536 + len(NOTICE)
    assert out.endswith(NOTICE)
    assert out.count(NOTICE) == 1
    assert "?k=[REDACTED] " in out
    assert KEY[:4] not in out
    assert not any(TOKEN[at : at + 3] in out for at in range(len(TOKEN) - 2))


SHAPES = (
    '{"token":"%s"}',
    "{'token': '%s'}",
    'password="%s"',
    "token=%s",
    "api_key: %s",
    "Authorization: Bearer %s",
    "https://u:%s@h.example/x",
)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("keys", [0, 3])
def test_no_piece_of_a_secret_shows_where_the_cut_takes_what_tells_it(
    shape: str, keys: int
) -> None:
    # A closing quote or an "@" behind the cut is what the passes know the secret by.
    secret = shape % TOKEN
    filler = "a b c d e f "
    for inside in range(4, len(secret), 5):
        text = f"{KEY} " * keys + filler * 6000
        text = text[: 65536 - inside + keys * (len(KEY) - MARK_LENGTH)] + secret + filler * 90
        out = mask_for_log(text)
        assert not any(TOKEN[at : at + 4] in out for at in range(len(TOKEN) - 3)), inside
        assert len(out) > 50000
        # A header's marker takes in the rest of its line, the notice too.
        assert out.endswith((NOTICE, "Authorization: [REDACTED]"))


def test_of_a_long_last_word_only_its_end_goes_and_no_marker_is_split() -> None:
    drop = masker_module._without_last_word
    size = masker_module._LAST_WORD
    assert drop("ab cd") == "ab "
    assert drop("ab ") == "ab "
    assert drop("ab\ncd") == "ab\n"
    assert drop("abcd") == ""
    assert drop("x" * (size + 50)) == "x" * 50
    for at in range(1, 10):
        # The place falls inside the marker, so the marker goes whole.
        assert drop("x" * 40 + "[REDACTED]" + "y" * (size - 10 + at)) == "x" * 40
    assert drop("x" * 40 + "[REDACTED]" + "y" * size) == "x" * 40 + "[REDACTED]"
    assert drop("x" * 40 + "[REDACTED]" + "y" * (size - 10)) == "x" * 40


def test_a_long_record_that_cannot_be_written_as_it_is_cut_is_written_shorter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = masker_module.masked_whole
    asked: list[int] = []

    def gives_up_on_long(text: str, *args: object, **kw: object) -> object:
        asked.append(len(text))
        return (None, []) if len(text) > LOG_MAX_LENGTH else real(text, *args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(masker_module, "masked_whole", gives_up_on_long)
    # The shorter part would end inside the key, which is hidden with it.
    pad = "ab " * (masker_module._SHORTER // 3 - 4)
    out = mask_for_log(pad + KEY + " cd" * 9000)
    assert out == pad + NOTICE
    assert len(asked) == 2
    # Nor inside a held value with spaces, of which the last word alone would go.
    redact.hold_for_process(HeldSecrets(["correct horse battery"]))
    pad = pad + "ab "
    out = mask_for_log(pad + "correct horse battery" + " cd" * 9000)
    assert out == pad + NOTICE
    monkeypatch.setattr(masker_module, "masked_whole", lambda *a, **k: (None, []))
    assert mask_for_log(pad * 2) == "[REDACTED]"


def test_a_cut_text_that_can_be_read_as_showing_the_secret_is_cut_before_it() -> None:
    # A marker at the cut could stand for fewer characters than were hidden there.
    mark = ("[REDACTED]",)
    cut = "…[truncated before redaction]"
    assert masker_module._written_over("ab " + "x" * 12, [(5, 9, mark)], 9) == f"ab xx{cut}"
    # One with text after it stands for all of them.
    assert masker_module._written_over("ab secret cd ef", [(3, 9, mark)], 12) == (
        f"ab [REDACTED] cd{cut}"
    )


def test_a_notice_that_a_marker_took_the_first_words_of_is_read_as_a_cut() -> None:
    from mcparr.safety.masker import _laid

    text = "abc " * 5 + "X-Api-Key: secret" + " word" * 20
    reach: list[int] = []
    shown = "abc " * 5 + "X-Api-Key: [REDACTED] before redaction]"
    assert _laid(text, shown, reach=reach) is not None
    assert reach


def test_a_cut_inside_a_marker_of_the_redactors_answer_is_read_as_far_as_the_marker() -> None:
    from mcparr.safety.masker import _laid

    text = "abc" * 10 + "secret" + "xyz" * 10
    # ``[REDAC`` is a marker the redactor's cut split: nothing is known past its start.
    reach: list[int] = []
    assert _laid(text, "abc" * 10 + "[REDAC…[truncated before redaction]", reach=reach) == []
    assert reach == [30]


# --- the rules of ``_for_log`` --------------------------------------------------------------------


def test_a_record_the_masker_gives_up_on_is_written_whole_never_as_it_came(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(masker_module, "masked_whole", lambda *a, **k: (None, []))
    assert mask_for_log(f"refused with {KEY}") == "[REDACTED]"


def test_a_record_that_the_comparison_with_the_redactor_cannot_lay_is_written_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Where the redactor's answer differs from the masker's and cannot be laid over the line, what
    # shows is not known: the record is written whole, not as the masker gave it.
    text = f"refused with {KEY}"
    assert mask_for_log(text) == "refused with [REDACTED]"
    answer = "refused with [REDACTED] and more"
    real = masker_module._as_much_as_redact

    def cannot_lay(line: str, masked: str, outputs: tuple[str, ...], **kw: bool) -> str | None:
        return None if outputs == (answer,) else real(line, masked, outputs, **kw)

    real_redact = redact_text
    runs: list[str] = []

    def redact_again(t: str) -> str:
        # The masker's own run is the first; the log's comparison is the second.
        runs.append(t)
        return real_redact(t) if len(runs) == 1 else answer

    monkeypatch.setattr("mcparr.safety.masker.redact", redact_again)
    monkeypatch.setattr(masker_module, "_as_much_as_redact", cannot_lay)
    assert mask_for_log(text) == "[REDACTED]"


def test_the_redactors_answer_is_compared_where_the_passes_fell_back_with_no_value_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = redact_strict_outputs

    def fell_back(text: str) -> tuple[tuple[str, ...], bool]:
        return real(text)[0], True

    monkeypatch.setattr("mcparr.safety.masker.redact_strict_outputs", fell_back)
    monkeypatch.setattr(
        "mcparr.safety.masker.redact", lambda t: t.replace("plainword", "[REDACTED]")
    )
    assert "plainword" not in mask_for_log("a plainword b")


def test_a_record_the_redactor_cut_is_not_run_through_the_redactor_a_second_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A second run of the passes over 65,536 characters doubles what a long record costs: it is
    # made for a record read whole, which a value or a shape was found in.
    calls: list[str] = []
    real = redact_text

    def counting(t: str) -> str:
        calls.append(t)
        return real(t)

    monkeypatch.setattr("mcparr.safety.masker.redact", counting)
    # The masker runs it once for a text with a held value in it (``_mask``); the log's own
    # comparison is a second run, for a record read whole.
    mask_for_log("a " * 40000 + KEY)
    assert len(calls) == 1
    calls.clear()
    mask_for_log(f"refused with {KEY}")
    assert len(calls) == 2


def test_a_held_user_name_inside_a_word_is_not_removed_a_second_time() -> None:
    # A user name is kept apart from the credentials (``svc-ab`` beside a letter is not hidden):
    # the redactor's answer before the masker is made without the call's values (``_before``), so
    # it does not find the name a second time and hide it.
    redact.hold_for_process(
        HeldSecrets([KEY, PASSWORD, "hunter2x", "svc-ab"], watch=["svc-ab"], user_names=["svc-ab"])
    )
    assert mask_for_log(f'{KEY.upper()}svc-abhunter2x"') == '[REDACTED]svc-ab[REDACTED]"'
