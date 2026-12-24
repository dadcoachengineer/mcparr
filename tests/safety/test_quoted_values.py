"""A password in quotes that JSON wrote with escapes, or that never closes (#386).

Activity writes a call's arguments as JSON, where a quote inside a string is ``\\"``, and a JSON
text that is an argument has ``\\\\\\"`` one level deeper. The passes for a secret's value took the
backslash for the whole value and left the rest showing. ``quoted_values`` reads the quote at each
depth. All values are fake.
"""

from __future__ import annotations

import itertools
import json
import random
import string
import time
from typing import Any

import pytest
from time_limit import within

from mcparr import service
from mcparr.kinds.common import message, text, unfenced
from mcparr.safety import quoted_values
from mcparr.safety.masker import Category, Declared, Literal, mask, mask_text
from mcparr.safety.redact import HeldSecrets, holding, redact

R = "[REDACTED]"
SECRET = "Qv7zK2m9xLpWq"
HELD = "fake-held-0000"


def activity(arguments: dict[str, Any], held: tuple[str, ...] = ()) -> str:
    return service._activity_arguments(HeldSecrets(list(held)), arguments)


def nested(value: str, depth: int) -> str:
    """``value`` as JSON text inside JSON text, ``depth`` times (a call's argument is one more)."""
    for _ in range(depth):
        value = json.dumps({"a": value, "z": 1})
    return value


@pytest.mark.parametrize(
    ("argument", "gone", "stays"),
    [
        (f'password="{SECRET}" tail', SECRET, "tail"),
        (f"password='{SECRET}' tail", SECRET, "tail"),
        (f'token="{SECRET}"', SECRET, "token="),
        (f'a password="{SECRET}" and token="{SECRET}x" end', SECRET, "and"),
        ('password="Qv7 zK2m "quoted" 9x" tail', "Qv7", "tail"),
        (f'password="a\\"b {SECRET}" tail', SECRET, "tail"),
        (f'password="p\\\\" {SECRET}', "p\\\\", SECRET),
    ],
)
def test_a_quoted_password_in_an_argument_is_hidden(argument: str, gone: str, stays: str) -> None:
    line = activity({"q": argument})
    assert gone not in line
    assert stays in line
    assert R in line


def test_the_example_in_the_issue() -> None:
    assert activity({"q": f'password="{SECRET}" tail'}) == f'{{"q": "password={R} tail"}}'
    assert activity({"q": f"password='{SECRET}' tail"}) == f'{{"q": "password={R} tail"}}'


@pytest.mark.parametrize("depth", range(0, 6))
@pytest.mark.parametrize(
    "secret",
    [SECRET, "Qv7 zK2m", 'a"b', "a\\b", 'p\\"q', "x'y", "end\\", '"', "\\\\", "Qv7zK2m\\\\\\"],
)
def test_a_json_text_in_an_argument_hides_its_password_at_each_depth(
    depth: int, secret: str
) -> None:
    inner = json.dumps({"n": 'it "q" ok', "password": secret, "after": "tail"})
    line = activity({"q": nested(inner, depth)})
    assert SECRET not in line
    for part in ("Qv7", "zK2m", "a\\b"[:0] or "Qv7"):
        assert part not in line
    assert "tail" in line
    assert R in line


@pytest.mark.parametrize("depth", range(0, 6))
@pytest.mark.parametrize("name", ["api_key", "token", "secret", "Authorization", "X-Plex-Token"])
def test_a_credential_key_in_a_json_text_hides_its_value_at_each_depth(
    depth: int, name: str
) -> None:
    inner = json.dumps({"x": 1, name: f"Bearer {SECRET}", "y": "after"})
    line = activity({"q": nested(inner, depth)})
    assert SECRET not in line
    assert "after" in line


