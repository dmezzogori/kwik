"""
Which permission counts when a check asks for a name that the schemas would write in another way.

The schemas write each name in lower case and without spaces around it. A name that was written to the database in
another way, past the schemas, is another permission, and neither ever stands for the other.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter

from kwik.applications import Kwik
from kwik.core.enum import PermissionNamesBase
from kwik.crud import crud_users
from kwik.dependencies import forbid_privilege_escalation, has_permission
from kwik.exceptions import AccessDeniedError
from kwik.models import Permission, RolePermission, UserRole
from kwik.testing import IdentityAwareTestClient

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from kwik.crud import UserCtx
    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory

    type HolderFactory = Callable[..., Awaitable[User]]

STORED = "docs:read"
CAPITALS = "Docs:Read"
SPACES = " docs:read "
OTHER_CAPITALS = "DOCS:READ"
OTHER = "docs:write"
PATH = "/api/v1/docs"
ONE_STATEMENT = 1
TWO_STATEMENTS = 2

router = APIRouter()


class Docs(PermissionNamesBase):
    """The permissions of an application."""

    read = STORED
    write = OTHER


@router.get("/docs", dependencies=(has_permission(CAPITALS),))
async def read_docs() -> None:
    """Need the permission by a name with capitals."""


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application with a route that needs the permission."""
    return Kwik(settings=settings, api_router=router)


async def write_past_the_schemas(name: str, context: UserCtx) -> Permission:
    """Add a permission with exactly this name."""
    permission = Permission(name=name, creator_user_id=context.user.id)
    context.session.add(permission)
    await context.session.flush()
    return permission


@pytest.fixture
def holder_of(user_factory: UserFactory, role_factory: RoleFactory, admin_context: UserCtx) -> HolderFactory:
    """Return an async factory of users who hold permissions with exactly these names, which it creates."""

    async def make(*names: str, is_active: bool = True) -> User:
        creator, session = admin_context.user.id, admin_context.session
        role = await role_factory(name="holder", is_active=is_active)
        user = await user_factory(name="holder")
        session.add(UserRole(user_id=user.id, role_id=role.id, creator_user_id=creator))
        for name in names:
            permission = await write_past_the_schemas(name, admin_context)
            session.add(RolePermission(role_id=role.id, permission_id=permission.id, creator_user_id=creator))
        await session.flush()
        return user

    return make


@pytest.mark.parametrize("asked", [STORED, CAPITALS, SPACES, OTHER_CAPITALS])
async def test_a_name_finds_the_permission_that_the_schemas_have_written(
    holder_of: HolderFactory, regular_user: User, admin_context: UserCtx, asked: str
) -> None:
    """Whoever holds it passes, and nobody else."""
    holder = await holder_of(STORED)

    assert await crud_users.has_permissions(user=holder, permissions=[asked], context=admin_context)
    assert not await crud_users.has_permissions(user=regular_user, permissions=[asked], context=admin_context)


async def test_an_inactive_role_grants_it_to_nobody(holder_of: HolderFactory, admin_context: UserCtx) -> None:
    """Whatever name is asked for."""
    holder = await holder_of(STORED, is_active=False)

    assert not await crud_users.has_permissions(user=holder, permissions=[CAPITALS], context=admin_context)


@pytest.mark.parametrize(
    ("held", "asked", "answer"),
    [
        (STORED, STORED, True),
        (CAPITALS, CAPITALS, True),
        (STORED, CAPITALS, False),
        (CAPITALS, STORED, False),
        # No permission has this name, so it means the one that the schemas would write.
        (STORED, OTHER_CAPITALS, True),
        (CAPITALS, OTHER_CAPITALS, False),
    ],
)
async def test_of_two_permissions_neither_stands_for_the_other(
    holder_of: HolderFactory, admin_context: UserCtx, held: str, asked: str, *, answer: bool
) -> None:
    """When the database has both names, only the one that is meant counts."""
    holder = await holder_of(held)
    await write_past_the_schemas(CAPITALS if held == STORED else STORED, admin_context)

    assert await crud_users.has_permissions(user=holder, permissions=[asked], context=admin_context) is answer


async def test_a_permission_with_capitals_alone_is_no_other(holder_of: HolderFactory, admin_context: UserCtx) -> None:
    """The name is made as the schemas write it, and not compared without regard to capitals."""
    holder = await holder_of(CAPITALS)

    for asked in (STORED, OTHER_CAPITALS):
        assert not await crud_users.has_permissions(user=holder, permissions=[asked], context=admin_context)


