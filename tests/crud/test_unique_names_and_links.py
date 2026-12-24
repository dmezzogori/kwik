"""
Names of roles and permissions are unique, as are emails and assignments, also when two transactions write at once.

The first transaction writes and stays open; the second finds nothing, writes the same, and waits for the first in the
database. When the first has committed, the second gets the answer that it would have had after it: an entity of that
name or email exists, or the assignment is there already. Its transaction can go on.

The tests use `concurrent_client`, so all that they write is on a database that is dropped after each of them.
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete, func, inspect, select
from sqlalchemy.exc import IntegrityError

from kwik.crud import Context, crud_permissions, crud_roles, crud_users
from kwik.crud._duplicates import refuse_duplicate
from kwik.database import KwikAsyncSession
from kwik.exceptions import DuplicatedEntityError
from kwik.models import Permission, Role, RolePermission, User, UserRole
from kwik.schemas import (
    PermissionDefinition,
    PermissionUpdate,
    RoleDefinition,
    RoleUpdate,
    UserProfileUpdate,
    UserRegistration,
)
from kwik.testing import IdentityAwareTestClient
from tests.support import until_one_waits

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from kwik.crud import UserCtx
    from kwik.crud.permissions import CRUDPermission
    from kwik.crud.roles import CRUDRole
    from kwik.models import Base
    from kwik.testing.client import KwikClient

    type Write[T] = Callable[[UserCtx], Awaitable[T]]
    type Named = tuple[CRUDRole | CRUDPermission, Callable[[str], RoleDefinition | PermissionDefinition], type[Base]]

ROLES_PATH = "/api/v1/roles/"
PERMISSIONS_PATH = "/api/v1/permissions/"
TAKEN = "taken"
OTHER = "other"
TAKEN_EMAIL = "taken@example.com"
# The schemas write it as `TAKEN`.
IN_CODE = " Taken "
ONE_ROW = 1
NO_ROW = 0
ONE_USER = 1
NO_USER = 0


async def create_role(context: UserCtx) -> Role:
    """Create the role `TAKEN`."""
    return await crud_roles.create(obj_in=RoleDefinition(name=TAKEN, is_active=True), context=context)


async def create_permission(context: UserCtx) -> Permission:
    """Create the permission `TAKEN`."""
    return await crud_permissions.create(obj_in=PermissionDefinition(name=TAKEN), context=context)


async def create_missing_role(context: UserCtx, *, raise_on_error: bool = False) -> Role:
    """Create the role `TAKEN` unless there is one."""
    return await crud_roles.create_if_not_exist(
        obj_in=RoleDefinition(name=TAKEN, is_active=True),
        context=context,
        filters={"name": TAKEN},
        raise_on_error=raise_on_error,
    )


async def create_missing_permission(context: UserCtx, *, raise_on_error: bool = False) -> Permission:
    """Create the permission `TAKEN` unless there is one."""
    return await crud_permissions.create_if_not_exist(
        obj_in=PermissionDefinition(name=TAKEN),
        context=context,
        filters={"name": TAKEN},
        raise_on_error=raise_on_error,
    )


def user_named(name: str) -> UserRegistration:
    """Return the registration of a user with this name, and with an email made of it."""
    return UserRegistration(name=name, surname="user", email=f"{name}@example.com", password="password1234")


async def create_user(context: UserCtx) -> User:
    """Create the user `TAKEN`, with the email `TAKEN_EMAIL`."""
    return await crud_users.create(obj_in=user_named(TAKEN), context=context)


async def create_missing_user(context: UserCtx, *, raise_on_error: bool = False) -> User:
    """Create the user with the email `TAKEN_EMAIL` unless there is one."""
    return await crud_users.create_if_not_exist(
        obj_in=user_named(TAKEN), context=context, filters={"email": TAKEN_EMAIL}, raise_on_error=raise_on_error
    )


class Writers:
    """Two transactions of the application's own sessions, whose writes meet in the database."""

    def __init__(self, client: KwikClient, user: User) -> None:
        """Write through the session factory of `client`, as `user`."""
        self.sessions = client.app.state.SessionLocal
        self.user = user

    async def commit[T](self, write: Write[T]) -> T:
        """Run `write` in a transaction of its own and commit it."""
        async with self.sessions.begin() as session:
            return await write(Context(session=session, user=self.user))

    async def count(self, model: type[Base]) -> int:
        """Count the rows of an association table, or the rows of an entity named `TAKEN`."""
        statement = select(func.count()).select_from(model)
        if model in {Role, Permission, User}:
            statement = statement.where(model.name == TAKEN)
        async with self.sessions() as session:
            return await session.scalar(statement)

    async def meet[T](self, first: Write[object], second: Awaitable[T]) -> T:
        """Run `first`, start `second`, which has to wait for it, commit the first, and return what `second` does."""
        async with self.sessions.begin() as session:
            await first(Context(session=session, user=self.user))
            waiting = asyncio.ensure_future(second)
            await until_one_waits(self.sessions)
        return await waiting


