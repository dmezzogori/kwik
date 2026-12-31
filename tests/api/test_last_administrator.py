"""
Somebody can always administer access control: the routes of kwik do not take the last one who can.

An administrator here is an active user who holds `role_update` and `permission_update` through active roles. Without
one, only somebody with access to the database could give the right to anybody.
"""

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete, func, select, text

from kwik.api.endpoints.roles import remove_permission_from_role
from kwik.core.enum import Permissions
from kwik.crud import CRUDUsers, crud_users
from kwik.models import RolePermission, UserRole
from kwik.seed import ADMIN_ROLE
from kwik.testing import IdentityAwareTestClient, Scenario, captured_statements
from tests.app_models import Permission, Role, User
from tests.support import POLL_SECONDS, WAIT_LIMIT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx2 import Response
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from kwik.crud import MaybeUserCtx, UserCtx
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from tests.shared import ReplaceCRUDUsers

    type AddAdministrator = Callable[..., Awaitable[User]]
    type Send = Callable[[], Awaitable[Response]]

API = "/api/v1"
PAIR = {Permissions.role_update, Permissions.permission_update}
OFF = {"is_active": False}
NONE_LEFT = {"detail": "The change would leave nobody who can administer access control"}
OWN_ACCOUNT = {"detail": "You cannot deactivate your own account"}
TWO_REQUESTS = 2
LOCK_KEY = int.from_bytes(b"kwikadmn")
LOCKS = text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")

# The changes that can take the right from everybody, with the ids of the role of the administrator and of the pair.
TAKING_FROM_THE_ROLE = [
    pytest.param("DELETE", "/roles/{role}/users/{user}", None, id="user-out-of-role"),
    pytest.param("DELETE", "/roles/{role}/users", None, id="users-out-of-role"),
    pytest.param("DELETE", "/roles/{role}/permissions/{role_update}", None, id="permission-out-of-role"),
    pytest.param("DELETE", "/roles/{role}/permissions", None, id="permissions-out-of-role"),
    pytest.param("PUT", "/roles/{role}", OFF, id="role-deactivated"),
]
TAKING_FROM_EVERY_ROLE = [
    pytest.param("PUT", "/permissions/{permission_update}", {"name": "renamed"}, id="permission-renamed"),
    pytest.param("DELETE", "/permissions/{role_update}/roles", None, id="permission-out-of-roles"),
    pytest.param("DELETE", "/permissions/{permission_update}", None, id="permission-deleted"),
]


@pytest.fixture
async def ids(session: AsyncSession, admin_user: User) -> dict[str, int]:
    """Return the ids that the paths above name."""
    rows = await session.execute(select(Permission.name, Permission.id).where(Permission.name.in_(PAIR)))
    role_id = await session.scalar(select(Role.id).where(Role.name == ADMIN_ROLE))
    return {**dict(rows.all()), "role": role_id, "user": admin_user.id}


@pytest.fixture
def add_administrator(admin_context: UserCtx) -> AddAdministrator:
    """Return a function that adds a user with two roles of their own, each with one of the pair."""

    async def add(*, user_active: bool = True, role_active: bool = True) -> User:
        scenario = (
            Scenario()
            .with_role("deputy", permissions=[Permissions.role_update], is_active=role_active)
            .with_role("assistant", permissions=[Permissions.permission_update])
            .with_user(name="deputy", email="deputy@example.com", roles=["deputy", "assistant"], is_active=user_active)
        )
        built = await scenario.build(session=admin_context.session, admin_user=admin_context.user)
        return built.users["deputy"]

    return add


@pytest.fixture
def send(identity_aware_client: IdentityAwareTestClient, admin_user: User, ids: dict[str, int]) -> Callable[..., Send]:
    """Return a function that makes a request of the administrator."""

    async def request(method: str, path: str, body: dict[str, object] | None) -> Response:
        act = {"PUT": identity_aware_client.put_as, "DELETE": identity_aware_client.delete_as}[method]
        return await act(admin_user, f"{API}{path.format(**ids)}", **({} if body is None else {"json": body}))

    return request


async def held_by(user: User, context: UserCtx) -> bool:
    """Return whether the user holds the pair, as the database has it."""
    return await crud_users.permission_names(user=user, context=context) >= PAIR


