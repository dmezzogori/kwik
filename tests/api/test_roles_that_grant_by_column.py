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
    from kwik.models import PermissionColumns
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory
    from tests.shared import ReplaceCRUDUsers

API = "/api/v1"
VAULT = "vault:open"
TOP = "top"
RESTRICTED = "restricted"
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


class ByName(CRUDUsers[User]):
    """An active role gives its permissions, and the one with the name `TOP` what that level gives."""

    async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
        """Ask whether the user is in that role."""
        held = await super().permission_names(user=user, context=context)
        return held | LEVELS[TOP] if await self.has_roles(user=user, roles=[TOP], context=context) else held


class WithTheList(CRUDUsers[User]):
    """A rule that is in `get_permissions`, and here adds nothing to kwik's."""

    async def get_permissions(self, *, user: User, context: MaybeUserCtx) -> list[PermissionColumns]:
        """Return what kwik does."""
        return await super().get_permissions(user=user, context=context)


class WithWhatSleeps(CRUDUsers[User]):
    """A rule that is in `dormant_permission_names`, and here adds nothing to kwik's."""

    async def dormant_permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
        """Return what kwik does."""
        return await super().dormant_permission_names(user=user, context=context)


class WithoutRestriction(ByRole):
    """Whoever is not in the role `RESTRICTED` may open the vault."""

    async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
        """Let a role take something away."""
        held = await super().permission_names(user=user, context=context)
        return held if any(role.is_active and role.name == RESTRICTED for role in user.roles) else held | {VAULT}


