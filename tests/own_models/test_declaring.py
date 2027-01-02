"""
Tests of how an application declares the classes for kwik's tables: what kwik notes, what it refuses, and when.

What is declared belongs to the process, so each test runs a script in a process of its own, where every warning is an
error. They need neither a database nor one of the two sets of models, and run with both.
"""

import subprocess
import sys
from typing import NamedTuple

import pytest

from tests.testing.inner_run import LIMIT_SECONDS, WARNINGS_ARE_ERRORS

IMPORTS = """
import asyncio
from fastapi import APIRouter
from sqlalchemy import ForeignKey, MetaData, select
from sqlalchemy.orm import DeclarativeBase, Mapped, configure_mappers, mapped_column, relationship, selectinload
from kwik.models import (
    ApiKeyColumns, Base, ModelNotDeclaredError, PermissionColumns, RoleColumns, RolePermission, UserColumns, UserRole,
    check_models,
)
from kwik.models._registry import declared, noted

THREE = {"users", "roles", "permissions", "users_roles", "roles_permissions"}

def tables():
    return set(Base.metadata.tables)

def mapped():
    return {mapper.class_.__name__ for mapper in Base.registry.mappers}

def refusal(kind, call):
    try:
        call()
    except kind as error:
        assert type(error) is kind, repr(error)
        return str(error)
    raise AssertionError("nothing was refused")

"""

APPLICATION = """
import kwik.routers
from kwik import Kwik
from kwik.settings import BaseKwikSettings

# Nothing answers there: the application starts all the same, and logs it.
settings = BaseKwikSettings(
    SECRET_KEY="a-secret-key-that-is-only-for-this-test", POSTGRES_SERVER="127.0.0.1", POSTGRES_PORT="1",
    POSTGRES_DB="none", POSTGRES_USER="none", POSTGRES_PASSWORD="none", _env_file=None,
)

async def ping() -> str:
    return "pong"

def application(router=None):
    if router is None:
        router = APIRouter()
        router.get("/ping")(ping)
    return Kwik(settings=settings, api_router=router)

def start(kwik_app):
    async def once():
        async with kwik_app.app.router.lifespan_context(kwik_app.app):
            pass
    asyncio.run(once())

"""

USER = """
class User(UserColumns, Base):
    __tablename__ = "users"
"""
ROLE = """
class Role(RoleColumns, Base):
    __tablename__ = "roles"
"""
PERMISSION = """
class Permission(PermissionColumns, Base):
    __tablename__ = "permissions"
"""
# For a `__table__` of its own.
COLUMNS_OF_A_USER = """
def columns_of_a_user():
    from sqlalchemy import Boolean, Column, Integer, String

    yield Column("id", Integer, primary_key=True)
    yield Column("is_active", Boolean)
    for name in ("name", "surname", "email", "hashed_password"):
        yield Column(name, String)
"""