@pytest.fixture
def writers(concurrent_client: KwikClient, admin_user: User) -> Writers:
    """Return the writers on the database of `concurrent_client`."""
    return Writers(concurrent_client, admin_user)


creations = pytest.mark.parametrize(
    ("create", "model"), [(create_role, Role), (create_permission, Permission)], ids=["role", "permission"]
)
idempotent_creations = pytest.mark.parametrize(
    ("create", "create_missing", "model"),
    [
        (create_role, create_missing_role, Role),
        (create_permission, create_missing_permission, Permission),
        (create_user, create_missing_user, User),
    ],
    ids=["role", "permission", "user"],
)


@creations
async def test_a_name_is_created_once(writers: Writers, create: Write[Role | Permission], model: type[Base]) -> None:
    """Of two creations at the same time the second is refused, and what its transaction writes after it is saved."""

    async def create_and_go_on(context: UserCtx) -> None:
        with pytest.raises(DuplicatedEntityError):
            await create(context)
        await crud_roles.create(obj_in=RoleDefinition(name=OTHER, is_active=True), context=context)

    await writers.meet(create, writers.commit(create_and_go_on))

    assert await writers.count(model) == ONE_ROW
    assert await writers.commit(lambda context: crud_roles.get_by_name(name=OTHER, context=context)) is not None


@creations
async def test_an_update_to_a_taken_name_is_refused(
    writers: Writers, create: Write[Role | Permission], model: type[Base]
) -> None:
    """The object keeps its name, stays readable, and the transaction goes on."""
    crud, definition, change = (
        (crud_roles, RoleDefinition(name=OTHER, is_active=True), RoleUpdate)
        if model is Role
        else (crud_permissions, PermissionDefinition(name=OTHER), PermissionUpdate)
    )
    await writers.commit(create)

    async def rename(context: UserCtx) -> None:
        other = await crud.create(obj_in=definition, context=context)
        with pytest.raises(DuplicatedEntityError):
            await crud.update(entity_id=other.id, obj_in=change(name=TAKEN), context=context)
        assert other.name == OTHER

    await writers.commit(rename)

    assert await writers.count(model) == ONE_ROW
    assert await writers.commit(lambda context: crud.get_by_name(name=OTHER, context=context)) is not None


async def take_the_email(user: User, context: UserCtx) -> User:
    """Give `user` the email `TAKEN_EMAIL`."""
    return await crud_users.update(entity_id=user.id, obj_in=UserProfileUpdate(email=TAKEN_EMAIL), context=context)


@pytest.mark.parametrize("write", [lambda _, context: create_user(context), take_the_email], ids=["create", "update"])
async def test_an_email_is_given_once(writers: Writers, write: Callable[[User, UserCtx], Awaitable[User]]) -> None:
    """A creation or an update with an email that another transaction writes is refused, and its transaction goes on."""

    async def write_and_go_on(context: UserCtx) -> None:
        other = await crud_users.create(obj_in=user_named(OTHER), context=context)
        with pytest.raises(DuplicatedEntityError):
            await write(other, context)
        assert other.name == OTHER
        assert other.email != TAKEN_EMAIL

    await writers.meet(create_user, writers.commit(write_and_go_on))

    assert await writers.count(User) == ONE_ROW
    assert await writers.commit(lambda context: crud_users.get_by_email(email=user_named(OTHER).email, context=context))


@idempotent_creations
async def test_create_if_not_exist_returns_what_the_other_created(
    writers: Writers,
    create: Write[Role | Permission],
    create_missing: Write[Role | Permission],
    model: type[Base],
) -> None:
    """The second of two calls at the same time returns the row of the first."""
    found = await writers.meet(create, writers.commit(create_missing))

    assert found.name == TAKEN
    assert await writers.count(model) == ONE_ROW


@idempotent_creations
async def test_create_if_not_exist_raises_on_what_the_other_created(
    writers: Writers,
    create: Write[Role | Permission],
    create_missing: Callable[..., Awaitable[Role | Permission]],
    model: type[Base],
) -> None:
    """With `raise_on_error` the second of two calls at the same time is refused."""
    with pytest.raises(DuplicatedEntityError):
        await writers.meet(create, writers.commit(lambda context: create_missing(context, raise_on_error=True)))

    assert await writers.count(model) == ONE_ROW


