"""
Tests for RBAC relationship loading behavior.

Covers the query patterns of the roles/permissions object graph:
- explicit loading of ``User.roles`` and ``Role.permissions`` in a constant number of statements, so listing users
  never costs one roles statement per row (N+1); a relationship that is not loaded explicitly raises when read;
- in-session freshness of the viewonly collections after role/permission assignment and removal;
- constant-query permission checks;
- deferral of the ``Role.user_count`` aggregate outside role reads.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event, inspect, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import selectinload

from kwik._next.crud import crud_permissions, crud_roles, crud_users
from kwik.models import Role, RolePermission, User, UserRole
from kwik.schemas import RoleDefinition, RoleProfile

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from kwik._next.crud import UserCtx
    from kwik._next.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory
    from kwik.database import KwikAsyncSession

BATCH_USERS = 5
BATCH_ROLES = 4
COUNTED_ROLES = 3
# A select of users, then one select of their roles, then one of those roles' permissions.
USERS_WITH_ROLES_AND_PERMISSIONS_STATEMENTS = 3
# A select of roles, then one select of their permissions.
ROLES_WITH_PERMISSIONS_STATEMENTS = 2
ONE_STATEMENT = 1
NO_STATEMENTS = 0
ONE_HOLDER = 1
# The statements the count and the page of `get_multi` take.
PAGE_STATEMENTS = 2
# The 1.x cap on a plain role load.
PLAIN_ROLE_LOAD_MAX_STATEMENTS = 10
USER_COUNT_SQL = "count(users_roles.id)"


@contextmanager
def _captured_statements(session: KwikAsyncSession) -> Generator[list[str], None, None]:
    """Collect the text of every statement sent on the connection of `session` while the block runs."""
    connection = session.bind.sync_connection
    statements: list[str] = []

    def capture(*args: object) -> None:
        statements.append(str(args[2]))

    event.listen(connection, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(connection, "before_cursor_execute", capture)


class TestExplicitRelationshipLoading:
    """User.roles and Role.permissions load explicitly, in statements independent of result-set size."""

    async def test_listing_users_loads_roles_explicitly_in_constant_statements(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
        session: KwikAsyncSession,
        count_statements: Callable[[], int],
    ) -> None:
        """Loading roles, and their permissions, for N users costs a constant number of statements."""
        role = await role_factory(name="editor")
        users = [await user_factory(name=f"batchuser{i}") for i in range(BATCH_USERS)]
        for user in users:
            await crud_roles.assign_user(role=role, user=user, context=admin_context)
        user_ids = [user.id for user in users]
        session.expunge_all()

        before = count_statements()
        statement = (
            select(User).where(User.id.in_(user_ids)).options(selectinload(User.roles).selectinload(Role.permissions))
        )
        loaded = (await session.scalars(statement)).all()
        role_names = {user.id: [role.name for role in user.roles] for user in loaded}
        assert count_statements() - before == USERS_WITH_ROLES_AND_PERMISSIONS_STATEMENTS

        assert len(role_names) == BATCH_USERS
        assert all(names == ["editor"] for names in role_names.values())

    async def test_listing_roles_loads_permissions_explicitly_in_constant_statements(
        self,
        role_factory: RoleFactory,
        session: KwikAsyncSession,
        count_statements: Callable[[], int],
    ) -> None:
        """Loading permissions for N roles costs a constant number of statements."""
        for i in range(BATCH_ROLES):
            await role_factory(name=f"batchrole{i}", permissions=[f"perm{i}:read"])
        session.expunge_all()

        before = count_statements()
        statement = select(Role).where(Role.name.like("batchrole%")).options(selectinload(Role.permissions))
        roles = (await session.scalars(statement)).all()
        permission_names = {role.name: [p.name for p in role.permissions] for role in roles}
        assert count_statements() - before == ROLES_WITH_PERMISSIONS_STATEMENTS

        assert len(permission_names) == BATCH_ROLES
        assert all(len(names) == 1 for names in permission_names.values())

    async def test_relationship_not_loaded_explicitly_raises(
        self,
        user_factory: UserFactory,
        session: KwikAsyncSession,
    ) -> None:
        """A user selected without loading its roles raises when they are read, instead of querying."""
        user = await user_factory(name="unloadeduser")
        session.expunge_all()

        loaded = (await session.scalars(select(User).where(User.id == user.id))).one()

        with pytest.raises(InvalidRequestError, match="lazy='raise'"):
            _ = loaded.roles

    async def test_role_reads_through_crud_run_one_statement(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
        count_statements: Callable[[], int],
    ) -> None:
        """The users and the permissions of a role are read with one statement each, whatever their number."""
        role = await role_factory(name="read_role", permissions=["docs:read", "docs:write"])
        users = [await user_factory(name=f"readuser{i}") for i in range(BATCH_USERS)]
        for user in users:
            await crud_roles.assign_user(role=role, user=user, context=admin_context)

        before = count_statements()
        holders = await crud_roles.get_users_with(role=role, context=admin_context)
        assert count_statements() - before == ONE_STATEMENT
        assert [holder.id for holder in holders] == [user.id for user in users]

        before = count_statements()
        permissions = await crud_roles.get_permissions_assigned_to(role=role, context=admin_context)
        assert count_statements() - before == ONE_STATEMENT
        assert [permission.name for permission in permissions] == ["docs:read", "docs:write"]


class TestViewonlyCollectionFreshness:
    """Loaded viewonly collections must reflect assign/remove within the same session."""

    async def test_assign_user_refreshes_cached_user_roles(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """A roles collection loaded before assignment sees the new role after it."""
        user = await user_factory(name="freshuser")
        role = await role_factory(name="fresh_role")
        assert [r.name for r in user.roles] == []  # the factory loads the (empty) collection

        await crud_roles.assign_user(role=role, user=user, context=admin_context)

        assert "fresh_role" in [r.name for r in user.roles]

    async def test_remove_user_refreshes_cached_user_roles(
        self,
        user_factory: UserFactory,
        admin_context: UserCtx,
    ) -> None:
        """A roles collection loaded before removal no longer contains the removed role."""
        role_name = "removable_role"
        role = await crud_roles.create(obj_in=RoleDefinition(name=role_name, is_active=True), context=admin_context)
        user = await user_factory(name="removaluser")
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        assert role_name in [r.name for r in user.roles]  # the collection is loaded

        await crud_roles.remove_user(role=role, user=user, context=admin_context)

        assert role_name not in [r.name for r in user.roles]

    async def test_assign_user_refreshes_cached_role_users(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """A users collection loaded before assignment sees the new member after it."""
        user = await user_factory(name="memberuser")
        role = await role_factory(name="member_role")
        await admin_context.session.refresh(role, ["users"])  # load the collection
        assert user.id not in [u.id for u in role.users]

        await crud_roles.assign_user(role=role, user=user, context=admin_context)

        assert user.id in [u.id for u in role.users]

    async def test_assign_permission_refreshes_cached_role_permissions(
        self,
        role_factory: RoleFactory,
        permission_factory: PermissionFactory,
        admin_context: UserCtx,
    ) -> None:
        """A permissions collection loaded before assignment sees the new permission."""
        role = await role_factory(name="perm_role")
        permission = await permission_factory(name="docs:write")
        assert "docs:write" not in [p.name for p in role.permissions]  # the factory loads the collection

        await crud_roles.assign_permission(role=role, permission=permission, context=admin_context)

        assert "docs:write" in [p.name for p in role.permissions]

    async def test_remove_permission_refreshes_cached_role_permissions(
        self,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """A permissions collection loaded before removal no longer contains the permission."""
        role = await role_factory(name="perm_removal_role", permissions=["docs:read"])
        cached = [p.name for p in role.permissions]  # the factory loads the collection
        assert "docs:read" in cached
        permission = next(p for p in role.permissions if p.name == "docs:read")

        await crud_roles.remove_permission(role=role, permission=permission, context=admin_context)

        assert "docs:read" not in [p.name for p in role.permissions]

    async def test_assign_and_remove_refresh_the_other_side_and_leave_unloaded_collections_alone(
        self,
        role_factory: RoleFactory,
        permission_factory: PermissionFactory,
        admin_context: UserCtx,
    ) -> None:
        """
        A permission's loaded roles follow the change; a collection that was not loaded stays unloaded.

        Loading the role's permissions again leaves the permissions in it with what they had loaded.
        """
        role = await role_factory(name="other_side_role")
        permission = await permission_factory(name="docs:share")
        await admin_context.session.refresh(permission, ["roles"])  # load the collection
        assert permission.roles == []

        returned = await crud_roles.assign_permission(role=role, permission=permission, context=admin_context)

        assert returned is role
        assert [r.id for r in permission.roles] == [role.id]
        assert "users" in inspect(role).unloaded

        await crud_roles.remove_all_permissions(role=role, context=admin_context)

        assert permission.roles == []
        assert role.permissions == []

    async def test_remove_all_users_refreshes_cached_user_roles(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """A roles collection loaded before ``remove_all_users`` no longer contains the role."""
        role = await role_factory(name="emptied_role")
        user = await user_factory(name="emptieduser")
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        assert "emptied_role" in [r.name for r in user.roles]  # the collection is loaded

        await crud_roles.remove_all_users(role=role, context=admin_context)

        assert "emptied_role" not in [r.name for r in user.roles]

    async def test_remove_user_refreshes_cached_role_users(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """A users collection loaded before ``remove_user`` no longer contains the member."""
        user = await user_factory(name="leavinguser")
        role = await role_factory(name="left_role")
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        await admin_context.session.refresh(role, ["users"])  # load the collection
        assert user.id in [u.id for u in role.users]

        await crud_roles.remove_user(role=role, user=user, context=admin_context)

        assert user.id not in [u.id for u in role.users]

    async def test_purge_and_delete_of_a_permission_refresh_cached_collections(
        self,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """``purge_all_roles`` and ``delete`` leave no loaded collection listing the removed side."""
        role = await role_factory(name="purged_role", permissions=["docs:purge", "docs:delete"])
        purged = next(p for p in role.permissions if p.name == "docs:purge")
        deleted = next(p for p in role.permissions if p.name == "docs:delete")
        await admin_context.session.refresh(purged, ["roles"])  # load the collection
        assert [r.id for r in purged.roles] == [role.id]

        await crud_permissions.purge_all_roles(permission_id=purged.id, context=admin_context)

        assert purged.roles == []
        assert [p.name for p in role.permissions] == ["docs:delete"]

        await crud_permissions.delete(entity_id=deleted.id, context=admin_context)

        assert role.permissions == []


class TestQueryBasedPermissionCheck:
    """has_permissions must run in a single query, independent of ORM cache state."""

    async def test_has_permissions_true_for_granted_permission(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """Returns True when the user holds the permission through a role."""
        role = await role_factory(name="checker_role", permissions=["reports:read"])
        user = await user_factory(name="checkeruser")
        await crud_roles.assign_user(role=role, user=user, context=admin_context)

        assert await crud_users.has_permissions(user=user, permissions=["reports:read"], context=admin_context) is True

    async def test_has_permissions_false_for_missing_permission(
        self,
        user_factory: UserFactory,
        admin_context: UserCtx,
    ) -> None:
        """Returns False when the user does not hold the permission."""
        user = await user_factory(name="nopermuser")

        assert await crud_users.has_permissions(user=user, permissions=["reports:read"], context=admin_context) is False

    async def test_has_permissions_empty_requirement_is_true(
        self,
        user_factory: UserFactory,
        admin_context: UserCtx,
    ) -> None:
        """An empty permission requirement is vacuously satisfied."""
        user = await user_factory(name="emptypermuser")

        assert await crud_users.has_permissions(user=user, permissions=[], context=admin_context) is True

    async def test_has_permissions_falls_back_to_loaded_collections_when_detached(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
        session: KwikAsyncSession,
    ) -> None:
        """A detached user is checked through the context's session, whatever it has loaded."""
        role = await role_factory(name="detached_role", permissions=["audit:read"])
        user = await user_factory(name="detacheduser")
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        session.expunge(user)

        assert await crud_users.has_permissions(user=user, permissions=["audit:read"], context=admin_context) is True
        assert await crud_users.has_permissions(user=user, permissions=["audit:write"], context=admin_context) is False

    async def test_has_permissions_runs_at_most_one_query(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
        session: KwikAsyncSession,
        count_statements: Callable[[], int],
    ) -> None:
        """The check costs one statement even when collections are not loaded."""
        role = await role_factory(name="single_query_role", permissions=["metrics:read"])
        user = await user_factory(name="singlequeryuser")
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        session.expire(user, ["roles"])

        before = count_statements()
        granted = await crud_users.has_permissions(user=user, permissions=["metrics:read"], context=admin_context)
        assert count_statements() - before <= ONE_STATEMENT

        assert granted is True


