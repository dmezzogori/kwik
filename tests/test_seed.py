"""
`kwik.seed.seed_admin_user` gives an empty database the built-in permissions and the first administrator.

It is what `Kwik(seed_db=...)` takes, so it runs at every start of every worker, also of several at the same time. The
tests use `concurrent_client`, whose database is dropped after each of them.
"""

import asyncio
import subprocess
import sys
import traceback
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update

from kwik import Kwik, api_router
from kwik.core.enum import Permissions
from kwik.crud import Context, crud_permissions, crud_roles, crud_users
from kwik.models import RolePermission, UserRole
from kwik.schemas import PermissionDefinition, RoleDefinition, RoleUpdate, UserPasswordChange, UserRegistration
from kwik.seed import ADMIN_ROLE, register_first_administrator, seed_admin_user, seed_permissions
from kwik.settings import BaseKwikSettings
from kwik.testing import KwikClient, fixtures, seed
from kwik.testing.query_counting import captured_statements
from tests.app_models import Permission, Role, User
from tests.support import running, until_one_waits

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

BUILT_IN = {permission.value for permission in Permissions}
RIGHT_TO_ADMINISTER = (Permissions.role_update.value, Permissions.permission_update.value)
ONE = 1
WORKERS = 4
OTHER_EMAIL = "other@example.com"
OWN_PASSWORD = "a password of their own"
LONG_PASSWORD = "0123456789" * 8
# Fewer characters than pydantic quotes of a long value
QUOTED = 10
OWN_ROLE = "a role of their own"
CREATED = "Created the first administrator"
NOT_CREATED = "No administrator created"
NOBODY = "nobody can administer access control"
WAS_INACTIVE = "was inactive"
DEFAULT_PASSWORD = "the default password of kwik"
SIGN_IN_PATH = "/api/v1/login/access-token"
USERS_PATH = "/api/v1/users/"


@pytest.fixture
async def sessions(concurrent_client: KwikClient) -> async_sessionmaker[AsyncSession]:
    """Return the session factory of a database with kwik's tables and no row."""
    factory = concurrent_client.app.state.SessionLocal
    async with factory.begin() as session:
        await session.execute(text("TRUNCATE users, roles, permissions, users_roles, roles_permissions CASCADE"))
    return factory


async def counted(sessions: async_sessionmaker[AsyncSession]) -> list[int]:
    """Return how many users, roles, permissions, assignments of users and assignments of permissions there are."""
    async with sessions() as session:
        return [
            await session.scalar(select(func.count()).select_from(model))
            for model in (User, Role, Permission, UserRole, RolePermission)
        ]


SEEDED = [ONE, ONE, len(BUILT_IN), ONE, len(BUILT_IN)]


async def test_an_empty_database_gets_an_administrator(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """The user has the email and the password of the settings, and every built-in permission."""
    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)

        assert admin.email == settings.FIRST_SUPERUSER
        assert {permission.name for permission in admin.permissions} == BUILT_IN
        context = Context(session=session, user=None)
        await crud_users.authenticate(email=admin.email, password=settings.FIRST_SUPERUSER_PASSWORD, context=context)

    assert await counted(sessions) == SEEDED


