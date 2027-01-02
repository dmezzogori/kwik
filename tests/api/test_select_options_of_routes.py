"""
The routes whose statement is not that of a CRUD class load what the class for their rows asks for all the same.

Ten routes of kwik list users, roles or permissions by what they have to do with each other. An application shows a
relationship there as in the other routes, so they apply the `list_options` of `crud_users`, `crud_roles` or
`crud_permissions`, whichever is in use when the request comes, or else its `select_options`.
"""

import json
from annotationlib import Format
from functools import partial
from http import HTTPStatus
from inspect import getmembers_static, signature
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import Mock

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.orm import joinedload, selectinload, undefer, with_expression, with_loader_criteria

from kwik._access import ACCESS_ADMINISTRATION
from kwik.api import PermissionSchemas, RoleSchemas, UserSchemas, build_api_router
from kwik.api.endpoints._lookups import options_to_look_up
from kwik.applications import Kwik
from kwik.auth import InMemoryAuthSessionStore, issue_session, refresh_session
from kwik.core.enum import Permissions
from kwik.crud import CRUDPermissions, CRUDRoles, CRUDUsers, crud_api_keys, crud_permissions, crud_roles, crud_users
from kwik.dependencies import ApiKeyContext  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.models import RolePermission, UserRole
from kwik.routers import ApiKeyRouter
from kwik.schemas import PermissionProfile, RoleProfile, TokenPayload, UserProfile
from kwik.security import authenticate_from_payload, verify_invitation_token
from kwik.seed import ADMIN_ROLE
from kwik.testing import KwikClient, Scenario, captured_statements, using
from kwik.testing.fixtures import bind_app_sessions
from tests.app_models import OWN_MODELS, Permission, Role, User
from tests.support import serving

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from httpx2 import Response
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.crud import NoUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory

API = "/api/v1"
ROLE = "bakers"
OTHER_ROLE = "millers"
PERMISSION = "bread:bake"
MEMBER = "baker"
# One more for the rows of the answer, and one for the user who asks, whom kwik reads through `crud_users` and with its
# `select_options`.
ONE_MORE, TWO_MORE = 1, 2
OWN_ALONE = pytest.mark.skipif(not OWN_MODELS, reason="needs KWIK_TEST_MODELS=own")


def _with_options(*options: ExecutableOption) -> dict[type, Any]:
    """Return an object of each CRUD class with the options, by the class."""
    made = {}
    for kind in (CRUDUsers, CRUDRoles, CRUDPermissions):

        class Own(kind):
            select_options: ClassVar[tuple[ExecutableOption, ...]] = options

        made[kind] = Own()
    return made


def _with_list_options(*options: ExecutableOption) -> dict[type, Any]:
    """Return an object of each CRUD class with the options for its lists alone, by the class."""
    made = {}
    for kind in (CRUDUsers, CRUDRoles, CRUDPermissions):

        class Own(kind):
            list_options: ClassVar[tuple[ExecutableOption, ...]] = options

        made[kind] = Own()
    return made


@pytest.fixture
async def ids(
    role_factory: RoleFactory, user_factory: UserFactory, admin_context: UserCtx, session: KwikAsyncSession
) -> dict[str, int]:
    """Return the ids of a user, of their role, and of the permission that it grants; the session holds none of them."""
    role = await role_factory(name=ROLE, permissions=[PERMISSION])
    await role_factory(name=OTHER_ROLE)
    user = await user_factory(name=MEMBER)
    await crud_roles.assign_user(role=role, user=user, context=admin_context)
    (permission,) = await crud_roles.get_permissions_assigned_to(role=role, context=admin_context)
    found = {"user": user.id, "role": role.id, "permission": permission.id}
    session.expunge_all()
    return found


# The ten routes, each with the object whose rows it lists, and an option for one of their relationships.
LISTS = [
    ("/roles/{role}/users", "crud_users", selectinload(User.roles)),
    ("/roles/{role}/available-users", "crud_users", selectinload(User.roles)),
    ("/roles/{role}/permissions", "crud_permissions", selectinload(Permission.roles)),
    ("/roles/{role}/available-permissions", "crud_permissions", selectinload(Permission.roles)),
    ("/users/{user}/roles", "crud_roles", selectinload(Role.permissions)),
    ("/users/{user}/permissions", "crud_permissions", selectinload(Permission.roles)),
    ("/users/me/roles", "crud_roles", selectinload(Role.permissions)),
    ("/users/me/permissions", "crud_permissions", selectinload(Permission.roles)),
    ("/permissions/{permission}/roles", "crud_roles", selectinload(Role.permissions)),
    ("/permissions/{permission}/available-roles", "crud_roles", selectinload(Role.permissions)),
]


@pytest.mark.parametrize("is_for_lists", [False, True], ids=["select_options", "list_options"])
@pytest.mark.parametrize(("path", "part", "option"), LISTS)
async def test_a_route_sends_one_statement_more_for_a_relationship(  # noqa: PLR0913, PLR0917
    identity_aware_client: IdentityAwareTestClient,
    admin_user: User,
    session: KwikAsyncSession,
    ids: dict[str, int],
    path: str,
    part: str,
    option: ExecutableOption,
    *,
    is_for_lists: bool,
) -> None:
    """The answer is the same, and the route asks the object that is in use at the request."""
    kinds = {"crud_users": CRUDUsers, "crud_roles": CRUDRoles, "crud_permissions": CRUDPermissions}
    own = (_with_list_options if is_for_lists else _with_options)(option)[kinds[part]]
    more = TWO_MORE if part == "crud_users" and not is_for_lists else ONE_MORE

    with captured_statements(session) as before:
        plain = await identity_aware_client.get_as(admin_user, API + path.format(**ids))
    with using(**{part: own}), captured_statements(session) as after:
        loaded = await identity_aware_client.get_as(admin_user, API + path.format(**ids))

    assert (plain.status_code, loaded.status_code) == (HTTPStatus.OK, HTTPStatus.OK)
    assert plain.json()
    assert loaded.json() == plain.json()
    assert len(after) - len(before) == more
    # The list is the last statement without options, and stays as it is with one for a statement of its own.
    assert before[-1] in after