both = pytest.mark.parametrize(
    "named",
    [
        (crud_roles, lambda name: RoleDefinition(name=name, is_active=True), Role),
        (crud_permissions, lambda name: PermissionDefinition(name=name), Permission),
    ],
    ids=["role", "permission"],
)


async def create_missing(named: Named, name: str, context: UserCtx, **options: bool) -> Role | Permission:
    """Create the role or permission unless there is one, with `name` in the filters as in the definition."""
    crud, define, _ = named
    return await crud.create_if_not_exist(obj_in=define(name), context=context, filters={"name": name}, **options)


@both
async def test_create_if_not_exist_finds_the_name_that_the_schema_wrote(admin_context: UserCtx, named: Named) -> None:
    """A second call with capitals and spaces around the name returns the row of the first, as a seed relies on."""
    first = await create_missing(named, IN_CODE, admin_context)

    assert first.name == TAKEN
    assert await create_missing(named, IN_CODE, admin_context) is first
    with pytest.raises(DuplicatedEntityError):
        await create_missing(named, IN_CODE, admin_context, raise_on_error=True)


@both
async def test_create_if_not_exist_finds_what_another_transaction_wrote_from_the_same_name(
    writers: Writers, named: Named
) -> None:
    """The lookup after a refusal knows the name as the schema writes it too."""
    crud, define, _ = named

    found = await writers.meet(
        lambda context: crud.create(obj_in=define(IN_CODE), context=context),
        writers.commit(lambda context: create_missing(named, IN_CODE, context)),
    )

    assert found.name == TAKEN


@both
async def test_a_name_that_came_past_the_schemas_is_found_as_it_is(admin_context: UserCtx, named: Named) -> None:
    """It gets no double in lower case, and comes before one that exists."""
    crud, define, model = named
    options = {"is_active": True} if model is Role else {}
    row = model(name=IN_CODE, creator_user_id=admin_context.user.id, **options)
    admin_context.session.add(row)

    assert await create_missing(named, IN_CODE, admin_context) is row

    await crud.create(obj_in=define(TAKEN), context=admin_context)
    assert await create_missing(named, IN_CODE, admin_context) is row
    assert await crud.get_by_name(name=IN_CODE, context=admin_context) is row


@both
async def test_get_by_name_finds_the_name_that_the_schema_wrote(admin_context: UserCtx, named: Named) -> None:
    """What was created from a name is found by it, so code that looks before it creates does so once."""
    crud, define, _ = named
    created = await crud.create(obj_in=define(IN_CODE), context=admin_context)

    assert await crud.get_by_name(name=IN_CODE, context=admin_context) is created
    assert await crud.get_by_name(name=TAKEN, context=admin_context) is created


@both
async def test_get_by_name_without_a_name_finds_nothing(admin_context: UserCtx, named: Named) -> None:
    """Code that passes on an optional value gets None, as for a name that nobody has."""
    crud, _, _ = named

    assert await crud.get_by_name(name=None, context=admin_context) is None


async def test_create_if_not_exist_refuses_a_name_that_its_filters_do_not_find(admin_context: UserCtx) -> None:
    """A role of the name that the filters leave out is not returned for the one that was asked for."""
    await create_role(admin_context)

    with pytest.raises(DuplicatedEntityError):
        await crud_roles.create_if_not_exist(
            obj_in=RoleDefinition(name=TAKEN, is_active=False),
            context=admin_context,
            filters={"name": TAKEN, "is_active": "false"},
        )


@pytest.mark.parametrize(
    ("create", "model", "path", "body"),
    [
        (create_role, Role, ROLES_PATH, {"name": TAKEN, "is_active": True}),
        (create_permission, Permission, PERMISSIONS_PATH, {"name": TAKEN}),
    ],
    ids=["role", "permission"],
)
async def test_the_route_answers_conflict(  # noqa: PLR0913, PLR0917 - fixtures and parameters
    writers: Writers,
    concurrent_client: KwikClient,
    admin_user: User,
    create: Write[Role | Permission],
    model: type[Base],
    path: str,
    body: dict[str, object],
) -> None:
    """A creation at the same time as another of the name answers 409, as one after it does."""
    request = IdentityAwareTestClient(concurrent_client).post_as(admin_user, path, json=body)

    response = await writers.meet(create, request)

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json() == {"detail": "Entity already exists"}
    assert await writers.count(model) == ONE_ROW


