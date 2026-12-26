"""
`permission_names` of the class of `crud_users` says what a user may do, and everything else follows from it.

An application with a rule of its own replaces this one method. One that has replaced `has_permissions` or
`get_permissions`, as before kwik 2.3, keeps the rule that it had.
"""

from __future__ import annotations

from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, update

from kwik._access import impersonation_may_go_on
from kwik.core.enum import Permissions
from kwik.crud import CRUDUsers, crud_users
from kwik.dependencies import forbid_privilege_escalation, has_any_permission, has_permission
from kwik.exceptions import AccessDeniedError
from kwik.models import Permission, Role
from kwik.schemas import UserRegistration
from kwik.testing import Scenario, captured_statements

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from kwik.crud import MaybeUserCtx, UserCtx
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

READ = "shelf_read"
WRITE = "shelf_write"
OLD = "shelf_of_old"
# No row of the table has it.
UNKNOWN = "shelf_unknown"
ONE_STATEMENT = 1
# May the impersonator do it, what does the target hold, and does the impersonator hold it too.
IMPERSONATION_STATEMENTS = 3


@pytest.fixture
def replace() -> Iterator[Callable[[type], None]]:
    """Return a function that replaces the class of `crud_users` for the test, as an application does."""
    original = type(crud_users)

    def use(cls: type) -> None:
        crud_users.__class__ = cls

    yield use
    crud_users.__class__ = original


@pytest.fixture
async def holder(admin_context: UserCtx) -> User:
    """Return a user with an active role for `READ` and `WRITE`, another for `READ`, and an inactive one for `OLD`."""
    scenario = (
        Scenario()
        .with_role("writer", permissions=[READ, WRITE])
        .with_role("reader", permissions=[READ])
        .with_role("past", permissions=[OLD, READ], is_active=False)
        .with_user(name="holder", email="holder@example.com", roles=["writer", "reader", "past"])
    )
    built = await scenario.build(session=admin_context.session, admin_user=admin_context.user)
    return built.users["holder"]


async def may_pass(gate: object, user: User, context: UserCtx) -> bool:
    """Return whether the check behind a gate lets the user pass."""
    try:
        await gate.dependency(user, context.session)
    except AccessDeniedError:
        return False
    return True


async def test_active_roles_give_names_and_inactive_ones_keep_theirs_back(admin_context: UserCtx, holder: User) -> None:
    """Each answer is one statement."""
    with captured_statements(admin_context.session) as statements:
        assert await crud_users.permission_names(user=holder, context=admin_context) == {READ, WRITE}
    assert len(statements) == ONE_STATEMENT
    with captured_statements(admin_context.session) as statements:
        assert await crud_users.dormant_permission_names(user=holder, context=admin_context) == {OLD, READ}
    assert len(statements) == ONE_STATEMENT


async def test_a_gate_and_an_impersonated_request_ask_no_more_than_before(
    settings: BaseKwikSettings, admin_context: UserCtx, holder: User
) -> None:
    """They run on every request."""
    with captured_statements(admin_context.session) as statements:
        assert await may_pass(has_permission(READ, WRITE), holder, admin_context)
    assert len(statements) == ONE_STATEMENT
    # Whom the administrator may impersonate: a user with a permission that both hold.
    scenario = (
        Scenario()
        .with_role("clerk", permissions=[Permissions.user_read])
        .with_user(name="clerk", email="clerk@example.com", roles=["clerk"])
    )
    admin = admin_context.user
    clerk = (await scenario.build(session=admin_context.session, admin_user=admin)).users["clerk"]
    with captured_statements(admin_context.session) as statements:
        assert await impersonation_may_go_on(impersonator=admin, target=clerk, settings=settings, context=admin_context)
    assert len(statements) == IMPERSONATION_STATEMENTS


def granting(names: dict[int, set[str]], *, dormant: bool = True) -> type[CRUDUsers]:
    """Return a class whose users hold the names that are given for their ids, and nothing by a role."""

    class Granting(CRUDUsers):
        async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
            return frozenset(names.get(user.id, ()))

    class WithoutRoles(Granting):
        async def dormant_permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
            return frozenset()

    return Granting if dormant else WithoutRoles


async def test_gates_and_lists_follow_from_the_one_method(
    admin_context: UserCtx, holder: User, regular_user: User, replace: Callable[[type], None]
) -> None:
    """The roles say nothing any more, and a name without a row is held all the same."""
    replace(granting({regular_user.id: {WRITE, UNKNOWN}}))

    assert await may_pass(has_permission(WRITE, UNKNOWN), regular_user, admin_context)
    assert await may_pass(has_any_permission(READ, WRITE), regular_user, admin_context)
    assert not await may_pass(has_permission(READ), holder, admin_context)
    listed = await crud_users.get_permissions(user=regular_user, context=admin_context)
    assert [permission.name for permission in listed] == [WRITE]
    assert await crud_users.get_permissions(user=holder, context=admin_context) == []


