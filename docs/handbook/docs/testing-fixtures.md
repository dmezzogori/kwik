---
title: Testing Fixtures
---

# Testing Fixtures

Kwik provides reusable pytest fixtures for spinning up a real PostgreSQL database, creating sessions and contexts, and seeding common users/roles/permissions. This page documents each fixture in detail and shows how to override them when needed. How to use them in tests, and the rules that a test keeps, are on the page [Testing](testing.md).

To enable fixtures in your test suite, install `kwik[testing]` and add this to the `conftest.py` at the root of your tests:

```python
pytest_plugins = ["kwik.testing.fixtures"]
```

and these settings, without which the plugin refuses to run, to the pytest configuration:

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "session"
```

`kwik.testing.fixtures` is the single plugin entry: it registers the core fixtures, the factories, the HTTP clients and the bcrypt memo, and the `real_bcrypt` marker. Load this name, not one of its submodules. Nothing starts until a test requests it: the PostgreSQL container, the schema and the seeded users are created by the first test that asks for `session`, `client`, a factory or a context, so a run of tests that do not use the database never starts Docker. Only with [`kwik_shared_postgres`](#shared-server) the container starts before the first test.

Fixtures are designed to be safe defaults you can override locally. Use your own `conftest.py` to replace or tweak any fixture documented here. Override `postgres`, `settings`, `engine`, `kwik_schema` and [`kwik_user_columns`](#user-columns) in the root `conftest.py` only: a pytest worker has one database, with one `admin_user` and one `regular_user`, and with several versions it would depend on the order of the tests which one they get.

## Core fixtures (core_fixtures)

### postgres (session)

Starts a disposable PostgreSQL 15 container with Testcontainers. It exposes host/port and credentials for other fixtures. Lifecycle: container lives for the whole pytest session and is cleaned up automatically.

- Image: `postgres:15-alpine`, or that of the pytest setting `kwik_postgres_image`
- Credentials: user `postgres`, password `root`, db `kwik_test`
- Purpose: provide a clean, isolated DB for each test session

The server does not wait for the disk (`fsync=off`), since nothing in it outlives the run.

```toml
[tool.pytest.ini_options]
kwik_postgres_image = "postgres:18-alpine"
```

Take the major version that you have in production. An image with extensions works if it starts as the official one does: with the same variables for the user, the password and the database, and with `postgres` and its options as the command.

Override: if you don’t want a container, override `settings` in your project to point to a running DB, without requesting `postgres`.

### settings (session)

Creates `kwik.settings.BaseKwikSettings` configured to use the `postgres` container’s connection info. This is the single source of truth for DB connectivity across the fixtures. It sets `POSTGRES_HIDE_PARAMETERS=False`, so a failing statement [shows its values](database.md#error-values).

Provided values:

- `POSTGRES_SERVER`
- `POSTGRES_PORT`
- `POSTGRES_DB = "kwik_test"`, or the `dbname` of the fixture `postgres`
- `POSTGRES_USER = "postgres"`
- `POSTGRES_PASSWORD = "root"`
- `FIRST_SUPERUSER`, set to its default so that the environment cannot change it

Override: Provide your own `settings` fixture returning `BaseKwikSettings` (or your subclass) to point to an external DB or adjust credentials. With pytest-xdist it has to name another database for each worker.

The object that [`use_settings`](writing-endpoints.md#use-settings) returns has these settings in the requests of `kwik_app`, since that is made with them. Code that a test calls by itself reads those of the process, and so does an `AsyncRunner()` without an argument: put `with using(settings=settings):` around it. For the same reason `monkeypatch.setattr` on that object, in a test and so outside of a request, changes the settings of the process, and no request of an application that was made with settings of its own sees it. Patch `kwik_app.settings` for these.

### engine (session)

Creates a pooled SQLAlchemy `AsyncEngine` from `settings` with `kwik.database.create_async_engine`, and disposes of it at the end of the session.

- Scope: session-wide, not autouse
- DDL: none; see `kwik_schema`

### kwik_schema (session)

Creates the tables on `engine` with `Base.metadata.create_all(...)` the first time a test requests the database, and drops them at the end of the session. Every fixture that uses the database requests it.

It drops only what it has created: the tables, and the enum types, domains and sequences of the models. If the database has one of them already, the run stops at the first test that needs the database, with a message that names the database, its host and what is there.

Import the modules of your models before that, for example with the application in `conftest.py`, or their tables are missing. The types and sequences of a model that is imported only while a test runs are dropped at the end too, also when the database had them before.

Override: If your project requires Alembic migrations instead of `create_all`, override this fixture and run them there, see [below](#run-migrations-instead-of-create_all). An override may do nothing when the tables exist.

### kwik_user_columns (session) {#user-columns}

The values for the columns that your application has [added to its users](own-models.md), by the names of their attributes. It is empty by default. A column without a default needs a value, or the first test with the database stops with an error of the database that names the column:

```python
# conftest.py
import pytest