@pytest.fixture
async def remover(session: KwikAsyncSession, admin_user: User) -> User:
    """Return somebody who may do everything to a role but administer access control, and is in the restricted one."""
    rights = [
        *(Permissions.role_update, Permissions.user_update, Permissions.role_delete),
        *(Permissions.user_delete, Permissions.permission_delete),
    ]
    scenario = (
        Scenario()
        .with_role("removers", permissions=rights)
        .with_role(RESTRICTED)
        .with_user(name="remover", roles=["removers", RESTRICTED])
    )
    return (await scenario.build(session=session, admin_user=admin_user)).users["remover"]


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

    async def test_of_an_inactive_role(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        admin_user: User,
        role_factory: RoleFactory,
        loguru_messages: list[str],
    ) -> None:
        """Somebody may activate it later, so with a column of the application it takes the right for that as well."""
        role = await top_role(role_factory, session, is_active=False)

        given = await assign(identity_aware_client, helper, role, helper)

        if not OWN_MODELS:
            assert given.status_code == HTTPStatus.OK
            return
        assert given.status_code == HTTPStatus.FORBIDDEN
        assert given.json()["detail"] == "To assign an inactive role takes role_update and permission_update"
        line = f"refused user {helper.id} an action on role {role.id}: missing permissions ['permission_update']"
        assert any(line in message for message in loguru_messages)
        assert (await assign(identity_aware_client, admin_user, role, helper)).status_code == HTTPStatus.OK

    @pytest.mark.parametrize("rule", [WithTheList, WithWhatSleeps])
    async def test_of_an_inactive_role_with_a_rule_in_another_method(
        self,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        role_factory: RoleFactory,
        replace_crud_users: ReplaceCRUDUsers,
        rule: type[CRUDUsers[User]],
    ) -> None:
        """Each of the methods that say what somebody may do is a rule of the application, which may read a column."""
        replace_crud_users(rule)
        role = await role_factory(name="bakers", is_active=False)

        given = await assign(identity_aware_client, helper, role, helper)

        assert given.status_code == (HTTPStatus.FORBIDDEN if OWN_MODELS else HTTPStatus.OK), given.text

    async def test_with_the_guard_off(  # noqa: PLR0913, PLR0917
        self,
        settings: BaseKwikSettings,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        role_factory: RoleFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The settings of the application switch it off here too, for a role that is active and for one that is not."""
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)
        role = await top_role(role_factory, session)
        inactive = await role_factory(name="bakers", is_active=False)

        for each in (role, inactive):
            assert (await assign(identity_aware_client, helper, each, helper)).status_code == HTTPStatus.OK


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
        assert refused.json()["detail"] == "To activate a role takes role_update and permission_update"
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

        assigned = await assign(identity_aware_client, helper, role, helper)
        given = await identity_aware_client.put_as(helper, f"{API}/roles/{role.id}", json={"is_active": True})

        assert (assigned.status_code, given.status_code) == (HTTPStatus.OK, HTTPStatus.OK), given.text


class TestWhatTheCallerGains:
    """Any write of a role may give something to who is in it, or to who is not: the caller may gain nothing by it."""

    @pytest.mark.parametrize(
        ("made", "change"),
        [
            ({"name": TOP, "is_active": False}, {"is_active": True}),
            ({"name": "bakers", "is_active": True}, {"name": TOP}),
            ({"name": "bakers", "is_active": False}, {"name": TOP, "is_active": True}),
        ],
        ids=["switch", "name", "both"],
    )
    async def test_by_a_change_of_a_role_that_they_are_in(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        admin_user: User,
        replace_crud_users: ReplaceCRUDUsers,
        made: dict[str, object],
        change: dict[str, object],
    ) -> None:
        """They have made it themselves and joined it, and the last step is refused. Somebody who gains nothing may."""
        replace_crud_users(ByName)
        role_id = (await identity_aware_client.post_as(helper, f"{API}/roles/", json=made)).json()["id"]
        role = await session.get_one(Role, role_id)
        # With a column of the application this takes an administrator.
        assert (await assign(identity_aware_client, admin_user, role, helper)).status_code == HTTPStatus.OK

        refused = await identity_aware_client.put_as(helper, f"{API}/roles/{role_id}", json=change)

        assert refused.status_code == HTTPStatus.FORBIDDEN
        if not OWN_MODELS or "is_active" not in change:
            assert refused.json()["detail"] == DETAIL
        await session.refresh(role)
        assert {"name": role.name, "is_active": role.is_active} == made
        assert (
            await identity_aware_client.put_as(admin_user, f"{API}/roles/{role_id}", json=change)
        ).status_code == HTTPStatus.OK

    async def test_what_others_gain(  # noqa: PLR0913, PLR0917
        self,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        admin_context: UserCtx,
        role_factory: RoleFactory,
        user_factory: UserFactory,
        replace_crud_users: ReplaceCRUDUsers,
    ) -> None:
        """Is not looked at here: a role may have any number of users, and the handbook says so."""
        replace_crud_users(ByName)
        role = await role_factory(name="bakers")
        await crud_roles.assign_user(role=role, user=await user_factory(name="Anna"), context=admin_context)

        renamed = await identity_aware_client.put_as(helper, f"{API}/roles/{role.id}", json={"name": TOP})

        assert renamed.status_code == HTTPStatus.OK

    @pytest.mark.parametrize("path", ["/users/{user}", "/users"], ids=["one user", "all users"])
    async def test_by_leaving_a_role(
        self,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        remover: User,
        replace_crud_users: ReplaceCRUDUsers,
        path: str,
    ) -> None:
        """A role may take something away, and then nobody takes themselves out who lacks that."""
        role = (await session.scalars(select(Role).where(Role.name == RESTRICTED))).one()
        url = f"{API}/roles/{role.id}{path.format(user=remover.id)}"
        in_the_role = select(UserRole).where(UserRole.role_id == role.id)
        replace_crud_users(WithoutRestriction)

        refused = await identity_aware_client.delete_as(remover, url)

        assert refused.status_code == HTTPStatus.FORBIDDEN
        assert refused.json()["detail"] == DETAIL
        assert len((await session.scalars(in_the_role)).all()) == 1

        replace_crud_users(ByRole)
        assert (await identity_aware_client.delete_as(remover, url)).status_code == HTTPStatus.OK
        assert not (await session.scalars(in_the_role)).all()

    async def test_by_taking_somebody_else_out(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        remover: User,
        user_factory: UserFactory,
        admin_context: UserCtx,
        replace_crud_users: ReplaceCRUDUsers,
    ) -> None:
        """What this one user holds then, the caller needs as well."""
        role = (await session.scalars(select(Role).where(Role.name == RESTRICTED))).one()
        somebody = await user_factory(name="Anna")
        await crud_roles.assign_user(role=role, user=somebody, context=admin_context)
        replace_crud_users(WithoutRestriction)

        refused = await identity_aware_client.delete_as(remover, f"{API}/roles/{role.id}/users/{somebody.id}")

        assert refused.status_code == HTTPStatus.FORBIDDEN
        assert refused.json()["detail"] == DETAIL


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
