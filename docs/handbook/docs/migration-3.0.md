---
title: Migrating to kwik 3.0
---

# Migrating to kwik 3.0

This page is about what an application changes to move from kwik 2.9 to 3.0.

## Before you begin

Start from kwik 2.9, with the tests of your application passing. An application on an earlier version goes there first:
the [changelog][changelog] has the steps.

## Python 3.14

kwik 3.0 needs Python 3.14 or later. Move your application to Python 3.14 first, while it is still on kwik 2.9, whose
test suite passes there, and to kwik 3.0 afterwards. If your lock file is from the time of Python 3.12, update it before
that: some of its packages may have no wheel for 3.14.

The lowest versions of some packages rose with Python 3.14: `pydantic` 2.12, `greenlet` 3.2.3, `psycopg` 3.2.10, and,
for the extra `testing`, `pytest` 8.4.2. `fastapi` 0.165.2 is the lowest one now, where it was 0.164.0: with an older one
and `opentelemetry` 1.46 or later, which deprecates a module that it imports, `import kwik` is an error where warnings
are errors, as in tests with `-W error`.

Your own code can keep `from __future__ import annotations`.

Code that reads the annotations of kwik may need a change. Some of them name what kwik imports for type checkers only,
and for a function or a class of kwik that has such a name, as `Kwik`, `Email`, `AutoCRUD` or `Context`:

- `inspect.signature` and `typing.get_type_hints` can raise a `NameError`.
  `inspect.signature(it, annotation_format=Format.FORWARDREF)` and `typing.get_type_hints(it, format=Format.FORWARDREF)`
  do not, with `Format` from `annotationlib`.
- On Python 3.14.0, `mock` with `autospec=True` on something of kwik fails for the same reason. It works on 3.14.4, so
  use the newest 3.14.

## Models {#models}

`User`, `Role`, `Permission` and `ApiKey` are classes of your application now. kwik has their columns, and no longer maps
a table by itself. An application that adds nothing to them imports kwik's plain classes:

```python
# kwik 2.9
from kwik.models import ApiKey, Permission, Role, User

# kwik 3.0
from kwik.models.plain import ApiKey, Permission, Role, User

__all__ = ["ApiKey", "Permission", "Role", "User"]  # so that a linter leaves the import alone
```

