"""A save on another settings page writes the ``masking`` section back as it was loaded (#333).

The yardstick is the requirement: after a save of another page the policy that the section gives is
the same or stricter, and for a section of plain values (strings, whole numbers, booleans, null,
lists, maps) the section is the same to the letter. The oracle is ``resolve`` on the section as
first loaded, never on the output of ``config_document``.
"""

import datetime
import random
from collections.abc import Mapping

import pytest

from mcparr.config import Config, ConfigError, KindSchema, parse_config
from mcparr.kinds import KINDS
from mcparr.masking_policy import ValueKind, capabilities, resolve
from mcparr.web.instances import _dump, config_document, load_document

CAPS = capabilities(KINDS)
V = ValueKind

# Scalars and collections a person can write in YAML that are not plain values, or look like one.
ODD_VALUES = [
    "!!binary c2hvdw==",  # b"show"
    "!!binary bWFzaw==",  # b"mask"
    ".nan", ".inf", "-.inf", "1.5", "1e3", "-0.0", "0x10", "010", "1_000",
    "2020-01-02", "2020-01-02 03:04:05", "2020-01-02T03:04:05Z",
    "!!set {show, mask}", "!!omap [a: show]", "!!pairs [a: show]", "!!float 1", "!!int 7",
    "!!str show", "!!null ''", "'show'", '"mask"', "yes", "no", "on", "off", "~", "null",
    "true", "false", "[show]", "[]", "{}", "{address: show}", "[[show], {a: [mask]}]",
    "show", "mask", "' show'", "SHOW", "'\\u00e9'",
]  # fmt: skip
ODD_KEYS = [
    "address", "email", "user_name", "file_path", "tracker_name", "display_name", "credential",
    "1", "2.5", ".nan", "2020-01-02", "true", "null", "!!binary c2hvdw==", "show", "nothere",
]  # fmt: skip


def _section(rng: random.Random) -> str:
    services = [n for n, k in CAPS.items() if k.on_masker]
    lines = ["masking:"]
    if rng.random() < 0.1:
        lines.append(f"  services: {rng.choice(ODD_VALUES)}")
        return "\n".join(lines) + "\n"
    lines.append("  services:")
    for service in rng.sample(services, rng.randint(1, 4)):
        if rng.random() < 0.15:
            lines.append(f"    {service}: {rng.choice(ODD_VALUES)}")
            continue
        lines.append(f"    {service}:")
        for key in rng.sample(ODD_KEYS, rng.randint(1, 5)):
            lines.append(f"      {key}: {rng.choice(ODD_VALUES)}")
    if rng.random() < 0.3:
        lines.append(f"  {rng.choice(ODD_KEYS)}: {rng.choice(ODD_VALUES)}")
    return "\n".join(lines) + "\n"


def _is_plain(value: object) -> bool:
    if value is None or isinstance(value, bool | int | str):
        return True
    if isinstance(value, list):
        return all(_is_plain(v) for v in value)
    if isinstance(value, dict):
        return all(_is_plain(k) and _is_plain(v) for k, v in value.items())
    return False