@both
async def test_the_route_answers_conflict_to_a_new_name(
    writers: Writers, concurrent_client: KwikClient, admin_user: User, named: Named
) -> None:
    """An update to a name that another transaction writes at the same time gets the same answer."""
    crud, define, model = named
    other = await writers.commit(lambda context: crud.create(obj_in=define(OTHER), context=context))
    path = f"{ROLES_PATH if model is Role else PERMISSIONS_PATH}{other.id}"

    response = await writers.meet(
        lambda context: crud.create(obj_in=define(TAKEN), context=context),
        IdentityAwareTestClient(concurrent_client).put_as(admin_user, path, json={"name": TAKEN}),
    )

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json() == {"detail": "Entity already exists"}
    assert await writers.count(model) == ONE_ROW


async def test_a_user_is_assigned_once(
    writers: Writers, concurrent_client: KwikClient, admin_user: User, regular_user: User
) -> None:
    """Of two assignments at the same time both succeed and one row is written, which can be removed."""
    role = await writers.commit(create_role)
    path = f"{ROLES_PATH}{role.id}/users"
    before = await writers.count(UserRole)
    users = IdentityAwareTestClient(concurrent_client)

    response = await writers.meet(
        lambda context: crud_roles.assign_user(role=role, user=regular_user, context=context),
        users.post_as(admin_user, path, json={"user_id": regular_user.id}),
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()["user_count"] == ONE_USER
    assert await writers.count(UserRole) == before + ONE_ROW

    removed = await users.delete_as(admin_user, f"{path}/{regular_user.id}")
    assert removed.status_code == HTTPStatus.OK
    assert await writers.count(UserRole) == before


async def test_a_permission_is_assigned_once(writers: Writers, concurrent_client: KwikClient, admin_user: User) -> None:
    """Of two assignments at the same time both succeed and one row is written, which can be removed."""
    role = await writers.commit(create_role)
    permission = await writers.commit(create_permission)
    path = f"{ROLES_PATH}{role.id}/permissions"
    before = await writers.count(RolePermission)
    users = IdentityAwareTestClient(concurrent_client)

    response = await writers.meet(
        lambda context: crud_roles.assign_permission(role=role, permission=permission, context=context),
        users.post_as(admin_user, path, json={"permission_id": permission.id}),
    )

    assert response.status_code == HTTPStatus.OK
    assert await writers.count(RolePermission) == before + ONE_ROW

    removed = await users.delete_as(admin_user, f"{path}/{permission.id}")
    assert removed.status_code == HTTPStatus.OK
    assert await writers.count(RolePermission) == before


async def test_an_assignment_at_the_same_time_reaches_the_loaded_collections(
    writers: Writers, regular_user: User
) -> None:
    """The user and the role of the second transaction have each other in what they had loaded."""
    role = await writers.commit(create_role)

    async def assign_loaded(context: UserCtx) -> tuple[list[int], list[int]]:
        held_role = await crud_roles.get_if_exist(entity_id=role.id, context=context)
        held_user = await crud_users.get_if_exist(entity_id=regular_user.id, context=context)
        await context.session.refresh(held_role, ["users"])
        await context.session.refresh(held_user, ["roles"])
        await crud_roles.assign_user(role=held_role, user=held_user, context=context)
        return [user.id for user in held_role.users], [each.id for each in held_user.roles]

    users, roles = await writers.meet(
        lambda context: crud_roles.assign_user(role=role, user=regular_user, context=context),
        writers.commit(assign_loaded),
    )

    assert users == [regular_user.id]
    assert roles == [role.id]


@pytest.mark.filterwarnings("error::sqlalchemy.exc.SAWarning")
async def test_a_user_is_removed_at_the_same_time(
    writers: Writers, concurrent_client: KwikClient, admin_user: User, regular_user: User
) -> None:
    """Of two removals at the same time both succeed, and the second does not warn that the row is gone."""
    role = await writers.commit(create_role)
    await writers.commit(lambda context: crud_roles.assign_user(role=role, user=regular_user, context=context))

    response = await writers.meet(
        lambda context: crud_roles.remove_user(role=role, user=regular_user, context=context),
        IdentityAwareTestClient(concurrent_client).delete_as(
            admin_user, f"{ROLES_PATH}{role.id}/users/{regular_user.id}"
        ),
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()["user_count"] == NO_USER


@pytest.mark.filterwarnings("error::sqlalchemy.exc.SAWarning")
async def test_a_permission_is_removed_at_the_same_time(
    writers: Writers, concurrent_client: KwikClient, admin_user: User
) -> None:
    """The same for the permission of a role."""
    role = await writers.commit(create_role)
    permission = await writers.commit(create_permission)
    before = await writers.count(RolePermission)
    await writers.commit(
        lambda context: crud_roles.assign_permission(role=role, permission=permission, context=context)
    )

    response = await writers.meet(
        lambda context: crud_roles.remove_permission(role=role, permission=permission, context=context),
        IdentityAwareTestClient(concurrent_client).delete_as(
            admin_user, f"{ROLES_PATH}{role.id}/permissions/{permission.id}"
        ),
    )

    assert response.status_code == HTTPStatus.OK
    assert await writers.count(RolePermission) == before


@pytest.mark.parametrize(
    ("create", "model", "constraint"),
    [(create_role, Role, "ix_roles_name"), (create_permission, Permission, "ix_permissions_name")],
    ids=["role", "permission"],
)
async def test_the_error_names_the_model_and_the_constraint(
    admin_context: UserCtx, create: Write[Role | Permission], model: type[Base], constraint: str
) -> None:
    """The note is for the developer, who sees it with the traceback; it does not repeat a value of the row."""
    await create(admin_context)

    with pytest.raises(DuplicatedEntityError) as refused:
        await create(admin_context)

    [note] = refused.value.__notes__
    assert model.__name__ in note
    assert constraint in note
    assert TAKEN not in note


async def test_an_object_that_was_expired_before_is_left_alone(admin_context: UserCtx) -> None:
    """Its row may be gone, which would hide the refusal; what the block changed is read again."""
    session = admin_context.session
    await create_role(admin_context)
    other = await crud_roles.create(obj_in=RoleDefinition(name=OTHER, is_active=True), context=admin_context)
    gone = await create_permission(admin_context)
    without_sync = {"synchronize_session": False}
    await session.execute(delete(Permission).where(Permission.id == gone.id), execution_options=without_sync)
    session.expire(gone)

    with pytest.raises(DuplicatedEntityError):
        await crud_roles.update(entity_id=other.id, obj_in=RoleUpdate(name=TAKEN), context=admin_context)

    assert inspect(gone).expired
    assert other.name == OTHER


async def test_an_object_whose_row_is_gone_meanwhile_stays_expired(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another transaction deletes the row right before it is read again: the refusal is that of the duplicate."""
    await writers.commit(create_role)
    other = await writers.commit(
        lambda context: crud_roles.create(obj_in=RoleDefinition(name=OTHER, is_active=True), context=context)
    )
    refresh = KwikAsyncSession.refresh

    async def refresh_too_late(session: KwikAsyncSession, held: Role, *args: object) -> None:
        async with writers.sessions.begin() as deleting:
            await deleting.execute(delete(Role).where(Role.id == other.id))
        await refresh(session, held, *args)

    async def rename(context: UserCtx) -> None:
        held = await crud_roles.get_if_exist(entity_id=other.id, context=context)
        monkeypatch.setattr(KwikAsyncSession, "refresh", refresh_too_late)
        with pytest.raises(DuplicatedEntityError):
            await crud_roles.update(entity_id=other.id, obj_in=RoleUpdate(name=TAKEN), context=context)
        assert inspect(held).expired
        assert await crud_roles.get_by_name(name=TAKEN, context=context) is not None

    await writers.commit(rename)


async def test_other_violations_are_not_duplicates(admin_context: UserCtx) -> None:
    """A violation of a foreign key, of a primary key or of another model's constraint stays an `IntegrityError`."""
    session = admin_context.session
    role = await create_role(admin_context)
    unknown_id = 0

    with pytest.raises(IntegrityError):
        async with refuse_duplicate(session, UserRole):
            session.add(UserRole(user_id=unknown_id, role_id=role.id, creator_user_id=admin_context.user.id))
    with pytest.raises(IntegrityError):
        async with refuse_duplicate(session, Permission):
            session.add(Role(name=TAKEN, is_active=True, creator_user_id=admin_context.user.id))

    assert (await crud_roles.get_by_name(name=TAKEN, context=admin_context)).id == role.id


async def test_what_was_pending_before_the_block_is_not_its_duplicate(admin_context: UserCtx) -> None:
    """What the session had to write before the block is written before it, and fails as it would without it."""
    session = admin_context.session
    await create_role(admin_context)
    session.add(Role(name=TAKEN, is_active=True, creator_user_id=admin_context.user.id))

    with pytest.raises(IntegrityError):
        async with refuse_duplicate(session, Role):
            pytest.fail("the block must not run")
