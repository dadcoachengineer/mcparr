"""Docker's own functions on random bytes, to compare two versions of the kind (#333, step 6).

``cases(seed, count)`` makes the inputs and ``answers(case)`` gives what Docker's functions return
for one, with nothing held and with values held that have many written forms. Run as a script, it
writes the answers of the ``mcparr`` on the path, so that two versions can be compared:

    PYTHONPATH=SRC python oracle_docker.py SEED COUNT OUT [FIRST LAST]

The inputs are bytes as Docker sends them (a framed log, a TTY's raw one, a health check's output)
and the names a container has. A third of the logs and health outputs cut a held value where
Docker or MCParr cuts text: at the 8 KiB of a line, at the 4,096 bytes of a health output, and at
the start of a stream; each in every form below, at every place of it. A run of hex digits before
the value shrinks to one marker once it is hidden, which brings the cut into view.

All values are fake.
"""

from __future__ import annotations

import base64
import html
import json
import random
import struct
import sys
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from mcparr.kinds import docker as dk
from mcparr.kinds.common import unfenced
from mcparr.safety.redact import REDACTED, HeldSecrets, holding, shows_other

VALUES = (
    "Zq7-fake-password-0000",
    "hunter2x",
    "Tr0ub4dor&3",
    "Ünïcode9-pässwörd",
    "ab12cd34ef56ab12cd34ef56ab12cd34",
    "p<w>'x\"9/a",
    "plex",
    "correct horse battery",
)
USER_NAMES = ("admin", "jsmith")
SCENARIOS = ("none", "held")
STAMP = b"2026-12-16T10:00:00.000000000Z "
PAD = "0123456789abcdef"
WORDS = (
    "failed",
    "login",
    "for",
    "user",
    "token",
    "refused",
    "Library",
    "scan",
    "completed",
    "from 192.0.2.50",
    "to 198.51.100.7:8080",
    "password=",
    "X-Api-Key:",
    "Authorization: Bearer",
    "https://tracker.example.net/announce?passkey=",
    "[2001:db8::5]:443",
    "jdoe@example.org",
)


def held_for(scenario: str) -> HeldSecrets:
    if scenario == "none":
        return HeldSecrets(())
    return HeldSecrets((*VALUES, *USER_NAMES), watch=USER_NAMES, user_names=USER_NAMES)


def _percent(value: str, safe: str = "") -> str:
    return quote(value, safe=safe)


def _every(value: str, make: Callable[[str], str]) -> str:
    return "".join(make(c) for c in value)


def _latin1(value: str) -> str:
    try:
        return "".join(f"%{b:02X}" for b in value.encode("latin-1"))
    except UnicodeEncodeError:
        return quote(value, safe="")


def forms(value: str) -> list[str]:
    """``value`` as an app may write it: the forms the masker's bar names (case, percent-encoding
    in UTF-8 and Latin-1, JSON escapes, HTML references, hidden characters in it) and Base64."""
    half = len(value) // 2
    return [
        value,
        value.upper(),
        value.lower(),
        value.title(),
        _percent(value),
        _percent(_percent(value)),
        "".join(f"%{b:02x}" for b in value.encode()),
        _latin1(value),
        json.dumps(value)[1:-1],
        _every(value, lambda c: f"\\u{ord(c):04x}"),
        _every(value, lambda c: f"\\u{ord(c):04X}"),
        value.replace("/", "\\/"),
        html.escape(value),
        _every(value, lambda c: f"&#{ord(c)};"),
        _every(value, lambda c: f"&#x{ord(c):x};"),
        _every(value, lambda c: f"&#{ord(c):08d};"),
        _every(value, lambda c: f"&#X{ord(c):X};"),
        value[:half] + "\u200b" + value[half:],
        value[:half] + "\u00ad" + value[half:],
        value[:half] + "\u2060" + value[half:],
        "\u200b".join(value),
        base64.b64encode(value.encode()).decode(),
        base64.b64encode(f"admin:{value}".encode()).decode(),
        f"Authorization: Basic {base64.b64encode(value.encode()).decode()}",
    ]


_CREDENTIAL_FORMS = frozenset(
    form for value in VALUES if len(value) >= 8 for form in forms(value) if len(form) >= 8
)


def _piece(rng: random.Random) -> str:
    kind = rng.random()
    if kind < 0.5:
        return rng.choice(forms(rng.choice((*VALUES, *USER_NAMES))))
    return rng.choice(WORDS)


def _text(rng: random.Random) -> str:
    glue = rng.choice((" ", " ", " ", "", "=", ":", "/"))
    return glue.join(_piece(rng) for _ in range(rng.randrange(1, 6)))


def _frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


