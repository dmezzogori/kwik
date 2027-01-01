"""
The columns of an application that its own schemas declare: `create` and `update` of kwik's CRUD classes write them.

They need the suite with `KWIK_TEST_MODELS=own`, and are left out without it.
"""

from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ConfigDict
from sqlalchemy import insert

from kwik.crud import crud_permissions, crud_roles, crud_users
from kwik.schemas import (
    PermissionDefinition,
    PermissionUpdate,
    RoleDefinition,
    RoleUpdate,
    UserProfileUpdate,
    UserRegistration,
)
from kwik.security import verify_password
from tests import app_models
from tests.app_models import OWN_MODELS

if TYPE_CHECKING:
    from kwik.crud import UserCtx
    from kwik.database import KwikAsyncSession

pytestmark = pytest.mark.skipif(not OWN_MODELS, reason="needs KWIK_TEST_MODELS=own")

# What the database gives a row for the application's column, and what a schema brings.
DEFAULT = "none"
COMPANY = "Bakery"
OTHER_COMPANY = "Mill"
LABEL = "night shift"
PASSWORD = "testpassword123"
SOMEBODY = {"name": "Anna", "surname": "Rossi", "email": "anna@example.com", "password": PASSWORD}


class AppRegistration(UserRegistration):
    """The registration of an application."""

    company: str


class AppUpdate(UserProfileUpdate):
    """An update that may take somebody out of the department."""

    company: str | None = None
    works_in_id: int | None = None


async def test_a_user(session: KwikAsyncSession, admin_context: UserCtx) -> None:
    """A registration gives the column its value, an update changes it, and a null is a value too."""
    department: Any = vars(app_models)["Department"]
    ovens_id = await session.scalar(insert(department).values(name="ovens").returning(department.id))
    user: Any = await crud_users.create(obj_in=AppRegistration(**SOMEBODY, company=COMPANY), context=admin_context)
    assert (user.company, user.works_in_id, user.is_active) == (COMPANY, None, True)
    assert verify_password(PASSWORD, user.hashed_password)

    for body, company, works_in_id in (
        ({"company": OTHER_COMPANY, "works_in_id": ovens_id}, OTHER_COMPANY, ovens_id),
        ({"works_in_id": None}, OTHER_COMPANY, None),
    ):
        changes = AppUpdate.model_validate(body)
        user = await crud_users.update(entity_id=user.id, obj_in=changes, context=admin_context)
        assert (user.company, user.works_in_id, user.name) == (company, works_in_id, "Anna")


async def test_a_role_and_a_permission(admin_context: UserCtx) -> None:
    """As with a user."""

    class AppRole(RoleDefinition):
        label: str

    class AppRoleUpdate(RoleUpdate):
        label: str | None = None

    class AppPermission(PermissionDefinition):
        label: str

    class AppPermissionUpdate(PermissionUpdate):
        label: str

    role: Any = await crud_roles.create(
        obj_in=AppRole(name="bakers", is_active=True, label=LABEL), context=admin_context
    )
    permission: Any = await crud_permissions.create(
        obj_in=AppPermission(name="bread:bake", label=LABEL), context=admin_context
    )
    assert (role.label, permission.label) == (LABEL, LABEL)

    role = await crud_roles.update(entity_id=role.id, obj_in=AppRoleUpdate(label=COMPANY), context=admin_context)
    permission = await crud_permissions.update(
        entity_id=permission.id, obj_in=AppPermissionUpdate(name="bread:bake", label=COMPANY), context=admin_context
    )
    assert (role.label, permission.label) == (COMPANY, COMPANY)
    assert (role.name, permission.name) == ("bakers", "bread:bake")


async def test_a_column_that_no_schema_declares(admin_context: UserCtx) -> None:
    """An extra with its name is not written, in a creation nor in an update."""

    class OpenRegistration(UserRegistration):
        model_config = ConfigDict(extra="allow")

    class OpenUpdate(UserProfileUpdate):
        model_config = ConfigDict(extra="allow")

    class OpenRole(RoleDefinition):
        model_config = ConfigDict(extra="allow")

    registration = OpenRegistration.model_validate(SOMEBODY | {"company": COMPANY})
    user: Any = await crud_users.create(obj_in=registration, context=admin_context)
    assert user.company == DEFAULT

    changes = OpenUpdate.model_validate({"name": "Eva", "company": COMPANY})
    user = await crud_users.update(entity_id=user.id, obj_in=changes, context=admin_context)
    assert (user.name, user.company) == ("Eva", DEFAULT)

    definition = OpenRole.model_validate({"name": "bakers", "is_active": True, "label": LABEL})
    role: Any = await crud_roles.create(obj_in=definition, context=admin_context)
    assert role.label == DEFAULT