@pytest.mark.parametrize("load", [selectinload, joinedload])
async def test_the_rows_have_what_the_options_load(
    session: KwikAsyncSession, admin_context: UserCtx, ids: dict[str, int], load: Callable[..., ExecutableOption]
) -> None:
    """Each once, also with a join that repeats the rows, and a role with its count."""
    user = await session.get_one(User, ids["user"])
    role = await session.get_one(Role, ids["role"])
    permission = await session.get_one(Permission, ids["permission"])
    users = _with_options(load(User.roles))[CRUDUsers]
    roles = _with_options(load(Role.permissions), load(Role.users), undefer(Role.user_count))[CRUDRoles]
    permissions = _with_options(load(Permission.roles))[CRUDPermissions]

    with using(crud_users=users, crud_roles=roles, crud_permissions=permissions):
        lists = {
            "roles": [
                await crud_roles.get_users_with(role=role, context=admin_context),
                await crud_roles.get_users_without(role_id=role.id, context=admin_context),
                await crud_roles.get_permissions_assigned_to(role=role, context=admin_context),
                await crud_roles.get_permissions_assignable_to(role=role, context=admin_context),
                await crud_users.get_permissions(user=user, context=admin_context),
            ],
            "permissions": [
                await crud_users.get_roles(user=user, context=admin_context),
                await crud_permissions.get_roles_assigned_to(permission=permission, context=admin_context),
                await crud_permissions.get_roles_assignable_to(permission=permission, context=admin_context),
            ],
        }

    for relationship, found in lists.items():
        for rows in found:
            assert rows
            assert len({row.id for row in rows}) == len(rows)
            assert all(relationship not in inspect(row).unloaded for row in rows)
    assert [row.user_count for rows in lists["permissions"] for row in rows] == [1, 1, 1, 0]


class _RoleShown(RoleProfile):
    """A role with its permissions."""

    permissions: list[PermissionProfile]


class _PermissionShown(PermissionProfile):
    """A permission with its roles."""

    roles: list[RoleProfile]


async def test_a_deleted_role_or_permission_is_shown_with_what_the_profile_names(
    settings: BaseKwikSettings,
    session: KwikAsyncSession,
    admin_user: User,
    ids: dict[str, int],
    role_factory: RoleFactory,
) -> None:
    """Both are without any: a role that has some is not deleted, and a permission is taken from its roles first."""
    empty_id = (await role_factory(name="empty")).id
    router = build_api_router(
        role_schemas=RoleSchemas(profile=_RoleShown), permission_schemas=PermissionSchemas(profile=_PermissionShown)
    )
    handed_on = []

    class Roles(CRUDRoles):
        select_options = (selectinload(Role.permissions),)

        async def delete(self, **given: Any) -> Any:  # noqa: ANN401
            handed_on.append(given["options"])
            return await super().delete(**given)

    class AllPermissions(CRUDPermissions):
        select_options = (selectinload(Permission.roles).undefer(Role.user_count),)

        async def delete(self, **given: Any) -> Any:  # noqa: ANN401
            handed_on.append(given["options"])
            return await super().delete(**given)

    with using(crud_roles=Roles(), crud_permissions=AllPermissions()):
        async with serving(router, settings, session) as client:
            shown = (await client.get_as(admin_user, f"{API}/roles/{empty_id}")).json()
            role = await client.delete_as(admin_user, f"{API}/roles/{empty_id}")
            held = (await client.get_as(admin_user, f"{API}/permissions/{ids['permission']}")).json()
            permission = await client.delete_as(admin_user, f"{API}/permissions/{ids['permission']}")

    assert (role.status_code, permission.status_code) == (HTTPStatus.OK, HTTPStatus.OK)
    # A deletion loads nothing by itself, though here the session holds both rows with what the profile names.
    assert handed_on == [Roles.select_options, AllPermissions.select_options]
    assert role.json() == shown
    assert shown["permissions"] == []
    assert [each["name"] for each in held["roles"]] == [ROLE]
    assert permission.json() == held | {"roles": []}


class _RoleFlagged(RoleProfile):
    """A role with a value that a `with_expression` of the application fills."""

    flagged: bool


@OWN_ALONE
async def test_a_deleted_role_is_shown_with_what_a_with_expression_fills(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User, role_factory: RoleFactory
) -> None:
    """Also on an attribute with a `default_expr`, which a second read of the role would leave at the default."""
    admin_id, empty_id = admin_user.id, (await role_factory(name="empty")).id
    session.expunge_all()

    class Roles(CRUDRoles):
        select_options = (with_expression(Role.flagged, Role.name == "empty"),)

    router = build_api_router(role_schemas=RoleSchemas(profile=_RoleFlagged))
    with using(crud_roles=Roles()):
        async with serving(router, settings, session) as client:
            caller = await session.get_one(User, admin_id)
            response = await client.delete_as(caller, f"{API}/roles/{empty_id}")

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json()["flagged"] is True


class _RoleWithUsers(RoleProfile):
    """A role with the users who have it."""

    users: list[UserProfile]


@pytest.mark.parametrize("is_held", [True, False])
@pytest.mark.parametrize("shown", ["permissions", "users"])
async def test_a_changed_role_does_not_show_what_a_criteria_hides(  # noqa: PLR0913, PLR0917
    settings: BaseKwikSettings,
    session: KwikAsyncSession,
    admin_user: User,
    admin_context: UserCtx,
    user_factory: UserFactory,
    permission_factory: PermissionFactory,
    ids: dict[str, int],
    shown: str,
    *,
    is_held: bool,
) -> None:
    """Also when the session holds the role already, as one of the user who asks, and its rows are read again."""
    role = await session.get_one(Role, ids["role"])
    for user in (await session.get_one(User, admin_user.id), await user_factory(name="hidden")):
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
    miller_id, mill_id = (await user_factory(name="miller")).id, (await permission_factory(name="corn:mill")).id
    hidden = await permission_factory(name="hidden")
    await crud_roles.assign_permission(role=role, permission=hidden, context=admin_context)
    session.expunge_all()

    class Users(CRUDUsers):
        select_options = (selectinload(User.roles),) if is_held else ()

    class Roles(CRUDRoles):
        select_options = (
            selectinload(getattr(Role, shown)),
            with_loader_criteria(Permission, Permission.name != "hidden"),
            with_loader_criteria(User, User.name != "hidden"),
        )

    profile = {"permissions": _RoleShown, "users": _RoleWithUsers}[shown]
    router, path = build_api_router(role_schemas=RoleSchemas(profile=profile)), f"{API}/roles/{ids['role']}"
    answers = []
    with using(crud_users=Users(), crud_roles=Roles()):
        async with serving(router, settings, session) as client:
            answers.append(await client.post_as(admin_user, f"{path}/users", json={"user_id": miller_id}))
            answers.append(await client.delete_as(admin_user, f"{path}/users/{miller_id}"))
            answers.append(await client.post_as(admin_user, f"{path}/permissions", json={"permission_id": mill_id}))
            answers.append(await client.delete_as(admin_user, f"{path}/permissions/{mill_id}"))
            answers.append(await client.delete_as(admin_user, f"{path}/permissions"))
            answers.append(await client.delete_as(admin_user, f"{path}/users"))

    assert {answer.status_code for answer in answers} == {HTTPStatus.OK}
    before, more = {"permissions": ([PERMISSION], "corn:mill"), "users": ([MEMBER, "admin"], "miller")}[shown]
    names = [sorted(row["name"] for row in answer.json()[shown]) for answer in answers]
    assert (
        names
        == {
            "permissions": [before, before, sorted([*before, more]), before, [], []],
            "users": [sorted([*before, more]), *[sorted(before)] * 4, []],
        }[shown]
    )


