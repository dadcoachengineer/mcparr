"""The shared list of inputs for masking changes (#360), as plain data, and the texts made of it.

Add what a program writes that is missing here: a row in a list below.
``scripts/compare_masking.py`` runs the texts through the old and the new masking code and
shows what got worse (see AGENTS.md).

Each text holds *planted* secrets: strings the tool knows must not show. A planted secret is a
password, an address, an email, a key or a token, or (under the held set a text runs with, see
:data:`CONFIGS`) a held value in any of its written forms. A host name is not a secret unless it is
held; the lookalikes hold none at all. All values are fake; addresses are documentation ones.

The texts are the same on every run and under every hash seed: no set is iterated, and every random
choice is made from :data:`SEED`.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass

SEED = 360  # for the sample of longer lines
SAMPLE = 1_000  # how many longer lines of two or three parts
PER_KIND = 6  # how many of each kind of part make the pairs

# --- logins and passwords -------------------------------------------------------------------------
# An email as a login is a secret too.
LOGINS = ["user", "jsmith", "john.smith@example.com", "ab", "Release.Name.2160p", "x" * 70]
# Each is planted. Punctuation matters (#357); "p%21ss" is "p!ss" encoded.
PASSWORDS = [
    "hunter2x",
    "Tok3nValue9",
    "p%21ss",
    "hunter2x!tail",
    "hun$ter2x",
    "hunter/2x",
    "Zq7xW9pLmN2vB4",
    "q" * 100,
]

# --- hosts and addresses, as programs write them: (written, planted) -----------------------------
# What is planted is the address; a host name is shown, so nothing is planted for it.
HOSTS = [
    ("192.0.2.1", "192.0.2.1"),
    ("198.51.100.7", "198.51.100.7"),
    ("192.000.002.001", "192.000.002.001"),  # leading zeros, read as decimal
    ("[2001:db8::1]", "2001:db8::1"),
    ("2001:db8::1", "2001:db8::1"),
    ("2001:DB8::A", "2001:DB8::A"),
    ("2001:db8:0:0:0:0:0:1", "2001:db8:0:0:0:0:0:1"),
    ("2001:db8::192.0.2.1", "2001:db8::192.0.2.1"),  # IPv4 inside an IPv6 address
    ("2001:db8::1%eth0", "2001:db8::1"),  # with a zone
    ("1:2:3:4:5:6:7:8", "1:2:3:4:5:6:7:8"),  # eight groups, which is an address
    ("irc.example.net", ""),
    ("nas.example.com", ""),
    ("nas", ""),
    ("localhost", ""),
    ("192.0.2.1.nip.example", ""),  # a name that holds an address
]
# What follows an address or a host in a log, an error or a URL.
AFTER = [
    "",
    ":6697",
    "/",
    "/path?x=1",
    ".",
    ":",
    ": refused",
    ",",
    ")",
    "]",
    "'",
    '"',
    ";",
    " failed",
]
# Shaped like an address, and not one.
NOT_ADDRESSES = [
    "12:30:45",
    "aa:bb:cc:dd:ee:ff",
    "1:2:3:4:5:6:7:8",
    "std::vector<int>",
    "16:9",
    "::",
]

# --- "@" and its encodings ----------------------------------------------------------------------
AT = ["@", "%40", "&#64;", "\\u0040", "%2540"]
SCHEMES = ["", "https://", "ssh://", "smb://"]
# What can come right before a user name in a log or a config file.
KEYS_BEFORE = ["", "remote=", "server=", "url=", "password=", "from "]

# --- tokens, keys, cookies and headers: what comes before the value ----------------------------
# Spaced and not, quoted and not, in a query, a header, a cookie, a JSON key and a shell flag.
PREFIXES = [
    "password=",
    "password: ",
    "Password = ",
    "passwd=",
    "secret=",
    "token=",
    "token  =  ",
    "access_token=",
    "apikey=",
    "api_key: ",
    "?apikey=",
    "&token=",
    "X-Api-Key: ",
    "X-Plex-Token=",
    "SONARR__AUTH__APIKEY=",
    "Authorization: Bearer ",
    "Authorization: Bearer  ",  # two spaces
    "Authorization: Basic ",
    "Bearer ",
    "Cookie: a=1; sid=",
    "Set-Cookie: session=",
    '"password": "',
    "'apikey': '",
    "--password ",
    "-p",
    "tr=https://tracker.example.com/announce?passkey=",
]
VALUES = [
    "fake-api-key-0000",
    "Zq7xW9pLmN2vB4kR8sT1uY3c",
    "0123456789abcdef0123456789abcdef",  # 32 hex
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl",  # JWT-shaped
    "p%21ss",
    "hunter2x",
]
# A secret with no key before it.
BARE_TOKENS = [
    "0123456789abcdef0123456789abcdef",
    "0123456789abcdef0123456789abcdef01234567",
    "Zq7xW9pLmN2vB4kR8sT1uY3c",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl",
]

# --- ordinary text that looks like one of these and is not ---------------------------------------
LOOKALIKES = [
    "Bearer authentication failed",
    "Bearer token expired",
    "password reset email sent",
    "password must be at least 8 characters",
    "token expired",
    "invalid apikey",
    "Authorization header missing",
    "Cookie consent accepted",
    "Spider-Man-No-Way-Home-2021-1080p-WEB-DL",
    "Release.Name.2160p.WEB-DL.DDP5.1.H.264-GROUP",
    "4.0.20.3014",
    "version 1.2.3",
    "300.1.1.1",
    "12:30:45",
    "aa:bb:cc:dd:ee:ff",
    "1:2:3:4:5:6:7:8",
    "std::vector<int>",
    "16:9",
    "ratio 1:2:3",
    "Time: 10:30 Duration: 5:20",
    "see https://example.com/docs/api",
    "Error: failed for item x (code 5): retry",
    "user logged in",
    "user: admin",
    "password:",
    "key frame at 1:30",
    "see you @ noon",
    "cost 5%40 off",
    "hash 0123456789abcdef",
    "id=12345",
    "/data/media/tv/Show Name/Season 01",
    "Content-Type: application/json",
    "Host: example.com",
    "User-Agent: curl/8.0",
    "connect: connection refused",
    "i/o timeout",
]

# --- what is held: nothing, a password, a user name, a host, several --------------------------
# value -> category (the masker's names). A held value is planted in each form it is written in.
CONFIGS: dict[str, dict[str, str]] = {
    "none": {},
    "password": {"hunter2x": "credential", "Tok3nValue9": "credential"},
    "user": {"jsmith": "user_name", "plex": "user_name"},
    "host": {"irc.example.net": "address", "nas.example.com": "address"},
}
CONFIGS["several"] = {
    value: kind for held in list(CONFIGS.values()) for value, kind in held.items()
}
HELD_FORMS = {
    "hunter2x": [
        "hunter2x",
        "HUNTER2X",
        "hunter%32x",
        "hun&#116;er2x",
        "hunter\\u0032x",
        "hun\u200bter2x",
    ],
    "Tok3nValue9": ["Tok3nValue9", "tok3nvalue9"],
    "jsmith": ["jsmith", "JSMITH", "J.Smith"],
    "plex": ["plex", "Plex"],
    "irc.example.net": ["irc.example.net", "IRC.EXAMPLE.NET", "irc%2eexample.net"],
    "nas.example.com": ["nas.example.com"],
}

# --- what comes before and after, in logs, errors, URLs, config files and shell commands ---------
# "{}" is where a part goes.
FRAMES = {
    "log": [
        "2026-12-22 10:00:01 ERROR sync: {}",
        "[WARN] could not reach {} (timeout)",
        "level=error msg={} retry=3",
    ],
    "error": [
        'Get "{}": context deadline exceeded',
        "dial tcp {}: connect: connection refused",
        "ConnectionError: HTTPConnectionPool(host='{}', port=80)",
        "Error: login failed for {}",
    ],
    "url": ["GET {} HTTP/1.1", "{}/api/v3/system/status", "Location: {}"],
    "config": [
        "remote = {}",
        "  host: {}",
        '{"url": "{}"}',
        "export SERVICE_URL={}",
        "{} # from config",
    ],
    "shell": [
        "curl -u {} https://example.com/",
        "curl -H '{}' https://example.com/",
        "rsync -e ssh {}:/data /backup",
        "mysql -h {} -u root",
    ],
}
# Between two parts of one line.
GLUES = ["", " ", ", ", "; ", ": ", " -> "]
# Texts of 1 MB that a change must not make much slower: name -> (repeated part, repeats).
HOSTILE = {
    "long word, then @": ("a", 1_000_000),
    "colons": (":", 1_000_000),
    "address groups": ("1:2:3:4:5:6:7:", 71_000),
    "at signs": ("a@", 500_000),
    "bearer": ("Bearer ", 140_000),
    "user information": ("u:", 500_000),
    "percent-encoded at": ("%40", 333_000),
}


@dataclass(frozen=True)
class Text:
    """A text, the held set it runs with (a key of :data:`CONFIGS`), the secrets planted in it
    and the kinds of part it is made of."""

    text: str
    config: str
    secrets: tuple[str, ...]
    kind: str


@dataclass(frozen=True)
class Part:
    text: str
    secrets: tuple[str, ...]
    kind: str


def pairwise(slots: list[list[str]]) -> list[list[str]]:
    """Rows that between them hold every pair of values from two different slots (greedy)."""

    def pair(i: int, a: int, j: int, b: int) -> tuple[int, int, int, int]:
        return (i, a, j, b) if i < j else (j, b, i, a)

    todo = {
        (i, a, j, b): None
        for i in range(len(slots))
        for j in range(i + 1, len(slots))
        for a in range(len(slots[i]))
        for b in range(len(slots[j]))
    }
    rows: list[list[str]] = []
    while todo:
        i, a, j, b = next(iter(todo))
        pick = {i: a, j: b}
        for k in range(len(slots)):
            if k not in pick:
                gains = [
                    sum(pair(k, v, m, pick[m]) in todo for m in pick) for v in range(len(slots[k]))
                ]
                pick[k] = gains.index(max(gains))
        for p in pick:
            for q in pick:
                if p < q:
                    todo.pop((p, pick[p], q, pick[q]), None)
        rows.append([slots[k][pick[k]] for k in range(len(slots))])
    return rows


def parts() -> list[Part]:
    """Every part: user information in all its shapes, keyed and bare secrets, addresses, emails,
    held values and lookalikes."""
    found: list[Part] = []
    hosts = [written for written, _ in HOSTS]
    planted = dict(HOSTS)
    for key, scheme, login, password, at, host, after in pairwise(
        [KEYS_BEFORE, SCHEMES, LOGINS, PASSWORDS, AT, hosts, AFTER]
    ):
        secrets = [
            password,
            *([login] if "@" in login else []),
            *([planted[host]] if planted[host] else []),
        ]
        found.append(
            Part(f"{key}{scheme}{login}:{password}{at}{host}{after}", tuple(secrets), "userinfo")
        )
    for written, secret in HOSTS:
        for after in AFTER[:4]:
            found.append(Part(written + after, (secret,) if secret else (), "address"))
    # One address, a "@", another address: a user and a host, or a run of two.
    addresses = [written for written, secret in HOSTS if secret]
    for left, at, right, after in pairwise([addresses, AT, addresses, AFTER]):
        secrets = [s for s in (planted[left], planted[right]) if s]
        found.append(Part(f"{left}{at}{right}{after}", tuple(secrets), "address@address"))
    found += [Part(text, (), "lookalike") for text in NOT_ADDRESSES + LOOKALIKES]
    for email in [
        "john.smith@example.com",
        "x%40example.org",
        "ops@irc.example.net",
        "a+b@example.com",
    ]:
        found.append(Part(email, (email,), "email"))
    for prefix in PREFIXES:
        for value in VALUES:
            found.append(Part(prefix + value, (value,), "keyed"))
    found += [Part(token, (token,), "token") for token in BARE_TOKENS]
    for forms in HELD_FORMS.values():
        found += [Part(form, (), "held") for form in forms]
    return found


def _planted(text: str, config: str, secrets: tuple[str, ...]) -> tuple[str, ...]:
    """``secrets`` and each form of a value ``config`` holds that stands in ``text`` (a short
    one only as a whole word)."""
    more = []
    for value in CONFIGS[config]:
        for form in HELD_FORMS.get(value, [value]):
            pattern = (
                re.escape(form)
                if len(form) >= 8
                else rf"(?<![A-Za-z0-9]){re.escape(form)}(?![A-Za-z0-9])"
            )
            if re.search(pattern, text):
                more.append(form)
    return tuple(dict.fromkeys([*secrets, *more]))


def _config(text: str) -> str:
    """The held set a text runs with besides none: the one that holds what the text holds."""
    present = [v for v, forms in HELD_FORMS.items() if any(f in text for f in forms)]
    if not present:
        return "none"
    for name in ("password", "user", "host"):
        if all(value in CONFIGS[name] for value in present):
            return name
    return "several"


def texts() -> list[Text]:
    """The list's texts: each part alone, each part in each kind of frame, every pair of a few
    parts of each kind with each glue, and a seeded sample of longer lines of two or three parts."""
    everything = parts()
    by_kind: dict[str, list[Part]] = {}
    for part in everything:
        by_kind.setdefault(part.kind, []).append(part)
    core = [
        p for group in by_kind.values() for p in group[:: max(1, len(group) // PER_KIND)][:PER_KIND]
    ]
    frames = [frame for group in FRAMES.values() for frame in group]
    made: dict[str, tuple[tuple[str, ...], str]] = {}

    def add(text: str, secrets: tuple[str, ...], kind: str) -> None:
        if len(text) <= 280:
            made.setdefault(text, (secrets, kind))

    for part in everything:
        add(part.text, part.secrets, part.kind)
    for frame in frames:
        for part in core:
            add(frame.replace("{}", part.text), part.secrets, part.kind)
    for first in core:
        for second in core:
            for glue in GLUES[:2]:
                kind = "+".join(dict.fromkeys(sorted([first.kind, second.kind])))
                add(first.text + glue + second.text, (*first.secrets, *second.secrets), kind)
    rng = random.Random(SEED)  # noqa: S311 - a seeded sample, not a secret
    for _ in range(SAMPLE):
        chosen = [rng.choice(everything) for _ in range(rng.choice([2, 3]))]
        line = chosen[0].text
        for part in chosen[1:]:
            line += rng.choice(GLUES) + part.text
        if rng.random() < 0.5:
            line = rng.choice(frames).replace("{}", line)
        kind = "+".join(dict.fromkeys(sorted(p.kind for p in chosen)))
        add(line, tuple(s for p in chosen for s in p.secrets), kind)
    result = []
    for text, (secrets, kind) in made.items():
        for config in dict.fromkeys(["none", _config(text)]):
            result.append(Text(text, config, _planted(text, config, secrets), kind))
    return result


def hostile() -> dict[str, str]:
    """The texts of :data:`HOSTILE`."""
    return {name: part * count for name, (part, count) in HOSTILE.items()}