async def test_several_workers_seed_at_the_same_time(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """Those that come while one seeds wait for it, find what it made, and return the same administrator."""

    async def seed_and_commit() -> int:
        async with sessions.begin() as session:
            return (await seed_admin_user(session, settings)).id

    async with sessions.begin() as session:
        first = await seed_admin_user(session, settings)
        others = [asyncio.create_task(seed_and_commit()) for _ in range(WORKERS)]
        await until_one_waits(sessions)

    assert await asyncio.gather(*others) == [first.id] * WORKERS
    assert await counted(sessions) == SEEDED


async def test_an_application_takes_it_as_it_is(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """An application that starts twice with it lets the administrator in."""
    url = sessions.kw["bind"].url.render_as_string(hide_password=False)
    own = settings.model_copy(update={"SQLALCHEMY_DATABASE_URI": url})
    app = Kwik(settings=own, api_router=api_router, seed_db=seed_admin_user).app
    for _ in range(2):
        async with running(app), KwikClient(app) as client:
            credentials = {"username": own.FIRST_SUPERUSER, "password": own.FIRST_SUPERUSER_PASSWORD}
            token = (await client.post(SIGN_IN_PATH, data=credentials)).json()["access_token"]
            response = await client.get(USERS_PATH, headers={"Authorization": f"Bearer {token}"})
            assert response.status_code == HTTPStatus.OK

    assert await counted(sessions) == SEEDED


async def test_another_run_changes_nothing_that_people_changed(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """The password, the email and the permissions of the administrator stay, and no second one is created."""
    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)
        context = Context(session=session, user=admin)
        change = UserPasswordChange(old_password=settings.FIRST_SUPERUSER_PASSWORD, new_password=OWN_PASSWORD)
        await crud_users.change_password(user_id=admin.id, obj_in=change, context=context)
        admin.email = OTHER_EMAIL
        [taken, *_] = admin.permissions
        await crud_roles.remove_permission(role=admin.roles[0], permission=taken, context=context)

    async with sessions.begin() as session:
        again = await seed_admin_user(session, settings)

        assert (again.id, again.email) == (admin.id, OTHER_EMAIL)
        assert {permission.name for permission in again.permissions} == BUILT_IN - {taken.name}
        context = Context(session=session, user=None)
        await crud_users.authenticate(email=OTHER_EMAIL, password=OWN_PASSWORD, context=context)
    assert await counted(sessions) == [ONE, ONE, len(BUILT_IN), ONE, len(BUILT_IN) - ONE]


async def test_a_permission_that_is_missing_is_created_for_nobody(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """A built-in permission that the database lacks, as one that a new version of kwik adds, comes without a role."""
    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)
        missing = admin.permissions[0]
        await crud_permissions.delete(entity_id=missing.id, context=Context(session=session, user=admin))

    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)
        created = await crud_permissions.get_by_name(name=missing.name, context=Context(session=session, user=admin))

        assert created is not None
        assert missing.name not in {permission.name for permission in admin.permissions}


async def test_a_role_admin_that_nobody_has_is_filled(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """The first administrator gets the role that exists, with the permissions that it lacks."""
    async with sessions.begin() as session:
        registration = UserRegistration(name="a", surname="b", email=OTHER_EMAIL, password=OWN_PASSWORD)
        user = await crud_users.create(obj_in=registration, context=Context(session=session, user=None))
        role = await crud_roles.create(
            obj_in=RoleDefinition(name=ADMIN_ROLE, is_active=True), context=Context(session=session, user=user)
        )

    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)

        assert admin.email == settings.FIRST_SUPERUSER
        assert [held.id for held in admin.roles] == [role.id]
        assert {permission.name for permission in admin.permissions} == BUILT_IN


async def add_user(session: AsyncSession, *, email: str, roles: dict[str, tuple[str, ...]], is_active: bool) -> User:
    """Create a user with `roles`, each with the built-in permissions that it names; `is_active` is for the roles."""
    registration = UserRegistration(name="a", surname="b", email=email, password=OWN_PASSWORD)
    user = await crud_users.create(obj_in=registration, context=Context(session=session, user=None))
    context = Context(session=session, user=user)
    for name, permissions in roles.items():
        role = await crud_roles.create(obj_in=RoleDefinition(name=name, is_active=is_active), context=context)
        for permission_name in permissions:
            permission = await crud_permissions.create_if_not_exist(
                obj_in=PermissionDefinition(name=permission_name), context=context, filters={"name": permission_name}
            )
            await crud_roles.assign_permission(role=role, permission=permission, context=context)
        await crud_roles.assign_user(role=role, user=user, context=context)
    return user


@pytest.mark.parametrize("password", [None, OWN_PASSWORD], ids=["default-password", "own-password"])
async def test_an_administrator_with_another_email_and_a_renamed_role_is_found(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings, password: str | None
) -> None:
    """In production no second one is created, and the password of the settings is not asked for."""
    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)
        context = Context(session=session, user=admin)
        await crud_roles.update(entity_id=admin.roles[0].id, obj_in=RoleUpdate(name=OWN_ROLE), context=context)
        admin.email = OTHER_EMAIL

    changes = {"APP_ENV": "production"} | ({"FIRST_SUPERUSER_PASSWORD": password} if password else {})
    async with sessions.begin() as session:
        again = await seed_admin_user(session, settings.model_copy(update=changes))

        assert (again.id, again.email) == (admin.id, OTHER_EMAIL)
    assert await counted(sessions) == SEEDED