@pytest.mark.parametrize(
    ("held", "asked", "answer"),
    [
        ([STORED], [CAPITALS, STORED, SPACES], True),
        ([STORED], [CAPITALS, OTHER], False),
        ([STORED, OTHER], [CAPITALS, OTHER], True),
        ([STORED, CAPITALS], [CAPITALS, STORED], True),
        ([CAPITALS, OTHER], [CAPITALS, OTHER], True),
    ],
)
async def test_each_of_several_names_has_to_be_held(
    holder_of: HolderFactory, admin_context: UserCtx, held: Sequence[str], asked: Sequence[str], *, answer: bool
) -> None:
    """Also when two of them mean the same permission."""
    holder = await holder_of(*held)

    assert await crud_users.has_permissions(user=holder, permissions=asked, context=admin_context) is answer


@pytest.mark.parametrize(
    ("asked", "statements"),
    [([STORED], ONE_STATEMENT), ([STORED, OTHER], ONE_STATEMENT), ([CAPITALS, STORED, SPACES], TWO_STATEMENTS)],
)
async def test_only_other_names_cost_a_statement(
    holder_of: HolderFactory,
    admin_context: UserCtx,
    count_statements: Callable[[], int],
    asked: Sequence[str],
    statements: int,
) -> None:
    """One more for all of them together."""
    holder = await holder_of(STORED, OTHER)
    before = count_statements()

    assert await crud_users.has_permissions(user=holder, permissions=asked, context=admin_context)

    assert count_statements() - before == statements


async def test_a_route_that_needs_it(client: KwikClient, holder_of: HolderFactory, regular_user: User) -> None:
    """The dependency `has_permission` asks in the same way."""
    holder = await holder_of(STORED)
    users = IdentityAwareTestClient(client)

    assert (await users.get_as(holder, PATH)).status_code == HTTPStatus.OK
    assert (await users.get_as(regular_user, PATH)).status_code == HTTPStatus.FORBIDDEN


class _ProtectingCRUDUsers(type(crud_users)):
    """A class that protects accounts with a permission that the database does not have."""

    async def get_permissions(self, *, user: User, context: UserCtx) -> list[Permission]:
        """Add it to what the user holds."""
        return [*await super().get_permissions(user=user, context=context), Permission(name=CAPITALS)]


async def test_the_guard_takes_every_name_as_it_is(
    holder_of: HolderFactory,
    regular_user: User,
    settings: BaseKwikSettings,
    admin_context: UserCtx,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What protects an account, or is handed out, is never replaced by a permission that somebody else may have."""
    holder = await holder_of(STORED)
    guard = {"actor": holder, "settings": settings, "context": admin_context}
    await forbid_privilege_escalation(**guard, target=regular_user, permissions=[STORED])

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(**guard, permissions=[CAPITALS])
    monkeypatch.setattr(crud_users, "__class__", _ProtectingCRUDUsers)
    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(**guard, target=regular_user)


class _RewritingCRUDUsers(_ProtectingCRUDUsers):
    """A class that makes new strings of the names that it is asked for."""

    async def has_permissions(self, *, user: User, permissions: Sequence[str], context: UserCtx) -> bool:
        """Hand them on to the original."""
        return await super().has_permissions(
            user=user, permissions=[str(name) for name in permissions], context=context
        )


class _ReadingCRUDUsers(type(crud_users)):
    """A class that takes the members of an enum."""

    async def has_permissions(self, *, user: User, permissions: Sequence[Docs], context: UserCtx) -> bool:
        """Hand their values on to the original."""
        return await super().has_permissions(user=user, permissions=[one.value for one in permissions], context=context)


async def test_the_guard_compares_exactly_through_a_replaced_method(
    holder_of: HolderFactory,
    regular_user: User,
    settings: BaseKwikSettings,
    admin_context: UserCtx,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also when the method hands on what `str` makes of the names."""
    holder = await holder_of(STORED)
    monkeypatch.setattr(crud_users, "__class__", _RewritingCRUDUsers)

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=holder, target=regular_user, settings=settings, context=admin_context)


async def test_the_guard_hands_the_names_on_as_they_came(
    holder_of: HolderFactory, settings: BaseKwikSettings, admin_context: UserCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replaced method gets the members of the enum of the application."""
    holder = await holder_of(STORED)
    monkeypatch.setattr(crud_users, "__class__", _ReadingCRUDUsers)
    guard = {"actor": holder, "settings": settings, "context": admin_context}

    await forbid_privilege_escalation(**guard, permissions=[Docs.read])
    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(**guard, permissions=[Docs.read, Docs.write])


async def test_the_guard_lets_the_holder_of_the_same_name_pass(
    holder_of: HolderFactory, regular_user: User, settings: BaseKwikSettings, admin_context: UserCtx
) -> None:
    """A name that was written past the schemas protects an account from everybody else."""
    holder = await holder_of(CAPITALS)
    await write_past_the_schemas(STORED, admin_context)

    await forbid_privilege_escalation(
        actor=holder, target=regular_user, permissions=[CAPITALS], settings=settings, context=admin_context
    )
    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=holder, permissions=[STORED], settings=settings, context=admin_context)
