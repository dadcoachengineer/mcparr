"""The parts the texts of ``shapes_build`` are made of (#360): user information in every pair of
kinds (``rows: sampled``) and in a few full crossings, addresses, keys, tokens, emails, held
values and lookalikes. Each part is tagged with the kind of each piece it is made of."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import product

from safety import shapes, shapes_keys

Tag = tuple[str, str]
Item = tuple[str, ...]  # a row of the list: its kind first


@dataclass(frozen=True)
class Part:
    text: str
    secrets: tuple[str, ...]
    kind: str  # for choosing a few of each kind to pair
    tags: tuple[Tag, ...]


def pairwise(slots: Sequence[Sequence[Item]]) -> list[list[Item]]:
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
    rows: list[list[Item]] = []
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


def _userinfo(row: Sequence[Item], rows: str, kind: str) -> Part:
    key, scheme, login, password, at, host, after = row
    secrets = [password[1]]
    secrets += [login[1]] if "@" in login[1] else []
    secrets += [host[2]] if host[2] else []
    text = f"{key[1]}{scheme[1]}{login[1]}:{password[1]}{at[1]}{host[1]}{after[1]}"
    tags: tuple[Tag, ...] = (
        ("key before", key[0]),
        ("scheme", scheme[0]),
        ("login", login[0]),
        ("password", password[0]),
        ("at", at[0]),
        ("host", host[0]),
        ("ending", after[0]),
    )
    return Part(text, tuple(secrets), kind, (*tags, ("rows", rows)) if rows else tags)


def _user_information() -> list[Part]:
    """``key scheme login:password@host ending`` in every pair of kinds."""
    slots: list[Sequence[Item]] = [
        shapes.KEYS_BEFORE,
        shapes.SCHEMES,
        shapes.LOGINS,
        shapes.PASSWORDS,
        shapes.AT,
        shapes.HOSTS,
        shapes.AFTER,
    ]
    return [_userinfo(row, "sampled", "user information") for row in pairwise(slots)]


def _crossed() -> list[Part]:
    """User information with one part varied at a time, so a change's reach can be read exactly:
    the "@", host and ending crossed; then login and password; then scheme and key."""
    none = [shapes.KEYS_BEFORE[0], shapes.SCHEMES[0]]
    login, password = shapes.LOGINS[0], shapes.PASSWORDS[0]
    hosts = {h[0]: h for h in shapes.HOSTS}
    rows: list[list[Item]] = []
    for at in shapes.AT[:2]:
        for host in shapes.HOSTS:
            rows += [[*none, login, password, at, host, after] for after in shapes.AFTER]
    for lg in shapes.LOGINS:
        for pw in shapes.PASSWORDS:
            for name in ("IPv4", "IPv6, bare", "IPv6, bracketed", "a dotted name"):
                rows.append([*none, lg, pw, shapes.AT[0], hosts[name], shapes.AFTER[0]])
    for key in shapes.KEYS_BEFORE:
        for scheme in shapes.SCHEMES:
            for name in ("IPv4", "IPv6, bare"):
                rest = [login, password, shapes.AT[0], hosts[name], shapes.AFTER[0]]
                rows.append([key, scheme, *rest])
    return [_userinfo(row, "", "user information, crossed") for row in rows]


def _without_password() -> list[Part]:
    """A login with no password, every "@" form, before every host form."""
    found = []
    for (name, login), at, host, after in product(
        shapes.LOGINS_ONLY, shapes.AT, shapes.HOSTS, shapes.AFTER[:1] + shapes.AFTER[5:6]
    ):
        secrets = ([login] if "@" in login else []) + ([host[2]] if host[2] else [])
        tags: tuple[Tag, ...] = (
            ("login without a password", name),
            ("at", at[0]),
            ("host", host[0]),
            ("ending", after[0]),
        )
        found.append(Part(f"{login}{at[1]}{host[1]}{after[1]}", tuple(secrets), "login only", tags))
    return found


def _addresses() -> list[Part]:
    """An address or a host alone, and one address, a "@", another address (a user and a host,
    or a run of two)."""
    found = []
    for kind, written, planted in shapes.HOSTS:
        for ending in shapes.AFTER:
            tags: tuple[Tag, ...] = (("host", kind), ("ending", ending[0]))
            found.append(Part(written + ending[1], (planted,) if planted else (), "address", tags))
    addresses = [h for h in shapes.HOSTS if h[2]]
    for left, at, right, after in pairwise([addresses, shapes.AT, addresses, shapes.AFTER]):
        text = f"{left[1]}{at[1]}{right[1]}{after[1]}"
        tags2: tuple[Tag, ...] = (
            ("address before @", left[0]),
            ("at", at[0]),
            ("host", right[0]),
            ("ending", after[0]),
            ("rows", "sampled"),
        )
        found.append(Part(text, (left[2], right[2]), "address and address", tags2))
    return found


def _family(kind: str) -> str:
    return "IPv6" if kind.startswith("IPv6") else "IPv4" if kind.startswith("IPv4") else "a name"


def _with_family(found: list[Part]) -> list[Part]:
    """Each part also tagged with the family of its host (IPv4, IPv6, a name), so a cause that
    reaches every form of one family can be named."""
    out = []
    for part in found:
        families = [("host family", _family(k)) for slot, k in part.tags if slot == "host"]
        tags = tuple(dict.fromkeys([*part.tags, *families]))
        out.append(Part(part.text, part.secrets, part.kind, tags))
    return out


def parts() -> list[Part]:
    """Every part: user information in all its shapes, keyed and bare secrets, addresses, emails,
    held values and lookalikes."""
    found = _user_information() + _crossed() + _without_password() + _addresses()
    for kind, text in [*shapes.NOT_ADDRESSES, *shapes.COLON_NAMES, *shapes_keys.LOOKALIKES]:
        found.append(Part(text, (), "lookalike", (("lookalike", kind),)))
    for kind, text, planted in [
        *shapes_keys.MULTILINE,
        *shapes_keys.MARKERS,
        *shapes_keys.QUOTED_HEADERS,
        *shapes_keys.AMPERSANDS,
    ]:
        found.append(Part(text, planted, "line breaks and markers", (("text", kind),)))
    for kind, email in shapes.EMAILS:
        found.append(Part(email, (email,), "email", (("email", kind),)))
    for key, prefix in shapes_keys.PREFIXES:
        for kind, value in shapes_keys.VALUES:
            tags = (("key", key), ("value", kind))
            found.append(Part(prefix + value, (value,), "key and value", tags))
    for kind, token in shapes_keys.BARE_TOKENS:
        found.append(Part(token, (token,), "token", (("bare token", kind),)))
    for forms in shapes.HELD_FORMS.values():
        found += [Part(text, (), "held value", (("held value", kind),)) for kind, text in forms]
    return _with_family(found)
