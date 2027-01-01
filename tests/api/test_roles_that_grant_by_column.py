"""
Roles whose columns give rights, when `permission_names` of the application reads them.

Kwik's routes know what the permissions of a role grant. What else it gives shows only in what its users hold: an
assignment is looked at by that, and to write such a column or to activate the role is for who administers access.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from kwik.api import RoleSchemas, build_api_router
from kwik.core.enum import Permissions
from kwik.crud import CRUDUsers, crud_roles, crud_users
from kwik.models import UserRole
from kwik.schemas import RoleDefinition
from kwik.testing import Scenario
from tests.app_models import OWN_MODELS, Role, User
from tests.support import serving

if TYPE_CHECKING:
    from httpx import Response

    from kwik.crud import MaybeUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory
    from tests.shared import ReplaceCRUDUsers

API = "/api/v1"
VAULT = "vault:open"
TOP = "top"
# What a role gives by its level, beside the permissions that it has.
LEVELS: Final = {TOP: {VAULT}, "helpers": {Permissions.role_read}}
DETAIL = "The change gives permissions that you lack"
# kwik's own class has no column for a level, so the name is that where the suite runs with it.
LEVEL: Final = "label" if OWN_MODELS else "name"


class ByRole(CRUDUsers[User]):
    """An active role gives its permissions, and those of its level."""

    select_options = (selectinload(User.roles),)

    async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
        """Read the roles that the options have loaded."""
        held = await super().permission_names(user=user, context=context)
        levels = {getattr(role, LEVEL) for role in user.roles if role.is_active}
        return held.union(*(LEVELS.get(level, set()) for level in levels))


@pytest.fixture(autouse=True)
def _by_role(replace_crud_users: ReplaceCRUDUsers) -> None:
    """Let the level of a role count, unless a test gives another class."""
    replace_crud_users(ByRole)


@pytest.fixture
async def helper(session: KwikAsyncSession, admin_user: User) -> User:
    """Return somebody who may create and change roles and users, and does not administer access control."""
    rights = [Permissions.role_create, Permissions.role_update, Permissions.user_update]
    scenario = Scenario().with_role("helpers", permissions=rights).with_user(name="helper", roles=["helpers"])
    return (await scenario.build(session=session, admin_user=admin_user)).users["helper"]


async def top_role(factory: RoleFactory, session: KwikAsyncSession, *, is_active: bool = True) -> Role:
    """Return a role that gives a right by its level, and none by its permissions."""
    role = await factory(name=TOP, is_active=is_active)
    setattr(role, LEVEL, TOP)
    await session.flush()
    return role


async def assign(client: IdentityAwareTestClient, caller: User, role: Role, user: User) -> Response:
    """Let the caller put the user into the role."""
    return await client.post_as(caller, f"{API}/roles/{role.id}/users", json={"user_id": user.id})


class TestAnAssignment:
    """What the user holds with the role and did not hold before, the caller needs."""

    async def test_of_a_role_that_gives_more(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        role_factory: RoleFactory,
        user_factory: UserFactory,
        loguru_messages: list[str],
    ) -> None:
        """It is refused for oneself and for somebody else, and nobody is in the role."""
        role = await top_role(role_factory, session)
        somebody = await user_factory(name="Anna")
        role_id = role.id

        for user in (helper, somebody):
            refused = await assign(identity_aware_client, helper, role, user)
            assert refused.status_code == HTTPStatus.FORBIDDEN
            assert refused.json()["detail"] == DETAIL
            line = f"refused user {helper.id} an action on user {user.id}: missing permissions ['{VAULT}']"
            assert any(line in message for message in loguru_messages)

        assert not (await session.scalars(select(UserRole).where(UserRole.role_id == role_id))).all()

    async def test_of_a_role_that_gives_what_the_caller_holds(
        self,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        admin_context: UserCtx,
        role_factory: RoleFactory,
        user_factory: UserFactory,
    ) -> None:
        """It is made, and the answer has the role with the number of its users."""
        somebody = await user_factory(name="Anna")
        role = await top_role(role_factory, admin_context.session)
        await crud_roles.assign_user(role=role, user=helper, context=admin_context)
        given = await assign(identity_aware_client, helper, role, somebody)

        assert given.status_code == HTTPStatus.OK, given.text
        assert given.json()["user_count"] == len([helper, somebody])
        assert await crud_users.has_permissions(
            user=await crud_users.get_if_exist(entity_id=somebody.id, context=admin_context),
            permissions=[VAULT],
            context=admin_context,
        )

    async def test_of_an_inactive_role(
        self,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        role_factory: RoleFactory,
    ) -> None:
        """It gives nothing yet: whoever activates it has to administer access control."""
        role = await top_role(role_factory, session, is_active=False)

        assert (await assign(identity_aware_client, helper, role, helper)).status_code == HTTPStatus.OK

    async def test_with_the_guard_off(  # noqa: PLR0913, PLR0917
        self,
        settings: BaseKwikSettings,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        role_factory: RoleFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The settings of the application switch it off here too."""
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)
        role = await top_role(role_factory, session)

        assert (await assign(identity_aware_client, helper, role, helper)).status_code == HTTPStatus.OK


