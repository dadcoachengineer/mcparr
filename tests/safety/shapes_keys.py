"""Keys, tokens, cookies and headers, and ordinary text that looks like them (#360): plain data, a
part of the list in ``shapes.py`` (read its docstring first). Rows are ``(kind, text)``."""

from __future__ import annotations

# --- tokens, keys, cookies and headers: what comes before the value ------------------------------
# Spaced and not, quoted and not, in a query, a header, a cookie, a JSON key and a shell flag.
PREFIXES = [
    ("password=", "password="),
    ("password: ", "password: "),
    ("password = (spaced)", "Password = "),
    ("PASSWORD= (upper case)", "PASSWORD="),
    ("passwd=", "passwd="),
    ("pass=", "pass="),
    ("secret=", "secret="),
    ("client_secret=", "client_secret="),
    ("token=", "token="),
    ("token = (two spaces)", "token  =  "),
    ("access_token=", "access_token="),
    ("apikey=", "apikey="),
    ("api_key: ", "api_key: "),
    ("authkey=", "authkey="),
    ("sessionid=", "sessionid="),
    ("a query ?apikey=", "?apikey="),
    ("a query &token=", "&token="),
    ("password%3D (encoded)", "password%3D"),
    ("X-Plex-Token=", "X-Plex-Token="),
    ("an environment variable", "SONARR__AUTH__APIKEY="),
    ("Authorization: Bearer", "Authorization: Bearer "),
    ("Authorization: Bearer (two spaces)", "Authorization: Bearer  "),
    ("Authorization: Basic", "Authorization: Basic "),
    ("Authorization: Token", "Authorization: Token "),
    ("Proxy-Authorization: Basic", "Proxy-Authorization: Basic "),
    ("Bearer alone", "Bearer "),
    ("a Cookie header", "Cookie: a=1; sid="),
    ("a Set-Cookie header", "Set-Cookie: session="),
    ("a JSON key", '"password": "'),
    ("a quoted dict key", "'apikey': '"),
    ("a shell flag --password", "--password "),
    ("a shell flag --token=", "--token="),
    ("a shell flag -p", "-p"),
    ("a tracker URL passkey", "tr=https://tracker.example.com/announce?passkey="),
    ("a download link's path (#444)", "https://tracker.example.com/download/12345/"),
    ("an RSS link's path (#444)", "https://tracker.example.com/rss/"),
    (
        "a download link, percent-encoded (#444)",
        "https%3A%2F%2Ftracker.example.com%2Fdownload%2F1%2F",
    ),
    ("a download link, JSON-escaped (#444)", r"https:\/\/tracker.example.com\/download\/1\/"),
]
# The headers the redactor knows by name, written with and without a space after the colon and as
# a quoted key.
HEADERS = [
    "Authorization",
    "Proxy-Authorization",
    "Cookie",
    "Set-Cookie",
    "X-Api-Key",
    "X-Plex-Token",
    "X-Auth-Token",
    "X-Emby-Authorization",
    "X-Emby-Token",
    "X-MediaBrowser-Token",
]
for _name in HEADERS:
    PREFIXES += [
        (f"{_name} header", f"{_name}: "),
        (f"{_name} header, no space", f"{_name}:"),
        (f"{_name} header, lower case", f"{_name.lower()}: "),
        (f"{_name} as a quoted key", f'"{_name}": "'),
    ]