async def test_what_is_loaded_again_goes_by_the_criteria_of_its_class(
    session: KwikAsyncSession, admin_context: UserCtx, permission_factory: PermissionFactory, ids: dict[str, int]
) -> None:
    """A change of an assignment reads the collections of all three kinds of rows again, whoever has loaded them."""
    role = await session.get_one(Role, ids["role"])
    other = await session.scalar(select(Role).where(Role.name == OTHER_ROLE))
    user, permission = await session.get_one(User, ids["user"]), await session.get_one(Permission, ids["permission"])
    hidden = await permission_factory(name="hidden")
    await crud_roles.assign_permission(role=role, permission=hidden, context=admin_context)
    for row, name in ((role, "permissions"), (user, "roles"), (permission, "roles")):
        await session.refresh(row, [name])
    not_this_role = with_loader_criteria(Role, Role.name != ROLE)

    with using(
        crud_users=_with_options(not_this_role)[CRUDUsers],
        crud_roles=_with_options(with_loader_criteria(Permission, Permission.name != "hidden"))[CRUDRoles],
        crud_permissions=_with_options(not_this_role)[CRUDPermissions],
    ):
        await crud_roles.assign_user(role=other, user=user, context=admin_context)
        await crud_roles.assign_permission(role=other, permission=permission, context=admin_context)
        assert [[each.name for each in row.roles] for row in (user, permission)] == [[OTHER_ROLE], [OTHER_ROLE]]
        await crud_permissions.purge_all_roles(permission_id=permission.id, context=admin_context)
        assert role.permissions == []


async def test_the_role_that_a_change_returns_goes_by_the_criteria_too(
    session: KwikAsyncSession, admin_context: UserCtx, permission_factory: PermissionFactory, ids: dict[str, int]
) -> None:
    """A collection that it had loaded before is loaded again, and then without what the class of the roles hides."""
    role, permission = await session.get_one(Role, ids["role"]), await session.get_one(Permission, ids["permission"])
    hidden = await permission_factory(name="hidden")
    await crud_roles.assign_permission(role=role, permission=hidden, context=admin_context)
    await session.refresh(role, ["permissions"])

    with using(crud_roles=_with_options(with_loader_criteria(Permission, Permission.name != "hidden"))[CRUDRoles]):
        returned = await crud_roles.assign_permission(role=role, permission=permission, context=admin_context)

    assert [each.name for each in returned.permissions] == [PERMISSION]


async def test_a_mock_in_the_place_of_the_users_has_no_criteria(
    session: KwikAsyncSession, admin_context: UserCtx, ids: dict[str, int]
) -> None:
    """Its `select_options` are another mock, and the roles of a user are loaded again all the same."""
    user = await session.get_one(User, ids["user"], options=[selectinload(User.roles)])
    other = await session.scalar(select(Role).where(Role.name == OTHER_ROLE))

    with using(crud_users=Mock(spec=CRUDUsers)):
        await crud_roles.assign_user(role=other, user=user, context=admin_context)

    assert {each.name for each in user.roles} == {ROLE, OTHER_ROLE}


async def _permissions_if_loaded(*, role: Any, context: UserCtx) -> list[Any]:  # noqa: ANN401, ARG001
    """Give the permissions of a role that has them loaded, and pass over one that has not."""
    return [] if "permissions" in inspect(role).unloaded else list(role.permissions)


async def _roles_if_loaded(*, permission: Any, context: UserCtx) -> list[Any]:  # noqa: ANN401, ARG001
    """Give the roles of a permission that has them loaded, and pass over one that has not."""
    return [] if "roles" in inspect(permission).unloaded else list(permission.roles)


