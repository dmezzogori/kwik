# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Your application declares the classes for users, roles, permissions and API keys**, with columns and relationships of its own: `class User(UserColumns, Base)`. `kwik.models` has `UserColumns`, `RoleColumns`, `PermissionColumns` and `ApiKeyColumns` with the columns that kwik needs, and `kwik.models.plain` has a class without additions for each. An application that uses none of these tables has none of them in its metadata any more. The tests of such an application have the `session` and the `client` of `kwik.testing` without the seeded users, and `ModelNotDeclaredError` for what uses one. `check_models`, for the `env.py` of Alembic, raises `ModelNotDeclaredError` when `User`, `Role` or `Permission` is missing and another class of the four is there. It cannot tell that `ApiKey` is missing, or all four. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **A type checker knows your classes.** `class AppUsers(CRUDUsers[User])` takes and returns your `User`, and so do `CRUDRoles[Role]`, `CRUDPermissions[Permission]` and `CRUDApiKeys[ApiKey]`, whose `issue` returns a `NewApiKey[ApiKey]`. `Context[User]` is a context whose `user` has your columns. `AutoCRUD` takes it for a model with audit columns, as it takes `UserCtx`. ([Models of your own](https://davide.mezzogori.com/kwik/own-models/))
- **`get_current_user` and `get_user_context`** are public names of `kwik.dependencies`: `CurrentUser = Annotated[User, Depends(get_current_user)]` gives an endpoint the type of your own user. ([Types for your endpoints](https://davide.mezzogori.com/kwik/own-models/#types))
- **A class derived from `AutoCRUD` may name no model** if a base class of it has a parameter for that with a model as its default or its bound: the class works with that model. It was a `ValueError`.
- **Loader options for each purpose.** A CRUD class can have `list_options` for the rows of its lists, in place of `select_options`, and `update_options` for the row that an update is about to change. `get`, `get_if_exist` and `delete` take `options` for one call: `await crud_products.get_if_exist(entity_id=1, context=context, options=())` loads the columns alone. ([Options for each purpose](https://davide.mezzogori.com/kwik/autocrud/#options))
- **`use_crud_users`, `use_crud_roles`, `use_crud_permissions` and `use_crud_api_keys`** give kwik an object of your application in place of its own: `crud_users = use_crud_users(AppUsers())`, once, beside your models. The names of kwik hand on to it, whoever has imported them. An object that works with another class than the one your application has for the table is a `TypeError`. The classes to derive from are all in `kwik.crud` now: `CRUDRoles`, `CRUDPermissions` and `CRUDApiKeys` besides `CRUDUsers`. ([The users, roles and permissions of Kwik](https://davide.mezzogori.com/kwik/autocrud/#parts))
- **`use_settings`** gives kwik the settings of your application: `settings = use_settings(Settings)`, once. What it returns reads as your class does, and has the settings of the application that serves the request, or of the run of an `AsyncRunner` with a factory of its own, and else those of the process. They are made at the first read. `Kwik(api_router=...)`, `AsyncRunner()` and `SmtpSender()` need no argument for them any more, and the functions for files read them in place of the environment. An argument wins. Out of a copy or a pickle of it, as for a process pool, comes an instance of your class. ([Settings](https://davide.mezzogori.com/kwik/writing-endpoints/#use-settings))
- **`create` and `update` of `crud_users`, `crud_roles` and `crud_permissions` write each column that the schema declares**, those of your application too: `class AppRegistration(UserRegistration)` with a `company` is enough for an endpoint of yours. Nothing else that is in the dump of the schema is written, as what a client adds to one with `extra="allow"`. ([What a schema writes](https://davide.mezzogori.com/kwik/autocrud/#declared-columns))
- **Kwik's routes take and show the columns of your application** with schemas of yours: `build_api_router(user_schemas=UserSchemas(registration=AppRegistration, update=AppUpdate, self_update=AppSelfUpdate, profile=AppProfile))`, and `role_schemas=RoleSchemas(...)` and `permission_schemas=PermissionSchemas(...)`, all from `kwik.api`. A schema that could write something else than the columns that it declares is an error when the router is built, with what to write, and so is a profile with the hash of a password. A column of yours on a role or a permission needs `role_update` and `permission_update` together, unless an update sends it back with the value that is stored. ([Your schemas in the routes of Kwik](https://davide.mezzogori.com/kwik/writing-endpoints/#own-schemas))
- **`Given`**, of `kwik.schemas`, is the type of a field of an update that a client may leave out and for which it may not send a null: `name: Given[str] = None`. The updates of kwik have it. ([Core Methods](https://davide.mezzogori.com/kwik/autocrud/#methods))
- **API keys have the columns of your application, and a check at their use.** `crud_api_keys.issue(..., columns={"scopes": ["read"]})` writes the columns of your class for the keys, and a column that kwik has or sets, audit columns among them, or a name that is no column, is a `TypeError`. `verify_api_key` awaits the new method `check(api_key, request)` of `CRUDApiKeys` for each key that is valid: it does nothing until you override it, and what it raises is the answer, without the key counting as used. ([Columns of yours, and a check at each use](https://davide.mezzogori.com/kwik/authentication/#api-key-columns))
- **A class for API keys may have the audit columns of kwik**, as with `RecordInfoMixin`. `issue` writes the user of its context as `creator_user_id`, and `revoke`, `revoke_any` and `revoke_all_of` as `last_modifier_user_id`, or else the user that `set_audit_user` has named. A use of a key leaves `last_modification_time` as it was, unless a `check` of yours changes the row of the key. ([Columns of yours, and a check at each use](https://davide.mezzogori.com/kwik/authentication/#api-key-columns))
- **Values for your columns in the seeds and the test data**, which a column without a default needs. `seed_admin_user`, `register_first_administrator` and `seed_regular_user`, which `kwik.testing.fixtures` exports now too, take `columns={"company": "Example"}`, and with `Kwik` that is `seed_db=partial(seed_admin_user, columns=...)`. In tests, override the new fixture `kwik_user_columns` in the `conftest.py` at the root; `user_factory`, `role_factory` and `permission_factory` take columns as keyword arguments, and `Scenario.with_user` as `columns=`. A name that is no column of yours is a `TypeError`. A column of a role or a permission needs a default in the database. ([The first administrator](https://davide.mezzogori.com/kwik/authentication/#first-administrator), [Testing fixtures](https://davide.mezzogori.com/kwik/testing-fixtures/#user-columns))
- **Accounts without a password.** `hashed_password` of a user may be None, for somebody who signs in by another way or gets a password later: `crud_users.create_from_values` without a hash makes such an account, and so does `crud_users.create` with a schema of yours whose `password` is None. Every password is wrong for it, and a client gets the answer of a wrong password in the same time. `AuthenticationFailedError.reason` and the sign-in events say `no_password`. `PUT /users/{id}/reset-password` sets the first password, which ends the sessions and tokens of before. `verify_password`, `check_password` and `password_fingerprint` take None. ([Accounts without a password](https://davide.mezzogori.com/kwik/authentication/#without-a-password))
- **A link for a first password.** `crud_users.invite(user=user)` gives an `Invitation`, of `kwik.crud`, with the `token` of a link for an account without a password and its `expires_at`. `POST /login/reset-password` and `POST /login/check-reset-token` take it as they take that of a forgotten password, so one page serves both. It works for `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES`, until the account has a password, and not for one that is inactive or has another email by then. The sign-in event is `password_changed` with the reason `invitation`. A route of yours uses `verify_invitation_token`, of `kwik.security`, and `crud_users.set_first_password`. `PasswordAlreadySetError`, a `409`, is what `invite` raises for an account with a password. ([Inviting somebody](https://davide.mezzogori.com/kwik/authentication/#inviting))
- **Links to logins at somebody else**, such as Google or Microsoft. Your application talks to the provider and checks its answer. `LinkedLogins`, of `kwik.auth`, keeps in a table of yours, `class LinkedLogin(LinkedLoginColumns, Base)`, which account belongs to which person there, with `find`, `link`, `of` and `unlink`, and `open_linked_session` opens the session. A link is found by the `provider` and the `subject` and never by an email. A link that is removed while somebody signs in by it leaves no session. `unlink` ends the sessions of the user, returns their ids, and raises `LastLoginError`, a `409`, for an account that would have no way left to sign in. `AuthenticationFailedError.reason` can be `not_linked`. ([Signing in through somebody else](https://davide.mezzogori.com/kwik/authentication/#linked-logins))
- **`kwik.testing.using`** replaces these objects and the settings for the length of a block of a test: `with using(crud_users=AppUsers()):`. ([Another object in a test](https://davide.mezzogori.com/kwik/autocrud/#replacing-in-tests))

### Changed

- **`kwik.models` has no `User`, `Role`, `Permission` and `ApiKey` any more**, and kwik maps none of them by itself. Import them from `kwik.models.plain`, or declare your own, in a module that is imported before the application starts. Without a class that it needs, an application does not start, and the error has the line to write. `UserRole` and `RolePermission` are mapped when the third of `User`, `Role` and `Permission` is there. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **For a type checker `CRUDUsers` without brackets is about `UserColumns`**, the columns of kwik alone, and so are the objects and contexts of kwik. An override with `user: User` in a class that is derived from it is an error until the class is `CRUDUsers[User]`. Nothing changes at run time. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **Setting `crud_users.__class__` is a `TypeError`.** Write `use_crud_users(AppUsers())` where `crud_users.__class__ = AppUsers` was, before anything uses `crud_users`, and `using` in tests. The `__init__` of your class runs then, which it did not before. ([Parts of kwik that you replace](https://davide.mezzogori.com/kwik/migration-3.0/#parts))
- **`type(crud_users)` is no longer the class of the users**, but that of the object that hands on, and so for the other three. A class that is derived from it is a `TypeError`, and its attributes are an `AttributeError`: write `CRUDUsers`, or `crud_users.__class__` for the class in use.
- **Four classes have the name that `kwik.crud` gives them.** `kwik.crud.users._CRUDUsers` is `CRUDUsers`, `kwik.crud.roles.CRUDRole` is `CRUDRoles`, `kwik.crud.permissions.CRUDPermission` is `CRUDPermissions`, and `kwik.crud.api_keys._CRUDApiKeys` is `CRUDApiKeys`. An import of an old name raises an error with the new one.
- **`crud_users.create` writes the columns of your schema**, where it wrote `name`, `surname`, `email` and `is_active` and left the others out. Look at the schemas that you hand to it: a client can now set what they declare. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **A schema for a user, a role or a permission that declares a primary key, `hashed_password` or an audit column of the class is a `TypeError`** in `create` and `update`. Use `create_from_values` or `update_from_values` for what the server decides. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **A schema for one of the three that declares a synonym of a column, a hybrid property with a setter, or a second attribute for a column of kwik is a `TypeError`** too. `update` wrote the column through it. Declare the column by the name of its attribute. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **`update` of users, roles and permissions no longer writes what the schema does not declare**: an extra of `extra="allow"`, a computed field, or a name that a serializer adds. It wrote each of them that the class has as an attribute, `hashed_password` among them. An override that hands `model_dump()` to `update_from_values` still writes all of it: name the fields, as [What a schema writes](https://davide.mezzogori.com/kwik/autocrud/#declared-columns) shows. `create` of roles and permissions passes over a field that the class does not have, where it raised.
- **The function `update_myself` has the argument `update_schema`**, for a route of yours that calls it with a schema of its own. Without it a field that `UserProfileUpdate` does not have is a `TypeError`, where it was left out without a word, and so is a field `is_active`. Whether the password is needed depends on the email that would be written, and no longer on the attribute of the schema, which a serializer or an alias could get around. `update_user`, `update_role` and `update_permission` decide by what would be written too. A null for `is_active`, where the column of an application takes it, counts as a deactivation. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **A null counts as a field of an update.** `AtLeastOneFieldMixin` and `UserSelfUpdate` go by what the client has sent: `{"team_id": null}` alone is an update, and a default of the schema is none. The fields of kwik refuse a null as before, and so do yours with `Given`. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **The privilege escalation guard looks at what a write gives**, when the class of `crud_users` replaces `permission_names`, `dormant_permission_names` or `get_permissions`, so that a column may decide about rights, as a level does. `create`, `update`, `create_from_values` and `update_from_values` of `crud_users` raise an `AccessDeniedError`, a 403, and undo the write when it gives the account or the caller a permission that the caller lacks, and so do the routes that put a user into a role or take one out. Those that change a role or take all users out of it do it for what the caller gains. What an override writes after `super()` counts too. So does a write through an object of another class derived from `CRUDUsers`: the rule of `crud_users` counts there. Each such write runs in a savepoint and calls these methods more often, and an override must not commit inside of it. Without a user in the context nothing is checked, and with kwik's own rule nothing changes. To activate a role or to assign an inactive one needs `role_update` and `permission_update` together in such an application, when its class for roles has columns of its own. ([Columns that give rights](https://davide.mezzogori.com/kwik/authentication/#rights-by-column))
- **`create_from_values` and `update_from_values` of `crud_users` raise a `DuplicatedEntityError`** for an email that somebody has, as `create` and `update` do. It was an `IntegrityError`, which ended the transaction. Each call sends a savepoint for that, two statements more. ([Models](https://davide.mezzogori.com/kwik/migration-3.0/#models))
- **The `select_options` of `crud_users`, `crud_roles` and `crud_permissions` count in ten more routes and for the user of an API key**: the routes that list the users and permissions of a role, the roles and permissions of a user, the roles of a permission, and what could be assigned. A class with `list_options` has these in the routes. What either leaves out of a list still counts for `has_roles` and for the escalation guard. Without options the statements are the same. ([Loading Relationships](https://davide.mezzogori.com/kwik/autocrud/#select-options))
- **`get` with `select_options`, `create` and `update` read only their own row again**, and leave the other objects of the session alone. kwik 2.9 read every row again that the options reach, which unloaded what those rows had loaded and, with autoflush off, dropped changes that were not saved. Those of the row itself stay now as well: with such a change, and without a flush, it is not read again. So after an update with `selectinload(User.roles)` the roles still have the permissions that were loaded, also those that a `with_loader_criteria` hides. A related row that the session holds also keeps the values of its columns when somebody else has changed it since: `await session.refresh(row)` reads it again, and unloads its relationships. The privilege escalation guard and `authenticate_from_payload` still read everything that the options of `crud_users` reach. The latter still unloads from these rows what the options do not name, and reads them also for an account that the session does not hold yet, which costs the statements of the options once more, unless the session is empty. ([An object that the session already holds](https://davide.mezzogori.com/kwik/autocrud/#held))
- **An override of `get`, `get_if_exist` or `_get` has to take `options` and hand it on**, and one of `delete` in a class for roles or permissions too: `async def get(self, *, entity_id, context, options=None)`. Without it the class is a `TypeError` that has the line to write. ([Your own methods](https://davide.mezzogori.com/kwik/migration-3.0/#loading-overrides))
- **`update`, `update_from_values` and `delete` no longer load the `select_options` before they write.** An update loads the `update_options`, and returns the object with the `select_options` as before. A class that has replaced `get`, `get_if_exist`, `_get` or `_all` still loads them, so that what its method hides is not written. An inner join in the `select_options` of another class no longer keeps a row from a write: add a `with_loader_criteria`. `delete` loads the `options` of the call: an answer that shows a relationship of the deleted row needs `options=crud_products.select_options`. The routes `DELETE /roles/{id}` and `DELETE /permissions/{id}` answer as before. ([Options for each purpose](https://davide.mezzogori.com/kwik/autocrud/#options))
- **A `with_loader_criteria` that SQLAlchemy would not apply is refused**: one of `select_options`, `list_options` or `update_options` for a mixin, or for a base class of the model, without `include_aliases=True`, is a `ValueError` when the CRUD object is made. Without it SQLAlchemy applies the criteria only to related rows that come by a join, as with `joinedload`, and leaves it out everywhere else without a word. A class whose criteria worked through such a join gets the error too. Write `include_aliases=True`. ([Rows that the options leave out](https://davide.mezzogori.com/kwik/autocrud/#criteria))
- **`filtered` applies the `with_loader_criteria` of the class**, those for its lists: it showed every row. What they say about the model is a condition in `WHERE`, so it holds also when the statement is part of another one, which drops its options. With such a criteria, a statement that does not select from the model itself, as one with an alias of it alone, is a `TypeError`. ([A list of a statement of your own](https://davide.mezzogori.com/kwik/autocrud/#own-statement))
- **An override of `AutoCRUD._all` counts in every call**, also in a class without `select_options`, where `get`, `update` and `delete` did not ask it. A row that it leaves out is not found there. One that only loads more sends its statement in every `get`, also for an object that the session holds. In a class for users it is asked where kwik authenticates somebody too, with a context without a user, so one that reads `context.user` has to take None. ([Your own methods](https://davide.mezzogori.com/kwik/migration-3.0/#loading-overrides))
- **`update` and `update_from_values` read the collection that they replace**, or the object of a one-to-one, from the database first, so no old row stays behind, whatever the session holds of it, and no option has to name it. It costs a statement for the row and one for each such relationship, and what waits in the session is flushed before. If `select_options` or `update_options` leave some of these rows out, with a `with_loader_criteria` for their class or with an `and_()`, the update is a `TypeError`. ([An update that replaces a collection](https://davide.mezzogori.com/kwik/autocrud/#replace))
- **`delete` takes along all rows behind the relationships of the row that the mapping says**, also when the session holds only some of them, which was an `IntegrityError`, or the `options` of the call load only some. A collection that one of these rows has loaded itself is taken as the session has it, as before. ([Rows that the options leave out](https://davide.mezzogori.com/kwik/autocrud/#criteria))
- **A `with_loader_criteria` in `select_options` counts in every call that reads a row**, whatever its options are. New is this for `crud_users.get_by_email`, and so for the login with a password, the link for a forgotten password and the reset: a user whom it hides does not sign in any more. ([Rows that the options leave out](https://davide.mezzogori.com/kwik/autocrud/#criteria))
- **Where a route of roles or permissions only looks a row up, it no longer loads the `select_options`**, and sends fewer statements, if the application has replaced no method of `crud_users`, `crud_roles` and `crud_permissions`. With an override of any of their methods it reads the row as before. An answer can lack what only such a lookup had loaded: a `500` where a profile shows a relationship or a deferred column. With plain kwik nothing changes. ([What `select_options` load](https://davide.mezzogori.com/kwik/migration-3.0/#loading-select-options))
- **The privilege escalation guard counts the stored assignments behind an override** of `get_permissions_assigned_to` or `get_roles_assigned_to`: one that leaves something out on purpose does not take it from the guard, so a request that answered `200` can be a `403` for a caller who lacks the permission, or a `409` where it would leave no administrator. ([Your own methods](https://davide.mezzogori.com/kwik/migration-3.0/#loading-overrides))
- **An API key of somebody whom `crud_users.get` does not find is a 401**, as their bearer token is refused. An override of `get` that hides an account, as one that is suspended, did not count for its keys. It costs no statement. ([Overriding Methods](https://davide.mezzogori.com/kwik/autocrud/#overriding))
- **With `use_settings`, `store_file`, `find_file`, `file_response` and `delete_file` read the settings of the application** and no longer the environment. Without the call nothing changes. ([Settings](https://davide.mezzogori.com/kwik/migration-3.0/#settings))
- **The application of a `Kwik` is of a class derived from `FastAPI`**, and not of `FastAPI` itself: `isinstance(app, FastAPI)` holds, and `type(app) is FastAPI` does not.
- **The column `hashed_password` of `users` takes NULL**: `ALTER TABLE users ALTER COLUMN hashed_password DROP NOT NULL`. An application that makes no account without a password works before that too. For a type checker the attribute is `str | None`. ([Accounts without a password](https://davide.mezzogori.com/kwik/migration-3.0/#without-a-password))
- **`create_token(password_hash=None)` is a token for an account without a password**, which no account with one can use. It was the same as leaving the argument out. `generate_password_reset_token(password_hash=None)` is a `ValueError`. ([Accounts without a password](https://davide.mezzogori.com/kwik/migration-3.0/#without-a-password))
- **Python 3.14 is the minimum.** With it `greenlet` 3.2.3 and `psycopg` 3.2.10 are the lowest versions, the first with wheels for it on Linux with glibc, and the extra `testing` asks for `pytest` 8.4.2 or later, since an older one cannot collect kwik's fixtures.
- **FastAPI 0.165.2 or later is needed**, where it was 0.164.0. An older one imports a module that `opentelemetry` deprecates from 1.46 on. With such an `opentelemetry` installed, `import kwik` was an error where warnings are errors, as in the tests of an application with `-W error`.

### Fixed

- **`SqlAuthSessionStore`, `CookieSessions` and `LinkedLogins` need no type arguments.** A strict type checker asks for none in `def make_store(...) -> SqlAuthSessionStore:`: without them each of the three is about whatever class of yours it is given. `Context` alone is a context whose `user` may be anything, as it was without the strict mode. `has_permission` and `has_any_permission` are declared to return `Any`, as FastAPI's `Depends()`, so that each may also be the default value of a parameter, and the methods of `CRUDApiKeys` that take a context say that any context will do. Pyright in strict mode reported each of them as partially unknown.

## [2.9.0] - 2026-12-30

Errors have a code by which a client tells them apart, stored files and API keys have the functions that each application wrote itself, a row knows who wrote it also when no `AutoCRUD` did, and a test run needs one PostgreSQL server. All of it is there to be asked for. An application that works with 2.8.0 needs no change, unless one of the points under "Changed" is about it: look above all at the callbacks of `after_commit` and at error classes of your own.

### Added

- **Errors with a code.** A class derived from `KwikError` says its `status_code`, `detail`, `code` and `headers` as class attributes, without an `__init__`, and a raise can give any of them. With `KWIK_ERROR_CODES=on` the answer has the code beside the detail, for the errors of kwik and those of the database too, so a client need not compare texts. `error_responses` puts the errors of a route into the OpenAPI document, with the schema `kwik.schemas.ErrorResponse`, for which `AuthenticatedRouter` and `ApiKeyRouter` take `responses` too, and `answer_for` says what an error is answered with, for a WebSocket or a task. ([Errors](https://davide.mezzogori.com/kwik/errors/))
- **Stored files can be found, served and deleted.** `file_response` sends what `store_file` has written, as a download that no browser takes for something else, `delete_file` deletes it, and `find_file` returns its path. With `session=` a file goes the way of its row: one that was stored is removed when the request fails, and one that is deleted goes when the transaction has committed. ([Files](https://davide.mezzogori.com/kwik/files/))
- **API keys can be issued and revoked.** `crud_api_keys` makes a key for a user and gives it out once, lists the keys of a user, and revokes one or all of them. `kwik.schemas` has `ApiKeyDefinition`, `ApiKeyProfile` and `ApiKeyIssued` for the routes, which stay with your application, and `kwik.security.hash_api_key` is the hash. ([Issuing and revoking keys](https://davide.mezzogori.com/kwik/authentication/#issuing-api-keys))
- **Who created and changed a row is noted without `AutoCRUD` too.** With `KWIK_RECORD_AUDIT_USER=on` each row that a request writes gets the user who is signed in, as `creator_user_id` or `last_modifier_user_id`, if the model has the column and your code has not set it. `set_audit_user` does the same for a task. ([Who created and changed a row](https://davide.mezzogori.com/kwik/database/#audit-user))
- **`after_rollback`** runs a callback when a transaction ends without a commit, for what a rollback does not undo. It is the counterpart of `after_commit`. ([What a rollback does not undo](https://davide.mezzogori.com/kwik/database/#after-rollback))
- **One PostgreSQL server for a test run with pytest-xdist.** With `kwik_shared_postgres = true` in the pytest configuration the workers share one container, and each has a database of its own on it, where each had a container until now. `kwik_postgres_image` picks the image, with or without that. ([One server for all workers](https://davide.mezzogori.com/kwik/testing-fixtures/#shared-server))
- **Requests of an impersonation in tests.** `token_for`, `get_as` and the other methods of `IdentityAwareTestClient` take an `impersonator`. The fixture `identity_aware_client` is that client for the `client` of the test. ([Authenticated requests](https://davide.mezzogori.com/kwik/testing/#identityawaretestclient-authenticated-requests))

### Changed

- **`after_commit` callbacks no longer run after a commit that PostgreSQL has answered with a rollback.** That happens when a statement has failed, the code has caught the error, and nobody has rolled back: the commit raises nothing, and all writes are lost. Until now the callbacks ran all the same, for example to send a mail about a row that does not exist. Now the log has a warning. After a commit that is cancelled or loses its connection they do not run, as before, and the log says so. It also says so when a session has several connections and PostgreSQL has kept the writes on some of them only, and when a task is cancelled while the callbacks run.
- **`ERROR_CODES` and `RECORD_AUDIT_USER` are names of settings of kwik now.** If your class of settings has a field with one of these names, its value turns on the part of kwik. Give yours another name if you do not want that.
- **Class attributes of an error count now.** If a class of yours is derived from one of kwik's errors, as `EntityNotFoundError`, and has an attribute `status_code`, `detail` or `headers`, it had no effect, and is in the answer from now on. The errors of kwik have an attribute `code`, which a handler of yours may look for. And an error that is raised with `detail=None` has the text of its class, if the class has one.
- **`token_for` of `IdentityAwareTestClient` has the argument `impersonator`.** A class of yours that is derived from it and has a `token_for(user)` of its own works as before, and a type checker asks for the new argument.
- **The PostgreSQL server of the tests runs without `fsync`**, since nothing in it outlives the run.

### Fixed

- **A filter value that the column cannot have answers `400`** where it was a `500`: for an `Enum` of texts, `Uuid(as_uuid=False)`, `INET`, `CIDR`, `MACADDR` and `MACADDR8`, and for a `Numeric` with more digits than PostgreSQL has. A text for a column of JSON, a range, `MONEY`, `TSVECTOR`, `HSTORE`, `OID` or `BIT`, and a sort by a `JSON` column, answer `400` as a field that is not allowed; each of them was a `500` for every value. What has found rows until now finds them still. PostgreSQL itself is asked about an address, so such a list sends one small statement more for each, in a savepoint. ([Lists](https://davide.mezzogori.com/kwik/autocrud/#listing))
- **The total of a list sees a `with_loader_criteria` in `select_options`**, as the page does. It counted the rows that the option leaves out.

## [2.8.0] - 2026-12-29

Four settings and three calls make an application ready for production: an id for each request, one log, routes for health checks, a wait for the database, a limit for request bodies, and a warning when something blocks the event loop. All of it is there to be asked for, and [In production](https://davide.mezzogori.com/kwik/operations/) has the lines to add. An application that works with 2.7.0 needs no change, unless its class of settings has a field with one of the four names under "Changed".

### Added

- **A request id.** With `KWIK_REQUEST_ID_HEADER=X-Request-ID` each request has an id, which is in each line that it logs, in the header of the answer, and in the answer to an error that nobody caught. That one is JSON then and has the CORS headers, where it was a text that a page of another origin could not read, and the log has a line with the class of the error and the route. `current_request_id` and `bind_request_id` carry the id into tasks, and `RequestIdFilter` into the log of the standard library. ([A request id](https://davide.mezzogori.com/kwik/operations/#request-id))
- **One log.** After `capture_stdlib()` what uvicorn, the workers of gunicorn and libraries log goes through the log of kwik, with its format and the request id. `forward_to_stdlib()` is the other direction, for an application that has its handlers in `logging`. ([One log](https://davide.mezzogori.com/kwik/operations/#one-log))
- **Routes for health and readiness.** `build_health_router()` has `GET /health`, which says that the process answers and asks nobody, and `GET /ready`, which asks the database and the checks that you name, and answers `503` when one of them fails. It answers in time also when the database hangs. ([Health and readiness](https://davide.mezzogori.com/kwik/operations/#health))
- **`wait_for_database`** returns when PostgreSQL answers, for a script that runs before the migrations. ([Waiting for the database](https://davide.mezzogori.com/kwik/operations/#waiting))
- **A limit for the body of each request**, `KWIK_REQUEST_MAX_BYTES`: a larger one is answered with `413`, with the CORS headers. Only a stream that has begun its answer by then is cut. A route may have a `max_body_size` of its own, larger or smaller, and `AuthenticatedRouter` and `ApiKeyRouter` take one for all their routes. ([The body of a request](https://davide.mezzogori.com/kwik/operations/#max-body-size))
- **A warning when something blocks the event loop.** With `KWIK_EVENT_LOOP_STALL_SECONDS=1` the log says which line of the application has kept all other requests of the worker waiting for a second, while it still does. `kwik.concurrency.watch_loop` is the same for a worker of tasks, and gives the lag to your metrics. ([A blocked event loop](https://davide.mezzogori.com/kwik/operations/#blocked-loop))
- **A `Cache-Control` for the API**, `KWIK_API_CACHE_CONTROL=no-store`, on every answer that has none. ([Who keeps an answer](https://davide.mezzogori.com/kwik/operations/#cache-control))

### Changed

- **FastAPI 0.164 or later is needed**, where it was 0.163.2.
- **Four names of settings belong to kwik now**: `REQUEST_ID_HEADER`, `EVENT_LOOP_STALL_SECONDS`, `REQUEST_MAX_BYTES` and `API_CACHE_CONTROL`. If your class of settings has a field with one of these names, its value turns on the part of kwik. Give yours another name if you do not want that.

## [2.7.0] - 2026-12-28

A list with a statement of your own is one call and follows the same rules as `get_multi`, and lists can have a search, a default order, and fields that are no column. All of it is there to be asked for: an application that works with 2.6.0 needs no change, unless its clients filter by a column named `search`. Look at the points under "Changed".

### Added

- **Lists of a statement of your own.** `paginate(select(Product).where(...), context=context, **q)` returns the total and a page of what the statement selects, by the rules of `get_multi`: the filters and the sort of the client are checked, and `select_options` are loaded. `filtered` gives a statement the same filters and sends nothing, for the ids of every match. ([A list of a statement of your own](https://davide.mezzogori.com/kwik/autocrud/#own-statement))
- **Lists sorted and filtered by values that are no column**, such as the name of a related row. `list_expressions` of a CRUD class gives them names, and `list_allowed_fields` says which ones clients may use. ([Fields that are no column](https://davide.mezzogori.com/kwik/autocrud/#expressions))
- **A default order.** `list_default_sort = (("name", "asc"),)` is the order of a list that nobody has asked one for, before the primary key.
- **A search in lists.** `list_search_fields` of a CRUD class names the fields to look in, the dependency `Search` reads `?search=`, and `paginate` and `filtered` take it. It finds a text whatever its case, and has no wildcards. ([Search](https://davide.mezzogori.com/kwik/autocrud/#search))

### Changed

- **`search` is no name of a filter any more**: `?filter_key=search` answers `400` in a route with `ListQuery`, also where a model has a column `search`. If clients filter by such a column, give it another name in `list_expressions`. `?filter_key=self` answers `400` too, where it was a `500`.
- **`Filters` refuses the same names as `ListQuery`**: `skip`, `limit`, `sort`, `search`, `context` and `self`. In a route that hands the filters on to `get_multi` most of them were a `500`. If a route of yours reads a filter with such a name itself, give it another one.
- **A client can sort by a hybrid property or a synonym** that `list_allowed_fields` names. It could only filter by it, and sorting answered `400`. It still does for a hybrid property that has no order, such as one with a comparator that only compares.
- **A filter value with a NUL character answers `400`**, where PostgreSQL refused the statement and the answer was `500`.
- **A CRUD class of yours that has a `paginate` or a `filtered` of its own keeps it**, and its lists work as before, since `get_multi` calls neither. A type checker may say that its parameters are not those of kwik's.

## [2.6.0] - 2026-12-28

An application can be told who signs in, who is refused and which sessions end, and it can have auth sessions in a table without a store of its own. An application that works with 2.5.0 needs no change: both are there to be asked for. Look at the points under "Changed", of which the last one is for every application with sessions.

### Added

- **Sign-in events.** `Kwik(on_sign_in_event=...)` takes a function that is told who signs in, who is refused, and which sessions end. It gets a `SignInEvent` and a database session of its own, when the route has ended and before the answer goes out, also for a request that was refused and rolled back. `emit_sign_in_event` sends events of your own to the same function. Without the function there are no events, and they cost nothing. ([Sign-in events](https://davide.mezzogori.com/kwik/authentication/#sign-in-events))
- **Auth sessions in a table without a store of your own.** `SqlAuthSessionStore` works on a model that you declare with `AuthSessionColumns`, in the database session of the request. It can end a session some time after its login, however often it is refreshed, writes columns of yours, and deletes old rows when you ask it to. If you have copied the store of the handbook, you can keep it, or take this one for the same table: [what is different](https://davide.mezzogori.com/kwik/authentication/#session-table-before). ([The table of the sessions](https://davide.mezzogori.com/kwik/authentication/#session-table))
- **A store says which sessions it has ended.** `revoke` and `revoke_user` of an auth session store may return the ids, and `revoke_session` returns them, as the `ended_session_ids` of `SessionRevokedError` and `RefreshTokenReusedError` do. A store that returns nothing works as before. One that returns something else does too, and the log says so once. `InMemoryAuthSessionStore` returns them. ([The store contract](https://davide.mezzogori.com/kwik/authentication/#store))

### Changed

- **Four endpoint functions take one more argument**, the last one, which may be left out: `update_user` and `admin_reset_password` the `request`, `update_myself` the `token`, and `logout` the `session`. If a route of yours calls one of them and you want its sign-in events, give it that.
- **`revoke_session` returns a tuple of ids**, where it returned None. A route of yours that returns what it gives sends them to the client.
- **A refresh of a session that its store has ended by a limit of its own answers `401`.** It answered `200` when the limit passed at this refresh, with tokens that worked for nothing. So did `POST /login/stop_impersonating` when the session of the impersonator was too old.
- **Each request of an impersonation looks at the impersonator's own session too**, which is one more `get` of your store. Whoever signed out at the moment when their impersonation began could go on with it for up to 15 minutes, with a store that works in the database session of the request, as the one in the handbook did. An impersonation whose parent your code has ended without the store's `revoke` ends at once now, and not at its next refresh.

## [2.5.0] - 2026-12-28

The refresh token can be in a cookie that no script reads, people outside `users` can have sessions, and a logout works after the access token has expired. An application that works with 2.4.0 needs no change: the cookie and the sessions are there to be asked for. Look at the points under "Changed", and let your frontend send the refresh token to the logout.

### Added

- **The refresh token in a cookie.** With `KWIK_REFRESH_TOKEN_COOKIE=myapp_refresh` the login routes of kwik set an `HttpOnly` cookie, the refresh reads it, and no body has the refresh token any more, so no script can take it. Whoever is signed in stays signed in, if the frontend sends the token that it has once more, and no body after that. Take a name that your application has not used for a cookie before. Read who can use the cookie before you turn it on: every origin in `KWIK_BACKEND_CORS_ORIGINS` under your domain. `send_refresh_cookie` and `delete_refresh_cookie` do the same for a login of your own. ([The refresh token in a cookie](https://davide.mezzogori.com/kwik/authentication/#refresh-cookie))
- **Cookie sessions for people outside `users`**, such as the customers of a shop. `CookieSessions` works on a table that you declare with `CookieSessionColumns`: it opens a session at your login, gives your routes its row, and ends it after an idle time, after a lifetime, or when you say so. The cookie and the guard below come with it. `NotSignedInError` is the `401` without a session. ([Cookie sessions](https://davide.mezzogori.com/kwik/cookie-sessions/))
- **`POST /login/logout` takes a refresh token**, in the body or in the cookie, and ends its session. Until now it needed an access token that still works: after 15 minutes without a request the answer was `401`, and the session lived on for weeks. Let your frontend send the refresh token along. A logout with a refresh token and without an access token that works answers `200` now, where it answered `401`, and `501` without a store. ([The logout](https://davide.mezzogori.com/kwik/authentication/#logout))
- **A guard against pages of other origins** goes with each cookie of kwik: a request that such a page has caused answers `403`, as `OtherOriginError`. ([Requests from other origins](https://davide.mezzogori.com/kwik/authentication/#other-origins))
- **`KWIK_COOKIE_SECURE=false`** for a development without `https`.

### Changed

- **The body of `POST /login/refresh` is optional** in the OpenAPI document. Without the cookie a request that has none answers `422`, as before.
- **`route_access` lists `POST /login/logout` as `public`**, since a refresh token is enough for it. It no longer depends on `get_token`, so a test that overrides this one is not signed in there.
- **The test client of kwik sends `Secure` cookies back**, although it speaks http, so that a test sees the cookies as they are in production.
- **The nginx configuration in the handbook hands on `Host` with its port**, `$host$is_request_port$request_port` in place of `$host`. Kwik compares it with the `Origin` of a page where a cookie counts. It matters only if your public address has a port, and needs nginx 1.29.3. ([Behind a proxy](https://davide.mezzogori.com/kwik/proxy/#nginx))
- **A settings class of yours with a `REFRESH_TOKEN_COOKIE` or a `COOKIE_SECURE`** gives kwik's setting of that name its value now.

### If you turn the cookie on

- Let your frontend send no body to `POST /login/refresh`: `{"refresh_token": null}` answers `422`.
- If a route of yours calls the endpoint function `login_access_token`, `refresh`, `logout`, `impersonate` or `stop_impersonating`, give it the `request` and the `response` too. Without them it works as before, with the refresh token in the body.

## [2.4.0] - 2026-12-27

An application can slow down the guessing of passwords and send a link for a forgotten one, and kwik can count the proxies in front of it. An application that works with 2.3.0 needs no change: the limit and the link are there to be asked for. Look at the two points under "Changed", which every application gets.

### Added

- **A limit on guessing passwords.** With `Kwik(login_limiter=InMemoryLoginLimiter())` the routes that check a password make a client wait after five wrong ones in a row for one account: 30 seconds, then twice as long after each further one, up to 15 minutes. `SqlLoginLimiter` counts in a table of the application that all workers share. `limited_attempt` puts the same limit around a login or a code of your own, and `LoginLimiter` is the protocol for a rule of your own. It is off by default, and needs a proxy that kwik knows. ([The login limit](https://davide.mezzogori.com/kwik/authentication/#login-limit))
- **The link for a forgotten password.** `Kwik(send_password_reset=...)` takes a coroutine function that sends the link, and adds `POST /login/request-password-reset`, which answers the same for every email and has limits of its own, and `POST /login/check-reset-token` for the page behind the link. ([A forgotten password](https://davide.mezzogori.com/kwik/authentication/#reset-link))
- **`KWIK_PROXY_COUNT`**, the number of proxies in front, for when their addresses are not known. The client is then the entry of `X-Forwarded-For` that the outermost proxy has added, and what a client has invented is not believed. ([Behind a proxy](https://davide.mezzogori.com/kwik/proxy/))
- **A handbook page for nginx, Caddy and Traefik** with a complete configuration for each, which the tests run against the proxies themselves. ([Behind a proxy](https://davide.mezzogori.com/kwik/proxy/))
- **`KWIK_RESPONSE_COMPRESSION=false`** leaves the compression of the responses to a proxy. Kwik's own runs in Python, on the processor of the worker.
- **`TooManyRequestsError`** in `kwik.exceptions`: `429` with `Retry-After`.

### Changed

- **Kwik warns once about a proxy that it does not know**, when the first 20 requests of a private address come with `X-Forwarded-For`, all or some of them: every client seems to have that address, which matters for a limit. The line names the setting. It also warns at the start when there is a limit and `KWIK_FORWARDED_ALLOW_IPS=*` lets every client choose its address.
- **Event streams and JSON lines are sent with `X-Accel-Buffering: no`**, so that nginx passes each line on at once. FastAPI sent it with its own event streams already.

### If you turn the limit on

If a login route of yours calls the endpoint function `login_access_token`, give it the `request` too: without it nothing is limited there. The same goes for `update_my_password`, `update_password` and `update_myself`.

## [2.3.0] - 2026-12-26

One method says what a user may do, a route can say who may call it, and kwik can send e-mail. An application that works with 2.2.0 needs no change, but look at the two requests that kwik's own routes refuse now.

### What kwik refuses now

Two mistakes that only somebody with access to the database could undo. An application that replaces `permission_names` or `has_permissions` of `crud_users` gets the second refusal only, since kwik cannot tell who its administrators are. `PRIVILEGE_ESCALATION_GUARD=False` switches both off. ([The last administrator](https://davide.mezzogori.com/kwik/authentication/#last-administrator))

- **A change that would leave nobody who can administer access control answers 409**, as `NoAdministratorLeftError`, and is not made. That is an active user with `role_update` and `permission_update`. It concerns the routes that deactivate a user or a role, take users or permissions out of a role, and rename or delete a permission.
- **`PUT /users/{id}` with `"is_active": false` for one's own account answers 403**, also for the account of somebody who impersonates another user. A route of your own that calls the endpoint function `update_user` for the caller's own account gets it too: call `crud_users.update` and `revoke_user_sessions` there.

### Added

- **`permission_names`** of `CRUDUsers`, the class of `crud_users`, says what a user may do. The permissions of a route, the lists of permissions, the escalation guard and every impersonation follow from it. An application whose permissions do not come from roles overrides this one method, where it had to replace `has_permissions` and `get_permissions` with the same rule. `dormant_permission_names` is for what inactive roles would grant. A class that replaces the two old methods works as before. ([Another rule for permissions](https://davide.mezzogori.com/kwik/autocrud/#permission-source))
- **`CRUDUsers`** can be imported from `kwik.crud`, to derive a class from it that a type checker understands.
- **`Kwik(require_declared_access=True)`** does not start while a route asks who is calling and does not say who may call it, so a forgotten permission is found at once. `signed_in_only()` in `kwik.dependencies` says that every signed-in user may, and `declares_access(check)` that a check of your own decides. It is off by default. ([Routes that say who may call them](https://davide.mezzogori.com/kwik/writing-endpoints/#declared-access))
- **`route_access`** in `kwik.routers` lists the routes of an application with what each asks of its caller.
- **`kwik.mail`** sends e-mail over SMTP, with no new dependency: `Email` with text, HTML and attachments, `SmtpSender` with the server of the `MailSettings`, `MemorySender` for tests, and a `MailError` that says whether trying again makes sense and who did not get the message. Kwik sends nothing by itself. ([Mail](https://davide.mezzogori.com/kwik/mail/))

### Changed

- **`crud_users.get_permissions` lists each permission once**, and with it `GET /users/me/permissions` and `GET /users/{id}/permissions`. A permission that two roles grant was there twice.
- **The number of statements** of a few routes is another, if you count them in tests: `PUT /users/{id}` sends one less, and the routes that can take the right to administer access control from somebody up to four more. A permission check still sends one, which now reads the names of all permissions of the user.

## [2.2.0] - 2026-12-26

Some of what kwik did for itself, applications can call now. Everything new is there to be asked for, but look at the four mistakes that kwik refuses now.

### What kwik refuses now

Four mistakes passed in silence. An application that has none of them needs no change.

- **`has_permission()` without a name raises `ValueError`** where it is declared, so at import. It let every signed-in user pass, as with `has_permission(*names)` when `names` turned out empty. For a route that any signed-in user may call, leave the dependency out: an `AuthenticatedRouter` asks for the user already.
- **A `sorting` that cannot be read answers 400**, as `Invalid sorting '-name'`. `-name` sorted in ascending order, and `name:DESC` was read as two fields. Write `name:desc`. Only a comma separates two fields: `name;id` and `name id` were read as two fields too, and `name:` as `name`. Spaces around a field and a comma too many are passed over, as before.
- **`filter_key` without `value`, or `value` without `filter_key`, answers 422**, as for every query parameter that is missing. The client believed that it had filtered, and got the whole list. An empty `value` counts as given, as before. This goes for every route with `ListQuery` or `Filters`: if yours has a query parameter `value` or `filter_key` of its own, a request that sends only that one is refused now, so rename it.
- **A name in `list_allowed_fields` that the model does not have, or that is a relationship, raises `ValueError`** when the CRUD object is made, so at import. It was an error 500 for the first client that filtered by it.

### Added

- **`has_any_permission`** in `kwik.dependencies`: a route for whoever has at least one of several permissions. ([Requiring permissions](https://davide.mezzogori.com/kwik/writing-endpoints/#permissions))
- **`open_checked_session` and `CheckedAccount`** in `kwik.auth`, for a login of your own that has something to do between the password and the session, such as a second factor. They compare the account again and lock it as `POST /login/access-token` does, and take the place of the `SELECT ... FOR KEY SHARE` that the handbook had here. A login with that statement goes on working. ([A login route of your own](https://davide.mezzogori.com/kwik/authentication/#own-login))
- **`issue_session` and `rotate_session`** in `kwik.auth` do what `open_session` and `refresh_session` do, and return an `IssuedSession`: the record of the session, as `record`, and its tokens, as `token`. So nobody has to decode a new token to learn the id of its session.
- **`RefreshTokenReusedError`**, a `SessionRevokedError` for a refresh token that is presented again, which may be a theft. Every `SessionRevokedError` of kwik has the record of the session that was revoked, as `record`. The answers to the client are as they were.
- **`AuthenticationFailedError` has a `reason` and a `user_id`** for the application, which the client never gets. ([Why a login failed](https://davide.mezzogori.com/kwik/authentication/#failed-login))
- **`authenticate_from_payload`** in `kwik.security` checks the payload of a token again on a connection that stays open, as a stream or a WebSocket: the session, the account, its password and the impersonation, but not the expiry of the token. ([Connections that stay open](https://davide.mezzogori.com/kwik/authentication/#open-connections))
- **`PASSWORD_RESET_TOKEN_EXPIRE_MINUTES`**, a setting for how long the token of `generate_password_reset_token` works. The default is the 48 hours of before.
- **`AuthenticatedRouter` and `ApiKeyRouter` take `dependencies` and `tags`.** The dependencies run after the authentication, for every route of the router. If you append to `router.dependencies`, look at the routes above that line: the dependency does not run for them. ([The router](https://davide.mezzogori.com/kwik/writing-endpoints/#router))
- **`build_api_router(only=...)`** keeps the built-in routes that you name, where `exclude` drops them. A route that a later kwik adds is not served then until you name it. ([Overriding built-in routes](https://davide.mezzogori.com/kwik/writing-endpoints/#overriding-built-in-routes))
- **`seed_permissions` and `register_first_administrator`** in `kwik.seed`: the permissions of your application in one statement, and the first user of an empty database without the role `admin`, for an application with roles of its own. ([The first administrator](https://davide.mezzogori.com/kwik/authentication/#first-administrator))
- **`AutoCRUD.create_from_values` and `update_from_values`** write values that the server has decided, with the audit columns and the reload of `create` and `update`. ([Values of the server](https://davide.mezzogori.com/kwik/autocrud/#server-values))
- **`refuse_duplicates = True`** on a class of `AutoCRUD` turns the refusal of a unique constraint into a `DuplicatedEntityError`, as `crud_users`, `crud_roles` and `crud_permissions` have it, and **`refuse_duplicate`** of `kwik.crud` does it for a write of your own. The error has the name of the `constraint` for the application. ([Duplicates](https://davide.mezzogori.com/kwik/autocrud/#duplicates))
- **`AutoCRUD.not_found_error`** makes the error for an id that no row has, for a class of yours to override. It was the private `_missing_entity_error`: an override of that name no longer has an effect. ([Overriding methods](https://davide.mezzogori.com/kwik/autocrud/#overriding))
- **`bounded_pagination`** in `kwik.dependencies`, with the type `PaginationParameters`: `skip` and `limit` for one route with a bound of its own, which its OpenAPI document shows. `ParsedSortingQuery`, the type of what `Sorting` gives, is exported there too. ([Listing](https://davide.mezzogori.com/kwik/autocrud/#listing))
- **`Page`** in `kwik.schemas` is the type of what a list endpoint returns, where `Paginated` is the schema of its response. With it mypy no longer reports the list endpoints, so you can take the `# type: ignore[return-value]` off them.
- **`BACKEND_CORS_ALLOW_METHODS`, `BACKEND_CORS_ALLOW_HEADERS` and `BACKEND_CORS_EXPOSE_HEADERS`**, settings for what a page of another origin may send and read. ([Pages of another origin](https://davide.mezzogori.com/kwik/writing-endpoints/#cors))
- **`FORWARDED_ALLOW_IPS` and `PROXY_HEADERS`**, settings for the proxies that are believed about the address of a client. The server and the application go by the same ones now. Without them everything is as before. ([Behind a proxy](https://davide.mezzogori.com/kwik/writing-endpoints/#proxy))
- **`get_settings`** in `kwik.dependencies`, the function behind `Settings`, to annotate a settings class of your own. ([Settings](https://davide.mezzogori.com/kwik/writing-endpoints/#dependencies))
- **`refresh_held_objects`, `captured_statements` and `is_in_application`** of `kwik.testing` are documented and stay as they are now. `captured_statements` takes a session and an async engine too, and its parameter is called `target`. ([After a request](https://davide.mezzogori.com/kwik/testing/#refresh), [Counting queries](https://davide.mezzogori.com/kwik/testing/#counting-queries), [Code that runs in a request](https://davide.mezzogori.com/kwik/testing/#in-application))
- **`TokenValidationError` and `PasswordTooLongError`** can be imported from `kwik.exceptions`, as the others.

### Changed

- **A page of another origin can read `Retry-After` and `WWW-Authenticate`**, which kwik sends with some of its answers, and not only `Content-Disposition`.
- **`sort_query` takes a select of anything**, as of two entities or of an entity and a count. Only its type has changed.

### Fixed

- **`authenticate_from_token` sees what has become of an account that the session holds.** A second call with the same database session compared the user as the first one had read them, so a user who was deactivated meanwhile passed. It now reads the two columns that it compares again, with one statement for each such user.

### Documentation

- The handbook has sections for [what starts and stops with the application](https://davide.mezzogori.com/kwik/writing-endpoints/#lifespan), which the lifespan of a router does already, and a [configuration of ty](https://davide.mezzogori.com/kwik/writing-endpoints/#async) that reports a missing `await` and little else.

## [2.1.1] - 2026-12-26

Corrections only: an application that works with 2.1.0 should need no change. If yours replaces `crud_users.has_permissions`, read the first entry.

### Security

- **An account whose rights come from a replaced `has_permissions` may be without protection.** The example of the migration guide gave an account every permission through that method alone. The escalation guard asks `get_permissions` what an account holds, so somebody who may reset passwords, or update or impersonate users, could take that account over. And its rule rested on the email, which users can change themselves, so that anybody could take the rights. The code of kwik has not changed, and the example has: replace both methods with the same rule, and let it rest on something that no route lets people write. ([Replacing methods of `crud_users`](https://davide.mezzogori.com/kwik/migration-2.0/#override-contract))
- **Deactivating a user ends the sessions that the user signed in to**, and the impersonations begun from them, for applications with an auth session store. `PUT /users/{id}` revokes them, so the tokens of before no longer work again when the account is activated again, and `refresh_session` revokes the session of a user who is inactive or gone, where it gave out new tokens. A refresh sends one statement more, so the `context` that you pass needs a session with a database, also where no impersonation is refreshed. An administrator can still impersonate an inactive user. A route of your own that calls the endpoint function `update_user` passes its `AuthSessions` as `store`; without it nothing is revoked, as before. ([The store](https://davide.mezzogori.com/kwik/authentication/#store))
- **The settings no longer print their secrets.** `repr()` and `str()` show for each field what `redacted_settings_dump` shows, also for the fields of your own class and for the models in them, and the error of a refused configuration, which stops the start, no longer quotes the input. A validator of yours that puts the value into its message still shows it. `model_dump()` and `ValidationError.errors()` are as they were.
- **A stored hash that is no bcrypt hash takes the time of a check**, so a login no longer tells such an account from an unknown one.

### Fixed

- **Pages of a sorted list neither repeat nor leave out rows.** `get_multi` orders rows with equal values by the primary key. ([AutoCRUD](https://davide.mezzogori.com/kwik/autocrud/))
- **A null for a field of a user or a role answers 422.** With another field beside it, it was a 500. `UserProfileUpdate`, `UserSelfUpdate` and `RoleUpdate` refuse it, also when your code makes one with `name=None`: leave the field out.
- **A request that is refused answers 422 also when its body holds a `NaN` or `Infinity`**, and no longer 400 with a text about serialization. A field of the type `float` takes such a number, as before.
- **`store_file` leaves nothing of an upload that ends early**, by an error, a cancellation or a full disk. Until it is whole, a file has the suffix `.part`. The path that it returns is that of the directory it has written to: for `path="a/../b"` it named a directory that does not exist. The file system is called in a worker thread.
- **`SECRET_KEY` and `SQLALCHEMY_DATABASE_URI` can be declared as `SecretStr`** in a settings class of yours, as the two passwords could.
- **`LOG_LEVEL` reaches gunicorn**, which logged at `info` whatever it said. `SUCCESS` no longer stops uvicorn, and an empty `KWIK_LOG_LEVEL` no longer stops the import of kwik. The level may be in lower case.
- **The log has colours only where they can be shown**, as on a terminal, which loguru finds out. Tracebacks in a file or in the log of a container had escape sequences. `configure_logging(colorize=True)` gives them everywhere. ([Logging](https://davide.mezzogori.com/kwik/writing-endpoints/#logging))
- **A task has the `PASSWORD_MIN_LENGTH` of its settings.** `AsyncRunner` applies it, as `Kwik` does; a worker without a `Kwik` took 12 characters. The length is one for the process: where a runner has other settings than the `Kwik` beside it, the last one counts.
- **`create_token` reports the lifetime that the token has** in `expires_in`, also with an `expires_at` of its own.
- **`AutoCRUD` finds its model through a base class with parameters of its own and behind a mixin**, and `get` of a class with `select_options` takes a composite key as a list or a dict.
- **`str()` of a `KwikError` is its detail.** It was empty, so a task or a log did not say what had happened. If a detail quotes data, it can be read in a log now.
- **A `Scenario` creates its permissions in the order that it names them.**

### Documentation

- The handbook says how to log, and that `%s` in a message drops the value. ([Logging](https://davide.mezzogori.com/kwik/writing-endpoints/#logging))

## [2.1.0] - 2026-12-25

An application that works with 2.0.0 should need no change. The entries say what it may notice, and the few cases in which there is something to look at. Three corrections concern the security of an application: the login beside a change of the password, for those with an auth session store; plain Starlette routes on a router that authenticates, which now log a warning; and guards that `kwik-migrate` of 2.0.0 left without an `await`.

### Added

- **`integrity_error_handler`, `operational_error_handler` and `stale_data_error_handler`** in `kwik.exceptions`. kwik registers them for the errors of the database that are described below; a handler of your own can call one for what it does not answer itself. ([Errors of the database](https://davide.mezzogori.com/kwik/writing-endpoints/#database-errors))

### Changed

- **An `OperationalError`, `IntegrityError` or `StaleDataError` that comes after the response has begun**, in a background task or a streamed body, leaves the application as `RuntimeError: Caught handled exception, but response already started.`, with the original error as its cause. Starlette does that with every class that has a handler, and kwik has one for these three now, as described below. An error tracker or a handler for `Exception` that goes by the class sees the `RuntimeError`. ([Errors of the database](https://davide.mezzogori.com/kwik/writing-endpoints/#database-errors))
- **`POST /login/reset-password` holds no database connection while it hashes the new password**, as the login does since 2.0. The same goes for `crud_users.create_if_not_exist`, `change_password`, `reset_password` and `admin_reset_password`, and for `verify_password_reset_token`, when the session is in no transaction at the call: they commit the transaction in which they have read the user, and handlers of SQLAlchemy's commit events run then too, whatever the request does later. A transaction that has begun before stays open, with its connection. This includes the routes that need the user of a bearer token, because an application may have made settings for that transaction, such as those of `SET LOCAL`, which a commit would end. ([What the size limits](https://davide.mezzogori.com/kwik/database/#pool-size))
- **`crud_users.change_password` flushes the new password**, as the resets do, so the row of the user is locked from then until the commit. If your auth session store has a connection of its own and locks this row in `revoke_user`, as with `SELECT ... FOR UPDATE`, it waits for the request, and the request for it, without end. That was so for the resets before. A store whose rows only refer to the user is not affected. The flush also expires a computed column that you have added to `User`, a `column_property` with a select, on the user that the method returns: read it again with `session.refresh`.
- The three methods that give a user a password, and `PUT /users/me` with a new email, lock the row of the user in a flush of their own before they write. A `before_flush` listener that takes every object in `session.dirty` without asking `session.is_modified` sees the user once more for a new password, twice more for a new email, and once for a change that is then refused. Each of these requests sends one statement more, which a test that counts them notices. SQLAlchemy calls `before_update` and `after_update` listeners for objects without changes too: they hear of the user once more when `PUT /users/me` changes the email, and when your code commits after a refusal.

### Fixed

- **`kwik-migrate convert` awaits the guards that your own code calls.** For a function that returns `Depends(check)`, the tool made `check` a coroutine function, but it neither awaited nor reported a call such as `limit("user").dependency(request, session)` in the application: the guard no longer ran, and refused nothing. The tool now adds the `await`, or reports the call where it cannot tell what runs there. It does the same for the functions of kwik's own dependencies, as in `has_permission("read").dependency(user)` and `current_user.__metadata__[0].dependency(...)`, and names the arguments that such a call lacks in 2.0. The tool of this release has the correction, and that of `v2.0.0` does not, so its report says nothing of such a call. If you converted an application with the tool of `v2.0.0`, look at it again with that of this release, which changes nothing with `--dry-run` and lists the calls that nothing awaits: `uvx --from "git+https://github.com/dmezzogori/kwik@v2.1.0#subdirectory=tools/kwik-migrate" kwik-migrate convert . --dry-run`. In code that is converted already it lists the calls, and not each place that hands a guard on, as `register(limit("user").dependency)`, so search for `.dependency` too. ([Limits](tools/kwik-migrate/README.md#limits))
- **`has_permission("Docs:Read")` no longer refuses everybody.** The names of permissions are stored in lower case and without spaces around them, so no row had this one. `crud_users.has_permissions`, which the dependency asks, now looks for `docs:read` when the database has no permission with exactly the name that is asked for. If it has one, written past the schemas, only that one counts, until somebody deletes it: then the holders of `docs:read` pass. A route that refused everybody because of its capitals lets the holders of the permission in now: look for such names before you update. The privilege escalation guard compares names exactly, as before.
- **No session is left of a login that overlaps a change of the password.** With an auth session store, a login could open its session just after a change or reset had revoked those of the user, and the session went on. Now it answers 401, as for a wrong password, when the password was replaced meanwhile or the user deactivated or deleted. The same goes for a change of the password of the impersonator, and the sessions that `POST /login/impersonate` and `POST /login/stop_impersonating` open. Most applications have nothing to do, and without a store nothing changes. Look at these if you have them:
    - **A login route of your own** that calls `crud_users.authenticate` and `open_session` needs the same comparison: [a login route of your own](https://davide.mezzogori.com/kwik/authentication/#own-login).
    - **A store** that locks the row of the impersonator in `revoke`, on a connection of its own, now waits without end when an impersonation is stopped. One that changes other sessions of the user in `create`, on the session of the request, has to lock the row of the user there first: [the store contract](https://davide.mezzogori.com/kwik/authentication/#store).
    - **Long transactions that write to users.** A login waits for them, since it locks the row of the user until its commit, and each one that waits holds a database connection. Write to many users in small parts. When a transaction writes to a user and later to the email of the same user, and the user logs in between the two, PostgreSQL can end one of them with an error.
    - **A replaced `crud_users.authenticate`.** What it only sets on the user, without a statement of its own, is committed before the session is saved, so it stays when the login fails after that. The user that it returns needs the hash that the database has. If the hash changes meanwhile, the login calls it once more.
    - **A database that lets a login read the users but not lock one**, by a policy, a role or a read-only transaction: the login works as before, without this protection, and each one logs a warning.
    - **Tests that count statements, and handlers of commit events.** Each of the three routes sends two statements more, `impersonate` also asks the store once more, and a login commits once more. Listeners of flushes and updates hear nothing of it.
- **What happens to an account while its new password is hashed counts.** A user who is deleted meanwhile is not found (404; it was an error 500), one who is deactivated gets no new password, and of two changes with the same old password at the same time the second is refused, like any change with a wrong old password. Until now it replaced the password of the first. `PUT /users/me` checks the same before it changes the email. A reset by an administrator still replaces whatever password there is.
- **A token for a password reset works once, also when two requests come at the same time**, and no longer after a change of the password that comes between its check and the reset. `crud_users.reset_password` and `admin_reset_password` raise `TokenValidationError` then, if `verify_password_reset_token` has checked the token in the same session; the route answers 400, as for every token that is no longer valid.
- **`insert(User)` and `update(User)` take a list of rows**, as in `await session.execute(insert(User), [{...}, {...}])`. They raised `NotImplementedError`, because `User.permissions` was a hybrid property that could not be read of the class. It is an ordinary property now, and works on a user as before; `inspect(User).all_orm_descriptors` no longer lists it.
- **A request answers 503 when PostgreSQL refuses the connection or cannot be reached**, with a `Retry-After` header, and one line in the log has the method, the path and what PostgreSQL said. It was a 500 with a traceback. A wrong password or an unknown database in the settings gives the same answer, since the error of a connection does not tell them apart. A connection that is lost during a statement or a commit is still a 500, since the write may have taken effect. A handler of your own for `OperationalError`, `DBAPIError` or `SQLAlchemyError` gets the error as before; one for `Exception` or for the status 500, or a middleware that catches it, no longer does. ([When PostgreSQL gives no connection](https://davide.mezzogori.com/kwik/database/#no-connection))
- **An id that its column cannot hold is one that no row has, and such a filter value answers 400.** So `GET /users/99999999999999` answers 404, as every route of kwik with an id does but `GET /roles/{id}/available-users`, which gives all users for a role that does not exist; `?filter_key=id&value=99999999999999` answers 400. Both were a 500, and an error of PostgreSQL that ended the transaction. In your own code `AutoCRUD.get` returns `None` for such an id, `get_if_exist`, `update` and `delete` raise `EntityNotFoundError`, and `get_multi` and `create_if_not_exist` raise `BadRequestError` for such a filter, where all of them raised a `DataError` of SQLAlchemy: an `except DataError` around these calls no longer gets such an integer. This goes for each part of a composite key, and for the columns `SmallInteger`, `Integer` and `BigInteger`. A subclass with a `_get` of its own is not checked. A `skip` or `limit` of `get_multi` that is too large for PostgreSQL counts as the largest one. ([Core methods](https://davide.mezzogori.com/kwik/autocrud/#methods))
- **A request that violates a foreign key answers 409**, as `DELETE /roles/{id}` does for a role that is assigned. It was a 500 with a traceback. The client reads `The request conflicts with other data`, and a warning in the log has the method, the path and the name of the constraint. This is an exception handler of the application, so an `except IntegrityError` in your code goes on working, and so does a handler of your own for `IntegrityError`, `DBAPIError` or `SQLAlchemyError`. One for `Exception` or for the status 500, or a middleware that catches it, no longer gets the error, and a test that expects the exception from a request gets the 409. Every other `IntegrityError` that nobody catches is still a 500. ([Errors of the database](https://davide.mezzogori.com/kwik/writing-endpoints/#database-errors))
- **An update of a row that another request has just deleted answers 409**, with `The data has changed meanwhile, read it again`, and a warning in the log. It was a 500 with a traceback, a `StaleDataError` of SQLAlchemy. With a `version_id_col` in the model, so does an update of a row that has changed since the request read it. As for the foreign keys, an `except` and an exception handler of your own go on working. ([Errors of the database](https://davide.mezzogori.com/kwik/writing-endpoints/#database-errors))
- **A database password with an `@` works**, and so does a user with a `:` or `/`. kwik put both into the URI as they are, so what follows the `@` was read as the name of the host. Now such a value is taken as it is written, also a `%` in it, and is percent-encoded in `SQLALCHEMY_DATABASE_URI`. Every other value goes into the URI as before: one that you have percent-encoded yourself, as `p%40ss`, is still decoded. So is the name of the database, where what follows a `?` are options of the connection and a `?` in the name itself is written `%3F`, as before. If you pass the URI to Alembic's `config.set_main_option`, double each `%` in it.
- **The log at the start hides the password of the database also after a user with an `@`, `?` or `#` in the name.** The dump of the settings, which kwik logs at the level `DEBUG`, showed it there.
- **A WebSocket route on an `AuthenticatedRouter` or an `ApiKeyRouter` says what is wrong with it.** The two authenticate HTTP requests, so no client could connect to such a route, and the error only named a missing argument. Now a warning names the route when it is declared, or when a router that has it is included, and the `TypeError` of a connection says what to do: declare the route on a plain `APIRouter`, and authenticate with `authenticate_from_token`. `UserContext`, `current_user` and the other dependencies that authenticate raise the same error for a WebSocket on any router. An application that replaces the authentication by `dependency_overrides` can still connect. ([WebSocket routes](https://davide.mezzogori.com/kwik/writing-endpoints/#websockets))
- **A plain route of Starlette on an `AuthenticatedRouter` or an `ApiKeyRouter` logs a warning.** `route`, `add_route`, `websocket_route` and `add_websocket_route` come from Starlette, and no dependency of the router runs for what they declare: such a route has no authentication, and not the prefix of the router. Nothing said so. Now a warning names the route when it is declared, or when a router that has it is included. The route works as before, so look for these warnings after the update. Declare an HTTP route with `get`, `post` and the other decorators, and a WebSocket on a plain `APIRouter` with `authenticate_from_token`. ([The router](https://davide.mezzogori.com/kwik/writing-endpoints/#router))
- **In production the server stops without a delay when only gunicorn's master gets a SIGINT or SIGQUIT**, as from `kill -INT` or in a container whose stop signal is SIGINT. The workers did not react to what the master sends them then, and were killed after `BACKEND_GRACEFUL_TIMEOUT`, 30 seconds by default, without the shutdown of their lifespan. Now they stop as on SIGTERM: the lifespan ends, and requests that run have until 5 seconds before that timeout to finish. Until now they had all of it after a SIGINT. An application whose lifespan installs a handler of its own for SIGINT stops as before.
- **A statement does not outlive its task for long.** When a task of `AsyncRunner` was interrupted, or its process killed, while the database worked on a statement, PostgreSQL could go on with it and hold the locks of its transaction until it ended. The connections of `AsyncRunner` now set `client_connection_check_interval` to ten seconds, with which PostgreSQL 14 and newer end such a statement. A value of your own stays, unless it is 0 for the role, the database or the server. It costs one round trip for each `transaction()` block. ([Tasks and scripts](https://davide.mezzogori.com/kwik/database/#tasks-and-scripts))
- **A release of SQLAlchemy that changes what kwik needs of it gives a clear error.** The testing plugin and `kwik.bridge.wait` rely on a few names that SQLAlchemy does not document. When one of them is gone or works in another way, a `RuntimeError` names it, the version of SQLAlchemy and those that kwik supports, and says what to do. Before, it was an `AttributeError`, or the rules for the sessions of a test were no longer checked, without a sign.

## [2.0.0] - 2026-12-24

kwik is asynchronous throughout. Every function and method that uses the database or the auth session store is a coroutine under the name that it had, and the sessions are SQLAlchemy `AsyncSession` objects. Applications have to change; [Migrating to kwik 2.0](https://davide.mezzogori.com/kwik/migration-2.0/) explains how, with examples, and lists what happens to every public name. The HTTP routes of kwik are those of 1.18. Its tables need one migration.

### Breaking changes

- **Endpoints and dependencies that get the session, a context or the auth session store must be `async def`** and await what they call. The application does not start with one that gets them from kwik and stays `def`, also when it only passes them on: a `TypeError` names each of them. ([Endpoints and dependencies](https://davide.mezzogori.com/kwik/migration-2.0/#endpoints))
- **`kwik.dependencies.Session`, `Context.session` and `app.state.SessionLocal` are async**: `await` on each statement, `select(...)` in place of `session.query(...)`, `async with` in place of `with`. `Context` refuses a sync session. ([Sessions](https://davide.mezzogori.com/kwik/migration-2.0/#sessions))
- **The methods of `AutoCRUD`, `crud_users`, `crud_roles` and `crud_permissions` are coroutines**, and so are kwik's endpoint functions, `authenticate_from_token`, `verify_password_reset_token` and `forbid_privilege_escalation`. ([CRUD](https://davide.mezzogori.com/kwik/migration-2.0/#crud))
- **`context=` is required** by `crud_users.has_permissions`, `has_roles`, `get_permissions` and `get_roles`, by `crud_roles.get_users_with` and `get_permissions_assigned_to`, by `crud_permissions.get_roles_assigned_to` and by `forbid_privilege_escalation`. Replacements of these methods have to take it. ([Replacing methods of `crud_users`](https://davide.mezzogori.com/kwik/migration-2.0/#override-contract))
- **Relationships have to be loaded before they are read.** `User.roles`, `Role.permissions`, `Role.users` and `Permission.roles` are `lazy="raise"`; the first two came with every user and role until now. `update` unloads the relationships that `select_options` does not name. Use loader options, `select_options` or `refresh`. ([Relationships](https://davide.mezzogori.com/kwik/migration-2.0/#relationships))
- **`AutoCRUD.get` with `select_options` always reads the row** and refreshes an object that the session holds. In 1.x it returned the object as it was. `create` loads what the options name too: a collection whose rows are added afterwards by their foreign key has to be loaded again. ([CRUD](https://davide.mezzogori.com/kwik/migration-2.0/#crud))
- **Auth session stores are async**: the methods of `AuthSessionStore` and the functions of `kwik.auth` that use a store. `revoke_user` was optional, and every store must have it now, so a change or reset of a password always ends the sessions of the user. `Kwik` refuses a store that lacks a method or has a sync one. ([Auth session stores](https://davide.mezzogori.com/kwik/migration-2.0/#auth-stores))
- **With an auth session store an access token lives 15 minutes**, not seven days: the value of the new `SESSION_ACCESS_TOKEN_EXPIRE_MINUTES`. A client that never refreshes is logged out then. An application with a store that has set `ACCESS_TOKEN_EXPIRE_MINUTES`, which counts only for tokens without a session now, sets the new one. Without a store nothing changes. ([Settings](https://davide.mezzogori.com/kwik/migration-2.0/#application-settings))
- **The names of roles and permissions are unique, and so are their assignments.** The four tables get unique indexes and constraints, so a database needs a migration, and its duplicates have to go first. `create` and `update` of `crud_roles` and `crud_permissions` raise `DuplicatedEntityError` for a name that is taken, also in tests, and `crud_users` does so for an email, where it raised an `IntegrityError`; the routes answer 409, also when two requests come at the same time. ([The tables of kwik](https://davide.mezzogori.com/kwik/migration-2.0/#tables))
- **`ApiKey.created_at` has a time zone**, as the other times of a key, and the default of `ApiKey.prefix` is `kwik_` in place of `tbk_`. Keys that exist keep what is stored. ([The tables of kwik](https://davide.mezzogori.com/kwik/migration-2.0/#tables))
- **`AutoCRUD` without `list_allowed_fields` filters and sorts by no field.** Until now it allowed every column whose name does not look like a secret, also one that the response leaves out. Name the fields, or set it to the new `kwik.crud.ALL_FIELDS` to keep that. The client gets a 400 that names the field, and a warning in the log tells the developer what to set. ([CRUD](https://davide.mezzogori.com/kwik/migration-2.0/#crud))
- **`seed_db` must be `async def`**, or `Kwik(...)` raises `TypeError`.
- **On a route with API key authentication, the key alone decides who made the request.** `current_user`, `current_token` and `UserContext` answer 401 there, also when a bearer token is sent along. Use `resolved_user` or `ApiKeyContext`.
- **Overrides of kwik's private authentication dependencies may no longer reach what they did**: one of `get_token` does not reach `current_user` and `UserContext`. The table of names says what to override.
- **Every route of an `AuthenticatedRouter` checks the account**, also one that does not ask for the user: the token of a deactivated or deleted account is refused and, without an auth session store, one from before a password change. Those routes send a statement more and hold a database connection from their start, as routes that ask for the user always did; commit the session before a long wait for something else. ([Bearer tokens](https://davide.mezzogori.com/kwik/authentication/#bearer-tokens))
- **Whoever impersonates has to hold `impersonification`** and, with the privilege escalation guard on, each permission that the impersonated user holds. Both are checked on each request and at the refresh, whichever route began the impersonation. `refresh_session` requires `context=` for it. ([Impersonation](https://davide.mezzogori.com/kwik/authentication/#impersonation))
- **A new name for a permission takes `role_update` as well as `permission_update`**, with the privilege escalation guard on or off. `PUT /permissions/{id}` answers 403 without it.
- **The privilege escalation guard covers more.** The permissions of inactive roles protect an account too, and those of active roles also when a replaced `crud_users.get_permissions` leaves them out. Renaming a role, switching it off, and taking permissions or users from one, are refused to a caller who lacks a permission that it grants, as is deleting a permission that a role has. `role_update` with `permission_update` is enough for all of these, and for an account that only an inactive role protects. Each refusal names its reason in the answer and logs a warning. ([Privilege escalation guard](https://davide.mezzogori.com/kwik/authentication/#escalation-guard))
- **The defaults of a settings class count when kwik derives other settings.** A subclass that gives `POSTGRES_SERVER`, `APP_ENV` or `BACKEND_WORKERS` as a default gets the database URI, `DEBUG` and `HOTRELOAD` that belong to it. Until now kwik read only the environment and the arguments there, so such an application may get other values. A default for the URI itself counts only if none of the `POSTGRES_*` fields that name the database is given. One of these as an argument, as in `BaseKwikSettings(POSTGRES_DB="shop_test")`, now wins over a URI in the environment. `validate_interdependent_fields` and `derive_hotreload` are gone. ([Settings](https://davide.mezzogori.com/kwik/migration-2.0/#application-settings))
- **The errors of the database leave out the values of the row**: the parameters of the statement, and the detail in which PostgreSQL quotes them. They went to the log with every error that nobody caught. Code that needs them reads `error.orig.diag`. `POSTGRES_HIDE_PARAMETERS=False` shows them, as the `settings` fixture of the testing plugin does. ([Settings](https://davide.mezzogori.com/kwik/migration-2.0/#application-settings))
- **A request that gets no database connection within `POSTGRES_POOL_TIMEOUT` answers 503** with a `Retry-After` header, and one line in the log names it. It was a 500 with a traceback. A handler of your own for `SQLAlchemyError` no longer gets that timeout. ([Endpoints and dependencies](https://davide.mezzogori.com/kwik/migration-2.0/#endpoints))
- **The packages for tests are in the extra `kwik[testing]`**: pytest, pytest-asyncio, Testcontainers and `httpx2`. An application puts it into its development dependencies. If one of them is missing or too old, the test run stops with an error that names the extra. ([Settings of the tests](https://davide.mezzogori.com/kwik/migration-2.0/#settings-of-the-tests))
- **The testing plugin is async.** It needs `asyncio_mode = "auto"` and `asyncio_default_fixture_loop_scope = "session"`, and refuses to run with `-p no:warnings` or `-p no:unraisableexception`. `client` is an async client of `httpx2`, the factories and `Scenario.build` are awaited, and the application has a session of its own in tests: flush before a request. `engine` is an `AsyncEngine`, and `kwik_schema` creates the tables: an override of `engine` that ran migrations becomes one of `kwik_schema`. ([What changes in the tests](https://davide.mezzogori.com/kwik/migration-2.0/#tests))
- **The tests drop only tables that they have created.** `kwik_schema` stops the run, and leaves the database as it is, when it finds one of the tables, or of their types and sequences, there already; the fixtures of 1.18 used such a database and dropped its tables at the end. The `settings` of the plugin, and your own with `POSTGRES_*` arguments, name the database of the tests also when the environment has a `KWIK_SQLALCHEMY_DATABASE_URI`. ([Use an existing database](https://davide.mezzogori.com/kwik/testing-fixtures/#use-an-existing-database-no-container))

### Added

- **`Kwik(auth_session_store_factory=...)`** builds the auth session store for each request, on its database session, so a SQL store needs no dependency override. `kwik.auth.store_for(app, session)` gives the store to code outside a request.
- **`kwik.database`**: `create_async_engine`, `create_async_session_factory`, `create_async_session`, `async_session_scope` and `KwikAsyncSession`. When the rollback after an error fails too, `async_session_scope` raises the original error and logs the other one; `session_scope` raises that of the rollback, as before. The sync functions stay, for Alembic and offline tools.
- **`kwik.database.after_commit(session, fn, ...)`** runs a function once the transaction of the session has committed, and drops it when that transaction, or the savepoint in which it was registered, is rolled back. Coroutine functions are awaited, others run in a worker thread. `drain_after_commit` is for commits that go past the session.
- **`kwik.database.on_engine_created(callback)`** calls a function with every engine that kwik creates, for example to instrument it.
- **`kwik.runner.AsyncRunner`** runs coroutine functions from Celery tasks and scripts and gives them a session. The exception of a soft time limit cancels the coroutine and rolls back its transaction.
- **`kwik.bridge`** (`call_sync`, `session`, `wait`) lets the functions that a library calls synchronously use the async session.
- **`kwik.concurrency.run_blocking`** runs a blocking call in a worker thread. `kwik.security` has the coroutines `hash_password`, `check_password` and `burn_password_check_async`, which use it.
- **`kwik.exceptions.BadRequestError`** answers 400 with its text. kwik raises it where it raised a `ValueError` for the client: a wrong filter or sort field, a wrong path of an upload. It is a `ValueError` too.
- **`awaitable_attrs` on all models**: `Base` derives from SQLAlchemy's `AsyncAttrs`.
- **`kwik.seed.seed_admin_user`** creates the built-in permissions and the first administrator, from `FIRST_SUPERUSER` and `FIRST_SUPERUSER_PASSWORD`, which only the tests used until now. `Kwik(seed_db=seed_admin_user)` takes it as it is. It can run at every start and in several workers at once, creates nobody where there is an administrator, logs what it did, and refuses the default password in production; elsewhere a warning says that it is used. ([The first administrator](https://davide.mezzogori.com/kwik/authentication/#first-administrator))
- **Warnings at start**: dependency overrides in production, which slow down every request; a database whose time zone is not UTC; tables of kwik that lack the unique indexes and constraints of 2.0; an `ACCESS_TOKEN_EXPIRE_MINUTES` that is lower than the lifetime of the tokens of auth sessions.
- **Types**: kwik ships `py.typed`, so mypy finds a missing `await` on a call of kwik.
- **Testing**: `KwikClient` with `sibling` and `after_request`, `is_refresh`, and the fixtures `concurrent_client` (requests at the same time, with real commits, on a copy of the database), `sibling_session`, `task_runner` (tasks of `AsyncRunner` on the test's connection), `sync_session`, `sync_engine` and `kwik_schema`, and `bind_app_sessions`. A coroutine that is never awaited fails the test, and so do asyncio tasks that a test leaves running.
- **`kwik-migrate`**, a tool that prepares a 1.18 application for the move and converts it. It is in [`tools/kwik-migrate`](tools/kwik-migrate/README.md) of the repository and not on PyPI: `uvx` runs it from there, with the [command in the guide](https://davide.mezzogori.com/kwik/migration-2.0/#order).

### Changed

- **`last_modification_time` is set by the application**, in naive UTC, and not by the database. It is known right after the flush, and is the moment of the flush, not the beginning of the transaction.
- `crud_users.get_permissions` and `get_roles` run one query each, whatever the user has loaded, and return their lists in the order of assignment. `has_permissions` no longer reads the loaded roles of a user that belongs to no session.
- A user is loaded without roles and permissions, so requests with a bearer token send fewer statements. The token is decoded, its auth session checked and its user loaded once per request, however many dependencies need them.
- When a client leaves a streaming response during a statement, the last commit can fail. kwik then rolls back and logs one warning.
- **Requests with one API key run at the same time.** Each held the row of the key until its end, so they ran one after the other and kept connections of the pool waiting. `last_used_at` is written when the key is accepted, at most once a minute: it may be a minute old, and a request that fails counts too, unless its session was in a transaction before.
- **The login holds no database connection while it checks the password**, and the hashing of passwords has worker threads of its own, one for each processor. Many logins at once delay the other requests less. `crud_users.authenticate` ends the transaction in which it reads the user, unless the session was in one before.
- **A `ValueError` that kwik answers with 400 logs a warning** with its class, the method and the path, since most often it is a mistake of the server. kwik 3 will answer it with 500: raise `BadRequestError` for a mistake of the client. The message, which may quote data, is not logged.
- `ACCESS_TOKEN_EXPIRE_MINUTES` must be positive, and a `BACKEND_WORKERS` that is no number is refused; it meant one worker. In development, several workers without a `SECRET_KEY` log a warning, since each generates its own.
- The settings that a start logs at the level `DEBUG` hide more: a URL's credential without a password, the URL types of pydantic, and names with `PWD`, `AUTH`, `JWT`, `SALT` or `WEBHOOK`.
- The token for a password reset names its type, `reset`, and `POST /login/reset-password` accepts no other. Reset tokens of 1.18, which name none, work until they expire after 48 hours.
- `import kwik` no longer imports `kwik.testing`, and with it pytest and Testcontainers. The attribute `kwik.testing` imports it on first use, and `from kwik import *` leaves it out.
- The command `kwik` finds the application that it is given in the current directory too, as `uvicorn` does. It has the options `--help` and `--version`, and refuses arguments that it does not know.
- `assert_max_queries` takes a session or an engine. Its first parameter is called `target`; it was `session`.
- In tests, `admin_user` and `regular_user` are put back to what they were after each test. `user_factory(admin=True)` and `Scenario.with_admin_user` send far fewer statements.
- Dependencies: `anyio` and `greenlet` are new, and SQLAlchemy is required with its `asyncio` extra, from 2.1.7 on. The extra `testing` has `pytest-asyncio>=1.2` and `httpx2>=2.18` besides pytest and Testcontainers.

### Fixed

- `crud_users.create_if_not_exist(raise_on_error=True)` raises `DuplicatedEntityError` for a user that exists, as the other CRUD classes do. It returned the user.
- `import kwik` and `configure_logging` leave the loguru handlers that the application added. They removed all handlers, not only the default one of loguru and that of kwik.
- **The session that `POST /login/stop_impersonating` opens is as old as the impersonator's own**: it takes over its `created_at` and expires no later, so the limit that a store sets on the age of a session holds. `open_session(continues=...)` does the same for your own routes.
- **The connection pool could block itself under load.** In 1.x a request held its database connection while it waited for a thread, and the threads waited for a connection. With many requests at once, both waited until `POSTGRES_POOL_TIMEOUT`, and requests failed. A request to an `async def` endpoint needs no thread to go on now.
- **An email that another account has is refused with 409** by `POST /users/` also when two requests create the account at the same time, and by `PUT /users/{id}` and `PUT /users/me`. These answered 500.
- **`GET /roles/{id}/available-users` and `crud_roles.get_users_without`** return the users who are not in the role, each once. They also returned one in the role who had another role too.
- **The auth session was read twice** on a route with a permission check, and the token was decoded twice. Both happen once per request now.
- **Every user came with its roles and every role with its permissions**, in statements of their own, whether anything used them or not.
- **WebSocket routes did not work in a `Kwik` application**, not even one without dependencies. They do now, with `Session`, `Settings` and `AuthSessions`.
- The usage text of the `kwik` command and the docstring of `kwik.run` named an argument that does not start, `myproject.main`. The one that works is `myproject.main:kwik_app`, the module and the name of its `Kwik` object.
- **`create_if_not_exist` of `crud_roles` and `crud_permissions` did not find a name with capitals or spaces around it**, which is stored in lower case, and wrote another row at each call. It finds the row now, and so does `get_by_name`.
- **`crud_users.create_if_not_exist` did not find an email with capitals in the domain**, which is stored in lower case: the second call failed. It looks for the email as it is given and then as it is stored. `get_by_email` and the login still compare exactly.
- `Scenario` keeps copies of the lists of roles and permissions that it is given. It added the admin role to the caller's own list.

### Performance

kwik 2.0.0 against 1.18.0 on one machine, with 100 users at once and one worker (with two workers in brackets); [all numbers](https://github.com/dmezzogori/kwik/blob/v2.0.0/bench/results/2.0.0.md) and how they were measured:

- A page of users without authentication: 634 requests per second in place of 316 (1,205 in place of 908).
- `GET /users/?limit=20`: 293 in place of 97 (548 in place of 283). A part of this is that 2.0 sends half as many statements.
- The same with an auth session store: 267 in place of 61 (497 in place of 147). Most of this is what the dependency override for the store cost in 1.18.
- 500 rows changed in one request, 20 users: 49 in place of 24.5 (99 in place of 50).
- The login is as fast as before, since bcrypt sets its pace.
- Beside slow work in Python, such as a long computation, one worker answers fewer light requests when both come without a pause: 25 per second in place of 29, with a p95 of 8.6 s in place of 3.9 s, while it does a quarter more of the slow work. With that work at a fixed rate it is 205 in place of 69. See [Blocking calls](https://davide.mezzogori.com/kwik/migration-2.0/#blocking) for where such work belongs.

### Removed

- `kwik.crud.autocrud._sort_query`: use `kwik.crud.sort_query`.
- The names of the module `kwik.testing.fixtures.worker_client`, among them `WorkerClient` and `WorkerClientRegistry`; the module itself is still there, empty. The fixture `client` does their work, and the fixtures and `DEFAULT_ALLOWED_THREAD_PREFIXES` are in `kwik.testing.fixtures`.
- `IdentityAwareTestClient._get_auth_token`: use `token_for`. The login with the password form, which `IdentityAwareTestClient` fell back to without settings, is gone as well.

An import of one of these names raises an `ImportError` that links to [Removed names](https://davide.mezzogori.com/kwik/migration-2.0/#removed-names).

### Migration

1. On 1.18, load the relationships that your code reads and replace `session.query(...)`, with the help of `kwik-migrate prepare lazy-loads` and `kwik-migrate prepare query`. Your tests prove it before anything else changes. Look for duplicate roles, permissions and assignments in the database.
2. Run `kwik-migrate convert`, raise the dependency to 2.0, add `kwik[testing]` to the development dependencies, set the two asyncio settings of pytest, and go through the list that the tool writes.
3. [Migrate the tables of kwik](https://davide.mezzogori.com/kwik/migration-2.0/#tables) before 2.0 starts on a database, and remove the duplicates in the same revision; the guide has the SQL and the operations for Alembic. Release it together with a change of your seeds: the names in the `filters` of `create_if_not_exist` in lower case and without spaces around them.
4. Run the tests and a type checker, then start the application: it names the endpoints and dependencies that still have to become `async def`, and does not start with them. The guide has a [table of errors](https://davide.mezzogori.com/kwik/migration-2.0/#errors) with cause and remedy.

## [1.18.1] - 2026-12-24

### Fixed

- **The testing plugin's `settings` always point at its own container.** With `KWIK_SQLALCHEMY_DATABASE_URI` in the environment, the fixtures used the database that it names, and dropped its tables at the end of the run.

### Migration

- A `settings` fixture of your own that passes `POSTGRES_*` values needs the same line: add `SQLALCHEMY_DATABASE_URI=""` to its arguments, or make sure that the variable is not set where the tests run. The line works with 1.18.0 too.

## [1.18.0] - 2026-12-18

The testing fixtures become a single plugin that a project can use as it is, and the test suite runs faster. Read Migration if your project has its own copies of these fixtures. It also fixes a 1.17.0 regression that stopped `python -m kwik <module>` from starting in production when the secret key comes from a secrets directory.

### Added

- **`kwik.testing.fixtures` is the single plugin entry.** `pytest_plugins = ["kwik.testing.fixtures"]` registers the core fixtures, the factories, the client and the bcrypt memo, and the `real_bcrypt` marker.
- **`kwik_app`, `auth_store`, `client` and `kwik_allowed_thread_prefixes` fixtures.** `client` is a `TestClient` whose requests run on the test's `session`, so the test sees the API's writes without a commit and everything is rolled back. Each application's lifespan runs once per worker (`WorkerClient`, exported from `kwik.testing.fixtures`), entered by the first test that uses `client` with it, after the schema and the seeded users exist. Directories that override `kwik_app` differently each get a client for their own application. After each test the client configuration, `app.state`, the dependency overrides and the middleware stack are restored.
- **The client fails a test that leaves state behind.** `bind` fails a test that leaves dependency overrides behind or removes any, including the `_get_session` override, and a test that starts a thread that is still running. The thread check is on by default: it compares thread objects with a snapshot taken when `bind` starts, and allows threads whose name starts with a prefix in `kwik_allowed_thread_prefixes` (default `DEFAULT_ALLOWED_THREAD_PREFIXES`, `("AnyIO worker thread", "asyncio_")`, exported from `kwik.testing.fixtures`). `WorkerClient.__exit__` checks for leaked threads again at the end of the worker.
- **`rolled_back_session(engine)`**, exported from `kwik.testing.fixtures`, for the same isolation outside the `session` fixture.
- **A bcrypt memo and the `real_bcrypt` marker.** The plugin memoizes `bcrypt.gensalt`, `hashpw` and `checkpw` at the real cost (12 by default). Users created with the same password get equal hashes and equal `pwd` fingerprints; a test that needs them to differ uses distinct passwords or `@pytest.mark.real_bcrypt`.
- `seed_admin_user(session=..., settings=...)`, exported from `kwik.testing.fixtures`, which `admin_user` uses.
- **`ServerSettings` and `UploadSettings`** in `kwik.settings`: the server fields (`APP_ENV`, `BACKEND_HOST`, `BACKEND_PORT`, `BACKEND_WORKERS`, `BACKEND_GRACEFUL_TIMEOUT`, `HOTRELOAD`, `LOG_LEVEL`) and the upload fields (`UPLOADS_DIR`, `UPLOADS_MAX_BYTES`), with the same `KWIK_` environment names, defaults and validation. Neither needs a secret key. `BaseKwikSettings` now inherits its fields from both; its env names, defaults and validation are unchanged.
- **`run(kwik_app, settings=...)`** takes the server settings to run with. Without it, `run()` uses the Kwik instance's settings, or `ServerSettings()` for a module path.

### Changed

- **Nothing in the testing plugin is autouse any more, apart from the bcrypt memo.** The PostgreSQL container, the schema and the seeded users are created by the first test that requests `session`, `client`, a factory or a context, so tests that do not use the database do not start Docker.
- **`session` rolls everything back, commits included.** It joins an outer transaction in `create_savepoint` mode: `commit()` releases a SAVEPOINT and `rollback()` rolls back to one. `rollback()` therefore keeps work committed earlier in the test, and `after_commit` fires once per commit. `session` depends on `admin_user` and `regular_user`.
- **`assert_max_queries` no longer counts `SAVEPOINT`, `RELEASE SAVEPOINT` or `ROLLBACK TO SAVEPOINT`.** The rolled-back session emits them lazily, including after each commit.
- **`HOTRELOAD` is derived in `ServerSettings.derive_hotreload`**, which runs after a subclass's `validate_interdependent_fields`. A subclass that set `HOTRELOAD` there must override `derive_hotreload` instead.
- **`model_fields` and `model_dump()` list the upload and server fields first** on `BaseKwikSettings` and its subclasses. Env names, defaults and validation are unchanged.
- The `core_fixtures` module docstring now says that the default `settings` needs Testcontainers and Docker.

### Fixed

- `python -m kwik <module>` / `run()` and `store_file()` without settings no longer fail in production when the secret key comes only from a secrets directory (regression in 1.17.0); they read only the server or upload settings they need.

### Performance

- The test suite is about 2.4 times faster: `uv run pytest -n 2 --no-cov` took 51.74 s before this work and takes 21.3 s now. Nearly all of the gain comes from the bcrypt memo. One application lifespan per worker and the bulk seeding of the admin's permissions add a little; starting the database only for tests that use it does not shorten a full run, it spares Docker in runs that select no database test.
- `admin_user` inserts the permissions and their role links in two statements instead of one per permission.
- The startup settings dump is built only when debug logging is on.

### Migration

- Switch `pytest_plugins` to `"kwik.testing.fixtures"`. The `kwik.testing.fixtures.core_fixtures` and `kwik.testing.fixtures.factories` entries are no longer a supported entry point: used alone they silently omit the bcrypt memo, the client and the `real_bcrypt` marker, so replace them with `kwik.testing.fixtures` rather than adding it next to them.
- Drop the project's copies of the bcrypt memo, `session` and `client`. Two memos would stack, and a project `session` or `client` would shadow the shipped ones. Remove the project's own `real_bcrypt` ini marker.
- Override `kwik_app` to test your own application, and `auth_store` too if it uses another session store.
- Extend `kwik_allowed_thread_prefixes` for threads your application starts on purpose, or the client fails the test.
- Tests that leave dependency overrides behind, or remove the `_get_session` override, now fail when `client` tears down. Remove the overrides a test adds before it ends.
- `session` now requires `admin_user` and `regular_user`. A project override of either must not itself depend on `session`, or pytest reports a recursive fixture dependency; seed through `engine` as the shipped fixtures do.
- Different `kwik_app` overrides per directory are supported: `client` sends each test's requests to the `kwik_app` that test resolves, so a project that re-declares its app and client fixtures in several directory conftests can drop the client copies.
- A test that touches the database without requesting `session`, `client` or a factory must request `session`, since the schema and the seeded users are no longer created for every test.
- Tests that relied on `rollback()` discarding earlier commits, or on `after_commit` firing at the end of the transaction, must be adjusted.
- Tests that count queries with `assert_max_queries` and subtract savepoint statements can drop the allowance.

## [1.17.0] - 2026-12-16

Hardening after a security audit of 1.16.0. Several defaults change; read Migration before upgrading.

### Security

- **Login no longer reveals which emails are registered through its response time.** An unknown email now spends the time of one bcrypt verification, like a wrong password does.
- **A password change or reset ends the access granted under the old password.** With an auth session store, `PUT /users/me/password`, `PUT /users/{id}/password`, `PUT /users/{id}/reset-password` and `POST /login/reset-password` revoke the user's sessions, except the one the change is made from, through the store's new optional `revoke_user` method (see Migration). Without a store, the tokens kwik's endpoints issue carry a fingerprint of the password hash (`pwd` claim) and are refused once the password changes. Tokens issued before this release, and tokens an application mints with `create_token` without `password_hash=`, have no fingerprint: they stay valid until they expire.
- **Impersonating and stopping no longer renews a token.** Without a store, the impersonation token and the token `POST /login/stop_impersonating` returns expire when the caller's original token does, and `stop_impersonating` checks that the impersonator still exists, is active and has not changed password.
- **Privilege escalation guard.** `POST /login/impersonate`, `PUT /users/{id}` and `PUT /users/{id}/reset-password` answer 403 when the target user holds a permission the caller lacks; `POST /roles/{id}/users`, and `PUT /roles/{id}` when it activates a role, answer 403 when the role grants one. `PRIVILEGE_ESCALATION_GUARD=False` restores the 1.16 behaviour.
- **`PUT /users/me` no longer accepts `is_active`, and changing `email` needs `current_password`** (403 otherwise). The route takes the new `UserSelfUpdate` schema.
- **The `ValueError` handler sends only the message of a plain `ValueError`.** Subclasses, such as a pydantic `ValidationError` raised inside an endpoint (which quotes its input), get `{"detail": "Invalid request"}`.
- **List queries are validated.** A negative `skip` or `limit` is a 422 (it was an unhandled database error), `limit` is capped by `PAGINATION_MAX_LIMIT` (default 1000), and a `filter_key` named `skip`, `limit`, `sort` or `context` is a 400 (it replaced that parameter, or crashed).
- **`AutoCRUD` without `list_allowed_fields` no longer filters or sorts on columns whose name contains `password`, `secret`, `token` or `hash`.**
- **Safer defaults.** `DEBUG` is off unless set (development switched it on). In production `SECRET_KEY` must be set and at least 32 bytes long, and `/docs`, `/redoc` and the OpenAPI document are not served unless `EXPOSE_DOCS=true`. Logged tracebacks no longer include the values of local variables (loguru `diagnose`).
- **`store_file` names files with a random UUID4** (UUID1 embedded the host's MAC address and the time) **and refuses files over `UPLOADS_MAX_BYTES`** (default 100 MiB) with the new `FileTooLargeError` (413), removing the partial file.
- **The startup settings dump redacts more.** Field names containing `PASS`, `KEY`, `CREDENTIAL` or `PRIVATE` are now hidden, and the rule is applied inside nested dictionaries and lists.
- **CI.** Workflows run with a read-only token unless a job asks for more, actions are pinned to commit SHAs, uv is pinned, and the documentation build installs hash-pinned requirements (`docs/handbook/requirements.txt`).

### Added

- `kwik.auth.revoke_user_sessions`, `InMemoryAuthSessionStore.revoke_user`, `kwik.dependencies.forbid_privilege_escalation`, `kwik.schemas.UserSelfUpdate`, `kwik.exceptions.FileTooLargeError`, `kwik.security.password_fingerprint` and `burn_password_check`.
- `create_token(expires_at=..., password_hash=...)`; `TokenPayload.exp` and `TokenPayload.pwd`.
- Settings `PRIVILEGE_ESCALATION_GUARD`, `PAGINATION_MAX_LIMIT`, `EXPOSE_DOCS`, `UPLOADS_MAX_BYTES`; `configure_logging(diagnose=...)`; `store_file(max_size=...)`.

### Fixed

- **`BACKEND_CORS_ORIGINS` never matched.** The origins were passed to the CORS middleware with a trailing slash, which no browser `Origin` header has, so every preflight was refused.
- **`KWIK_BACKEND_CORS_ORIGINS` as a comma-separated string failed to load** (`SettingsError`); both that form and a JSON list now work.

### Migration

- **Auth session stores:** add `revoke_user(self, user_id, *, at, except_session_id=None)`. In SQL: `UPDATE ... SET revoked_at = :at WHERE revoked_at IS NULL AND id IS DISTINCT FROM :except AND ((user_id = :user_id AND impersonator_user_id IS NULL) OR parent_session_id IN (the same user's own session ids, without :except))`; impersonation sessions opened from the excepted session stay active. Until the store has it, kwik logs a warning on each password change and the sessions stay active.
- **Production:** set `KWIK_SECRET_KEY` to at least 32 bytes, or startup fails. Set `KWIK_EXPOSE_DOCS=true` if something reads `/docs` or `openapi.json` in production.
- **Development:** set `KWIK_DEBUG=true` to get tracebacks in error responses again.
- **Clients that request more than 1000 rows** get a 422: page, or raise `KWIK_PAGINATION_MAX_LIMIT`.
- **Clients of `PUT /users/me`:** send `current_password` when the email changes; `is_active` is ignored, and a body with nothing but `is_active` is a 422. Use `PUT /users/{id}` to deactivate an account.
- **Impersonation without a session store:** the impersonation token, and the token returned on stopping, last only as long as the token the administrator started with.
- **Applications without a session store:** a user's token stops working when their password changes, including the token the change was made with, so sign in again after `PUT /users/me/password`.
- **Role and user administration by non-superusers:** an account can no longer act on users, or assign roles, with permissions it does not itself hold. Give the administering role those permissions, or set `KWIK_PRIVILEGE_ESCALATION_GUARD=false`.
- **Models that relied on filtering or sorting by a column named like a secret** (for example `token_type`): list it in `list_allowed_fields`.
- **Uploads over 100 MiB:** raise `KWIK_UPLOADS_MAX_BYTES` (0 disables the limit).
- **Code that raises a `ValueError` subclass to produce a 400 with its message:** raise a plain `ValueError`, or a `KwikError`.

## [1.16.0] - 2026-12-16

A dependency sweep: security fixes, the move to SQLAlchemy 2.1 and psycopg 3, and the FastAPI, gunicorn and httptools ranges reopened. Read Migration before upgrading.

### Security

- **FastAPI is now `>=0.163.2`**, which fixes [GHSA-f56c-v883-vx8r](https://github.com/fastapi/fastapi/security/advisories/GHSA-f56c-v883-vx8r), a denial of service through quadratic processing of request parameters in FastAPI 0.123.2 to 0.163.1. The 1.15 range (`<0.141`) could not receive the fix.
- kwik's own `uv.lock` is refreshed, which resolves the open Dependabot alerts on certifi (GHSA-6q48-6c7w-9gw2, compromised emSign intermediates; now 2026.11.20), dnspython (GHSA-vvf4-9x63-8xvv, GHSA-45c3-73f7-pv4m; now 2.9.2) and filelock (dev-only, through pre-commit; now 4.3.3). kwik does not pin these, so applications get the fixes by refreshing their own lock.

### Added

- **`Kwik(telemetry=...)`** passes a `fastapi.telemetry.TelemetryConfig` dictionary to `FastAPI(telemetry=...)`, which configures FastAPI's native OpenTelemetry instrumentation: `tracing`, `metrics`, `logs` and `operation_spans` switch its parts on or off, `tracer_provider`, `meter_provider` and `logger_provider` replace the global providers, and `auto_configure` adds OTLP exporters from environment variables. Omitted keys keep FastAPI's defaults, and `None` (the default) passes nothing.

### Fixed

- **List filters compare values with the column's type.** `AutoCRUD.get_multi()` and `create_if_not_exist()` read a string filter value as the Python type of its column before comparing, so `?filter_key=is_active&value=true` or `?filter_key=id&value=1` works under psycopg 3, which binds parameters with their declared type. A value that cannot be read as that type (`?filter_key=id&value=abc`) is a 400.

### Changed

- **BREAKING: the PostgreSQL driver is psycopg 3.** The `psycopg2-binary` dependency is replaced by `psycopg[binary]>=3.2,<4`, and the URL that `BaseKwikSettings` builds from the `POSTGRES_*` settings is now `postgresql+psycopg://...` (it was `postgresql://...`). See Migration.
- **BREAKING: SQLAlchemy is now `>=2.1,<2.2`** (it was `>=2.0.0,<3.0.0`). SQLAlchemy 2.1 resolves a bare `postgresql://` URL to psycopg 3, so a 1.15 application that refreshed its lock onto 2.1 failed with `No module named 'psycopg'`; requiring 2.1 together with psycopg 3 keeps bare URLs working. The range stops at the next minor release so that a future default change cannot reach applications unannounced. 2.1 also autoflushes before every `Session.execute()`, including `text()` statements.
- **FastAPI is now `>=0.163.2,<1`** (locked at 0.165.2, with Starlette 1.10 and uvicorn 0.56). The range is open across FastAPI minor releases so that applications can take FastAPI security fixes without waiting for a kwik release; kwik's CI, fed by Dependabot updates to its lock, is what catches a FastAPI release that breaks kwik. Behaviour changes between 1.15's 0.140.7 and 0.168.1 that can reach application endpoints:
  - Forms: an empty scalar form value counts as missing (0.149), an unselected browser file input counts as missing (0.150). (0.147 made an omitted bool form field `False` and 0.162 reverted it, so bool form fields behave as in 1.15.)
  - A parameter default is no longer validated unless `validate_default=True`, and a default no longer counts as set for `exclude_unset` (0.148).
  - A JSON `null` is distinct from an omitted value: a non-nullable body parameter rejects `null` even when it has a default (0.151).
  - `Path`, `Query`, `Header`, `Cookie`, `Body`, `Form` and `File` no longer accept unknown keyword arguments (0.155), and `FastAPI()` no longer accepts `openapi_prefix` or extra keywords (0.145).
  - A parameter model's `extra` setting now covers every submitted field in its location (0.160): a query-parameter model with `extra="forbid"` on a kwik list endpoint rejects the sibling `skip`, `limit`, `filter_key` and `value` parameters.
  - FastAPI has native OpenTelemetry (0.142). It switches itself on when the process has a global tracer or meter provider, and steps aside when `opentelemetry-instrumentation-fastapi` already wraps the app. `Kwik(telemetry=...)` configures it (see Added).
  - Starlette's `TestClient.stream()` streams response bodies (1.9); tests that call it directly may see different buffering.
- **gunicorn is now `>=26.2.1,<28`.** kwik runs gunicorn with its uvicorn worker, so requests are parsed by uvicorn and httptools; gunicorn 27's stricter HTTP parsing and the 26.2 HTTP/2 fixes apply only to applications that run gunicorn with another worker class.
- **httptools is now `>=0.8.0,<0.10`** (0.9 updates llhttp).
- **testcontainers is now `>=4.15.0`**, and the `postgres` fixture imports `PostgresContainer` from `testcontainers.community.postgres` (the old `testcontainers.postgres` path is deprecated) and passes `driver="psycopg"`, so its `get_connection_url()` names psycopg 3.
- `PasswordTooLongError` uses Starlette's `HTTP_422_UNPROCESSABLE_CONTENT`, since `HTTP_422_UNPROCESSABLE_ENTITY` is deprecated; the status code is still 422.
- **The gunicorn worker uses uvicorn's `websockets-sansio` WebSocket implementation** (it was `websockets`, which uvicorn deprecates and will repoint at `websockets-sansio`). Applications see the same ASGI WebSocket interface, and `ws_max_size`, ping and per-message-deflate settings still apply; `ws_max_queue` has no effect under the sansio implementation. The startup `UvicornDeprecationWarning` is gone.
- Development: ruff `>=0.17.0` (0.17.6 in the lock and the pre-commit hook; `CPY001` is ignored, and ruff now also formats Python code blocks in the Markdown docs). Dependabot watches the `uv` ecosystem as well as GitHub Actions.
- **Supply-chain cooldown for kwik's own lock.** `[tool.uv] exclude-newer = "7 days"` makes `uv lock` ignore releases younger than a week, and the Dependabot `uv` entry has a matching 7-day cooldown (security updates are not delayed). For an urgent fix, exempt the package with `exclude-newer-package`. `required-version = ">=0.9.17"` makes older uv releases, which cannot read the relative duration, stop with an upgrade message. This affects only kwik's development lock, not the ranges applications install.

### Migration

1. **Database URL.** If the application builds its URL from the `POSTGRES_*` settings, nothing changes. If it sets `SQLALCHEMY_DATABASE_URI` itself, a bare `postgresql://` URL keeps working under SQLAlchemy 2.1; a URL that names `+psycopg2` must become `+psycopg` (or the application must add `psycopg2-binary` to its own dependencies). Tests that assert the generated URL starts with `postgresql://` must expect `postgresql+psycopg://`.
2. **Direct psycopg2 use.** Code that imports `psycopg2` (raw connections, `psycopg2.extras`, `psycopg2.errors`) moves to `psycopg`; on a wrapped DBAPI error, `exc.orig.pgcode` becomes `exc.orig.sqlstate`.
3. **Server-side parameter binding.** psycopg 3 sends parameters separately from the SQL, with their declared type, instead of pasting them in as literals. Statements that worked under psycopg2 can now fail:
   - `text("... IN :ids")` with a tuple fails with a syntax error at `$1`. Use `bindparam("ids", expanding=True)` or `= ANY(:ids)`.
   - A bound parameter where PostgreSQL accepts none (`SET x = :v`, DDL) fails; inline a safely quoted literal.
   - A `text()` holding several statements fails once it has parameters ("cannot insert multiple commands into a prepared statement"); run the statements separately.
   - Comparing or inserting a value of the wrong Python type fails where PostgreSQL has no implicit cast, also in ORM statements: a `str` against an `Integer` or `Boolean` column, or a `String`-mapped attribute over a `uuid` or enum column. Pass values of the column's type or fix the mapping.
   - SQL captured by `assert_max_queries` now carries casts such as `$1::VARCHAR`; assertions on statement text may need updating.
4. **PgBouncer in transaction mode.** psycopg 3 prepares a statement server-side after it runs five times on a connection, which transaction-mode PgBouncer does not support. kwik's lifespan always builds the engine with `kwik.database.create_engine(settings)`, which takes no driver arguments, so kwik 1.16 has no setting for `prepare_threshold`; behind PgBouncer, use session-mode pooling or connect directly.

## [1.15.0] - 2026-11-23

### Added

- **`sort_query` is public**, exported from `kwik.crud`. It is the ordering step of `AutoCRUD.get_multi()` (one `ORDER BY` term per `(field, direction)` pair, `ValueError` for a field that is not a mapped column), for CRUD classes that build their own select statement. Its signature and behaviour are those of the former private `kwik.crud.autocrud._sort_query`. The handbook's AutoCRUD page shows its use.

### Deprecated

- **`kwik.crud.autocrud._sort_query`.** It still works and delegates to `sort_query`, but emits a `DeprecationWarning` and is removed in kwik 2.0. Import `sort_query` from `kwik.crud` instead.

## [1.14.0] - 2026-10-27

### Changed

- **BREAKING: an invalid, expired or revoked bearer token is a 401** with `WWW-Authenticate: Bearer error="invalid_token"`. It was a 400 `Invalid token`, raised from `TokenValidationError`. A missing or non-Bearer `Authorization` header is also a 401, with `WWW-Authenticate: Bearer`, and a `has_permission` route called with no credentials now sends that header too (its status was already 401). `decode_token` itself still raises `TokenValidationError`, so callers of `decode_token` are unchanged. Frontends that keyed on the old 400 to detect an expired token must handle 401.
- **BREAKING: `_resolve_current_user` takes a new required `store` keyword.** Applications that call it directly from an override pass `store=`; `None` keeps the 1.13 behaviour.
- **BREAKING: `kwik.dependencies.token.oauth2_scheme` and the private `_oauth2_optional` are gone.** The bearer dependencies read the header through `HTTPBearer` instead of the OAuth2 password form, so OpenAPI declares one `bearer` http scheme and no settings are read at import time. **Swagger UI's Authorize dialog now takes a pasted token**, not a username and password, because the password-flow scheme no longer exists.
- **`Token` has two new nullable fields**, `refresh_token` and `expires_in`. Both are `None` for a token minted without a session, so the 1.13 response is unchanged apart from the two null fields.
- **BREAKING: an inactive account is refused** (kwik #43 item 2). `current_user`, `has_permission` and `authenticate_from_token` answer 401 `Inactive user` when the acting account is inactive, or when the impersonator behind an impersonation token is inactive or missing; impersonating an inactive account still works. `POST /login/access-token` refuses an inactive account with the same answer as a wrong password, so sign-in does not reveal the account state. This holds with or without an auth session store, so the "nothing changes without a store" rule does not cover it. `authenticate_from_token` raises `InvalidBearerTokenError` (401), not `TokenValidationError` or `AccessDeniedError`, for a dead session or an inactive or missing acting account, so callers that catch the old exceptions must also catch it. An application that overrode the two dependencies to add this check can drop the override.
- **BREAKING: `api_keys.expires_at`, `revoked_at` and `last_used_at` are `timestamptz`** (kwik #43 item 3). `verify_api_key` compares and writes with `datetime.now(UTC)`; 1.13 wrote `last_used_at` with the process-local `datetime.now()`. An application that owns the table in its Alembic history migrates it (see Migration).
- **`IdentityAwareTestClient` no longer calls `POST /login/access-token`** when settings are given or `app.state.settings` is available: it mints the token itself. Application tests that relied on it to exercise login (rate limits, a deactivated account refused at sign-in, a wrong-password `RuntimeError`) must post the form themselves. A token is now minted for any user object with an `id`, so a request made as an inactive user gets 401 from the bearer check instead of the sign-in refusing it. **The client's `settings` argument changes meaning**: in 1.13 it only served to detect the admin email for the form login; in 1.14 it is the signing configuration, so a caller that passes a settings object whose `SECRET_KEY` differs from the app's now gets 401s. Pass the same settings the app is built from, or omit it and let the client read `app.state.settings` after the lifespan starts.

### Added

- **Auth sessions, in the new `kwik.auth` package.** `AuthSession` is the record and `AuthSessionStore` the protocol an application implements; kwik adds no table and no runtime dependency, and calls the store on every authenticated request so that a revoked session stops working at once. `InMemoryAuthSessionStore` is a lock-guarded reference store for tests and single-process use. `open_session`, `refresh_session`, `revoke_session` and `require_active_session` are the service functions. `Kwik(auth_session_store=...)` puts the store on `app.state`, and the overridable dependency `_get_auth_session_store` (annotated alias `AuthSessions`) hands it to the bearer dependencies. An application that passes no store gets 1.13 behaviour: tokens without `sid`, no refresh, the password-form login unchanged.
- **Refresh tokens that rotate.** `POST /login/refresh` (public, JSON body) exchanges a refresh token for a new access and refresh token. Rotation goes through the store's compare-and-set `rotate()`. The previous token presented again within `REFRESH_REUSE_GRACE_SECONDS` (30) of the rotation returns the identical successor, also when this request lost the rotation race, so a client that missed the response can retry; any other reuse revokes the session and its impersonation children. Refresh tokens carry only `typ`, `sub`, `sid`, `jti` and `exp`, and are deterministic (no `iat`) so a re-mint is identical. `refresh_session` refuses, and revokes, an impersonation session whose parent session is missing or inactive (revoked without the cascade, or expired).
- **`POST /login/logout`** revokes the current session. It answers 501 without a store and 401 for a token without `sid`; the latter cannot be reached over HTTP, since the bearer check refuses such a token first.
- **Impersonation sessions.** With a store, `POST /login/impersonate` opens a child session of the administrator's session (`impersonator_user_id` and `parent_session_id` set, its own refresh token), so revoking the administrator's session revokes it too. `POST /login/stop_impersonating` checks that the administrator's parent session is still active (401 otherwise), revokes the impersonation session and opens a fresh administrator session; the parent is left alone.
- **`create_refresh_token`**, `decode_token(token_type=...)` (a token of the other type is rejected), `TokenPayload.sid`, `typ` and `jti`, and `create_token(session_id=...)`, which adds `sid`, `typ` and `expires_in` only when a session is given. `authenticate_from_token` accepts an optional `store=`.
- **`REFRESH_TOKEN_EXPIRE_MINUTES`** (43 200, 30 days) and **`REFRESH_REUSE_GRACE_SECONDS`** (30) settings. `ACCESS_TOKEN_EXPIRE_MINUTES` keeps its 10 080 default (7 days); an application that adopts sessions sets it to minutes.
- `InvalidBearerTokenError` and `MissingBearerTokenError` (401, with a `WWW-Authenticate` challenge) and `AuthSessionsNotConfiguredError` (501). `KwikError` gains optional `headers`, passed through `http_exc` and the exception handler.
- **`SessionRevokedError`**, a subclass of `InvalidBearerTokenError` with the same 401 and `WWW-Authenticate: Bearer error="invalid_token"` header. `refresh_session` raises it after revoking a session (refresh-token reuse, or an impersonation session whose parent is missing or inactive); every other refusal stays `InvalidBearerTokenError`. Code that catches `InvalidBearerTokenError` still catches it.
- `RefreshRequest` in `kwik.schemas`, the body of `POST /login/refresh`.
- A handbook "Authentication" page documents bearer authentication, sessions, refresh, impersonation and the store protocol.

### Deprecated

- **`IdentityAwareTestClient` posting the password form.** It remains only as a fallback when no settings are available, emits a `DeprecationWarning`, and is removed in kwik 2.0.

### Fixed

- **`POST /login/stop_impersonating` with a non-impersonation token answers `400 Not impersonating`.** It used to leak a `ValueError` message from `int()`.
- **Impersonating while already impersonating is refused (403)**, with or without a store. It used to mint a token whose `kwik_impersonate` named the impersonated user rather than the administrator.

### Security

- **The startup debug log no longer prints secrets** (kwik #43 item 1). The lifespan logged `settings.model_dump()` at DEBUG, exposing `SECRET_KEY`, the database and superuser passwords and the assembled database URI. It now logs `redacted_settings_dump()`, which masks `SecretStr` values, `str` fields whose name contains `PASSWORD`, `TOKEN`, `DSN` or `SECRET`, and the password in URLs that carry credentials. Subclass fields follow the same rule.
- **A revocation made by `refresh_session` survives its 401.** kwik's app-wide commit dependency now commits the request's database session when `SessionRevokedError` propagates, then re-raises it unchanged; any other exception still commits nothing. Without this, a store bound to the request session (the handbook's recommended `_get_auth_session_store` override) wrote the revocation into a session that was rolled back when `refresh_session` raised, so a reused refresh token or an orphaned impersonation session stayed alive. Everything pending in the request session is committed with the revocation: on `POST /login/refresh` that is only the store's writes, but an application route that writes other data and then calls `refresh_session` has those writes committed too. If the commit fails, the client gets a 500 instead of the 401. This is a deviation from the 1.14.0 plan, approved during release review.
- **The PyJWT runtime floor is now `pyjwt>=2.15.0`** (was `>=2.10.0`), so an application cannot resolve a vulnerable PyJWT. **Locked dependencies upgraded** for the 43 Dependabot alerts open on 2026-10-27: pyjwt 2.15.1, anyio 4.14.2, filelock 4.2.4, urllib3 2.8.0, virtualenv 21.15.0.

### Testing

- `IdentityAwareTestClient.token_for(user)` signs an access token from the settings (the argument, else `app.state.settings`) and opens an auth session when a store is given or set on `app.state`. `_get_auth_token` delegates to it, so existing call sites keep working.
- `IdentityAwareTestClient(auth_session_store=...)` names the store explicitly. Pass it when the app's store is wired through the `_get_auth_session_store` override rather than `Kwik(auth_session_store=...)`; otherwise the client mints tokens without a session and every request is 401.
- `InMemoryAuthSessionStore` is available to application tests; kwik's own API fixtures now run with a store.

### Migration

Coming from 1.13:

- **Sessions need no action if you pass no store.** To adopt them: implement `AuthSessionStore` (see the handbook "Authentication" page), pass it as `Kwik(auth_session_store=...)`, set `ACCESS_TOKEN_EXPIRE_MINUTES` to minutes, handle `refresh_token` in the client, and have users sign in once, since tokens issued before the change carry no `sid`. Update frontends keyed on the old 400 to handle 401.
- **Inactive accounts stop authenticating**, with or without a store. Drop any override that added the check.
- **The API-key columns change type.** An application that owns the `api_keys` table adds this step to its own Alembic history, for `expires_at`, `revoked_at` and `last_used_at`:

  ```python
  import sqlalchemy as sa
  from alembic import op

  API_KEY_TIMESTAMPS = ("expires_at", "revoked_at", "last_used_at")


  def upgrade() -> None:
      for col in API_KEY_TIMESTAMPS:
          op.alter_column(
              "api_keys",
              col,
              type_=sa.DateTime(timezone=True),
              existing_type=sa.DateTime(),
              postgresql_using=f"{col} AT TIME ZONE 'UTC'",
          )


  def downgrade() -> None:
      for col in API_KEY_TIMESTAMPS:
          op.alter_column(
              "api_keys",
              col,
              type_=sa.DateTime(),
              existing_type=sa.DateTime(timezone=True),
              postgresql_using=f"{col} AT TIME ZONE 'UTC'",
          )
  ```

  If you skip the migration, every API key with an expiry answers 500, because the stored naive value cannot be compared with an aware `datetime.now(UTC)`; keys without an expiry keep working. Existing values are read as UTC. Check that the application's processes ran in UTC: kwik 1.13 wrote `last_used_at` with the local `datetime.now()`. Naive values an application writes (for example `expires_at`) are interpreted in the PostgreSQL session time zone, so write aware UTC datetimes instead.

## [1.13.0] - 2026-10-11

### Changed

- **BREAKING: new passwords must have at least 12 characters.** `NewPassword` now enforces `PASSWORD_MIN_LENGTH` (default 12, configurable between 1 and 72) on top of bcrypt's 72-byte bound, so `UserRegistration.password`, `UserPasswordChange.new_password`, `AdminPasswordReset.new_password` and every application schema reusing `NewPassword` refuse shorter passwords with a 422. The rule is length only, with no composition rules, following NIST SP 800-63B. `POST /login/reset-password` now validates its `password` as `NewPassword` (it was a bare `str`). **Existing accounts are unaffected**: verifying a password (login, `old_password`) stays unconstrained. Seeds and scripts that create accounts from configuration, such as the first superuser, validate with `context={"password_policy": False}` to skip the minimum; kwik's `admin_user` fixture does, so the development default `FIRST_SUPERUSER_PASSWORD="admin"` keeps working.
- **BREAKING: an inactive role is held by no one.** `crud_users.has_permissions` (and so every `has_permission` gate), `has_roles`, `get_roles`, `get_permissions` and `User.permissions` count active roles only, and `GET /users/me/roles` and `GET /users/me/permissions` follow. Deactivating a role is a quick way to take it, and its permissions, from every user who holds it. `User.roles` and the role-management reads (`Role.users`, `GET /roles/{id}/users`) still list assignments, active or not. The permission check's aggregate query joins `roles`; it is still one round-trip.
- **BREAKING: a starved connection-pool checkout fails after 10 s instead of 30 s.** See `POSTGRES_POOL_TIMEOUT` below.
- **A failed commit is now a 5xx.** The commit used to run after the response had been sent, so its failure reached the client as a success; it now runs before the response goes out.

### Added

- **`kwik.api.build_api_router(exclude=...)`** — kwik's built-in routes as one router, minus the `(METHOD, path)` pairs an application overrides or withdraws. An override registered first wins dispatch, but without the exclusion the application keeps a second handler, and OpenAPI documents kwik's handler instead of the override. It raises `ValueError` when a pair matches no route, or matches only some of a route's methods, so a kwik upgrade that moves a route fails at import rather than silently bringing the unguarded route back. `kwik.api.api_router` is now `build_api_router()`, with the same routes in the same order. The handbook documents the override pattern.
- **`PASSWORD_MIN_LENGTH`** setting, **`kwik.security.configure_password_policy`** / **`password_min_length`**, and **`kwik.core.DEFAULT_PASSWORD_MIN_LENGTH`** — the password policy above. `Kwik` configures it from settings at construction; processes that never build a `Kwik` app keep the default.
- **`POSTGRES_POOL_SIZE`** (10), **`POSTGRES_MAX_OVERFLOW`** (20) and **`POSTGRES_POOL_TIMEOUT`** (10.0 s) settings, previously hardcoded in `create_engine` (the timeout was SQLAlchemy's 30 s). A request finding the pool exhausted used to hold its thread for 30 s and then fail anyway, usually after the proxy had given up. **`kwik.database.warn_if_pool_exceeds_connections`** runs at startup and logs a warning when `BACKEND_WORKERS × (POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW)` exceeds `POSTGRES_MAX_CONNECTIONS`, since each worker has its own pool. The handbook's new Database page gives the reasoning and the sizing rule.
- **`BACKEND_GRACEFUL_TIMEOUT`** setting (30 s), passed to gunicorn as `graceful_timeout`, and **`kwik.applications.uvicorn.GRACEFUL_SHUTDOWN_MARGIN`** (5 s). Keep the container's stop grace period above it (see Fixed).

### Fixed

- **Writes are committed before the response is sent.** With FastAPI 0.140, the commit in the session dependency's `yield` teardown ran after the response had been sent, so a client acting on the response at once (a sign-in followed by `GET /me`, a create followed by a navigation) could read the database before the write was committed. `Kwik` now installs `_commit_session` app-wide with `scope="function"`: it shares the request's session and commits after the endpoint returns and the response is serialized, before the status line goes out. If the endpoint raises, nothing is committed. The request-scoped session still owns the lifecycle: it rolls back on error, commits writes made later (streaming bodies, background tasks) and closes after the response. Every route is covered, with no change to endpoint code. Consequences for applications: session `after_commit` hooks (such as emails queued "after the transaction commits") now fire before the response is sent, so tests that made a request and then committed or rolled back the test session themselves to trigger or suppress such a hook must be rewritten; and a route that declares `Depends(_get_session, scope="function")` itself now also gets the app-wide request-scoped session instance, which `_commit_session` commits (an unused session holds no connection, so this costs nothing at runtime, but an override of `_get_session` runs twice on such a route).
- **Open streams are cancelled before gunicorn kills the worker on restart.** gunicorn's `graceful_timeout` was left at its default and uvicorn's `timeout_graceful_shutdown` was unset, so uvicorn waited on open streaming responses until gunicorn SIGKILLed the worker, and the streams' cleanup (for example a lease release in a `finally`) never ran. `KwikUvicornWorker` now sets `timeout_graceful_shutdown` to gunicorn's `graceful_timeout` minus `GRACEFUL_SHUTDOWN_MARGIN`, never below 1 s, so open streams are cancelled and clean up in time. The container runtime's stop grace period must exceed `BACKEND_GRACEFUL_TIMEOUT` (Docker's default is 10 s: set `stop_grace_period`, for example `40s` with the 30 s default), otherwise the runtime kills the container before uvicorn's deadline and the cleanup still never runs.

### Testing

- The API test client joins an outer transaction in `create_savepoint` mode, so the per-request commits release a SAVEPOINT and each test's writes are still rolled back. Applications whose test session overrides `_get_session` with a plain session must do the same, or their tests start committing for real.

## [1.12.0] - 2026-07-28

### Changed

- **BREAKING: passwords longer than 72 UTF-8 bytes are now rejected instead of silently truncated.** `bcrypt` 5.0.0 raises `ValueError` past that bound rather than discarding the excess, as every earlier version did. Passwords being *set* are validated at the schema boundary (`UserRegistration.password`, `UserPasswordChange.new_password`, `AdminPasswordReset.new_password`) and re-checked in `get_password_hash`. **Existing hashes are unaffected** — the `$2b$` format and cost 12 default are unchanged, so no migration or forced password reset is required. Any account whose plaintext secret exceeded 72 bytes was already being verified against a truncated value and will now fail to log in; such accounts need a password reset.
- **`old_password` is deliberately left unconstrained.** An account created under bcrypt <5.0.0 may hold a longer secret; rejecting it at validation time would turn a failed login into a confusing 422.
- **BREAKING: six dependencies moved from exact pins to compatible ranges** — `aiofiles`, `bcrypt`, `fastapi[standard]`, `gunicorn`, `httptools`, `psycopg2-binary`. Exact pins meant a consumer could not absorb a security patch to any of them without waiting on a kwik release. kwik's own `uv.lock` still pins exact versions for reproducible CI.
- **Migrated off `uvicorn.workers`**, deprecated since uvicorn 0.30 and slated for removal, to the standalone `uvicorn-worker` package. `KwikUvicornWorker` behaves identically; only the import changed.

### Added

- **`kwik.core.BCRYPT_MAX_PASSWORD_BYTES`** — the 72-byte bound, shared by the schemas and the hashing code. It lives in `core` because `kwik.security` imports `kwik.schemas`, so the constant cannot sit in either without a cycle.
- **`kwik.schemas.NewPassword`** — the annotated password type, exported so downstream schemas that collect a password and forward it to kwik can apply the same bound at *their* request boundary. Without it the constraint fires only when kwik builds its own schema deeper in the call stack, where a Pydantic `ValidationError` surfaces as a 500 rather than a 422.
- **`kwik.exceptions.users.PasswordTooLongError`** — a 422 `KwikError` raised by `get_password_hash`, so callers bypassing schema validation get a typed error instead of a bare `ValueError`.

### Security

- **bcrypt 4.0.1 → >=5.0.0** — clears the pin 1.10.0 recorded as "remains pinned (not flagged)". `passlib` is absent from kwik, so the well-known `bcrypt.__about__` incompatibility never applied here.
- **psycopg2-binary 2.9.10 → >=2.9.12** — binary wheels move off end-of-life OpenSSL 1.1.1w to 3.5.6, and libpq 16.0 → 17.9.
- **httptools 0.6.4 → >=0.8.0** — fixes `parse_url` truncating URLs past 64KB (`uint16_t` offset wrap), which reaches `scope["path"]`. kwik forces the httptools parser, so this is on the request path.
- **fastapi 0.138.0 → >=0.140.7** and **gunicorn 23.0.0 → >=26.0.0** — no advisories outstanding at the previous pins; both carry upstream hardening. gunicorn 26 removes the eventlet worker (unused here) and adds a control socket.

## [1.11.0] - 2026-07-27

### Changed

- **`User.roles` and `Role.permissions` are now `lazy="selectin"`** — loading any set of users (or roles) batch-loads the related roles (permissions) in one additional query per result set instead of one query per row. This eliminates the recurring N+1 class on user-listing read paths in downstream apps with no consumer code changes.
- **`crud_users.has_permissions` runs a single aggregate query** over `users_roles`/`roles_permissions` instead of traversing lazy ORM collections, so permission checks cost one round-trip regardless of relationship loading state. Detached users fall back to their already-loaded collections. Signature unchanged.
- **`Role.user_count` is now a deferred column property** — casual `Role` loads (including the roles reached through `User.roles`) no longer pay the correlated `count(users_roles.id)` subquery. The roles CRUD read paths (`get`/`get_if_exist`/`get_multi`) undefer it explicitly, so `RoleProfile.user_count` serialization stays query-free.

### Fixed

- **Viewonly RBAC collections no longer go stale within a session** — every `crud_roles` association mutation (`assign_user`, `remove_user`, `assign_permission`, `remove_permission`, `remove_all_users`, `remove_all_permissions`) now expires the affected viewonly collections (`user.roles`, `role.users`, `role.permissions`, `Role.user_count`). Eager-loaded collections read after a mutation reload fresh data instead of serving the pre-mutation snapshot.

### Added

- **`AutoCRUD.select_options`** — class-level loader options applied on the read paths (`get`/`get_if_exist`/`get_multi`), e.g. for undeferring column properties the read schema serializes.
- **`kwik.testing.assert_max_queries(session, n)`** — context manager that captures every SQL statement executed in the block and fails with the statement list when the count exceeds the limit; yields the captured statements. One-line N+1 regression tests for kwik apps.

## [1.10.0] - 2026-06-25

### Changed

- **BREAKING: `generate_password_reset_token` now requires a `password_hash` keyword** — signature is now `generate_password_reset_token(*, email: str, settings: BaseKwikSettings, password_hash: str) -> str`. The token embeds a `pwd` fingerprint claim (`sha256(password_hash).hexdigest()[:16]`) alongside `sub`/`exp` (48h)/`nbf`, so any outstanding reset token is invalidated the moment the user's password changes.
- **BREAKING: `verify_password_reset_token` now requires a CRUD `context`** — signature is now `verify_password_reset_token(token, settings, context) -> str | None`. It looks up the user by the token's `sub`, recomputes the fingerprint from the current `hashed_password`, and returns the email only when the fingerprint matches **and** the user is active; otherwise `None`. JWT errors return `None` instead of raising.
- **BREAKING: `POST /login/reset-password` is now unauthenticated** — the endpoint dependency changed from `UserContext` to `NoUserContext` so a logged-out user holding a valid reset token can complete the flow (it previously returned `401`). Request body (`{token, password}`) and response (`{"msg": ...}`) are unchanged.

### Security

- **FastAPI 0.135.2 → 0.138.0**, pulling fixed transitives **Starlette 1.3.1** and **python-multipart 0.0.32**.
- Cleared the remaining Dependabot alerts via lockfile upgrade: **urllib3** 2.6.3 → 2.7.0, **PyJWT** 2.12.1 → 2.13.0, **pydantic-settings** 2.13.1 → 2.14.2, **idna** → 3.15, **pytest** 9.0.2 → 9.1.1.
- **CI:** bumped `actions/checkout` 6 → 7 (Dependabot #35). `bcrypt==4.0.1` remains pinned (not flagged).

## [1.9.0] - 2026-04-01

### Changed

- **FastAPI upgraded from 0.116.1 to 0.135.2** — Includes 2x JSON response performance (Pydantic/Rust serialization), SSE support, streaming JSON Lines, dependency scopes, and Starlette 1.0.0 compatibility.
- **Upstream breaking changes**:
  - FastAPI security classes now return `401` instead of `403` when credentials are missing (since FastAPI 0.122.0).
  - Strict `Content-Type` checking for JSON requests is now enabled by default (since FastAPI 0.132.0). Disable with `strict_content_type=False` if needed.

### Security

- Resolved 12 Dependabot security alerts (6 high, 5 medium, 1 low):
  - **PyJWT** 2.10.1 → 2.12.1 — accepts unknown `crit` header extensions (high)
  - **python-multipart** 0.0.20 → 0.0.22 — arbitrary file write via non-default config (high)
  - **urllib3** 1.26.20 → 2.6.3 — decompression-bomb bypass, unbounded decompression chain, highly compressed data handling (high)
  - **starlette** 0.47.2 → 1.0.0 — O(n²) DoS via Range header merging (high)
  - **requests** 2.32.4 → 2.33.1 — insecure temp file reuse (medium)
  - **virtualenv** 20.31.2 → 21.2.0 — TOCTOU in directory creation (medium)
  - **filelock** 3.18.0 → 3.25.2 — TOCTOU symlink vulnerabilities (medium)
  - **Pygments** 2.19.2 → 2.20.0 — ReDoS via GUID matching (low)

### Fixed

- Updated ruff pre-commit hook from v0.12.7 to v0.15.8 to match project dependency.
- Fixed new ruff lint findings (RUF059 unused unpacked variables, E501 line length) in test files.

## [1.7.0] - 2026-03-18

### Added

- **Admin Password Reset**: New `PUT /users/{user_id}/reset-password` endpoint for admin-initiated password resets without requiring the old password. Protected by new `password_reset` permission.
- **`password_reset` permission**: New built-in permission in `Permissions` enum for controlling access to admin password reset functionality.
- **`AdminPasswordReset` schema**: New Pydantic schema with a single `new_password` field for the admin reset endpoint.

## [1.4.0] - 2026-02-20

### Changed

- **BREAKING: Permission naming convention** — Renamed all built-in permission enum members from `{domain}s_management_{action}` to `{domain}_{action}` for consistency with downstream applications:
  - `users_management_create/read/update/delete` → `user_create/read/update/delete`
  - `roles_management_create/read/update/delete` → `role_create/read/update/delete`
  - `permissions_management_create/read/update/delete` → `permission_create/read/update/delete`
  - `password_management_update` removed — admin password endpoint now uses `user_update`
- Updated documentation examples to reflect new `{domain}_{action}` naming convention.

## [1.3.2] - 2026-01-26

### Fixed

- **Idempotent Test Fixtures**: Made `admin_user` and `regular_user` test fixtures idempotent for multi-conftest scenarios. Fixtures now check if users exist before creating them, preventing `UniqueViolation` errors when multiple conftest files define session-scoped user fixtures.

## [1.3.1] - 2025-09-10

### Fixed

- **Dependency Issue**: Fixed missing `testcontainers` and `pytest` dependencies that prevented users from importing `kwik.testing` fixtures. Moved `testcontainers>=4.0.0` and `pytest>=8.0.0` from dev dependencies to main dependencies to ensure proper availability for testing infrastructure.

## [1.3.0] - 2025-09-09

### Added

- **Enhanced Testing Infrastructure**: Complete overhaul of the testing system for improved developer experience
  - **Fluent Scenario Builder**: Clean test data creation with `Scenario().with_user(admin=True).with_posts(5).build()` API
  - **Identity-Aware TestClient**: Test authentication seamlessly with `client.get_as(user, "/protected")` 
  - **Performance Test Suite**: Baseline performance metrics and parallel test execution setup
  - **Enhanced Fixtures**: Centralized, reusable test fixtures and factories for consistent test patterns
  - **100% Test Coverage**: All existing tests migrated and enhanced while maintaining complete coverage

### Changed

- **Developer Experience**: Significantly improved test creation speed and debugging capabilities
- **Test Performance**: Parallel test execution with pytest-xdist for faster development cycles  
- **Documentation**: Comprehensive testing documentation with practical examples and best practices
- **Project Management**: Migrated development roadmap from static markdown to Linear project management with tracking, dependencies, and milestones

### Improved

- **Test Reliability**: Enhanced test isolation and session management for more stable test runs
- **Code Quality**: Improved test patterns and factory implementations for better maintainability
- **Framework Foundation**: Solid testing infrastructure ready for all future Kwik v1.x development

### Technical Details

- Added `src/kwik/testing/` package with scenario builder, identity-aware client, and fixture utilities
- Enhanced pytest configuration with parallel execution and coverage optimization
- Comprehensive test suite covering CRUD operations, API endpoints, dependencies, and framework components

## [1.2.1] - 2025-08-21

### Security

- **CRITICAL FIX**: Removed context router endpoints (`/context/settings`, `/context/session`) that exposed sensitive configuration data including JWT secret keys, database credentials, and other application secrets to unauthenticated users.

### Removed

- **Context Router**: Completely removed `src/kwik/api/endpoints/context.py` and all references to prevent accidental exposure of sensitive data.
- **Development Endpoints**: Removed debug/development endpoints that were inadvertently included in production builds.

### Migration Notes

- **Breaking Change**: If your application relied on `/api/v1/context/settings` or `/api/v1/context/session` endpoints, they are no longer available.
- **Immediate Action**: Update to this version immediately if using Kwik 1.2.0 in any production environment.
- **Security Audit**: Review your logs for any unauthorized access to `/api/v1/context/*` endpoints.

## [1.2.0] - 2025-08-20

### Added

- **Configurable Upload Directory**: Added `UPLOADS_DIR` setting to `BaseKwikSettings` with default `"./uploads"` for flexible file storage configuration.
- **Enhanced File Upload Security**: Implemented robust path traversal protection using `pathlib.Path.resolve()` and `relative_to()` methods.
- **Storage Abstraction**: File upload function now returns relative paths for better storage abstraction and portability.

### Changed

- **File Upload Location**: Default upload directory changed from absolute `/uploads` to relative `./uploads` for better cross-environment compatibility.
- **Improved Performance**: Increased file upload chunk size from 1KB to 64KB (64x improvement) for better handling of large files.
- **Enhanced Security**: Replaced brittle string-based path validation with robust pathlib-based directory traversal prevention.
- **Better Error Handling**: Path traversal attempts now raise clear `ValueError` exceptions with descriptive messages.

### Migration Guide

**For users who need the previous absolute path behavior:**
- Set the environment variable `KWIK_UPLOADS_DIR="/uploads"` to maintain the old behavior.
- Alternatively, configure `UPLOADS_DIR="/uploads"` in your settings class.

**API Compatibility:**
- The `store_file` function signature remains unchanged for backward compatibility.
- Return value now includes relative paths instead of absolute paths for better storage abstraction.
- Optional `settings` parameter added but defaults to backward-compatible behavior when not provided.

## [1.1.1] - 2025-08-19

### Changed

- Documentation updated to clarify current synchronous SQLAlchemy 2.x implementation (async support planned for future).

### Removed

- Unused `asyncpg` dependency to reduce install footprint and eliminate confusion about async vs sync implementation.

## [1.1.0] - 2025-01-19

### Added

- Unified `ListQuery` dependency combining pagination, sorting, and filtering for list endpoints.
- Sorting and filtering now supported on users/roles/permissions endpoints via query params.

### Changed

- Default stable ordering applied to listings (primary key ascending) when no `sorting` is provided.
- Invalid sort/filter fields now return HTTP 400 with a clear error message.

## [1.0.0] - 2025-01-18

### Added

- **Comprehensive API Test Suite:** Complete test coverage for all API endpoints including users, roles, permissions, login, and authentication flows.
- **Enhanced Test Fixtures:** Test fixtures with session management, admin user creation, and user impersonation capabilities.
- **Security Testing:** Comprehensive tests for JWT token handling, password verification, and security utilities.
- **CRUD Testing:** Full coverage of create, read, update, delete, and relationship management operations.
- **Application Seeding:** Seeding capability for development and testing environments with initial data setup.
- **Extensible Settings System:** New settings system supporting multiple configuration sources (environment variables, JSON/YAML files, programmatic configuration).
- **Schema Validation Improvements:** AtLeastOneFieldMixin for role and user update schemas to enforce validation requirements.
- **Annotated Types:** Enhanced schemas using annotated types for better type safety and validation.
- **Error Handling:** Proper HTTP status codes (409 CONFLICT for duplicate entities).
- **Pre-commit Integration:** Pre-commit job in CI workflow for automated code quality enforcement.
- **Dependabot Configuration:** Automated dependency update management.
- **Comprehensive Docstrings:** Hundreds of docstrings added across modules, classes, functions, and methods.
- **MkDocs Configuration:** Enhanced documentation website with improved configuration and organization.
- **100% Test Coverage:** Complete test coverage achieved for the `utils` module.

### Changed

- **Pydantic V2 Migration:** Full migration to Pydantic V2 with updated validators and eliminated deprecation warnings.
- **Python 3.12 Upgrade:** Framework migrated to Python 3.12 with modern generic type syntax (PEP 695).
- **SQLAlchemy 2.0 Migration:** Comprehensive migration to SQLAlchemy 2.0 with modernized database layer, updated models, CRUD operations, and session management.
- **CRUD Layer Consolidation:** Applied entity ownership principle, merged `CRUDBase` into `AutoCRUD`, simplified class hierarchy.
- **API Endpoint Consolidation:** Consolidated user-related API endpoints for better RESTful design.
- **Pagination System:** Modernized pagination system for improved performance and usability.
- **Application Initialization:** Enhanced Kwik application initialization and lifespan management.
- **Logging System:** Integrated Loguru for enhanced logging functionality with color-coded formatting.
- **Documentation Updates:** Updated README and documentation to reflect v1.0 release and production readiness.
- **Test Directory Structure:** Moved tests directory to project root following standard Python project structure.
- **Schema Structure:** Simplified schema structure by removing redundant base classes and fields.

### Fixed

- **Test Failures:** Resolved multiple pytest test failures and improved test reliability.
- **Linting Issues:** Fixed numerous linting errors including type annotations, code formatting, and style compliance.
- **Database Connection Handling:** Improved database connection management and session handling.
- **Circular Import Issues:** Resolved critical circular import problems blocking framework startup.
- **IntegrityError Fixes:** Fixed creator_user_id NOT NULL constraint issues in tests.
- **Import Path Corrections:** Updated import paths for models, mixins, and security utilities.
- **Code Quality:** Major code quality improvements with 25% reduction in linting errors.

### Removed

- **Unused Dependencies:** Removed unused packages like `requests` and `bump-pydantic`.
- **Dead Code Cleanup:** Removed significant amount of unused code including old logging system, soft delete patterns, and various utility modules.
- **Obsolete Components:** Removed unused `AutoRouter` class, obsolete middleware, and deprecated infrastructure.
- **Legacy Systems:** Removed dead KwikSession/KwikQuery infrastructure and old session management utilities.
- **Outdated Documentation:** Removed outdated documentation files and tutorial content.
- **Redundant Code:** Removed unused role association methods, obsolete test utilities, and redundant schema components.
- **Settings Cleanup:** Removed obsolete settings like ENABLE_SOFT_DELETE, USERS_OPEN_REGISTRATION, and WEBSERVICE configurations.

### Security

- **Test Database Migration:** Replaced Docker-based test database setup with `testcontainers`, eliminating security vulnerabilities from `subprocess` calls.
- **Password Hashing Migration:** Migrated from unmaintained `passlib` to direct `bcrypt` implementation for enhanced security.
- **JWT Library Migration:** Replaced unmaintained `python-jose` with `PyJWT` for secure JSON Web Token handling.
