"""
The rows that kwik's own routes need: the built-in permissions and the first administrator.

Every route for users, roles and permissions asks for a permission, so an empty database lets nobody in.
`seed_admin_user` makes what is missing, and is what `Kwik` takes as it is::

    kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=seed_admin_user)

A seed of the application's own can await it too, and so can a script, with a session of `AsyncRunner.transaction`.
"""

from typing import TYPE_CHECKING

from pydantic import ValidationError
from sqlalchemy import and_, func, literal, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import selectinload, undefer

from kwik._access import ACCESS_ADMINISTRATION
from kwik.core.enum import Permissions
from kwik.crud import Context, crud_roles, crud_users
from kwik.crud._values import refuse_columns_for, with_columns
from kwik.logging import logger
from kwik.models import RolePermission
from kwik.models._registry import declared
from kwik.schemas import PermissionDefinition, RoleDefinition, RoleUpdate, UserRegistration
from kwik.settings import BaseKwikSettings, _plain

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.crud import UserCtx
    from kwik.models import RoleColumns, UserColumns

__all__ = ["ADMIN_ROLE", "register_first_administrator", "seed_admin_user", "seed_permissions"]

ADMIN_ROLE = "admin"

# The key of the advisory lock that one seed at a time holds, in PostgreSQL per database.
_SEED_LOCK = int.from_bytes(b"kwikseed")
_CHANGE_IT = (
    " It has the default password of kwik, which anybody can look up: change it if others can reach the application. "
    "APP_ENV=production refuses to create an administrator with that password, but leaves this one as it is."
)
_DEFAULT_PASSWORD = BaseKwikSettings.model_fields["FIRST_SUPERUSER_PASSWORD"].default


async def load_user(session: AsyncSession, user_id: int) -> UserColumns:
    """Load the user with its roles, their permissions and user counts, replacing whatever the session holds for it."""
    statement = (
        select(declared.User)
        .where(declared.User.id == user_id)
        .options(
            selectinload(declared.User.roles).options(
                selectinload(declared.Role.permissions), undefer(declared.Role.user_count)
            )
        )
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(statement)).one()


async def add_admin_role(context: UserCtx) -> RoleColumns:
    """
    Return the `admin` role holding every built-in permission that the database has, as the context's user.

    The role is created when there is none, and gets the permissions that it lacks. One statement links them, filling
    the columns that ``crud_roles.assign_permission`` sets (``creator_user_id``; the timestamps come from their server
    default). The role is returned without them loaded.
    """
    role = await crud_roles.create_if_not_exist(
        obj_in=RoleDefinition(name=ADMIN_ROLE, is_active=True), context=context, filters={"name": ADMIN_ROLE}
    )
    built_in = select(literal(role.id), declared.Permission.id, literal(context.user.id)).where(
        declared.Permission.name.in_([permission.value for permission in Permissions])
    )
    await context.session.execute(
        insert(RolePermission)
        .from_select(["role_id", "permission_id", "creator_user_id"], built_in)
        .on_conflict_do_nothing(index_elements=["role_id", "permission_id"])
    )
    return role


def _may_administer(role_condition: ColumnElement[bool]) -> ColumnElement[bool]:
    """Return the condition that a user holds the right to administer, through roles that fulfil `role_condition`."""
    return and_(
        *(
            declared.User.roles.any(
                and_(declared.Role.permissions.any(declared.Permission.name == permission.value), role_condition)
            )
            for permission in ACCESS_ADMINISTRATION
        )
    )


async def _find_admin(session: AsyncSession, settings: BaseKwikSettings) -> tuple[UserColumns, str] | None:
    """
    Return the user who counts as the administrator, and by what; None when there is nobody.

    That is the user with the email of the first administrator, else the first one who holds the right to administer
    access control, also through inactive roles, else the first one who has the role `admin`.
    """
    user = await crud_users.get_by_email(email=settings.FIRST_SUPERUSER, context=Context(session=session, user=None))
    if user is not None:
        return user, "has the email FIRST_SUPERUSER"
    for condition, reason in (
        (_may_administer(true()), f"holds {' and '.join(ACCESS_ADMINISTRATION)}"),
        (declared.User.roles.any(declared.Role.name == ADMIN_ROLE), f"has the role `{ADMIN_ROLE}`"),
    ):
        user = await session.scalar(select(declared.User).where(condition).order_by(declared.User.id).limit(1))
        if user is not None:
            return user, reason
    return None