def _save_another_page(
    text: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> tuple[Config, Config, bytes]:
    """Load a file, save the Server page (a change of the port), and load what was written."""
    loaded = parse_config(load_document(text.encode()), kinds=kinds, tools=tools)
    document = config_document(loaded)
    document["server"] = {"port": 8099}
    written = _dump(parse_config(document, kinds=kinds, tools=tools))
    return loaded, parse_config(load_document(written), kinds=kinds, tools=tools), written


def _shown(config: Config) -> dict[str, frozenset[ValueKind]]:
    return dict(resolve(config.masking, CAPS).policy.shown)


def test_random_sections_are_the_same_or_stricter_after_a_save_of_another_page(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    rng = random.Random(333)  # noqa: S311 - a seeded test generator
    plain_seen = odd_seen = 0
    for _ in range(2000):
        text = _section(rng)
        try:
            before, after, written = _save_another_page(text, kinds, tools)
        except ConfigError:
            continue  # the strict loader refuses the file (a repeated key): there is no section
        shown_before, shown_after = _shown(before), _shown(after)
        assert shown_before.keys() == shown_after.keys(), text
        for service, kinds_shown in shown_after.items():
            assert kinds_shown <= shown_before[service], (text, service)
        # With no change to the section, the policy is the same, not only no wider.
        assert shown_after == shown_before, text
        if _is_plain(before.masking):
            plain_seen += 1
            assert after.masking == before.masking, text
            # The same to the letter: a second save writes the same bytes.
            assert _save_another_page(written.decode(), kinds, tools)[2] == written
        else:
            odd_seen += 1
    assert plain_seen >= 100
    assert odd_seen >= 100


@pytest.mark.parametrize("odd", ["!!binary c2hvdw==", ".nan", "!!set {show, mask}", "2020-01-02"])
def test_a_value_that_is_not_plain_stays_masked_after_a_save(
    odd: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    text = f"masking:\n  services:\n    qbittorrent:\n      address: {odd}\n"
    before, after, _ = _save_another_page(text, kinds, tools)
    assert V.ADDRESS not in resolve(before.masking, CAPS).policy.shown_for("qbittorrent")
    assert V.ADDRESS not in resolve(after.masking, CAPS).policy.shown_for("qbittorrent")


def test_the_bytes_of_an_address_setting_do_not_become_show(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    text = "masking:\n  services:\n    qbittorrent:\n      address: !!binary c2hvdw==\n"
    _, after, written = _save_another_page(text, kinds, tools)
    assert after.masking == {"services": {"qbittorrent": {"address": b"show"}}}
    assert b"address: show" not in written


def test_a_nan_is_not_written_as_null_and_a_set_is_not_written_as_a_list(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    text = "masking:\n  services:\n    kuma:\n      email: .nan\n      address: !!set {a}\n"
    _, after, written = _save_another_page(text, kinds, tools)
    entries = after.masking["services"]["kuma"]
    assert entries["email"] != entries["email"]  # still a float that is not a number
    assert entries["address"] == {"a"}
    assert b"email: .nan" in written
    assert b"!!set" in written


def test_dates_floats_and_tuples_are_kept(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    section = {
        "services": {
            "kuma": {"address": datetime.date(2020, 1, 2), "email": 2.5, "user_name": ("show",)}
        }
    }
    config = Config(masking=section)
    document = config_document(config)
    assert document["masking"] == section
    assert document["masking"] is not section  # a copy: YAML would write anchors for shared objects
    written = _dump(parse_config(document, kinds=kinds, tools=tools))
    reloaded = parse_config(load_document(written), kinds=kinds, tools=tools)
    shown = resolve(reloaded.masking, CAPS).policy.shown_for("kuma")
    assert not shown & {V.ADDRESS, V.EMAIL, V.USER_NAME}


def test_a_section_of_plain_values_is_written_in_the_order_it_was_loaded(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    text = (
        "masking:\n  services:\n    qbittorrent:\n      user_name: show\n"
        "      address: mask\n    kuma:\n      email: show\n"
    )
    before, after, written = _save_another_page(text, kinds, tools)
    assert list(after.masking["services"]) == ["qbittorrent", "kuma"]
    assert list(after.masking["services"]["qbittorrent"]) == ["user_name", "address"]
    assert before.masking == after.masking
    assert written.count(b"masking:") == 1


@pytest.mark.parametrize("empty", ["[]", "{}", "''", "0", "false", "services:"])
def test_a_section_that_is_empty_but_not_null_is_not_dropped_by_a_save(
    empty: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    # `masking: []` is not a mapping, so every service shows nothing. Dropping it would give each
    # service its defaults, which shows more.
    text = f"masking: {empty}\n" if ":" not in empty else f"masking:\n  {empty}\n"
    before, after, _ = _save_another_page(text, kinds, tools)
    assert after.masking == before.masking
    assert _shown(after) == _shown(before)