@pytest.mark.parametrize("depth", range(0, 5))
def test_a_harmless_value_beside_the_password_stays(depth: int) -> None:
    inner = json.dumps({"title": 'Show "Name" (2020)', "password": SECRET, "id": 7})
    line = activity({"q": nested(inner, depth)})
    assert SECRET not in line
    assert "Show" in line
    assert "(2020)" in line
    assert '"id' in line.replace("\\", "") or "id" in line


@pytest.mark.parametrize(
    "argument",
    [
        f'password="{SECRET} tail',
        f"password='{SECRET} tail",
        f'password="{SECRET}',
        f"password='{SECRET}",
        f'token="{SECRET}',
        f'x token = "{SECRET}',
        f'Authorization: "Bearer {SECRET}',
    ],
)
def test_a_quote_that_never_closes_hides_what_follows_it(argument: str) -> None:
    line = activity({"q": argument})
    assert SECRET not in line
    assert R in line


def test_an_unclosed_quote_stops_at_the_end_of_its_json_string() -> None:
    line = activity({"a": f'password="{SECRET} tail', "b": "after"})
    assert SECRET not in line
    assert '"b": "after"' in line


@pytest.mark.parametrize("line", ['{"token":"', "{'token':'", '{\\"token\\":\\"'])
@pytest.mark.parametrize("left", [1, 12, 23, 24])
def test_a_text_cut_inside_a_quoted_value_still_says_that_it_was_cut(line: str, left: int) -> None:
    secret = "HpFr7FGG1YwQ4D55DwKU6JUD"
    before = "a b c " + line
    out = redact(f'{before}{secret}" and more', max_length=len(before) + left)
    assert out.endswith("[REDACTED]…[truncated before redaction]")
    assert out.startswith("a b c ")
    assert secret[:3] not in out


def test_an_unclosed_quote_cut_by_the_length_still_hides() -> None:
    line = service._for_record(f'{{"q": "password=\\"{SECRET}', lines=True, max_length=40)
    assert SECRET not in line


@pytest.mark.parametrize(
    "arguments",
    [
        {"password": f"{SECRET} x"},
        {"api_key": SECRET, "q": "a"},
        {"outer": {"password": f"{SECRET} x y"}},
        {"list": [{"token": f"{SECRET} 9"}]},
        {f'password="{SECRET}" x': 1},
        {f"token='{SECRET}'": 1},
        {"q": f'{{"password": "{SECRET}"}}', "password": f"{SECRET} z"},
    ],
)
def test_a_secret_in_a_key_or_a_value_of_the_arguments_is_hidden(arguments: dict[str, Any]) -> None:
    assert SECRET not in activity(arguments)


def test_a_held_value_in_a_nested_quote_is_hidden_too() -> None:
    inner = json.dumps({"password": HELD, "other": f"{HELD}-2"})
    line = activity({"q": nested(inner, 2), "r": f'password="{HELD}"'}, held=(HELD,))
    assert HELD not in line


@pytest.mark.parametrize("depth", range(0, 4))
def test_what_the_assistant_reads_in_an_error_hides_it_too(depth: int) -> None:
    body = nested(json.dumps({"password": f"{SECRET} q", "ok": "fine"}), depth)
    cause = f'Service said {json.dumps({"detail": body})} and password=\\"{SECRET}\\" after'
    for output in (
        service._for_assistant(cause),
        service._for_assistant(cause, lines=True),
        unfenced(text("svc", "name", cause, max_length=2000)),
        unfenced(message("svc", "name", cause)),
        mask_text(cause) or "",
        mask(cause, Declared(())) or "",
    ):
        assert SECRET not in output
        assert R in output
    assert SECRET not in service._error_label(HeldSecrets([]), cause)
    error = service._error_result(cause, HeldSecrets([])).content[0]
    assert SECRET not in str(getattr(error, "text", ""))


