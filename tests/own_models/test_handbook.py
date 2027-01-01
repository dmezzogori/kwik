"""
The examples of the handbook that declare or import the classes for kwik's tables, run as the pages have them.

Each application runs in a process of its own, with an empty database, since its classes belong to the process. So the
tests run with both sets of models.
"""

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.testing.inner_run import LIMIT_SECONDS

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.settings import BaseKwikSettings

HANDBOOK = Path(__file__).resolve().parents[2] / "docs" / "handbook" / "docs"
if not HANDBOOK.is_dir():
    pytest.skip("the handbook is not part of this distribution", allow_module_level=True)

# An example that is a whole file has its path in the first line.
FILE = re.compile(r"^```python\n(# (?P<path>[\w/]+\.py)\b.*?)^```", re.MULTILINE | re.DOTALL)
# An example that is a part of a file, and takes the rest from the text around it.
BLOCK = re.compile(r"^```python\n(.*?)^```", re.MULTILINE | re.DOTALL)

# What the two examples of a first administrator with a column need: models, and what the text around them has.
USER_WITH_A_COMPANY = """
from sqlalchemy.orm import Mapped

from kwik.models import Base, UserColumns
from kwik.models.plain import Permission, Role


class User(UserColumns, Base):
    __tablename__ = "users"

    company: Mapped[str]
"""

USER_OF_A_COMPANY_IN_A_TABLE = """
from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from kwik.models import Base, UserColumns
from kwik.models.plain import Permission, Role


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)


class User(UserColumns, Base):
    __tablename__ = "users"

    company_id: Mapped[int] = mapped_column(ForeignKey(Company.id))
"""

COMPANY_OF_THE_ROW = "SELECT c.name FROM users JOIN companies c ON c.id = company_id"

BEFORE_THE_PARTIAL = """
from fastapi import APIRouter
from kwik import Kwik
from kwik.seed import seed_admin_user
from kwik.settings import BaseKwikSettings
import myapp.models

settings = BaseKwikSettings()
api_router = APIRouter()
"""

BEFORE_THE_SEED = """
from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from kwik import Kwik
from kwik.seed import seed_admin_user
from kwik.settings import BaseKwikSettings
from myapp.models import Company

async def find_or_add_company(session, name):
    await session.execute(insert(Company).values(name=name).on_conflict_do_nothing(index_elements=["name"]))
    return (await session.scalars(select(Company).where(Company.name == name))).one()
"""

AFTER_THE_SEED = """
kwik_app = Kwik(settings=BaseKwikSettings(), api_router=APIRouter(), seed_db=seed)
"""

START_TWICE = """
import asyncio

from sqlalchemy import text
from kwik.models import Base
from kwik.runner import AsyncRunner

runner = AsyncRunner(BaseKwikSettings)

async def create():
    async with runner.transaction() as session:
        await (await session.connection()).run_sync(Base.metadata.create_all)

async def start():
    async with kwik_app.app.router.lifespan_context(kwik_app.app):
        pass

async def read(statement):
    async with runner.transaction() as session:
        return (await session.execute(text(statement))).all()

runner.run(create)
for _ in range(2):
    asyncio.run(start())
"""

SERVE = """
import asyncio
from contextlib import asynccontextmanager

from kwik.testing import KwikClient

@asynccontextmanager
async def serving(kwik_app):
    async with kwik_app.app.router.lifespan_context(kwik_app.app), KwikClient(kwik_app.app) as client:
        yield client

async def headers_of(client, email, password):
    answer = await client.post("/api/v1/login/access-token", data={"username": email, "password": password})
    assert answer.status_code == 200, answer.text
    return {"Authorization": "Bearer " + answer.json()["access_token"]}

"""

TRY_HOME = f"""{SERVE}
from main import kwik_app

async def main():
    async with serving(kwik_app) as client:
        headers = await headers_of(client, "ada@example.com", "correct horse battery")
        customer = {{"name": "Bakery", "email": "bakery@example.com"}}
        created = await client.post("/api/v1/customers/", json=customer, headers=headers)
        listed = await client.get("/api/v1/customers/?filter_key=name&value=Bakery", headers=headers)
        assert (created.status_code, listed.json()["total"]) == (200, 1), (created.text, listed.text)

asyncio.run(main())
"""

