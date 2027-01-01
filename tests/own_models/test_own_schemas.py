"""
kwik's routes with the schemas of an application, which take and show its columns and relationships.

They need the suite with `KWIK_TEST_MODELS=own`, and are left out without it.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import insert, select, update
from sqlalchemy.orm import selectinload

from kwik.api import PermissionSchemas, RoleSchemas, UserSchemas, build_api_router
from kwik.api.endpoints.roles import update_role
from kwik.core.enum import Permissions
from kwik.crud import Context, CRUDPermissions, CRUDRoles, CRUDUsers, crud_roles
from kwik.crud._values import names_of
from kwik.schemas import (
    Given,
    PermissionDefinition,
    PermissionProfile,
    PermissionUpdate,
    RoleDefinition,
    RoleProfile,
    RoleUpdate,
    UserProfile,
    UserProfileUpdate,
    UserRegistration,
    UserSelfUpdate,
)
from kwik.testing import Scenario, captured_statements, using
from tests import app_models
from tests.app_models import OWN_MODELS, Permission, Role, User
from tests.support import serving

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from kwik.crud import UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient, KwikClient
    from kwik.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory

pytestmark = pytest.mark.skipif(not OWN_MODELS, reason="needs KWIK_TEST_MODELS=own")

API = "/api/v1"
DEFAULT = "none"
COMPANY = "Bakery"
OTHER_COMPANY = "Mill"
LABEL = "night shift"
PASSWORD = "correct horse battery"
SOMEBODY = {"name": "Anna", "surname": "Rossi", "email": "anna@example.com", "password": PASSWORD}
# The department, or the rows of the other table, in the profile of a row.
RELATED = {"users": "department", "roles": "permissions", "permissions": "roles"}


class DepartmentProfile(BaseModel):
    """A relationship in the profile of a user."""

    model_config = ConfigDict(from_attributes=True)
    name: str


class AppRegistration(UserRegistration):
    """The registration of the application."""

    company: str


class AppUpdate(UserProfileUpdate):
    """What an administrator changes."""

    company: Given[str] = None
    works_in_id: int | None = None


class AppSelfUpdate(UserSelfUpdate):
    """What somebody changes about themselves: not the department."""

    company: Given[str] = None


class AppProfile(UserProfile):
    """The profile of a user with a column and a relationship."""

    company: str
    department: DepartmentProfile | None


class AppRole(RoleDefinition):
    """A new role."""

    label: str | None = DEFAULT


class AppRoleUpdate(RoleUpdate):
    """A change of a role."""

    label: Given[str] = None


class AppRoleProfile(RoleProfile):
    """The profile of a role with a column and a relationship."""

    label: str
    permissions: list[PermissionProfile]


class AppPermission(PermissionDefinition):
    """A new permission."""

    label: str = DEFAULT


class AppPermissionUpdate(PermissionUpdate):
    """A change of a permission, which may leave the name as it is."""

    name: Given[str] = None
    label: Given[str] = None


class RoleOfAPermission(BaseModel):
    """A relationship in the profile of a permission."""

    model_config = ConfigDict(from_attributes=True)
    name: str


class AppPermissionProfile(PermissionProfile):
    """The profile of a permission with a column and a relationship."""

    label: str
    roles: list[RoleOfAPermission]


@pytest.fixture
def _with_relationships() -> Generator[None]:
    """Let the CRUD objects load what the profiles show."""
    account: Any = User

    class AppUsers(CRUDUsers):
        select_options: ClassVar[Any] = (selectinload(account.department),)

    class AppRoles(CRUDRoles):
        select_options: ClassVar[Any] = (selectinload(Role.permissions),)

    class AppPermissions(CRUDPermissions):
        select_options: ClassVar[Any] = (selectinload(Permission.roles),)

    with using(crud_users=AppUsers(), crud_roles=AppRoles(), crud_permissions=AppPermissions()):
        yield


@pytest.fixture
async def app_client(
    _with_relationships: None, settings: BaseKwikSettings, session: KwikAsyncSession
) -> AsyncGenerator[IdentityAwareTestClient]:
    """Return a client of an application that gives kwik all of its schemas."""
    router = build_api_router(
        user_schemas=UserSchemas(
            registration=AppRegistration, update=AppUpdate, self_update=AppSelfUpdate, profile=AppProfile
        ),
        role_schemas=RoleSchemas(definition=AppRole, update=AppRoleUpdate, profile=AppRoleProfile),
        permission_schemas=PermissionSchemas(
            definition=AppPermission, update=AppPermissionUpdate, profile=AppPermissionProfile
        ),
    )
    async with serving(router, settings, session) as client:
        yield client


@pytest.fixture
async def ovens_id(session: KwikAsyncSession) -> int:
    """Return the id of a department."""
    department: Any = vars(app_models)["Department"]
    found = await session.scalar(insert(department).values(name="ovens").returning(department.id))
    assert found is not None
    return found


def test_the_columns_that_the_application_has_added() -> None:
    """Those of kwik are not among them, and no other attribute is."""
    assert names_of(User).added == {"company", "works_in_id"}
    assert names_of(Role).added == names_of(Permission).added == {"label"}
    assert names_of(User).writable - names_of(User).added == {"name", "surname", "email", "is_active"}


class TestAUser:
    """A column and a relationship of the application in the routes of users."""

    async def test_a_column_goes_in_and_comes_back(
        self, app_client: IdentityAwareTestClient, admin_user: User, session: KwikAsyncSession, ovens_id: int
    ) -> None:
        """With a registration, and with the update of an administrator, in which a null alone is one."""
        made = await app_client.post_as(admin_user, f"{API}/users/", json=SOMEBODY | {"company": COMPANY})
        assert made.status_code == HTTPStatus.OK, made.text
        assert (made.json()["company"], made.json()["department"]) == (COMPANY, None)
        path = f"{API}/users/{made.json()['id']}"

        for body, company, department in (
            ({"company": OTHER_COMPANY, "works_in_id": ovens_id}, OTHER_COMPANY, {"name": "ovens"}),
            ({"works_in_id": None}, OTHER_COMPANY, None),
        ):
            changed = await app_client.put_as(admin_user, path, json=body)
            assert changed.status_code == HTTPStatus.OK, changed.text
            assert (changed.json()["company"], changed.json()["department"]) == (company, department)
            session.expunge_all()
            assert (await app_client.get_as(admin_user, path)).json() == changed.json()

        missing = await app_client.post_as(admin_user, f"{API}/users/", json=SOMEBODY)
        assert missing.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_somebody_changes_what_their_schema_has(
        self, app_client: IdentityAwareTestClient, user_factory: UserFactory, session: KwikAsyncSession, ovens_id: int
    ) -> None:
        """A field of the application alone is an update. One that only an administrator has is not written."""
        user: Any = await user_factory(name="Anna")
        path = f"{API}/users/me"

        changed = await app_client.put_as(user, path, json={"company": COMPANY, "works_in_id": ovens_id})
        assert changed.status_code == HTTPStatus.OK, changed.text
        assert (changed.json()["company"], changed.json()["department"]) == (COMPANY, None)
        await session.refresh(user)
        assert (user.company, user.works_in_id, user.name) == (COMPANY, None, "Anna")
        refused = await app_client.put_as(user, path, json={"works_in_id": ovens_id})
        assert refused.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_somebody_may_take_a_value_away(
        self, settings: BaseKwikSettings, session: KwikAsyncSession, user_factory: UserFactory, ovens_id: int
    ) -> None:
        """A null alone, in a self update that has the field."""

        class Leaving(UserSelfUpdate):
            works_in_id: int | None = None

        user: Any = await user_factory(name="Anna")
        user.works_in_id = ovens_id
        await session.flush()
        router = build_api_router(user_schemas=UserSchemas(self_update=Leaving, update=AppUpdate))

        async with serving(router, settings, session) as client:
            response = await client.put_as(user, f"{API}/users/me", json={"works_in_id": None})

        assert response.status_code == HTTPStatus.OK, response.text
        await session.refresh(user)
        assert user.works_in_id is None

    async def test_an_override_reads_what_the_self_update_does_not_have(
        self, settings: BaseKwikSettings, session: KwikAsyncSession, user_factory: UserFactory
    ) -> None:
        """It gets the schema for an update, whoever sends it."""
        seen = []

        class AppUsers(CRUDUsers):
            async def update(self, *, entity_id: int, obj_in: Any, context: Any) -> Any:  # noqa: ANN401
                seen.append((type(obj_in), obj_in.works_in_id, obj_in.model_fields_set))
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        user = await user_factory(name="Anna")
        with using(crud_users=AppUsers()):
            router = build_api_router(user_schemas=UserSchemas(self_update=AppSelfUpdate, update=AppUpdate))
            async with serving(router, settings, session) as client:
                response = await client.put_as(user, f"{API}/users/me", json={"company": COMPANY})

        assert response.status_code == HTTPStatus.OK, response.text
        assert seen == [(AppUpdate, None, {"company"})]


class TestRelationships:
    """A relationship in a profile is there in every answer, since the CRUD object in use loads it."""

    @pytest.fixture
    async def ids(  # noqa: PLR0913, PLR0917
        self,
        role_factory: RoleFactory,
        user_factory: UserFactory,
        admin_context: UserCtx,
        session: KwikAsyncSession,
        ovens_id: int,
        admin_user: User,
    ) -> dict[str, int]:
        """Return the ids of a user, of their role and of its permission, of which the session holds none."""
        role = await role_factory(name="bakers", permissions=["bread:bake"])
        await role_factory(name="millers", permissions=["grain:mill"])
        user: Any = await user_factory(name="baker", password=PASSWORD)
        other: Any = await user_factory(name="miller")
        user.works_in_id = other.works_in_id = ovens_id
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        (permission,) = await crud_roles.get_permissions_assigned_to(role=role, context=admin_context)
        found = {"user": user.id, "role": role.id, "permission": permission.id, "admin": admin_user.id}
        session.expunge_all()
        return found

    @pytest.mark.parametrize(
        ("path", "rows"),
        [
            ("/roles/{role}/users", "users"),
            ("/roles/{role}/available-users", "users"),
            ("/roles/{role}/permissions", "permissions"),
            ("/roles/{role}/available-permissions", "permissions"),
            ("/users/{user}/roles", "roles"),
            ("/users/{user}/permissions", "permissions"),
            ("/users/me/roles", "roles"),
            ("/users/me/permissions", "permissions"),
            ("/permissions/{permission}/roles", "roles"),
            ("/permissions/{permission}/available-roles", "roles"),
        ],
    )
    async def test_the_lists_whose_statement_is_another_one(  # noqa: PLR0913, PLR0917
        self,
        app_client: IdentityAwareTestClient,
        admin_user: User,
        session: KwikAsyncSession,
        ids: dict[str, int],
        path: str,
        rows: str,
    ) -> None:
        """Each row shows it, and one statement loads it for all of them."""
        names = {"users": "kwik_test_department", "roles": "roles_permissions", "permissions": "roles_permissions"}

        with captured_statements(session) as statements:
            response = await app_client.get_as(admin_user, API + path.format(**ids))

        assert response.status_code == HTTPStatus.OK, response.text
        answer = response.json()
        assert answer
        assert all(RELATED[rows] in row for row in answer)
        assert any(row[RELATED[rows]] for row in answer)
        # The last one is that for the relationship, and the one before has the rows.
        assert names[rows] in statements[-1]
        assert f"FROM {rows}" in statements[-2]

    async def test_every_other_answer_with_a_profile(
        self,
        app_client: IdentityAwareTestClient,
        admin_user: User,
        admin_context: UserCtx,
        session: KwikAsyncSession,
        ids: dict[str, int],
    ) -> None:
        """Also after a write, with nothing in the session that an earlier request has loaded."""
        # So that the administrator may change somebody who has the role.
        role = await session.get_one(Role, ids["role"])
        await crud_roles.assign_user(role=role, user=admin_user, context=admin_context)
        new = "another horse battery"
        requests = [
            ("GET", "/users/", None, "users"),
            ("GET", "/users/me", None, "users"),
            ("PUT", "/users/me", {"company": COMPANY}, "users"),
            ("POST", "/login/test-token", None, "users"),
            ("GET", "/users/{user}", None, "users"),
            ("PUT", "/users/{user}", {"name": "Bea"}, "users"),
            ("PUT", "/users/{user}/password", {"old_password": PASSWORD, "new_password": new}, "users"),
            ("PUT", "/users/{user}/reset-password", {"new_password": PASSWORD}, "users"),
            ("GET", "/roles/", None, "roles"),
            ("POST", "/roles/", {"name": "sellers", "is_active": True, "label": LABEL}, "roles"),
            ("GET", "/roles/{role}", None, "roles"),
            ("PUT", "/roles/{role}", {"label": LABEL}, "roles"),
            ("POST", "/roles/{role}/users", {"user_id": ids["admin"]}, "roles"),
            ("DELETE", "/roles/{role}/users/{admin}", None, "roles"),
            ("DELETE", "/roles/{role}/permissions/{permission}", None, "roles"),
            ("POST", "/roles/{role}/permissions", {"permission_id": ids["permission"]}, "roles"),
            ("GET", "/permissions/", None, "permissions"),
            ("POST", "/permissions/", {"name": "bread:sell", "label": LABEL}, "permissions"),
            ("GET", "/permissions/{permission}", None, "permissions"),
            ("PUT", "/permissions/{permission}", {"label": LABEL}, "permissions"),
            ("DELETE", "/permissions/{permission}/roles", None, "permissions"),
            ("DELETE", "/permissions/{permission}", None, "permissions"),
            ("DELETE", "/roles/{role}/permissions", None, "roles"),
            ("DELETE", "/roles/{role}/users", None, "roles"),
            ("DELETE", "/roles/{role}", None, "roles"),
        ]
        token = {"Authorization": f"Bearer {await app_client.token_for(admin_user)}"}
        for method, path, body, rows in requests:
            session.expunge_all()
            response = await app_client._client.request(method, API + path.format(**ids), json=body, headers=token)
            assert response.status_code == HTTPStatus.OK, (method, path, response.text)
            answer = response.json()
            for row in answer.get("data", [answer]):
                assert RELATED[rows] in row, (method, path)


class TestAColumnOfARoleOrAPermission:
    """It takes what a change of the permissions of a role takes, since it may decide about what somebody may do."""

    NEEDED: ClassVar = {"detail": "label: this needs role_update and permission_update"}

    @pytest.fixture
    async def helper(self, session: KwikAsyncSession, admin_user: User) -> User:
        """Return somebody with every right over roles, and over permissions but for the one to change them."""
        rights = [
            Permissions.role_create,
            Permissions.role_update,
            Permissions.permission_create,
        ]
        scenario = Scenario().with_role("helpers", permissions=rights).with_user(name="helper", roles=["helpers"])
        return (await scenario.build(session=session, admin_user=admin_user)).users["helper"]

    @pytest.fixture
    async def keeper(self, session: KwikAsyncSession, admin_user: User) -> User:
        """Return somebody who may change permissions, and not roles."""
        rights = [Permissions.permission_create, Permissions.permission_update]
        scenario = Scenario().with_role("keepers", permissions=rights).with_user(name="keeper", roles=["keepers"])
        return (await scenario.build(session=session, admin_user=admin_user)).users["keeper"]

    async def test_a_new_role_or_permission(
        self, app_client: IdentityAwareTestClient, helper: User, admin_user: User
    ) -> None:
        """What counts is what was sent: a default of the schema needs nothing more."""
        for path, body in (
            (f"{API}/roles/", {"name": "bakers", "is_active": True}),
            (f"{API}/permissions/", {"name": "bread:bake"}),
        ):
            refused = await app_client.post_as(helper, path, json=body | {"label": LABEL})
            assert (refused.status_code, refused.json()) == (HTTPStatus.FORBIDDEN, self.NEEDED)
            without = await app_client.post_as(helper, path, json=body)
            assert (without.status_code, without.json()["label"]) == (HTTPStatus.OK, DEFAULT)
            other = body | {"name": "other", "label": LABEL}
            made = await app_client.post_as(admin_user, path, json=other)
            assert (made.status_code, made.json()["label"]) == (HTTPStatus.OK, LABEL)

    async def test_a_change_of_a_role(
        self,
        app_client: IdentityAwareTestClient,
        helper: User,
        admin_user: User,
        role_factory: RoleFactory,
        session: KwikAsyncSession,
    ) -> None:
        """Nothing of a refused update is written, and one without the column works as before."""
        role: Any = await role_factory(name="bakers")
        path = f"{API}/roles/{role.id}"

        # The name is the one that the role has, and is taken out on the way.
        refused = await app_client.put_as(helper, path, json={"name": "bakers", "is_active": False, "label": LABEL})
        assert (refused.status_code, refused.json()) == (HTTPStatus.FORBIDDEN, self.NEEDED)
        await session.refresh(role)
        assert (role.is_active, role.label) == (True, DEFAULT)

        assert (await app_client.put_as(helper, path, json={"name": "millers"})).status_code == HTTPStatus.OK
        changed = await app_client.put_as(admin_user, path, json={"name": "millers", "label": LABEL})
        assert (changed.status_code, changed.json()["label"]) == (HTTPStatus.OK, LABEL)

    async def test_a_change_of_a_permission(
        self,
        app_client: IdentityAwareTestClient,
        keeper: User,
        admin_user: User,
        permission_factory: PermissionFactory,
    ) -> None:
        """An update that leaves the name out changes no name, and so asks for nothing because of it."""
        permission = await permission_factory(name="bread:bake")
        path = f"{API}/permissions/{permission.id}"

        refused = await app_client.put_as(keeper, path, json={"name": "bread:bake", "label": LABEL})
        assert (refused.status_code, refused.json()) == (HTTPStatus.FORBIDDEN, self.NEEDED)
        assert (await app_client.put_as(keeper, path, json={"name": "bread:bake"})).status_code == HTTPStatus.OK
        changed = await app_client.put_as(admin_user, path, json={"label": LABEL})
        assert changed.status_code == HTTPStatus.OK, changed.text
        assert (changed.json()["name"], changed.json()["label"]) == ("bread:bake", LABEL)

    async def test_what_is_sent_back_unchanged(  # noqa: PLR0913, PLR0917
        self,
        app_client: IdentityAwareTestClient,
        helper: User,
        keeper: User,
        role_factory: RoleFactory,
        permission_factory: PermissionFactory,
        session: KwikAsyncSession,
    ) -> None:
        """A form that sends all of what it was shown needs no more than the permission of the route."""
        role, permission = await role_factory(name="bakers"), await permission_factory(name="bread:bake")
        for user, path, body in (
            (helper, f"{API}/roles/{role.id}", {"name": "bakers", "is_active": True}),
            (keeper, f"{API}/permissions/{permission.id}", {"name": "bread:bake"}),
        ):
            sent = await app_client.put_as(user, path, json=body | {"label": DEFAULT})
            assert (sent.status_code, sent.json().get("label")) == (HTTPStatus.OK, DEFAULT), sent.text
            refused = await app_client.put_as(user, path, json=body | {"label": LABEL})
            assert (refused.status_code, refused.json()) == (HTTPStatus.FORBIDDEN, self.NEEDED)

        changed = {"name": "millers", "is_active": False, "label": DEFAULT}
        path = f"{API}/roles/{role.id}"
        assert (await app_client.put_as(helper, path, json=changed)).status_code == HTTPStatus.OK
        await session.refresh(role)
        assert (role.name, role.is_active) == ("millers", False)

    @pytest.mark.parametrize(("by", "stays"), [("helper", LABEL), ("admin", DEFAULT)])
    async def test_what_somebody_else_changes_meanwhile(
        self, concurrent_client: KwikClient, admin_user: User, settings: BaseKwikSettings, by: str, stays: str
    ) -> None:
        """The old value is not put back by somebody who may not set it; whoever may has sent it to be written."""
        sessions = concurrent_client.app.state.SessionLocal
        group: Any = Role

        class LocksTheRow(CRUDRoles):
            """Its `update` waits for whoever has the row, and reads it again then."""

            async def update(self, *, entity_id: int, obj_in: RoleUpdate, context: UserCtx) -> Role:
                async with sessions.begin() as other:
                    await other.execute(update(Role).where(Role.id == entity_id).values(label=LABEL))
                await context.session.get(Role, entity_id, populate_existing=True, with_for_update=True)
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        async with sessions.begin() as session:
            scenario = Scenario().with_role("bakers").with_role("helpers", permissions=[Permissions.role_update])
            built = await scenario.with_user(name="helper", roles=["helpers"]).build(
                session=session, admin_user=admin_user
            )
            role_id, user = built.roles["bakers"].id, built.users["helper"] if by == "helper" else admin_user

        with using(crud_roles=LocksTheRow()):
            async with sessions.begin() as session:
                await update_role(
                    role_id=role_id,
                    role_in=AppRoleUpdate(name="millers", label=DEFAULT),
                    context=Context(session=session, user=user),
                    settings=settings,
                )

        async with sessions() as session:
            row = (await session.execute(select(group.name, group.label).where(group.id == role_id))).one()
        assert tuple(row) == ("millers", stays)