def test_an_error_beside_a_held_value_hides_it_too() -> None:
    cause = f'{{"detail": "password=\\"{SECRET}\\" and {HELD}"}}'
    declared = Declared((Literal(HELD, Category.CREDENTIAL),))
    with holding(HeldSecrets([HELD])):
        for output in (
            redact(cause),
            unfenced(text("svc", "name", cause, max_length=2000)),
            mask(cause, declared) or "",
            mask_text(cause) or "",
        ):
            assert SECRET not in output
            assert HELD not in output


HARMLESS = [
    {"instance": "main", "q": "a harmless query"},
    {"q": 'Show "Name" 2020', "limit": 5},
    {"q": "He said \"hello\" and 'goodbye'", "n": 1},
    {"q": 'C:\\Media\\Show "x"\\file.mkv'},
    {"q": '{"title": "Show", "year": 2020}'},
    {"q": json.dumps({"a": json.dumps({"title": 'Show "x"', "id": 3})})},
    {"q": "password reset email sent", "t": 'the "key" frame'},
    {"q": 'key "name" is quoted, token "x" too'},
    {"q": "the password is required", "r": '\\d+\\s"q"'},
    {"q": "it's the user's name: none", "x": "don't"},
    {"q": 'a\\"b', "r": "c\\\\d"},
    {"q": "frame=value and 'k'='v'", "z": [1, 2, {"a": "b"}]},
    {"torrent": "Show.S01E01.1080p.WEB.H264-GRP", "category": 'tv "hd"'},
]


@pytest.mark.parametrize("arguments", HARMLESS)
def test_a_harmless_argument_is_as_readable_as_before(arguments: dict[str, Any]) -> None:
    assert activity(arguments) == service._arguments_text(arguments)


@pytest.mark.parametrize(
    ("opening", "value", "closed"),
    [
        ('"abc"', 5, True),
        ('"abc', 4, False),
        ('\\"abc\\" tail', 7, True),
        ('\\"abc" tail', 5, False),
        ('\\"a\\\\\\"b\\" tail', 10, True),
        ('\\"a\\\\" tail', 3, False),
        ('\\"a\\\\\\\\\\" tail', 9, True),
        ('\\\\\\"a\\\\\\" tail', 9, True),
        ('\\\\\\"a\\" tail', 5, False),
    ],
)
def test_a_closing_quote_is_the_one_of_the_same_depth(
    opening: str, value: int, closed: bool
) -> None:
    lines = quoted_values._Lines(opening)
    read = quoted_values._value_end(opening, 0, lines)
    assert read is not None
    assert read == (value, closed)


def test_a_value_ends_at_the_end_of_its_line() -> None:
    assert quoted_values._value_end('"abc\ndef"', 0, quoted_values._Lines('"abc\ndef"')) == (
        4,
        False,
    )


def test_an_escaped_single_quote_is_not_read() -> None:
    assert quoted_values._value_end("\\'abc\\'", 0, quoted_values._Lines("\\'abc\\'")) is None


def test_a_closed_value_that_the_passes_read_is_left_to_them() -> None:
    assert quoted_values.quoted_spans('password="x y"', [], lambda prefix: False) == []
    text_ = 'password="Qv7 zK2 m"'
    assert redact(text_) == f"password={R}"


def test_a_value_ends_at_the_end_of_its_line_in_a_text() -> None:
    assert redact('password="abc def\nnext line') == f"password={R}\nnext line"
    assert redact("password='Abc def\r\nnext line") == f"password={R}\r\nnext line"


@pytest.mark.parametrize(
    "value", ['password=\\"{S} x\\" tail', "password='{S} tail", 'password="{S} tail']
)
def test_a_quoted_value_beside_a_held_value_is_hidden(value: str) -> None:
    with holding(HeldSecrets([HELD])):
        shown = redact(value.format(S=f"{SECRET} {HELD}"))
        assert SECRET not in shown
        assert HELD not in shown
        assert redact(f"{HELD} " + value.format(S=SECRET)).startswith(R)
        assert SECRET not in redact(f"{HELD} " + value.format(S=SECRET))


