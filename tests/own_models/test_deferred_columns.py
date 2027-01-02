"""
A column of an application that its mapping defers, on a role and a permission, in kwik's routes.

The routes look a row up with its columns alone, which a deferred one is not among. Where a form sends such a column
back, they compare it with the row's all the same, and a method of the application gets the row with it.
"""

from typing import TYPE_CHECKING

from tests.testing.inner_run import OUTER_POSTGRES

if TYPE_CHECKING:
    from tests.own_models.conftest import Application

MODELS = """
from sqlalchemy.orm import Mapped, mapped_column

from kwik.models import Base, PermissionColumns, RoleColumns
from kwik.models.plain import User


class Role(RoleColumns, Base):
    __tablename__ = "roles"

    level: Mapped[str] = mapped_column(server_default="none", deferred=True)


class Permission(PermissionColumns, Base):
    __tablename__ = "permissions"

    level: Mapped[str] = mapped_column(server_default="none", deferred=True)
"""

CONFTEST = f"""
import os

import pytest

import myapp.models

pytest_plugins = ("kwik.testing.fixtures",)

{OUTER_POSTGRES}
"""

THE_FORM = """
import pytest
from sqlalchemy.orm import undefer

from myapp.models import Permission, Role

from kwik.api import PermissionSchemas, RoleSchemas, build_api_router
from kwik.applications import Kwik
from kwik.crud import CRUDPermissions, CRUDRoles
from kwik.schemas import PermissionProfile, PermissionUpdate, RoleProfile, RoleUpdate
from kwik.testing import Scenario, using


class Roles(CRUDRoles):
    select_options = (undefer(Role.level),)


class Permissions(CRUDPermissions):
    select_options = (undefer(Permission.level),)


class AppRoleUpdate(RoleUpdate):
    level: str | None = None


class AppRole(RoleProfile):
    level: str


class AppPermissionUpdate(PermissionUpdate):
    level: str | None = None


class AppPermission(PermissionProfile):
    level: str


@pytest.fixture(scope="session")
def kwik_app(settings):
    router = build_api_router(
        role_schemas=RoleSchemas(update=AppRoleUpdate, profile=AppRole),
        permission_schemas=PermissionSchemas(update=AppPermissionUpdate, profile=AppPermission),
    )
    return Kwik(settings=settings, api_router=router)


async def test_what_a_form_sends_back(identity_aware_client, session, admin_user, role_factory, permission_factory):
    scenario = (
        Scenario()
        .with_role("helpers", permissions=["role_update"])
        .with_role("keepers", permissions=["permission_update"])
        .with_user(name="helper", roles=["helpers"])
        .with_user(name="keeper", roles=["keepers"])
    )
    users = (await scenario.build(session=session, admin_user=admin_user)).users
    rows = {
        "roles": (users["helper"], await role_factory(name="bakers")),
        "permissions": (users["keeper"], await permission_factory(name="bread:bake")),
    }
    send = identity_aware_client.put_as
    with using(crud_roles=Roles(), crud_permissions=Permissions()):
        for table, (caller, row) in rows.items():
            path = f"/api/v1/{table}/{row.id}"
            same = await send(caller, path, json={"name": row.name, "level": "none"})
            assert (same.status_code, same.json().get("level")) == (200, "none"), same.text
            other = await send(caller, path, json={"name": row.name, "level": "top"})
            assert other.status_code == 403, other.text


class ReadingRoles(Roles):
    async def get_users_with(self, *, role, context):
        assert role.level == "none"
        return await super().get_users_with(role=role, context=context)


class ReadingPermissions(Permissions):
    async def get_roles_assignable_to(self, *, permission, context):
        assert permission.level == "none"
        return await super().get_roles_assignable_to(permission=permission, context=context)


async def test_what_a_method_gets(identity_aware_client, session, admin_user, role_factory, permission_factory):
    role_id, permission_id = (await role_factory(name="bakers")).id, (await permission_factory(name="bread:bake")).id
    session.expunge_all()
    with using(crud_roles=ReadingRoles(), crud_permissions=ReadingPermissions()):
        for path in (f"roles/{role_id}/users", f"permissions/{permission_id}/available-roles"):
            answer = await identity_aware_client.get_as(admin_user, f"/api/v1/{path}")
            assert answer.status_code == 200, answer.text
"""


def test_a_deferred_column_in_the_routes(empty_application: Application) -> None:
    """A caller who may not change it needs no more than for the rest, and is refused for another value."""
    empty_application.write("myapp/models.py", MODELS)

    empty_application.test(2, {"conftest.py": CONFTEST, "test_form.py": THE_FORM})
