"""The functions of the kinds and the service that take text from outside, run on random texts
(#379).

``outputs(value, held)`` gives what each function returns for ``value``, as a string, with nothing
held (``held`` False) or with the values of ``HELD`` held. ``texts(seed, count)`` makes the texts:
a login or a value with an ``&`` (#357, #364) joined to a form that only a fix since f2c9936 hides
(``sid_1: x!tail``), and to a held value glued to either. Run as a script it writes the outputs of
the ``mcparr`` on the path to a file, so that two versions can be compared:

    PYTHONPATH=SRC:tests python oracle_kinds.py SEED COUNT OUT

All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import json
import random
import sys
from collections.abc import Callable
from contextlib import nullcontext
from urllib.parse import quote

from mcparr.kinds import autobrr, docker, tdarr
from mcparr.kinds.common import bounded_text, message, text
from mcparr.safety import redact as redactor
from mcparr.safety.masker import Category, Declared, Literal, mask, mask_text
from mcparr.safety.redact import HeldSecrets, holding, redact, scrub_held, trim_held
from mcparr.service import _activity_arguments, _error_result, _held_label
from safety import shapes_logins

# A kind that has moved to the shared masker, for the functions that take its path.
MOVED = "sonarr"

# Letters and digits, and values with a mark that only a fix since f2c9936 holds in some form.
HELD = [
    "hunter2x",
    "S3cr3t",
    "Tr0ub4dor",
    "irc.example.net",
    "jsmith",
    "&knwP",
    "Hunter2Hunter2!",
    "p<w>'x\"9",
    "50%25ab",
    "Ünïcode9",
    "a&b!c",
]
_USERS = ["jsmith"]
_AMPERSANDS = [
    "password=a&b",
    "?token=fake&pass0000&page=2",
    "?api_key=a&b&Authorization=ab%26cd",
    "secret: &fake0000",
    "password=abc&flag",
    "apikey=x&amp;y",
    "Authorization: Bearer abc123!def&",
    "password=hunter2x&b",
    "token=a&hunter2x&c",
]
_SINCE_F2C9936 = [
    "sid_1: x!tail",
    "sid_1 = Tr0ub4dor",
    "sid_1: S3cr3t!tail",
    "X-Plex-Token : x&y",
    "QBT_SID_8080=fake&pass0000",
    "x Bearer abcdef123456!rest y",
    "Set-Cookie: sid_1=abc123",
]
_HELD_GLUED = [
    "user:hunter2x!tail@irc.example.net",
    "jsmith:hunter2x@localhost",
    "hunter2x!user:p!w@192.0.2.1",
    "user:S3cr3t@postgres:5432",
    "password=Tr0ub4dor&b",
    "irc.example.net:hun$ter@2001:db8::1",
    "jsmith:p!w@db.example.com",
    "S3cr3tsid_1: x!tail",
]
MAX_TEXT = 120
_NAMES = ["key=", "user:", "password=", "token=", "sid_1: ", "", "&", "x", "zt4rw", "id="]
_TAILS = ["", "&page=2", " sid_1: Qz5voyjz&page=2", "!tail", "%2521", "@db.example.com", "&amp;"]
_GLUES = ["", " ", " ", "&", ",", "/", ":", "\t"]


def _form(rng: random.Random, value: str) -> str:
    """``value`` as an app may write it: as it is, percent-encoded (once or twice), HTML-escaped,
    or with a few characters glued to it."""
    kind = rng.choice([0, 1, 1, 1, 2, 2, 2, 2, 3, 4, 5])
    if kind == 1:
        return quote(value, safe="")
    if kind == 2:
        return quote(quote(value, safe=""), safe="")
    if kind == 3:
        return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    glue = "".join(rng.choice("0123456789abcdefXYZ!&") for _ in range(rng.randrange(0, 6)))
    return glue + value if kind == 4 else value + glue if kind == 5 else value


_RUN = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _run(rng: random.Random, low: int, high: int) -> str:
    return "".join(rng.choice(_RUN) for _ in range(rng.randrange(low, high)))


_WORDS = ["failed", "to", "fetch", "error", "while", "reading", "request", "from", "client"]


def _glued(rng: random.Random) -> str:
    """A held value in a form that only a fix since f2c9936 holds (percent-encoded twice, or
    HTML-escaped), with a run of letters and digits glued before it (after a name and an ``&``)
    and one after it, in a line of plain words: the redactor must pick between its outputs, and
    one of them shows a piece that another hides, so it masks the whole text. About 1 in 130 are
    masked whole by main."""
    value = rng.choice(HELD[5:] if rng.random() < 0.85 else HELD)
    form = rng.choice([quote(quote(value, safe=""), safe=""), quote(value, safe="")])
    if rng.random() < 0.3:
        form = value.replace("&", "&amp;")
    out = rng.choice(["", "key=", "key=&", "&", "x=a&"]) + _run(rng, 1, 9) + form
    out += rng.choice([_run(rng, 1, 5), f" {_run(rng, 3, 6)}&knwP", f" {_run(rng, 3, 6)}&page=2"])
    words = [rng.choice(_WORDS) for _ in range(rng.randrange(0, 3))]
    return " ".join([*words[:1], out, *words[1:]])


def _held_piece(rng: random.Random) -> str:
    return rng.choice(_NAMES) + _form(rng, rng.choice(HELD)) + rng.choice(_TAILS)


def texts(seed: int, count: int) -> list[str]:
    """``count`` texts for ``seed``, the same on every run."""
    rng = random.Random(seed)  # noqa: S311
    found: list[str] = []
    for _ in range(count):
        if rng.random() < 0.6:
            found.append(_glued(rng)[:MAX_TEXT])
            continue
        pieces: list[str] = []
        for _ in range(rng.choice([1, 1, 1, 1, 2, 3])):
            kind = rng.random()
            if kind < 0.5:
                pieces.append(_glued(rng))
            elif kind < 0.58:
                pieces.append(_held_piece(rng))
            elif kind < 0.66:
                pieces.append(rng.choice(shapes_logins.texts(rng.randrange(10**9), 1)))
            elif kind < 0.7:
                pieces.append(rng.choice(_AMPERSANDS))
            elif kind < 0.85:
                pieces.append(rng.choice(_SINCE_F2C9936))
            else:
                pieces.append(rng.choice(_HELD_GLUED))
        out = pieces[0]
        for piece in pieces[1:]:
            out += rng.choice(_GLUES) + piece
        # Short enough that no function cuts its output (a longer one shows what lies past a cut).
        found.append(out if len(out) <= MAX_TEXT else out[:MAX_TEXT])
    return found


_CUTS = [64, 120, 300, 500, 1000, 2000]
_LONG = [
    "u:P!{}@192.0.2.7",
    "user:P!{}@db.example.com",
    "user:hunter2x!{}@192.0.2.9",
    "user:P!{}@localhost",
    "password=a&{}",
]


def cut_texts(seed: int, count: int) -> list[str]:
    """``count`` texts for the cut to length: a login or a value that the last step hides, of up to
    250 characters, then words, then a piece that main's picks mask, near a length where one of the
    functions cuts. What the step hides takes less room, so the cut reaches further into the text
    than main's does (#379)."""
    rng = random.Random(seed)  # noqa: S311
    found: list[str] = []
    for _ in range(count):
        limit = rng.choice(_CUTS)
        size = min(rng.choice([8, 30, 90, 150, 250]), limit // 2)
        out = rng.choice(_LONG).format("".join(rng.choice("abXY09!/$") for _ in range(size)))
        at = limit + rng.randint(-60, 40)
        while len(out) < at:
            out += " " + rng.choice(_WORDS)
        out += " " + (_glued(rng) if rng.random() < 0.8 else rng.choice(_HELD_GLUED))
        found.append(out + " end" * rng.choice([0, 30]))
    return found


def functions(value: str, held: HeldSecrets | None) -> dict[str, Callable[[], str]]:
    secrets = [HELD[0], "ab12cd34"]
    network = Declared(
        tuple(sorted({autobrr._literal(v, Category.CREDENTIAL) for v in secrets}, key=repr))
    )
    lines = [value, "frame= 12 fps=5 time=00:00:01.00", value]
    raw = value.encode("utf-8")
    guard = held if held is not None else HeldSecrets([])
    names = HELD if held is not None else []
    declared = Declared(tuple(Literal(name, Category.CREDENTIAL) for name in names))
    return {
        "redact": lambda: redact(value),
        "masker": lambda: str(mask(value, declared)),
        "redact.scrubbed": lambda: redact(scrub_held(value)),
        "redact.trimmed": lambda: redact(trim_held(value, start=True, end=True, least=2)),
        "common.text": lambda: str(text("s", "f", value)),
        "common.declared": lambda: str(text("s", "f", value, declared=declared)),
        "common.message": lambda: str(message("s", "f", value)),
        "common.bounded_text": lambda: str(bounded_text("s", "f", lambda: text("s", "f", value))),
        "masker.text.64": lambda: str(mask_text(value, max_length=64)),
        "masker.text.300": lambda: str(mask_text(value, max_length=300)),
        "masker.lines.120": lambda: str(mask_text(value, lines=True, max_length=120)),
        "common.moved.64": lambda: str(text(MOVED, "f", value, max_length=64)),
        "common.moved.300": lambda: str(text(MOVED, "f", value)),
        "common.then_edge": lambda: str(
            text(MOVED, "f", value, max_length=120, then=lambda t: t, edge="end", edge_least=2)
        ),
        "common.declared.64": lambda: str(text("s", "f", value, declared=declared, max_length=64)),
        "autobrr.errors": lambda: json.dumps(autobrr._errors("error", [value], network)),
        "docker.line": lambda: _docker(raw),
        "docker.health": lambda: str(docker._health_message(f"{value} {'y' * 4096}...")),
        "tdarr.decoded": lambda: repr(tdarr._report_decoded({"text": "\n".join(lines)})),
        "tdarr.error": lambda: _tdarr_error(value),
        "tdarr.stored_name": lambda: str(tdarr._stored_name(value)),
        "tdarr.job": lambda: _job(value),
        "service.label": lambda: _held_label(guard, value),
        "service.activity": lambda: _activity_arguments(guard, {"a": value}),
        "service.error": lambda: _error_text(value, held),
    }


def _tdarr_error(value: str) -> str:
    """Tdarr's error line of a report, as main (which read a list of lines) or this checkout."""
    old = getattr(tdarr, "_error", None)
    if old is not None:
        return str(old([f"error: {value}"]))
    return str(tdarr._report_error({"text": f"error: {value}"}))


def _docker(raw: bytes) -> str:
    line = docker._line(None, b"2026-12-01T10:00:01Z " + raw)
    return f"{line.time} {line.text}"


def _job(value: str) -> str:
    name = tdarr.ReportName(name="n", kind="transcode", job_id="1", started=None)
    # Main's Tdarr bound its job; this one masks as it reads: the same call, two names.
    make = getattr(tdarr, "_bounded_job_report", None) or tdarr._job_report
    job = make(name, {"text": value + "\nline two"}, 5, [100_000])
    return json.dumps(job.lines)


def cut(name: str, output: str) -> bool:
    """Whether ``output`` of ``name`` may be cut at its limit, so that what it shows is not
    comparable with another's (the other's marker is longer or shorter)."""
    return name == "service.label" and len(output) >= 60


def _error_text(value: str, held: HeldSecrets | None) -> str:
    result = _error_result(value, held)
    block = result.content[0]
    return str(getattr(block, "text", ""))


def outputs(value: str, *, held: bool) -> dict[str, str]:
    """What each function gives for ``value``; an exception is given as its class."""
    secrets = HeldSecrets(HELD, user_names=_USERS) if held else None
    found: dict[str, str] = {}
    with holding(secrets) if secrets is not None else nullcontext():
        for name, call in functions(value, secrets).items():
            try:
                found[name] = call()
            except Exception as error:  # noqa: BLE001 - the class is compared, not the text
                found[name] = f"raised {type(error).__name__}"
    return found


def whole_masked(seed: int, count: int, which: str = "redact") -> list[str]:
    """``count`` texts of several words that ``redact`` (or the masker, for ``which`` ``masker``)
    masks whole with the values of ``HELD`` held and no last step (what main gives): what a pick
    among outputs gives."""
    rng = random.Random(seed)  # noqa: S311
    found: list[str] = []
    declared = Declared(tuple(Literal(name, Category.CREDENTIAL) for name in HELD))
    token = redactor._LAST_STEP.set(False)
    try:
        with holding(HeldSecrets(HELD, user_names=_USERS)):
            while len(found) < count:
                for value in texts(rng.randrange(10**9), 200):
                    if len(value.split()) < 3:
                        continue
                    if (
                        (redact(value) == "[REDACTED]")
                        if which == "redact"
                        else (mask(value, declared) is None)
                    ):
                        found.append(value)
    finally:
        redactor._LAST_STEP.reset(token)
    return found[:count]


def main(seed: int, count: int, path: str, source: str = "") -> None:
    values = (
        json.load(open(source, encoding="utf-8")) if source else texts(seed, count)  # noqa: SIM115
    )
    rows = [[value, outputs(value, held=False), outputs(value, held=True)] for value in values]
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(rows, handle)


if __name__ == "__main__":
    if sys.argv[1] == "whole":
        with open(sys.argv[4], "w", encoding="utf-8") as out:
            json.dump(whole_masked(int(sys.argv[2]), int(sys.argv[3]), sys.argv[5]), out)
    else:
        main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], *sys.argv[4:])