def run_python(script: str) -> str:
    """Run the script in a new interpreter where warnings are errors, and return what it prints."""
    done = subprocess.run(  # noqa: S603 - the script is this module's own
        [sys.executable, *WARNINGS_ARE_ERRORS, "-c", IMPORTS + script],
        capture_output=True,
        text=True,
        check=False,
        timeout=LIMIT_SECONDS,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class TestWhatIsNoted:
    """Which classes kwik takes for its tables, and what SQLAlchemy maps with them."""

    def test_nothing_is_there_without_a_class(self) -> None:
        """An application that uses none of kwik's tables has none in its metadata, whatever it imports of kwik."""
        run_python("""
import importlib, pkgutil, kwik
for info in pkgutil.walk_packages(kwik.__path__, "kwik."):
    if info.name != "kwik.models.plain":
        importlib.import_module(info.name)

class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)

check_models()
configure_mappers()
assert tables() == {"projects"}
assert mapped() == {"Project"}
""")

    @pytest.mark.parametrize("bases", ["UserColumns, Base", "Base, UserColumns"])
    def test_the_order_of_the_bases_does_not_matter(self, bases: str) -> None:
        """The class is noted, with its columns and those of kwik."""
        run_python(f"""
from kwik.models.plain import Permission, Role

class Account({bases}):
    __tablename__ = "users"
    company: Mapped[str] = mapped_column(server_default="")

assert declared.User is Account
assert {{"email", "hashed_password", "company"}} <= set(Account.__table__.c.keys())
assert Account.roles.property.mapper.class_ is Role
""")

    def test_the_password_may_stay_required(self) -> None:
        """
        The hash may be NULL in kwik's column. A class that declares it again keeps what the database has.

        SQLAlchemy goes by the column of kwik when the class has the annotation alone, as the handbook says.
        """
        for declaration in ("pass", "hashed_password: Mapped[str]"):
            run_python(f"""
class User(UserColumns, Base):
    __tablename__ = "users"
    {declaration}
assert User.__table__.c.hashed_password.nullable
""")
        run_python(f"""
class User(UserColumns, Base):
    __tablename__ = "users"
    hashed_password: Mapped[str] = mapped_column()
{ROLE}{PERMISSION}
configure_mappers()
assert declared.User is User
assert not User.__table__.c.hashed_password.nullable
""")

    @pytest.mark.parametrize("last", ["User", "Role", "Permission"])
    def test_the_associations_come_with_the_third_class(self, last: str) -> None:
        """Whichever it is; `user_count` is there then, and every relationship leads to the noted class."""
        classes = {"User": USER, "Role": ROLE, "Permission": PERMISSION}
        third = classes.pop(last)
        run_python(f"""
{"".join(classes.values())}
assert not tables() & {{"users_roles", "roles_permissions"}}
{third}
assert tables() == THREE
configure_mappers()
assert "user_count" in Role.__mapper__.column_attrs
assert Role.users.property.mapper.class_ is User
assert Role.permissions.property.mapper.class_ is Permission
assert User.roles.property.mapper.class_ is Role
assert Permission.roles.property.mapper.class_ is Role
""")

    def test_a_class_derived_from_the_noted_one_is_none_for_the_table(self) -> None:
        """`Reader(User)` with a table of its own leaves `User` what it was, and may have a column of any name."""
        run_python(f"""
{USER}
class Reader(User):
    __tablename__ = "readers"
    id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    card: Mapped[str]
    permissions: Mapped[str]
{ROLE}{PERMISSION}
assert declared.User is User
configure_mappers()
assert Reader.__mapper__.inherits is User.__mapper__
assert Reader.roles.property.mapper.class_ is Role
""")

    def test_an_abstract_class_and_a_mixin_are_none_for_the_table(self) -> None:
        """The class derived from them is."""
        run_python(f"""
class WithCompany(UserColumns):
    company: Mapped[str] = mapped_column(server_default="")

class Abstract(WithCompany, Base):
    __abstract__ = True

assert not tables()

class User(Abstract):
    __tablename__ = "users"
{ROLE}{PERMISSION}
assert declared.User is User
assert "company" in User.__table__.c
""")

    def test_a_table_in_place_of_the_name_of_one(self) -> None:
        """A `__table__` of the right name does as well as a `__tablename__`."""
        run_python(f"""
from sqlalchemy import Table
from kwik.models.plain import Permission, Role
{COLUMNS_OF_A_USER}
class User(UserColumns, Base):
    __table__ = Table("users", Base.metadata, *columns_of_a_user())

assert declared.User is User
configure_mappers()
""")

    @pytest.mark.parametrize(
        ("bases", "user_column", "key_column"),
        [
            ("ApiKeyColumns, Base", "", 'approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))'),
            ("ApiKeyColumns, RecordInfoMixin, Base", "", ""),
            ("ApiKeyColumns, Base", 'main_key_id: Mapped[int | None] = mapped_column(ForeignKey("api_keys.id"))', ""),
        ],
        ids=["a column", "the audit columns of kwik", "one from the user to a key"],
    )
    def test_a_second_foreign_key_between_keys_and_users(self, bases: str, user_column: str, key_column: str) -> None:
        """The user of a key is the one whose permissions it has, whichever other keys lead to the users."""
        run_python(f"""
from sqlalchemy import inspect
from kwik.models import RecordInfoMixin
{USER}    {user_column}
{ROLE}{PERMISSION}
class ApiKey({bases}):
    __tablename__ = "api_keys"
    {key_column}

configure_mappers()
assert inspect(ApiKey).relationships["user"].local_columns == {{ApiKey.__table__.c.user_id}}
joined = "LEFT OUTER JOIN users AS users_1 ON users_1.id = api_keys.user_id"
assert str(select(ApiKey)).endswith(joined), str(select(ApiKey))
""")

    @pytest.mark.parametrize(
        "declaration",
        [
            """
    roles: Mapped[list[Role]] = relationship(
        secondary=lambda: UserRole.__table__, primaryjoin=lambda: User.id == UserRole.user_id, viewonly=True,
        lazy="selectin",
    )
""",
            """
    @declared_attr
    def roles(cls) -> Mapped[list[Role]]:
        return relationship(
            lambda: Role, secondary=lambda: UserRole.__table__, primaryjoin=lambda: User.id == UserRole.user_id,
            viewonly=True,
        )
""",
            "    roles: Mapped[list[Role]]",
            """
    permissions = property(lambda self: [])
    role_names: Mapped[str] = mapped_column("roles")
    permission_names: Mapped[str] = mapped_column("permissions")
""",
            "    permissions: ClassVar[list[str]] = []",
            "    permissions: ClassVar[list[str]]",
        ],
        ids=["again", "again, by a function", "its type", "other names", "a list", "no value"],
    )
    def test_what_may_have_the_name_of_a_relationship(self, declaration: str) -> None:
        """A relationship, or what SQLAlchemy does not map: somebody has meant it, or nothing of kwik is replaced."""
        run_python(f"""
from typing import ClassVar
from sqlalchemy import inspect
from sqlalchemy.orm import RelationshipProperty, declared_attr
from kwik.models.plain import Permission, Role

class User(UserColumns, Base):
    __tablename__ = "users"
{declaration}

configure_mappers()
attributes = inspect(User).attrs
assert isinstance(attributes["roles"], RelationshipProperty)
assert "permissions" not in attributes
""")

    @pytest.mark.parametrize(
        ("base", "declaration"),
        [
            (
                "",
                """
    role_names = __table__.c.roles
    permission_names = column_property(__table__.c.permissions)
""",
            ),
            ("", '    __mapper_args__ = {"exclude_properties": ["roles", __table__.c.permissions]}'),
            ("", '    __mapper_args__ = {"exclude_properties": iter(["roles", "permissions"])}'),
            ("", '    __mapper_args__ = {"include_properties": [each.key for each in columns_of_a_user()]}'),
            ("", '    __mapper_args__ = {"column_prefix": "_"}'),
            (
                "",
                """
    role_names = __table__.c.roles

    @declared_attr.directive
    def __mapper_args__(cls) -> dict[str, str]:
        return {"exclude_properties": "permissions"}
""",
            ),
            ('    __mapper_args__ = {"exclude_properties": {"roles", "permissions"}}', ""),
            (
                "",
                """
    __mapper_args__ = {"properties": {"role_names": __table__.c.roles}}

    @declared_attr
    def permission_names(cls) -> Mapped[str]:
        return column_property(cls.__table__.c.permissions)
""",
            ),
        ],
        ids=[
            "other names",
            "excluded",
            "excluded by an iterator",
            "not included",
            "a prefix",
            "by a function",
            "by the base",
            "other names, told to the mapper and by a function",
        ],
    )
    def test_a_column_of_a_table_under_another_name(self, base: str, declaration: str) -> None:
        """The database may have a column `roles` or `permissions`, if the attribute of that name stays kwik's."""
        run_python(f"""
from sqlalchemy import Column, String, Table
from sqlalchemy.orm import column_property, declared_attr
from kwik.models.plain import Permission, Role
{COLUMNS_OF_A_USER}
class Shared(Base):
    __abstract__ = True
{base}

class User(UserColumns, Shared):
    __table__ = Table(
        "users", Base.metadata, *columns_of_a_user(), Column("roles", String), Column("permissions", String)
    )
{declaration}

configure_mappers()
assert User.roles.property.mapper.class_ is Role
assert isinstance(vars(UserColumns)["permissions"], property) and User.permissions is UserColumns.permissions
""")

    @pytest.mark.parametrize("name", ["roles", "permissions"])
    @pytest.mark.parametrize("value", ["property(lambda self: [])", "hybrid_property(lambda self: self.name)"])
    def test_a_property_beside_a_column_of_a_table(self, name: str, value: str) -> None:
        """SQLAlchemy leaves the column out then, and a property of the application may replace what kwik has."""
        run_python(f"""
from sqlalchemy import Column, String, Table, inspect
from sqlalchemy.ext.hybrid import hybrid_property
from kwik.models.plain import Permission, Role
{COLUMNS_OF_A_USER}
class User(UserColumns, Base):
    __table__ = Table("users", Base.metadata, *columns_of_a_user(), Column("{name}", String))
    {name} = {value}

configure_mappers()
assert "{name}" not in inspect(User).attrs
""")

    def test_a_property_of_a_base_beside_a_column_of_a_table(self) -> None:
        """SQLAlchemy puts it into the class where kwik has a relationship, and there the column is left out too."""
        run_python(f"""
from sqlalchemy import Column, String, Table, inspect
from kwik.models.plain import Permission, Role
{COLUMNS_OF_A_USER}
class Shared:
    roles = property(lambda self: [])

class User(Shared, UserColumns, Base):
    __table__ = Table("users", Base.metadata, *columns_of_a_user(), Column("roles", String))

configure_mappers()
assert "roles" not in inspect(User).attrs
""")

    @pytest.mark.parametrize("name", ["company", "permissions"])
    def test_a_table_that_is_read_from_the_database(self, name: str) -> None:
        """SQLAlchemy maps the class when it has read the table: if it is refused then, it is no longer noted."""
        run_python(f"""
from sqlalchemy import Column, String, Table, create_engine, inspect
from sqlalchemy.ext.declarative import DeferredReflection
from sqlalchemy.pool import StaticPool
from kwik.models.plain import Permission, Role
{COLUMNS_OF_A_USER}
engine = create_engine("sqlite://", poolclass=StaticPool)
there = MetaData()
Table("users", there, *columns_of_a_user(), Column("{name}", String))
there.create_all(engine)

class User(UserColumns, DeferredReflection, Base):
    __tablename__ = "users"

if "{name}" == "permissions":
    assert "User maps 'permissions' itself" in refusal(TypeError, lambda: DeferredReflection.prepare(engine))
    refusal(ModelNotDeclaredError, lambda: noted("users"))
else:
    DeferredReflection.prepare(engine)
    configure_mappers()
    assert declared.User is User and "{name}" in inspect(User).attrs
""")

    def test_the_schema_of_the_metadata(self) -> None:
        """An application may give all tables a schema, in `Base.metadata` and in the class."""
        run_python(f"""
Base.metadata.schema = "app"

class User(UserColumns, Base):
    __tablename__ = "users"
    __table_args__ = {{"schema": "app"}}
{ROLE}{PERMISSION}
assert tables() == {{f"app.{{name}}" for name in THREE}}
configure_mappers()
assert User.roles.property.mapper.class_ is Role
""")

    def test_auth_sessions_need_the_user_only(self) -> None:
        """`AuthSessionColumns` raises without a user, and the same model can be read once there is one."""
        run_python(f"""
from kwik.auth import AuthSessionColumns

def declare():
    class UserSession(AuthSessionColumns, Base):
        __tablename__ = "user_sessions"
    return UserSession

assert "from kwik.models.plain import User" in refusal(ModelNotDeclaredError, declare)
{USER}
column = declare().__table__.c.user_id
assert [key.column for key in column.foreign_keys] == [User.__table__.c.id]
""")


class TestPlain:
    """`kwik.models.plain`, where a class is mapped when somebody asks for it."""

    def test_one_name_maps_one_table(self) -> None:
        """The others may be the application's."""
        run_python("""
from kwik.models.plain import Role

assert tables() == {"roles"}
assert mapped() == {"Role"}
from kwik.models import plain
assert plain.Role is Role
assert (Role.__module__, Role.__qualname__, bool(Role.__doc__)) == ("kwik.models.plain", "Role", True)
""")

    def test_a_star_import_maps_all_four(self) -> None:
        """With the two associations."""
        run_python("""
from kwik.models.plain import *

assert tables() == THREE | {"api_keys"}
assert [declared.User, declared.Role, declared.Permission, declared.ApiKey] == [User, Role, Permission, ApiKey]
configure_mappers()
assert ApiKey.user.property.mapper.class_ is User
""")

    def test_looking_at_the_module_maps_nothing(self) -> None:
        """What pytest, `inspect` and `mock` ask for is missing, as from every module."""
        run_python("""
import inspect
from kwik.models import plain

inspect.getmembers(plain)
for name in ("_mock_name", "__wrapped__", "pytest_plugins", "user"):
    assert not hasattr(plain, name)
    assert not hasattr(declared, name)
assert not tables()
""")

    def test_looking_at_the_columns_is_no_mapping(self) -> None:
        """The members of a mixin can be read, also by `mock`. SQLAlchemy warns, as for every mixin, and no more."""
        run_python("""
import inspect, warnings
from unittest import mock
import kwik.models

class WithCompany(UserColumns):
    company: Mapped[str] = mapped_column(server_default="")

warnings.filterwarnings("ignore", "Unmanaged access of declarative attribute")
for columns in (UserColumns, RoleColumns, PermissionColumns, ApiKeyColumns, WithCompany):
    assert "id" in dict(inspect.getmembers(columns))
    mock.create_autospec(columns, instance=True)
with mock.patch.object(kwik.models, "UserColumns", autospec=True):
    pass
assert not tables()
""")

    def test_two_threads_get_one_class(self) -> None:
        """The second one waits for the first."""
        run_python("""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from kwik.models import plain

together = Barrier(8)

def read(_):
    together.wait()
    return plain.User

with ThreadPoolExecutor(8) as threads:
    assert set(threads.map(read, range(8))) == {plain.User}
""")


class Refused(NamedTuple):
    """A class that kwik refuses, with the texts that its error has."""

    name: str
    before: str
    declaration: str
    texts: tuple[str, ...]


REFUSED = [
    Refused(
        "another table name",
        "",
        """
class Customer(UserColumns, Base):
    __tablename__ = "customers"
""",
        ("Customer", '__tablename__ = "users"', "'customers'"),
    ),
    Refused(
        "another table name, with the bases the other way round",
        "",
        """
class Customer(Base, UserColumns):
    __tablename__ = "customers"
""",
        ("Customer", '__tablename__ = "users"', "'customers'"),
    ),
    Refused(
        "no table name",
        "",
        """
class Customer(UserColumns, Base):
    pass
""",
        ("Customer", '__tablename__ = "users"'),
    ),
    Refused(
        "another schema",
        "",
        """
class User(UserColumns, Base):
    __tablename__ = "users"
    __table_args__ = {"schema": "app"}
""",
        ("User", "'app'", "Base.metadata.schema"),
    ),
    Refused(
        "another schema, beside an index",
        "",
        """
class User(UserColumns, Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("name", "surname"), {"schema": "app"})
""",
        ("User", "'app'", "Base.metadata.schema"),
    ),
    Refused(
        "another declarative base",
        "class Other(DeclarativeBase): pass",
        """
class User(UserColumns, Other):
    __tablename__ = "users"
""",
        ("User", "kwik.models.Base"),
    ),
    Refused(
        "another declarative base, which comes first",
        "class Other(DeclarativeBase): pass",
        """
class User(Other, UserColumns):
    __tablename__ = "users"
""",
        ("User", "kwik.models.Base"),
    ),
    Refused(
        "a table of another name",
        "",
        """
class Customer(UserColumns, Base):
    __table__ = Table("customers", MetaData(), Column("id", Integer, primary_key=True))
""",
        ("Customer", 'a __table__ with the name "users"', "'customers'"),
    ),
    Refused(
        "a table without the schema of the others",
        'Base.metadata.schema = "app"',
        """
class User(UserColumns, Base):
    __table__ = Table("users", MetaData(), Column("id", Integer, primary_key=True))
""",
        ("User", "the schema None", "'app'", "Base.metadata.schema"),
    ),
    Refused(
        "a role with a user_count of its own",
        "",
        """
class Crew(RoleColumns, Base):
    __tablename__ = "roles"
    user_count: Mapped[int]
""",
        ("Crew", "user_count", "another name"),
    ),
    Refused(
        "a role with a user_count from a mixin",
        """
class Counted:
    user_count: Mapped[int] = mapped_column(server_default="0")
""",
        """
class Crew(RoleColumns, Counted, Base):
    __tablename__ = "roles"
""",
        ("Crew", "user_count", "another name"),
    ),
    Refused(
        "a base with a metadata of its own",
        """
class Other(Base):
    __abstract__ = True
    metadata = MetaData()
""",
        """
class User(UserColumns, Other):
    __tablename__ = "users"
""",
        ("User", "kwik.models.Base", "metadata"),
    ),
]

# What only SQLAlchemy knows when it has mapped the class.
IN_THE_PLACE_OF_KWIKS = [
    Refused(
        "a column of the name of a relationship",
        "",
        """
class User(UserColumns, Base):
    __tablename__ = "users"
    roles: Mapped[str] = mapped_column(server_default="")
""",
        ("User", "'roles'", "UserColumns", 'mapped_column("roles")'),
    ),
    Refused(
        "a deferred column of the name of a relationship",
        "",
        """
class Crew(RoleColumns, Base):
    __tablename__ = "roles"
    users = deferred(Column(Integer))
""",
        ("Crew", "'users'", "RoleColumns", "another name"),
    ),
    Refused(
        "a column of the name of a relationship, which a mixin makes",
        """
class Named:
    @declared_attr
    def permissions(cls) -> Mapped[str]:
        return mapped_column()
""",
        """
class Crew(Named, RoleColumns, Base):
    __tablename__ = "roles"
""",
        ("Crew", "'permissions'", "RoleColumns", "another name"),
    ),
    Refused(
        "a column of the name of a relationship, from a class between",
        """
class WithNumber(PermissionColumns):
    roles: Mapped[int] = mapped_column()
""",
        """
class Right(WithNumber, Base):
    __tablename__ = "permissions"
""",
        ("Right", "'roles'", "PermissionColumns", "another name"),
    ),
    Refused(
        "a column of the name of a relationship, for the keys",
        "",
        """
class ApiKey(ApiKeyColumns, Base):
    __tablename__ = "api_keys"
    user = Column(String)
""",
        ("ApiKey", "'user'", "ApiKeyColumns", "another name"),
    ),
    Refused(
        "a column of the name of the property",
        "",
        """
class User(UserColumns, Base):
    __tablename__ = "users"
    permissions: Mapped[str]
""",
        ("User", "'permissions'", "UserColumns", "another name"),
    ),
    Refused(
        "a column of the name of the property, in quotes",
        "",
        """
class User(UserColumns, Base):
    __tablename__ = "users"
    permissions: "Mapped[str]"
""",
        ("User", "'permissions'", "UserColumns", "another name"),
    ),
    Refused(
        "a table with a column permissions",
        "",
        """
class User(UserColumns, Base):
    __table__ = Table("users", MetaData(), *columns_of_a_user(), Column("permissions", String))
""",
        ("User", "'permissions'", "UserColumns", "__table__.c.permissions"),
    ),
    Refused(
        "a table with a column of such a name, which comes from a prefix",
        "",
        """
class User(UserColumns, Base):
    __table__ = Table("users", MetaData(), *columns_of_a_user(), Column("missions", String))
    __mapper_args__ = {"column_prefix": "per"}
""",
        ("User", "'permissions'", "UserColumns", "__table__.c.missions"),
    ),
    Refused(
        "an expression of the name of the property, told to the mapper",
        "",
        """
class User(UserColumns, Base):
    __tablename__ = "users"
    __mapper_args__ = {"properties": {"permissions": column_property(literal(1))}}
""",
        ("User", "'permissions'", "UserColumns", "another name"),
    ),
    *(
        Refused(
            f"{name} of the name of a relationship",
            "",
            f"""
class User(UserColumns, Base):
    __tablename__ = "users"
    {declaration}
""",
            ("User", "'roles'", "UserColumns", "another name"),
        )
        for name, declaration in (
            ("an expression", "roles = column_property(literal(1))"),
            ("an expression of a query", "roles = query_expression()"),
            ("a synonym", 'roles = synonym("name")'),
        )
    ),
    Refused(
        "a table with a column permissions, beside a property of a mixin",
        """
class Shared:
    permissions = property(lambda self: [])
""",
        """
class User(Shared, UserColumns, Base):
    __table__ = Table("users", MetaData(), *columns_of_a_user(), Column("permissions", String))
""",
        ("User", "'permissions'", "UserColumns", "__table__.c.permissions"),
    ),
    Refused(
        "an expression of the name of the property, which a mixin makes",
        """
class Counted:
    @declared_attr
    def permissions(cls) -> Mapped[int]:
        return column_property(literal(1))
""",
        """
class User(Counted, UserColumns, Base):
    __tablename__ = "users"
""",
        ("User", "'permissions'", "UserColumns", "another name"),
    ),
]


class TestWhatIsRefused:
    """The errors when Python reads a class."""

    @pytest.mark.parametrize("refused", REFUSED, ids=lambda refused: refused.name)
    def test_a_class_that_cannot_be_the_one(self, refused: Refused) -> None:
        """A `TypeError` says what to write, and afterwards the right class can be read."""
        text = run_python(f"""
from sqlalchemy import Column, Integer, Table, UniqueConstraint
Other = None
{refused.before}
def declare():
    {refused.declaration.replace(chr(10), chr(10) + "    ")}

print(refusal(TypeError, declare))
for base in (Base, Other or Base):
    assert not base.metadata.tables
assert not mapped()
assert refusal(ModelNotDeclaredError, lambda: noted("users"))
check_models()
{USER}{ROLE}{PERMISSION}
assert declared.User is User
configure_mappers()
""")

        for part in refused.texts:
            assert part in text

    @pytest.mark.parametrize("refused", IN_THE_PLACE_OF_KWIKS, ids=lambda refused: refused.name)
    def test_what_takes_the_place_of_a_relationship(self, refused: Refused) -> None:
        """A `TypeError` says what to write, and kwik has no class then."""
        text = run_python(f"""
from sqlalchemy import Column, Integer, String, Table, literal
from sqlalchemy.orm import column_property, declared_attr, deferred, query_expression, synonym
{COLUMNS_OF_A_USER}
{refused.before}
def declare():
    {refused.declaration.replace(chr(10), chr(10) + "    ")}

print(refusal(TypeError, declare))
for table in ("users", "roles", "permissions", "api_keys"):
    refusal(ModelNotDeclaredError, lambda: noted(table))
""")

        for part in refused.texts:
            assert part in text

    def test_a_table_with_a_column_of_the_name_of_a_relationship(self) -> None:
        """SQLAlchemy refuses that itself, and says what to do."""
        text = run_python(f"""
from sqlalchemy import Column, String, Table
from sqlalchemy.exc import ArgumentError
{COLUMNS_OF_A_USER}
def declare():
    class User(UserColumns, Base):
        __table__ = Table("users", MetaData(), *columns_of_a_user(), Column("roles", String))

print(refusal(ArgumentError, declare))
refusal(ModelNotDeclaredError, lambda: noted("users"))
""")

        for part in ("User", "'roles'", "under a different name", "exclude_properties"):
            assert part in text

    @pytest.mark.parametrize(
        ("value", "end"),
        [
            ("column_property(literal(1))", "give the attribute another name"),
            (
                "composite(Pair, mapped_column('a', String), mapped_column('b', String))",
                "give the attribute another name",
            ),
            (
                "synonym('name')",
                "Declare 'roles' as a relationship again, and make the other one its synonym(\"roles\")",
            ),
        ],
        ids=["an expression", "a composite", "a synonym"],
    )
    def test_what_is_no_column_gets_no_advice_for_one(self, value: str, end: str) -> None:
        """The error speaks of a column in the database only where there is one."""
        text = run_python(f"""
from dataclasses import dataclass
from sqlalchemy import String, literal
from sqlalchemy.orm import column_property, composite, synonym

@dataclass
class Pair:
    a: str
    b: str

def declare():
    class User(UserColumns, Base):
        __tablename__ = "users"
        roles = {value}

print(refusal(TypeError, declare))
""")

        assert text.endswith(end)

    def test_a_class_that_a_registry_maps_without_a_base(self) -> None:
        """It is refused too, and is gone with the class: only then SQLAlchemy forgets what it has begun."""
        text = run_python(f"""
import gc

def declare():
    @Base.registry.mapped
    class User(UserColumns):
        __tablename__ = "users"

print(refusal(TypeError, declare))
assert not tables()
gc.collect()
assert not mapped()
{USER}{ROLE}{PERMISSION}
configure_mappers()
""")

        assert "kwik.models.Base" in text

    @pytest.mark.parametrize("bases", ["UserColumns, Base", "Base, UserColumns"])
    def test_a_second_class_for_a_table(self, bases: str) -> None:
        """The error names both, and the first one stays what it was."""
        text = run_python(f"""
{USER}{ROLE}{PERMISSION}
def declare():
    class Account({bases}):
        __tablename__ = "users"

print(refusal(TypeError, declare))
assert declared.User is User
assert mapped() == {{"User", "Role", "Permission", "UserRole", "RolePermission"}}
configure_mappers()
""")

        assert "__main__.User" in text
        assert "Account" in text

    def test_the_plain_class_after_one_of_the_application(self) -> None:
        """It is a second class too, each time that somebody asks for it."""
        text = run_python(f"""
{USER}
from kwik.models import plain
first = refusal(TypeError, lambda: plain.User)
assert first == refusal(TypeError, lambda: plain.User)
print(first)
assert tables() == {{"users"}}
""")

        assert "__main__.User" in text
        assert "kwik.models.plain.User" in text


class TestWhatIsMissing:
    """A lookup without a class, which can be repeated and repaired."""

    @pytest.mark.parametrize(
        ("name", "table"), [("User", "users"), ("Role", "roles"), ("Permission", "permissions"), ("ApiKey", "api_keys")]
    )
    def test_none_of_the_classes(self, name: str, table: str) -> None:
        """The error has both lines that help."""
        text = run_python(f"print(refusal(ModelNotDeclaredError, lambda: declared.{name}))")

        assert f"class {name}({name}Columns, Base)" in text
        assert f'__tablename__ = "{table}"' in text
        assert f"from kwik.models.plain import {name}" in text

    @pytest.mark.parametrize("there", [("User",), ("Role",), ("Permission",), ("User", "Permission"), ("ApiKey",)])
    def test_some_of_those_that_belong_together(self, there: tuple[str, ...]) -> None:
        """The error names those that are missing, and no other, in a check and in a lookup."""
        text = run_python(f"""
from kwik.models.plain import {", ".join(there)}
text = refusal(ModelNotDeclaredError, check_models)
assert text == refusal(ModelNotDeclaredError, lambda: declared.{there[0]})
print(text)
""")

        for name in ("User", "Role", "Permission"):
            assert (f"class {name}({name}Columns, Base)" in text) == (name not in there)
        assert "import " + ", ".join(name for name in ("User", "Role", "Permission") if name not in there) in text

    @pytest.mark.parametrize("model", ["User", "Role", "Permission"])
    @pytest.mark.parametrize(
        "use",
        [
            "lambda: model(name='a')",
            "lambda: selectinload(model.permissions if model.__name__ == 'Role' else model.roles)",
            "lambda: Task(title='a')",
            "configure_mappers",
        ],
        ids=["an object", "an option", "a model of the application", "all mappers"],
    )
    def test_sqlalchemy_can_go_on_after_the_error(self, model: str, use: str) -> None:
        """What makes SQLAlchemy set up its mappers raises kwik's error, twice, and works when the others are there."""
        classes = {"User": USER, "Role": ROLE, "Permission": PERMISSION}
        first = classes.pop(model)
        run_python(f"""
{first}
class Note(Base):
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"))

class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]
    notes: Mapped[list[Note]] = relationship()

model = {model}
use = {use}
assert refusal(ModelNotDeclaredError, use) == refusal(ModelNotDeclaredError, use)
{"".join(classes.values())}
use()
Task(title="a", notes=[Note()])
""")

    def test_a_key_without_a_user(self) -> None:
        """`ApiKey` has a relationship to the user, so it alone must not fix an error in the mappers either."""
        run_python(f"""
from kwik.models.plain import ApiKey

text = refusal(ModelNotDeclaredError, ApiKey)
assert text == refusal(ModelNotDeclaredError, ApiKey)
assert text.startswith("kwik.models.plain.ApiKey needs User, Role and Permission"), text
{USER}{ROLE}{PERMISSION}
assert ApiKey(user=User(name="a")).user.name == "a"
""")

    @pytest.mark.parametrize("module", ["kwik.models", "kwik.models.user", "kwik.models.api_key"])
    def test_the_old_names(self, module: str) -> None:
        """The error for one says what to import."""
        names = {
            "kwik.models": ("User", "Role", "Permission", "ApiKey"),
            "kwik.models.user": ("User", "Role", "Permission"),
            "kwik.models.api_key": ("ApiKey",),
        }[module]
        run_python(f"""
import {module} as module
for name in {names!r}:
    text = refusal(ImportError, lambda: getattr(module, name))
    assert f"use kwik.models.plain.{{name}};" in text and "migration-3.0" in text
assert not tables()
""")


class TestTheStart:
    """What `Kwik` and `AsyncRunner` ask for when they start."""

    def test_an_application_without_kwiks_tables(self) -> None:
        """It starts, and after that a class for one of them comes too late."""
        text = run_python(f"""{APPLICATION}
start(application())
print(refusal(RuntimeError, lambda: exec('''{USER}''')))
assert not tables() and not mapped()
from kwik.models import plain
assert "has started" in refusal(RuntimeError, lambda: plain.User)
""")

        assert "User" in text
        assert "has started" in text

    def test_no_question_about_tables_that_are_not_there(self) -> None:
        """The check of their unique names sends no statement when no class is noted."""
        run_python("""
from kwik.applications._tables import _read_missing_names

assert not _read_missing_names(connection=None)
""")

    def test_an_application_with_some_of_the_classes(self) -> None:
        """It does not start, and does when the others are there. The constructor asks for nothing."""
        run_python(f"""{APPLICATION}{USER}
kwik_app = application()
assert refusal(ModelNotDeclaredError, lambda: start(kwik_app)) == refusal(ModelNotDeclaredError, check_models)
{ROLE}{PERMISSION}
start(kwik_app)
""")

    @pytest.mark.parametrize(
        "route",
        [
            "router = kwik.routers.AuthenticatedRouter(prefix='/mine'); router.get('/all')(ping)",
            """
from kwik.dependencies import current_user
async def mine(user: current_user) -> str: return ''
router = APIRouter(); router.get('/mine')(mine)
""",
            """
from kwik.dependencies import has_permission
router = APIRouter(); router.get('/mine', dependencies=[has_permission('a:b')])(ping)
""",
        ],
        ids=["a router", "a parameter", "a permission"],
    )
    def test_a_route_that_asks_who_is_calling(self, route: str) -> None:
        """Without a class for users the application does not start, and the error names the route."""
        text = run_python(f"""{APPLICATION}
{route}
kwik_app = application(router)
print(refusal(ModelNotDeclaredError, lambda: start(kwik_app)))
{USER}{ROLE}{PERMISSION}
start(kwik_app)
""")

        assert "from kwik.models.plain import User, Role, Permission" in text
        assert "/mine" in text

    @pytest.mark.parametrize("module", ["login", "password_reset"])
    def test_a_route_of_kwik_that_works_with_users(self, module: str) -> None:
        """It needs the class though it does not ask who is calling, as the one that sends a link."""
        text = run_python(f"""{APPLICATION}
from kwik.api.endpoints.{module} import {module}_router
from fastapi.routing import APIRoute
from kwik._routes import with_dependencies
from kwik.dependencies.users import _bearer_user

router = APIRouter()
router.routes.extend(
    route for route in {module}_router.routes
    if isinstance(route, APIRoute) and all(each.call is not _bearer_user for each in with_dependencies(route.dependant))
)
assert router.routes
kwik_app = application(router)
print(refusal(ModelNotDeclaredError, lambda: start(kwik_app)))
{USER}{ROLE}{PERMISSION}
start(kwik_app)
""")

        assert "from kwik.models.plain import User" in text
        assert "/api/v1/" in text

    def test_the_health_routes_need_no_class(self) -> None:
        """An application without kwik's tables has them too."""
        run_python(f"""{APPLICATION}
from kwik.api.health import build_health_router

start(application(build_health_router()))
""")

    def test_a_router_with_keys_that_comes_after_the_constructor(self) -> None:
        """The start sees it, and asks for the class of the keys."""
        text = run_python(f"""{APPLICATION}{USER}{ROLE}{PERMISSION}
kwik_app = application()
router = kwik.routers.ApiKeyRouter(prefix="/stock")
router.get("/all")(ping)
kwik_app.app.include_router(router)
print(refusal(ModelNotDeclaredError, lambda: start(kwik_app)))
from kwik.models.plain import ApiKey
start(kwik_app)
""")

        assert "from kwik.models.plain import ApiKey" in text
        assert "/stock" in text

    def test_the_command_kwik(self) -> None:
        """Without an argument it serves kwik's own application with the plain classes, and else it takes none."""
        run_python(f"""{APPLICATION}
import sys
from unittest import mock
from kwik import __main__ as command

with mock.patch.object(command, "run") as run:
    sys.argv = ["kwik", "app.main:kwik_app"]
    command.main()
    assert not tables()
    sys.argv = ["kwik"]
    command.main()
assert tables() == THREE | {{"api_keys"}}
start(run.call_args.args[0])
""")

    def test_a_table_that_has_a_class_when_the_application_starts(self) -> None:
        """A second class for it is what it was before, and a class derived from the first one is allowed."""
        run_python(f"""{APPLICATION}{USER}{ROLE}{PERMISSION}
start(application())
assert "__main__.User" in refusal(TypeError, lambda: exec('''{USER}'''))

class Reader(User):
    __mapper_args__ = {{"polymorphic_identity": "reader"}}

assert "has started" in refusal(RuntimeError, lambda: __import__("kwik.models.plain").models.plain.ApiKey)
""")

    def test_the_first_run_of_a_runner(self) -> None:
        """It asks for the classes that are missing, before it makes a loop, and leaves the error to be repaired."""
        run_python(f"""{APPLICATION}{USER}
from kwik.runner import AsyncRunner
calls = []

async def work():
    calls.append(1)

runner = AsyncRunner(lambda: settings)
assert refusal(ModelNotDeclaredError, lambda: runner.run(work)) == refusal(ModelNotDeclaredError, check_models)
assert calls == []
{ROLE}{PERMISSION}
runner.run(work)
assert calls == [1]
""")

    def test_a_runner_without_kwiks_tables(self) -> None:
        """It runs, and a class may still come."""
        run_python(f"""{APPLICATION}
from kwik.runner import AsyncRunner

AsyncRunner(lambda: settings).run(ping)
{USER}{ROLE}{PERMISSION}
assert declared.User is User
""")


CRUD = """
from kwik import crud

# The four, each with the class of the application that it works with, and the columns of its table.
FOUR = [("users", "CRUDUsers", UserColumns), ("roles", "CRUDRoles", RoleColumns),
        ("permissions", "CRUDPermissions", PermissionColumns), ("api_keys", "CRUDApiKeys", ApiKeyColumns)]

"""
NAMES = ("CRUDUsers", "CRUDRoles", "CRUDPermissions", "CRUDApiKeys")
ALL_FOUR = f"""
{USER}
{ROLE}
{PERMISSION}
class ApiKey(ApiKeyColumns, Base):
    __tablename__ = "api_keys"

"""


class TestTheCrudClasses:
    """Which class kwik's four CRUD classes work with, and which objects the application can give."""

    def test_a_criteria_is_looked_at_when_the_object_is_made(self) -> None:
        """Not with the class statement, and not before the model is declared."""
        text = run_python(f"""
from sqlalchemy.orm import with_loader_criteria
from kwik.crud import CRUDUsers

class AppUsers(CRUDUsers):
    select_options = (with_loader_criteria(UserColumns, lambda cls: cls.surname != "x"),)

refusal(ModelNotDeclaredError, AppUsers)
{USER}{ROLE}{PERMISSION}
print(refusal(ValueError, AppUsers))
""")

        assert text.startswith("AppUsers.select_options has a with_loader_criteria(UserColumns, ...)")

    def test_without_a_parameter(self) -> None:
        """They work with the noted class, also where the class of the application says as little."""
        run_python(f"""
{CRUD}
derived = {{table: type("App" + name, (getattr(crud, name),), {{}}) for table, name, _ in FOUR}}
{ALL_FOUR}
for table, name, _ in FOUR:
    assert getattr(crud, name)().model is noted(table)
    assert derived[table]().model is noted(table)
    assert getattr(crud, f"crud_{{table}}").model is noted(table)
""")

    def test_with_the_noted_class(self) -> None:
        """An object whose class names it is taken, whether it says the class or its columns."""
        run_python(f"""
{CRUD}
{ALL_FOUR}
for table, name, columns in FOUR:
    generic = getattr(crud, name)
    class Named(generic[noted(table)]): ...
    class ByColumns(generic[columns]): ...
    assert Named().model is ByColumns().model is noted(table)
    assert getattr(crud, f"use_crud_{{table}}")(Named()).__class__ is Named
""")

    def test_before_the_other_classes(self) -> None:
        """A module that has the `User` can derive from `CRUDUsers[User]` and give that before `Role` is there."""
        run_python(f"""
from kwik.crud import CRUDUsers, use_crud_users
{USER}
class AppUsers(CRUDUsers[User]): ...

crud_users = use_crud_users(AppUsers())
{ROLE}{PERMISSION}
configure_mappers()
assert crud_users.model is User
""")

    def test_without_a_parameter_before_the_other_classes(self) -> None:
        """Then kwik looks the class up, and says which are missing."""
        assert run_python(f"""
from kwik.crud import CRUDUsers
{USER}
class AppUsers(CRUDUsers): ...

print(refusal(ModelNotDeclaredError, AppUsers))
{ROLE}{PERMISSION}
assert AppUsers().model is User
""").startswith("User, Role and Permission belong together: there is __main__.User, and no Role, Permission. ")

    def test_through_a_class_with_a_parameter_of_its_own(self) -> None:
        """What the last class names reaches kwik's, whatever else the class between them takes."""
        run_python(f"""
from kwik.crud import CRUDApiKeys, CRUDUsers, use_crud_api_keys, use_crud_users
{ALL_FOUR}
class Tenants[Tenant, Person: UserColumns](CRUDUsers[Person]): ...
class TenantKeys[Tenant, Key: ApiKeyColumns](CRUDApiKeys[Key]): ...

class AppUsers(Tenants[int, User]): ...
class AppKeys(TenantKeys[int, ApiKey]): ...
class Open(Tenants): ...
class OpenKeys(TenantKeys): ...

assert AppUsers().model is Open().model is User
assert AppKeys().model is OpenKeys().model is ApiKey
assert use_crud_users(AppUsers()).model is User
assert use_crud_api_keys(AppKeys()).model is ApiKey
""")

    def test_an_object_for_another_class_is_refused(self) -> None:
        """The error names both classes and the line to write, and the right object can still come."""
        printed = run_python(f"""
{CRUD}
{ALL_FOUR}
for table, name, _ in FOUR:
    generic, use = getattr(crud, name), getattr(crud, f"use_crud_{{table}}")
    Other = type(f"Other{{name}}", (noted(table),), {{"__mapper_args__": {{"polymorphic_identity": "other"}}}})
    class Wrong(generic[Other]): ...
    print(refusal(TypeError, lambda: use(Wrong())))
    class Right(generic[noted(table)]): ...
    assert use(Right()).model is noted(table)
""")

        assert printed.splitlines() == [
            f"use_crud_{table} takes an object for {cls}, the class of the application for the table {table}, and "
            f"__main__.Wrong is for __main__.Other{crud}: derive it from {crud}[{cls.rpartition('.')[2]}]"
            for table, crud, cls in (
                ("users", "CRUDUsers", "__main__.User"),
                ("roles", "CRUDRoles", "__main__.Role"),
                ("permissions", "CRUDPermissions", "__main__.Permission"),
                ("api_keys", "CRUDApiKeys", "__main__.ApiKey"),
            )
        ]

    def test_an_object_for_a_model_that_is_no_user_is_refused(self) -> None:
        """A type checker refuses the class, and kwik does when it is given."""
        assert "takes an object for __main__.User, " in run_python(f"""
from kwik.crud import CRUDUsers, use_crud_users
{ALL_FOUR}
class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    surname: Mapped[str]
    email: Mapped[str]
    is_active: Mapped[bool]

class Wrong(CRUDUsers[Project]): ...
print(refusal(TypeError, lambda: use_crud_users(Wrong())))
""")

    def test_an_object_that_has_missed_its_brackets_is_refused(self) -> None:
        """`CRUDUsers[Reader]()` is one for `User`, whatever a type checker says, and with `User` it is right."""
        printed = run_python(f"""
{CRUD}
{ALL_FOUR}
for table, name, _ in FOUR:
    generic, use = getattr(crud, name), getattr(crud, f"use_crud_{{table}}")
    Other = type(f"Other{{name}}", (noted(table),), {{"__mapper_args__": {{"polymorphic_identity": "other"}}}})
    made = generic[Other]()
    print(refusal(TypeError, lambda: use(made)))
    assert "write a class statement" in refusal(TypeError, lambda: made.model)
    assert use(generic[noted(table)]()).model is noted(table)
""")

        for line, table, crud in zip(
            printed.splitlines(), ("users", "roles", "permissions", "api_keys"), NAMES, strict=True
        ):
            assert line.startswith(f"use_crud_{table} takes an object for __main__.")
            assert f"[__main__.Other{crud}]" in line
            assert "write a class statement" in line

    def test_an_object_without_a_model_is_refused(self) -> None:
        """A mock has none, and neither has an object whose `__init__` does not call the one of kwik."""
        run_python(f"""
from unittest.mock import Mock
{CRUD}
{ALL_FOUR}
for table, name, _ in FOUR:
    generic, use = getattr(crud, name), getattr(crud, f"use_crud_{{table}}")
    class Silent(generic[noted(table)]):
        def __init__(self): ...
    for given in (Silent(), Mock(spec=generic), Mock(spec=generic())):
        text = refusal(TypeError, lambda: use(given))
        assert f"takes an object for __main__.{{noted(table).__name__}}, " in text, text
        assert "has no model" in text and "super().__init__()" in text, text
    fits = Mock(spec=generic, model=noted(table))
    assert use(fits).model is noted(table)
""")

    def test_a_class_for_keys_that_names_no_class(self) -> None:
        """A name in quotes, or a parameter that says nothing, is an error with what to write."""
        run_python(f"""
from kwik.crud import CRUDApiKeys
{ALL_FOUR}
class Quoted(CRUDApiKeys["ApiKey"]): ...
class Open[Key](CRUDApiKeys[Key]): ...

assert "__main__.Quoted names ForwardRef('ApiKey'" in refusal(ValueError, Quoted)
for wrong in (Quoted, Open):
    assert "class AppApiKeys(CRUDApiKeys[ApiKey])" in refusal(ValueError, wrong)
""")


class TestTheSchemasOfTheRoutes:
    """`build_api_router` looks at the classes and at the CRUD objects when it gets schemas, and only then."""

    def test_without_schemas_no_class_is_needed(self) -> None:
        """The routes are those of kwik, and a class can still come."""
        run_python(f"""
from kwik.api import PermissionSchemas, RoleSchemas, UserSchemas, api_router, build_api_router
from kwik.crud import CRUDUsers, use_crud_users

UserSchemas(), RoleSchemas(), PermissionSchemas()
assert build_api_router().routes == api_router.routes
{ALL_FOUR}
class AppUsers(CRUDUsers[User]): ...
use_crud_users(AppUsers())
""")

    def test_with_schemas_the_classes_come_first(self) -> None:
        """The error has the line to write."""
        assert "class User(UserColumns, Base)" in run_python("""
from kwik.api import UserSchemas, build_api_router
print(refusal(ModelNotDeclaredError, lambda: build_api_router(user_schemas=UserSchemas())))
""")

    @pytest.mark.parametrize(
        ("table", "name", "schemas"),
        [
            ("users", "CRUDUsers", "UserSchemas"),
            ("roles", "CRUDRoles", "RoleSchemas"),
            ("permissions", "CRUDPermissions", "PermissionSchemas"),
        ],
    )
    def test_with_schemas_the_crud_object_comes_first(self, table: str, name: str, schemas: str) -> None:
        """One that comes later is refused with the line that has built the router."""
        printed = run_python(f"""
from kwik import api, crud
{ALL_FOUR}
import inspect
line = inspect.currentframe().f_lineno + 1
api.build_api_router({table[:-1]}_schemas=api.{schemas}())
print(line, refusal(RuntimeError, lambda: crud.use_crud_{table}(crud.{name}())))
""")
        line, _, told = printed.partition(" ")

        assert told.startswith(f"use_crud_{table} comes too late: ")
        assert f"first at <string>:{line}. " in told


def test_the_columns_that_issue_takes() -> None:
    """A synonym, an expression and a hybrid property are none; audit columns and second names are kwik's."""
    run_python("""
from sqlalchemy import func
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import column_property, synonym
from kwik.crud import crud_api_keys
from kwik.models import RecordInfoMixin
from kwik.models.plain import Permission, Role, User

class ApiKey(ApiKeyColumns, RecordInfoMixin, Base):
    __tablename__ = "api_keys"
    note: Mapped[str] = mapped_column(server_default="")
    remark = synonym("note")
    shout = column_property(func.upper("shout"))

    @hybrid_property
    def memo(self) -> str:
        return self.note

    @memo.inplace.setter
    def _set_memo(self, value: str) -> None:
        self.note = value

ApiKey.digest = column_property(ApiKey.__table__.c.key_hash)

def issue(name):
    # Without a session, which nothing that is refused comes to use.
    return asyncio.run(crud_api_keys.issue(name="till", user_id=1, context=None, columns={name: "given"}))

for name in ("remark", "shout", "memo"):
    assert refusal(TypeError, lambda: issue(name)) == f"ApiKey has no column for: {name}"
for name in ("digest", "creator_user_id", "creation_time"):
    assert refusal(TypeError, lambda: issue(name)) == f"kwik sets these columns itself: {name}"
""")
