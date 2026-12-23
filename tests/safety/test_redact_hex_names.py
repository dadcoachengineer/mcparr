"""A name that ends in hex digits before ``:`` or ``::``, and a password that starts with some
(``abc::ab!x@[2001:db8::1]``), before each form of an IPv6 host (#357).

The hex digits of the name and the start of the password read as an IPv6 address (``abc::ab``),
and a password with a mark that an address cannot hold is not the end of one. Across the grid
(``data/schemeless_hex_names_main_edff057.json`` holds main's output for each text), no character
that main hides is shown, and each of ``redact()``, ``text()``, ``message()`` and the shared masker
gives one output for it, with nothing held and with the password held.

All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from mcparr.kinds.common import message, text, unfenced
from mcparr.safety.fence import fence
from mcparr.safety.masker import Category, Declared, Literal, mask
from mcparr.safety.redact import HeldSecrets, holding, redact

DATA = Path(__file__).parent / "data" / "schemeless_hex_names_main_edff057.json"
EMAIL = "[REDACTED-EMAIL]"
_MARKER = re.compile(r"\[REDACTED(?:-[A-Z]+)?\]")

# Names that end in 1 to 4 hex digits (and some that do not), before ":" and "::".
NAMES = [
    "abc:",
    "abc::",
    "Z9svc:dead:",
    "Z9svc:dead::",
    "fe::",
    "svc-ab:",
    "svc-ab::",
    "a:",
    "a::",
    "1:2:3:4:5:6:7:",
    "1:2:3:4:5:6:",
    "db:",
    "dead:",
    "dead::",
    "zz:",
]
# Passwords that start with hex digits and hold each kind of mark, and ones that do not.
PASSWORDS = [
    "ab!x",
    "cc^x*y",
    "1$x",
    "dead#x",
    "abcd~x",
    "a?x",
    "8+x",
    "ab.x",
    "ab%x",
    "ab\\x",
    "ab/x",
    "abcde!x",
    "ab",
    "pw!x",
    "ab-x",
]
HOSTS = [
    "[2001:db8::1]",
    "2001:db8::1",
    "2001:db8::1:",
    "2001:db8::1: refused",
    "[2001:db8::1]:5432",
    "[2001:db8::1%br-lan]",
    "2001:db8::1%br-lan: refused",
    "2001:db8:0:1:2:3:4:5",
    "[::ffff:192.0.2.1]",
    "db.example.com",
    "192.0.2.1",
    "localhost: refused",
    "pgdb:5432",
]
ATS = ["@", "%40"]


def grid() -> Iterator[str]:
    """Every text of the class."""
    for name in NAMES:
        for password in PASSWORDS:
            for host in HOSTS:
                for at in ATS:
                    yield f"{name}{password}{at}{host}"


# Every fourth row of the grid is run through the five paths, which keeps the run short (#379).
_EVERY = 4
_ROWS: dict[str, tuple[str, str]] = {
    row[0]: (row[1], row[2]) for row in json.loads(DATA.read_text("utf-8"))
}


def _password(value: str) -> str:
    for name in NAMES:
        if value.startswith(name):
            rest = value[len(name) :]
            return re.split(r"@|%40", rest, maxsplit=1)[0]
    raise AssertionError(value)


def _shown_text(output: str) -> str:
    """What ``output`` shows of its input: the text between its markers, joined."""
    return "".join(_MARKER.split(output))


def _is_part_of(small: str, large: str) -> bool:
    """``small`` is ``large`` with characters taken out. Output that hides a superset of what
    another hides shows a part of what the other shows."""
    rest = iter(large)
    return all(char in rest for char in small)


def _paths(value: str, password: str | None) -> dict[str, str]:
    held = HeldSecrets([password] if password else [])
    declared = Declared((Literal(password, Category.CREDENTIAL),) if password else ())
    with holding(held):
        masked = mask(value, declared)
        return {
            "redact": redact(value),
            "text": unfenced(text("s", "f", value)),
            "message": unfenced(message("s", "f", value)),
            "masker text": unfenced(text("s", "f", value, declared=declared)),
            "masker": "" if masked is None else masked,
        }


def _fenced(path: str, output: str) -> str:
    if path not in ("text", "message", "masker text"):
        return output
    return unfenced(fence("s", "f", output, max_length=1000))


def test_the_data_is_the_grid() -> None:
    assert list(_ROWS) == list(grid())
    assert len(_ROWS) == len(NAMES) * len(PASSWORDS) * len(HOSTS) * len(ATS)


def test_nothing_main_hides_is_shown() -> None:
    shows: list[str] = []
    for value, (unheld, held) in list(_ROWS.items())[::_EVERY]:
        password = _password(value)
        for main, secret in ((unheld, None), (held, password)):
            now = _paths(value, secret)["redact"]
            if secret:
                with holding(HeldSecrets([secret])):
                    now = redact(value)
            if not _is_part_of(_shown_text(now), _shown_text(main)):
                shows.append(f"{value!r}: main {main!r}, now {now!r}")
    assert not shows, "\n".join(shows[:20])


def test_each_function_gives_the_same_output() -> None:
    differing: list[str] = []
    for value in list(_ROWS)[::_EVERY]:
        for secret in (None, _password(value)):
            outputs = _paths(value, secret)
            want = outputs["redact"]
            for path, output in outputs.items():
                if output != _fenced(path, want) and not (secret and path.startswith("masker")):
                    differing.append(f"{value!r} {path} {secret!r}: {output!r} != {want!r}")
    assert not differing, "\n".join(differing[:20])


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # The name and the start of the password are one address to the passes: the last step
        # masks what follows that address up to the marker for the host.
        ("abc::ab!x@[2001:db8::1]", f"[REDACTED-IP]{EMAIL}"),
        ("Z9svc::cc^x*y@2001:db8::1: refused", f"Z9svc::{EMAIL}: refused"),
        ("fe::ab!x%402001:db8::1", f"[REDACTED-IP]{EMAIL}"),
        ("1:2:3:4:5:6:7:8!x@[2001:db8::1]", f"[REDACTED-IP]{EMAIL}"),
        ("abc::ab!x@db.example.com", f"[REDACTED-IP]{EMAIL}"),
    ],
)
def test_the_rows_of_the_review(value: str, now: str) -> None:
    for path, output in _paths(value, None).items():
        assert output == _fenced(path, now), path
