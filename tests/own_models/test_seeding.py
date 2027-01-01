"""
kwik's seeds and test data for an application with columns of its own, one of which has no default.

Each application runs in a process of its own, with an empty database, since its classes belong to the process. So the
tests run with both sets of models.
"""

import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.testing.inner_run import OUTER_POSTGRES

if TYPE_CHECKING:
    from tests.own_models.conftest import Application

FIXTURES_PAGE = Path(__file__).resolve().parents[2] / "docs" / "handbook" / "docs" / "testing-fixtures.md"
EXAMPLES_HEADING = "{#user-columns}"
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```", re.MULTILINE | re.DOTALL)

MODELS = """
from dataclasses import dataclass

from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from kwik.models import Base, PermissionColumns, RoleColumns, UserColumns
from kwik.models.plain import ApiKey


@dataclass
class Badge:
    colour: str


class BadgeType(TypeDecorator):
    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        assert value is None or type(value) is Badge, value
        return None if value is None else value.colour

    def process_result_value(self, value, dialect):
        return None if value is None else Badge(value)


class Department(Base):
    __tablename__ = "departments"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


class User(UserColumns, Base):
    __tablename__ = "users"

    company: Mapped[str]
    badge: Mapped[Badge | None] = mapped_column(BadgeType)
    works_in_id: Mapped[int | None] = mapped_column(ForeignKey(Department.id))
    staff_number: Mapped[str | None] = mapped_column(unique=True)


class Role(RoleColumns, Base):
    __tablename__ = "roles"

    level: Mapped[int] = mapped_column(server_default="0")


class Permission(PermissionColumns, Base):
    __tablename__ = "permissions"

    area: Mapped[str] = mapped_column(server_default="none")
"""

PLUGIN = f"""
import os

import pytest

from myapp.models import Badge

pytest_plugins = ("kwik.testing.fixtures",)

{OUTER_POSTGRES}
"""

CONFTEST = f"""{PLUGIN}

@pytest.fixture(scope="session")
def kwik_user_columns():
    return {{"company": "Example", "badge": Badge("green")}}
"""

SEEDED_AND_MADE = """
from kwik.crud import CRUDUsers
from kwik.testing import Scenario, using
from myapp.models import Badge

GREEN = Badge("green")


async def test_the_seeded_users(admin_user, regular_user):
    assert (admin_user.company, admin_user.badge) == ("Example", GREEN)
    assert (regular_user.company, regular_user.badge) == ("Example", GREEN)


async def test_the_factory_of_users(user_factory):
    plain = await user_factory(name="anna")
    own = await user_factory(name="ben", company="Bakery")

    assert (plain.company, plain.badge) == ("Example", GREEN)
    assert (own.company, own.badge) == ("Bakery", GREEN)


async def test_an_override_of_create_sees_them(user_factory):
    badge, seen = Badge("red"), []

    class Users(CRUDUsers):
        async def create(self, *, obj_in, context):
            seen.extend([obj_in.company, obj_in.badge, obj_in.model_dump()["badge"]])
            return await super().create(obj_in=obj_in, context=context)

    with using(crud_users=Users()):
        user = await user_factory(badge=badge)

    assert seen[0] == "Example"
    assert seen[1] is badge and seen[2] is badge
    assert user.badge == badge


async def test_the_factories_of_roles_and_permissions(role_factory, permission_factory):
    role = await role_factory(name="bakers", level=3, permissions=["bread:bake"])
    permission = await permission_factory(name="bread:sell", area="shop")

    assert (role.level, permission.area) == (3, "shop")
    # What is made on the way has the default.
    assert [each.area for each in role.permissions] == ["none"]


async def test_a_scenario(session, admin_user):
    scenario = await (
        Scenario()
        .with_user(name="anna")
        .with_user(name="ben", columns={"company": "Mill"})
        .with_admin_user(name="eva")
        .build(session=session, admin_user=admin_user)
    )

    found = {name: (user.company, user.badge) for name, user in scenario.users.items()}
    assert found == {"anna": ("Example", GREEN), "ben": ("Mill", GREEN), "eva": ("Example", GREEN)}
"""

USERS_OVERRIDDEN = """
import pytest

from kwik.testing import Scenario


@pytest.fixture(scope="session")
def admin_user():
    return None


@pytest.fixture(scope="session")
def regular_user():
    return None


async def company_of_a_scenario(session):
    scenario = await Scenario().with_user(name="solo").build(session=session)
    return scenario.users["solo"].company


async def test_with_a_session(session):
    assert await company_of_a_scenario(session) == "Example"


async def test_with_a_concurrent_client(concurrent_client):
    async with concurrent_client.app.state.SessionLocal.begin() as session:
        assert await company_of_a_scenario(session) == "Example"
"""

SESSIONS_OF_ITS_OWN = """
import pytest

from kwik.testing import Scenario
from kwik.testing.fixtures import rolled_back_session


@pytest.fixture
async def session(engine, kwik_schema, kwik_user_columns):
    async with rolled_back_session(engine) as session:
        yield session


async def company_of_a_scenario(session):
    scenario = await Scenario().with_user(name="solo").build(session=session)
    return scenario.users["solo"].company


async def test_with_an_override_of_session(session):
    assert await company_of_a_scenario(session) == "Example"


@pytest.mark.usefixtures("kwik_user_columns")
async def test_with_a_session_of_its_own(engine, kwik_schema):
    async with rolled_back_session(engine) as session:
        assert await company_of_a_scenario(session) == "Example"
"""

A_DIRECTORY = """
import pytest


@pytest.fixture(scope="session")
def kwik_user_columns():
    return {{"company": "{company}"}}
"""

IN_A_DIRECTORY = """
from kwik.testing import Scenario


async def test_the_company_of_the_directory(session):
    scenario = await Scenario().with_user(name="anna").build(session=session)

    assert scenario.users["anna"].company == "{company}"
"""

LATER = """
import pytest
from sqlalchemy.exc import IntegrityError

from kwik.testing import Scenario
from kwik.testing.fixtures import rolled_back_session


@pytest.fixture(scope="module")
async def early(engine, kwik_schema):
    # Set up for the first test of this module, after the tests of the one before it.
    async with rolled_back_session(engine) as session:
        with pytest.raises(IntegrityError, match='null value in column "company"'):
            await Scenario().with_user(name="late").build(session=session)


def test_after_them(early):
    pass
"""

NO_DATABASE = """
import os

import pytest

import myapp.models

pytest_plugins = ("kwik.testing.fixtures",)


@pytest.fixture(scope="session")
def postgres():
    raise AssertionError("a container was asked for")


@pytest.fixture(scope="session")
async def kwik_user_columns(engine, kwik_schema):
    return {"company": "Example"}
"""

WITHOUT_THE_DATABASE = """
def test_a_function():
    pass


async def test_a_coroutine():
    pass
"""

THE_DEPARTMENT = """
from sqlalchemy import select

from myapp.models import Department


async def test_everybody_works_there(session, admin_user, regular_user, user_factory):
    made = await user_factory(name="anna")

    works_in_id = (await session.scalars(select(Department.id))).one()
    assert {user.works_in_id for user in (admin_user, regular_user, made)} == {works_in_id}
"""

# The fixture that an application with a column of unique values has beside the override of the page.
FIRST_NUMBER = """

@pytest.fixture(scope="session")
def kwik_user_columns():
    return {"company": "Example", "staff_number": "1"}
"""

EACH_HAS_A_NUMBER = """
from kwik.testing import Scenario


async def test_everybody_has_a_number_of_their_own(session, admin_user, regular_user, user_factory):
    anna = await user_factory(name="anna", staff_number="3")
    scenario = await Scenario().with_user(name="ben", columns={"staff_number": "4"}).build(session=session)

    users = (admin_user, regular_user, anna, scenario.users["ben"])
    assert [user.staff_number for user in users] == ["1", "2", "3", "4"]
    assert regular_user.company == "Example"
"""

SEEDS = """
from functools import partial

from fastapi import APIRouter
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from kwik import Kwik
from kwik.crud import Context, crud_users
from kwik.models import Base
from kwik.runner import AsyncRunner
from kwik.seed import register_first_administrator, seed_admin_user
from kwik.settings import BaseKwikSettings
from kwik.testing.seed import seed_regular_user
from myapp.models import User

settings = BaseKwikSettings()
runner = AsyncRunner(BaseKwikSettings)
EXAMPLE, MILL = {"company": "Example"}, {"company": "Mill"}


async def execute(statement):
    async with runner.transaction() as session:
        await session.execute(text(statement))


async def refused(column, **arguments):
    try:
        async with runner.transaction() as session:
            await seed_admin_user(session, settings, **arguments)
    except IntegrityError as error:
        assert f'null value in column "{column}"' in str(error.orig), error.orig
    else:
        raise AssertionError("nothing was refused")


async def companies():
    async with runner.transaction() as session:
        context = Context(session=session, user=None)
        _, users = await crud_users.get_multi(context=context)
        return {user.email: user.company for user in users}


async def start(columns):
    kwik_app = Kwik(settings=settings, api_router=APIRouter(), seed_db=partial(seed_admin_user, columns=columns))
    async with kwik_app.app.router.lifespan_context(kwik_app.app):
        pass


async def main():
    async with runner.transaction() as session:
        await (await session.connection()).run_sync(Base.metadata.create_all)

    await refused("company")
    await execute("ALTER TABLE roles ALTER COLUMN level DROP DEFAULT")
    await refused("level", columns=EXAMPLE)
    await execute("ALTER TABLE roles ALTER COLUMN level SET DEFAULT 0")

    async with runner.transaction() as session:
        first = await register_first_administrator(session, settings, columns=EXAMPLE)
        assert (first.email, first.company) == (settings.FIRST_SUPERUSER, "Example")
    await execute("TRUNCATE users CASCADE")

    await start(EXAMPLE)
    assert await companies() == {settings.FIRST_SUPERUSER: "Example"}
    # The account that is there keeps what it has.
    await start(MILL)
    async with runner.transaction() as session:
        admin = await seed_admin_user(session, settings, columns=MILL)
        assert admin.company == "Example"
        assert await register_first_administrator(session, settings, columns=MILL) is None
        for columns in (EXAMPLE, MILL):
            regular = await seed_regular_user(session=session, email="regular@example.com", columns=columns)
            assert regular.company == "Example"
    assert await companies() == {settings.FIRST_SUPERUSER: "Example", "regular@example.com": "Example"}


runner.run(main)
"""


@pytest.fixture
def application(empty_application: Application) -> Application:
    """Return an application with the models of `MODELS`."""
    empty_application.write("myapp/models.py", MODELS)
    return empty_application


def test_the_seeds_of_an_application(application: Application) -> None:
    """Without the values the database refuses the row and names the column. An account keeps what it has."""
    application.run(SEEDS)


def test_the_users_of_the_tests(application: Application) -> None:
    """The seeded ones, those of the factories and those of a scenario, also when both seeded users are overridden."""
    application.test(
        7, {"conftest.py": CONFTEST, "test_made.py": SEEDED_AND_MADE, "test_overridden.py": USERS_OVERRIDDEN}
    )


def test_a_scenario_with_a_session_that_does_not_ask_for_the_users(application: Application) -> None:
    """An override of `session` names `kwik_user_columns`, and a test with its own session asks for it by a mark."""
    application.test(2, {"conftest.py": CONFTEST, "test_sessions.py": SESSIONS_OF_ITS_OWN})


def test_a_scenario_has_the_values_of_its_directory(application: Application) -> None:
    """An override for some of the tests reaches their scenarios."""
    files = {"conftest.py": PLUGIN}
    for directory, company in (("one", "Bakery"), ("two", "Mill")):
        files[f"{directory}/conftest.py"] = A_DIRECTORY.format(company=company)
        files[f"{directory}/test_{directory}.py"] = IN_A_DIRECTORY.format(company=company)

    application.test(2, files)


def test_the_values_are_gone_after_the_test(application: Application) -> None:
    """A scenario of a fixture of a wider scope, set up after a test, has none of the values of that test."""
    files = {
        "conftest.py": CONFTEST,
        "test_first.py": IN_A_DIRECTORY.format(company="Example"),
        "test_later.py": LATER,
    }

    application.test(2, files)


def test_a_test_without_a_database_asks_for_no_container(application: Application) -> None:
    """Also when the fixture of the application needs one."""
    application.test(2, {"conftest.py": NO_DATABASE, "test_none.py": WITHOUT_THE_DATABASE})


@pytest.mark.skipif(not FIXTURES_PAGE.is_file(), reason="the handbook is not part of this distribution")
@pytest.mark.parametrize(
    ("example", "beside", "test_file"),
    [
        (0, "", IN_A_DIRECTORY.format(company="Example")),
        (1, "", THE_DEPARTMENT),
        (2, FIRST_NUMBER, EACH_HAS_A_NUMBER),
    ],
    ids=["values", "a row that is made first", "unique values"],
)
def test_the_fixtures_of_the_handbook(application: Application, example: int, beside: str, test_file: str) -> None:
    """The examples of the page run as they are."""
    section = FIXTURES_PAGE.read_text("utf-8").partition(EXAMPLES_HEADING)[2].partition("\n### ")[0]
    block = PYTHON_BLOCK.findall(section)[example]

    application.test(1, {"conftest.py": f"{PLUGIN}{beside}\n{block}", "test_example.py": test_file})