def _replacing(kind: type, name: str, method: Callable[..., Any], way: str, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """
    Return an object of a class of `kind` whose method `name` is replaced by `method`, which takes no object.

    One way is to assign another function to `kind` itself, which `monkeypatch` takes back after the test.
    """
    if way in {"instance", "partial"}:
        own = kind()
        setattr(own, name, method if way == "instance" else partial(method))
        return own

    async def in_the_class(self: object, **given: Any) -> Any:  # noqa: ANN401, ARG001
        return await method(**given)

    if way == "assigned later":
        monkeypatch.setattr(kind, name, in_the_class)
        return kind()
    return type("Own", (kind,), {name: staticmethod(method) if way == "staticmethod" else in_the_class})()


# The ways in which an application replaces a method.
WAYS = ["class", "instance", "staticmethod", "partial", "assigned later"]


class _Adding(CRUDRoles):
    """
    The roles of an application in which `ROLE` grants `implied` too, which no row says.

    The override knows the role by `sign`, which it reads in what the `select_options` load.
    """

    def __init__(self, implied: Any, options: tuple[ExecutableOption, ...], sign: Callable[[Any], bool]) -> None:  # noqa: ANN401
        """Take the permission that is added, the `select_options` and how to tell the role."""
        self.select_options = options
        super().__init__()
        self.implied, self.sign = implied, sign

    async def get_permissions_assigned_to(self, *, role: Any, context: UserCtx) -> list[Any]:  # noqa: ANN401
        """Add the permission to what is stored, for a role with the sign."""
        granted = await super().get_permissions_assigned_to(role=role, context=context)
        return [*granted, self.implied] if self.sign(role) else granted


def _has_the_permission(role: Any) -> bool:  # noqa: ANN401
    """Tell by the permissions of the role, when they are loaded, and pass over a role that has them not."""
    return "permissions" not in inspect(role).unloaded and any(each.name == PERMISSION for each in role.permissions)


# What an override reads of a role, each with the `select_options` that load it.
SIGNS = [
    pytest.param(lambda: (selectinload(Role.permissions),), _has_the_permission, id="relationship"),
    pytest.param(
        lambda: (with_expression(Role.suspended, Role.name == ROLE),),
        lambda role: role.suspended,
        id="expression",
        marks=OWN_ALONE,
    ),
    pytest.param(
        lambda: (with_expression(Role.flagged, Role.name == ROLE),),
        lambda role: role.flagged,
        id="expression with a default",
        marks=OWN_ALONE,
    ),
]


class TestWhatOptionsLeaveOut:
    """Options, and an override, may leave rows out of an answer. What kwik decides by these does not go by that."""

    @pytest.fixture
    async def helper(self, session: KwikAsyncSession, admin_user: User) -> User:
        """Return somebody who may assign users to roles and delete permissions, and does not hold `PERMISSION`."""
        rights = [Permissions.role_update, Permissions.user_update, Permissions.permission_delete]
        scenario = Scenario().with_role("helpers", permissions=rights).with_user(name="helper", roles=["helpers"])
        return (await scenario.build(session=session, admin_user=admin_user)).users["helper"]

    async def test_a_role_grants_what_its_list_does_not_show(
        self, identity_aware_client: IdentityAwareTestClient, helper: User, ids: dict[str, int]
    ) -> None:
        """Nobody gives a role to somebody that grants more than they hold themselves."""
        hidden = _with_options(with_loader_criteria(Permission, Permission.name != PERMISSION))
        path, body = f"{API}/roles/{ids['role']}/users", {"user_id": helper.id}

        with using(crud_permissions=hidden[CRUDPermissions]):
            response = await identity_aware_client.post_as(helper, path, json=body)

        assert response.status_code == HTTPStatus.FORBIDDEN
        assert response.json() == {"detail": "The role grants permissions that you lack"}

    async def test_a_permission_is_in_a_role_that_its_list_does_not_show(
        self, identity_aware_client: IdentityAwareTestClient, helper: User, ids: dict[str, int]
    ) -> None:
        """Nobody deletes a permission that they lack while a role has it."""
        hidden = _with_options(with_loader_criteria(Role, Role.name != ROLE))

        with using(crud_roles=hidden[CRUDRoles]):
            response = await identity_aware_client.delete_as(helper, f"{API}/permissions/{ids['permission']}")

        assert response.status_code == HTTPStatus.FORBIDDEN
        assert response.json() == {"detail": "Roles have the permission, and you lack it"}

    async def test_the_last_administrator_stays(
        self, identity_aware_client: IdentityAwareTestClient, session: KwikAsyncSession, admin_user: User
    ) -> None:
        """The right to administer access control counts where the list of the role does not show it."""
        hidden = _with_options(with_loader_criteria(Permission, Permission.name.not_in(ACCESS_ADMINISTRATION)))
        role_id = await session.scalar(select(Role.id).where(Role.name == ADMIN_ROLE))

        with using(crud_permissions=hidden[CRUDPermissions]):
            response = await identity_aware_client.put_as(
                admin_user, f"{API}/roles/{role_id}", json={"is_active": False}
            )

        assert response.status_code == HTTPStatus.CONFLICT

    async def test_a_user_has_a_role_that_the_list_does_not_show(
        self, session: KwikAsyncSession, admin_context: UserCtx, ids: dict[str, int]
    ) -> None:
        """`has_roles` goes by the assignments, and loads nothing that only an answer needs."""
        user = await session.get_one(User, ids["user"])
        hidden = _with_options(with_loader_criteria(Role, Role.name != ROLE), selectinload(Role.permissions))

        with using(crud_roles=hidden[CRUDRoles]), captured_statements(session) as statements:
            assert await crud_users.get_roles(user=user, context=admin_context) == []
            statements.clear()
            assert await crud_users.has_roles(user=user, roles=[ROLE], context=admin_context)
        assert len(statements) == 1

    @pytest.mark.parametrize("options", [[], [selectinload(Permission.roles)]])
    async def test_an_override_counts_too(  # noqa: PLR0913, PLR0917
        self,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        ids: dict[str, int],
        role_factory: RoleFactory,
        permission_factory: PermissionFactory,
        options: list[ExecutableOption],
    ) -> None:
        """A class may let a role grant more than its rows do, and the guard asks it as before."""
        implied = await permission_factory(name="bread:sell")
        role = await role_factory(name="sellers")

        class Own(CRUDRoles):
            async def get_permissions_assigned_to(self, **given: Any) -> list[Any]:  # noqa: ANN401
                return [*await super().get_permissions_assigned_to(**given), implied]

        with using(crud_roles=Own(), crud_permissions=_with_options(*options)[CRUDPermissions]):
            response = await identity_aware_client.post_as(
                helper, f"{API}/roles/{role.id}/users", json={"user_id": ids["user"]}
            )

        assert response.status_code == HTTPStatus.FORBIDDEN

    @pytest.mark.parametrize("way", WAYS)
    async def test_a_role_grants_what_an_override_passes_over(  # noqa: PLR0913, PLR0917
        self,
        identity_aware_client: IdentityAwareTestClient,
        session: KwikAsyncSession,
        helper: User,
        ids: dict[str, int],
        monkeypatch: pytest.MonkeyPatch,
        way: str,
    ) -> None:
        """Also one that gives nothing for a role whose relationship no option loads."""
        own = _replacing(CRUDRoles, "get_permissions_assigned_to", _permissions_if_loaded, way, monkeypatch)
        path, body = f"{API}/roles/{ids['role']}/users", {"user_id": helper.id}

        with using(crud_roles=own):
            response = await identity_aware_client.post_as(helper, path, json=body)

        assert response.status_code == HTTPStatus.FORBIDDEN, response.text
        assert response.json() == {"detail": "The role grants permissions that you lack"}
        assigned = select(UserRole.id).where(UserRole.role_id == ids["role"], UserRole.user_id == helper.id)
        assert await session.scalar(assigned) is None

    @pytest.mark.parametrize("way", WAYS)
    async def test_a_permission_is_in_a_role_that_an_override_passes_over(  # noqa: PLR0913, PLR0917
        self,
        identity_aware_client: IdentityAwareTestClient,
        session: KwikAsyncSession,
        helper: User,
        ids: dict[str, int],
        monkeypatch: pytest.MonkeyPatch,
        way: str,
    ) -> None:
        """Also one that gives nothing, as here for a permission whose roles are not loaded."""
        own = _replacing(CRUDPermissions, "get_roles_assigned_to", _roles_if_loaded, way, monkeypatch)

        with using(crud_permissions=own):
            response = await identity_aware_client.delete_as(helper, f"{API}/permissions/{ids['permission']}")

        assert response.status_code == HTTPStatus.FORBIDDEN, response.text
        assert response.json() == {"detail": "Roles have the permission, and you lack it"}
        assigned = select(RolePermission.role_id).where(RolePermission.permission_id == ids["permission"])
        assert await session.scalar(assigned) == ids["role"]

    async def test_an_override_may_put_a_permission_into_a_role(
        self,
        identity_aware_client: IdentityAwareTestClient,
        helper: User,
        role_factory: RoleFactory,
        permission_factory: PermissionFactory,
    ) -> None:
        """A class may count a role for a permission that no row gives it, and the guard asks it as before."""
        spare = await permission_factory(name="bread:sell")
        implying = await role_factory(name="sellers")

        class Own(CRUDPermissions):
            async def get_roles_assigned_to(self, **given: Any) -> list[Any]:  # noqa: ANN401
                return [*await super().get_roles_assigned_to(**given), implying]

        with using(crud_permissions=Own()):
            response = await identity_aware_client.delete_as(helper, f"{API}/permissions/{spare.id}")

        assert response.status_code == HTTPStatus.FORBIDDEN, response.text

    async def test_only_an_override_of_the_roles_has_the_stored_permissions_read_too(
        self,
        identity_aware_client: IdentityAwareTestClient,
        session: KwikAsyncSession,
        helper: User,
        ids: dict[str, int],
    ) -> None:
        """Plain kwik reads the permissions of the role once."""

        class Own(CRUDRoles):
            async def get_permissions_assigned_to(self, **given: Any) -> list[Any]:  # noqa: ANN401
                return await super().get_permissions_assigned_to(**given)

        path, body = f"{API}/roles/{ids['role']}/users", {"user_id": helper.id}

        with captured_statements(session) as plain:
            refused = await identity_aware_client.post_as(helper, path, json=body)
        with using(crud_roles=Own()), captured_statements(session) as overridden:
            also_refused = await identity_aware_client.post_as(helper, path, json=body)

        assert (refused.status_code, also_refused.status_code) == (HTTPStatus.FORBIDDEN, HTTPStatus.FORBIDDEN)
        assert len(overridden) - len(plain) == ONE_MORE

    async def test_only_an_override_of_the_permissions_has_the_stored_roles_read_too(
        self,
        identity_aware_client: IdentityAwareTestClient,
        session: KwikAsyncSession,
        helper: User,
        permission_factory: PermissionFactory,
    ) -> None:
        """Plain kwik reads the roles of the permission once, here of one that no role has."""
        spare_ids = [(await permission_factory(name=name)).id for name in ("bread:sell", "bread:slice")]

        class Own(CRUDPermissions):
            async def get_roles_assigned_to(self, **given: Any) -> list[Any]:  # noqa: ANN401
                return await super().get_roles_assigned_to(**given)

        with captured_statements(session) as plain:
            deleted = await identity_aware_client.delete_as(helper, f"{API}/permissions/{spare_ids[0]}")
        with using(crud_permissions=Own()), captured_statements(session) as overridden:
            also_deleted = await identity_aware_client.delete_as(helper, f"{API}/permissions/{spare_ids[1]}")

        assert (deleted.status_code, also_deleted.status_code) == (HTTPStatus.OK, HTTPStatus.OK)
        assert len(overridden) - len(plain) == ONE_MORE

    @pytest.mark.parametrize(("options", "sign"), SIGNS)
    async def test_a_role_grants_what_an_override_adds(  # noqa: PLR0913, PLR0917
        self,
        identity_aware_client: IdentityAwareTestClient,
        session: KwikAsyncSession,
        admin_user: User,
        ids: dict[str, int],
        permission_factory: PermissionFactory,
        options: Callable[[], tuple[ExecutableOption, ...]],
        sign: Callable[[Any], bool],
    ) -> None:
        """Also when the override tells the role by something that only the `select_options` load."""
        implied = await permission_factory(name=OTHER_PERMISSION)
        rights = [Permissions.role_update, Permissions.user_update, PERMISSION]
        scenario = Scenario().with_role("helpers", permissions=rights).with_user(name="helper", roles=["helpers"])
        helper = (await scenario.build(session=session, admin_user=admin_user)).users["helper"]
        path, body = f"{API}/roles/{ids['role']}/users", {"user_id": helper.id}

        with using(crud_roles=_Adding(implied, options(), sign)):
            response = await identity_aware_client.post_as(helper, path, json=body)

        assert response.status_code == HTTPStatus.FORBIDDEN, response.text
        assert response.json() == {"detail": "The role grants permissions that you lack"}
        assigned = select(UserRole.id).where(UserRole.role_id == ids["role"], UserRole.user_id == helper.id)
        assert await session.scalar(assigned) is None

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("DELETE", "/roles/{role}/users/{user}", None),
            ("POST", "/roles/{role}/users", {"user_id": "user"}),
        ],
    )
    async def test_a_user_keeps_a_role_that_an_override_adds_to(  # noqa: PLR0913, PLR0917
        self,
        identity_aware_client: IdentityAwareTestClient,
        session: KwikAsyncSession,
        admin_user: User,
        ids: dict[str, int],
        permission_factory: PermissionFactory,
        method: str,
        path: str,
        body: dict[str, str] | None,
    ) -> None:
        """Also when only the `select_options` of the users load into the role what the override reads."""
        implied = await permission_factory(name=OTHER_PERMISSION)
        rights = [Permissions.role_update, Permissions.user_update, PERMISSION]
        scenario = Scenario().with_role("helpers", permissions=rights).with_user(name="helper", roles=["helpers"])
        helper = (await scenario.build(session=session, admin_user=admin_user)).users["helper"]
        users = _with_options(selectinload(User.roles).selectinload(Role.permissions))[CRUDUsers]

        with using(crud_users=users, crud_roles=_Adding(implied, (), _has_the_permission)):
            response = await _send(identity_aware_client, helper, ids, method, path, body)

        assert response.status_code == HTTPStatus.FORBIDDEN, response.text
        assert response.json() == {"detail": "The role grants permissions that you lack"}
        assigned = select(UserRole.id).where(UserRole.role_id == ids["role"], UserRole.user_id == ids["user"])
        assert await session.scalar(assigned) is not None