With all four imports the tables are the same but for one column, which [may be NULL now](#without-a-password). Import
`ApiKey` too when no route of yours takes API keys: kwik 2.9 made the table `api_keys` for every application, and
without the class the next `alembic revision --autogenerate` drops it.

An application that has columns of its own for a user [declares the class][own-models] in place of that import, and
imports its own class wherever it imported the one of kwik:

```python
from sqlalchemy.orm import Mapped, mapped_column

from kwik.models import Base, UserColumns
from kwik.models.plain import ApiKey, Permission, Role

__all__ = ["ApiKey", "Permission", "Role", "User"]


class User(UserColumns, Base):
    __tablename__ = "users"

    company: Mapped[str] = mapped_column(server_default="")
```

- **Write it beside your models**, in a module that is imported before the application starts and before a task runs.
  Each class is mapped when Python reads it, and those of `kwik.models.plain` when their name is imported. kwik looks
  the class up when its own code runs.
- **`User`, `Role` and `Permission` belong together**, and `ApiKey` needs the three. With only some of them an
  application does not start, and the first `AsyncRunner.run` raises: a `ModelNotDeclaredError` has the lines to write.
  `User` is needed when a route asks who is calling or is one of kwik's own, as the login, and `ApiKey` when a route
  takes API keys. An application that uses none of the four imports none, and then has
  none of their tables in `Base.metadata`.
- **The import has to stay, and to run.** Ruff takes an import out that nothing uses (`F401`), and moves one that only
  annotations use under `if TYPE_CHECKING:` (`TC002`), where it declares nothing. Without `User` an application that
  needs it does not start. Without `ApiKey` no error comes unless a route takes API keys, and the next migration drops
  the table. So import the classes in the module with your models, and name them in its `__all__`, as above: ruff leaves
  the import alone then.
- **In the `env.py` of Alembic** import the module with the models, with `# noqa: F401` for the same reason, and call `check_models()` from `kwik.models` after
  that. Without a class, `alembic revision --autogenerate` writes a migration that drops its table. `check_models()`
  raises when `User`, `Role` or `Permission` is missing and another one of the four classes is there. It is silent when
  only `ApiKey` is missing, and when all four are, as in an `env.py` that does not import the module with the models. So
  read the first migration that Alembic writes after the change: it should drop none of these tables.
- **There is one class for each table**, with the name of the table that kwik has, on `kwik.models.Base`. A role has
  no `user_count` of its own, since kwik sets that. No column, expression or synonym takes the place of a relationship of
  kwik, as `roles` of a user, or of the property `permissions` of a user. A class that breaks one of these rules is an
  error when Python reads it, and so is `kwik.models.plain.User` beside a `User` of your own. A column in the
  database can have such a name, if the attribute has another one: `role_names = mapped_column("roles")`, or
  `role_names = __table__.c.roles` in a class with a `__table__` of its own. For a column `roles` there the error is that
  of SQLAlchemy, which says that the column conflicts with a property, and not this line. A class that is
  derived from yours, as `Reader(User)`, is none for the table.
- **`UserRole` and `RolePermission`** are still in `kwik.models`. They are mapped when the third of `User`, `Role` and
  `Permission` is there, so import these before you use one of the two in a statement at the top of a module.
- **A model with `AuthSessionColumns`** comes after the `User`.
- **A pickle of a user that kwik 2.9 has made**, or of a role, a permission or an API key, is an `ImportError` when 3.0
  reads it, since it looks for the class in `kwik.models`. If a cache or a queue of yours has such objects, empty it with
  the release.
- **Your tests** import the module with the models in the `conftest.py`, as the fixtures of `kwik.testing` need them.
  In an application without kwik's tables `session` and `client` work without the seeded users. A test that reads or
  sets an attribute of `admin_user` or `regular_user` gets a `ModelNotDeclaredError` then, and `admin_context`, the
  factories and `Scenario` raise it at once. An override of the two users works there too.

For a type checker the functions of kwik return `UserColumns`, `RoleColumns` and so on, where they returned `User` and
`Role`. This holds for the plain classes too. So a type checker finds places that were right with kwik 2.9, though they
still run:

- **A class that is derived from `CRUDUsers`** names yours in brackets now, or an override of a method with
  `user: User` is an error: `class AppUsers(CRUDUsers[User])`. What its methods take and return is your `User` then. The
  same goes for `CRUDRoles[Role]`, `CRUDPermissions[Permission]` and `CRUDApiKeys[ApiKey]`. `NewApiKey` has the class of
  the key in brackets.
- **An endpoint that hands `context.user` to a function for a `User`** needs a context with your class. Write
  `type UserCtx = Context[User]`, and `Annotated[UserCtx, Depends(get_user_context)]` in place of `UserContext`; for
  `current_user` it is `Annotated[User, Depends(get_current_user)]`. Or let the function take a `UserColumns`.
  [Types for your endpoints][own-types] has the lines.

`AutoCRUD` takes `Context[User]` for a model with audit columns, as it takes `UserCtx`.

What `create` and `update` of `crud_users`, `crud_roles` and `crud_permissions` write goes by
[what the schema declares][declared-columns]. With the schemas of kwik nothing changes. For a schema of your own, look at
these points:

- **`crud_users.create` writes every column that the schema declares.** kwik 2.9 wrote `name`, `surname`, `email`,
  `is_active` and the hash, and left the others out without a word. Code that sets the column after the call is no longer
  needed. If a client should not set it, take the field out of the schema. A default of the schema is written too, also
  when the client has not sent the field, so the default of the database counts only for a column that the schema does not
  declare.
- **A field for `id`, `hashed_password` or an audit column is a `TypeError`**, if the class has that column. `create` of
  `crud_users` passed over it before, and `update` wrote it. Hand such a value to `create_from_values` or
  `update_from_values`. These two write all that they are given, so an override that calls them takes the fields that it
  means out of the schema [by their names][declared-columns], and not the whole `model_dump()`.
- **What is in the dump of a schema and is no field of it is not written any more**, as an extra of `extra="allow"`, a
  computed field or a name that a serializer adds. Declare the field.
- **A field for a synonym of a column, or for a hybrid property with a setter, is a `TypeError`.** `update` wrote the
  column through it before. Declare the column by the name of its attribute, or write the value in an override, with
  `update_from_values`. A second attribute for a column of kwik, as `login` for the column of `email`, is one too.
- **A plain property with a setter and an association proxy are passed over**, where `update` of 2.9 called `setattr`.
- **`create` of `crud_roles` and `crud_permissions` passes over a field that the class does not have**, where it raised
  a `TypeError`.

An update that has only a null is one now: `AtLeastOneFieldMixin`, `UserProfileUpdate`, `RoleUpdate` and `UserSelfUpdate`
count what the client has sent, and no longer what has a value. So `{"team_id": null}` takes the value away, where the
answer was a 422. A default of the schema does not count as sent. The fields of kwik refuse a null as before. In a schema of
your own that is derived from one of these, a field such as `name: str | None = None` takes a null also if its column needs
a value, and the database refuses that, which is a 500. Together with another field it was so before. Write
`name: Given[str] = None` there, with `Given` of `kwik.schemas`: the client may leave it out, and a null is a 422.

The routes of kwik are the same until you give `build_api_router` [schemas of yours][own-schemas]. Some things are new for
a route of your own that calls one of their functions with a schema of yours:

- **`update_myself` takes the schema for an update**, as `update_schema=AppUpdate`. Without it that is
  `UserProfileUpdate`, and a field of your schema that this does not have is a `TypeError`, where it was left out without
  a word. So is a field `is_active`, which 2.9 wrote. The values are not validated a second time. The password is asked
  for when the email that would be written is another one, also if a serializer or an alias puts it there.
- **`create_role`, `update_role`, `create_permission` and `update_permission`** answer with a 403 when the client sends a
  column of yours and the caller does not have both `role_update` and `permission_update`. In an update the value that
  is stored already passes, and is not written.
- **`update_user`, `update_role` and `update_permission` go by what would be written.** A default of your schema that
  the client has not sent, as `is_active: bool = False`, no longer counts as a deactivation. A null counts as one, where
  your column takes it.

A class of `crud_users` that replaces `permission_names`, `dormant_permission_names` or `get_permissions` gets [a guard
at each write of a user][rights-by-column], since a column may decide about rights there. With kwik's own rule it sends
nothing. With such a class these points are new, unless `PRIVILEGE_ESCALATION_GUARD` is off:

- **`create`, `update`, `create_from_values` and `update_from_values` raise an `AccessDeniedError`**, a 403, when the
  write gives the account or the user of the context a permission that this user lacks. A creation is refused too, if
  the new account holds anything that its creator lacks. Putting a user into a role and taking one out are refused when
  your rule gives the user or the caller such a permission for it, and a change of a role when it gives the caller one.
  The rule of `crud_users` counts also for a write through an object of another class derived from `CRUDUsers`.
  A script or a task that writes as a user without rights of their own takes `Context(session=session, user=None)`,
  with which nothing is checked.
- **Each such write runs in a savepoint, and your methods are called more often**: for the account and for the user of
  the context, before and after. Both are read again with the `select_options`. An override that commits or rolls back
  the session gets an `InvalidRequestError`, and what it has committed stays, without having been looked at. Use
  [`after_commit`][after-commit] for what has to wait, and leave the commit to the caller. The time of such a write
  grows with the number of objects that the session holds: let an import in the name of a user work in portions.
- **Activating a role and assigning an inactive one need `role_update` and `permission_update` together**, if your
  class for roles has columns of yours.

A class that replaces `has_permissions` and none of the three has no such guard, since that method does not say what
somebody holds. Without a `permission_names` of its own, a class with another `has_permissions` cannot have columns of
yours in the `user_schemas` of `build_api_router`: that is a `ValueError` until its rule is in
[`permission_names`][permission-source].

`create_from_values` and `update_from_values` of `crud_users` raise a `DuplicatedEntityError` for an email that
somebody has, as `create` and `update` do. It was an `IntegrityError`, which ended the transaction. Code that catches
the one has to catch the other now. For that they run in a savepoint, which is two statements more for each call, also
with kwik's own rule.

The `select_options` of `crud_users`, `crud_roles` and `crud_permissions` count in more places: for the user of an API key,
and for the lists of users, roles and permissions [that belong to each other][options], as `GET /roles/{id}/users`, if
the class has no `list_options`. Each of these sends the statements that the options need. Options that leave rows out
leave them out there too.

`get` with `select_options`, `create` and `update` read [only their own row][held] again. kwik 2.9 read every
row again that the options reach, and unloaded the relationships of these rows that the options do not name. What changes
for a related row that the session holds already:

- **It keeps what it has loaded**, and a change that is not saved yet, also with autoflush off. A `refresh` that loads
  such a relationship again after an update still works, and is no longer needed.
- **It keeps the values of its columns too**, when somebody else has written them since. Where your code calls `get` to
  see the current values of a related row, write `await session.refresh(row)` for that row, which unloads its relationships.
- **A rule about rights that reads related rows**, as a `permission_names` that goes by `user.roles`, sees them as the
  session holds them. This matters where a session stays open for long, as in a stream: ask again through
  [`authenticate_from_payload`][open-connections], which reads them all again, or take a new session for each check.
  As in kwik 2.9, that check unloads from these rows the relationships that the options do not name.

A change of the row itself that is not saved yet stays too where the session does not flush it first, with autoflush off
or in a `before_flush` handler. kwik 2.9 dropped it there. An object with such a change is [not read again][held], so its
other values are those that it had.

A CRUD class has [options for each purpose][options] now, and `select_options` no longer load before a write. This may
need a change of your classes:

- **An override of `get`, `get_if_exist` or `_get` needs the argument `options`**, and has to hand it on. Without it the
  class is a `TypeError` that has the line to write. In a class for roles or permissions the same goes for `delete`,
  whose default is an empty tuple. An override with `**kwargs` takes it already. A function that a test puts in the
  place of one of these methods needs it too:

    ```python
    async def get(self, *, entity_id, context, options=None):
        return await super().get(entity_id=entity_id, context=context, options=options)
    ```

- **An inner join in the `select_options`**, as `joinedload(Product.brand, innerjoin=True)`, no longer keeps a row without
  a partner from a write: `delete` deletes it, and `update` changes it and then raises the `NoResultFound` of SQLAlchemy.
  kwik cannot tell that the option leaves rows out. Add a [`with_loader_criteria`][criteria] that says which rows there
  are. In a class that has replaced `get`, `get_if_exist`, `_get` or `_all` the join still counts, since its writes ask
  for the row with the `select_options`.
- **An override of `_all` that leaves rows out** counts in every call now, also in a class without `select_options`, where
  `get`, `update` and `delete` did not ask it.
- **`delete` returns the object without the relationships of `select_options`.** Where the answer
  [shows one][options], give the call `options=crud_products.select_options`.
- **`update` and `update_from_values` load the `update_options` before they write**, where they loaded the
  `select_options`. A class that has replaced `get`, `get_if_exist`, `_get` or `_all` still loads the latter, and has
  nothing to change here. In another one, name there a relationship that is read while the update sets the values, as by a
  `@validates`, and a many-to-one with `delete-orphan` that it sets. Without them an update takes an object that the
  session holds as it is, where kwik 2.9 read it again first if the class had `select_options`. `delete` does the same
  in a call without `options`; with `options` that load something it reads the row again first, as kwik 2.9 did. This
  matters if somebody else has written the row since, and is what a class without options has always done:
    - If the update sets the value that the object still has, nothing is written, and for a row that is gone it raises
      the `NoResultFound` of SQLAlchemy, or `EntityNotFoundError` with a `with_loader_criteria` in the `select_options`.
    - Otherwise, if the version of a model with a `version_id_col` has risen, both raise the `StaleDataError` of
      SQLAlchemy.
    - Otherwise, if the row is gone, `update` raises a `StaleDataError`, where it was `EntityNotFoundError`. `delete`
      raises one for a model with a `version_id_col`, and for another one returns the object, with a warning of
      SQLAlchemy. With a `with_loader_criteria` in the `select_options` both still raise `EntityNotFoundError`.

    In a class with `select_options`, where your code may hold such an object, call
    `await crud_products.get_if_exist(entity_id=product.id, context=context)` before the write: that reads the row again
    with them, or raises `EntityNotFoundError`.

- **An update that [replaces a collection][replace], or the object of a one-to-one, reads the old rows itself**, all of
  them. kwik 2.9 went by what the object had loaded, so a collection had to be in the `select_options`, and rows that the
  object did not have stayed behind. Look at each `update` and `update_from_values` that sets one:
    - If the `select_options` or `update_options` leave some of these rows out, with a `with_loader_criteria` for their
      class or with an `and_()`, as `selectinload(Product.reviews.and_(...))`, it is a `TypeError`. The rows that were
      left out stayed behind before. Write the rows one by one, with the class for them, or replace them through a class
      whose options do not leave any out.
    - A row **behind** the old ones that a `with_loader_criteria` of these options hides, as a comment of a review, is not
      deleted unseen with it. If such a row refers to the old one, PostgreSQL then refuses the update, with an
      `IntegrityError`, unless the database deletes such rows itself by an `ON DELETE`.
    - What waits in the session is flushed first, also with autoflush off. If your code adds the new rows to the session
      itself, and their foreign key cannot be null, it is an `IntegrityError`, as it was before with autoflush on in a
      class with `select_options`: leave it to the update to add them.
    - If the row is gone, and the session still holds its object, it is the `NoResultFound` of SQLAlchemy.

- **A `with_loader_criteria` in the `select_options` of `crud_users` keeps somebody from signing in.** The login with a
  password, the link for a forgotten password and the reset found such a user before, though `get` did not. If it hides
  the user with the email `FIRST_SUPERUSER`, and nobody else administers access control, `seed_admin_user` raises a
  `DuplicatedEntityError`, and an application that has it as its `seed_db` does not start: let the criteria show that
  user.
- **A `with_loader_criteria` for a mixin or a base class of the model needs `include_aliases=True`**, in the
  `select_options` and `list_options`, and so does one for a mixin that only related rows have. Without it SQLAlchemy
  leaves it out of a select of such a class, so a CRUD class of kwik 2.9 showed and changed the rows that it was meant to
  hide. Now it is a `ValueError` when the CRUD object is made. With `include_aliases=True` these rows are gone from every
  call, so look at what still expects them.
- **`filtered` applies the `with_loader_criteria` of the class** for lists, where it showed every row that the search and
  the filters let pass. What a criteria says about the model is a condition in `WHERE`, so it holds inside of another
  statement too, and with an outer join to the model the rows without a partner go. A statement that does not select from
  the model itself, as one with an alias of it alone, is a `TypeError` then: [select from the model][own-statement].
- **`list_options` and `update_options` have a meaning for kwik.** If a class of yours has an attribute of such a name
  for something else, give it another one. In a mixin that stands behind `AutoCRUD` among the base classes it is hidden
  by that of kwik: put the mixin first.

**kwik looks some rows up with `options=()`.** `GET /roles/{id}/permissions`, `/available-permissions` and `/users`,
`GET /permissions/{id}/roles` and `/available-roles`, the `POST` and `DELETE` routes under `/roles/{id}/permissions` and
`/roles/{id}/users`, `PUT /roles/{id}` and `PUT /permissions/{id}` read so the role, the permission or the user that a
request names. Such a lookup loads only what the mapping itself loads: no deferred column, and no relationship that only
options load. An attribute that a `with_expression` fills is None there, or its `default_expr`, without an error. A row
that the session holds already keeps what it has, and a `with_loader_criteria` counts as before.

The two `PUT` routes read with the `select_options` as before when the client sends a column of yours. Where you have
replaced `get_permissions_assigned_to`, the routes that ask it, themselves or through the
[escalation guard][escalation], read the role with them too, and `POST /roles/{id}/users` and
`DELETE /roles/{id}/users/{id}` read the user with them.

The shorter lookups save statements. These points may need a change of your classes:

- **An override of `get_if_exist` or `get` gets `options=()` from them.** One that reads a relationship or a deferred
  column of the row, or goes by a `with_expression`, adds it to the options that it hands on, [as before a write][overriding].
- **Some methods of yours get such a row**: `get_permissions_assignable_to`, `get_users_with`, `assign_permission`,
  `remove_permission`, `assign_user`, `remove_user`, `remove_all_permissions` and `remove_all_users` of `crud_roles`,
  and `get_roles_assignable_to` and `get_roles_assigned_to` of `crud_permissions`, the latter not when the guard asks
  it. Load there what they read, as with `await context.session.refresh(role, ["permissions"])`, or `["level"]` for a
  deferred column of yours. A `refresh` does not fill a `with_expression`: add it in an override of `get_if_exist`,
  whose row these methods get.
- **In a class that [leaves rows out][criteria]**, a `refresh` shows the hidden ones of a row that the session held
  before: read the row with `get` and the options, as shown there. A role that the session holds with the relationship
  loaded, as the caller's own roles may be, keeps what it has loaded, hidden rows too, even with `get`: your method then
  selects the rows itself, with the `with_loader_criteria` in its statement.
- **The [escalation guard][escalation] counts the stored assignments besides what an override of
  `get_permissions_assigned_to` or `get_roles_assigned_to` gives.** You have to change something only if yours leaves a
  permission or a role out on purpose: a caller who lacks the permission can get a `403` now where they got a `200`. One
  who holds `role_update` and `permission_update` gets it only when they put a user into the role or activate it. If
  your `get_permissions_assigned_to` left out `role_update` or `permission_update`, a request that would leave nobody
  who can administer access control can be a `409` now. Short of `PRIVILEGE_ESCALATION_GUARD=False`, which switches the
  whole guard off, nothing makes it pass over a stored assignment: remove the assignment.
- **An answer can lack what one of these lookups used to load.** With
  `selectinload(Role.permissions).selectinload(Permission.roles)` in `crud_roles`, the lookup of
  `GET /roles/{id}/permissions` loaded the roles of each permission on its way, so your profile of a permission could
  show them without an option of `crud_permissions`. Now that is a `500`, a `ResponseValidationError` whose text names
  `Permission.roles`. A deferred column that only that lookup had loaded is a `500` too. A `with_expression` of that
  lookup raises nothing: its attribute is just not filled. Name them in the `list_options` or `select_options` of the
  class whose rows are returned. The row that the request names can keep its `default_expr` whatever these name, as the
  role of `GET /roles/{id}/permissions` does among the roles of its permissions: for that row, add the `with_expression`
  in an override of `get_if_exist`, as above.

The user of an API key is the one that `crud_users.get` finds, with options or without. If your class hides somebody in an
override of it, their key is a 401 now, where it worked before. [Overriding Methods][overriding] says which
ways to sign in ask `get`. It gets a context without a user there, as with a bearer token: a rule in it that reads
`context.user.id` is a 500, and what it raises is the answer.

## Accounts without a password {#without-a-password}

An account [may have no password][without-a-password] now, so the column `hashed_password` of `users` takes NULL:

```sql
ALTER TABLE users ALTER COLUMN hashed_password DROP NOT NULL;
```

The autogenerate of Alembic finds the change. An application that makes no such account works without it. One that does needs it
first: until then the database refuses the row with an `IntegrityError`, for the `NOT NULL` of the column. If you want a
password for every account, leave the database as it is and declare the column again in your class, which Alembic goes by:
`hashed_password: Mapped[str] = mapped_column()`. The annotation alone does not change the column. For Pyright the line
needs `# pyright: ignore[reportIncompatibleVariableOverride]` at its end, since the type is narrower than that of kwik.

If your application has given accounts without a password a placeholder, as `""` or a random value, set these to NULL
too: `POST /login/request-password-reset` goes on sending a link to an account that has one. For `""`:

```sql
UPDATE users SET hashed_password = NULL WHERE hashed_password = '';
```

With accounts that have a password everything is as before. Some things are new for your code:

- **`create_token(password_hash=None)` says that the account has no password.** It was the same as leaving the argument
  out. Code of 2.x that writes `password_hash=None` out gets tokens that no account with a password can use: they
  are a 401.
  Leave the argument out, or better, give it the `user.hashed_password`. Look at a function of yours that hands on an
  argument of its own with the default None: for None it has to call `create_token` without `password_hash`.

    ```python
    if password_hash is None:
        return create_token(user_id=user_id, settings=settings)
    return create_token(user_id=user_id, password_hash=password_hash, settings=settings)
    ```

    This drops every None, so for an account without a password it makes a token that the first password does not end.
    A caller for such an account writes `create_token(user_id=user.id, password_hash=user.hashed_password,
    settings=settings)`.

- **For a type checker `user.hashed_password` is `str | None`.** `verify_password`, `check_password`,
  `password_fingerprint` and `create_token` take both. `generate_password_reset_token` does not: None is a `ValueError`,
  so ask first whether the account has a password.
- **The `reason` of an `AuthenticationFailedError` and of a sign-in event can be `"no_password"`**, and that of the
  event `password_changed` can be `"invitation"`. Code that looks at each reason needs a case for these.
- **`crud_users` has the methods `invite` and `set_first_password`** for [an invitation][inviting]. A method of your
  class that has one of these names replaces that of kwik. For the link of an invitation, and not for that of a
  forgotten password, `POST /login/reset-password` calls `set_first_password` with `user_id`, `email`, `password` and
  `context`.
- **The routes for a new password do not use `verify_password_reset_token` any more**, since they take the link of an
  invitation too. A test that patches it in `kwik.api.endpoints.login` or `kwik.api.endpoints.password_reset` does not
  find the name there. Give the route a token of `generate_password_reset_token` instead.

## Parts of kwik that you replace {#parts}

An application whose users follow another rule set the class of `crud_users`. In 3.0 it gives kwik an instance of its
class, and setting `crud_users.__class__` is a `TypeError` that has the line to write:

```python
# kwik 2.9
crud_users.__class__ = AppUsers

# kwik 3.0
from kwik.crud import use_crud_users

crud_users = use_crud_users(AppUsers())
```

`use_crud_roles`, `use_crud_permissions` and `use_crud_api_keys` do the same for the other three. What the call returns
and `kwik.crud.crud_users` are one object, which hands on to yours, so your imports of `crud_users` can stay.

- **Where the call belongs.** Write it beside your models. It counts for the whole process, is made once, and has to run
  before anything uses `crud_users`: a later call is a `RuntimeError` that names the file and the line of the first use.
  An import of `crud_users`, or `isinstance`, is no use of it, and neither is that pytest collects a test module which
  imports it.
- **The class to derive from** is `CRUDUsers[User]`, `CRUDRoles[Role]`, `CRUDPermissions[Permission]` or
  `CRUDApiKeys[ApiKey]`, all in `kwik.crud`, with the class of your application in brackets. An object for another class
  than the one that has the table is a `TypeError`.
  `class AppUsers(type(crud_users))` is a `TypeError`, since `type(crud_users)` is now the class of the object that
  hands on. Where you read or patch a method of `type(crud_users)`, write `CRUDUsers` for kwik's own class, or
  `crud_users.__class__` for the one in use.
- **An `__init__` of your class runs now**, as for every instance. It did not when only the class was set.
- **Tests** that set the class for a while use `kwik.testing.using`:

    ```python
    from kwik.testing import using


    async def test_a_login_with_another_rule(client):
        with using(crud_users=StrictUsers()):
            response = await client.post("/api/v1/login/access-token", data=credentials)
    ```

    Setting an attribute, as `monkeypatch.setattr(crud_users, "get", ...)`, works as before outside of such a block. In
    one, [patch the object that you give][using].

    `mock.patch("app.routes.crud_users", spec=True)` makes a mock whose methods cannot be awaited, since `mock` looks at
    `type(crud_users)`. Write `spec=CRUDUsers`, or `spec=crud_users.__class__` for the methods of your own class too.

## Settings {#settings}

An application can give kwik its settings once. Then `Kwik`, `AsyncRunner`, `SmtpSender` and the functions for files
need no argument for them, and the object works in every function of yours:

```python
# kwik 2.9
settings = Settings()
kwik_app = Kwik(settings=settings, api_router=api_router)
runner = AsyncRunner(Settings)

# kwik 3.0
from kwik.settings import use_settings

settings = use_settings(Settings)
kwik_app = Kwik(api_router=api_router)
runner = AsyncRunner()
```

Nothing has to change: the arguments work as before, and win. [Settings][use-settings] says which values the object has
where. With the call these points are new:

- **`store_file`, `find_file`, `file_response` and `delete_file` read these settings**, and no longer the environment.
  In a request they are those of the application that serves it, so also the argument of its `Kwik`. Where one of these
  has another `UPLOADS_DIR` than the environment, the functions look for the files there: compare them before you add
  the call. A test that sets `KWIK_UPLOADS_DIR` for a while uses `using(settings=...)` in its place, since the settings
  are made once.
- **The settings are made at the first read**, and not where the line stands. A variable that is missing is an error
  there: `Kwik(...)` reads them, so the application does not start without it, as before.
- **Code that asks for `type(settings)`** gets the class of the object that hands on. `isinstance(settings, Settings)`
  and `settings.__class__` work.

The application of a `Kwik` is of a class derived from `FastAPI` now, whether you make the call or not. Write
`isinstance(app, FastAPI)` where your code compares `type(app)` with `FastAPI`.

## Removed names {#removed-names}

The table has each name that kwik 3.0 removes, with what to use instead. An import of a removed name raises an
`ImportError` that names the replacement, if there is one, and links to this section.

| Name | Use |
|---|---|
| `kwik.crud.api_keys._CRUDApiKeys` | `kwik.crud.CRUDApiKeys` |
| `kwik.crud.permissions.CRUDPermission` | `kwik.crud.CRUDPermissions` |
| `kwik.crud.roles.CRUDRole` | `kwik.crud.CRUDRoles` |
| `kwik.crud.users._CRUDUsers` | `kwik.crud.CRUDUsers` |
| `kwik.models.api_key.ApiKey`, `kwik.models.ApiKey` | `kwik.models.plain.ApiKey` |
| `kwik.models.user.Permission`, `kwik.models.Permission` | `kwik.models.plain.Permission` |
| `kwik.models.user.Role`, `kwik.models.Role` | `kwik.models.plain.Role` |
| `kwik.models.user.User`, `kwik.models.User` | `kwik.models.plain.User` |

The methods of the classes in `kwik.crud` are the same. For the four of `kwik.models`: where your application declares
a class of its own, import that one and not the plain one, see [Models](#models).

[after-commit]: database.md#after-commit
[declared-columns]: autocrud.md#declared-columns
[held]: autocrud.md#held
[inviting]: authentication.md#inviting
[open-connections]: authentication.md#open-connections
[overriding]: autocrud.md#overriding
[own-statement]: autocrud.md#own-statement
[options]: autocrud.md#options
[replace]: autocrud.md#replace
[own-models]: own-models.md
[own-schemas]: writing-endpoints.md#own-schemas
[own-types]: own-models.md#types
[permission-source]: autocrud.md#permission-source
[rights-by-column]: authentication.md#rights-by-column
[use-settings]: writing-endpoints.md#use-settings
[using]: autocrud.md#replacing-in-tests
[without-a-password]: authentication.md#without-a-password
[criteria]: autocrud.md#criteria
[escalation]: authentication.md#escalation-guard
[changelog]: https://github.com/dmezzogori/kwik/blob/main/CHANGELOG.md