class TestTheLastAdministratorStays:
    """A change that leaves nobody with the right is refused with 409, and not made."""

    @pytest.mark.parametrize(("method", "path", "body"), [*TAKING_FROM_THE_ROLE, *TAKING_FROM_EVERY_ROLE])
    async def test_what_takes_the_last_one_is_refused(
        self,
        send: Callable[..., Awaitable[Response]],
        admin_context: UserCtx,
        method: str,
        path: str,
        body: dict[str, object] | None,
    ) -> None:
        """The answer says why, and the administrator holds what they held."""
        response = await send(method, path, body)

        assert (response.status_code, response.json()) == (HTTPStatus.CONFLICT, NONE_LEFT)
        assert await held_by(admin_context.user, admin_context)

    @pytest.mark.parametrize(("method", "path", "body"), TAKING_FROM_THE_ROLE)
    async def test_it_is_allowed_while_another_is_there(  # noqa: PLR0913, PLR0917
        self,
        send: Callable[..., Awaitable[Response]],
        add_administrator: AddAdministrator,
        admin_context: UserCtx,
        method: str,
        path: str,
        body: dict[str, object] | None,
    ) -> None:
        """An administrator may have the two permissions from two roles, whatever their names."""
        await add_administrator()

        response = await send(method, path, body)

        assert response.status_code == HTTPStatus.OK
        assert not await held_by(admin_context.user, admin_context)

    @pytest.mark.parametrize("inactive", ["user_active", "role_active"])
    async def test_somebody_who_cannot_use_the_right_does_not_count(
        self, send: Callable[..., Awaitable[Response]], add_administrator: AddAdministrator, inactive: str
    ) -> None:
        """An inactive user is no administrator, and neither is one whose role is inactive."""
        await add_administrator(**{inactive: False})

        assert (await send("DELETE", "/roles/{role}/users", None)).status_code == HTTPStatus.CONFLICT

    async def test_a_role_with_users_cannot_be_deleted_anyway(
        self, send: Callable[..., Awaitable[Response]], admin_context: UserCtx
    ) -> None:
        """So the deletion of a role takes the right from nobody."""
        assert (await send("DELETE", "/roles/{role}", None)).status_code == HTTPStatus.CONFLICT
        assert await held_by(admin_context.user, admin_context)