OTHER_PERMISSION = "corn:mill"
NEW_NAME = "renamed"


@pytest.fixture
async def more_ids(  # noqa: PLR0913, PLR0917
    ids: dict[str, int],
    role_factory: RoleFactory,
    user_factory: UserFactory,
    admin_user: User,
    admin_context: UserCtx,
    session: KwikAsyncSession,
) -> dict[str, int]:
    """Add a second user and a second permission; the caller holds both permissions, and so may give them to others."""
    held_by_caller = await role_factory(name="full", permissions=[PERMISSION, OTHER_PERMISSION])
    await crud_roles.assign_user(role=held_by_caller, user=admin_user, context=admin_context)
    other = await user_factory(name="miller")
    permission_id = await session.scalar(select(Permission.id).where(Permission.name == OTHER_PERMISSION))
    empty_role_id = await session.scalar(select(Role.id).where(Role.name == OTHER_ROLE))
    found = ids | {"second_user": other.id, "second_permission": permission_id, "empty_role": empty_role_id}
    session.expunge_all()
    return found


# The routes that only look a row up before they do something with it: the method, the path, what is sent, where a text
# names an id, and the statements in an application whose three classes each have one `selectinload`: with no method of
# kwik replaced, and with one.
LOOKUPS = [
    ("PUT", "/roles/{role}", {"name": NEW_NAME}, 9, 10),
    ("PUT", "/permissions/{permission}", {"name": NEW_NAME}, 8, 9),
    ("POST", "/roles/{role}/permissions", {"permission_id": "second_permission"}, 9, 15),
    ("DELETE", "/roles/{role}/permissions/{permission}", None, 9, 15),
    ("POST", "/roles/{role}/users", {"user_id": "second_user"}, 13, 19),
    ("DELETE", "/roles/{role}/users/{user}", None, 13, 19),
    ("DELETE", "/roles/{role}/permissions", None, 12, 17),
    ("DELETE", "/roles/{role}/users", None, 12, 15),
    ("GET", "/roles/{role}/permissions", None, 6, 7),
    ("GET", "/roles/{role}/available-permissions", None, 6, 7),
    ("GET", "/roles/{role}/users", None, 6, 7),
    ("GET", "/permissions/{permission}/roles", None, 6, 7),
    ("GET", "/permissions/{permission}/available-roles", None, 6, 7),
]


