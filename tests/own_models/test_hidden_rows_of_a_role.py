"""
Rows of an application that go with a role, some of which its class for roles hides, in the deletion of the role.

`CRUDRoles` leaves a role that the session holds as it is, with the hidden rows that it has loaded. None of them is
deleted unseen all the same.
"""

from typing import TYPE_CHECKING

from tests.testing.inner_run import OUTER_POSTGRES

if TYPE_CHECKING:
    from tests.own_models.conftest import Application

MODELS = """
from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from kwik.models import Base, RoleColumns
from kwik.models.plain import Permission, User


class Role(RoleColumns, Base):
    __tablename__ = "roles"

    notes: Mapped[list[Note]] = relationship(cascade="all, delete-orphan", lazy="raise", order_by="Note.id")


class Note(Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"))
    text: Mapped[str]
"""

CONFTEST = f"""
import os

import pytest

import myapp.models

pytest_plugins = ("kwik.testing.fixtures",)

{OUTER_POSTGRES}
"""

THE_DELETION = """
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload, with_loader_criteria

from myapp.models import Note, Role

from kwik.api import RoleSchemas, build_api_router
from kwik.applications import Kwik
from kwik.crud import CRUDRoles, CRUDUsers, crud_roles
from kwik.schemas import RoleProfile
from kwik.schemas.mixins import ORMMixin
from kwik.testing import using


class Roles(CRUDRoles):
    select_options = (selectinload(Role.notes), with_loader_criteria(Note, Note.text != "hidden"))


class Users(CRUDUsers):
    # Reads every role with its notes for the user who asks, and keeps them.
    async def get(self, **given):
        session = given["context"].session
        session.info["roles"] = list(await session.scalars(select(Role).options(selectinload(Role.notes))))
        return await super().get(**given)


class NoteProfile(ORMMixin):
    text: str


class AppRole(RoleProfile):
    notes: list[NoteProfile]


@pytest.fixture(scope="session")
def kwik_app(settings):
    return Kwik(settings=settings, api_router=build_api_router(role_schemas=RoleSchemas(profile=AppRole)))


async def a_role(session, role_factory, *texts):
    role_id = (await role_factory(name="bakers")).id
    session.add_all([Note(role_id=role_id, text=text) for text in texts])
    await session.flush()
    session.expunge_all()
    return role_id


@pytest.mark.parametrize("is_held", [False, True])
@pytest.mark.parametrize("by_http", [False, True])
async def test_a_hidden_note(identity_aware_client, session, admin_user, admin_context, role_factory, by_http, is_held):
    role_id = await a_role(session, role_factory, "shown", "hidden")
    users = Users() if is_held else CRUDUsers()

    with using(crud_roles=Roles(), crud_users=users):
        if by_http:
            answer = await identity_aware_client.delete_as(admin_user, f"/api/v1/roles/{role_id}")
            assert answer.status_code == 409, answer.text
        else:
            options = crud_roles.select_options
            await users.get(entity_id=admin_user.id, context=admin_context)
            with pytest.raises(IntegrityError):
                async with session.begin_nested():
                    await crud_roles.delete(entity_id=role_id, context=admin_context, options=options)

    assert list(await session.scalars(select(Note.text).order_by(Note.id))) == ["shown", "hidden"]
    assert await session.scalar(select(Role.id).where(Role.id == role_id)) == role_id


@pytest.mark.parametrize("is_held", [False, True])
async def test_the_answer(identity_aware_client, session, admin_user, role_factory, is_held):
    role_id = await a_role(session, role_factory, "one", "two")

    with using(crud_roles=Roles(), crud_users=Users() if is_held else CRUDUsers()):
        answer = await identity_aware_client.delete_as(admin_user, f"/api/v1/roles/{role_id}")

    assert answer.status_code == 200, answer.text
    assert [note["text"] for note in answer.json()["notes"]] == ["one", "two"]
    assert list(await session.scalars(select(Note.text))) == []
"""


def test_the_deletion_of_a_role_with_rows_of_the_application(empty_application: Application) -> None:
    """The database refuses it while a hidden row is there, and otherwise the answer shows what has gone with it."""
    empty_application.write("myapp/models.py", MODELS)

    empty_application.test(6, {"conftest.py": CONFTEST, "test_deletion.py": THE_DELETION})
