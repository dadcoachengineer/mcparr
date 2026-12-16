from collections.abc import Mapping

import pytest
from pydantic import BaseModel, ConfigDict

from mcparr.config import KindSchema


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeArrOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_size: int = 50


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


FAKE_KINDS: Mapping[str, KindSchema] = {
    "fakearr": KindSchema(
        name="fakearr",
        credential_parts=frozenset({"api_key"}),
        required_parts=frozenset({"api_key"}),
        options=FakeArrOptions,
    ),
    "fakelogin": KindSchema(
        name="fakelogin",
        credential_parts=frozenset({"username", "password"}),
        required_parts=frozenset({"username", "password"}),
        options=NoOptions,
    ),
    "fakefile": KindSchema(
        name="fakefile",
        credential_parts=frozenset(),
        required_parts=frozenset(),
        options=NoOptions,
        url_required=False,
    ),
}
FAKE_TOOLS: frozenset[str] = frozenset({"fakearr_status", "fakearr_queue", "stack_health"})


@pytest.fixture
def kinds() -> Mapping[str, KindSchema]:
    return FAKE_KINDS


@pytest.fixture
def tools() -> frozenset[str]:
    return FAKE_TOOLS