@pytest.mark.parametrize("held_by_actor", [{WRITE}, {WRITE, UNKNOWN}])
@pytest.mark.parametrize("dormant", [True, False])
async def test_the_guard_follows_from_the_one_method(  # noqa: PLR0913, PLR0917
    settings: BaseKwikSettings,
    admin_context: UserCtx,
    holder: User,
    regular_user: User,
    replace: Callable[[type], None],
    held_by_actor: set[str],
    dormant: bool,  # noqa: FBT001
) -> None:
    """What the method gives protects an account; what is left in the roles does only if the second method reads it."""
    everything = held_by_actor | {Permissions.impersonification}
    replace(granting({regular_user.id: everything, holder.id: {WRITE, UNKNOWN}}, dormant=dormant))
    allowed = UNKNOWN in held_by_actor and not dormant

    with nullcontext() if allowed else pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=regular_user, target=holder, settings=settings, context=admin_context)
    assert allowed is await impersonation_may_go_on(
        impersonator=regular_user, target=holder, settings=settings, context=admin_context
    )


async def test_a_class_that_replaces_the_list_adds_protection_and_takes_none(
    settings: BaseKwikSettings,
    admin_context: UserCtx,
    holder: User,
    regular_user: User,
    replace: Callable[[type], None],
) -> None:
    """What the old method gives counts besides what the active roles grant, as before the new one."""

    class OwnList(CRUDUsers):
        async def get_permissions(self, *, user: User, context: MaybeUserCtx) -> list[Permission]:  # noqa: ARG002
            return []

        async def has_permissions(self, *, user: User, permissions: Sequence[str], context: MaybeUserCtx) -> bool:
            asked.append(set(permissions))
            return await super().has_permissions(user=user, permissions=permissions, context=context)

    asked: list[set[str]] = []
    replace(OwnList)

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=regular_user, target=holder, settings=settings, context=admin_context)

    assert asked[0] == {READ, WRITE, OLD}


@pytest.mark.parametrize("name", ["permission_names", "get_permissions"])
@pytest.mark.parametrize("where", ["class", "instance"])
@pytest.mark.usefixtures("holder")
async def test_a_function_that_is_assigned_protects_as_a_derived_class_does(  # noqa: PLR0913, PLR0917
    settings: BaseKwikSettings,
    admin_context: UserCtx,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    name: str,
) -> None:
    """To the class of kwik itself, or to `crud_users`: what it gives the account counts for the guard."""
    extra = (await admin_context.session.scalars(select(Permission).where(Permission.name == WRITE))).one()

    async def names(*_self: object, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG001
        return frozenset({WRITE} if user.id == regular_user.id else ())

    async def rows(*_self: object, user: User, context: MaybeUserCtx) -> list[Permission]:  # noqa: ARG001
        return [extra] if user.id == regular_user.id else []

    monkeypatch.setattr(
        CRUDUsers if where == "class" else crud_users, name, {"permission_names": names, "get_permissions": rows}[name]
    )
    clerk = await crud_users.create(
        obj_in=UserRegistration(name="c", surname="c", email="clerk@example.com", password="a-long-password"),
        context=admin_context,
    )

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=clerk, target=regular_user, settings=settings, context=admin_context)
    await forbid_privilege_escalation(actor=regular_user, target=clerk, settings=settings, context=admin_context)


@pytest.mark.parametrize("kind", [set, list, tuple])
async def test_the_names_can_come_in_any_collection(
    admin_context: UserCtx, holder: User, monkeypatch: pytest.MonkeyPatch, kind: type
) -> None:
    """A type checker asks for a `frozenset`, and a gate does not answer 500 without one."""

    async def names(*, user: User, context: MaybeUserCtx) -> object:  # noqa: ARG001
        return kind([READ])

    monkeypatch.setattr(crud_users, "permission_names", names)

    assert await may_pass(has_permission(READ), holder, admin_context)
    assert not await may_pass(has_permission(WRITE), holder, admin_context)


async def test_a_role_that_is_activated_while_the_guard_reads_protects(
    settings: BaseKwikSettings,
    admin_context: UserCtx,
    holder: User,
    regular_user: User,
    replace: Callable[[type], None],
) -> None:
    """A class that adds to what the roles give reads them first, and the guard those that are inactive after that."""

    class Adding(CRUDUsers):
        async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
            names = await super().permission_names(user=user, context=context)
            if user.id == holder.id:
                # What another request commits at this moment.
                await context.session.execute(update(Role).where(Role.name == "past").values(is_active=True))
                return names
            return names | {READ, WRITE}

    replace(Adding)

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=regular_user, target=holder, settings=settings, context=admin_context)


async def test_rows_of_active_and_inactive_roles_protect_alike(
    settings: BaseKwikSettings,
    admin_context: UserCtx,
    holder: User,
    regular_user: User,
    replace: Callable[[type], None],
) -> None:
    """With another rule both are left from before, until the second method says that they mean nothing."""
    await admin_context.session.execute(update(Role).where(Role.name == "past").values(is_active=True))
    guard = partial(
        forbid_privilege_escalation, actor=regular_user, target=holder, settings=settings, context=admin_context
    )

    replace(granting({}))
    with pytest.raises(AccessDeniedError):
        await guard()

    replace(granting({}, dormant=False))
    await guard()


def test_the_private_name_of_the_class_goes_on_working() -> None:
    """Applications import it."""
    from kwik.crud.users import _CRUDUsers  # noqa: PLC0415

    assert _CRUDUsers is CRUDUsers
    assert type(crud_users) is CRUDUsers
