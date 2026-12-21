"""The realistic corpus for Uptime Kuma's move to the shared masker (#333, migration bar 1).

Each name is a monitor's name in one ``kuma_status`` call, during which MCParr holds :data:`HELD`,
of which :data:`USER_NAMES` are held only as user names, and Kuma's monitors have the URLs in
:data:`URLS`. The names are the Kuma test fixtures' names,
the inputs of ``safety/data/redact_unmarked_f2c9936.json`` and ``safety/test_redact_exact.py``,
and monitor names with addresses, URLs, held values and the URLs' own parts in them.

``python tests/masking_corpus.py --write`` writes each name and the name ``kuma_status`` returns
for it to :data:`SNAPSHOT`: run on a checkout of the commit it names, under two hash seeds that
must agree. ``python tests/masking_corpus.py`` prints, as JSON, what this checkout returns for
the snapshot's names; ``--permutations`` prints what the masker gives for every order of the
values in :data:`PERMUTED` (migration bar 3). All values are fake.
"""

from __future__ import annotations

import inspect
import itertools
import json
import sys
from pathlib import Path
from typing import Any

import anyio
from kind_harness import FAKE_KEY, call

from mcparr.kinds.kuma import KUMA, Monitors
from mcparr.safety.redact import HeldSecrets, holding

HERE = Path(__file__).parent
SNAPSHOT = HERE / "safety" / "data" / "kuma_main_f228553.json"
COMMIT = "f228553"

KUMA_KEY = "uk1_fakeKumaKey0000"
# User names that are common words, held as an instance's user name only (#333).
USER_NAMES = ("admin", "plex", "dashboard")
HELD = (KUMA_KEY, FAKE_KEY, "fake-qbit-pass-0000", "mediafake", *USER_NAMES)
SECRET_URL = "https://watcher:fake-password-0000@203.0.113.5/health?token=fake-token-0000"
URLS = (
    SECRET_URL,
    "https://example.com",
    "https://probe7:fake%40pass-0002@198.51.100.20:8443/ping?apikey=fake-apikey-0003&x=1",
    "http://203.0.113.9:8096/health",
    # A user name that is a common word, which a monitor's name holds as one (#343).
    "http://admin:fake-admin-pass-0004@203.0.113.30/",
)

_KUMA_FIXTURES = (
    "Web site",
    "Storage",
    "Updates",
    "Backups",
    'Say "hi" \\ there\nnext',
    "Same",
    "Cert only",
    "Weird",
    "Lettered id",
    "Superscript id",
    "Long id",
    "Timed",
    "web " * 100,
    "Check https://watcher:fake-password-0000@203.0.113.5/?apikey=fake-token-0000",
)
_MONITOR_NAMES = (
    "Plex",
    "Sonarr (198.51.100.20:8989)",
    "NAS ping 203.0.113.7",
    "Home Assistant https://ha.example.com",
    "Router admin page",
    "Router Admin page",
    "NAS admin console",
    "admin",
    "Admin",
    "Plex Media Server",
    "plex-server ping",
    "Downloads Dashboard",
    "Grafana dashboard",
    "DNS 2001:db8::53",
    "Jellyfin https://watcher:fake-password-0000@media.example.com/health",
    "qBittorrent http://203.0.113.9:8080/api/v2/app/version?token=fake-token-0000",
    "Mail to ops@example.org",
    f"Kuma itself (key {KUMA_KEY})",
    f"Sonarr api {FAKE_KEY}",
    "mediafake's NAS",
    "qBittorrent fake-qbit-pass-0000 login",
    "watcher heartbeat",
    "probe7 edge",
    "Backups fake-password-0000",
    "Push fake-token-0000",
    "Edge fake%40pass-0002 and fake@pass-0002",
    "Status fake-apikey-0003",
    "Sonarr " * 27 + "at 192.0.2.10 is down",
    "Radarr " * 27 + "at https://watcher:fake-password-0000@203.0.113.5/x",
    "Long " * 39 + "fake-password-0000 end",
)