class TestAnActivation:
    """A role with a column of the application may give its users more than its permissions say."""

    @pytest.mark.skipif(not OWN_MODELS, reason="needs KWIK_TEST_MODELS=own")
    async def test_of_a_role_with_a_column_of_the_application(
        self,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        admin_user: User,
        role_factory: RoleFactory,
    ) -> None:
        """It needs `role_update` and `permission_update` together, whatever the column has."""
        role = await role_factory(name="bakers", is_active=False)
        path = f"{API}/roles/{role.id}"

        refused = await identity_aware_client.put_as(helper, path, json={"is_active": True})
        renamed = await identity_aware_client.put_as(helper, path, json={"name": "millers"})
        assert refused.status_code == HTTPStatus.FORBIDDEN
        assert refused.json()["detail"] == "Activating a role needs role_update and permission_update"
        assert renamed.status_code == HTTPStatus.OK
        assert await session.scalar(select(Role.is_active).where(Role.id == role.id)) is False

        given = await identity_aware_client.put_as(admin_user, path, json={"is_active": True})
        again = await identity_aware_client.put_as(helper, path, json={"is_active": True})
        assert (given.status_code, again.status_code) == (HTTPStatus.OK, HTTPStatus.OK)

    @pytest.mark.parametrize("why", ["kwik's own rule", "the guard is off", "no column"])
    async def test_that_the_permission_of_the_route_is_enough_for(  # noqa: PLR0913, PLR0917
        self,
        settings: BaseKwikSettings,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        role_factory: RoleFactory,
        replace_crud_users: ReplaceCRUDUsers,
        monkeypatch: pytest.MonkeyPatch,
        why: str,
    ) -> None:
        """Where no column of a role can give anything, or nobody asks, it is as before."""
        if why == "no column" and OWN_MODELS:
            pytest.skip("needs kwik's own class for roles")
        if why == "kwik's own rule":
            replace_crud_users(CRUDUsers)
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", why != "the guard is off")
        role = await role_factory(name="bakers", is_active=False)

        given = await identity_aware_client.put_as(helper, f"{API}/roles/{role.id}", json={"is_active": True})

        assert given.status_code == HTTPStatus.OK, given.text


@pytest.mark.skipif(not OWN_MODELS, reason="needs KWIK_TEST_MODELS=own")
async def test_a_role_that_one_makes_for_oneself(
    settings: BaseKwikSettings, session: KwikAsyncSession, helper: User
) -> None:
    """To create one with a level is refused, and one without it gives nothing when it is assigned."""

    class AppRole(RoleDefinition):
        label: str = "none"

    router = build_api_router(role_schemas=RoleSchemas(definition=AppRole))
    async with serving(router, settings, session) as client:
        refused = await client.post_as(helper, f"{API}/roles/", json={"name": "x", "is_active": True, "label": TOP})
        plain = await client.post_as(helper, f"{API}/roles/", json={"name": "x", "is_active": True})
        role = await session.get_one(Role, plain.json()["id"])
        assigned = await assign(client, helper, role, helper)

    assert (refused.status_code, plain.status_code) == (HTTPStatus.FORBIDDEN, HTTPStatus.OK)
    assert assigned.status_code == HTTPStatus.OK