TRY_OWN_MODELS = f"""{SERVE}
from kwik import Kwik
from kwik.crud import Context, crud_users as kwiks
from kwik.models import Base, check_models
from kwik.runner import AsyncRunner
from kwik.schemas import UserRegistration
from kwik.seed import seed_admin_user
from kwik.settings import BaseKwikSettings
from myapp.api import api_router
from myapp.models import Department, User
from myapp.users import AppUsers, crud_users

PASSWORD = "correct horse battery"
check_models()
assert crud_users is kwiks
assert crud_users.model is User
runner = AsyncRunner(BaseKwikSettings)

async def fill():
    async with runner.transaction() as session:
        await (await session.connection()).run_sync(Base.metadata.create_all)
        context = Context(session=session, user=None)
        for name, company in (("ada", "Bakery"), ("eva", "Bakery"), ("ugo", "Mill")):
            registration = UserRegistration(
                name=name, surname="Rossi", email=f"{{name}}@example.com", password=PASSWORD
            )
            user = await crud_users.create(obj_in=registration, context=context)
            assert user.company == ""
            user.company = company
            if name == "ada":
                user.departments.append(Department(name="ovens"))
        await seed_admin_user(session, BaseKwikSettings())

runner.run(fill)

async def main():
    kwik_app = Kwik(settings=BaseKwikSettings(), api_router=api_router)
    async with serving(kwik_app) as client:
        headers = await headers_of(client, "ada@example.com", PASSWORD)
        me = await client.get("/api/v1/projects/me", headers=headers)
        assert me.json() == {{"company": "Bakery", "departments": ["ovens"]}}, me.text
        colleagues = await client.get("/api/v1/projects/colleagues", headers=headers)
        assert colleagues.json() == ["ada", "eva"], colleagues.text
        made = await client.post("/api/v1/projects/", json={{"name": "bread"}}, headers=headers)
        assert made.json() == {{"name": "bread", "creator_user_id": 1}}, made.text

        shown = await client.get("/api/v1/users/me", headers=headers)
        assert (shown.json()["company"], shown.json()["departments"]) == ("Bakery", [{{"name": "ovens"}}]), shown.text
        await client.put("/api/v1/users/me", json={{"name": "Ada", "company": "Mill"}}, headers=headers)
        shown = await client.get("/api/v1/users/me", headers=headers)
        assert (shown.json()["name"], shown.json()["company"]) == ("Ada", "Bakery"), shown.text

        settings = BaseKwikSettings()
        headers = await headers_of(client, settings.FIRST_SUPERUSER, settings.FIRST_SUPERUSER_PASSWORD)
        somebody = {{"name": "leo", "surname": "Rossi", "email": "leo@example.com", "password": PASSWORD}}
        refused = await client.post("/api/v1/users/", json=somebody, headers=headers)
        assert refused.status_code == 422, refused.text
        leo = await client.post("/api/v1/users/", json=somebody | {{"company": "Mill"}}, headers=headers)
        assert (leo.json()["company"], leo.json()["departments"]) == ("Mill", []), leo.text
        moved = await client.put(f"/api/v1/users/{{leo.json()['id']}}", json={{"company": "Bakery"}}, headers=headers)
        assert moved.json()["company"] == "Bakery", moved.text

asyncio.run(main())
"""


