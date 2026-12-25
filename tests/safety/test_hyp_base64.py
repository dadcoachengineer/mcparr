"""A held credential written in Base64 shows in no answer (#367, #365).

The redactor finds a held value of 4 characters or more in Base64 (``safety/encoded.py``): in the
standard and the URL alphabet, with and without padding, at each of the three byte offsets of a
group, alone or inside a longer run (``user:`` before it), and encoded twice. Not looked for, and so
not made here: Base64 split by other characters, UTF-16, other encodings, three layers, and a text
cut inside the run.

The oracle looks for 8 characters in a row of each form that the bytes around the value cannot
change: the form without its first group (which mixes in the bytes before) and its last (which
mixes in those after). Base64 is case-sensitive, so the case is kept.
"""

from __future__ import annotations

import base64
import json
import string

from hypothesis import given
from hypothesis import strategies as st

from safety.hyp_gen import tuned
from safety.hyp_unheld import places_outside
from safety.test_hyp_held import answers

_WORDS = ("login", "failed", "retry", "lorem")
_BEFORE = (b"", b"user:", b"u:", b"x", b"id=")
_AFTER = (b"", b"", b":pw", b"\n")


def stable_forms(secret: str) -> set[str]:
    """What stays the same in the Base64 of ``secret`` whatever bytes come before and after it."""
    out: set[str] = set()
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        for k in range(3):
            once = encode(b"x" * k + secret.encode()).decode()
            out.add(once[4:-4] if k else once[:-4])
            for j in range(3):
                twice = encode(b"y" * j + once.encode()).decode()
                out.add(twice[4:-4] if j else twice[:-4])
    return {f for f in out if len(f) >= 8}


def shows_base64(secret: str, answer: str) -> str | None:
    for form in stable_forms(secret):
        for start in range(len(form) - 7):
            if form[start : start + 8] in answer:
                return form[start : start + 8]
    return None


@st.composite
def written(draw: st.DrawFn, secret: str) -> str:
    """The Base64 of ``secret`` with bytes before and after it, once or twice, padded or not."""
    encode = draw(st.sampled_from((base64.b64encode, base64.urlsafe_b64encode)))
    raw = draw(st.sampled_from(_BEFORE)) + secret.encode() + draw(st.sampled_from(_AFTER))
    run = encode(raw).decode()
    if draw(st.booleans()):
        run = encode(run.encode()).decode()
    return run if draw(st.booleans()) else run.rstrip("=")


@st.composite
def cases(draw: st.DrawFn) -> tuple[str, str, str]:
    """A held secret of 12 to 24 characters, the run that holds it in Base64, and a text with the
    run in it (bare, in JSON, after ``data:``, after a name that is no credential's)."""
    secret = draw(st.text(string.ascii_letters + string.digits + "!$*^~", min_size=12, max_size=24))
    run = draw(written(secret))
    word = draw(st.sampled_from(_WORDS))
    places = {
        "bare": f"{word} {run} {word}",
        "json": json.dumps({"error": word, "blob": run}),
        "data": f"data:text/plain;base64,{run}",
        "named": f"blob={run}",
    }
    return secret, run, places[draw(st.sampled_from(sorted(places)))]


@tuned(150)
@given(cases(), st.data())
def test_a_held_value_in_base64_shows_where_no_cut_splits_the_run(
    case: tuple[str, str, str], data: st.DataObject
) -> None:
    secret, run, value = case
    limit = data.draw(st.sampled_from(places_outside(value, run)))
    for name, shown in answers([secret], value, limit).items():
        assert shows_base64(secret, shown.text) is None, (name, secret, value, limit, shown.text)


def test_the_oracle_sees_base64_and_not_its_ends() -> None:
    secret = "Zq9xK3mV7wPb"
    run = base64.b64encode(b"user:" + secret.encode()).decode()
    assert shows_base64(secret, f"x {run} y") is not None
    assert shows_base64(secret, "x [REDACTED] y") is None