@pytest.mark.parametrize("is_active", [True, False], ids=["active", "inactive"])
async def test_the_right_to_administer_may_come_from_several_roles(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings, *, is_active: bool
) -> None:
    """Who holds both permissions is the administrator, whatever the roles are called and whether they are active."""
    async with sessions.begin() as session:
        await add_user(session, email="a@example.com", roles={"one": RIGHT_TO_ADMINISTER[:1]}, is_active=True)
        roles = {"two": RIGHT_TO_ADMINISTER[:1], "three": RIGHT_TO_ADMINISTER[1:]}
        holder = await add_user(session, email=OTHER_EMAIL, roles=roles, is_active=is_active)
        before = await session.scalar(select(func.count()).select_from(User))

        assert (await seed_admin_user(session, settings)).id == holder.id
        assert await session.scalar(select(func.count()).select_from(User)) == before


async def test_one_of_the_two_permissions_makes_no_administrator(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """Somebody who may edit roles, and not what they grant, does not keep the first administrator from being made."""
    async with sessions.begin() as session:
        await add_user(session, email=OTHER_EMAIL, roles={OWN_ROLE: RIGHT_TO_ADMINISTER[:1]}, is_active=True)

        assert (await seed_admin_user(session, settings)).email == settings.FIRST_SUPERUSER


async def test_the_log_says_who_is_the_administrator(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """Each run logs one line: that it created the administrator, or whom it found and by what."""

    async def logged() -> str:
        loguru_messages.clear()
        async with sessions.begin() as session:
            await seed_admin_user(session, settings)
        [line] = loguru_messages
        return line

    line = await logged()
    assert CREATED in line
    assert WAS_INACTIVE not in line

    line = await logged()
    assert NOT_CREATED in line
    assert "FIRST_SUPERUSER" in line

    async with sessions.begin() as session:
        admin = (await session.scalars(select(User))).one()
        admin.email = OTHER_EMAIL
    line = await logged()
    assert NOT_CREATED in line
    assert "holds role_update and permission_update" in line
    assert NOBODY not in line

    async with sessions.begin() as session:
        await session.execute(delete(RolePermission))
    line = await logged()
    assert "has the role `admin`" in line
    assert NOBODY in line


@pytest.mark.parametrize(
    ("roles", "is_active", "warns"),
    [
        ({}, True, True),
        ({OWN_ROLE: RIGHT_TO_ADMINISTER[:1]}, True, True),
        # A role that is not active grants nothing
        ({OWN_ROLE: RIGHT_TO_ADMINISTER}, False, True),
        ({OWN_ROLE: RIGHT_TO_ADMINISTER}, True, False),
    ],
    ids=["nobody", "one-permission", "inactive", "somebody"],
)
async def test_a_user_with_the_email_and_no_right_is_reported(  # noqa: PLR0913 - fixtures and parameters
    sessions: async_sessionmaker[AsyncSession],
    settings: BaseKwikSettings,
    loguru_messages: list[str],
    *,
    roles: dict[str, tuple[str, ...]],
    is_active: bool,
    warns: bool,
) -> None:
    """The user stays as it is; the warning comes when no other user can administer access control either."""
    async with sessions.begin() as session:
        user = await add_user(session, email=settings.FIRST_SUPERUSER, roles={}, is_active=True)
        await add_user(session, email=OTHER_EMAIL, roles=roles, is_active=is_active)
    users, roles_before, _, held, granted = await counted(sessions)
    loguru_messages.clear()

    async with sessions.begin() as session:
        found = await seed_admin_user(session, settings)

        assert (found.id, found.roles) == (user.id, [])
    [line] = loguru_messages
    assert (NOBODY in line) is warns
    assert await counted(sessions) == [users, roles_before, len(BUILT_IN), held, granted]


async def test_an_administrator_without_a_password_stays_without(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """The password of the settings is for a user that is created, and the line in the log is the usual one."""
    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)
    lines = []
    for hashed_password in (admin.hashed_password, None):
        async with sessions.begin() as session:
            await session.execute(update(User).values(hashed_password=hashed_password))
        loguru_messages.clear()
        async with sessions.begin() as session:
            found = await seed_admin_user(session, settings)
            assert (found.id, found.hashed_password) == (admin.id, hashed_password)
        [line] = loguru_messages
        lines.append(line[line.index(NOT_CREATED) :])
    assert lines[0] == lines[1]


async def test_an_inactive_role_admin_that_nobody_has_is_activated(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """The first administrator holds the permissions of the role, and the log says that it was changed."""
    async with sessions.begin() as session:
        user = await add_user(session, email=OTHER_EMAIL, roles={}, is_active=True)
        role = await crud_roles.create(
            obj_in=RoleDefinition(name=ADMIN_ROLE, is_active=False), context=Context(session=session, user=user)
        )
    loguru_messages.clear()

    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)

        assert [(held.id, held.is_active) for held in admin.roles] == [(role.id, True)]
        assert {permission.name for permission in admin.permissions} == BUILT_IN
    [line] = loguru_messages
    assert CREATED in line
    assert WAS_INACTIVE in line


@pytest.mark.parametrize(("password", "warns"), [(None, True), (OWN_PASSWORD, False)], ids=["default", "own"])
async def test_the_default_password_is_a_warning(
    sessions: async_sessionmaker[AsyncSession],
    settings: BaseKwikSettings,
    loguru_messages: list[str],
    *,
    password: str | None,
    warns: bool,
) -> None:
    """Whoever creates the administrator with it reads how to change that; the password itself is in no line."""
    own = settings.model_copy(update={"FIRST_SUPERUSER_PASSWORD": password} if password else {})
    loguru_messages.clear()

    async with sessions.begin() as session:
        await seed_admin_user(session, own)

    [line] = loguru_messages
    assert CREATED in line
    assert ("WARNING" in line, DEFAULT_PASSWORD in line) == (warns, warns)
    assert OWN_PASSWORD not in line


async def test_production_refuses_the_default_password(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """Only where the password would be used: an administrator who exists does not need the setting any more."""
    production = settings.model_copy(update={"APP_ENV": "production"})
    with pytest.raises(ValueError, match="FIRST_SUPERUSER_PASSWORD"):
        async with sessions.begin() as session:
            await seed_admin_user(session, production)
    assert await counted(sessions) == [0] * len(SEEDED)

    configured = production.model_copy(update={"FIRST_SUPERUSER_PASSWORD": OWN_PASSWORD})
    async with sessions.begin() as session:
        admin = await seed_admin_user(session, configured)
    async with sessions.begin() as session:
        assert (await seed_admin_user(session, production)).id == admin.id


@pytest.fixture
def secret_settings(settings: BaseKwikSettings) -> BaseKwikSettings:
    """Return the settings of an application that declares the password as a secret."""

    class SecretSettings(BaseKwikSettings):
        FIRST_SUPERUSER_PASSWORD: SecretStr

    return SecretSettings(**settings.model_dump())


async def test_the_password_may_be_a_secret(
    sessions: async_sessionmaker[AsyncSession], secret_settings: BaseKwikSettings
) -> None:
    """A settings class can declare it as a `SecretStr`; the default password is refused in production there too."""
    production = secret_settings.model_copy(update={"APP_ENV": "production"})
    with pytest.raises(ValueError, match="default password"):
        async with sessions.begin() as session:
            await seed_admin_user(session, production)

    configured = production.model_copy(update={"FIRST_SUPERUSER_PASSWORD": SecretStr(OWN_PASSWORD)})
    async with sessions.begin() as session:
        admin = await seed_admin_user(session, configured)
        context = Context(session=session, user=None)
        await crud_users.authenticate(email=admin.email, password=OWN_PASSWORD, context=context)


async def test_the_error_for_a_password_that_is_too_long_does_not_quote_it(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """The error of pydantic, which has the first and the last characters, would reach the log of the start."""
    too_long = settings.model_copy(update={"FIRST_SUPERUSER_PASSWORD": LONG_PASSWORD})

    with pytest.raises(ValueError, match=r"FIRST_SUPERUSER_PASSWORD.*must not exceed 72 bytes") as raised:
        async with sessions.begin() as session:
            await seed_admin_user(session, too_long)

    text_of_error = "".join(traceback.format_exception(raised.value))
    assert LONG_PASSWORD[:QUOTED] not in text_of_error
    assert LONG_PASSWORD[-QUOTED:] not in text_of_error


async def test_an_application_seeds_permissions_of_its_own(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """The names are written as the schemas write them, each once, and a second run writes nothing."""
    names = (" Posts:Read ", "posts:read", "posts:write", Permissions.role_update)
    async with sessions.begin() as session:
        admin = await seed_admin_user(session, settings)
        context = Context(session=session, user=admin)
        await seed_permissions(names, context=context)

        with captured_statements(session.get_bind()) as statements:
            await seed_permissions(names, context=context)
            await seed_permissions((), context=context)

        added = (await session.scalars(select(Permission).where(Permission.name.not_in(BUILT_IN)))).all()
        assert {(permission.name, permission.creator_user_id) for permission in added} == {
            ("posts:read", admin.id),
            ("posts:write", admin.id),
        }
    assert [statement for statement in statements if not statement.startswith("SELECT")] == []


async def test_a_first_administrator_without_a_role(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """For an application with roles of its own: the user is created once, also by several workers at once."""

    async def register() -> int | None:
        async with sessions.begin() as session:
            user = await register_first_administrator(session, settings)
            return None if user is None else user.id

    ids = [user_id for user_id in await asyncio.gather(*(register() for _ in range(WORKERS))) if user_id is not None]

    assert len(ids) == ONE
    assert await counted(sessions) == [ONE, 0, 0, 0, 0]
    async with sessions() as session:
        user = await crud_users.get_by_email(
            email=settings.FIRST_SUPERUSER, context=Context(session=session, user=None)
        )
        assert user is not None
        assert user.id == ids[0]


async def test_no_first_administrator_comes_to_a_database_with_users(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """The address of the settings is free, or somebody else's, once the administrator has another one."""
    async with sessions.begin() as session:
        admin = await register_first_administrator(session, settings)
        assert admin is not None
        admin.email = OTHER_EMAIL

    async with sessions.begin() as session:
        assert await register_first_administrator(session, settings) is None
        # Whoever has the address now is a user like any other.
        await add_user(session, email=settings.FIRST_SUPERUSER, roles={}, is_active=True)
        assert await register_first_administrator(session, settings) is None
        # The settings are not needed any more either.
        production = settings.model_copy(update={"APP_ENV": "production"})
        assert await register_first_administrator(session, production) is None


async def test_a_first_administrator_in_production_needs_a_password_of_their_own(
    sessions: async_sessionmaker[AsyncSession], settings: BaseKwikSettings
) -> None:
    """The refusal is that of `seed_admin_user`."""
    production = settings.model_copy(
        update={
            "APP_ENV": "production",
            "FIRST_SUPERUSER_PASSWORD": BaseKwikSettings.model_fields["FIRST_SUPERUSER_PASSWORD"].default,
        }
    )
    async with sessions() as session:
        with pytest.raises(ValueError, match="in production with the default password"):
            await register_first_administrator(session, production)
    assert await counted(sessions) == [0] * len(SEEDED)


async def seed_the_regular_user(
    session: AsyncSession, _settings: BaseKwikSettings, columns: Mapping[str, object]
) -> object:
    """Await `seed_regular_user`, which takes no settings, as the other two seeds are awaited."""
    return await seed.seed_regular_user(session=session, email=OTHER_EMAIL, columns=columns)


@pytest.mark.parametrize("seeder", [seed_admin_user, register_first_administrator, seed_the_regular_user])
@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("nmae", f"{User.__name__} has no column for: nmae"),
        ("email", f"kwik sets these columns of {User.__name__} itself: email"),
    ],
)
async def test_a_wrong_name_of_a_column_is_seen_at_each_start(
    session: AsyncSession,
    settings: BaseKwikSettings,
    seeder: Callable[..., Awaitable[object]],
    name: str,
    said: str,
) -> None:
    """Also when the account is there, and before anything is sent: not first with the next empty database."""
    await seed.seed_regular_user(session=session, email=OTHER_EMAIL)

    with captured_statements(session.get_bind()) as statements, pytest.raises(TypeError) as caught:
        await seeder(session, settings, columns={name: OWN_PASSWORD})

    assert str(caught.value) == said
    assert statements == []


def test_the_old_import_paths_give_the_same_function() -> None:
    """The testing package has the seed under the names of 1.18, and `kwik.seed` needs nothing of that package."""
    assert fixtures.seed_admin_user is seed_admin_user
    assert fixtures.core_fixtures.seed_admin_user is seed_admin_user
    assert seed.seed_admin_user is seed_admin_user
    assert fixtures.seed_regular_user is seed.seed_regular_user
    code = "import sys, kwik.seed; print([name for name in sys.modules if name.startswith('kwik.testing')])"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert done.stdout.strip() == "[]"