@pytest.fixture(scope="session")
def kwik_user_columns() -> dict[str, object]:
    return {"company": "Example"}
```

- `admin_user`, `regular_user`, `user_factory` and the users of a `Scenario` get them. `user_factory(company="Mill")` and `with_user(columns={"company": "Mill"})` give a value of their own, which counts over that of the fixture, name by name.
- A column of yours that is called `admin` cannot be given to `user_factory` as an argument, since its own argument of that name wins: give it by `kwik_user_columns` or `with_user(columns=...)`.
- The values are written as they are. A name that is none of your columns is a `TypeError`.
- Override the fixture in the `conftest.py` at the root. An override for some of the tests reaches their `Scenario` and `user_factory`, but `admin_user` and `regular_user` are made once in a worker, each with the value of the test that needs it first.
- Roles and permissions have no such fixture: give a column of theirs a default in the database (`server_default`), or let it be NULL. The seeds of Kwik fail otherwise, with an error of the database that names the column. `role_factory` and `permission_factory` take values as keyword arguments.
- A `Scenario` is no fixture: it has the values when pytest has set `kwik_user_columns` up for the test before the test begins. Kwik's `session`, `concurrent_client`, `admin_user`, `regular_user` and factories ask for it, directly or through one another. An override of `session` names it among its arguments, and a test with a session of its own, of `rolled_back_session(engine)`, asks for it with `@pytest.mark.usefixtures("kwik_user_columns")`.
- A `Scenario` does not have the values where it is built before Kwik hands them on: in a fixture of a wider scope than a function, and in an autouse fixture of a plugin that pytest loads before Kwik's, such as an installed one. Nor does it have them in a test that requests these fixtures only with `request.getfixturevalue`. Give them there with `with_user(columns=...)`.

A column with a foreign key needs a row first. The fixture can make it: it may request `engine` and `kwik_schema`, and has to commit, so that the users can refer to the row. There is no user yet then, so the table that a user refers to does without a required creator: a table whose `creator_user_id` may not be NULL, as with `RecordInfoMixin`, cannot have a row before there is a user.

```python
# conftest.py
import pytest
from kwik.database import async_session_scope, create_async_session
from myapp.models import Department
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.fixture(scope="session")
async def kwik_user_columns(engine: AsyncEngine, kwik_schema: None) -> dict[str, object]:
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        ovens = insert(Department).values(name="ovens").returning(Department.id)
        works_in_id = await session.scalar(ovens)
    return {"company": "Example", "works_in_id": works_in_id}