TRY_SCOPES = f"""{SERVE}
from fastapi import APIRouter
from kwik import Kwik
from kwik.crud import Context, crud_api_keys as kwiks, crud_users
from kwik.models import Base
from kwik.runner import AsyncRunner
from kwik.schemas import UserRegistration
from kwik.settings import BaseKwikSettings
from myapp.api_keys import crud_api_keys, issue_key_to_read, reports_router

assert crud_api_keys is kwiks
runner = AsyncRunner(BaseKwikSettings)
keys = {{}}

async def fill():
    async with runner.transaction() as session:
        await (await session.connection()).run_sync(Base.metadata.create_all)
        context = Context(session=session, user=None)
        registration = UserRegistration(name="ada", surname="Rossi", email="ada@example.com", password="a" * 12)
        ada = await crud_users.create(obj_in=registration, context=context)
        keys["reads"] = (await issue_key_to_read(ada.id, context)).key
        columns = {{"scopes": ["read", "write"]}}
        keys["both"] = (await kwiks.issue(name="both", user_id=ada.id, context=context, columns=columns)).key
        keys["nothing"] = (await kwiks.issue(name="nothing", user_id=ada.id, context=context)).key

async def main():
    api_router = APIRouter()
    api_router.include_router(reports_router)
    async with serving(Kwik(settings=BaseKwikSettings(), api_router=api_router)) as client:
        async def send(method, key):
            answer = await client.request(method, "/api/v1/report/2026", headers={{"X-API-Key": keys[key]}})
            return answer.status_code, answer.json()

        read = (200, "The report of 2026 for ada")
        renewed = (200, "ada has renewed the report of 2026")
        refused = (403, {{"detail": "This key has no scope for this route"}})
        assert await send("GET", "reads") == read
        assert await send("POST", "reads") == refused
        assert await send("GET", "both") == read
        assert await send("POST", "both") == renewed
        assert await send("GET", "nothing") == refused
        assert await send("POST", "nothing") == refused

async def read():
    async with runner.transaction() as session:
        context = Context(session=session, user=None)
        found = await kwiks.keys_of(user_id=1, context=context)
        return {{key.name: (key.scopes, key.last_used_at is not None) for key in found}}

runner.run(fill)
asyncio.run(main())
assert runner.run(read) == {{
    "reports": (["read"], True),
    "both": (["read", "write"], True),
    "nothing": ([], False),
}}
"""


OTHER_COLUMNS_OF_AN_ACCOUNT = """
from sqlalchemy import ForeignKey
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, synonym
from kwik.auth import CheckedAccount, InMemoryAuthSessionStore, open_checked_session
from kwik.crud import Context, crud_users
from kwik.models import Base, UserColumns
from kwik.models.plain import Permission, Role
from kwik.runner import AsyncRunner
from kwik.schemas import UserPasswordChange
from kwik.security import verify_invitation_token
from kwik.settings import BaseKwikSettings, use_settings

class User(UserColumns, Base):
    __tablename__ = "users"

    {columns}

settings = use_settings(BaseKwikSettings)
EMAIL = "ada@example.com"
FIRST, SECOND, THIRD = "the-first-password", "the-second-password", "the-third-password"

async def main():
    async with runner.transaction() as session:
        await (await session.connection()).run_sync(Base.metadata.create_all)
        context = Context(session=session, user=None)
        user = User(name="Ada", surname="Lovelace", email=EMAIL, is_active=True)
        session.add(user)
        await session.flush()
        invitation = await crud_users.invite(user=user)
        user_id, email = await verify_invitation_token(invitation.token, settings, context)
        await crud_users.set_first_password(user_id=user_id, email=email, password=FIRST, context=context)
        await crud_users.authenticate(email=email, password=FIRST, context=context)
        await crud_users.reset_password(email=email, password=SECOND, context=context)
        change = UserPasswordChange(old_password=SECOND, new_password=THIRD)
        await crud_users.change_password(user_id=user_id, obj_in=change, context=context)
        user = await crud_users.authenticate(email=email, password=THIRD, context=context)
        account = await CheckedAccount.of(user, session)
        await open_checked_session(account, session=session, settings=settings, store=InMemoryAuthSessionStore())

runner = AsyncRunner()
runner.run(main)
"""


@pytest.fixture
async def run_python(
    engine: AsyncEngine, settings: BaseKwikSettings, tmp_path: Path
) -> AsyncGenerator[Callable[[str], str]]:
    """Return a function that runs a file or a script of the application, with an empty database."""
    name = f"kwik_handbook_{uuid4().hex}"
    autocommit = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with autocommit.connect() as connection:
        await connection.execute(text(f"CREATE DATABASE {name}"))
    environment = {
        **os.environ,
        "PYTHONPATH": str(tmp_path),
        "KWIK_SECRET_KEY": "a-secret-key-that-is-only-for-this-test",
        "KWIK_POSTGRES_SERVER": settings.POSTGRES_SERVER,
        "KWIK_POSTGRES_PORT": settings.POSTGRES_PORT,
        "KWIK_POSTGRES_USER": settings.POSTGRES_USER,
        "KWIK_POSTGRES_PASSWORD": settings.POSTGRES_PASSWORD,
        "KWIK_POSTGRES_DB": name,
    }

    def run(script: str) -> str:
        arguments = [script] if script.endswith(".py") else ["-c", script]
        done = subprocess.run(  # noqa: S603 - the scripts of this module and of kwik's own handbook
            [sys.executable, *arguments],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=LIMIT_SECONDS,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    try:
        yield run
    finally:
        async with autocommit.connect() as connection:
            await connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))