@pytest.mark.parametrize(
    "value", ['password=\\"{S} x\\" tail', "password='{S} tail", 'password="{S} tail']
)
def test_both_sets_of_passes_hide_a_quoted_value_in_a_text_with_a_held_value(value: str) -> None:
    from mcparr.safety import redact as redact_module

    written = f"{HELD} " + value.format(S=SECRET)
    with holding(HeldSecrets([HELD])):
        prepared = redact_module._prepared(written, 10_000)
    assert redact_module.HELD_MARK in prepared
    for passes in (redact_module._redact_marked, redact_module._redact_unmarked):
        assert SECRET not in passes(prepared, keep_marks=False)


def test_a_name_inside_a_closed_value_does_not_take_the_closing_quote() -> None:
    # The value of ``key`` closes at the quote after ``token=``, and the passes hide it whole. A
    # value opened by ``token=`` inside it must not take that quote and leave the first one open.
    written = 'key=\'Vx7 a b Nr {"q": 1} X-Plex-Token="JR=D iFR token=\'KCUP5 Qwii"pm'
    shown = redact(written)
    assert shown.startswith(f"key={R}")
    assert "Vx7" not in shown
    assert "JR=D" not in shown


@pytest.mark.parametrize("glue", ["\\n", "x", "-"])
def test_a_second_secret_glued_to_a_hidden_value_is_hidden_too(glue: str) -> None:
    # A pass after this one reads the run that follows a hidden value as the value, up to a quote,
    # which would leave the next key's own value showing.
    line = activity({"q": f"secret=\"{SECRET}\"{glue}X-Plex-Token='Zq9 w's"})
    assert SECRET not in line
    assert "Zq9" not in line
    assert "X-Plex-Token=" in line or glue == "x"


def test_a_value_the_passes_close_at_the_same_quote_is_left_to_them() -> None:
    # The first quote after the opening one closes it for the passes as it does here, so the
    # passes' own answer stands and the quote of the next key is not taken.
    assert "frame" not in redact('passkey="\\5j4y3rmU, "key": "frame"')


def test_letters_glued_to_a_closed_value_are_hidden_with_it() -> None:
    # A password with a quote in it: the passes read it as ending at the quote.
    line = activity({"q": f"passkey=\"Zq9 w, key='6y,\"{SECRET}' tail"})
    assert SECRET not in line
    assert "tail" in line


def escaped(value: str, depth: int) -> str:
    """``value`` as it reads inside a JSON string, ``depth`` times."""
    for _ in range(depth):
        value = json.dumps(value)[1:-1]
    return value


TOKEN = "Qv7zK2m9xLpWq0aB"


@pytest.mark.parametrize("depth", range(0, 4))
@pytest.mark.parametrize(
    "written",
    [
        'password="ab\\", "token": "{T}"',
        "password='ab\\', 'token': '{T}'",
        'password="ab\\", "token":"{T}", "x": 1',
        'password="a b c\\", "api_key": "{T}"',
        "password='ab\\', 'secret' : '{T}'",
    ],
)
def test_a_value_that_ends_in_a_backslash_does_not_take_the_next_key_s_quote(
    written: str, depth: int
) -> None:
    line = escaped(written.replace("{T}", TOKEN), depth)
    assert TOKEN not in redact(line)
    assert TOKEN not in activity({"q": line})


def test_the_next_key_is_found_by_its_colon_and_its_quote() -> None:
    assert redact('password="x", "y": 1') == f'password={R}, "y": 1'
    keys = quoted_values._opens_a_key
    assert keys('"a\\", "token": "v"', 6, 0, 18)
    assert not keys('"a", "token", "v"', 5, 0, 17)
    assert not keys('"a", "to ken": "v"', 5, 0, 18)
    assert not keys('"a", "token\': "v"', 5, 0, 18)