```

A column with unique values cannot come from one fixture for several users. Let `kwik_user_columns` have the value of one user, which `admin_user` takes, override `regular_user` with another value, and give each further user its own, with `user_factory` or `with_user(columns=...)`. An admin of a `Scenario` is then `with_user(name=..., admin=True, columns=...)`, since `with_admin_user` takes no columns. The override gives all columns that need a value:

```python
# conftest.py
import pytest
from kwik.database import async_session_scope, create_async_session
from myapp.models import User
from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.fixture(scope="session")
async def regular_user(engine: AsyncEngine, kwik_schema: None, kwik_user_columns: dict[str, object]) -> User:
    # Not at the top of the conftest.py with pytest_plugins: pytest warns there that it cannot rewrite the package.
    from kwik.testing.fixtures import seed_regular_user

    columns = {**kwik_user_columns, "staff_number": "2"}
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        return await seed_regular_user(session=session, email="regular@example.com", columns=columns)
```

### admin_user (session)

Creates a shared admin user and ensures an `admin` role exists with all permissions assigned. The user’s email and password come from `BaseKwikSettings.FIRST_SUPERUSER` and `FIRST_SUPERUSER_PASSWORD`.

What it does, through `await seed_admin_user(session=..., settings=...)`, the function of [`kwik.seed`](authentication.md#first-administrator), exported from `kwik.testing.fixtures` too:

- Creates an admin user (active)
- Inserts one permission for every `kwik.core.enum.Permissions` entry
- Creates an `admin` role and links the permissions to it, in one bulk statement
- Assigns the admin user to the `admin` role

`seed_admin_user` is idempotent: when the admin user already exists it returns it. A new one has the values of [`kwik_user_columns`](#user-columns).

The permissions of your application are not among them. Give them to a user of the test with a `Scenario`.

Usage: use it directly in tests to impersonate via the IdentityAwareTestClient or for CRUD scenarios that need elevated privileges. The object is detached from any session, with its roles and their permissions loaded. All tests of a worker share it, so what a test changes on it is put back afterwards.

### regular_user (session)

Creates a shared, active non-admin user with:

- Email: `regular@example.com`
- Password: `regularpassword123`

This user is useful for testing authorization boundaries and non-privileged flows. It is detached and shared like `admin_user`, and has the values of [`kwik_user_columns`](#user-columns) too.

### session (function)

Provides a `KwikAsyncSession` per test whose work is always rolled back. It is `rolled_back_session(engine)`, exported from `kwik.testing.fixtures`: the session joins an outer transaction in `create_savepoint` mode, so `commit()` only releases a SAVEPOINT and `rollback()` only rolls back to one. Whatever a test commits or rolls back, the outer transaction is rolled back at the end and nothing persists. The session is created with `expire_on_commit=False`.

- Scope: function (per test)
- Isolation: everything rolled back at the end of each test, commits included
- `rollback()` undoes only the work since the last `commit()`, so earlier committed work stays visible to the rest of the test, and `after_commit` callbacks run once per commit
- The application's sessions join the same connection, so [six rules](testing.md#session-rules) apply to a test that sends requests
- A statement that waits more than five seconds for a lock fails
- The test fails if it leaves asyncio tasks running
- It depends on `admin_user` and `regular_user`, so every database test sees the same seeded baseline whichever fixtures it asks for and in whatever order tests run on a worker. An override of `admin_user` or `regular_user` must not itself depend on `session`, or pytest reports a mismatch of scopes. In an application [without kwik's tables](migration-3.0.md#models) nothing is seeded, unless it overrides the two: each is then an object that raises `ModelNotDeclaredError` when a test reads or sets an attribute of it

A test that touches the database without requesting `session`, a client or a factory must request `session` itself, or the seeded users and the schema may not exist.

Use `async with rolled_back_session(engine) as session:` directly when you need the same behavior outside a fixture. An override of `session` makes it that way too, and names `kwik_user_columns` among its arguments, so that a `Scenario` has [its values](#user-columns).

### admin_context (function)

Provides a `kwik.crud.Context` bound to the function-scoped `session` and the session-scoped `admin_user`. Use this for CRUD operations requiring permissions or role assignments.

### no_user_context (function)

Provides a `kwik.crud.Context` bound to the function-scoped `session` with `user=None`. Use this for CRUD operations that must run without an authenticated user (e.g., public creation paths).

### sibling_session (function)

A second session on the test's connection, for code that needs two. It is entered once, with `async with`:

```python
async def test_two_sessions(session, admin_user, sibling_session):
    session.add(Project(name="alpha", creator_user_id=admin_user.id))
    await session.flush()

    async with sibling_session as other:
        assert await other.scalar(select(Project.name)) == "alpha"
        await other.commit()