async def _log_found_admin(session: AsyncSession, admin: UserColumns, reason: str) -> None:
    """Log that `admin` was found in place of a new administrator: as a warning when nobody can administer."""
    can_administer = (
        select(declared.User.id).where(declared.User.is_active, _may_administer(declared.Role.is_active)).limit(1)
    )
    if await session.scalar(can_administer) is not None:
        logger.info("No administrator created: user {} {}.", admin.id, reason)
        return
    logger.warning(
        "No administrator created: user {} {}. But no active user holds {} through active roles, so nobody can "
        "administer access control. Give a user a role with both permissions.",
        admin.id,
        reason,
        " and ".join(ACCESS_ADMINISTRATION),
    )


def _has_default_password(settings: BaseKwikSettings) -> bool:
    """Return whether the settings leave the password of the first administrator to kwik's default."""
    return _plain(settings.FIRST_SUPERUSER_PASSWORD) == _DEFAULT_PASSWORD


async def _register_first_administrator(
    session: AsyncSession, settings: BaseKwikSettings, columns: Mapping[str, object] | None
) -> UserColumns:
    """
    Create the user of the first administrator, without a role, with the values of `columns`.

    Raises:
        ValueError: If the application is in production and its settings have kwik's default password, or if the email
            or the password of the settings cannot be used. It does not quote the password.

    """
    if settings.APP_ENV == "production" and _has_default_password(settings):
        msg = (
            "the first administrator cannot be created in production with the default password: "
            "set FIRST_SUPERUSER_PASSWORD, for example with the environment variable KWIK_FIRST_SUPERUSER_PASSWORD"
        )
        raise ValueError(msg)
    # The password comes from configuration, so it bypasses the minimum-length policy, as any seed should.
    try:
        registration = UserRegistration.model_validate(
            {
                "name": "admin",
                "surname": "admin",
                "email": settings.FIRST_SUPERUSER,
                "password": _plain(settings.FIRST_SUPERUSER_PASSWORD),
                "is_active": True,
            },
            context={"password_policy": False},
        )
    except ValidationError as error:
        # The error of pydantic quotes the beginning and the end of the password.
        reasons = "; ".join(f"{detail['loc'][0]}: {detail['msg']}" for detail in error.errors(include_input=False))
        msg = (
            "the first administrator cannot be created with FIRST_SUPERUSER and FIRST_SUPERUSER_PASSWORD of the "
            f"settings: {reasons}"
        )
        raise ValueError(msg) from None
    return await crud_users.create(
        obj_in=with_columns(registration, declared.User, columns), context=Context(session=session, user=None)
    )


async def seed_permissions(names: Iterable[str], *, context: UserCtx) -> None:
    """
    Create the permissions that the database lacks, in one statement, as the context's user.

    For the permissions of an application, at each start: with nothing to create it only reads. The names are written
    as the schemas write them, in lower case and without spaces around them. Several processes can do it at the same
    time. No role gets a permission by it, and nothing is committed.

    Raises:
        ValidationError: If a name is empty.

    """
    wanted = dict.fromkeys(PermissionDefinition(name=name).name for name in names)
    if not wanted:
        return
    existing = set(
        await context.session.scalars(select(declared.Permission.name).where(declared.Permission.name.in_(wanted)))
    )
    rows = [{"name": name, "creator_user_id": context.user.id} for name in wanted if name not in existing]
    if rows:
        await context.session.execute(
            insert(declared.Permission).values(rows).on_conflict_do_nothing(index_elements=["name"])
        )