def valid(arguments: dict[str, Any], held: tuple[str, ...] = ()) -> dict[str, Any]:
    shown = json.loads(activity(arguments, held))
    assert isinstance(shown, dict)
    return shown


@pytest.mark.parametrize(
    "argument",
    [
        "the show's token: 'forgotten",
        "secret: 'tis a long story about tokens",
        "don't use 'secret' here",
    ],
)
def test_an_apostrophe_before_a_word_of_small_letters_is_no_quote(argument: str) -> None:
    arguments = {"a": argument, "limit": 5, "z": "last"}
    assert valid(arguments) == arguments


@pytest.mark.parametrize(
    ("argument", "shown"),
    [
        ("the show's token: 'forgotten", "the show's token: [REDACTED]"),
        ("secret: 'tis a long story", "secret: [REDACTED] a long story"),
        # The apostrophe that follows is in the next string, so this one does not close.
        ("token: 'hunter and the dog", "token: [REDACTED] and the dog"),
    ],
)
def test_an_apostrophe_before_a_small_word_hides_the_word_when_an_apostrophe_follows_later(
    argument: str, shown: str
) -> None:
    arguments = {"a": argument, "limit": 5, "b": "it's fine", "z": "last"}
    assert valid(arguments) == {**arguments, "a": shown}


def test_an_apostrophe_in_the_text_that_follows_closes_the_value_of_a_sentence() -> None:
    arguments = {"a": "token: 'hunter and the d'accord", "limit": 5}
    assert valid(arguments) == {**arguments, "a": "token: [REDACTED]accord"}


@pytest.mark.parametrize(
    "argument",
    [
        f"the show's token: '{SECRET}",
        f"x token: '{SECRET} and more",
        f"x password='{SECRET}",
        f'x password="{SECRET}',
        f'x password="{SECRET} y',
        f"x password='{SECRET}' and more",
        f'x token: \'{SECRET}", then "q": "it\'s"',
    ],
)
def test_an_unclosed_quote_ends_where_its_json_string_ends(argument: str) -> None:
    shown = valid({"a": argument, "limit": 5, "b": "it's fine", "z": "last"})
    assert SECRET not in json.dumps(shown)
    assert shown["limit"] == 5
    assert shown["b"] == "it's fine"
    assert shown["z"] == "last"
    assert isinstance(shown["a"], str)


@pytest.mark.parametrize("depth", range(1, 4))
def test_an_unclosed_escaped_quote_ends_at_the_quote_of_its_string(depth: int) -> None:
    inner = escaped(f'x password="{SECRET} tail', depth - 1)
    shown = valid({"a": inner, "limit": 5, "z": "last"})
    assert SECRET not in json.dumps(shown)
    assert shown["limit"] == 5
    assert shown["z"] == "last"


def test_whole_calls_keep_their_other_arguments() -> None:
    rng = random.Random(386)  # noqa: S311 - a repeatable test table, not a secret
    harmless = ["main", "a harmless query", "it's fine", 'Show "Name" 2020', 7, True, None, [1, 2]]
    forms = [
        'password="{S}" tail',
        "password='{S}' tail",
        'password="{S}',
        "x token: '{S}",
        'password="{S}\\", "token": "{S}"',
        "api_key='{S}",
    ]
    for _ in range(400):
        arguments: dict[str, Any] = {
            f"h{i}": rng.choice(harmless) for i in range(rng.randint(1, 4))
        }
        depth = rng.randint(0, 3)
        secret = "Zq9" + "".join(
            rng.choice(string.ascii_letters + string.digits) for _ in range(12)
        )
        written = escaped(rng.choice(forms).replace("{S}", secret), depth)
        arguments["q"] = written if depth == 0 else json.dumps({"n": 1, "v": written})
        shown = valid(arguments)
        assert secret not in json.dumps(shown)
        for name, value in arguments.items():
            if name != "q":
                assert shown[name] == value