class TestDeferredUserCount:
    """Role.user_count must not tax casual role loads, yet stay cheap in role reads."""

    async def test_plain_role_load_does_not_include_user_count_subquery(
        self,
        role_factory: RoleFactory,
        session: KwikAsyncSession,
        count_statements: Callable[[], int],
    ) -> None:
        """Loading roles outside the roles CRUD does not pay the correlated count subquery."""
        await role_factory(name="uncounted_role")
        session.expunge_all()

        before = count_statements()
        with _captured_statements(session) as statements:
            roles = (await session.scalars(select(Role).where(Role.name == "uncounted_role"))).all()
        assert count_statements() - before <= PLAIN_ROLE_LOAD_MAX_STATEMENTS

        assert statements
        assert not any(USER_COUNT_SQL in stmt.lower() for stmt in statements)
        assert all("user_count" in inspect(role).unloaded for role in roles)

    async def test_crud_roles_get_exposes_user_count_without_extra_query(
        self,
        role_factory: RoleFactory,
        user_factory: UserFactory,
        admin_context: UserCtx,
        session: KwikAsyncSession,
        count_statements: Callable[[], int],
    ) -> None:
        """crud_roles.get loads user_count inline so serialization adds no query."""
        role = await role_factory(name="counted_role")
        user = await user_factory(name="counteduser")
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        session.expunge_all()

        loaded = await crud_roles.get(entity_id=role.id, context=admin_context)
        assert loaded is not None
        before = count_statements()
        assert loaded.user_count == ONE_HOLDER
        assert count_statements() - before == NO_STATEMENTS

    async def test_crud_roles_get_multi_exposes_user_count_without_extra_queries(
        self,
        role_factory: RoleFactory,
        admin_context: UserCtx,
        session: KwikAsyncSession,
        count_statements: Callable[[], int],
    ) -> None:
        """crud_roles.get_multi loads user_count inline for every returned role."""
        for i in range(COUNTED_ROLES):
            await role_factory(name=f"counted_multi_{i}")
        session.expunge_all()

        _, roles = await crud_roles.get_multi(context=admin_context)
        before = count_statements()
        counts = [role.user_count for role in roles]
        assert count_statements() - before == NO_STATEMENTS

        assert all(count >= 0 for count in counts)


