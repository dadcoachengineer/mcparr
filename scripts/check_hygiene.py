"""Fail when a file in the repository holds an address or email that could be someone's own.

MCParr is a public repository: fixtures, docs and code use only the documentation address ranges
(RFC 5737, RFC 3849) and reserved email domains (RFC 2606). This check flags:

- an IPv4 or IPv6 address that is not globally routable, other than a documentation, loopback or
  unspecified address (so private, shared, link-local and unique-local addresses are flagged);
- an email address outside the reserved example domains and a short list of known no-reply
  addresses.

It reports the file, line and kind of each finding, never the value, so the CI log repeats nothing.
Hostnames, account names and other names from a real installation cannot be told apart by pattern:
checking the diff for those is the author's job (AGENTS.md).
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

# Generated files that are not written by hand.
SKIPPED_FILES = frozenset({"uv.lock", "web/package-lock.json"})

DOCUMENTATION_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("2001:db8::/32"),
)

ALLOWED_EMAIL_DOMAINS = frozenset({"example.com", "example.net", "example.org"})
ALLOWED_EMAIL_TLDS = frozenset({"example", "invalid", "test", "localhost"})
ALLOWED_EMAILS = frozenset({"noreply@anthropic.com", "git@github.com"})

# Four dot-separated digit runs with no further dot-digit part on either side, so a version such as
# 4.0.20.3014 or 1.2.3.4.5 is not read as an address. A dot after a word (host.10.x.x.x) counts.
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)(\d{1,3}(?:\.\d{1,3}){3})(?!\.?\d)")
_IPV6 = re.compile(r"(?<![0-9A-Za-z:])((?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4})(?![0-9A-Za-z:])")
_EMAIL = re.compile(r"(?<![\w.+-])([\w.+-]+@((?:[A-Za-z0-9-]+\.)+([A-Za-z]{2,})))\b")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.kind}"


def _is_flagged_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if address.is_loopback or address.is_unspecified:
        return False
    if any(address in network for network in DOCUMENTATION_NETWORKS):
        return False
    return not address.is_global and not address.is_multicast and not address.is_reserved


def _parse_ipv4(text: str) -> ipaddress.IPv4Address | None:
    """Parse a dotted quad, reading leading zeros as decimal; None if a part is over 255."""
    parts = [int(part) for part in text.split(".")]
    if any(part > 255 for part in parts):
        return None
    return ipaddress.IPv4Address(".".join(str(part) for part in parts))


def _is_flagged_email(address: str, domain: str, tld: str) -> bool:
    address = address.lower()
    domain = domain.lower()
    if address in ALLOWED_EMAILS or domain in ALLOWED_EMAIL_DOMAINS:
        return False
    if any(domain.endswith("." + allowed) for allowed in ALLOWED_EMAIL_DOMAINS):
        return False
    return tld.lower() not in ALLOWED_EMAIL_TLDS


def scan_text(text: str, path: str = "<text>") -> list[Finding]:
    """Return every flagged address or email in ``text``."""
    findings: list[Finding] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in _IPV4.finditer(line):
            v4 = _parse_ipv4(match.group(1))
            if v4 is not None and _is_flagged_address(v4):
                findings.append(Finding(path, number, "non-public IPv4 address"))
        for match in _IPV6.finditer(line):
            try:
                v6 = ipaddress.IPv6Address(match.group(1))
            except ipaddress.AddressValueError:
                continue
            if _is_flagged_address(v6):
                findings.append(Finding(path, number, "non-public IPv6 address"))
        for match in _EMAIL.finditer(line):
            if _is_flagged_email(match.group(1), match.group(2), match.group(3)):
                findings.append(Finding(path, number, "email address outside the example domains"))
    return findings


def repository_files(root: Path) -> list[str]:
    """Tracked and untracked, not ignored, files under ``root``, as git lists them."""
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],  # noqa: S607
        cwd=root,
        capture_output=True,
        check=True,
    )
    names = result.stdout.decode("utf-8").split("\0")
    return sorted({name for name in names if name})


def scan_files(root: Path, names: Iterable[str]) -> list[Finding]:
    findings: list[Finding] = []
    for name in names:
        if name in SKIPPED_FILES:
            continue
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        findings.extend(scan_text(text, name))
    return findings


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(args[0]) if args else Path.cwd()
    findings = scan_files(root, repository_files(root))
    for finding in findings:
        sys.stderr.write(f"{finding}\n")
    if findings:
        sys.stderr.write(
            f"{len(findings)} finding(s): use documentation addresses (RFC 5737, RFC 3849) "
            "and example.com emails.\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