def test_a_double_quote_inside_an_apostrophe_s_value_is_not_the_end_of_a_string() -> None:
    # Only a quote that a comma, a bracket, a colon or the end of the line follows ends the string.
    shown = redact(f'{{"a": "x password=\'Zq9"{SECRET} more')
    assert SECRET not in shown
    assert "Zq9" not in shown


def test_a_double_quote_in_plain_text_is_not_a_string_end() -> None:
    # No JSON string is open before the apostrophe, so the value goes on to its own closing quote.
    assert redact("api_key='Zq9\",gp' tail") == f"api_key={R} tail"
    assert redact('x\nname="a"\napi_key=\'Zq9",gp\' tail') == f'x\nname="a"\napi_key={R} tail'


def test_a_key_opens_with_the_quote_of_its_depth() -> None:
    written = '\\"a\\", \\"token": "v"'
    assert not quoted_values._opens_a_key(written, written.index('"t'), 1, len(written))


def test_a_name_that_holds_no_secret_is_left() -> None:
    assert redact('{\\"ratingKey\\": \\"1234\\"}') == '{\\"ratingKey\\": \\"1234\\"}'
    assert redact('ratingKey="12 34"') == 'ratingKey="12 34"'
    assert redact('ratingKey="12 34') == 'ratingKey="12 34'


def test_a_text_with_no_quote_is_as_it_was() -> None:
    assert redact("password=abc def and token: xyz") == f"password={R} def and token: {R}"


def test_a_random_password_in_a_random_depth_is_never_shown() -> None:
    rng = random.Random(386)  # noqa: S311 - a repeatable test table, not a secret
    alphabet = string.ascii_letters + string.digits + " \"'\\_-.:;,"
    for _ in range(1500):
        secret = "Zq9" + "".join(rng.choice(alphabet) for _ in range(rng.randint(6, 30))) + "x7K"
        depth = rng.randint(0, 4)
        name = rng.choice(["password", "token", "api_key", "secret"])
        inner = json.dumps({"id": 1, name: secret, "tail": "after"})
        line = activity({"q": nested(inner, depth)})
        assert "Zq9" not in line, (depth, name, secret, line)
        assert "after" in line or depth > 0


@pytest.mark.timing
@pytest.mark.parametrize(
    "unit",
    [
        'password=\\"abc ',
        'password=\\"abc\\" ',
        'password=\\\\\\"a ',
        '\\"password\\": \\"a\\", ',
        'Authorization: \\"x ',
        "password='a ",
        "token: 'forgotten ",
        'token=\'Ab "c"d ',
        "it's token='Ab\" x ",
        'password="ab\\", "token": "x" ',
        'x password="' + "\\" * 40 + " ",
        "\\" * 1000 + '" ',
        "key=\\" + '"' + "\\\\" * 100 + '" ',
    ],
)
def test_a_megabyte_of_quoted_values_takes_linear_time(unit: str) -> None:
    value = unit * (1_000_000 // len(unit))
    short = unit * (100_000 // len(unit))
    start = time.perf_counter()
    redact(short, max_length=len(short))
    small = time.perf_counter() - start
    start = time.perf_counter()
    within(60, lambda: redact(value, max_length=len(value)))
    large = time.perf_counter() - start
    assert large < max(small * 14, 8.0)


@pytest.mark.timing
def test_one_long_backslash_run_before_a_quote_is_read_once() -> None:
    value = 'password="' + "\\" * 60_000 + '" ' + 'a"' * 50_000
    start = time.perf_counter()
    within(30, lambda: redact(value, max_length=len(value)))
    assert time.perf_counter() - start < 8


def test_the_depths_of_a_json_text_agree_with_json() -> None:
    for depth, secret in itertools.product(range(5), ['a"b', "a\\b", "end\\"]):
        inner = json.dumps({"password": secret, "tail": "t"})
        written = json.dumps({"q": nested(inner, depth)})
        assert json.loads(written)["q"]
        assert "tail" in redact(written)