def write_files_of(page: str, directory: Path) -> set[str]:
    """Write the examples of a page that name their file, and return the paths."""
    found = {match["path"]: match[1] for match in FILE.finditer((HANDBOOK / page).read_text("utf-8"))}
    for path, content in found.items():
        file = directory / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, "utf-8")
    return set(found)


def test_the_application_of_the_home_page(tmp_path: Path, run_python: Callable[[str], str]) -> None:
    """Both files run as they are, and the user of the second one can use the routes of the first."""
    assert write_files_of("index.md", tmp_path) == {"main.py", "first_run.py"}

    run_python("first_run.py")
    run_python(TRY_HOME)


def test_the_application_with_models_of_its_own(tmp_path: Path, run_python: Callable[[str], str]) -> None:
    """The routes of the page and those of kwik answer with what the application has added to a user, and take it."""
    files = write_files_of("own-models.md", tmp_path)
    names = ("models", "users", "dependencies", "projects", "schemas", "api")
    modules = {f"myapp/{name}.py" for name in names}
    assert files == {*modules, "migrations/env.py"}

    run_python("migrations/env.py")
    run_python(TRY_OWN_MODELS)


def test_the_api_keys_with_scopes(tmp_path: Path, run_python: Callable[[str], str]) -> None:
    """The module of the page runs as it is: a key reads or writes as its scopes say, and counts as used then."""
    assert write_files_of("authentication.md", tmp_path) == {"myapp/api_keys.py"}

    run_python(TRY_SCOPES)


@pytest.mark.parametrize(
    ("models", "words", "before", "after", "check"),
    [
        (
            USER_WITH_A_COMPANY,
            "partial(",
            BEFORE_THE_PARTIAL,
            "",
            'assert runner.run(read, "SELECT company FROM users") == [("Example",)]',
        ),
        (
            USER_OF_A_COMPANY_IN_A_TABLE,
            "find_or_add_company",
            BEFORE_THE_SEED,
            AFTER_THE_SEED,
            f'assert runner.run(read, "{COMPANY_OF_THE_ROW}") == [("Example",)]',
        ),
    ],
    ids=["a value", "a row that is made first"],
)
def test_the_first_administrator_with_a_column(  # noqa: PLR0913, PLR0917 - the parts of the script
    tmp_path: Path,
    run_python: Callable[[str], str],
    models: str,
    words: str,
    before: str,
    after: str,
    check: str,
) -> None:
    """The examples of the page run as they are, at two starts, and the administrator has the value."""
    section = (HANDBOOK / "authentication.md").read_text("utf-8").partition("{#first-administrator}")[2]
    (example,) = [block for block in BLOCK.findall(section) if words in block]
    (tmp_path / "myapp").mkdir()
    (tmp_path / "myapp" / "models.py").write_text(models, "utf-8")

    run_python(f"{before}\n{example}\n{after}\n{START_TWICE}\n{check}\n")


@pytest.mark.parametrize(
    "columns",
    [
        'email: Mapped[str] = mapped_column("mail", unique=True)',
        'hashed_password: Mapped[str | None] = mapped_column("password")',
        'is_active: Mapped[bool] = mapped_column("enabled")',
        """
    mail: Mapped[str] = mapped_column(unique=True)
    email = synonym("mail")
    """,
        """
    mail: Mapped[str] = mapped_column(unique=True)

    @hybrid_property
    def email(self):
        return self.mail

    @email.inplace.setter
    def _set_email(self, value):
        self.mail = value
    """,
        """
    kind: Mapped[str] = mapped_column(default="user")
    __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "user", "with_polymorphic": "*"}

class Staff(User):
    __tablename__ = "staff"

    id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    desk: Mapped[str]
    __mapper_args__ = {"polymorphic_identity": "staff"}
    """,
    ],
    ids=[
        "another name for the email",
        "for the password",
        "for the activity",
        "a synonym",
        "a hybrid property",
        "joined",
    ],
)
def test_an_account_whose_columns_are_others_in_the_database(run_python: Callable[[str], str], columns: str) -> None:
    """Not from a page: a database that is older than the application has them, and passwords and logins find them."""
    run_python(OTHER_COLUMNS_OF_AN_ACCOUNT.format(columns=columns))
