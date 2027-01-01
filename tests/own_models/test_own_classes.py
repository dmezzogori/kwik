"""
kwik with the classes of an application, each with a column more: what comes back is the application's object.

They need the suite with `KWIK_TEST_MODELS=own`, and are left out without it.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from kwik.crud import Context, crud_api_keys, crud_permissions, crud_roles, crud_users
from kwik.dependencies import get_current_user, get_user_context
from kwik.dependencies.context import _get_user_context
from kwik.dependencies.users import _get_current_user
from kwik.exceptions import DuplicatedEntityError
from kwik.models._registry import declared
from kwik.schemas import RoleDefinition, UserRegistration
from tests import app_models
from tests.app_models import OWN_MODELS, ApiKey, Permission, Role, User

if TYPE_CHECKING:
    from kwik.crud import UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory

pytestmark = pytest.mark.skipif(not OWN_MODELS, reason="needs KWIK_TEST_MODELS=own")

# What the database gives a row for the application's column, and what a test sets.
DEFAULT = "none"
COMPANY = "Bakery"
PASSWORD = "testpassword123"


@pytest.fixture
async def baker(user_factory: UserFactory, session: KwikAsyncSession) -> Any:  # noqa: ANN401 - of a class that a type checker does not see
    """Return a user with a value in the application's column."""
    user: Any = await user_factory(name="baker", email="baker@example.com", password=PASSWORD)
    user.company = COMPANY
    await session.flush()
    return user


def test_kwik_has_noted_the_classes() -> None:
    """They have names of their own, which kwik does not go by."""
    assert [declared.User, declared.Role, declared.Permission, declared.ApiKey] == [User, Role, Permission, ApiKey]
    assert [each.__name__ for each in (User, Role, Permission, ApiKey)] == ["Account", "Group", "Right", "Key"]


def test_kwiks_crud_objects_have_the_classes() -> None:
    """Their `model` is the one of the application, though they are kwik's own objects."""
    assert [crud_users.model, crud_roles.model, crud_permissions.model] == [User, Role, Permission]


def test_the_public_dependencies_are_the_private_ones() -> None:
    """An override in `app.dependency_overrides` counts for both."""
    assert get_current_user is _get_current_user
    assert get_user_context is _get_user_context


async def test_a_login(baker: Any, admin_context: UserCtx) -> None:  # noqa: ANN401 - as above
    """The user that comes back is the application's."""
    user: Any = await crud_users.authenticate(email=baker.email, password=PASSWORD, context=admin_context)

    assert type(user) is User
    assert user.company == COMPANY


async def test_the_account_of_the_caller(
    identity_aware_client: IdentityAwareTestClient,
    baker: Any,  # noqa: ANN401 - as above
) -> None:
    """`GET /users/me` answers as with kwik's own class: the profile does not have the column."""
    response = await identity_aware_client.get_as(baker, "/api/v1/users/me")

    assert response.status_code == HTTPStatus.OK
    assert response.json()["email"] == baker.email
    assert "company" not in response.json()


async def test_a_new_user_and_a_refused_duplicate(admin_context: UserCtx) -> None:
    """A user that kwik writes has the default of the column, and a second one with the email is refused."""
    registration = UserRegistration(name="new", surname="user", email="new@example.com", password=PASSWORD)
    user: Any = await crud_users.create(obj_in=registration, context=admin_context)

    assert user.company == DEFAULT
    with pytest.raises(DuplicatedEntityError):
        await crud_users.create(obj_in=registration, context=admin_context)