async def _send(  # noqa: PLR0913, PLR0917
    client: IdentityAwareTestClient,
    caller: User,
    ids: dict[str, int],
    method: str,
    path: str,
    body: dict[str, str] | None,
) -> Response:
    """Send a request as `caller`, with the ids in the path and in the body."""
    send = getattr(client, f"{method.lower()}_as")
    sent = {} if body is None else {"json": {name: ids.get(value, value) for name, value in body.items()}}
    return await send(caller, API + path.format(**ids), **sent)


def _loading_one_relationship_each() -> dict[str, Any]:
    """Return the application of `LOOKUPS`, whose three classes each have one `selectinload`."""
    return {
        "crud_users": _with_options(selectinload(User.roles).undefer(Role.user_count))[CRUDUsers],
        "crud_roles": _with_options(selectinload(Role.permissions))[CRUDRoles],
        "crud_permissions": _with_options(selectinload(Permission.roles).undefer(Role.user_count))[CRUDPermissions],
    }


def _of_an_application(*_given: object, **_named: object) -> None:
    """Stand for what an application has put in the place of a method that no route here calls."""


# The statements of `DELETE /roles/{id}` in that application.
DELETING_A_ROLE = 8


async def test_the_deletion_of_a_role_reads_it_with_the_select_options(
    identity_aware_client: IdentityAwareTestClient,
    admin_user: User,
    session: KwikAsyncSession,
    more_ids: dict[str, int],
) -> None:
    """It is the row of the answer, unlike those of `LOOKUPS`."""
    with using(**_loading_one_relationship_each()), captured_statements(session) as sent:
        response = await _send(identity_aware_client, admin_user, more_ids, "DELETE", "/roles/{empty_role}", None)

    assert response.status_code == HTTPStatus.OK, response.text
    assert len(sent) == DELETING_A_ROLE


@pytest.mark.parametrize("is_replaced", [False, True])
@pytest.mark.parametrize(("method", "path", "body", "plain", "with_an_override"), LOOKUPS)
async def test_what_a_route_sends(  # noqa: PLR0913, PLR0917
    identity_aware_client: IdentityAwareTestClient,
    admin_user: User,
    session: KwikAsyncSession,
    more_ids: dict[str, int],
    method: str,
    path: str,
    body: dict[str, str] | None,
    plain: int,
    with_an_override: int,
    *,
    is_replaced: bool,
) -> None:
    """The rows that a route looks up are read without the relationships, unless a method of kwik is replaced."""
    own = _loading_one_relationship_each()
    if is_replaced:
        own["crud_permissions"].create = _of_an_application

    with using(**own), captured_statements(session) as sent:
        response = await _send(identity_aware_client, admin_user, more_ids, method, path, body)

    assert response.status_code == HTTPStatus.OK, response.text
    assert len(sent) == (with_an_override if is_replaced else plain)


def _methods_of(kind: type) -> list[str]:
    """Return the names of the methods of a class of kwik, but for the special ones, as ``__init__``."""
    return [name for name, _ in getmembers_static(kind, callable) if not name.startswith("__")]


@pytest.mark.parametrize("kind", [CRUDUsers, CRUDRoles, CRUDPermissions])
def test_every_method_that_is_replaced_brings_the_select_options_back(kind: type) -> None:
    """Whichever it is, so that none is forgotten when a route gives it a row one day."""
    part = {CRUDUsers: "crud_users", CRUDRoles: "crud_roles", CRUDPermissions: "crud_permissions"}[kind]
    forgotten = []

    for name in _methods_of(kind):
        own = kind()
        setattr(own, name, _of_an_application)
        with using(**{part: own}):
            if options_to_look_up() is not None:
                forgotten.append(name)

    assert forgotten == []
    with using(**{part: _with_options(selectinload(User.roles))[kind]}):
        assert options_to_look_up() == ()
    # A mock says nothing about itself.
    with using(**{part: Mock(spec=kind)}):
        assert options_to_look_up() is None


# What an override may read of a row, by the name of its argument, each loaded by the `select_options` alone.
READ = {
    "user": {"roles"},
    "role": {"permissions"} | ({"suspended", "flagged"} if OWN_MODELS else set()),
    "permission": {"roles"} | ({"suspended"} if OWN_MODELS else set()),
}


def _options_for(model: type, names: Collection[str]) -> tuple[ExecutableOption, ...]:
    """Return the options that load these relationships, and fill these values of a `with_expression` with True."""
    relationships = inspect(model).relationships
    return tuple(
        selectinload(getattr(model, name))
        if name in relationships
        else with_expression(getattr(model, name), model.id > 0)
        for name in names
    )


def _noting(kind: type, options: tuple[ExecutableOption, ...], lacking: dict[str, set[str]]) -> Any:  # noqa: ANN401
    """
    Return an object of a class of `kind` that replaces each public method which gets a role, a permission or a user.

    Each notes in `lacking`, by its name, what of `READ` the rows do not have, and goes on as kwik does.
    """

    def noting(name: str) -> Callable[..., Any]:
        async def method(self: Any, **given: Any) -> Any:  # noqa: ANN401
            for argument in READ.keys() & given.keys():
                there = {name for name, value in vars(given[argument]).items() if value not in (None, False)}
                lacking.setdefault(name, set()).update(READ[argument] - there)
            return await getattr(super(own, self), name)(**given)

        return method

    public = {name: getattr(kind, name) for name in _methods_of(kind) if not name.startswith("_")}
    with_a_row = [
        name
        for name, method in public.items()
        if READ.keys() & signature(method, annotation_format=Format.FORWARDREF).parameters
    ]
    own = type("Own", (kind,), {"select_options": options} | {name: noting(name) for name in with_a_row})
    return own()