def names() -> list[str]:
    """The corpus, each name once, in a fixed order."""
    data = json.loads((HERE / "safety" / "data" / "redact_unmarked_f2c9936.json").read_text())
    from safety import test_redact_exact

    [rows] = [
        m.args[1] for m in vars(test_redact_exact.test_the_replacement_is_exact)["pytestmark"]
    ]
    found = [*_KUMA_FIXTURES, *(t for t, _ in data["redact"]), *(t for t, _ in rows)]
    return list(dict.fromkeys(n for n in [*found, *_MONITOR_NAMES] if n))


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def held() -> HeldSecrets:
    """:data:`HELD`, :data:`USER_NAMES` watched (#300) and, where the redactor knows them (since
    #333), held as user names only."""
    if "user_names" in inspect.signature(HeldSecrets).parameters:
        return HeldSecrets(HELD, watch=USER_NAMES, user_names=USER_NAMES)
    return HeldSecrets(HELD, watch=USER_NAMES)


async def _returned(corpus: list[str]) -> list[str | None]:
    lines = [
        f'monitor_status{{monitor_id="{i}",monitor_name="{_label(name)}",monitor_type="http",'
        f'monitor_url="{_label(URLS[i % len(URLS)])}",monitor_hostname="null",'
        f'monitor_port="null"}} 1'
        for i, name in enumerate(corpus)
    ]
    body = "\n".join(["# TYPE monitor_status gauge", *lines, ""]).encode()
    with holding(held()):
        output, _ = await call(KUMA, "kuma_status", {"/metrics": body}, {"limit": 500})
    assert isinstance(output, Monitors)
    by_id = {m.monitor_id: m.name for m in output.monitors}
    return [by_id[i] for i in range(len(corpus))]


def returned(corpus: list[str]) -> list[str | None]:
    """The name ``kuma_status`` returns for each of ``corpus``, all in one call."""
    result: list[str | None] = anyio.run(_returned, corpus)
    return result


# Values in a text that overlap, start alike, hold one another and are as long as one another (as
# in #311), with a held value among them.
PERMUTED = (
    ("fake-pass-0000", "credential"),
    ("fake-pass-0000-tail", "credential"),
    ("abcd1234", "userinfo"),
    ("cd1234ef", "credential"),
    ("ab", "userinfo"),
    ("REDACTED", "credential"),
)
PERMUTED_TEXTS = (
    "a fake-pass-0000-tail and abcd1234ef ab at 192.0.2.1 [REDACTED] x",
    "fake%2Dpass-0000 FAKE-PASS-0000-TAIL abcd1234ef0 ab-ab token=ab",
    "https://ab:cd1234ef@203.0.113.5/ fake-pass-\u200b0000 ab\u200bcd1234 " + "x" * 160,
)


def permutation_outputs() -> dict[str, list[str]]:
    """For each of :data:`PERMUTED_TEXTS`, the distinct outputs the masker gives over every
    order of :data:`PERMUTED`, during a call that holds ``mediafake`` and ``fake-pass-0000``."""
    from mcparr.kinds.common import text
    from mcparr.safety.masker import Category, Declared, Literal

    literals = [Literal(value, Category(category)) for value, category in PERMUTED]
    seen: dict[str, set[str]] = {t: set() for t in PERMUTED_TEXTS}
    with holding(HeldSecrets(("mediafake", "fake-pass-0000"))):
        for order in itertools.permutations(literals):
            declared = Declared(order)
            for t in PERMUTED_TEXTS:
                seen[t].add(str(text("kuma", "monitor.name", t, max_length=200, declared=declared)))
    return {t: sorted(outputs) for t, outputs in seen.items()}


def main(arguments: list[str]) -> None:
    if "--write" in arguments:
        corpus = names()
        rows = [[n, r] for n, r in zip(corpus, returned(corpus), strict=True)]
        snapshot: dict[str, Any] = {
            "commit": COMMIT,
            "held": list(HELD),
            "urls": list(URLS),
            "rows": rows,
        }
        SNAPSHOT.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False) + "\n")
        return
    if "--permutations" in arguments:
        sys.stdout.write(json.dumps(permutation_outputs()))
        return
    corpus = [name for name, _ in json.loads(SNAPSHOT.read_text())["rows"]]
    sys.stdout.write(json.dumps(returned(corpus)))


if __name__ == "__main__":
    main(sys.argv[1:])
