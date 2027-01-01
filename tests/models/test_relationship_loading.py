"""
What a query did not load is not loaded when it is read: the relationships of kwik's models raise.

`User.roles`, `Role.permissions`, `Role.users` and `Permission.roles` are mapped with `lazy="raise"`, so a query names
what it needs with a loader option, or `session.refresh(obj, ["roles"])` loads it later. An update through CRUD unloads
what its `select_options` do not name of the row itself, and nothing of another one. `ApiKey.user` comes with its key.
"""

from typing import TYPE_CHECKING, ClassVar

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import selectinload

from kwik.core.enum import Permissions
from kwik.crud import AutoCRUD, NoUserCtx, crud_roles, crud_users
from kwik.schemas import RoleUpdate, UserProfileUpdate, UserRegistration
from tests.app_models import ApiKey, Permission, Role, User
from tests.shared import marker_name

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.sql.base import ExecutableOption

    from kwik.crud import UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.models import Base

RAISES = "lazy='raise'"
NEW_EMAIL = "relationship-loading@example.com"
UNUSED_HASH = "no-password-has-this-hash"
KEY_SUFFIX = "last"
ONE_STATEMENT = 1
NEW_NAME = "renamed"
EVERY_PERMISSION = {member.value for member in Permissions}
ROLES = selectinload(User.roles)
ROLES_AND_PERMISSIONS = selectinload(User.roles).selectinload(Role.permissions)


class UsersWithRoles(AutoCRUD[NoUserCtx, User, UserRegistration, UserProfileUpdate, int]):
    """CRUD for users that loads their roles, and not the permissions of the roles."""

    select_options: ClassVar[tuple[ExecutableOption, ...]] = (ROLES,)


class UsersWithPermissions(AutoCRUD[NoUserCtx, User, UserRegistration, UserProfileUpdate, int]):
    """CRUD for users that loads their roles and the permissions of the roles."""

    select_options: ClassVar[tuple[ExecutableOption, ...]] = (ROLES_AND_PERMISSIONS,)


async def _admin_with_permissions(session: KwikAsyncSession, admin_user: User) -> User:
    """Return the admin as `session` holds it, with its roles and their permissions loaded."""
    user = (await session.scalars(select(User).where(User.id == admin_user.id).options(ROLES_AND_PERMISSIONS))).one()
    assert {permission.name for permission in user.permissions} == EVERY_PERMISSION
    return user


@pytest.mark.parametrize(
    ("model", "attr"), [(User, "roles"), (Role, "permissions"), (Role, "users"), (Permission, "roles")]
)
def test_relationships_raise(model: type[Base], attr: str) -> None:
    """The mapping itself says that the relationship raises."""
    assert inspect(model).relationships[attr].lazy == "raise"


def test_api_key_user_joined() -> None:
    """The user of an API key comes with the key, in the same statement."""
    assert inspect(ApiKey).relationships["user"].lazy == "joined"


async def test_user_permissions_property_raises_when_not_loaded(session: KwikAsyncSession, admin_user: User) -> None:
    """`User.permissions` reads the roles, so it raises for a user that was selected without them."""
    user = await session.get(User, admin_user.id)
    assert user is not None
    assert user is not admin_user  # which has its roles loaded, and is in no session
    assert "roles" in inspect(user).unloaded

    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = user.permissions


async def test_user_permissions_property_needs_the_permissions_of_the_roles(
    session: KwikAsyncSession, admin_user: User
) -> None:
    """The roles alone are not enough; with the permissions of the roles loaded too, the property reads them."""
    statement = select(User).where(User.id == admin_user.id)
    user = (await session.scalars(statement.options(ROLES))).one()

    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = user.permissions

    for role in user.roles:
        await session.refresh(role, ["permissions"])
    assert {permission.name for permission in user.permissions} == EVERY_PERMISSION


async def test_a_flushed_user_raises_until_its_roles_are_loaded(session: KwikAsyncSession) -> None:
    """No query has read it. A plain refresh reads the columns only, and one that names the roles loads them."""
    user = User(name="new", surname="user", email=NEW_EMAIL, hashed_password=UNUSED_HASH)
    session.add(user)
    await session.flush()
    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = user.roles

    await session.refresh(user)
    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = user.roles

    await session.refresh(user, ["roles"])
    assert user.roles == []


async def test_what_loads_when_it_is_read_raises_too(session: KwikAsyncSession, admin_user: User) -> None:
    """Neither a `run_sync` block, where a read may run a query, nor `awaitable_attrs` loads the roles."""
    user = await session.get_one(User, admin_user.id)

    with pytest.raises(InvalidRequestError, match=RAISES):
        await session.run_sync(lambda _session: user.roles)
    with pytest.raises(InvalidRequestError, match=RAISES):
        await user.awaitable_attrs.roles


