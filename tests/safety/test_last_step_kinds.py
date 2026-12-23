"""The last step, through the kinds and the service (#379).

The redactor and the shared masker give the answer of the passes, every pick among their outputs
made as on main, and then put the last step over it. A kind or the service that picks between two
outputs of its own (:func:`~mcparr.safety.redact.bounded`, autobrr's errors) makes the pick with
no step and then makes the answer picked with it. So what a function gives shows no character
that it gives with the step off, which is what main gives. ``oracle_kinds`` runs the functions
on texts that main masks whole (a pick that falls back) and on others, with values held that only
a fix since f2c9936 finds in some form. The tests here are a small part of a run against main
itself, which is in the pull request.

All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import html
import re
from contextlib import nullcontext

import pytest

from mcparr import service
from mcparr.kinds import autobrr, common, tdarr
from mcparr.safety import redact as redactor
from mcparr.safety.redact import HeldSecrets, holding
from safety import oracle_kinds

_MARKER = re.compile(r"\[REDACTED(?:-[A-Z]+)?\]|zqmcparrheldzq")


def _is_part_of(small: str, large: str) -> bool:
    rest = iter(large)
    return all(char in rest for char in small)


def _outputs(value: str, *, held: bool, step: bool) -> dict[str, str]:
    token = redactor._LAST_STEP.set(step)
    try:
        return oracle_kinds.outputs(value, held=held)
    finally:
        redactor._LAST_STEP.reset(token)


@pytest.mark.parametrize(
    ("value", "now"),
    [
        (
            "user:hunter2x@localhost sid_1: S3cr3t!tail",
            "<<untrusted:autobrr.error>>user:[REDACTED-EMAIL] sid_1: [REDACTED]<</>>",
        ),
        (
            "?api_key=a&b&Authorization=ab%26cd sid_1 = Tr0ub4dor",
            "<<untrusted:autobrr.error>>?api_key=[REDACTED]&amp;Authorization=[REDACTED]%26cd "
            "sid_1 = [REDACTED]<</>>",
        ),
    ],
)
def test_an_autobrr_error_is_masked_by_the_step_and_keeps_what_main_masks(
    value: str, now: str
) -> None:
    assert autobrr._errors("error", [value]) == [now]


def test_the_choice_is_made_with_the_step_off_and_the_output_chosen_has_it() -> None:
    value = "user:hunter2x@localhost sid_1: S3cr3t!tail"
    with holding(HeldSecrets(["S3cr3t"])):
        held = autobrr._errors("error", [value])
    assert held == ["<<untrusted:autobrr.error>>user:[REDACTED-EMAIL] sid_1: [REDACTED]<</>>"]


@pytest.mark.parametrize("held", [False, True])
def test_no_function_shows_what_it_hides_without_the_step_on_random_texts(
    held: bool,
) -> None:
    shows: list[str] = []
    for value in oracle_kinds.texts(1, 60):
        now = _outputs(value, held=held, step=True)
        main = _outputs(value, held=held, step=False)
        shows += [
            f"{name} {value!r}: main {main[name]!r}, now {output!r}"
            for name, output in now.items()
            if not oracle_kinds.cut(name, output)
            and not oracle_kinds.cut(name, main[name])
            and not _is_part_of(_MARKER.sub("", output), _MARKER.sub("", main[name]))
        ]
    assert not shows, "\n".join(shows[:10])


def test_a_cut_after_the_step_reaches_no_held_value_that_the_answer_does_not_show() -> None:
    """The text in the report of the fourth review of #379, and others like it: with the login
    hidden, the cut reaches a held value that no pick had seen."""
    first = f"u:Pw!{'x' * 117}@192.0.2.7 {'w' * 151} failed key=&nvpUwdDHunter2Hunter2%2521 "
    values = [first + "jaKi&knwP fetch", *oracle_kinds.cut_texts(1, 60)]
    differ = 0
    shows: list[str] = []
    for value in values:
        # autobrr picks among its errors with nothing held too.
        found = autobrr._unfenced(autobrr._errors("error", [value], ["hunter2x"])[0], "error")
        with redactor.unstepped():
            errors = autobrr._errors("error", [value], ["hunter2x"])
        answer = autobrr._unfenced(errors[0], "error")
        if redactor.shows_other(found, answer):
            shows.append(f"autobrr.errors {value!r}: main {answer!r}, now {found!r}")
        now = _outputs(value, held=True, step=True)
        main = _outputs(value, held=True, step=False)
        for name, output in now.items():
            differ += output != main[name]
            shows += [
                f"{name} {value!r}: main {main[name]!r}, now {output!r}"
                for word in (*oracle_kinds.HELD, "knwP")
                if output.count(word) > main[name].count(word)
            ]
    assert not shows, "\n".join(shows[:10])
    assert differ > 100


def test_the_step_is_put_over_the_answer_as_it_stands_where_a_cut_would_reach_further() -> None:
    value = f"password=a&{'b' * 200} user:p!w@192.0.2.1 " + "word " * 60
    with holding(HeldSecrets(["&knwP"])):
        now = common.text("s", "f", value, max_length=300)
    assert now is not None
    assert "user:[REDACTED-EMAIL]" in now  # "user:p![REDACTED-EMAIL]" without the step
    assert now.endswith("…[truncated]<</>>")


@pytest.mark.parametrize("held", [[], ["abc"], ["Hunter2Hunter2!"]])
@pytest.mark.parametrize(
    "secret", ["password=ab&cdef", "?token=Zk3&cdef&page=2", "user:p!cdef/x@192.0.2.1"]
)
def test_a_text_that_a_cut_shortens_has_the_step_whatever_is_held(
    secret: str, held: list[str]
) -> None:
    """The finding of the fifth review of #379: the step over a fenced answer reads the text as it
    was before the fence escaped it, and an answer that is no text has it over each text in it."""
    value = f"error: {secret} <b> & " + "word " * 40
    long = f"{value}{'word ' * 140}Hunter2Hunter2%21 end"
    secrets = HeldSecrets(held)
    with holding(secrets):
        # A stored name is redacted when it is shown: only held values are taken out before.
        functions = oracle_kinds.functions(long, secrets)
        found = [call() for name, call in functions.items() if name != "tdarr.stored_name"]
        report = {"text": f"{value}\n{long}\nerror: {long}"}
        job = tdarr.ReportName(name="n", kind="transcode", job_id="1", started=None)
        found.append(repr(tdarr._bounded_job_report(job, report, 5, [100_000])))
    for output in found:
        assert "cdef" not in output


_WHOLE = {
    "redact": "[REDACTED]",
    "common.text": "<<untrusted:s.f>>[REDACTED]<</>>",
    "autobrr.errors": '["<<untrusted:autobrr.error>>[REDACTED]<</>>"]',
    "service.error": "[REDACTED]",
    # What the redactor gives for text that a kind rewrites after the held values are marked in it.
    "redact.scrubbed": "[REDACTED]",
    "redact.trimmed": "[REDACTED]",
}


def test_a_text_that_main_masks_whole_is_masked_whole() -> None:
    """The text in the report of the second review of #379, and others like it."""
    first = "key=&64042zHunter2Hunter2%2521 zt4rw&knwP sid_1: Qz5voyjz&page=2"
    values = [first, *oracle_kinds.whole_masked(7, 12)]
    whole = {name: 0 for name in _WHOLE}
    for value in values:
        now = _outputs(value, held=True, step=True)
        main = _outputs(value, held=True, step=False)
        for name, mask in _WHOLE.items():
            whole[name] += main[name] == mask
            assert now[name] == main[name], (
                f"{name} {value!r}: main {main[name]!r}, now {now[name]!r}"
            )
    assert whole == {name: len(values) for name in _WHOLE}


