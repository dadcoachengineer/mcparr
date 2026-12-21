"""The redactor's exact output for the shapes it replaces, not only that the secret is gone (#14).

All values are fake; addresses are documentation ones. The markers are written out, so a changed
marker or a changed span of text around it fails here.
"""

import pytest

from mcparr.safety.redact import redact


@pytest.mark.parametrize(
    ("text", "out"),
    [
        # A marker left by an earlier pass is a key like any other.
        ("[REDACTED] = x", "[REDACTED] = [REDACTED]"),
        # Spaces after the "=" only, as the plain form of #14's comment.
        ("token=  x", "token=  [REDACTED]"),
        # Keyed values.
        ("token=fake-SECRETtok0123", "token=[REDACTED]"),
        ("apikey: fake-SECRETtok0123", "apikey: [REDACTED]"),
        (
            "GET /api/v2?apikey=fake-api-key-0000&cmd=get_activity",
            "GET /api/v2?apikey=[REDACTED]&cmd=get_activity",
        ),
        # Quoted values, the quotes going with them.
        ('password="fake pass word"', "password=[REDACTED]"),
        ("password='fake-SECRETtok0123' next", "password=[REDACTED] next"),
        # Header lines.
        (
            'X-Emby-Authorization: MediaBrowser Token="fake-SECRETtok0123", Client="x"',
            "X-Emby-Authorization: [REDACTED]",
        ),
        ("X-Emby-Token: fake-SECRETtok0123", "X-Emby-Token: [REDACTED]"),
        ("X-Api-Key: fake-SECRETtok0123", "X-Api-Key: [REDACTED]"),
        # qBittorrent's session cookie, named for its port since 5.2.
        ("Cookie: QBT_SID_8080=fakeSessIdValue01", "Cookie: [REDACTED]"),
        ("QBT_SID_8080=fakeSessIdValue01; HttpOnly", "[REDACTED]; HttpOnly"),
        # Bearer and the other schemes, keyed and not.
        ("Authorization: Bearer fake-SECRETtok0123", "Authorization: [REDACTED]"),
        ("token=Bearer\tfake-abc123", "token=[REDACTED]"),
        ("password=Basic ZmFrZTpmYWtlcGFzcw==", "password=[REDACTED]"),
        ("rejected: Bearer YnfOLePIcBJusBbFCVtYUDs= now", "rejected: Bearer [REDACTED] now"),
        # An unkeyed value through "!" and "$" (#285).
        ("Bearer abcdef123456!rest-of-token now", "Bearer [REDACTED] now"),
        ("Bearer abcdef123456$rest99 now", "Bearer [REDACTED] now"),
        (
            'authorization=Token token="fake-SECRETtok0123"',
            "authorization=[REDACTED] token=[REDACTED]",
        ),
        # A key with spaces on both sides of its "=" (#85).
        ("auth=Token token = fake-SECRETtok0123", "auth=[REDACTED] = [REDACTED]"),
        (
            'auth=MediaBrowser Token = "fake-SECRETtok0123", Client="x"',
            'auth=[REDACTED] = [REDACTED], Client="x"',
        ),
        (
            'auth=Digest username="u", response = "' + "a" * 32 + '"',
            'auth=[REDACTED] username="u", response = "[REDACTED]"',
        ),
        ("token=Token fake-SECRETtok01 = fake-OTHERtok02", "token=[REDACTED] = [REDACTED]"),
        # A URL with credentials, an email address and a tracker URL.
        (
            "fetch http://alice:fakepass@192.0.2.5:8080/x failed",
            "fetch http://[REDACTED]@[REDACTED-IP]:8080/x failed",
        ),
        ("contact ops@mail.example.com now", "contact [REDACTED-EMAIL] now"),
        ("x https://t.example/announce?passkey=fakepk end", "x [REDACTED-URL] end"),
        # A tracker URL with one nested in it, after a keyed value and " = " (#288).
        (
            "apikey=k = https://t.example/announce?u=https://inner.example/a&u=jsmith end",
            "apikey=[REDACTED] = [REDACTED-URL] end",
        ),
    ],
)
def test_the_replacement_is_exact(text: str, out: str) -> None:
    assert redact(text) == out