async def test_a_role_of_a_user(
    baker: Any,  # noqa: ANN401 - as above
    role_factory: RoleFactory,
    permission_factory: PermissionFactory,
    session: KwikAsyncSession,
    admin_context: UserCtx,
) -> None:
    """An assignment counts, and the relationships lead to the application's classes."""
    permission: Any = await permission_factory(name="bread:bake")
    role: Any = await role_factory(name="bakers", permissions=[permission.name])
    assigned: Any = await crud_roles.assign_user(role=role, user=baker, context=admin_context)

    assert (type(assigned), assigned.label, assigned.user_count) == (Role, DEFAULT, 1)
    (held,) = await crud_users.get_permissions(user=baker, context=admin_context)
    assert (type(held), held.label) == (Permission, DEFAULT)
    (member,) = await crud_roles.get_users_with(role=role, context=admin_context)
    assert member.company == COMPANY
    statement = select(User).where(User.id == baker.id).options(selectinload(User.roles).selectinload(Role.permissions))
    loaded: Any = await session.scalar(statement.execution_options(populate_existing=True))
    assert [each.label for each in loaded.roles] == [DEFAULT]
    assert loaded.permissions == [permission]


async def test_a_refused_role(role_factory: RoleFactory, admin_context: UserCtx) -> None:
    """The unique name of the table counts for the application's class too."""
    role = await role_factory(name="bakers")

    with pytest.raises(DuplicatedEntityError):
        await crud_roles.create(obj_in=RoleDefinition(name=role.name, is_active=True), context=admin_context)


async def test_an_api_key(baker: Any, admin_context: UserCtx) -> None:  # noqa: ANN401 - as above
    """Its row is the application's, and so is the user of the key."""
    issued = await crud_api_keys.issue(name="till", user_id=baker.id, context=admin_context)
    key: Any = issued.api_key
    await admin_context.session.refresh(key)

    assert (type(key), key.note, key.user.company) == (ApiKey, DEFAULT, COMPANY)
    assert await crud_api_keys.keys_of(user_id=baker.id, context=admin_context) == [key]


async def test_an_api_key_with_the_column(baker: Any, admin_context: UserCtx) -> None:  # noqa: ANN401 - as above
    """`issue` writes what `columns` has for the column of the application."""
    issued = await crud_api_keys.issue(name="till", user_id=baker.id, context=admin_context, columns={"note": COMPANY})
    key: Any = issued.api_key
    await admin_context.session.refresh(key)

    assert (key.note, key.name, key.user_id) == (COMPANY, "till", baker.id)


async def test_an_api_key_without_a_value_that_its_column_needs(
    baker: Any,  # noqa: ANN401 - as above
    session: KwikAsyncSession,
    admin_context: UserCtx,
) -> None:
    """The error of the database comes through as it is, as for any model, and says of no key that it is there."""
    # The column of the application has no default then. The rollback of the test brings it back.
    await session.execute(text("ALTER TABLE api_keys ALTER COLUMN note DROP DEFAULT"))

    async with session.begin_nested():
        with pytest.raises(IntegrityError):
            await crud_api_keys.issue(name="till", user_id=baker.id, context=admin_context)
        await session.rollback()


async def test_a_relationship_of_the_application(baker: Any, session: KwikAsyncSession) -> None:  # noqa: ANN401 - as above
    """`Account.department` loads when it is asked for with the query."""
    department_model: Any = vars(app_models)["Department"]
    ovens_id = await session.scalar(insert(department_model).values(name="ovens").returning(department_model.id))
    baker.works_in_id = ovens_id
    await session.flush()

    context = Context(session=session, user=None)
    account: Any = vars(app_models)["Account"]
    statement = select(account).where(account.id == baker.id).options(selectinload(account.department))
    (user,) = await session.scalars(statement.execution_options(populate_existing=True))
    assert user.department.name == "ovens"
    assert await crud_users.get(entity_id=user.id, context=context) is user


async def test_a_select_of_the_class_has_no_condition(session: KwikAsyncSession) -> None:
    """The application's class is the one of the table, and no kind of kwik's: nothing tells its rows from others."""
    statement = select(User).compile(dialect=session.get_bind().dialect)
    plan = "\n".join(await session.scalars(text(f"EXPLAIN {statement}")))

    assert "Seq Scan on users" in plan
    assert "Filter" not in plan
    assert not select(User)._where_criteria