def _hex(size: int) -> bytes:
    return (PAD * (size // len(PAD) + 1))[: max(size, 0)].encode()


def _cut_value(rng: random.Random) -> bytes:
    """A value in one of its forms, with some of the text that follows it."""
    value = rng.choice((*VALUES, *USER_NAMES))
    return (rng.choice(forms(value)) + rng.choice(('"', " end", "&x=1", ""))).encode()


def _long_line(rng: random.Random) -> bytes:
    """A line with a form of a value across the byte where the line is cut: ``pad`` comes first
    and makes the value end ``rng`` bytes before or after the cut."""
    said = b" OPDS Login failed for user "
    form = _cut_value(rng)
    split = rng.randrange(0, len(form) + 1)
    run = dk.MAX_LINE_BYTES - len(STAMP) - len(said) - split
    return STAMP + _hex(run) + said + form + rng.choice((b"", b"\r", b" tail" * 40))


def _first_line(rng: random.Random) -> bytes:
    """A line that starts inside a form of a value, at any place of it, an escape too."""
    form = _cut_value(rng)
    start = rng.randrange(0, len(form))
    return form[start:] + rng.choice((b" end", b" " + _text(rng).encode(), b""))


def _lines(rng: random.Random) -> list[bytes]:
    return [
        STAMP + _text(rng).encode() + rng.choice((b"", b"\r")) for _ in range(rng.randrange(1, 4))
    ]


def _log(rng: random.Random) -> dict[str, Any]:
    tty = rng.random() < 0.3
    lines = _lines(rng)
    kind = rng.random()
    first = rng.random() < 0.5
    if kind < 0.3:
        lines.insert(0 if first else len(lines), _long_line(rng))
    elif kind < 0.6:
        lines.insert(0, (b"" if first else STAMP) + _first_line(rng))
        if first and rng.random() < 0.5:
            lines[0] = STAMP + lines[0]
    elif kind < 0.7:
        lines.insert(0, _long_line(rng) + b"x" * rng.randrange(0, 20000))
    body = b"\n".join(lines) + rng.choice((b"\n", b"\n", b""))
    if tty:
        content = body
    else:
        # In frames of any size, which splits a line into partial messages where it falls.
        step = rng.choice((len(body) + 1, 16384, 9000, 5000, 100))
        content = b"".join(
            _frame(rng.choice((1, 1, 2)), body[i : i + step]) for i in range(0, len(body), step)
        )
    return {"kind": "log", "content": content.hex(), "tty": tty, "count": rng.choice((1, 3, 100))}


def _health(rng: random.Random) -> dict[str, Any]:
    if rng.random() < 0.6:
        # Docker's cut: 4,096 bytes, and "..." after them; a form of a value ends at it.
        form = _cut_value(rng).decode()
        split = rng.randrange(0, len(form) + 1)
        piece = form[:split].encode("utf-8")
        room = dk.MAX_HEALTH_OUTPUT_BYTES - len(piece) - 1
        output = (_hex(room) + b" " + piece).decode("utf-8", "replace") + "..."
        if rng.random() < 0.15:
            output = (_hex(room) + b" " + form.encode()).decode("utf-8", "replace")[:-1] + "..."
    else:
        output = _text(rng) + rng.choice(("", "...", " " + _text(rng)))
    return {"kind": "health", "value": output}


def _names(rng: random.Random) -> dict[str, Any]:
    # Under the 128 characters a name is cut at, so that what is cut is not what is compared.
    text = rng.choice(("-", "_", ".", "/")).join(
        rng.choice(
            [f for v in (*VALUES, *USER_NAMES) for f in forms(v) if len(f) <= 50]
            + ["sonarr", "media", "web", "db"]
        )
        for _ in range(rng.randrange(1, 3))
    )
    digest = "sha256:" + rng.choice(("0123456789abcdef" * 4, "ab" * 32))
    return {
        "kind": "names",
        "name": text,
        "image": rng.choice((text, f"{text}@{digest}", digest, f"reg.example.net/{text}:1")),
        "other": text[::-1],
    }


def sweep() -> list[dict[str, Any]]:
    """Cases that put the start and the middle of four forms of four values across each cut, one at
    a time: a line's 8 KiB (a first line of a stream or not), a health output's 4,096
    bytes, and the start of a stream's first line."""
    said = b" OPDS Login failed for user "
    made: list[dict[str, Any]] = []
    for value in (VALUES[0], VALUES[5], VALUES[7], USER_NAMES[0]):
        every = forms(value)
        for form in (every[i] for i in (0, 4, 13, 21)):
            data = form.encode()
            for split in sorted({1, len(data) // 2}):
                run = _hex(dk.MAX_LINE_BYTES - len(STAMP) - len(said) - split)
                line = STAMP + run + said + data + b" end\n"
                older = _frame(1, STAMP + b"an older line\n")
                made.append(_log_case(older + _frame(1, line), False))
                made.append(_log_case(_frame(1, line[: len(line) - 4]), False))
                made.append(_log_case(line, True))
                piece = form[:split]
                room = dk.MAX_HEALTH_OUTPUT_BYTES - len(piece.encode()) - 1
                output = (_hex(room) + b" " + piece.encode()).decode("utf-8", "replace")
                made.append({"kind": "health", "value": output + "..."})
                made.append(_log_case(_frame(1, STAMP + data[split:] + b" end\n"), False))
                made.append(_log_case(STAMP + data[split:] + b" end\n", True))
    return made


def _log_case(content: bytes, tty: bool) -> dict[str, Any]:
    return {"kind": "log", "content": content.hex(), "tty": tty, "count": 100}


def cases(seed: int, count: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)  # noqa: S311
    made = []
    for _ in range(count):
        roll = rng.random()
        made.append(_log(rng) if roll < 0.55 else _health(rng) if roll < 0.9 else _names(rng))
    return made


def _logs(case: dict[str, Any], dk: Any) -> dict[str, Any]:
    lines = dk.parse_logs(bytes.fromhex(case["content"]), case["tty"], case["count"])
    return {"times": [line.time for line in lines], "lines": [[ln.stream, ln.text] for ln in lines]}


def _naming(case: dict[str, Any], dk: Any) -> list[Any]:
    project, service = dk._compose(
        {dk.COMPOSE_PROJECT: case["name"], dk.COMPOSE_SERVICE: case["other"]}
    )
    nets = [
        dk._detail("main", {"NetworkSettings": {"Networks": {case[key]: {}}}}).networks
        for key in ("name", "other")
    ]
    detail = dk._detail(
        "main",
        {
            "Name": "/" + case["name"],
            "Config": {"Image": case["image"]},
            "State": {"Error": case["other"]},
            "Mounts": [{"Destination": "/" + case["name"]}],
        },
    )
    return [
        dk._name("/" + case["name"]),
        list(dk._image(case["image"])),
        project,
        service,
        nets,
        [m.destination for m in detail.mounts],
        detail.error,
        dk._summary({"Status": case["other"]}).status,
    ]


def answers(case: dict[str, Any], dk: Any = dk) -> dict[str, Any]:
    """What the functions of ``dk`` (the kind, or its copy of main) give for ``case`` under each
    scenario; an exception is its class."""
    found: dict[str, Any] = {}
    for scenario in SCENARIOS:
        with holding(held_for(scenario)):
            try:
                if case["kind"] == "log":
                    found[scenario] = _logs(case, dk)
                elif case["kind"] == "health":
                    found[scenario] = dk._health_message(case["value"])
                else:
                    found[scenario] = _naming(case, dk)
            except Exception as error:  # noqa: BLE001 - the class is compared, not the text
                found[scenario] = f"raised {type(error).__name__}"
    return found


def _parts(answer: Any) -> list[str]:
    """The texts of an answer, each fenced one without its fence; a list of lists is flattened."""
    if answer is None:
        return [""]
    if isinstance(answer, str):
        return [unfenced(answer) if answer.startswith("<<untrusted:") else answer]
    return [part for item in answer for part in _parts(item)]


def leaked(answer: Any) -> set[str]:
    """The forms (see :func:`forms`) of the held credentials that show in ``answer``, written out
    whole: eight characters or more, in any of the forms that the masker reads."""
    found: set[str] = set()
    for part in _parts(answer):
        read = html.unescape(part)
        found |= {form for form in _CREDENTIAL_FORMS if form in read}
    return found


def compare(old: Any, new: Any, *, dots: bool = True) -> str:
    """How ``new`` stands to ``old``, the answers of one scenario: ``same``, ``hides more`` (it
    differs and shows nothing ``old`` hides), ``shows more`` (a piece of it that ``old`` hides),
    or ``shape`` (not the same lines)."""
    if isinstance(old, dict) and isinstance(new, dict):
        # A time is Docker's, no secret: where main lost it (a line it showed as one marker), the
        # line keeps it.
        if len(old["times"]) != len(new["times"]) or any(
            a is not None and a != b for a, b in zip(old["times"], new["times"], strict=True)
        ):
            return "shape"
        kept = old["times"] != new["times"]
        found = compare(old["lines"], new["lines"], dots=dots)
        return "hides more" if found == "same" and kept else found
    end = "...<</>>"
    if (
        dots
        and isinstance(old, str)
        and isinstance(new, str)
        and new.endswith(end)
        and not old.endswith(end)
    ):
        # The three dots Docker adds to a cut output are given back after the masker has read the
        # text: where the redactor read them as the value of ``password=``, it hid them.
        found = compare(old, new.removesuffix(end) + "<</>>", dots=False)
        return "dots" if found in ("same", "hides more") else found
    before, after = _parts(old), _parts(new)
    if len(before) != len(after):
        return "shape"
    if old == new:
        return "same"
    if any(shows_other(a, b) for a, b in zip(after, before, strict=True)):
        # Where main cut a text at its length (its forms not read, so longer), what follows its cut
        # is not something it hid.
        cut = "…[truncated]"
        if any(b.endswith(cut) for b in before):
            return "past a cut"
        # Main fell back to one marker for a line (its bound, #134) that the masker shows with
        # each value in it masked: ``leaked`` is the yardstick for those.
        return "main hid it whole" if any(b == REDACTED for b in before) else "shows more"
    return "hides more"


def main(seed: int, count: int, path: str, first: int = 0, last: int | None = None) -> None:
    chosen = cases(seed, count)[first:last]
    with open(path, "w", encoding="utf-8") as handle:
        json.dump([answers(case) for case in chosen], handle, ensure_ascii=False)


if __name__ == "__main__":
    main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], *(int(a) for a in sys.argv[4:]))
