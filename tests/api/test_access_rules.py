"""
API tests for what somebody with a few rights may change about who may do what.

Covers the names of permissions and roles, taking rights away from others, and the accounts that the privilege
escalation guard protects.
"""

from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import delete, update

from kwik.core.enum import Permissions
from kwik.crud import Context, crud_permissions, crud_roles, crud_users
from kwik.models import RolePermission, UserRole
from kwik.schemas import PermissionDefinition, RoleDefinition, UserRegistration
from tests.app_models import Role
from tests.support import admin_headers_for

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx2 import Response

    from kwik.crud import MaybeUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory
    from tests.app_models import Permission, User
    from tests.shared import ReplaceCRUDUsers

    type HolderFactory = Callable[..., Awaitable[User]]

API = "/api/v1"
NEW_NAME = "kwik-test-new-name"
FREE_PERMISSION = "kwik-test-free-permission"
STRONG_PERMISSION = "kwik-test-strong-permission"
STRONG_ROLE = "kwik-test-strong-role"
OTHER_ROLE = "kwik-test-other-role"
SPELLED_NAME = "Kwik-Test-Spelled"
NEW_PASSWORD = "a-brand-new-password"
BEYOND_USER = "The user holds permissions that you lack"
INACTIVE_ROLE = "An inactive role of the user grants permissions that you lack"
NAME_NEEDS_BOTH = "A new name for a permission needs role_update as well as permission_update"
DUPLICATED = {"detail": "Entity already exists"}


async def _built_in(permission: Permissions, context: UserCtx) -> Permission:
    """Return the row of a built-in permission."""
    found = await crud_permissions.get_by_name(name=permission, context=context)
    assert found is not None
    return found


@pytest.fixture
def holder_of(user_factory: UserFactory, role_factory: RoleFactory, admin_context: UserCtx) -> HolderFactory:
    """Return an async factory of users whose only role grants the given built-in permissions."""

    async def make(*permissions: Permissions) -> User:
        user = await user_factory(name="holder")
        role = await role_factory(name="holder-role")
        for permission in permissions:
            row = await _built_in(permission, admin_context)
            await crud_roles.assign_permission(role=role, permission=row, context=admin_context)
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        return user

    return make


@pytest.fixture
async def strong_role(role_factory: RoleFactory) -> Role:
    """Return a role that grants a permission which nobody else holds, the administrator included."""
    return await role_factory(name=STRONG_ROLE, permissions=[STRONG_PERMISSION])


@pytest.fixture
async def strong_user(user_factory: UserFactory, strong_role: Role, admin_context: UserCtx) -> User:
    """Return a user in `strong_role`."""
    user = await user_factory(name="strong")
    await crud_roles.assign_user(role=strong_role, user=user, context=admin_context)
    return user