async def test_the_user_of_an_api_key_has_no_roles_loaded(session: KwikAsyncSession, admin_user: User) -> None:
    """A query for a key joins its user, and nothing beyond it."""
    session.add(ApiKey(user_id=admin_user.id, name="key", key_hash=UNUSED_HASH, key_suffix=KEY_SUFFIX))
    await session.flush()
    session.expunge_all()

    api_key = (await session.scalars(select(ApiKey).where(ApiKey.key_hash == UNUSED_HASH))).one()

    assert api_key.user.id == admin_user.id
    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = api_key.user.roles


@pytest.mark.parametrize("model", [User, Role, Permission])
async def test_deleting_an_object_loads_nothing(
    session: KwikAsyncSession, admin_user: User, count_statements: Callable[[], int], model: type[Base]
) -> None:
    """`session.delete` leaves the relationships, which are view-only, alone: the DELETE is the only statement."""
    values = {
        User: {"name": "gone", "surname": "user", "email": NEW_EMAIL, "hashed_password": UNUSED_HASH},
        Role: {"name": marker_name(), "creator_user_id": admin_user.id},
        Permission: {"name": marker_name(), "creator_user_id": admin_user.id},
    }
    session.add(added := model(**values[model]))
    await session.flush()
    session.expunge_all()
    instance = await session.get_one(model, added.id)
    before = count_statements()

    await session.delete(instance)
    await session.flush()

    assert count_statements() - before == ONE_STATEMENT
    assert await session.get(model, added.id) is None


async def test_merge_takes_over_what_is_loaded(session: KwikAsyncSession, admin_user: User) -> None:
    """The merged user has its roles loaded when the given one has, and raises when it has not."""
    merged = await session.merge(admin_user)
    assert [role.id for role in merged.roles] == [role.id for role in admin_user.roles]

    session.expunge_all()
    without_roles = await session.get_one(User, admin_user.id)
    session.expunge(without_roles)
    merged = await session.merge(without_roles)
    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = merged.roles


async def test_an_update_unloads_what_was_loaded(
    session: KwikAsyncSession, no_user_context: NoUserCtx, admin_user: User
) -> None:
    """Without `select_options` the user comes back without its roles; a select with the option fills it again."""
    user = await _admin_with_permissions(session, admin_user)

    changes = UserProfileUpdate(name=NEW_NAME)
    assert await crud_users.update(entity_id=user.id, obj_in=changes, context=no_user_context) is user

    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = user.roles
    assert await _admin_with_permissions(session, admin_user) is user


async def test_an_update_of_a_role_unloads_its_permissions(
    session: KwikAsyncSession, admin_context: UserCtx, admin_user: User
) -> None:
    """Also for a user that has the role loaded: its `permissions` raise until they are loaded again."""
    user = await _admin_with_permissions(session, admin_user)
    (role,) = user.roles

    await crud_roles.update(entity_id=role.id, obj_in=RoleUpdate(name=NEW_NAME), context=admin_context)

    assert user.roles == [role]
    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = role.permissions
    with pytest.raises(InvalidRequestError, match=RAISES):
        _ = user.permissions


async def test_an_update_loads_what_select_options_name(
    session: KwikAsyncSession, no_user_context: NoUserCtx, admin_user: User
) -> None:
    """With the roles and their permissions in `select_options`, the updated user has both loaded."""
    user = await session.get_one(User, admin_user.id)
    assert "roles" in inspect(user).unloaded

    changes = UserProfileUpdate(name=NEW_NAME)
    assert await UsersWithPermissions().update(entity_id=user.id, obj_in=changes, context=no_user_context) is user

    assert {permission.name for permission in user.permissions} == EVERY_PERMISSION


@pytest.mark.parametrize("operation", ["get", "update"])
async def test_select_options_that_name_the_roles_leave_their_permissions_loaded(
    session: KwikAsyncSession, no_user_context: NoUserCtx, admin_user: User, operation: str
) -> None:
    """The options do not name the permissions, and the roles are other rows: they keep what they have loaded."""
    user = await _admin_with_permissions(session, admin_user)
    crud = UsersWithRoles()

    if operation == "get":
        await crud.get(entity_id=user.id, context=no_user_context)
    else:
        await crud.update(entity_id=user.id, obj_in=UserProfileUpdate(name=NEW_NAME), context=no_user_context)

    assert [role.id for role in user.roles] == [role.id for role in admin_user.roles]
    assert {permission.name for permission in user.permissions} == EVERY_PERMISSION
