"""The routes of the handbook with which users manage their own API keys, as the page has them."""

import re
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter

from kwik.applications import Kwik
from kwik.security import create_token
from kwik.testing import IdentityAwareTestClient
from kwik.testing.client import KwikClient
from kwik.testing.fixtures import bind_app_sessions
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from tests.app_models import User

PAGE = Path(__file__).parents[2] / "docs" / "handbook" / "docs" / "authentication.md"
EXAMPLE = re.compile(r"\{#issuing-api-keys\}.*?```python\n(.*?)```", re.DOTALL)
PATH = "/api/v1/api-keys/"
DEFINITION = {"name": "ERP"}


@pytest.fixture
async def users(settings: BaseKwikSettings, session: KwikAsyncSession) -> AsyncGenerator[IdentityAwareTestClient]:
    """Return a client of an application with the routes of the page."""
    found = EXAMPLE.search(PAGE.read_text("utf-8"))
    assert found is not None
    page: dict[str, Any] = {"__name__": "example"}
    example = found[1].replace("from kwik.models.plain import", "from tests.app_models import")
    exec(compile(example, str(PAGE), "exec"), page)  # noqa: S102 - an example of kwik's own handbook
    router = APIRouter()
    router.include_router(page["keys_router"])
    app = Kwik(settings=settings, api_router=router).app
    async with running(app), bind_app_sessions(app, session), KwikClient(app) as client:
        yield IdentityAwareTestClient(client)


async def test_a_user_issues_lists_and_revokes_a_key(users: IdentityAwareTestClient, regular_user: User) -> None:
    """The key is in the first answer alone, which no browser keeps."""
    issued = await users.post_as(regular_user, PATH, json=DEFINITION)
    listed = await users.get_as(regular_user, PATH)
    revoked = await users.delete_as(regular_user, f"{PATH}{issued.json()['api_key']['id']}")

    assert issued.status_code == HTTPStatus.CREATED
    assert issued.headers["cache-control"] == "no-store"
    body = issued.json()
    assert body["key"].endswith(body["api_key"]["key_suffix"])
    assert listed.json() == [body["api_key"]]
    assert body["key"] not in listed.text
    assert revoked.status_code == HTTPStatus.OK
    assert revoked.json()["revoked_at"] is not None


async def test_the_key_of_somebody_else_is_not_found(
    users: IdentityAwareTestClient, regular_user: User, admin_user: User
) -> None:
    """Not for an administrator either, who needs another route."""
    issued = await users.post_as(regular_user, PATH, json=DEFINITION)

    refused = await users.delete_as(admin_user, f"{PATH}{issued.json()['api_key']['id']}")

    assert refused.status_code == HTTPStatus.NOT_FOUND
    assert (await users.get_as(admin_user, PATH)).json() == []
    assert (await users.get_as(regular_user, PATH)).json()[0]["revoked_at"] is None


async def test_no_key_changes_during_an_impersonation(
    users: IdentityAwareTestClient, settings: BaseKwikSettings, regular_user: User, admin_user: User
) -> None:
    """A key would go on after it. Whoever impersonates the user sees the keys."""
    issued = await users.post_as(regular_user, PATH, json=DEFINITION)
    token = create_token(user_id=regular_user.id, impersonator_user_id=admin_user.id, settings=settings).access_token
    headers = {"Authorization": f"Bearer {token}"}
    client = users._client

    refused = [
        await client.post(PATH, json=DEFINITION, headers=headers),
        await client.delete(f"{PATH}{issued.json()['api_key']['id']}", headers=headers),
    ]
    listed = await client.get(PATH, headers=headers)

    assert [response.status_code for response in refused] == [HTTPStatus.FORBIDDEN] * 2
    assert listed.json() == [issued.json()["api_key"]]