class TestFreshUserCount:
    """Every read that returns roles gives their current user count, whatever the session held, in one statement."""

    async def test_role_reads_return_the_current_user_count(
        self,
        user_factory: UserFactory,
        permission_factory: PermissionFactory,
        admin_context: UserCtx,
        count_statements: Callable[[], int],
    ) -> None:
        """
        A role the session holds with a count loaded reads back with the current count after a direct assignment.

        Each read gives the count in the statements it already takes, and leaves the collections the role has loaded
        as they were.
        """
        session = admin_context.session
        role = await crud_roles.create(obj_in=RoleDefinition(name="fresh_count", is_active=True), context=admin_context)
        assert role.user_count == 0
        permission = await permission_factory(name="docs:count")
        other_permission = await permission_factory(name="docs:other")
        await crud_roles.assign_permission(role=role, permission=permission, context=admin_context)
        await session.refresh(role, ["permissions"])  # a loaded collection the reads must leave alone
        holders = 0

        async def assign_directly() -> User:
            nonlocal holders
            holders += 1
            user = await user_factory(name=f"countuser{holders}")
            session.add(UserRole(user_id=user.id, role_id=role.id, creator_user_id=admin_context.user.id))
            await session.flush()
            return user

        await assign_directly()
        before = count_statements()
        assert await crud_roles.get(entity_id=role.id, context=admin_context) is role
        assert count_statements() - before == ONE_STATEMENT
        assert role.user_count == holders

        await assign_directly()
        before = count_statements()
        assert await crud_roles.get_by_name(name="fresh_count", context=admin_context) is role
        assert count_statements() - before == ONE_STATEMENT
        assert role.user_count == holders

        await assign_directly()
        before = count_statements()
        _, page = await crud_roles.get_multi(name="fresh_count", context=admin_context)
        assert count_statements() - before == PAGE_STATEMENTS
        assert [(r.id, r.user_count) for r in page] == [(role.id, holders)]

        await assign_directly()
        found = await crud_roles.create_if_not_exist(
            obj_in=RoleDefinition(name="fresh_count", is_active=True),
            filters={"name": "fresh_count"},
            context=admin_context,
        )
        assert (found.id, found.user_count) == (role.id, holders)

        await assign_directly()
        before = count_statements()
        assigned = await crud_permissions.get_roles_assigned_to(permission=permission, context=admin_context)
        assert count_statements() - before == ONE_STATEMENT
        assert [(r.id, r.user_count) for r in assigned] == [(role.id, holders)]

        await assign_directly()
        before = count_statements()
        assignable = await crud_permissions.get_roles_assignable_to(permission=other_permission, context=admin_context)
        assert count_statements() - before == ONE_STATEMENT
        assert next(r for r in assignable if r.id == role.id).user_count == holders

        user = await assign_directly()
        before = count_statements()
        held = await crud_users.get_roles(user=user, context=admin_context)
        assert count_statements() - before == ONE_STATEMENT
        assert RoleProfile.model_validate(held[0]).user_count == holders

        assert "permissions" not in inspect(role).unloaded
        assert [p.name for p in role.permissions] == ["docs:count"]

    async def test_role_reads_list_each_object_once_with_duplicate_links(
        self,
        user_factory: UserFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """Two link rows for the same pair do not return an object twice."""
        session = admin_context.session
        role = await role_factory(name="doubled_role", permissions=["docs:double"])
        permission = role.permissions[0]
        user = await user_factory(name="doubleduser")
        session.add_all(
            [UserRole(user_id=user.id, role_id=role.id, creator_user_id=admin_context.user.id) for _ in range(2)]
        )
        session.add(RolePermission(role_id=role.id, permission_id=permission.id, creator_user_id=admin_context.user.id))
        await session.flush()

        assert [u.id for u in await crud_roles.get_users_with(role=role, context=admin_context)] == [user.id]
        assert [p.id for p in await crud_roles.get_permissions_assigned_to(role=role, context=admin_context)] == [
            permission.id
        ]
        assert [
            r.id for r in await crud_permissions.get_roles_assigned_to(permission=permission, context=admin_context)
        ] == [role.id]