class TestPermissionNames:
    """Permissions are checked by name, so a new name is a matter of access control."""

    @pytest.mark.parametrize("guard", [True, False])
    async def test_new_name_needs_the_right_to_administer_access_control(  # noqa: PLR0913
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        admin_context: UserCtx,
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
        *,
        guard: bool,
    ) -> None:
        """
        With `permission_update` alone the name stays as it is, and the request that keeps it succeeds.

        The right is a permission of the route, so PRIVILEGE_ESCALATION_GUARD does not switch it off.
        """
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", guard)
        holder = await holder_of(Permissions.permission_update, Permissions.permission_read)
        own = await _built_in(Permissions.permission_read, admin_context)
        url = f"{API}/permissions/{own.id}"

        renamed = await identity_aware_client.put_as(holder, url, json={"name": NEW_NAME})
        kept = await identity_aware_client.put_as(holder, url, json={"name": Permissions.permission_read})

        assert renamed.status_code == HTTPStatus.FORBIDDEN
        assert renamed.json() == {"detail": NAME_NEEDS_BOTH}
        assert kept.status_code == HTTPStatus.OK
        assert kept.json() == {"id": own.id, "name": Permissions.permission_read}

    async def test_access_administrator_may_rename(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        permission_factory: PermissionFactory,
    ) -> None:
        """`role_update` with `permission_update` is enough, whether the caller holds the permission or not."""
        holder = await holder_of(Permissions.permission_update, Permissions.role_update)
        permission = await permission_factory(name=FREE_PERMISSION)

        response = await identity_aware_client.put_as(
            holder, f"{API}/permissions/{permission.id}", json={"name": NEW_NAME}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.json()["name"] == NEW_NAME

    @pytest.mark.parametrize("guard", [True, False])
    async def test_name_of_another_permission_is_refused(  # noqa: PLR0913
        self,
        identity_aware_client: IdentityAwareTestClient,
        admin_user: User,
        permission_factory: PermissionFactory,
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
        *,
        guard: bool,
    ) -> None:
        """A name that is taken gets the answer of a creation, with the guard on and off."""
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", guard)
        permission = await permission_factory(name=FREE_PERMISSION)
        taken = {"name": Permissions.role_update}

        created = await identity_aware_client.post_as(admin_user, f"{API}/permissions/", json=taken)
        renamed = await identity_aware_client.put_as(admin_user, f"{API}/permissions/{permission.id}", json=taken)

        assert created.status_code == renamed.status_code == HTTPStatus.CONFLICT
        assert renamed.json() == created.json() == DUPLICATED


class TestRoleNames:
    """Applications may check roles by name, so the name of a role is kept from those that its permissions exceed."""

    async def test_name_of_a_role_beyond_the_caller_stays(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        strong_role: Role,
        role_factory: RoleFactory,
    ) -> None:
        """`role_update` renames a role whose permissions the caller holds, and no other."""
        holder = await holder_of(Permissions.role_update)
        plain = await role_factory(name=OTHER_ROLE)

        beyond = await identity_aware_client.put_as(holder, f"{API}/roles/{strong_role.id}", json={"name": NEW_NAME})
        same = await identity_aware_client.put_as(holder, f"{API}/roles/{strong_role.id}", json={"name": STRONG_ROLE})
        within = await identity_aware_client.put_as(holder, f"{API}/roles/{plain.id}", json={"name": NEW_NAME})

        assert beyond.status_code == HTTPStatus.FORBIDDEN
        assert same.status_code == HTTPStatus.OK
        assert within.status_code == HTTPStatus.OK

    async def test_access_administrator_may_rename_any_role(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, strong_role: Role
    ) -> None:
        """Whoever may give a role its permissions may name it, without holding them."""
        response = await identity_aware_client.put_as(
            admin_user, f"{API}/roles/{strong_role.id}", json={"name": NEW_NAME}
        )

        assert response.status_code == HTTPStatus.OK

    async def test_name_of_another_role_is_refused(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, strong_role: Role
    ) -> None:
        """A name that is taken gets the answer of a creation."""
        taken = {"name": OTHER_ROLE}
        created = await identity_aware_client.post_as(admin_user, f"{API}/roles/", json={**taken, "is_active": True})
        assert created.status_code == HTTPStatus.OK

        response = await identity_aware_client.put_as(admin_user, f"{API}/roles/{strong_role.id}", json=taken)

        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == DUPLICATED


class TestTakingRightsAway:
    """Rights that the caller lacks are not theirs to take from others: they protect the accounts that hold them."""

    @pytest.fixture
    async def paths(self, strong_role: Role, strong_user: User, admin_context: UserCtx) -> dict[str, str]:
        """Return the path of each route that takes rights away, for `strong_user` and `strong_role`."""
        permission = await crud_permissions.get_by_name(name=STRONG_PERMISSION, context=admin_context)
        assert permission is not None
        return {
            "permission": f"{API}/permissions/{permission.id}",
            "roles of permission": f"{API}/permissions/{permission.id}/roles",
            "permissions of role": f"{API}/roles/{strong_role.id}/permissions",
            "users of role": f"{API}/roles/{strong_role.id}/users",
            "user of role": f"{API}/roles/{strong_role.id}/users/{strong_user.id}",
        }

    ROUTES = (
        ("permission", (Permissions.permission_delete,)),
        ("roles of permission", (Permissions.permission_delete,)),
        ("permissions of role", (Permissions.role_delete, Permissions.permission_delete)),
        ("users of role", (Permissions.role_delete, Permissions.user_delete)),
        ("user of role", (Permissions.role_update, Permissions.user_update)),
    )

    @pytest.mark.parametrize(("route", "rights"), ROUTES)
    async def test_rights_beyond_the_caller_stay(  # noqa: PLR0913
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        paths: dict[str, str],
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
        *,
        route: str,
        rights: tuple[Permissions, ...],
    ) -> None:
        """The permissions of the route are not enough, unless the guard is off."""
        holder = await holder_of(*rights)

        guarded = await identity_aware_client.delete_as(holder, paths[route])
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)
        unguarded = await identity_aware_client.delete_as(holder, paths[route])

        assert guarded.status_code == HTTPStatus.FORBIDDEN
        assert unguarded.status_code == HTTPStatus.OK

    @pytest.mark.parametrize("route", [route for route, _ in ROUTES])
    async def test_access_administrator_may_take_any_right_away(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, paths: dict[str, str], route: str
    ) -> None:
        """Whoever may give a permission to a role may take it away, without holding it."""
        response = await identity_aware_client.delete_as(admin_user, paths[route])

        assert response.status_code == HTTPStatus.OK

    async def test_permission_that_no_role_has_may_be_deleted(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        permission_factory: PermissionFactory,
    ) -> None:
        """`permission_delete` is enough for a permission that nobody can hold."""
        holder = await holder_of(Permissions.permission_delete)
        permission = await permission_factory(name=FREE_PERMISSION)

        response = await identity_aware_client.delete_as(holder, f"{API}/permissions/{permission.id}")

        assert response.status_code == HTTPStatus.OK

    async def test_users_may_leave_a_role(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """Acting on oneself is allowed, also for a role that is not active and so grants the caller nothing."""
        holder = await holder_of(Permissions.role_update, Permissions.user_update)
        dormant = await role_factory(name=OTHER_ROLE, is_active=False, permissions=[STRONG_PERMISSION])
        await crud_roles.assign_user(role=dormant, user=holder, context=admin_context)

        response = await identity_aware_client.delete_as(holder, f"{API}/roles/{dormant.id}/users/{holder.id}")

        assert response.status_code == HTTPStatus.OK

    async def test_rights_of_an_inactive_role_stay(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        strong_user: User,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """Somebody may activate it, so nobody who lacks what it grants takes somebody else out of it."""
        holder = await holder_of(Permissions.role_update, Permissions.user_update)
        dormant = await role_factory(name=OTHER_ROLE, is_active=False, permissions=[STRONG_PERMISSION])
        await crud_roles.assign_user(role=dormant, user=strong_user, context=admin_context)

        response = await identity_aware_client.delete_as(holder, f"{API}/roles/{dormant.id}/users/{strong_user.id}")

        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_switching_a_role_off_takes_its_rights_away(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        strong_role: Role,
        role_factory: RoleFactory,
        admin_user: User,
    ) -> None:
        """`role_update` switches a role off whose permissions the caller holds; the others take the right to more."""
        holder = await holder_of(Permissions.role_update)
        plain = await role_factory(name=OTHER_ROLE)
        off = {"is_active": False}

        beyond = await identity_aware_client.put_as(holder, f"{API}/roles/{strong_role.id}", json=off)
        within = await identity_aware_client.put_as(holder, f"{API}/roles/{plain.id}", json=off)
        by_administrator = await identity_aware_client.put_as(admin_user, f"{API}/roles/{strong_role.id}", json=off)
        already_off = await identity_aware_client.put_as(holder, f"{API}/roles/{strong_role.id}", json=off)

        assert beyond.status_code == HTTPStatus.FORBIDDEN
        assert [answer.status_code for answer in (within, by_administrator, already_off)] == [HTTPStatus.OK] * 3


class TestStoredSpelling:
    """A name comes out in lower case, and sending it back is no new name."""

    async def test_name_of_a_role_as_shown_is_no_change(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        strong_role: Role,
        session: KwikAsyncSession,
    ) -> None:
        """The caller may not rename the role, and what they send back leaves the stored name as it is."""
        holder = await holder_of(Permissions.role_update, Permissions.role_read)
        strong_role.name = SPELLED_NAME
        await session.flush()
        url = f"{API}/roles/{strong_role.id}"
        shown = (await identity_aware_client.get_as(holder, url)).json()

        response = await identity_aware_client.put_as(holder, url, json={"name": shown["name"], "is_active": True})

        assert shown["name"] == SPELLED_NAME.lower()
        assert response.status_code == HTTPStatus.OK
        await session.refresh(strong_role)
        assert strong_role.name == SPELLED_NAME

    async def test_name_of_a_permission_as_shown_is_no_change(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        permission_factory: PermissionFactory,
        session: KwikAsyncSession,
    ) -> None:
        """`permission_update` is enough to send back what was shown, and the stored name stays."""
        holder = await holder_of(Permissions.permission_update)
        permission = await permission_factory(name=FREE_PERMISSION)
        permission.name = SPELLED_NAME
        await session.flush()

        response = await identity_aware_client.put_as(
            holder, f"{API}/permissions/{permission.id}", json={"name": SPELLED_NAME.lower()}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.json() == {"id": permission.id, "name": SPELLED_NAME.lower()}
        await session.refresh(permission)
        assert permission.name == SPELLED_NAME


class TestProtectedAccounts:
    """What an account would hold again counts for its protection."""

    async def test_permissions_of_inactive_roles_protect_an_account(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        strong_role: Role,
        strong_user: User,
        admin_user: User,
    ) -> None:
        """Deactivating a role does not open the accounts in it to those whom it exceeds."""
        holder = await holder_of(Permissions.password_reset, Permissions.user_update, Permissions.impersonification)
        deactivated = await identity_aware_client.put_as(
            admin_user, f"{API}/roles/{strong_role.id}", json={"is_active": False}
        )
        assert deactivated.status_code == HTTPStatus.OK

        responses = [
            await identity_aware_client.put_as(
                holder, f"{API}/users/{strong_user.id}/reset-password", json={"new_password": NEW_PASSWORD}
            ),
            await identity_aware_client.put_as(holder, f"{API}/users/{strong_user.id}", json={"name": "Renamed"}),
            await identity_aware_client.post_as(holder, f"{API}/login/impersonate", params={"user_id": strong_user.id}),
        ]

        assert [response.status_code for response in responses] == [HTTPStatus.FORBIDDEN] * len(responses)
        assert [response.json()["detail"] for response in responses] == [INACTIVE_ROLE] * len(responses)

    async def test_access_administrator_passes_for_inactive_roles_only(
        self,
        identity_aware_client: IdentityAwareTestClient,
        admin_user: User,
        strong_role: Role,
        strong_user: User,
    ) -> None:
        """Whoever could give themselves the permission is not held up by a role that nobody uses any more."""
        url = f"{API}/users/{strong_user.id}"
        while_active = await identity_aware_client.put_as(admin_user, url, json={"is_active": False})
        await identity_aware_client.put_as(admin_user, f"{API}/roles/{strong_role.id}", json={"is_active": False})

        responses = [
            await identity_aware_client.post_as(
                admin_user, f"{API}/login/impersonate", params={"user_id": strong_user.id}
            ),
            await identity_aware_client.put_as(
                admin_user, f"{url}/reset-password", json={"new_password": NEW_PASSWORD}
            ),
            await identity_aware_client.put_as(admin_user, url, json={"is_active": False}),
        ]

        assert while_active.status_code == HTTPStatus.FORBIDDEN
        assert while_active.json()["detail"] == BEYOND_USER
        assert [response.status_code for response in responses] == [HTTPStatus.OK] * len(responses)


GUIDE = Path(__file__).resolve().parents[2] / "docs" / "handbook" / "docs" / "migration-2.0.md"


@pytest.fixture
def director_ids(replace_crud_users: ReplaceCRUDUsers) -> set[int]:
    """Replace `crud_users` by the class in the example of the migration guide, and return whom it favours."""
    if not GUIDE.is_file():
        pytest.skip("the handbook is not part of this distribution")
    section = GUIDE.read_text("utf-8").split("{#override-contract}", 1)[1]
    # The last line is the way of kwik 2 to replace the class, which 3.0 refuses.
    example, assigned, cls = section.split("```python\n", 1)[1].split("```", 1)[0].partition("crud_users.__class__ = ")
    assert assigned
    # The models too are those of kwik 2 there, and here those that the suite runs with.
    example = example.replace("from kwik.models import", "from tests.app_models import")
    names: dict[str, Any] = {}
    exec(example, names)  # noqa: S102 - the handbook of this repository
    replace_crud_users(names[cls.strip()])
    return names["director_ids"]


async def test_an_account_whose_rights_come_from_a_replaced_class_is_protected(
    identity_aware_client: IdentityAwareTestClient,
    holder_of: HolderFactory,
    user_factory: UserFactory,
    director_ids: set[int],
) -> None:
    """The example of the guide gives rights that no role grants, and the guard has to know them."""
    director = await user_factory(name="director")
    director_ids.add(director.id)
    holder = await holder_of(Permissions.password_reset, Permissions.user_update, Permissions.impersonification)

    reads = await identity_aware_client.get_as(director, f"{API}/roles/")
    responses = [
        await identity_aware_client.put_as(
            holder, f"{API}/users/{director.id}/reset-password", json={"new_password": NEW_PASSWORD}
        ),
        await identity_aware_client.put_as(holder, f"{API}/users/{director.id}", json={"name": "Renamed"}),
        await identity_aware_client.post_as(holder, f"{API}/login/impersonate", params={"user_id": director.id}),
    ]

    assert reads.status_code == HTTPStatus.OK
    assert [response.json()["detail"] for response in responses] == [BEYOND_USER] * len(responses)


@pytest.fixture
async def rival_ids(concurrent_client: KwikClient, admin_user: User) -> dict[str, int]:
    """Commit a user in a role with a permission that `actor`, who may reset passwords, lacks; return the ids."""
    async with concurrent_client.app.state.SessionLocal() as session, session.begin():
        context = Context(session=session, user=admin_user)
        ids: dict[str, int] = {}
        for name, permission in (("actor", Permissions.password_reset), ("target", STRONG_PERMISSION)):
            row = await crud_permissions.get_by_name(name=permission, context=context) or await crud_permissions.create(
                obj_in=PermissionDefinition(name=permission), context=context
            )
            role = await crud_roles.create(obj_in=RoleDefinition(name=f"{name}-role", is_active=True), context=context)
            user = await crud_users.create(
                obj_in=UserRegistration(name=name, surname=name, email=f"{name}@example.com", password=NEW_PASSWORD),
                context=context,
            )
            await crud_roles.assign_permission(role=role, permission=row, context=context)
            await crud_roles.assign_user(role=role, user=user, context=context)
            ids |= {name: user.id, f"{name} role": role.id, f"{name} permission": row.id}
        return ids


type Change = Callable[[KwikAsyncSession, dict[str, int]], Awaitable[object]]


async def _reset_while(
    client: KwikClient, rival_ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, before: Change, after: Change
) -> Response:
    """
    Have `actor` reset the password of `target`, with changes right before and after the guard reads its permissions.

    The wrapper around that read commits each change in a transaction of its own, so the order does not depend on the
    time.
    """

    async def commit(change: Change) -> None:
        async with client.app.state.SessionLocal() as other, other.begin():
            await change(other, rival_ids)

    read = crud_users.get_permissions

    async def read_between(*, user: User, context: MaybeUserCtx) -> list[Permission]:
        if user.id != rival_ids["target"]:
            return await read(user=user, context=context)
        await commit(before)
        permissions = await read(user=user, context=context)
        await commit(after)
        return permissions

    async with client.app.state.SessionLocal() as session:
        actor = await crud_users.get_if_exist(entity_id=rival_ids["actor"], context=Context(session=session, user=None))
    headers = await admin_headers_for(client, actor)
    monkeypatch.setattr(crud_users, "get_permissions", read_between)
    return await client.put(
        f"{API}/users/{rival_ids['target']}/reset-password", headers=headers, json={"new_password": NEW_PASSWORD}
    )


def _switch(*, on: bool) -> Change:
    """Return the change that switches the role of the target on or off."""
    return lambda session, ids: session.execute(update(Role).where(Role.id == ids["target role"]).values(is_active=on))


async def _nothing(session: KwikAsyncSession, ids: dict[str, int]) -> None:
    """Change nothing."""


@pytest.mark.parametrize(
    ("at_first", "before", "after"),
    [
        pytest.param(True, _switch(on=False), _nothing, id="off before the read"),
        pytest.param(True, _nothing, _switch(on=False), id="off after the read"),
        pytest.param(False, _switch(on=True), _nothing, id="on before the read"),
        pytest.param(False, _nothing, _switch(on=True), id="on after the read"),
        pytest.param(True, _switch(on=False), _switch(on=True), id="off during the read"),
        pytest.param(False, _switch(on=True), _switch(on=False), id="on during the read"),
    ],
)
async def test_role_switched_while_the_guard_reads_protects_the_account(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    rival_ids: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    at_first: bool,  # noqa: FBT001
    before: Change,
    after: Change,
) -> None:
    """Another transaction switches the role of the target right before or after the guard reads what it holds."""
    async with concurrent_client.app.state.SessionLocal() as session, session.begin():
        await _switch(on=at_first)(session, rival_ids)

    response = await _reset_while(concurrent_client, rival_ids, monkeypatch, before, after)

    assert response.status_code == HTTPStatus.FORBIDDEN


def _take(link: type[UserRole | RolePermission]) -> Change:
    """Return the change that takes the user, or the permission, away from the role of the target."""
    return lambda session, ids: session.execute(delete(link).where(link.role_id == ids["target role"]))


async def _give_user(session: KwikAsyncSession, ids: dict[str, int], role: str = "target role") -> None:
    """Assign the role to the target."""
    session.add(UserRole(user_id=ids["target"], role_id=ids[role], creator_user_id=ids["target"]))


async def _give_permission(session: KwikAsyncSession, ids: dict[str, int]) -> None:
    """Assign the permission to the role of the target."""
    session.add(
        RolePermission(
            role_id=ids["target role"], permission_id=ids["target permission"], creator_user_id=ids["target"]
        )
    )


async def _move_permission(session: KwikAsyncSession, ids: dict[str, int]) -> None:
    """Take the permission from the role of the target, and give it to an inactive one that the target gets."""
    await _take(RolePermission)(session, ids)
    role = Role(name=OTHER_ROLE, is_active=False, creator_user_id=ids["target"])
    session.add(role)
    await session.flush()
    moved = ids | {"target role": role.id}
    await _give_user(session, moved)
    await _give_permission(session, moved)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(_take(UserRole), _give_user, id="user taken from the role and given back"),
        pytest.param(_take(RolePermission), _give_permission, id="permission taken from the role and given back"),
        pytest.param(_take(RolePermission), _nothing, id="permission taken from the role"),
        pytest.param(_move_permission, _nothing, id="permission moved to an inactive role"),
    ],
)
async def test_assignment_changed_while_the_guard_reads_protects_the_account(
    concurrent_client: KwikClient,
    rival_ids: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    before: Change,
    after: Change,
) -> None:
    """What the target held when the guard began to look counts, as does what an inactive role grants at the end."""
    response = await _reset_while(concurrent_client, rival_ids, monkeypatch, before, after)

    assert response.status_code == HTTPStatus.FORBIDDEN