def test_a_text_that_the_masker_masks_whole_is_masked_whole() -> None:
    values = oracle_kinds.whole_masked(8, 12, "masker")
    for value in values:
        now = _outputs(value, held=True, step=True)["masker"]
        main = _outputs(value, held=True, step=False)["masker"]
        assert main == "None"
        assert now == "None", f"{value!r}: now {now!r}"


def test_a_password_before_the_marker_for_a_host_is_masked_in_an_autobrr_error() -> None:
    assert autobrr._errors("error", ["user:hunter2x!@db.example.com"]) == [
        "<<untrusted:autobrr.error>>user:[REDACTED-EMAIL]<</>>"
    ]


def test_no_pass_reads_a_text_that_an_earlier_one_has_put_the_step_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A function that redacts its own redacted text (autobrr's error, a kind's line, the
    service's label) must not give a second pass an answer with the step over it: the step comes
    last. Within each function, no text a pass is given holds an answer the step changed."""
    events: list[tuple[str, str]] = []
    step = redactor._last_step
    outputs = redactor._outputs

    def spy_step(text: str) -> str:
        answer = step(text)
        if answer != text and redactor._LAST_STEP.get():
            events.append(("step", answer))
        return answer

    def spy_outputs(text: str, **options: object) -> object:
        events.append(("pass", text))
        return outputs(text, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(redactor, "_last_step", spy_step)
    monkeypatch.setattr(redactor, "_outputs", spy_outputs)
    steps = 0
    for value in oracle_kinds.texts(3, 30):
        for held in (True, False):
            secrets = HeldSecrets(oracle_kinds.HELD, user_names=["jsmith"]) if held else None
            for call in oracle_kinds.functions(value, secrets).values():
                events.clear()
                with holding(secrets) if secrets is not None else nullcontext():
                    call()
                steps += sum(kind == "step" for kind, _ in events)
                for at, (kind, text) in enumerate(events):
                    if kind != "pass":
                        continue
                    answers = [t for k, t in events[:at] if k == "step" and len(t) > 8]
                    assert not [a for a in answers if a in text], text
    assert steps > 20


@pytest.mark.parametrize(
    ("value", "now"),
    [
        (
            "Z9svc::78a0Ca3.3F09[REDACTED]O@irc.example.net;",
            "<<untrusted:autobrr.error>>Z9svc::[REDACTED-EMAIL];<</>>",
        ),
        (
            "1hyNL[REDACTED]$:9f2A4[REDACTED]E46428@192.0.2.28:0!:&3nÜnïcode9Eywp",
            "<<untrusted:autobrr.error>>1hyNL[REDACTED]$:[REDACTED-EMAIL]:0!:&amp;3nÜnïcode9Eywp"
            "<</>>",
        ),
    ],
)
def test_the_older_error_autobrr_gives_where_the_new_one_shows_more_has_the_step_too(
    value: str, now: str
) -> None:
    # The older error is the answer here, and the step is over it as over the other.
    assert autobrr._errors("error", [value]) == [now]


@pytest.mark.parametrize(
    ("answer", "now"),
    [
        # In a fence: read as it was before the fence, the notice of a cut kept, then escaped.
        ("password=[REDACTED]&amp;cd…[truncated]", "password=[REDACTED]…[truncated]"),
        ("password=[REDACTED]&amp;amp;x &lt;b&gt;", "password=[REDACTED]&amp;amp;x &lt;b&gt;"),
        ("a &amp;lt; b user:p!wxyz@localhost", "a &amp;lt; b user:[REDACTED-EMAIL]"),
        ("nothing to hide &amp; no cut", "nothing to hide &amp; no cut"),
        # A marker that the cut split is read as the whole one.
        ("user:hun![REDACTED-E…[truncated]", "user:…[truncated]"),
        ("user:hunter!2x![RED…[truncated]", "user:…[truncated]"),
        ("user:hunter!2xyz![REDACTED…[truncated]", "user:[REDACTED-EMAIL]…[truncated]"),
        ("the end [REDACTED-I…[truncated]", "the end [REDACTED-I…[truncated]"),
        ("user:[REDACTED]!tail@[REDAC…[truncated]", "user:[REDACTED-EMAIL]…[truncated]"),
        ("password=[REDACTED]&hun!ter[REDA…[truncated]", "password=[REDACTED]…[truncated]"),
        ("user:hunter!2xyz@localhost [RED…[truncated]", "user:[REDACTED-EMAIL] [RED…[truncated]"),
        ("a list [READ…[truncated]", "a list [READ…[truncated]"),
        # No longer than it was, as that may be its limit, and no marker split by the cut.
        ("a:b@x:1", "a:…[truncated]"),
        ("a:b@x:1 c:d@y:2 " + "z" * 14, "a:[REDACTED-EMAIL]:1 c:…[truncated]"),
        (
            "a:b@x:1 " + "z" * 30 + "…[truncated]",
            "a:[REDACTED-EMAIL]:1 " + "z" * 17 + "…[truncated]",
        ),
    ],
)
def test_the_step_over_a_fenced_answer(answer: str, now: str) -> None:
    fenced = "<<untrusted:s.f>>{}<</>>"
    assert redactor._step_over(fenced.format(answer)) == fenced.format(now)


@pytest.mark.parametrize("held", [[], ["a&b!c"]])
def test_no_answer_goes_over_its_limit(held: list[str]) -> None:
    """The finding of the sixth review of #379: a marker can be longer than what it hides."""
    texts = ["a:b@x:1 " * 200, "u:p!@h.example.com " * 100, "password=a&b " * 150]
    values = [text + end for text in texts for end in ("", "a%26b%21c")]
    values += oracle_kinds.cut_texts(2, 20)
    with holding(HeldSecrets(held)):
        for value in values:
            for limit in (100, 300, 500):
                fenced = common.text("s", "f", value, max_length=limit)
                assert len(html.unescape(common.unfenced(fenced))) <= limit + len("…[truncated]")
            for error in autobrr._errors("error", [value]):
                shown = html.unescape(common.unfenced(error))
                assert len(shown) <= common.MESSAGE_LENGTH + len("…[truncated]")
            assert len(service._held_label(HeldSecrets(held), value)) <= 64
            assert len(service._activity_arguments(HeldSecrets(held), {"a": value})) <= 2_000


def test_the_answer_is_made_again_with_the_step_where_that_shows_no_more() -> None:
    # The cut of the answer splits this value, so the step over the answer as it stands could not
    # tell it from a next parameter: made again, the value is hidden before the cut.
    value = "x " * 140 + "password=ab&hun" + "y" * 60 + " z"
    with holding(HeldSecrets(["a&b!c"])):
        shown = common.text("s", "f", value, max_length=300)
    assert shown is not None
    assert "hun" not in shown
