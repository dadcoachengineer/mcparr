"""What surrounds a part (#360): frames (logs, errors, URLs, config files, shell commands), the
glues that join two parts, and the hostile texts of 1 MB that time the code."""

from __future__ import annotations

# --- what comes before and after, in logs, errors, URLs, config files and shell commands ---------
# "{}" is where a part goes.
FRAMES = {
    "log line": [
        "2026-12-22 10:00:01 ERROR sync: {}",
        "[WARN] could not reach {} (timeout)",
        "level=error msg={} retry=3",
    ],
    "error text": [
        'Get "{}": context deadline exceeded',
        "dial tcp {}: connect: connection refused",
        "ConnectionError: HTTPConnectionPool(host='{}', port=80)",
        "Error: login failed for {}",
    ],
    "URL": ["GET {} HTTP/1.1", "{}/api/v3/system/status", "Location: {}"],
    "config file": [
        "remote = {}",
        "  host: {}",
        '{"url": "{}"}',
        "export SERVICE_URL={}",
        "{} # from config",
    ],
    "shell command": [
        "curl -u {} https://example.com/",
        "curl -H '{}' https://example.com/",
        "rsync -e ssh {}:/data /backup",
        "mysql -h {} -u root",
    ],
}
# Between two parts of one line: (kind, text).
GLUES = [
    ("nothing", ""),
    ("a space", " "),
    ("a comma", ", "),
    ("a semicolon", "; "),
    ("a colon", ": "),
    ("an arrow", " -> "),
]
# Texts of 1 MB that a change must not make much slower: name -> (repeated part, repeats).
HOSTILE = {
    "long word, then @": ("a", 1_000_000),
    "colons": (":", 1_000_000),
    "address groups": ("1:2:3:4:5:6:7:", 71_000),
    "at signs": ("a@", 500_000),
    "bearer": ("Bearer ", 140_000),
    "user information": ("u:", 500_000),
    "percent-encoded at": ("%40", 333_000),
    "ampersands in a value": ("password=a&", 90_000),
    "ampersands, each before a long name": ("token=a&" + "n" * 64, 14_000),
    "ampersands": ("&", 1_000_000),
    "default token prefixes": ("mcp_default_", 80_000),
    "named token prefixes": ("_mcp_abcd1234_", 70_000),
}
