"""A refused instance form says what is wrong in a sentence for the field, with no place in
``config.yaml`` and no library wording (#463)."""

from __future__ import annotations

import pytest
from test_web_instances import Site, arr, create, site

pytestmark = pytest.mark.anyio

# The fixture of the Instances API tests, used here by name.
_FIXTURES = (site,)


async def _refused(site: Site, instance: dict[str, object]) -> dict[str, object]:
    async with site.client() as c:
        answer = await create(c, instance)
    assert answer.status_code == 400
    body: dict[str, object] = answer.json()
    assert not (site.data_dir / "config.yaml").exists() or not site.config().get("instances")
    return body


@pytest.mark.parametrize("url", ["not a url", "ftp://192.0.2.9", "http://user@192.0.2.9"])
async def test_a_bad_address_is_a_sentence_at_the_url_field(site: Site, url: str) -> None:
    body = await _refused(site, arr(url=url))
    assert body["field"] == "url"
    assert str(body["error"]).startswith("The URL must start with http:// or https://")
    assert "instances[" not in str(body["error"])


async def test_a_missing_credential_is_named_without_a_place_or_a_list(site: Site) -> None:
    instance = arr()
    instance["credential"] = {}
    body = await _refused(site, instance)
    assert body["field"] == "credential"
    assert body["error"] == "Add the missing credential: api key."


async def test_a_bad_option_value_is_named_and_marked_as_an_option(site: Site) -> None:
    body = await _refused(site, arr(options={"page_size": "many"}))
    assert body["field"] == "options"
    assert body["error"] == "Page size: must be a whole number"


async def test_an_option_the_app_does_not_have_says_so(site: Site) -> None:
    body = await _refused(site, arr(options={"timeout": 5}))
    assert body["field"] == "options"
    assert body["error"] == "Timeout: this app has no such option."
