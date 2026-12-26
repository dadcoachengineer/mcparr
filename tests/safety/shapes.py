"""The shared list of inputs for masking changes (#360): plain data; shapes_build makes texts.

Add what a program writes that is missing here: a row in a list below. Each row is
``(kind, text)`` (a host and a password carry what is planted too). The kind is in words a reader
understands and is what the report names, so give two forms that a pattern could treat differently
two kinds. ``scripts/compare_masking.py`` runs the texts through the old and the new masking code
and shows what got worse (see AGENTS.md).

Keys, tokens and lookalikes are in ``shapes_keys.py``.

A *planted* secret is a string the tool knows must not show: a password, an address, an email, a
key or a token, or a held value in any of its written forms (see :data:`CONFIGS`). A host name is
not one unless it is held. All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

from safety.shapes_frames import FRAMES as FRAMES
from safety.shapes_frames import GLUES as GLUES
from safety.shapes_frames import HOSTILE as HOSTILE

# --- logins and passwords (an email as a login is a secret too, and so is each password) ---------
LOGINS = [
    ("plain", "user"),
    ("a held user name", "jsmith"),
    ("with a dot", "john.smith"),
    ("an email", "john.smith@example.com"),
    ("two letters", "ab"),
    ("a release name", "Release.Name.2160p"),
    ("digits", "12345"),
    ("64 characters", "x" * 64),
    ("65 characters", "x" * 65),
    ("70 characters", "x" * 70),
    # A name that ends in hex digits, before one colon and before two (``abc::pw``): with a
    # password that starts with hex digits, the end of an IPv6 address (#357).
    ("ends in hex digits", "svc-ab"),
    ("ends in hex digits and ::", "abc:"),
    ("ends in 4 hex digits and ::", "Z9svc:dead:"),
]
# A login with no password: "name@host" (#356 broke an email before an IPv6 address).
LOGINS_ONLY = [
    ("a plain name", "john"),
    ("a name with dots", "john.smith"),
    ("an email", "john.smith@example.com"),
]
PASSWORDS = [
    ("letters and digits", "hunter2x"),
    ("another held password", "Tok3nValue9"),
    ("percent-encoded", "p%21ss"),
    ("with !", "hunter2x!tail"),
    ("with $", "hun$ter2x"),
    ("with /", "hunter/2x"),
    ("with a colon", "hun:ter2x"),
    ("with #", "hun#ter2x"),
    ("with ? and *", "hun?ter2*x"),
    ("with ~ and ^", "hun~ter2x^9"),
    ("with a backslash", "hun\\ter2x"),
    ("mixed 14", "Zq7xW9pLmN2vB4"),
    ("100 characters", "q" * 100),
    ("hex digits, then !", "ab!x"),
    ("hex digits, then ^ and *", "cc^x*y"),
    ("hex digits, then a dot", "ab.x"),
]

# --- hosts and addresses as programs write them: (kind, written, planted) ----------------------
# What is planted is the address; a host name is shown, so nothing is planted for it.
HOSTS = [
    ("IPv4", "192.0.2.1", "192.0.2.1"),
    ("IPv4", "198.51.100.7", "198.51.100.7"),
    ("IPv4 with leading zeros", "192.000.002.001", "192.000.002.001"),
    ("IPv4, split by a zero-width space", "192.0.\u200b2.1", "192.0.2.1"),
    ("IPv6, bare, split by a zero-width space", "2001:db8:\u200b:1", "2001:db8::1"),
    ("IPv6, bracketed", "[2001:db8::1]", "2001:db8::1"),
    ("IPv6, bare", "2001:db8::1", "2001:db8::1"),
    ("IPv6, bare, upper case", "2001:DB8::A", "2001:DB8::A"),
    ("IPv6, bare, all groups", "2001:db8:0:0:0:0:0:1", "2001:db8:0:0:0:0:0:1"),
    ("IPv6, bare, eight groups", "1:2:3:4:5:6:7:8", "1:2:3:4:5:6:7:8"),
    ("IPv6, bare, IPv4 tail", "2001:db8::192.0.2.1", "2001:db8::192.0.2.1"),
    ("IPv6, bare, mapped IPv4", "::ffff:192.0.2.1", "192.0.2.1"),
    ("IPv6, bare, with a zone", "2001:db8::1%eth0", "2001:db8::1"),
    ("IPv6, bare, zone with a dash", "2001:db8::1%br-lan", "2001:db8::1"),
    ("IPv6, bare, zone with a dot", "2001:db8::1%eth0.100", "2001:db8::1"),
    ("IPv6, bare, zone with an underscore", "2001:db8::1%wlan0_1", "2001:db8::1"),
    ("IPv6, bare, zone, long", "2001:db8::1%enx001122334455-long.4000", "2001:db8::1"),
    ("IPv6, bare, zone, percent-encoded", "2001:db8::1%25br-lan", "2001:db8::1"),
    ("IPv6, bracketed, with a zone", "[2001:db8::1%br-lan]", "2001:db8::1"),
    ("IPv6, bracketed, zone with a dot", "[2001:db8::1%eth0.100]", "2001:db8::1"),
    ("IPv6, bracketed, zone with an underscore", "[2001:db8::1%wlan0_1]", "2001:db8::1"),
    ("IPv6, bracketed, zone, percent-encoded", "[2001:db8::1%25br-lan]", "2001:db8::1"),
    ("IPv6, bare, loopback", "::1", "::1"),
    (
        "IPv6, bare, zero padded",
        "2001:0db8:0000:0000:0000:0000:0000:0001",
        "2001:0db8:0000:0000:0000:0000:0000:0001",
    ),
    ("IPv6, bare, zero padded, compressed", "2001:0db8::0001", "2001:0db8::0001"),
    ("IPv6, bare, :: for one group", "1:2:3:4:5:6::8", "1:2:3:4:5:6::8"),
    ("IPv6, bare, :: at the end", "2001:db8:1:2:3:4:5::", "2001:db8:1:2:3:4:5::"),
    ("IPv6, bare, several groups", "2001:db8:a::b:c", "2001:db8:a::b:c"),
    ("IPv6, bare, full with IPv4 tail", "2001:db8:0:0:0:0:192.0.2.1", "2001:db8:0:0:0:0:192.0.2.1"),
    ("a dotted name", "irc.example.net", ""),
    ("a name whose first label is a held word", "nas.example.com", ""),
    ("a name with dashes", "my-nas.example.com", ""),
    ("an upper case name", "NAS.EXAMPLE.COM", ""),
    ("one word", "nas", ""),
    ("localhost", "localhost", ""),
    ("one word with an underscore", "postgres_db", ""),
    ("one word with a digit", "db1", ""),
    ("a name that holds an address", "192.0.2.1.nip.example", ""),
]
# What follows an address or a host in a log, an error or a URL: (kind, text).
AFTER = [
    ("nothing", ""),
    ("a port", ":6697"),
    ("a five-digit port", ":65535"),
    ("a slash", "/"),
    ("a path", "/path?x=1"),
    ("a full stop", "."),
    ("a colon", ":"),
    ("a colon and a word", ": refused"),
    ("a comma", ","),
    ("a closing bracket", ")"),
    ("a closing square bracket", "]"),
    ("a single quote", "'"),
    ("a double quote", '"'),
    ("a semicolon", ";"),
    ("a space and a word", " failed"),
    ("an angle bracket", ">"),
    ("a word glued on", "abc-def"),
    ("a long run glued on", "a" * 70),
]
# Shaped like an address and not one.
NOT_ADDRESSES = [
    ("a time", "12:30:45"),
    ("a MAC address", "aa:bb:cc:dd:ee:ff"),
    ("a C++ scope", "std::vector<int>"),
    ("a ratio", "16:9"),
    ("two colons", "::"),
]

# Names that hold "::" twice or more, with parts that are all hex letters (#359), and two crafted
# texts that run with held values: "::" and ":" beside a user name or a host the masker holds.
COLON_NAMES = [
    ("a Rust path", "use Dead::Beef::Run;"),
    ("a Ruby constant", "Add::Bad::Name: failed"),
    ("a Perl package", "my $x = Bad::Dead::Fed->new;"),
    ("a C++ scope", "std::vector<int>::iterator: bad"),
    ("two :: in a row", "1::2::x"),
    ("a held host before ::", "nas.example.com::1@a::b:x"),
    ("a held user name before ::", "jsmith::a[::1:@"),
]

# --- "@" and its encodings, and what is before the login -----------------------------------------
AT = [
    ("an at sign", "@"),
    ("percent-encoded", "%40"),
    ("an HTML reference", "&#64;"),
    ("a JSON escape", "\\u0040"),
    ("double percent-encoded", "%2540"),
]
SCHEMES = [
    ("none", ""),
    ("https", "https://"),
    ("ssh", "ssh://"),
    ("smb", "smb://"),
    ("ftp", "ftp://"),
]
# What can come right before a user name in a log or a config file.
KEYS_BEFORE = [
    ("none", ""),
    ("remote=", "remote="),
    ("server=", "server="),
    ("url=", "url="),
    ("password=", "password="),
    ("from ", "from "),
]
EMAILS = [
    ("plain", "john.smith@example.com"),
    ("with a percent-encoded at", "x%40example.org"),
    ("on a subdomain", "ops@irc.example.net"),
    ("with a plus tag", "a+b@example.com"),
]

# MCParr holds only credentials and user names, never host names or addresses. The "host" and
# "short host" sets are crafted: they test that a held value cannot make the output show more.
# --- what is held: nothing, a password, a user name, a host, several -----------------------------
# value -> category (the masker's names). A held value is planted in each form it is written in.
CONFIGS: dict[str, dict[str, str]] = {
    "none": {},
    "password": {
        "hunter2x": "credential",
        "Tok3nValue9": "credential",
        "xq7": "credential",
        "strasse1": "credential",
    },
    "user": {"jsmith": "user_name", "plex": "user_name"},
    "host": {"irc.example.net": "address", "nas.example.com": "address"},
}
CONFIGS["several"] = {
    value: kind for held in list(CONFIGS.values()) for value, kind in held.items()
}
# A held host that is only the first label of a longer name (#356): run besides the others.
CONFIGS["short host"] = {"nas": "address", "hunter2x": "credential"}
# value -> (kind of form, text) for each way it is written.
HELD_FORMS = {
    "hunter2x": [
        ("as written", "hunter2x"),
        ("upper case", "HUNTER2X"),
        ("percent-encoded", "hunter%32x"),
        ("an HTML reference", "hun&#116;er2x"),
        ("a JSON escape", "hunter\\u0032x"),
        ("split by a zero-width space", "hun\u200bter2x"),
        ("glued to letters", "xhunter2xy"),
        ("glued to digits", "1hunter2x2"),
        ("after a dash", "a-hunter2x"),
        ("an escape split by an invisible character", "hunter%3\u200b2x"),
        ("in Base64", "aHVudGVyMng="),
        ("in Base64, with no padding", "aHVudGVyMng"),
        ("in Base64, after a word", "YSBodW50ZXIyeA=="),
        ("in Base64, in the URL alphabet", "YWJjOmh1bnRlcjJ4"),
        ("in Base64 twice", "YUhWdWRHVnlNbmc9"),
    ],
    "strasse1": [  # a case fold that is not a lower-case letter: the German sharp s
        ("as written", "strasse1"),
        ("upper case", "STRASSE1"),
        ("with a sharp s", "Straße1"),
    ],
    "xq7": [  # under 4 characters: found only as a whole word (#350)
        ("as written", "xq7"),
        ("split by a zero-width space", "x\u200bq7"),
        ("inside a word", "axq7b"),
    ],
    "Tok3nValue9": [
        ("as written", "Tok3nValue9"),
        ("lower case", "tok3nvalue9"),
        ("in Base64", "VG9rM25WYWx1ZTk="),
        ("in Base64, in the URL alphabet", "Pz5Ub2szblZhbHVlOT8-"),
    ],
    "jsmith": [("as written", "jsmith"), ("upper case", "JSMITH"), ("capitalised", "J.Smith")],
    "plex": [("as written", "plex"), ("capitalised", "Plex")],
    "irc.example.net": [
        ("as written", "irc.example.net"),
        ("upper case", "IRC.EXAMPLE.NET"),
        ("percent-encoded", "irc%2eexample.net"),
    ],
    "nas.example.com": [("as written", "nas.example.com")],
    "nas": [("as written", "nas")],  # the first label of a longer name too (#356)
}

# --- known gaps: causes that already have an issue go last in "still shows" ---------------------
# (issue, what it is, alternatives): a text is that gap when it has every tag of one alternative
# (a kind of None: the text has no part of that slot).
# Fixing one removes its line: delete the row when its issue is closed.
_ONE_WORD = ["one word", "one word with an underscore", "one word with a digit"]
_NO_PORT = [kind for kind, _ in AFTER if "port" not in kind]
_ONE_WORD_HOSTS = [
    *((kind, after) for kind in _ONE_WORD for after in _NO_PORT),
    ("localhost", "a word glued on"),
    ("localhost", "a long run glued on"),
]
# A password of 8 characters or more with no dot, a letter, and a digit or a mark is hidden before
# such a host too (#562). The rest is left shown on purpose: it reads as ordinary text as often.
_WEAK_PASSWORDS = [
    "percent-encoded",  # 6 characters
    "with a colon",  # ``ter2x``, after the last colon
    "100 characters",  # letters of one kind
    "hex digits, then !",  # 4 characters
    "hex digits, then ^ and *",  # 6 characters
    "hex digits, then a dot",  # a dot
]
_ONE_WORD_GAPS: list[dict[str, str | None]] = [
    {"host": kind, "ending": after, "scheme": "none", "password": weak}
    for kind, after in _ONE_WORD_HOSTS
    for weak in _WEAK_PASSWORDS
]
KNOWN_GAPS: list[tuple[str, str, list[dict[str, str | None]]]] = [
    (
        "#562",
        "a password that does not look like one (7 characters or fewer, one kind of character, "
        "a dot) before an @ and one word with no port, with no scheme",
        _ONE_WORD_GAPS,
    ),
]