VALUES = [
    ("with dashes", "fake-api-key-0000"),
    ("random, mixed 24", "Zq7xW9pLmN2vB4kR8sT1uY3c"),
    ("32 hex", "0123456789abcdef0123456789abcdef"),
    ("a JWT", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"),
    ("percent-encoded", "p%21ss"),
    ("base64 with padding", "ZmFrZS1rZXktMDAwMA=="),
    ("letters and digits", "hunter2x"),
    ("with an ampersand", "fake&pass0000"),
    ("with two in a row", "a&&b"),
    ("with several", "abc&def&ghi"),
    ("ending in an ampersand", "fake-key-0000&"),
    ("starting with an ampersand", "&fake0000"),
]
# A secret with no key before it: (kind, text).
BARE_TOKENS = [
    ("32 hex", "0123456789abcdef0123456789abcdef"),
    ("40 hex", "0123456789abcdef0123456789abcdef01234567"),
    ("random, mixed 24", "Zq7xW9pLmN2vB4kR8sT1uY3c"),
    ("a JWT", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"),
    ("base64 with padding", "ZmFrZS1rZXktMDAwMA=="),
    # A key after a codec tag and a dash (#383): 20 or more characters stay hidden.
    ("random, mixed 24, after a codec tag", "x265-Zq7xW9pLmN2vB4kR8sT1uY3c"),
    ("random, mixed 24, after a dot and a codec tag", "Show.WEB.H264-Zq7xW9pLmN2vB4kR8sT1uY3c"),
]

# --- ordinary text that looks like one of these and is not: (kind, text) -------------------------
LOOKALIKES = [
    ("prose with a key word", "Bearer authentication failed"),
    ("prose with a key word", "Bearer token expired"),
    ("prose with a key word", "password reset email sent"),
    ("prose with a key word", "password must be at least 8 characters"),
    ("prose with a key word", "token expired"),
    ("prose with a key word", "invalid apikey"),
    ("prose with a key word", "Authorization header missing"),
    ("prose with a key word", "Cookie consent accepted"),
    ("a key word with no value", "password:"),
    ("a label and a name", "user: admin"),
    ("a release name", "Spider-Man-No-Way-Home-2021-1080p-WEB-DL"),
    ("a release name", "Release.Name.2160p.WEB-DL.DDP5.1.H.264-GROUP"),
    ("a version", "4.0.20.3014"),
    ("a version", "version 1.2.3"),
    ("an address with a part over 255", "300.1.1.1"),
    ("a long release name before @2x.png", "Release.Name." * 25 + "@2x.png"),
    ("an IPv4-like run of five numbers", "1.2.3.4.5"),
    ("an address and a number", "192.0.2.1.5"),
    ("a time or a ratio", "Time: 10:30 Duration: 5:20"),
    ("a time or a ratio", "ratio 1:2:3"),
    ("a time or a ratio", "key frame at 1:30"),
    ("a URL with no secret", "see https://example.com/docs/api"),
    ("an error with colons", "Error: failed for item x (code 5): retry"),
    ("an error with colons", "connect: connection refused"),
    ("an error with colons", "i/o timeout"),
    ("a header with no secret", "Content-Type: application/json"),
    ("a header with no secret", "Host: example.com"),
    ("a header with no secret", "User-Agent: curl/8.0"),
    ("an at sign in prose", "see you @ noon"),
    ("an at sign in prose", "cost 5%40 off"),
    ("a short hash or id", "hash 0123456789abcdef"),
    ("a short hash or id", "id=12345"),
    ("a path", "/data/media/tv/Show Name/Season 01"),
    ("plain prose", "user logged in"),
    # Lines with ``word:word@word`` and no login (#357).
    ("an image with a digest", "image: postgres:16@sha256:" + "3f1e9a8b7c6d5e4f" * 4),
    ("an image with a digest", "registry:5000@sha256:" + "3f1e9a8b7c6d5e4f" * 4),
    (
        "an image with a digest",
        "registry.example.com:5000/app:1.2@sha256:" + "3f1e9a8b7c6d5e4f" * 4,
    ),
    ("a package", "npm:@scope/name@latest"),
    ("a package", "pkg:npm/foo@1.0.0"),
    ("a package", "pkg:npm/foo@1.0.0-rc.1"),
    ("a package", "pkg:docker/library/postgres@16.2"),
    ("a digest cut short", "ghcr.io/x/y:latest@sha256:0123"),
    ("a digest cut short", "sha256:12345@sha256:12345"),
    ("a digest cut short", "app:v1@blake3:0123"),
    ("a name, a version and a tag", "name:version@tag"),
    ("a name, a version and a tag", "cache:key@latest"),
    ("a list of addresses", "cc:alice,bob@example.com"),
    ("compact JSON", '{"to":"a@example.com","cc":"b@example.com"}'),
    ("compact JSON", "{from:a,to:b@example.com}"),
    ("a query string", "/search?q=a:b&mail=x@example.com"),
    ("a file name and a line number", "main.py:42:john@example.com"),
    ("a mail envelope", "MAIL FROM:<bob@example.com>"),
    ("a port, then a path with an at sign", "http://example.com:8080/a/b@c.example"),
    ("a Windows path", "C:\\data\\x@y.z"),
    ("an address, then a path with an at sign", "2001:db8::1/john@example.com"),
    ("a path after a scheme-less colon", "file:/srv/backup@host.example.com"),
    ("a node name", "rabbit@rabbitmq:5672"),
    ("a login with no password", "postgres@localhost:5432"),
    ("a time as a host and a port", "label:name@12:30"),
]

# --- text with line breaks, and text that holds a marker of its own: (kind, text, planted) ------
MULTILINE = [
    ("two lines", "connect failed\nuser:hunter2x@192.0.2.1", ("hunter2x", "192.0.2.1")),
    ("a Windows line break", "retry\r\nhost 198.51.100.7 down", ("198.51.100.7",)),
    ("a tab", "host\t192.0.2.1\tfailed", ("192.0.2.1",)),
    (
        "a header on its own line",
        "Host: example.com\nAuthorization: Bearer fake-api-key-0000\nx",
        ("fake-api-key-0000",),
    ),
    ("a password split across lines", "user:hunter2x@\n192.0.2.1", ("hunter2x", "192.0.2.1")),
]
# A header in quotes, then fields that are not secrets. Nothing is planted: what the redactor hides
# beyond the header's own value shows up as "hides more".
QUOTED_HEADERS = [
    (
        f"{name} as a quoted key, then more fields",
        f'{{"{name}": "Bearer value one", "next": "visible"}}',
        (),
    )
    for name in HEADERS
] + [
    ("a single-quoted header, then more", "{'Cookie': 'a=b', 'next': 'visible'}", ()),
    ("a quoted header, no space", '{"Cookie":"a=b","next":"visible"}', ()),
]
# A secret that holds an "&", in the text around it that a query, a form, a connection string, a
# shell command or a log has (#364). The last item of a row is what must not show; a next
# parameter, an HTML reference and shell text are not planted: what is hidden with them shows up
# as "hides more".
AMPERSANDS = [
    ("a value, then a next parameter", "?token=fake&pass0000&page=2", ("fake&pass0000",)),
    ("a value, then a next parameter", "password=a&b&user=x", ("a&b",)),
    ("a value, then a next parameter", "user=x&password=abc&def&ghi&remember=1", ("abc&def&ghi",)),
    ("a value, then two next parameters", "api_key=a&&b&x=1&y=2", ("a&&b",)),
    ("a value, then a next secret", "password=a&b&token=c&d", ("a&b", "c&d")),
    (
        "a value at the end of the text",
        "https://app.example.com/?x=1&apikey=fake&pass0000",
        ("fake&pass0000",),
    ),
    ("a value, then a flag with no =", "password=fake&pass0000&flag", ("fake&pass0000",)),
    (
        "a value, then a space",
        "login failed: password=fake&pass0000 for user x",
        ("fake&pass0000",),
    ),
    ("a value, then a quote", "'secret=fake&pass0000'", ("fake&pass0000",)),
    (
        "a value, then a semicolon",
        "Server=h;User Id=x;Password=fake&pass0000;Encrypt=true",
        ("fake&pass0000",),
    ),
    ("a value, then a comma", "password=fake&pass0000, user=x", ("fake&pass0000",)),
    ("a name with a colon", "Login failed: password: fake&pass0000, user: x", ("fake&pass0000",)),
    ("a name with a colon and a space", "token : a&b : x", ("a&b",)),
    ("in a form body", "username=alice&password=fake&pass0000&remember=true", ("fake&pass0000",)),
    (
        "in a connection string",
        "postgres://x@h.example.com/db?sslmode=require&password=a&b&application_name=m",
        ("a&b",),
    ),
    ("in an environment line", "DB_PASSWORD=fake&pass0000", ("fake&pass0000",)),
    ("in a Compose list", "environment:\n  - API_KEY=a&b\n  - TZ=UTC", ("a&b",)),
    (
        "in a shell command",
        "curl -d 'password=fake&pass0000&x=1' https://app.example.com/login",
        ("fake&pass0000",),
    ),
    # ``xq7`` is held in two of the configs: its marker hides the name of the secret (#333).
    ("after a held word and =", "xq7=password=fake&pass0000 end", ("fake&pass0000",)),
    ("after a held word and =, with a colon", "xq7=token: fake&pass0000", ("fake&pass0000",)),
    ("in a shell command with &&", "export TOKEN=fake&pass0000 && ./run.sh", ("fake&pass0000",)),
    ("in a quoted shell value", "export TOKEN='fake&pass0000' && ./run.sh", ("fake&pass0000",)),
    ("in JSON", '{"password": "fake&pass0000", "user": "x"}', ("fake&pass0000",)),
    (
        "in a Plex query",
        "GET /library?X-Plex-Token=fake&pass0000&X-Plex-Product=x",
        ("fake&pass0000",),
    ),
    ("a session cookie", "QBT_SID_8080=fake&pass0000&x=1", ("fake&pass0000",)),
    ("a session cookie, then a next parameter", "QBT_SID_8080=abc&x=1", ("abc",)),
    ("a next parameter with no name", "password=abc&=1", ("abc",)),
    ("a session cookie, then a space", "Cookie: QBT_SID_8080=fake&pass0000 ok", ("fake&pass0000",)),
    ("in a Bearer value", "token=Bearer fake&pass0000&x=1", ("fake&pass0000",)),
    ("a name 64 characters long, then =", "password=a&" + "n" * 64 + "=c", ("a",)),
    ("a name 65 characters long, then =", "password=a&" + "n" * 65 + "=c", ("a&" + "n" * 65,)),
    ("a next parameter with %3D", "password=a&b&user%3Dx", ("a&b",)),
    ("a next parameter with no value", "password=fake&pass0000&user=&x=1", ("fake&pass0000",)),
    (
        "an HTML reference between parameters",
        '<a href="?user=x&amp;token=abc&amp;page=2">',
        ("abc",),
    ),
    ("an HTML reference after a value", "token=abc&amp;page=2", ("abc",)),
    ("an HTML number reference", "token=abc&#38;page=2", ("abc",)),
    ("an HTML entity at the end", "token=abc&gt;", ("abc",)),
    ("a value, then && and a command", "password=abc&&b=2", ("abc",)),
    ("a command list", "ls && password=abc && echo done", ("abc",)),
    ("a word that is not a key", "monkey=a&b", ()),
    ("an identifier key", "ratingKey=12&type=movie", ()),
    ("a name with a dash and a dot, then =", "password=abc&b-c.d_e=f", ("abc",)),
    ("a bare ampersand in prose", "Tom & Jerry password=abc", ("abc",)),
    ("a next parameter that is a flag", "password=abc&x", ("abc",)),
]
MARKERS = [
    ("a marker in prose", "the value [REDACTED] was removed", ()),
    ("a marker for an address", "[REDACTED-IP] then 192.0.2.1 failed", ("192.0.2.1",)),
    ("a marker as a login", "user:[REDACTED]@192.0.2.1", ("192.0.2.1",)),
    ("a marker before a key", "[REDACTED]password=hunter2x", ("hunter2x",)),
    ("a marker for an email", "[REDACTED-EMAIL]:hunter2x@2001:db8::1", ("hunter2x", "2001:db8::1")),
]
