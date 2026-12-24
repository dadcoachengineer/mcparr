"""``npm_proxy_hosts``: whether a host's custom nginx config holds access rules (#478).

The yardstick is nginx's own tokenizer and the three modules that read these directives, each named
in ``mcparr/kinds/npm_config.py`` (nginx 1.27.3 ``ngx_conf_file.c``, ``ngx_http_access_module.c``,
``ngx_http_auth_basic_module.c``, ``ngx_http_auth_request_module.c``). Each case below is written
out by hand from what those files do with the text, not computed by the code under test. What the
cases leave out: nginx's other modules that can refuse a request (``limit_req``, ``geo``, a
``valid_referers`` check) and every directive spelled by a module MCParr does not know.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from kind_harness import call, dumped
from test_kind_npm import CREDENTIALS, HOSTS, answers, host

from mcparr.kinds import npm_config
from mcparr.kinds.npm import NPM
from mcparr.kinds.npm_config import Budget, access_rules

pytestmark = pytest.mark.anyio

SECRET = "fake-advanced-secret-0000"


@pytest.mark.parametrize(
    "config",
    [
        "deny all;",
        "deny 192.0.2.0/24;",
        "allow 192.0.2.0/24;\ndeny all;",
        "allow 192.0.2.0/24;",
        "allow all; deny all;",
        "deny all; allow all;",
        "auth_basic 'Restricted';",
        'auth_basic "Restricted";',
        "auth_basic $realm;",
        "auth_basic_user_file /x; auth_basic Area;",
        "auth_request /auth;",
        "auth_request   /auth\n;",
        "satisfy any;",
        "satisfy all;",
        # Directive names are read in any case, though nginx itself is case-sensitive.
        "DENY ALL;",
        "Deny all;",
        "AUTH_BASIC 'x';",
        # The values off and all count only as nginx reads them, in lower case.
        "auth_basic OFF;",
        "auth_request Off;",
        "allow ALL;",
        # A directive over several lines, with tabs and carriage returns.
        "deny\n\t\r\n all\n;",
        # Inside a block, at any depth.
        "location /admin {\n  deny all;\n}",
        "location /a { location /b { auth_basic 'x'; } }",
        "location / { limit_except GET { deny all; } }",
        "if ($x) { deny all; }",
        # After a comment, a string and other directives.
        "# nothing\nproxy_pass http://x; # more\ndeny all;",
        "add_header X 'a;b'; deny all;",
        'set $a "x{y"; deny all;',
        "set $a ${b}; deny all;",
        # More than one argument is still a rule (nginx would refuse it, and says so at save).
        "allow all all;",
        "auth_basic off off;",
        "deny;",
        "allow;",
        # A rule found wins over what could not be read.
        "include /data/nginx/custom/x.conf; deny all;",
        "access_by_lua_file /x.lua; deny all;",
        # A rule before text that is not nginx is still found.
        "deny all; }",
        "location / { deny; ",
    ],
)
def test_a_directive_that_is_an_access_rule_is_found(config: str) -> None:
    assert access_rules(config) == "rules"


@pytest.mark.parametrize(
    "config",
    [
        "",
        "   \n\t\r\n",
        "# deny all;",
        "# allow 192.0.2.0/24\n# auth_basic 'x';\n",
        "proxy_set_header Host $host;",
        "client_max_body_size 100m;\nproxy_read_timeout 300;",
        # The two that switch nothing on.
        "allow all;",
        "allow  all  ;",
        "allow\nall\n;",
        "auth_basic off;",
        "auth_request off;",
        'auth_basic "off";',
        "auth_basic 'off';",
        "allow all; auth_basic off; auth_request off;",
        # A rule's name inside a quoted string, a longer word or a variable is no directive.
        "add_header X-Rules 'deny all;';",
        'add_header X "allow 192.0.2.0/24; deny all;";',
        "add_header X 'it\\'s deny all;';",
        "denyall;",
        "deny_all on;",
        "xdeny all;",
        "set $deny all;",
        "set $a $deny;",
        "more_set_headers 'X: deny all';",
        # A comment starts only where a word could start.
        "set $a b#deny all;",
        "proxy_set_header X a#b; # c",
        "proxy_set_header X a;#deny all;\nproxy_pass http://x;",
        # A comment hides the semicolon and brace that follow it on its line.
        "# location / {\nproxy_pass http://x;",
        # Blocks without rules, deeper and shallower.
        "location /api { proxy_pass http://x; }",
        "location /api { if ($a) { set $b 1; } }",
        # A redirect is not a 4xx.
        "if ($a) { return 301 https://example.com; }",
        "return 200 'ok';",
        "return 204;",
        "return 302 /login;",
        # Escapes.
        "set $a 'x\\'y'; proxy_pass http://x;",
        'set $a "x\\"y;deny all;"; proxy_pass http://x;',
        # The word `include` or a block of another kind in a value.
        "set $a include;",
    ],
)
def test_text_with_no_access_rule_is_none(config: str) -> None:
    assert access_rules(config) == "no_rules"


@pytest.mark.parametrize(
    "config",
    [
        # Another file: its text is not here.
        "include /data/nginx/custom/rules.conf;",
        "include conf.d/*.conf;",
        "INCLUDE x;",
        "location / { include /x; }",
        # Code that can answer 403.
        "access_by_lua_block { if bad() then ngx.exit(403) end }",
        "access_by_lua_file /etc/x.lua;",
        "rewrite_by_lua_block { }",
        "content_by_lua_block { ngx.say('deny all;') }",
        "set_by_lua $a 'return 1';",
        "lua_need_request_body on;",
        "js_access x;",
        "js_import x from y.js;",
        "perl_set $a 'sub {}';",
        # A status an if block can answer, or one that is not a number.
        "if ($bad) { return 403; }",
        "if ($bad) { return 401 'no'; }",
        "if ($bad) { return 444; }",
        "location /a { return 404; }",
        "return 403;",
        "return 400;",
        "return 499;",
        "return $status;",
        "return ${s};",
        # Text that is not nginx.
        "deny all",
        "{",
        "}",
        "location / {",
        "proxy_pass http://x; }",
        ";",
        "'unterminated;",
        '"unterminated;',
        "set $a 'x'y;",
        'set $a "x"y;',
        "proxy_pass http://x\\",
        "a }",
        "{ a; }",
    ],
)
def test_text_the_reading_cannot_settle_is_unknown(config: str) -> None:
    assert access_rules(config) == "unknown"


@pytest.mark.parametrize(
    "value", [None, 5, 1.5, True, ["deny all;"], {"a": "deny all;"}, b"deny all;"]
)
def test_a_value_that_is_not_text_is_unknown(value: object) -> None:
    assert access_rules(value) == "unknown"


def test_text_one_character_past_four_mebibytes_is_unknown_and_exactly_that_is_read() -> None:
    limit = 4 * 1024 * 1024
    assert npm_config.MAX_CHARS == limit
    tail = "deny all;"
    exact = " " * (limit - len(tail)) + tail
    assert len(exact) == limit
    assert access_rules(exact) == "rules"
    # One more character: the rule at the end is not read.
    assert access_rules(" " + exact) == "unknown"


def test_a_call_reads_a_bounded_amount_of_text() -> None:
    budget = Budget(100)
    assert budget.rules("deny all;" + " " * 40) == "rules"
    assert budget.rules("deny all;" + " " * 80) == "unknown"
    # The text that did not fit is not counted: a shorter one still does.
    assert budget.rules("deny all;") == "rules"
    assert budget.rules(None) == "unknown"
    assert budget.rules("") == "no_rules"


def test_no_error_or_result_holds_any_of_the_text() -> None:
    for config in (
        f"auth_basic '{SECRET}",
        f"deny {SECRET}",
        f"{SECRET} }}",
        f"include {SECRET};",
        f"'{SECRET}'x;",
    ):
        result = access_rules(config)
        assert result in ("rules", "no_rules", "unknown")
        assert SECRET not in result


# --- in the tool -------------------------------------------------------------------------------


async def read(rows: list[Any], **arguments: Any) -> list[dict[str, Any]]:
    output, _ = await call(
        NPM,
        "npm_proxy_hosts",
        answers(**{HOSTS: rows}),
        arguments=arguments,
        credentials=CREDENTIALS,
    )
    return output.model_dump(mode="json")["hosts"]  # type: ignore[no-any-return]


def place(identifier: int, config: object, *locations: object, **extra: Any) -> dict[str, Any]:
    return host(
        identifier,
        [f"h{identifier}.example.com"],
        advanced_config=config,
        locations=list(locations),
        **extra,
    )


async def test_the_tool_tells_the_host_config_from_the_locations() -> None:
    rows = [
        place(1, "deny all;"),
        place(2, "proxy_set_header X y;"),
        place(3, "", {"path": "/admin", "advanced_config": "auth_basic 'x';"}),
        place(4, "deny all;", {"path": "/a", "advanced_config": "proxy_set_header X y;"}),
        place(5, "", {"path": "/a", "advanced_config": "include /x;"}),
        place(
            6, "", {"path": "/a", "advanced_config": ""}, {"path": "/b", "advanced_config": "x;"}
        ),
        place(
            7,
            "",
            {"path": "/a", "advanced_config": "include /x;"},
            {"advanced_config": "deny all;"},
        ),
        place(8, ""),
    ]
    got = {
        h["id"]: (h["config_access_rules"], h["location_access_rules"]) for h in await read(rows)
    }
    assert got == {
        1: ("rules", None),
        2: ("no_rules", None),
        3: ("no_rules", "rules"),
        4: ("rules", "no_rules"),
        5: ("no_rules", "unknown"),
        6: ("no_rules", "no_rules"),
        7: ("no_rules", "rules"),
        8: ("no_rules", None),
    }


async def test_a_location_with_no_config_of_its_own_has_none_and_an_odd_one_is_unknown() -> None:
    rows = [
        place(1, "", {"path": "/a"}),
        place(2, "", {"path": "/a", "advanced_config": None}),
        place(3, "", "not a location"),
        place(4, "", {"path": "/a", "advanced_config": 5}),
        place(5, None),
        place(7, None, {"path": "/a", "advanced_config": None}),
        place(6, 5),
    ]
    got = {
        h["id"]: (h["config_access_rules"], h["location_access_rules"]) for h in await read(rows)
    }
    assert got[1] == ("no_rules", "no_rules")
    assert got[2] == ("no_rules", "no_rules")
    assert got[3] == ("no_rules", "unknown")
    assert got[4] == ("no_rules", "unknown")
    # A null config is an empty one, as a location's is: the template renders it as nothing.
    assert got[5] == ("no_rules", None)
    assert got[7] == ("no_rules", "no_rules")
    assert got[6][0] == "unknown"


async def test_the_old_fields_are_what_they_were() -> None:
    [first] = await read([place(1, "deny all;", {"path": "/a", "advanced_config": "x;"})])
    assert first["has_advanced_config"] is True
    assert first["custom_locations"] == 1
    assert first["config_access_rules"] == "rules"


async def test_the_text_says_so_only_where_there_is_something_to_say() -> None:
    rows = [
        place(1, "deny all;"),
        place(2, "include /x;", {"path": "/a", "advanced_config": "deny all;"}),
        place(3, "x;", {"path": "/a", "advanced_config": "x;"}),
    ]
    output, _ = await call(
        NPM, "npm_proxy_hosts", answers(**{HOSTS: rows}), credentials=CREDENTIALS
    )
    lines = output.text().splitlines()
    assert lines[1].endswith("config access rules: rules")
    assert lines[2].endswith("config access rules: unknown, location access rules: rules")
    assert "access rules" not in lines[3]


async def test_nothing_of_a_config_is_returned_in_the_result_or_the_text() -> None:
    marker = "fake-config-marker-9137"
    rows = [
        place(
            1,
            f"deny {marker}; add_header X '{marker}';\ninclude /x/{marker};",
            {"path": f"/{marker}", "advanced_config": f"auth_basic '{marker}';"},
        ),
        place(2, f"'{marker}"),
        place(3, f"# {marker}\nreturn 403 '{marker}';"),
    ]
    output, _ = await call(
        NPM, "npm_proxy_hosts", answers(**{HOSTS: rows}), credentials=CREDENTIALS
    )
    shown = dumped(output) + output.text() + repr(output)
    assert marker not in shown


async def test_a_host_past_the_limit_is_not_read() -> None:
    rows = [place(i, "deny all;") for i in range(1, 6)]
    shown = await read(rows, limit=2)
    assert [h["config_access_rules"] for h in shown] == ["rules", "rules"]


async def test_a_call_reads_at_most_a_set_amount_of_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(npm_config, "MAX_TOTAL_CHARS", 3_000)
    config = "deny all;" + " " * 991
    rows = [place(i, config) for i in range(1, 6)]
    got = [h["config_access_rules"] for h in await read(rows)]
    assert got == ["rules", "rules", "rules", "unknown", "unknown"]


# --- time ------------------------------------------------------------------------------------


@pytest.mark.timing
@pytest.mark.parametrize(
    "unit",
    [
        "proxy_set_header X-A 'b';\n",
        "# a comment " + "c" * 50 + "\n",
        "location /a { set $x 1; }\n",
        "a b c d e f g h i j k l m n;\n",
        " \t\r\n",
        "\\\\ ",
        "a'b\"c#d$e{f ",
        "${${${ ",
        "x " * 30 + "\n",
    ],
)
def test_the_time_grows_in_step_with_the_length(unit: str) -> None:
    def cost(chars: int) -> float:
        config = (unit * (chars // len(unit) + 1))[:chars]
        start = time.perf_counter()
        access_rules(config)
        return time.perf_counter() - start

    small = min(cost(50_000) for _ in range(3))
    large = min(cost(1_000_000) for _ in range(2))
    # 20 times the text: a straight line is 20 times the time. A quadratic one is 400 times.
    assert large < small * 60 + 1.0
    assert large < 5.0


@pytest.mark.timing
@pytest.mark.parametrize(
    "config",
    [
        "a " * 500_000,
        "'" + "a" * 1_000_000,
        "a '" * 300_000,
        "{" * 1_000_000,
        "a {" * 300_000,
        "\\" * 1_000_000,
        "#" * 1_000_000,
        ";" * 1_000_000,
        "a;" * 500_000,
        "a;\n" * 330_000,
        "\n" * 1_000_000,
        "${" * 500_000,
        "'a' " * 250_000,
        '"' + '\\"' * 500_000,
    ],
)
def test_a_megabyte_of_any_kind_is_read_in_seconds(config: str) -> None:
    start = time.perf_counter()
    result = access_rules(config)
    assert time.perf_counter() - start < 5.0
    assert result in ("rules", "no_rules", "unknown")


@pytest.mark.timing
async def test_a_host_with_a_megabyte_of_config_costs_what_its_length_costs() -> None:
    config = "proxy_set_header X-Header 'value';\n" * 28_000
    assert len(config) > 900_000
    start = time.perf_counter()
    [shown] = await read([place(1, config + "deny all;")])
    assert time.perf_counter() - start < 5.0
    assert shown["config_access_rules"] == "rules"
    assert json.dumps(shown).count("X-Header") == 0
