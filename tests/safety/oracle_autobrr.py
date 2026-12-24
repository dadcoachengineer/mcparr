"""Random networks and errors for autobrr's move (#333, step 7): the same case through the kind and
through the code it had before (``main_autobrr``), and what each answer shows that the other does
not.

A case is made from a seed alone. A network has up to seven identifying fields, with values of 1 to
16 characters, an invite command and the nested fields. An error is made of pieces: a value of the
network (in upper case, title case, percent-encoded, with HTML references, JSON escapes or a
zero-width character, with digits, a host label or punctuation beside it), two values glued
together, a login with a value in it, a host name, a release name, a held key, an address at a host,
a marker and plain words. Half of the cases use only the forms the code before found (``plain``):
only those are held to ``shows_other``, because the code before never found a value written in
another form, and the new code does.

Values that overlap at their ends (``abcdef`` and ``cdefgh``) are left out of these networks: the
code before removed them one after the other, and which it removed first depended on the hash seed
(#311), so what it shows is not one answer to compare with. The order tests of
``test_masker_autobrr`` hold those.

All values are fake, and the hosts are documentation ones.
"""

from __future__ import annotations

import random
import re
from collections import Counter
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Any
from urllib.parse import quote, unquote

from mcparr.safety.masker import _MARKER
from mcparr.safety.redact import _WORD_GAP, HeldSecrets, holding, shows_other, value_forms

LOWER = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"
ALPHABETS = (LOWER, LOWER + DIGITS, DIGITS, LOWER + LOWER.upper() + DIGITS, LOWER + "-_.!$")
KEYS = ("fake-api-key-0000", "ab12cd34ef56ab12cd34ef56ab12cd34", "fake-password-0000")
SHORT = ("plex", "movies")
USERS = ("admin", "mcparr", "dashboard")
SCENARIOS = ("none", "keys", "short")
NEIGHBOURS = ("", "", "", " ", "_", "-", ".", ":", "/", "x", "7", "\u00e9", "@", "=", ",")
WORDS = (
    "failed",
    "refused",
    "dial tcp",
    "lookup",
    "no such host",
    "Nickname",
    "ERROR :",
    "for",
    "user",
    "password",
    "login",
    "connect to",
)
HOSTS = (
    "irc.example.net",
    "ircd.example.org",
    "bnc.example.net:7000",
    "edge.example.com",
    "198.51.100.40",
    "192.0.2.77:6697",
    "2001:db8::7",
    "relay.example.net",
)
RELEASES = ("Show.Name", "Show.Name.S01E02.720p.WEB-DL-GRP", "A.B", "v1.2.3")
TAILS = ("", "", "", "1", "12", "007", "_", "_0", "x", "-2", ".example.net", ":6697", "\u0661")
HEADS = ("", "", "irc.", "ops@", "user:", "x", "~")
# The fields of a network that hold a host, a nick, and any other value.
ADDRESS_FIELDS = ("server", "bouncer_addr", "paddr", "pname")
NICK_FIELDS = ("nick", "current_nick", "preferred_nick", "account")
FIELDS = (*ADDRESS_FIELDS, *NICK_FIELDS, "pass", "invite", "password", "puser", "ppass")
SIZES = (1, 2, 3, 3, 3, 4, 4, 5, 6, 7, 7, 8, 9, 10, 12, 16)

type Case = dict[str, Any]


def _word(rng: random.Random, size: int, alphabet: str | None = None) -> str:
    return "".join(rng.choice(alphabet or rng.choice(ALPHABETS)) for _ in range(size))


SMALL = "abq_1"