```

Commit or roll back the second session before you use `session` or `client` again: while it is in a transaction, either fails the test. What it has not committed when the block ends is discarded.

### sync_engine (session) and sync_session (function) {#sync-session}

A synchronous engine on the test database, and a rolled-back synchronous session on it, for code that [stays synchronous](database.md#sync-factories). `sync_session` has a connection of its own: it does not see what `session` flushed, nor the other way round.

## HTTP client fixtures {#http-client-fixtures-worker_client}

These fixtures run requests against a Kwik application on the connection of the test's own session, so the test and the API see each other's writes, and everything is rolled back with `session`.

### kwik_app (session)

The application `client` sends requests to: `Kwik(settings=settings, api_router=api_router, auth_session_store=auth_store)`, kwik's API with auth sessions enabled. Override it to test your own application. An application with an auth session store of its own, or a factory, passes that and does not need `auth_store`.

Make it with the fixture `settings`. The object of production has the settings of the environment, and its lifespan, with `seed_db` in it, would run on that database and commit there.

Directories may override `kwik_app` differently: `client` sends each test's requests to the `kwik_app` that test resolves, and `client.app is kwik_app.app`.

The application's lifespan runs once per application and pytest worker, not once per test. It starts with the first test that uses a client with that application, after the schema and the seeded users exist, and stops at the end of the test session. It must leave no thread and no asyncio task running then.

### auth_store (session)

An `InMemoryAuthSessionStore`. Only `kwik_app` requests it.

The store is session-scoped and lives in memory, so the auth sessions a test opens (by logging in, for example) are still there in later tests on the worker, while the database rolls back. A test that depends on an empty store must not rely on earlier tests leaving it empty.

### client (function)

A `KwikClient` for `kwik_app`, an `httpx2.AsyncClient` that calls the application in the same process and on the same event loop. Its methods are coroutines: `response = await client.get("/api/v1/...")`. It follows redirects, and the base URL is `http://testserver`.

Around every request it keeps the test's session and the application in step:

- Before it, the test fails when `session` has changes that are not flushed.
- After it, the objects that `session` holds are [read again](testing.md#refresh).
- A second request while one is running fails the test.

The [limits on logins](authentication.md#login-limit) and on [links for a new password](authentication.md#reset-limits) begin anew with each test, as far as they count in memory. A limiter of your own is yours to clear.

When the test ends, `app.state`, the dependency overrides and the middleware stack are put back to what they were. A route that the test adds stays. The test fails when it:

- leaves dependency overrides behind, or removes any;
- starts a thread or an asyncio task that is still running when the test ends.

Further members:

- `client.sibling(client_address=..., raise_server_exceptions=...)` returns a second client of the same application and test, for example with another peer address.
- `client.after_request(callback)` calls a coroutine function with the test's session after every request, for an application that writes something only after the request.

For a WebSocket use `starlette.testclient.TestClient(client.app)`, in a `with` block of `websocket_connect`; the application has the same sessions there.

A test that needs a second application makes a fixture that starts it and binds its sessions to the test:

```python
import pytest

from kwik.testing import KwikClient
from kwik.testing.fixtures import bind_app_sessions
from kwik.testing.lifespan import LifespanTask


@pytest.fixture
async def partner_client(session):
    app = partner_app.app  # `partner_app` is your second `Kwik` application
    lifespan = LifespanTask(app)
    await lifespan.start()
    try:
        async with bind_app_sessions(app, session), KwikClient(app) as client:
            yield client
    finally:
        await lifespan.stop()
```

`session` is the fixture of that name. This client does not read again what `session` holds, so the test calls `await session.refresh(project)` after a request, before it reads `project`. Nor does it check what the test leaves behind.

### identity_aware_client (function) {#identity_aware_client}

An [`IdentityAwareTestClient`](testing.md#identityawaretestclient-authenticated-requests) for the `client` of the test, which sends requests as a user: `await identity_aware_client.get_as(admin_user, "/api/v1/users/")`.

### concurrent_client (function) {#concurrent_client}

A `KwikClient` whose requests may run at the same time and whose commits are real. The application's sessions connect to a clone of the worker's database, with the seeded users, which is dropped after the test. See [Concurrency](testing.md#concurrency) for an example.

- It is refused together with `session` or `sync_session`, also when another fixture requests one of them: `client`, `task_runner`, the contexts, a factory.
- The database user needs the right to create databases.
- PostgreSQL clones a database only while nobody is connected to it. The fixture closes the idle connections of the engines that kwik made. When another connection stays open, for example of an engine that a fixture made without kwik, the test fails and lists it.
- An `AsyncRunner` connects to the database of its own settings, not to the clone.
- With a psycopg older than 3.3.10 the end of such a test can wait 60 seconds for a connection that was left half open. No test fails by it.

### task_runner (function) {#task_runner}

Puts the transactions of every [`AsyncRunner`](database.md#tasks-and-scripts) on the test's connection. An async test awaits the coroutine function of the task; a synchronous test calls `run`. The task has sessions of its own, so refresh an object that the test holds to read what the task changed.

In production each `transaction()` block has a connection of its own, here they share one:

- A block that begins while another one is open is inside it, and sees its uncommitted rows. When a block is rolled back with what another block had written and committed, the test fails, because production would keep that.
- A thread that the test starts with `threading.Thread` does not see the fixture; `transaction()` raises `RuntimeError` there, since it would commit for real.

### kwik_allowed_thread_prefixes (session)

The name prefixes of threads the check allows to keep running. The default is `("AnyIO worker thread", "asyncio_")`, the threads the async runtime starts on demand and keeps alive between requests. Threads that the lifespan started are allowed until it ends. Override the fixture to add the threads your application starts on purpose:

```python
import pytest
from kwik.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES


@pytest.fixture(scope="session")
def kwik_allowed_thread_prefixes() -> tuple[str, ...]:
    return (*DEFAULT_ALLOWED_THREAD_PREFIXES, "my-app-worker")
```

### Where the client differs from production

One connection for the test and the application makes the client fast, and it also removes some of production's behavior. Use `concurrent_client` for a test that depends on any of these:

- A commit of the application only releases a SAVEPOINT. What is checked at the real commit, such as a deferred constraint, is not checked.
- All work of a test is in one transaction, so `now()` has the same value in all of it: rows that are created in one test have the same `creation_time`.
- The sessions of the application share the connection, so a second session that it opens during a request is not independent of the request's.
- `seed_db`, if your application defines one, runs once per worker with the lifespan, not once per test, and the rows it writes are committed outside the test transaction, so they are not rolled back and every later test on the worker sees them.

## bcrypt memo

Hashing a password at cost 12 takes about 240 ms, and a suite hashes the same few passwords thousands of times. The plugin installs an autouse, session-scoped memo, `_kwik_bcrypt_memo`, that replaces `bcrypt.gensalt`, `bcrypt.hashpw` and `bcrypt.checkpw`. It hands out one salt per `(rounds, prefix)` and answers a repeated hash or check from memory. Every value is a real bcrypt result at the requested cost, so assertions about the cost still pass.

Consequently, users created with the same password get equal hashes, and so equal `pwd` token fingerprints (see `kwik.security.password_fingerprint`). A test whose assertion needs two hashes or fingerprints to differ has two options:

- give its users distinct passwords;
- mark it `@pytest.mark.real_bcrypt`, which bypasses the memo for that test.

The `real_bcrypt` marker is registered by the plugin.

## Factory fixtures (factories)

Factory fixtures offer concise helpers. They hide boilerplate and pick the right context automatically. Each is an async function, and flushes what it creates.

### user_factory (function)

Creates a `User` with configurable attributes. Arguments:

- `name: str = "testuser"`
- `surname: str = "testsurname"`
- `email: str | None = None` (defaults to `"{name.lower()}@test.com"`)
- `password: str = "testpassword123"`
- `is_active: bool = True`
- `admin: bool = False`
- `roles: list[str] | None = None`
- any other keyword argument is the value of a column of yours, over that of [`kwik_user_columns`](#user-columns)

Behavior:

- With `admin=True` it assigns the role `admin`, with all of Kwik's permissions, to the user: the one that `admin_user` has, or a new one when there is none
- It assigns only roles that it creates itself, so any other name in `roles` raises `ValueError`; create the user with a `Scenario`, or call `crud_roles.assign_user`
- The user comes with its roles and their permissions loaded

Example:

```python
async def test_user_creation(user_factory):
    admin = await user_factory(name="admin", admin=True)
    john = await user_factory(name="john")
    assert [role.name for role in admin.roles] == ["admin"]
    assert john.email.startswith("john@")
```

### role_factory (function)

Creates a `Role` and assigns optional permissions. A permission that exists is used, others are created. The name of the role must be a new one: names are unique, and `admin` exists with `admin_user`.

- `name: str | None = None` (defaults to `"test_role"`, and for the next roles without a name to `"test_role_2"` and so on)
- `is_active: bool = True`
- `permissions: list[str] | None = None`
- any other keyword argument is the value of a column of yours on the role; the permissions that are made on the way get none

Example:

```python
async def test_role_factory(role_factory):
    role = await role_factory(name="editor", permissions=["posts:read", "posts:write"])
    assert role.name == "editor"
    assert [permission.name for permission in role.permissions] == ["posts:read", "posts:write"]
```

### permission_factory (function)

Creates a `Permission` by name, which must be a new one.

- `name: str | None = None` (defaults to `"test_permission"`, and for the next ones to `"test_permission_2"` and so on)
- any other keyword argument is the value of a column of yours on the permission

Example:

```python
async def test_permission_factory(permission_factory):
    perm = await permission_factory(name="posts:read")
    assert perm.name == "posts:read"
```

## Overriding fixtures

You can override any fixture in your own `conftest.py`. An override can request the fixture that it replaces by the same name, and add to it. Common patterns:

### Use an existing database (no container)

```python
import pytest
from kwik.settings import BaseKwikSettings


@pytest.fixture(scope="session")
def settings() -> BaseKwikSettings:
    return BaseKwikSettings(
        POSTGRES_SERVER="127.0.0.1",
        POSTGRES_PORT="5432",
        POSTGRES_DB="kwik_test",
        POSTGRES_USER="postgres",
        POSTGRES_PASSWORD="root",
    )
```

These arguments name the database, also when the environment has a `KWIK_SQLALCHEMY_DATABASE_URI` for the application. Give all five: one that is missing comes from the environment. The defaults of a settings class lose to that URI, and `model_copy(update={"POSTGRES_DB": ...})` does not build the URI again: with either, the tests can run on the database of the application.

Use an empty database that is only for tests. The run creates the tables and drops them at its end. If one of them, or of their types and sequences, is there at the beginning, the run stops and leaves the database as it is:

- After a run that was killed, drop the tables, or the database.
- With several workers of pytest-xdist, name another database for each, for example with the fixture `worker_id` of pytest-xdist.
- If your own code creates the tables, let an [override of `kwik_schema`](#run-migrations-instead-of-create_all) do it, in the `conftest.py` at the top: the tests of a directory without the override would find the tables and stop the run. Nothing drops them then.

### Run migrations instead of create_all

```python
import pytest
from kwik.concurrency import run_blocking
from kwik.settings import BaseKwikSettings


@pytest.fixture(scope="session")
async def kwik_schema(settings: BaseKwikSettings) -> None:
    await run_blocking(run_migrations, settings.SQLALCHEMY_DATABASE_URI)  # your function that calls Alembic
```

If that function calls Alembic’s `config.set_main_option`, it has to [double each `%`](database.md#sync-factories) of the URI.

### Seed custom data or modify users

```python
import pytest
from kwik.database import async_session_scope, create_async_session
from kwik.models.plain import User  # or your own
from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.fixture(scope="session")
async def admin_user(admin_user: User, engine: AsyncEngine) -> User:
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        session.add(Project(name="shared", creator_user_id=admin_user.id))
    return admin_user
```

These rows are committed, so every test of the worker sees them.

## One server for all workers {#shared-server}

With `pytest -n auto` each worker of pytest-xdist has fixtures of its own, and so a PostgreSQL container of its own. One setting makes that a single container:

```toml
[tool.pytest.ini_options]
kwik_shared_postgres = true
```

The container starts before the workers, and each of them gets an empty database on it, `kwik_test_gw0`, `kwik_test_gw1` and so on, in which `kwik_schema` creates the tables. The start of a run is faster the more workers and tables there are: with 10 workers and 150 tables it took 5 seconds in place of 11.

What belongs to the server and not to a database is shared then, and a test must not change it in a way that another worker notices:

- Roles, databases and tablespaces: give those that a test creates a name of their own, for example with `uuid4().hex`. Two tests that create the same role at the same time are in each other's way.
- Settings of the server or of a role, as with `ALTER SYSTEM` or `ALTER ROLE ... SET`. With `ALTER ROLE ... IN DATABASE ...` they hold for one database.
- `pg_stat_activity` and `pg_locks` show the connections of all workers: compare `datname` with `current_database()`.

Further points:

- The container starts with every run that has workers, so such a run needs Docker, also when no test uses the database or `settings` name another one. When it cannot start, the run ends with an error that says why.
- The server takes 100 connections for each worker.
- In a run without workers, as with `-n 0`, the setting has no effect: the fixture `postgres` starts a container when the first test needs it.
- In a worker `postgres` is no container but a `kwik.testing.shared_server.SharedPostgres`. It has `get_container_host_ip()`, `get_exposed_port(5432)`, `dbname`, `username` and `password`, as the container has. If you override `settings` and use `postgres`, take the name of the database from `postgres.dbname`:

```python
@pytest.fixture(scope="session")
def settings(postgres):
    return AppSettings(
        POSTGRES_SERVER=postgres.get_container_host_ip(),
        POSTGRES_PORT=str(postgres.get_exposed_port(5432)),
        POSTGRES_DB=postgres.dbname,
        POSTGRES_USER=postgres.username,
        POSTGRES_PASSWORD=postgres.password,
    )
```

## Concurrency and performance

Running tests in parallel (e.g., `pytest -n auto`) creates session-scoped fixtures per worker process. Without `kwik_shared_postgres` that means a PostgreSQL container for each worker.

The `session` fixture isolates test data with a rolled-back outer transaction, so tests can call `commit()` freely and still leave nothing behind. A test that needs data to be really committed and visible to another connection uses `concurrent_client`, or its own session with a clean-up in teardown.

`assert_max_queries` (`kwik.testing`) does not count `SAVEPOINT`, `RELEASE SAVEPOINT` or `ROLLBACK TO SAVEPOINT` statements: the rolled-back session emits them lazily, including after each commit, and they are not queries of the code under test. Nor does it count those with which the client reads the test's objects again.

## Interaction with IdentityAwareTestClient

The IdentityAwareTestClient mints a token for the user you pass, so these fixtures need no particular password for authenticated requests. A test that posts the login form itself uses these:

- `admin_user` has the password `settings.FIRST_SUPERUSER_PASSWORD`
- `regular_user` uses the password `regularpassword123`
- users of `user_factory` and `Scenario.with_user` default to `testpassword123`

## Troubleshooting

- “Failed to connect to DB”: ensure Docker is running or override `settings` to use an existing DB.
- “Permission not found” during `Scenario.build`: make sure you passed `admin_user` and that roles/permissions exist or are created by the scenario.
- “the test's session has changes that are not flushed”: add `await session.flush()` before the request.
- `MissingGreenlet`, or “is not available due to lazy='raise'”, when a test reads a relationship: it is not loaded, or a request has unloaded it; `await session.refresh(project, ["creator"])` loads it.
- “the database ... already has tables ...”, or types or sequences: the run would drop them at its end, so it stops; see [Use an existing database](#use-an-existing-database-no-container).
- “cannot drop the tables, which connections still use”: a test or fixture left a session of its own open.
- Many containers with pytest-xdist: set [`kwik_shared_postgres`](#shared-server).
- “kwik_shared_postgres starts a PostgreSQL server ... which has failed”: Docker does not run, or the image of `kwik_postgres_image` is not there or does not start as the official one does.