async def register_first_administrator(
    session: AsyncSession, settings: BaseKwikSettings, *, columns: Mapping[str, object] | None = None
) -> UserColumns | None:
    """
    Create the first user of an empty database, and return them; None when the database has a user already.

    For an application whose administrators have roles of its own. The user gets the email ``FIRST_SUPERUSER`` and the
    password ``FIRST_SUPERUSER_PASSWORD`` of the settings, and no role and no permission: give them what they need, in
    the same transaction. Unlike `seed_admin_user`, it cannot know who administers the application. So it does nothing
    as soon as there is anybody, also when nobody has that email: the administrator may have changed theirs, and
    whoever has it now is a user like any other.

    It can run at every start and in several processes at the same time, which wait for each other in the database until
    the end of the transaction: one of them gets the user. Nothing is committed.

    `columns` has the values for columns that the application has added to its users, by the names of their attributes,
    as a column without a default needs one. They are written as they are, and only into a user that is created.

    Raises:
        TypeError: If `columns` names a column that kwik has or sets, or what is no column of the class
        ValueError: If the user has to be created in production and the settings have kwik's default password, or if the
            email or the password of the settings cannot be used.

    """
    # Before anything is sent, and also with users there: a wrong name is seen at the first start.
    if columns:
        refuse_columns_for(columns, declared.User, UserRegistration)
    await session.execute(select(func.pg_advisory_xact_lock(_SEED_LOCK)))
    if await session.scalar(select(declared.User.id).limit(1)) is not None:
        logger.info("No first administrator created: the database has users.")
        return None
    user = await _register_first_administrator(session, settings, columns)
    has_default_password = _has_default_password(settings)
    logger.log(
        "WARNING" if has_default_password else "INFO",
        "Created the first administrator, user {}, without a role.{}",
        user.id,
        _CHANGE_IT if has_default_password else "",
    )
    return user


async def seed_admin_user(
    session: AsyncSession, settings: BaseKwikSettings, *, columns: Mapping[str, object] | None = None
) -> UserColumns:
    """
    Create the built-in permissions and the first administrator, where they are missing, and return the administrator.

    The administrator is a user with the email ``FIRST_SUPERUSER`` and the password ``FIRST_SUPERUSER_PASSWORD`` of the
    settings. It gets the role `admin`, which holds every built-in permission and is activated if it was not active.
    Nothing is committed: whoever gives the session does that, as `Kwik` does for its ``seed_db``.

    It can run at every start and in several processes at the same time, which wait for each other in the database. No
    user is created when there is one

    - with that email,
    - who holds ``role_update`` and ``permission_update``, the right to administer access control, through roles of any
      name, also inactive ones,
    - or who has the role `admin`.

    Then no role or password is changed either: only built-in permissions that are missing, as after an update of kwik,
    are created, and no role gets them. So an administrator who has another email, or fewer permissions, stays like
    that.

    One line in the log says who was created, or who was found and by what. It is a warning when the one who was created
    has kwik's default password, or when nobody can administer access control.

    `columns` has the values for columns that the application has added to its users, by the names of their attributes,
    as a column without a default needs one: ``seed_db=partial(seed_admin_user, columns={"company": "Example"})``. They
    are written as they are, and only into a user that is created. A column of roles or permissions needs a default in
    the database.

    Returns:
        The administrator, or the user who was found in place of one, with the roles and their permissions loaded.

    Raises:
        TypeError: If `columns` names a column that kwik has or sets, or what is no column of the class
        ValueError: If the user has to be created in production and the settings have kwik's default password, or if the
            email or the password of the settings cannot be used, such as a password of more than 72 bytes.

    """
    # Before anything is sent, and also with the administrator there: a wrong name is seen at the first start.
    if columns:
        refuse_columns_for(columns, declared.User, UserRegistration)
    # Until the end of the transaction. The one who waits here sees what the other has committed.
    await session.execute(select(func.pg_advisory_xact_lock(_SEED_LOCK)))
    found = await _find_admin(session, settings)
    if found is not None:
        admin, reason = found
        await seed_permissions(Permissions, context=Context(session=session, user=admin))
        await _log_found_admin(session, admin, reason)
        return await load_user(session, admin.id)

    admin = await _register_first_administrator(session, settings, columns)
    context = Context(session=session, user=admin)
    await seed_permissions(Permissions, context=context)
    role = await add_admin_role(context)
    # Nobody has the role, so its activation gives no other user a permission.
    was_active = role.is_active
    if not was_active:
        role = await crud_roles.update(entity_id=role.id, obj_in=RoleUpdate(is_active=True), context=context)
    await crud_roles.assign_user(role=role, user=admin, context=context)
    has_default_password = _has_default_password(settings)
    logger.log(
        "WARNING" if has_default_password else "INFO",
        "Created the first administrator, user {}, with the role `{}`{}.{}",
        admin.id,
        ADMIN_ROLE,
        "" if was_active else ", which was inactive and is active now",
        _CHANGE_IT if has_default_password else "",
    )
    return await load_user(session, admin.id)