def _value(rng: random.Random, kind: str, *, small: bool = False) -> str:
    if small:
        return _word(rng, rng.choice((1, 1, 2, 2, 3, 3, 3, 4, 5)), SMALL)
    size = rng.choice(SIZES)
    if kind == "host":
        if rng.random() < 0.15:
            return f"198.51.100.{rng.randrange(1, 250)}"
        labels = [_word(rng, max(1, size // 2), LOWER + DIGITS) for _ in range(rng.choice((1, 2)))]
        return ".".join([*labels, rng.choice(("example", "net", "org"))]) if size > 3 else labels[0]
    if kind == "nick":
        return _word(rng, size, rng.choice((LOWER, LOWER + DIGITS + "_", LOWER + LOWER.upper())))
    return _word(rng, size)


def _form(rng: random.Random, value: str, *, plain: bool) -> str:
    kind = rng.choice((0, 0, 0, 1, 1, 2, 3, 4, 5, 6, 7))
    if plain and kind not in (0, 1, 2, 6):
        kind = rng.choice((0, 1, 2, 6))
    if kind == 1:
        return value.upper()
    if kind == 2:
        return value.title()
    if kind == 3:
        return quote(value, safe="")
    if kind == 4:
        return quote(quote(value, safe=""), safe="")
    if kind == 5:
        return "".join(f"&#{ord(c)};" if rng.random() < 0.5 else c for c in value)
    if kind == 6 and len(value) > 2:
        at = rng.randrange(1, len(value))
        return value[:at] + "\u200b" + value[at:]
    if kind == 7:
        return "".join(f"\\u{ord(c):04x}" if rng.random() < 0.4 else c for c in value)
    return value


def _network(rng: random.Random, small: bool) -> tuple[dict[str, Any], list[str]]:
    """A network as ``/api/irc`` gives it, and the values it holds."""
    net: dict[str, Any] = {"name": "N"}
    values: list[str] = []
    for field in rng.sample(FIELDS, rng.randrange(1, 8)):
        if field in ADDRESS_FIELDS:
            value = _value(rng, "host", small=small)
        elif field in NICK_FIELDS:
            value = _value(rng, "nick", small=small)
        else:
            value = _value(rng, "x", small=small)
        if field == "invite":
            words = [value, *(_value(rng, "x", small=small) for _ in range(rng.randrange(0, 3)))]
            lead = rng.choice(("PRIVMSG Bot :!invite ", "/msg Announcer invite ", ""))
            net["invite_command"] = lead + rng.choice((" ", ";", ",")).join(words)
            values += words
            continue
        values.append(value)
        nested = {
            "account": ("auth", "account"),
            "password": ("auth", "password"),
            "paddr": ("proxy", "addr"),
            "puser": ("proxy", "user"),
            "ppass": ("proxy", "pass"),
            "pname": ("proxy", "name"),
        }
        if field in nested:
            outer, name = nested[field]
            net.setdefault(outer, {})[name] = value
        else:
            net[field] = value
    return net, values


def _piece(rng: random.Random, values: list[str], *, plain: bool) -> str:
    roll = rng.random()
    if roll < 0.5 and values:
        value = _form(rng, rng.choice(values), plain=plain)
        return rng.choice(NEIGHBOURS) + rng.choice(HEADS) + value + rng.choice(TAILS)
    if roll < 0.58 and len(values) > 1:
        first, second = rng.sample(values, 2)
        glue = rng.choice(("", "", "_", "."))
        return _form(rng, first, plain=plain) + glue + _form(rng, second, plain=plain)
    if roll < 0.66 and values:
        value = _form(rng, rng.choice(values), plain=plain)
        host = rng.choice(HOSTS)
        return rng.choice(
            (
                f"user:{value}@{host}",
                f"{value}:hunter2x@{host}",
                f"irc://{value}:{value}@{host}/",
                f"password={value}&x=1",
                f"{value}@{host}",
                f"socks5://{value}:px@{host}",
                f"login {value} password {value}",
            )
        )
    if roll < 0.74:
        return rng.choice(HOSTS)
    if roll < 0.78:
        return rng.choice(RELEASES)
    if roll < 0.86:
        key = _form(rng, rng.choice(KEYS + SHORT + USERS), plain=plain)
        return rng.choice(NEIGHBOURS) + key + rng.choice(("", "1", "x", "_"))
    if roll < 0.9:
        return f"{rng.choice(('ops', 'bob', 'jdoe'))}@{rng.choice(HOSTS)}"
    if roll < 0.93:
        return rng.choice(("[REDACTED]", "[REDACTED-HOST]", "[REDACTED-EMAIL]"))
    return rng.choice(WORDS)


def _overlap(values: list[str]) -> bool:
    """Whether two values end where the other starts (or one is inside the other), which the code
    before read in an order that the hash seed gave."""
    folded = [v.casefold() for v in set(values)]
    for first in folded:
        for second in folded:
            if first != second and (first in second or first[-3:] == second[:3]):
                return True
    return False


def cases(seed: int, count: int, *, overlaps: bool = False, small: bool = False) -> Iterator[Case]:
    """``count`` cases. With ``overlaps`` the values of a network may overlap; with ``small`` they
    are of 1 to 5 characters made of five letters, so that they overlap and glue often."""
    rng = random.Random(seed)  # noqa: S311
    made = 0
    while made < count:
        net, values = _network(rng, small)
        if not overlaps and _overlap(values):
            continue
        plain = made % 2 == 0
        pieces = [_piece(rng, values, plain=plain) for _ in range(rng.randrange(1, 8))]
        text = " ".join(pieces)
        if values and rng.random() < 0.15:
            text = f"{values[0]} {text}"
        yield {
            "kind": rng.choice(("net", "net", "net", "net", "chan", "rej", "name")),
            "net": net,
            "values": values,
            "text": text,
            "scenario": SCENARIOS[made % 3],
            "plain": plain,
        }
        made += 1


def held_for(scenario: str) -> HeldSecrets:
    if scenario == "none":
        return HeldSecrets(())
    if scenario == "keys":
        return HeldSecrets(KEYS)
    return HeldSecrets((*KEYS, *SHORT, *USERS), watch=USERS, user_names=USERS)


def answers(module: ModuleType, case: Case) -> list[str]:
    """What ``module``'s own functions return for ``case``: the texts of the fields the case's kind
    reads, each without its fence."""
    net, text = case["net"], case["text"]
    if case["kind"] == "net":
        found = module._networks([{**net, "connection_errors": [text]}])[0].errors
    elif case["kind"] == "chan":
        channel = module._networks(
            [{**net, "channels": [{"name": text, "connection_errors": [text]}]}]
        )
        found = [channel[0].channels[0].name, *channel[0].channels[0].errors]
    elif case["kind"] == "rej":
        # The name is the text too, as in an error that repeats it: a host-shaped run or a name
        # that MCParr does not store shows then (#443), which ``unexplained`` accepts.
        release = module._releases(
            [{"name": text, "rejections": [text], "indexer": {"name": text}}]
        )[0]
        found = [release.name, release.indexer, *release.rejections]
    else:
        item = module._filter({"name": text, "indexers": [{"name": text}]}, detail=False)
        found = [item.name, *item.indexers, module._networks([{**net, "name": text}])[0].name]
    return [_unfenced(x) for x in found]


def _unfenced(text: str | None) -> str:
    if text is None:
        return ""
    return re.sub(r"<<untrusted:[a-z0-9_.]*>>", "", text, count=1).removesuffix("<</>>")


def _shown_values(text: str, values: list[str], extra: tuple[str, ...]) -> set[str]:
    """The values (of the network and held) that ``text`` shows in any of their written forms."""
    low = f"{text}\n{unquote(text)}".lower()
    found = set()
    for value in [*values, *extra]:
        for form in value_forms(value):
            if len(form) < 4:
                pattern = rf"(?<![a-z0-9]){re.escape(form.lower())}(?![a-z0-9])"
                hit = re.search(pattern, low) is not None
            else:
                hit = form.lower() in low
            if hit:
                found.add(value)
                break
    return found


def reveals(now: str, was: str) -> bool:
    """Whether ``now`` shows a character that ``was`` hid. Both are the same text with some runs
    replaced by markers, so what ``now`` shows, read without its markers, must be a part of what
    ``was`` shows, in order, if it hides at least as much."""
    left = iter(_MARKER.sub("", was))
    return not all(char in left for char in _MARKER.sub("", now))


def compare(
    old: Callable[[Case], list[str]],
    new: Callable[[Case], list[str]],
    seed: int,
    count: int,
    *,
    overlaps: bool = False,
    small: bool = False,
    shown: list[tuple[int, str, str, str, list[str]]] | None = None,
) -> Counter[str]:
    """Each case through both. Counted: ``same`` answers, ``hides_no_less`` (they differ and the new
    one shows nothing the old hid), ``shows_other`` (a plain case where the new one shows a piece
    the old hid) and ``shows_value`` (the new one shows a value in a form the old did not)."""
    stats: Counter[str] = Counter()
    for index, case in enumerate(cases(seed, count, overlaps=overlaps, small=small)):
        values = case["values"] if case["kind"] in ("net", "chan") else []
        extra = {"none": (), "keys": KEYS}.get(case["scenario"], (*KEYS, *SHORT, *USERS))
        with_held = held_for(case["scenario"])
        with holding(with_held):
            before, after = old(case), new(case)
        for was, now in zip(before, after, strict=True):
            if was == now:
                stats["same"] += 1
                continue
            other = case["plain"] and shows_other(now, was)
            newly = _shown_values(now, values, extra) - _shown_values(was, values, extra)
            value = bool(newly)
            more = reveals(now, was)
            if (other or value or more) and shown is not None:
                shown.append((index, case["text"], was, now, sorted(newly)))
            stats["shows_other"] += bool(other)
            stats["shows_value"] += value
            stats["shows_more"] += more
            stats["hides_no_less"] += not other and not value
    return stats


_HOST_SHAPED = re.compile(r"[A-Za-z0-9\u0660-\u0669-]+(?:\.[A-Za-z0-9\u0660-\u0669-]+)+")


_RELEASE_WORDS = [re.compile(rf"(?<![A-Za-z0-9]){re.escape(r)}(?![A-Za-z0-9])") for r in RELEASES]


# What the cases write around a value, which a piece may hold without holding a value: their fixed
# host names and labels, their release names, a login's names.
_BENIGN = re.compile(
    "|".join(
        re.escape(word)
        for word in sorted(
            (*RELEASES, *HOSTS, "example", "irc", "ircd", "bnc", "edge", "relay", "net", "org"),
            key=len,
            reverse=True,
        )
    )
    + "|com|user|ops|bob|jdoe",
    re.IGNORECASE,
)
_CHUNK = 3


def holds_a_value(piece: str) -> bool:
    """Whether ``piece`` holds ``_CHUNK`` characters in a row of a key, a short word or a user name
    that the cases hold, in any case, once the fixed words the cases write around a value are taken
    out. The cases' random host labels hold 2 characters of a value by chance (19 of 133 pieces over
    6,000 cases), so a chunk of 2 would flag them; 3 flags none of them and every key, word and
    name written into a piece."""
    rest = _BENIGN.sub(" ", piece).lower()
    return any(
        value.lower()[i : i + _CHUNK] in rest
        for value in (*KEYS, *SHORT, *USERS)
        for i in range(len(value) - _CHUNK + 1)
    )


def unexplained(shown: list[tuple[int, str, str, str, list[str]]]) -> list[tuple[int, str, str]]:
    """The differences of ``compare`` (its ``shown``) with a piece that the new answer shows and
    the old one hid, and that is neither a host-shaped run nor a release name that MCParr does not
    store (#443), or that holds 2 characters in a row of a key, a short word or a user name: the
    only kind of piece a name that is the error's text may show more of."""
    left = []
    for index, _text, was, now, newly in shown:
        gaps = _WORD_GAP.sub(" ", was)
        own = set(gaps.split())
        pieces = [p for p in _WORD_GAP.sub(" ", now).split() if p not in own and p not in gaps]
        for piece in pieces:
            explained = _HOST_SHAPED.search(piece) is not None or any(
                r.search(piece) for r in _RELEASE_WORDS
            )
            if not explained or holds_a_value(piece):
                left.append((index, was, now))
                break
        else:
            if newly:
                left.append((index, was, now))
    return left
