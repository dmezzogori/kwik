---
title: Models of your own
description: Your classes for the tables of users, roles, permissions and API keys, with columns and relationships of yours
---

# Models of your own

Kwik works with users, roles, permissions and API keys, and the classes for these tables belong to your application. Kwik has their columns, and you declare the classes, with whatever columns and relationships you add. For a table to which you add nothing there is a class without additions:

| Table | The columns of Kwik, from `kwik.models` | The class without additions, from `kwik.models.plain` |
|---|---|---|
| `users` | `UserColumns` | `User` |
| `roles` | `RoleColumns` | `Role` |
| `permissions` | `PermissionColumns` | `Permission` |
| `api_keys` | `ApiKeyColumns` | `ApiKey` |

An application that adds nothing has this in the module with its models:

```python
from kwik.models.plain import ApiKey, Permission, Role, User

__all__ = ["ApiKey", "Permission", "Role", "User"]
```

The `__all__` keeps a linter from [taking the import out](#rules). Leave `ApiKey` out if your application has no API keys, and never had the table: without the class Alembic drops it. An application that uses none of the four tables has none of these imports, and then none of the tables either.

## An example {#example}

The users of this application work for a company and in departments. The other classes are those of Kwik:

```python
# myapp/models.py
from kwik.models import Base, RecordInfoMixin, UserColumns
from kwik.models.plain import ApiKey, Permission, Role
from sqlalchemy import Column, ForeignKey, Table
from sqlalchemy.orm import Mapped, mapped_column, relationship

__all__ = ["ApiKey", "Department", "Permission", "Project", "Role", "User"]

memberships = Table(
    "memberships",
    Base.metadata,
    Column("user", ForeignKey("users.id"), primary_key=True),
    Column("department", ForeignKey("departments.id"), primary_key=True),
)


class Department(Base):
    __tablename__ = "departments"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


class User(UserColumns, Base):
    __tablename__ = "users"

    company: Mapped[str] = mapped_column(server_default="")  # empty for somebody without one
    departments: Mapped[list[Department]] = relationship(secondary=memberships, lazy="raise")


class Project(Base, RecordInfoMixin):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
```

- **Give a column of yours a default, let it be NULL, or give Kwik a value.** Kwik creates users too, and knows nothing of your column there: for [the first administrator](authentication.md#first-administrator) the seed takes `columns`, and for the users of your tests you override the fixture [`kwik_user_columns`](testing-fixtures.md#user-columns). A column of a role or a permission needs a default or NULL. Its routes know your columns when you give them [your schemas](#schemas).
- **`lazy="raise"`** makes a relationship that nobody has loaded raise an error that names it, as those of Kwik do, except `user` of an API key, which comes with the key. See [Relationships in responses](writing-endpoints.md#relationships).

Name your class in the brackets of `CRUDUsers`, and what its methods take and return is your `User`:

```python
# myapp/users.py
from kwik.crud import CRUDUsers, MaybeUserCtx, use_crud_users
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from myapp.models import User


class AppUsers(CRUDUsers[User]):
    select_options = (selectinload(User.departments),)

    async def of_company(self, company: str, *, context: MaybeUserCtx) -> list[User]:
        statement = select(User).where(User.company == company, User.company != "").order_by(User.name)
        return list(await context.session.scalars(statement))


crud_users = use_crud_users(AppUsers())
```

People without a company are not colleagues of each other, so `of_company` finds nobody for an empty one.

Kwik reads the user of a request through this object, so with these `select_options` each user has the departments loaded. That is one more statement for each request with a user, and two more for one with an API key, whose user is read again with the options. [`list_options`](autocrud.md#options) can load less for lists of users, and change nothing for the user of a request. [The users, roles and permissions of Kwik](autocrud.md#parts) says more about `use_crud_users`, and `CRUDRoles[Role]`, `CRUDPermissions[Permission]` and `CRUDApiKeys[ApiKey]` work in the same way. Without a class in the brackets they work with yours too, and only a type checker does not know it.

## Types for your endpoints {#types}

`current_user` and `UserContext` of `kwik.dependencies` give an endpoint your user. A type checker cannot know that: for it this is somebody with the columns of Kwik, and `context.user.company` is an error. So declare the two for your class, once:

```python
# myapp/dependencies.py
from typing import Annotated

from fastapi import Depends
from kwik.crud import Context
from kwik.dependencies import get_current_user, get_user_context

from myapp.models import User

type UserCtx = Context[User]

CurrentUser = Annotated[User, Depends(get_current_user)]
UserContext = Annotated[UserCtx, Depends(get_user_context)]
```

They are the dependencies of Kwik, so the user is loaded once for a request, whichever names its endpoint and its other dependencies use.

```python
# myapp/projects.py
from kwik.crud import AutoCRUD
from kwik.routers import AuthenticatedRouter
from pydantic import BaseModel

from myapp.dependencies import CurrentUser, UserContext, UserCtx
from myapp.models import Project
from myapp.users import crud_users


class ProjectDefinition(BaseModel):
    name: str


class ProjectProfile(BaseModel):
    name: str
    creator_user_id: int


class Me(BaseModel):
    company: str
    departments: list[str]


class ProjectCRUD(AutoCRUD[UserCtx, Project, ProjectDefinition, ProjectDefinition, int]): ...


crud_projects = ProjectCRUD()
router = AuthenticatedRouter(prefix="/projects")


@router.get("/me")
async def read_me(user: CurrentUser) -> Me:
    return Me(company=user.company, departments=[department.name for department in user.departments])


@router.get("/colleagues")
async def read_colleagues(context: UserContext) -> list[str]:
    users = await crud_users.of_company(context.user.company, context=context)
    return [user.name for user in users]


@router.post("/", response_model=ProjectProfile)
async def create_project(project_in: ProjectDefinition, context: UserContext) -> Project:
    return await crud_projects.create(obj_in=project_in, context=context)
```

- **`Context[User]` fits wherever Kwik takes a context of its own**, as in `crud_users.get`. A context of Kwik does not fit where you ask for `Context[User]`.
- **For a model with audit columns** `AutoCRUD` takes a context whose user is of one class with the columns of Kwik: `UserCtx` of `kwik.crud`, `Context[User]`, or a name that you give it. `Context[User | Reader]`, with two classes, is refused. With `Context[User | None]`, `MaybeUserCtx`, `NoUserCtx` or `Context` without a class it raises a `ValueError`, since there may be nobody to write into them.

### What a type checker sees {#type-checker}

- **Import `crud_users` from your own module.** `kwik.crud.crud_users` is the same object, but for a type checker it returns `UserColumns`, the columns of Kwik alone.
- **Name the class: `CRUDUsers[User]`.** An override of `permission_names(self, *, user: User, context: ...)` in a class that is derived from `CRUDUsers` alone is an error, since the method has to take every user with the columns of Kwik.
- **What comes from another table has the columns of Kwik**: `user.roles` and `crud_users.get_roles(...)` are lists of `RoleColumns`. At run time they are objects of your class.
- **The user of the context of an override has the columns of Kwik too.** Before you read a column of yours there, narrow it with `isinstance(context.user, User)`, which is False where there is no user.
- **This holds for the plain classes too.** `current_user` is not a `User` of `kwik.models.plain` for a type checker. A function of yours that gets `context.user` takes a `UserColumns`, or the endpoint has a `UserContext` as above.
- **Write a class statement for the class in the brackets**, also for an empty one: `class AppUsers(CRUDUsers[User]): ...`. Python tells `CRUDUsers[Reader]()` what is in the brackets when the object is made already. Such an object raises a `TypeError` as soon as it needs the class, unless that is the one which Kwik has found without the brackets.

## What you give Kwik {#parts}

Your objects and settings take the place of those of Kwik in the same way, each with one call beside your models:

| For | Your application, once | A test, for a block | Without it |
|---|---|---|---|
| Users | `crud_users = use_crud_users(AppUsers())` | `using(crud_users=AppUsers())` | `CRUDUsers` |
| Roles | `crud_roles = use_crud_roles(AppRoles())` | `using(crud_roles=AppRoles())` | `CRUDRoles` |
| Permissions | `crud_permissions = use_crud_permissions(AppPermissions())` | `using(crud_permissions=AppPermissions())` | `CRUDPermissions` |
| API keys | `crud_api_keys = use_crud_api_keys(AppApiKeys())` | `using(crud_api_keys=AppApiKeys())` | `CRUDApiKeys` |
| Settings | `settings = use_settings(Settings)` | `using(settings=Settings(...))` | None: `Kwik` and `AsyncRunner` need an argument |

The functions for the first four are in `kwik.crud`, `use_settings` is in `kwik.settings`, and `using` in `kwik.testing`. Each call returns an object that hands on to what is in use, so what a test replaces is replaced for every module that has imported it. `use_settings` takes the class and not an instance, since settings are made at the first read. [Settings](writing-endpoints.md#use-settings) says which ones a request has.

## Your columns in the routes of Kwik {#schemas}

Kwik's own routes take and show your columns with schemas of yours, each derived from the one of Kwik:

```python
# myapp/schemas.py
from kwik.schemas import Given, UserProfile, UserProfileUpdate, UserRegistration
from pydantic import BaseModel, ConfigDict


class DepartmentProfile(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str


class AppRegistration(UserRegistration):
    company: str


class AppUpdate(UserProfileUpdate):
    company: Given[str] = None


class AppProfile(UserProfile):
    company: str
    departments: list[DepartmentProfile]
```

```python
# myapp/api.py
import myapp.users  # noqa: F401 - with `use_crud_users`, which comes before the routes are built
from fastapi import APIRouter
from kwik.api import UserSchemas, build_api_router

from myapp.projects import router as projects_router
from myapp.schemas import AppProfile, AppRegistration, AppUpdate

api_router = APIRouter()
api_router.include_router(
    build_api_router(user_schemas=UserSchemas(registration=AppRegistration, update=AppUpdate, profile=AppProfile))
)
api_router.include_router(projects_router)
```

Now `POST /users/` needs a company, `PUT /users/{user_id}` can change it, and every answer with a user has it, with the departments that the `select_options` of `AppUsers` load. Nobody changes their own company: it decides which colleagues somebody sees, so it is not in a `self_update`, and `PUT /users/me` takes what it took before.

[Your schemas in the routes of Kwik](writing-endpoints.md#own-schemas) has the places for roles and permissions too, and what is refused. For an endpoint of your own, `crud_users.create` and `crud_users.update` write [each column that your schema declares](autocrud.md#declared-columns).

- **Whoever may send a schema may set its columns.** If a column decides what somebody may do, as a level that your `permission_names` reads, the [escalation guard](authentication.md#rights-by-column) refuses a write that gives the account or the caller a permission that the caller lacks, through `crud_users` or through an object of another class of yours that is derived from `CRUDUsers`. Leave such a column out of `self_update` all the same: nobody has to lower themselves.
- **The guard sees permissions and nothing else.** A column that decides which rows somebody sees, as the company here, is no permission. So whoever may send it can set it to anything, and it does not belong in `self_update`.
- **A column of a role that `permission_names` reads is a right**, for everybody who is in the role. [Columns that give rights](authentication.md#rights-by-column) says who may set it, and who may assign and activate such a role.
- **A column that a schema writes is a plain attribute**, those that Kwik has for a user included. A synonym with a descriptor over a private attribute cannot be used for it. What such a pair is for, SQLAlchemy's `@validates` does.

## The rules {#rules}

- **Declare the classes beside your models**, in a module that is imported before the application starts and before a task runs. Python reads the class, and Kwik notes it. Kwik looks it up when its own code runs, and never while a module is imported.
- **An import of a plain class has to stay, and to run.** Ruff takes an import out that nothing uses (`F401`), and moves one that only annotations use under `if TYPE_CHECKING:` (`TC002`), where it declares nothing. For `ApiKey` no error says so unless a route takes API keys, and the next migration drops the table. So name the classes in the `__all__` of the module with your models, as above: ruff leaves the import alone then. Where you import that module only for what it declares, as in the `env.py` below, `# noqa: F401` does the same.
- **The name of the table is fixed**, since foreign keys go by it: `users`, `roles`, `permissions` and `api_keys`. The base is `kwik.models.Base`, or a class that is derived from it with the same metadata. The schema is that of `Base.metadata`.
- **There is one class for each table.** A second one is a `TypeError` that names both, and so is `kwik.models.plain.User` beside your own. Import the plain classes by name, and only those that you have not declared. A class that is derived from yours, as `Reader(User)`, is none for the table.
- **`User`, `Role` and `Permission` belong together**, and `ApiKey` needs the three. Some of them alone raise a `ModelNotDeclaredError` that has the lines to write.
- **An application does not start without a class that its routes need**: `User` for a route that asks who is calling and for the login, the users, the roles and the permissions of Kwik, and `ApiKey` for a route that takes API keys. After the start no class can come for a table that has none.
- **`use_crud_users` takes an object for your class only.** With `class AppUsers(CRUDUsers[Reader])` it is a `TypeError` that names both classes. The other three functions do the same.
- **A role has no `user_count` of yours**, since Kwik sets that: the number of users who have the role.
- **No column takes the place of a relationship of Kwik**, and no expression or synonym: `roles` of a user, `users` and `permissions` of a role, `roles` of a permission, and `user` of an API key; nor that of the property `permissions` of a user. It is an error when Python reads the class. Give the attribute another name; the column in the database can keep this one, as with `role_names = mapped_column("roles")`, or `role_names = __table__.c.roles` in a class with a `__table__` of its own. For a column `roles` there, SQLAlchemy raises the error itself, which says that the column conflicts with a property, and not this line.

`UserRole` and `RolePermission`, the tables between the three, stay in `kwik.models`. They are mapped when the third class is there, so import your models before you use one of the two at the top of a module. A class with [`AuthSessionColumns`](authentication.md#session-table) or [`LinkedLoginColumns`](authentication.md#linked-logins) comes after the `User` as well.

## Migrations {#migrations}

Alembic compares the database with the classes that it finds. A table without a class is one to drop for it, so ask Kwik whether they are complete:

```python
# migrations/env.py: these lines are for where Alembic asks for the metadata
import myapp.models  # noqa: F401 - for the classes that it declares
from kwik.models import Base, check_models

check_models()
target_metadata = Base.metadata
```

`check_models()` raises when `User`, `Role` or `Permission` is missing and another one of the four classes is there. It says nothing when only `ApiKey` is missing, nor when all four are, as without the import of `myapp.models`. Read what Alembic has written before you run it.

## In tests {#tests}

The `conftest.py` imports your models, directly or with your application. The fixtures of [`kwik.testing`](testing-fixtures.md) then work with your classes: `admin_user` is a `User` of yours. A column without a default gets its value from [`kwik_user_columns`](testing-fixtures.md#user-columns). `using` takes an object for the length of a test, see [Another object in a test](autocrud.md#replacing-in-tests).

## Limits {#limits}

- **No dataclasses.** `UserColumns` and the other three cannot be combined with SQLAlchemy's `MappedAsDataclass`.
- **The order of the bases** is `(UserColumns, Base)` for a type checker. At run time the other one works too.
- **With one or two of the three classes nothing works.** Each use of any model of the process then raises a `ModelNotDeclaredError`, also of one that has nothing to do with users, until the others are there.
- **The start looks at the routes as they are declared.** An override in `app.dependency_overrides` that needs one of the classes is found at its first request.
