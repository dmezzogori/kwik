"""
The guards of kwik's routes with a schema of an application: they look at what is written, and not at what was sent.

A schema may write a field in another way than the client has sent it, and may have another default.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from pydantic import field_serializer

from kwik.api import RoleSchemas, UserSchemas, build_api_router
from kwik.api.endpoints._changes import without_name
from kwik.core.enum import Permissions
from kwik.schemas import Given, PermissionUpdate, RoleUpdate, UserProfileUpdate
from kwik.testing import Scenario
from tests.support import serving

if TYPE_CHECKING:
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory
    from tests.app_models import User

API = "/api/v1"
NAME = "renamed"


class Inverted(RoleUpdate):
    """What is sent as off is written as on."""

    @field_serializer("is_active")
    def _inverted(self, value: bool | None) -> bool | None:  # noqa: FBT001
        return None if value is None else not value


class InvertedUser(UserProfileUpdate):
    """As `Inverted`, for a user."""

    @field_serializer("is_active")
    def _inverted(self, value: bool | None) -> bool | None:  # noqa: FBT001
        return None if value is None else not value


class OffByDefault(UserProfileUpdate):
    """Its default switches nobody off, since an update writes only what was sent."""

    is_active: Given[bool] = False


@pytest.fixture
async def helper(session: KwikAsyncSession, admin_user: User) -> User:
    """Return somebody who may change roles and users, and holds little else."""
    rights = [Permissions.role_update, Permissions.user_update]
    scenario = Scenario().with_role("helpers", permissions=rights).with_user(name="helper", roles=["helpers"])
    return (await scenario.build(session=session, admin_user=admin_user)).users["helper"]


async def test_a_role_that_is_switched_on(
    settings: BaseKwikSettings, session: KwikAsyncSession, helper: User, role_factory: RoleFactory
) -> None:
    """Nobody activates a role that grants more than they hold, whatever was sent."""
    role = await role_factory(name="bakers", permissions=["bread:bake"], is_active=False)
    router = build_api_router(role_schemas=RoleSchemas(update=Inverted))

    async with serving(router, settings, session) as client:
        refused = await client.put_as(helper, f"{API}/roles/{role.id}", json={"is_active": False})
        nothing = await client.put_as(helper, f"{API}/roles/{role.id}", json={"is_active": True})

    assert (refused.status_code, nothing.status_code) == (HTTPStatus.FORBIDDEN, HTTPStatus.OK)
    await session.refresh(role)
    assert role.is_active is False


async def test_a_user_who_is_switched_off(settings: BaseKwikSettings, session: KwikAsyncSession, helper: User) -> None:
    """Nobody deactivates their own account."""
    router = build_api_router(user_schemas=UserSchemas(update=InvertedUser))

    async with serving(router, settings, session) as client:
        refused = await client.put_as(helper, f"{API}/users/{helper.id}", json={"is_active": True})

    assert refused.status_code == HTTPStatus.FORBIDDEN
    await session.refresh(helper)
    assert helper.is_active


async def test_a_default_that_is_not_written(
    settings: BaseKwikSettings, session: KwikAsyncSession, helper: User, user_factory: UserFactory
) -> None:
    """It is no deactivation, which would be refused for one's own account."""
    user = await user_factory(name="Anna")
    router = build_api_router(user_schemas=UserSchemas(update=OffByDefault))

    async with serving(router, settings, session) as client:
        answers = [
            await client.put_as(helper, f"{API}/users/{each.id}", json={"name": NAME}) for each in (user, helper)
        ]

    assert [answer.status_code for answer in answers] == [HTTPStatus.OK] * 2
    await session.refresh(user)
    assert (user.name, user.is_active) == (NAME, True)


class TestWithoutName:
    """An update from which the name is taken out is otherwise the one that was sent."""

    def test_everything_else_stays(self) -> None:
        """No serializer runs, and the update itself does not change."""
        sent = Inverted(name=NAME, is_active=False)

        kept = without_name(sent)

        assert type(kept) is Inverted
        assert (kept.name, kept.is_active, kept.model_fields_set) == (None, False, {"is_active"})
        assert (sent.name, sent.model_fields_set) == (NAME, {"name", "is_active"})

    def test_an_extra_does_not_take_the_place_of_a_field(self) -> None:
        """A route of an application may have a schema that takes them."""

        class Open(RoleUpdate, extra="allow"):
            is_active: bool | None = None

        sent = Open.model_validate({"name": NAME, "is_active": False, "label": "x"})
        sent.__pydantic_extra__ = {"is_active": "not checked"}

        kept = without_name(sent)

        assert kept.is_active is False
        assert kept.model_extra == {"is_active": "not checked"}

    def test_a_name_without_a_default_is_gone(self) -> None:
        """As the update of a permission has it."""
        kept = without_name(PermissionUpdate(name=NAME))

        assert not hasattr(kept, "name")
        assert kept.model_fields_set == set()