class TestWhereItDoesNotApply:
    """Where kwik cannot know who administers access control, or is told not to look, everything is as before."""

    async def test_with_the_guard_off(
        self,
        send: Callable[..., Awaitable[Response]],
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """PRIVILEGE_ESCALATION_GUARD=False switches off this rule and the one on the own account too."""
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)

        assert (await send("PUT", "/users/{user}", OFF)).status_code == HTTPStatus.OK

    async def test_with_the_guard_off_the_last_one_can_go(
        self,
        send: Callable[..., Awaitable[Response]],
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The change is made."""
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)

        assert (await send("DELETE", "/roles/{role}/users", None)).status_code == HTTPStatus.OK

    @pytest.mark.parametrize("in_place", [False, True])
    @pytest.mark.parametrize("name", ["permission_names", "has_permissions"])
    async def test_with_another_rule_for_permissions(  # noqa: PLR0913
        self,
        send: Callable[..., Awaitable[Response]],
        name: str,
        own_rule: Callable[[str], None],
        replace_crud_users: ReplaceCRUDUsers,
        monkeypatch: pytest.MonkeyPatch,
        *,
        in_place: bool,
    ) -> None:
        """Whoever holds the pair by a rule of the application is not in the tables that kwik could look at."""
        own_rule(name)
        if in_place:
            # The same function, assigned to the class of kwik.
            function = vars(crud_users.__class__)[name]
            replace_crud_users(CRUDUsers)
            monkeypatch.setattr(CRUDUsers, name, function)

        assert (await send("DELETE", "/roles/{role}/users", None)).status_code == HTTPStatus.OK

    @pytest.fixture
    def own_rule(self, replace_crud_users: ReplaceCRUDUsers) -> Callable[[str], None]:
        """Return a function that replaces one method of `crud_users` for the test, with one that gives everything."""

        class Names(CRUDUsers):
            async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
                return frozenset(Permissions)

        class Has(CRUDUsers):
            async def has_permissions(self, *, user: User, permissions: object, context: MaybeUserCtx) -> bool:  # noqa: ARG002
                return True

        def use(name: str) -> None:
            replace_crud_users({"permission_names": Names, "has_permissions": Has}[name])

        return use

    async def test_without_an_administrator_before(
        self, send: Callable[..., Awaitable[Response]], session: AsyncSession, ids: dict[str, int]
    ) -> None:
        """Where nobody has the right, nothing is taken, and the change is not refused."""
        pair = delete(RolePermission).where(RolePermission.permission_id == ids["permission_update"])
        await session.execute(pair)

        assert (await send("DELETE", "/roles/{role}/users/{user}", None)).status_code == HTTPStatus.OK

    async def test_for_an_application_that_calls_the_endpoint_functions_as_before(
        self, admin_context: UserCtx, ids: dict[str, int]
    ) -> None:
        """Without the settings, which these did not take before kwik 2.3, nothing is refused."""
        role_id, permission_id = ids["role"], ids["permission_update"]
        await remove_permission_from_role(role_id=role_id, permission_id=permission_id, context=admin_context)

        assert not await held_by(admin_context.user, admin_context)

    async def test_a_change_that_cannot_matter_waits_for_nobody(
        self, send: Callable[..., Awaitable[Response]], session: AsyncSession, regular_user: User, ids: dict[str, int]
    ) -> None:
        """The deactivation of a user without the right takes no lock, which others would wait for."""
        ids["user"] = regular_user.id
        with captured_statements(session) as statements:
            assert (await send("PUT", "/users/{user}", OFF)).status_code == HTTPStatus.OK

        assert statements
        assert [statement for statement in statements if "advisory" in statement] == []


class TestTheOwnAccount:
    """Nobody deactivates the account with which they are signed in: they could not undo it."""

    async def test_it_is_refused(
        self, send: Callable[..., Awaitable[Response]], add_administrator: AddAdministrator, session: AsyncSession
    ) -> None:
        """Also while another administrator is there."""
        await add_administrator()

        response = await send("PUT", "/users/{user}", OFF)

        assert (response.status_code, response.json()) == (HTTPStatus.FORBIDDEN, OWN_ACCOUNT)
        assert await session.scalar(select(User.is_active).where(User.name == "deputy"))

    @pytest.mark.parametrize("body", [{"name": "Renamed"}, {"is_active": True}])
    async def test_other_changes_are_allowed(
        self, send: Callable[..., Awaitable[Response]], body: dict[str, object]
    ) -> None:
        """The rule is about the deactivation."""
        assert (await send("PUT", "/users/{user}", body)).status_code == HTTPStatus.OK

    @pytest.mark.parametrize("whom", ["impersonator", "impersonated"])
    async def test_neither_of_two_accounts_under_an_impersonation(
        self, client: KwikClient, admin_user: User, user_factory: Callable[..., Awaitable[User]], whom: str
    ) -> None:
        """Whoever impersonates another administrator is still signed in with their own account."""
        other = await user_factory(name="other", admin=True)
        own = await IdentityAwareTestClient(client).token_for(admin_user)
        started = await client.post(
            f"{API}/login/impersonate", params={"user_id": other.id}, headers={"Authorization": f"Bearer {own}"}
        )
        headers = {"Authorization": f"Bearer {started.json()['access_token']}"}
        account = {"impersonator": admin_user.id, "impersonated": other.id}[whom]

        response = await client.put(f"{API}/users/{account}", json=OFF, headers=headers)

        assert (response.status_code, response.json()) == (HTTPStatus.FORBIDDEN, OWN_ACCOUNT)


async def until_both_wait(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Return when two transactions wait for an advisory lock."""
    async with asyncio.timeout(WAIT_LIMIT):
        while True:
            async with sessions() as session:
                if await session.scalar(LOCKS) == TWO_REQUESTS:
                    return
            await asyncio.sleep(POLL_SECONDS)


async def test_two_administrators_cannot_deactivate_each_other(concurrent_client: KwikClient, admin_user: User) -> None:
    """Of two requests at the same time, each of which counts on the other's administrator, one is refused."""
    sessions = concurrent_client.app.state.SessionLocal
    async with sessions.begin() as session:
        other = User(name="other", surname="admin", email="other@example.com", hashed_password="", is_active=True)
        session.add(other)
        await session.flush()
        role_id = await session.scalar(select(Role.id).where(Role.name == ADMIN_ROLE))
        session.add(UserRole(user_id=other.id, role_id=role_id, creator_user_id=admin_user.id))
    identity_client = IdentityAwareTestClient(concurrent_client)

    async with sessions() as holder:
        # Whoever takes the lock that kwik takes waits for this transaction, after both have been let in.
        await holder.execute(select(func.pg_advisory_xact_lock(LOCK_KEY)))
        requests = [
            asyncio.create_task(identity_client.put_as(caller, f"{API}/users/{target.id}", json=OFF))
            for caller, target in ((admin_user, other), (other, admin_user))
        ]
        await until_both_wait(sessions)
        await holder.rollback()
        responses = await asyncio.gather(*requests)

    assert sorted(response.status_code for response in responses) == [HTTPStatus.OK, HTTPStatus.CONFLICT]
    async with sessions() as session:
        active = select(func.count()).select_from(User).where(User.id.in_([admin_user.id, other.id]), User.is_active)
        assert await session.scalar(active) == 1
        left = admin_user if await session.scalar(select(User.is_active).where(User.id == admin_user.id)) else other
    # What was refused has ended no session either.
    assert (await identity_client.get_as(left, f"{API}/users/me")).status_code == HTTPStatus.OK