async def test_an_override_gets_a_row_with_what_the_options_load(
    identity_aware_client: IdentityAwareTestClient,
    admin_user: User,
    session: KwikAsyncSession,
    more_ids: dict[str, int],
) -> None:
    """In each of the routes, whether the route gives it the row or the guard, as with kwik 2.9."""
    lacking: dict[str, set[str]] = {}
    own = {
        "crud_users": _with_options(*_options_for(User, READ["user"]))[CRUDUsers],
        "crud_roles": _noting(CRUDRoles, _options_for(Role, READ["role"]), lacking),
        "crud_permissions": _noting(CRUDPermissions, _options_for(Permission, READ["permission"]), lacking),
    }
    switched_off = ("PUT", "/roles/{role}", {"is_active": False}, 0, 0)

    with using(**own):
        for method, path, body, *_ in (*LOOKUPS, switched_off):
            session.expunge_all()
            response = await _send(identity_aware_client, admin_user, more_ids, method, path, body)
            assert response.status_code == HTTPStatus.OK, (method, path, response.text)

    # Every one of them: a new one needs a route above that calls it.
    assert lacking == {
        name: set()
        for name in (
            "get_users_with",
            "get_permissions_assigned_to",
            "get_permissions_assignable_to",
            "get_roles_assigned_to",
            "get_roles_assignable_to",
            "assign_permission",
            "remove_permission",
            "remove_all_permissions",
            "assign_user",
            "remove_user",
            "remove_all_users",
        )
    }


class _UserShown(UserProfile):
    """A user with their roles."""

    roles: list[RoleProfile]


def _in_any_nested_order(answer: Any, *, is_nested: bool = False) -> Any:  # noqa: ANN401
    """
    Return the answer with every list below its top in one order.

    A relationship without an `order_by` comes as PostgreSQL likes. A list that is the answer itself keeps its order,
    which kwik gives to some of them.
    """
    if isinstance(answer, dict):
        return {name: _in_any_nested_order(value, is_nested=True) for name, value in answer.items()}
    if isinstance(answer, list):
        rows = [_in_any_nested_order(row, is_nested=True) for row in answer]
        return sorted(rows, key=partial(json.dumps, sort_keys=True)) if is_nested else rows
    return answer


@pytest.mark.parametrize(("method", "path", "body", "plain", "with_an_override"), LOOKUPS)
async def test_the_answers_are_the_same(  # noqa: PLR0913, PLR0917
    settings: BaseKwikSettings,
    session: KwikAsyncSession,
    admin_user: User,
    more_ids: dict[str, int],
    method: str,
    path: str,
    body: dict[str, str] | None,
    plain: int,  # noqa: ARG001 - of the table, as the next
    with_an_override: int,  # noqa: ARG001
) -> None:
    """Also in the profiles that show a relationship, whether the row was looked up with the `select_options` or not."""
    router = build_api_router(
        user_schemas=UserSchemas(profile=_UserShown),
        role_schemas=RoleSchemas(profile=_RoleShown),
        permission_schemas=PermissionSchemas(profile=_PermissionShown),
    )
    admin_id, answers, numbers = admin_user.id, [], []

    for is_replaced in (False, True):
        own = _loading_one_relationship_each()
        if is_replaced:
            own["crud_users"].create = _of_an_application
        # Each time from the same rows.
        changes = await session.begin_nested()
        with using(**own):
            async with serving(router, settings, session) as client:
                caller = await session.get_one(User, admin_id)
                with captured_statements(session) as sent:
                    response = await _send(client, caller, more_ids, method, path, body)
        numbers.append(len(sent))
        await changes.rollback()
        session.expunge_all()
        assert response.status_code == HTTPStatus.OK, response.text
        answers.append(response.json())

    assert answers[0]
    assert _in_any_nested_order(answers[0]) == _in_any_nested_order(answers[1])
    # The two requests did not go the same way.
    assert numbers[0] < numbers[1]


# The routes that look a role, a permission or a user up by an id that the request names, by the row that is hidden.
# Not among them: `GET /roles/{id}/available-users`, of which the test below tells, `PUT /users/{id}/password`, which
# goes by `get`, and `POST /login/impersonate`.
FINDS = {
    "role": [
        ("GET", "/roles/{role}", None),
        ("PUT", "/roles/{role}", {"name": NEW_NAME}),
        ("DELETE", "/roles/{role}", None),
        ("GET", "/roles/{role}/permissions", None),
        ("GET", "/roles/{role}/available-permissions", None),
        ("GET", "/roles/{role}/users", None),
        ("POST", "/roles/{role}/permissions", {"permission_id": "second_permission"}),
        ("DELETE", "/roles/{role}/permissions/{permission}", None),
        ("POST", "/roles/{role}/users", {"user_id": "second_user"}),
        ("DELETE", "/roles/{role}/users/{user}", None),
        ("DELETE", "/roles/{role}/permissions", None),
        ("DELETE", "/roles/{role}/users", None),
    ],
    "permission": [
        ("GET", "/permissions/{permission}", None),
        ("PUT", "/permissions/{permission}", {"name": NEW_NAME}),
        ("DELETE", "/permissions/{permission}", None),
        ("GET", "/permissions/{permission}/roles", None),
        ("GET", "/permissions/{permission}/available-roles", None),
        ("DELETE", "/permissions/{permission}/roles", None),
        ("POST", "/roles/{role}/permissions", {"permission_id": "permission"}),
        ("DELETE", "/roles/{role}/permissions/{permission}", None),
    ],
    "user": [
        ("GET", "/users/{user}", None),
        ("PUT", "/users/{user}", {"name": NEW_NAME}),
        ("GET", "/users/{user}/permissions", None),
        ("GET", "/users/{user}/roles", None),
        ("PUT", "/users/{user}/reset-password", {"new_password": "anotherpassword1"}),
        ("POST", "/roles/{role}/users", {"user_id": "user"}),
        ("DELETE", "/roles/{role}/users/{user}", None),
    ],
}


def _hiding_by_criteria(kind: type, model: type, name: str) -> Any:  # noqa: ANN401
    """Return an object of a class of `kind` that a criteria keeps from the row of this name."""

    class Own(kind):
        select_options = (with_loader_criteria(model, model.name != name),)

    return Own()


def _hiding_in_an_override(kind: type, hidden_id: int) -> Any:  # noqa: ANN401
    """Return an object of a class of `kind` whose `get_if_exist` does not find the row with this id."""

    class Own(kind):
        async def get_if_exist(self, *, entity_id: int, context: UserCtx, options: Any = None) -> Any:  # noqa: ANN401
            if entity_id == hidden_id:
                raise self.not_found_error(entity_id)
            return await super().get_if_exist(entity_id=entity_id, context=context, options=options)

    return Own()


def _hiding_by_expression(kind: type, model: type, name: str) -> Any:  # noqa: ANN401
    """Return an object of a class of `kind` whose `get_if_exist` goes by a value that a `with_expression` fills."""

    class Own(kind):
        select_options = (with_expression(model.suspended, model.name == name),)

        async def get_if_exist(self, *, entity_id: int, context: UserCtx, options: Any = None) -> Any:  # noqa: ANN401
            row = await super().get_if_exist(entity_id=entity_id, context=context, options=options)
            if row.suspended:
                raise self.not_found_error(entity_id)
            return row

    return Own()


HIDDEN = {
    "role": ("crud_roles", CRUDRoles, Role, ROLE),
    "permission": ("crud_permissions", CRUDPermissions, Permission, PERMISSION),
    "user": ("crud_users", CRUDUsers, User, MEMBER),
}


@pytest.mark.parametrize("way", ["criteria", "override", pytest.param("expression", marks=OWN_ALONE)])
@pytest.mark.parametrize("row", FINDS)
async def test_a_hidden_row_is_not_found_by_any_route(
    identity_aware_client: IdentityAwareTestClient,
    admin_user: User,
    more_ids: dict[str, int],
    row: str,
    way: str,
) -> None:
    """
    Whether a criteria hides it or an override of `get_if_exist`, also one that goes by a `with_expression`.

    One route is the exception: `GET /roles/{id}/available-users` looks up no role, and lists everybody who is not in
    the role with the id. So for a hidden role it shows who is in it.
    """
    part, kind, model, name = HIDDEN[row]
    if way == "override":
        own = _hiding_in_an_override(kind, more_ids[row])
    else:
        own = (_hiding_by_criteria if way == "criteria" else _hiding_by_expression)(kind, model, name)

    with using(**{part: own}):
        answered = {
            (method, path): (await _send(identity_aware_client, admin_user, more_ids, method, path, body)).status_code
            for method, path, body in FINDS[row]
        }
        if row == "role":
            available = await identity_aware_client.get_as(
                admin_user, f"{API}/roles/{more_ids['role']}/available-users"
            )

    assert answered == dict.fromkeys(answered, HTTPStatus.NOT_FOUND)
    if row == "role":
        assert available.status_code == HTTPStatus.OK
        names = {each["name"] for each in available.json()}
        assert admin_user.name in names
        assert MEMBER not in names


NEW_PASSWORD, NEXT_PASSWORD = "anotherpassword1", "yetanotherpassword1"


class _ReadingUsers(CRUDUsers):
    """The users of an application whose `get` reads the roles of whomever it finds, as a rule about them may."""

    select_options = (selectinload(User.roles),)

    async def get(self, *, entity_id: int, context: UserCtx, options: Any = None) -> Any:  # noqa: ANN401
        user = await super().get(entity_id=entity_id, context=context, options=options)
        # Raises if they are not loaded.
        assert user is None or user.roles is not None
        return user


async def test_an_account_that_is_not_just_looked_up_is_read_with_its_relationships(  # noqa: PLR0913, PLR0917
    client: KwikClient,
    identity_aware_client: IdentityAwareTestClient,
    admin_user: User,
    session: KwikAsyncSession,
    settings: BaseKwikSettings,
    no_user_context: NoUserCtx,
    more_ids: dict[str, int],
) -> None:
    """
    Where its rights are asked, or it is what the caller gets, the `select_options` count.

    A rule of the application reads them, so each of these reads fails if it loads the columns alone. Nothing is held
    before a request, and before each call here.
    """
    user_id, admin_id = more_ids["user"], admin_user.id
    path = f"{API}/users/{user_id}"

    with using(crud_users=_ReadingUsers()):
        for method, url, body in (
            ("put", path, {"name": NEW_NAME}),
            ("get", f"{path}/permissions", None),
            ("get", f"{path}/roles", None),
            ("put", f"{path}/reset-password", {"new_password": NEW_PASSWORD}),
            ("put", f"{path}/password", {"old_password": NEW_PASSWORD, "new_password": NEXT_PASSWORD}),
        ):
            send = getattr(identity_aware_client, f"{method}_as")
            response = await send(admin_user, url, **({} if body is None else {"json": body}))
            assert response.status_code == HTTPStatus.OK, (url, response.text)

        impersonated = await identity_aware_client.post_as(admin_user, f"{API}/login/impersonate?user_id={user_id}")
        bearer = {"Authorization": f"Bearer {impersonated.json()['access_token']}"}
        assert (await client.get(f"{API}/users/me", headers=bearer)).status_code == HTTPStatus.OK
        assert (await client.post(f"{API}/login/stop_impersonating", headers=bearer)).status_code == HTTPStatus.OK

        session.expunge_all()
        await crud_users.admin_reset_password(user_id=user_id, password=NEW_PASSWORD, context=no_user_context)
        session.expunge_all()
        await authenticate_from_payload(
            payload=TokenPayload(sub=str(user_id), kwik_impersonate=""), settings=settings, session=session, store=None
        )

        store = InMemoryAuthSessionStore()
        own = await issue_session(user_id=admin_id, settings=settings, store=store)
        child = await issue_session(
            user_id=user_id,
            impersonator_user_id=admin_id,
            parent_session_id=own.record.id,
            settings=settings,
            store=store,
        )
        session.expunge_all()
        await refresh_session(
            refresh_token=child.token.refresh_token, settings=settings, store=store, context=no_user_context
        )

        invited = await crud_users.create_from_values(
            values={"name": "new", "surname": "comer", "email": "newcomer@example.com"}, context=no_user_context
        )
        invitation = await crud_users.invite(user=invited, settings=settings)
        session.expunge_all()
        assert await verify_invitation_token(invitation.token, settings, no_user_context) is not None

        key = await crud_api_keys.issue(name="till", user_id=user_id, context=no_user_context)
        router = ApiKeyRouter(prefix="/tills")

        @router.get("/owner")
        async def owner(context: ApiKeyContext) -> int:
            return context.user.id

        app = Kwik(settings=settings, api_router=router).app
        async with bind_app_sessions(app, session), KwikClient(app) as api_client:
            answer = await api_client.get(f"{API}/tills/owner", headers={"X-API-Key": key.key})
        assert answer.json() == user_id, answer.text


async def test_the_guard_gets_a_permission_with_what_the_options_load(
    identity_aware_client: IdentityAwareTestClient,
    admin_user: User,
    session: KwikAsyncSession,
    more_ids: dict[str, int],
) -> None:
    """`get_roles_assigned_to` of an application, which the guard asks, may read what the `select_options` load."""
    scenario = (
        Scenario()
        .with_role("purgers", permissions=[Permissions.permission_delete])
        .with_user(name="purger", roles=["purgers"])
    )
    purger = (await scenario.build(session=session, admin_user=admin_user)).users["purger"]

    class Reading(CRUDPermissions):
        select_options = (selectinload(Permission.roles),)

        async def get_roles_assigned_to(self, *, permission: Any, context: UserCtx) -> list[Any]:  # noqa: ANN401
            # Raises if they are not loaded.
            assert permission.roles is not None
            return await super().get_roles_assigned_to(permission=permission, context=context)

    with using(crud_permissions=Reading()):
        response = await identity_aware_client.delete_as(purger, f"{API}/permissions/{more_ids['permission']}")

    assert response.status_code == HTTPStatus.FORBIDDEN, response.text
