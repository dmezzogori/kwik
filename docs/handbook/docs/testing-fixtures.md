---
title: Testing Fixtures
---

# Testing Fixtures

Kwik provides reusable pytest fixtures for spinning up a real PostgreSQL database, creating sessions and contexts, and seeding common users/roles/permissions. This page documents each fixture in detail and shows how to override them when needed.

To enable fixtures in your test suite, add this to `conftest.py`:

```python
pytest_plugins = ["kwik.testing.fixtures"]
```

`kwik.testing.fixtures` is the single plugin entry: it registers the core fixtures, the factories, the HTTP client and the bcrypt memo, and the `real_bcrypt` marker. Nothing starts until a test requests it: the PostgreSQL container, the schema and the seeded users are created by the first test that asks for `session`, `client`, a factory or a context, so a run of tests that do not use the database never starts Docker.

The `kwik.testing.fixtures.core_fixtures` and `kwik.testing.fixtures.factories` modules are no longer a supported entry point. Used alone they silently omit the bcrypt memo, the client and the `real_bcrypt` marker, so a project that lists them must replace them with `kwik.testing.fixtures`, not add it next to them.

Fixtures are designed to be safe defaults you can override locally. Use your own `conftest.py` to replace or tweak any fixture documented here.

## Core fixtures (core_fixtures)

### postgres (session)

Starts a disposable PostgreSQL 15 container with Testcontainers. It exposes host/port and credentials for other fixtures. Lifecycle: container lives for the whole pytest session and is cleaned up automatically.

- Image: `postgres:15-alpine`
- Credentials: user `postgres`, password `root`, db `kwik_test`
- Purpose: provide a clean, isolated DB for each test session

Override: if you don’t want a container, override `settings` (or `engine`) in your project to point to a running DB and remove the dependency on `postgres`.

### settings (session)

Creates `kwik.settings.BaseKwikSettings` configured to use the `postgres` container’s connection info. This is the single source of truth for DB connectivity across the fixtures.

Provided values:

- `POSTGRES_SERVER`
- `POSTGRES_PORT`
- `POSTGRES_DB = "kwik_test"`
- `POSTGRES_USER = "postgres"`
- `POSTGRES_PASSWORD = "root"`
- `SQLALCHEMY_DATABASE_URI = ""`, so that the URI is built from the values above. Without it, a `KWIK_SQLALCHEMY_DATABASE_URI` in the environment takes precedence over them.

Override: Provide your own `settings` fixture returning `BaseKwikSettings` (or your subclass) to point to an external DB or adjust credentials. Pass `SQLALCHEMY_DATABASE_URI=""` there too.

### engine (session)

Creates a SQLAlchemy engine from `settings`, then initializes the schema by calling `Base.metadata.create_all(...)` the first time a test requests it. At the end of the session, it drops all tables and disposes the engine.

- Scope: session-wide, not autouse
- DDL: create_all on start; drop_all on finish

Override: If your project requires Alembic migrations instead of `create_all`, override `engine` and run migrations in your custom fixture before yielding the engine.

### admin_user (session)

Creates a shared admin user and ensures an `admin` role exists with all permissions assigned. The user’s email and password come from `BaseKwikSettings.FIRST_SUPERUSER` and `FIRST_SUPERUSER_PASSWORD`.

What it does, through `seed_admin_user(session=..., settings=...)`, exported from `kwik.testing.fixtures`:

- Creates an admin user (active)
- Creates an `admin` role
- Inserts one permission for every `kwik.core.enum.Permissions` entry, and links them all to the `admin` role, in two bulk statements
- Assigns the admin user to the `admin` role

`seed_admin_user` is idempotent: when the admin user already exists it returns it.

Usage: import and use directly in tests to impersonate via the IdentityAwareTestClient or for CRUD scenarios that need elevated privileges.

### regular_user (session)

Creates a shared, active non-admin user with:

- Email: `regular@example.com`
- Password: `regularpassword123`

This user is useful for testing authorization boundaries and non-privileged flows. IdentityAwareTestClient recognizes this user and logs in with the correct password automatically.

### session (function)

Provides a DB session per test whose work is always rolled back. It is `rolled_back_session(engine)`, exported from `kwik.testing.fixtures`: the session joins an outer transaction in `create_savepoint` mode, so `commit()` only releases a SAVEPOINT and `rollback()` only rolls back to one. Whatever a test commits or rolls back, the outer transaction is rolled back at the end and nothing persists. The session is created with `expire_on_commit=False`.

- Scope: function (per test)
- Isolation: everything rolled back at the end of each test, commits included
- `rollback()` undoes only the work since the last `commit()`, so earlier committed work stays visible to the rest of the test, and `after_commit` hooks fire once per commit
- It depends on `admin_user` and `regular_user`, so every database test sees the same seeded baseline whichever fixtures it asks for and in whatever order tests run on a worker. An override of `admin_user` or `regular_user` must not itself depend on `session`, or pytest reports a recursive fixture dependency

A test that touches the database without requesting `session`, `client` or a factory must request `session` itself, or the seeded users and the schema may not exist.

Use `rolled_back_session(engine)` directly as a context manager when you need the same behavior outside a fixture.

### admin_context (function)

Provides a `kwik.crud.Context` bound to the function-scoped `session` and the session-scoped `admin_user`. Use this for CRUD operations requiring permissions or role assignments.

### no_user_context (function)

Provides a `kwik.crud.Context` bound to the function-scoped `session` with `user=None`. Use this for CRUD operations that must run without an authenticated user (e.g., public creation paths).

## HTTP client fixtures (worker_client)

These fixtures run requests against a Kwik application on the test's own session, so the test and the API see each other's writes without a commit, and everything is rolled back with `session`.

### kwik_app (session)

The application `client` sends requests to: `Kwik(settings=settings, api_router=api_router, auth_session_store=auth_store)`, kwik's API with auth sessions enabled. Override it to test your own application, and override `auth_store` too if the application uses another session store.

Directories may override `kwik_app` differently: `client` sends each test's requests to the `kwik_app` that test resolves, and `client.app is kwik_app.app`.

### auth_store (session)

An `InMemoryAuthSessionStore`. Only `kwik_app` requests it.

The store is session-scoped and lives in memory, so the auth sessions a test opens (by logging in, for example) are still there in later tests on the worker, while the database rolls back. A test that depends on an empty store must not rely on earlier tests leaving it empty.

### client (function)

A `TestClient` for `kwik_app` whose `_get_session` dependency yields the test's `session`. The application's lifespan runs once per application and pytest worker, not once per test: a `WorkerClient` (exported from `kwik.testing.fixtures`) enters one `TestClient` for the application, and `bind(session)` hands it to a single test. The `WorkerClient` is entered by the first test that uses `client` with that application, after its `session`, so a lifespan that writes to the database (a `seed_db`, for example) finds the schema and the seeded users. When the test ends, the client configuration (headers, cookies, base URL, auth, hooks), `app.state`, the dependency overrides and the middleware stack are put back to what they were.

`bind` fails the test, after restoring everything, when it:

- leaves dependency overrides behind, or removes any, including the `_get_session` override that `bind` installed (never pop it);
- starts a thread that is still running when the test ends.

The thread check is on by default. It compares the live thread objects with a snapshot taken when `bind` starts, so threads that already existed are not reported. Each `WorkerClient` runs the same check in `__exit__` at the end of the worker against the snapshot taken when it was entered, which catches threads started in lifespan or by a fixture of a wider scope.

### kwik_allowed_thread_prefixes (session)

The name prefixes of threads the check allows to keep running. The default is `("AnyIO worker thread", "asyncio_")`, the threads the async runtime starts on demand and keeps alive between requests. Override it to add the threads your application starts on purpose:

```python
import pytest
from kwik.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES


@pytest.fixture(scope="session")
def kwik_allowed_thread_prefixes() -> tuple[str, ...]:
    return (*DEFAULT_ALLOWED_THREAD_PREFIXES, "my-app-worker")
```

### Where the client differs from production

The shared session makes the client fast, and it also removes some of production's behavior. Build your own `TestClient` (without the `_get_session` override) for a test that depends on any of these:

- A request that fails does not roll back its work, because the session belongs to the test.
- The session is not closed after a request, so lazy loads on objects a request loaded still succeed once the response is sent, where production, which closes the request's session, raises `DetachedInstanceError`.
- The identity map is shared with the test's setup: objects the test created are the same instances the endpoint loads. That hides a missing `refresh()`, since stale state does not surface as it would with a fresh session, and lowers the counts `assert_max_queries` sees, since objects already in the identity map are not loaded again.
- `seed_db`, if your application defines one, runs once per worker with the lifespan, not once per test, and the rows it writes are committed outside the test transaction, so they are not rolled back and every later test on the worker sees them.

## bcrypt memo

Hashing a password at cost 12 takes about 240 ms, and a suite hashes the same few passwords thousands of times. The plugin installs an autouse, session-scoped memo, `_kwik_bcrypt_memo`, that replaces `bcrypt.gensalt`, `bcrypt.hashpw` and `bcrypt.checkpw`. It hands out one salt per `(rounds, prefix)` and answers a repeated hash or check from memory. Every value is a real bcrypt result at the requested cost, so assertions about the cost still pass.

Consequently, users created with the same password get equal hashes, and so equal `pwd` token fingerprints (see `kwik.security.password_fingerprint`). A test whose assertion needs two hashes or fingerprints to differ has two options:

- give its users distinct passwords;
- mark it `@pytest.mark.real_bcrypt`, which bypasses the memo for that test.

The `real_bcrypt` marker is registered by the plugin. A project that copied the memo into its own `conftest.py` must delete its copy: two memos would stack. Remove the project's own `real_bcrypt` ini marker as well.

## Factory fixtures (factories)

Factory fixtures offer concise helpers built on top of the `Scenario` fluent API. They hide boilerplate and pick the right context automatically.

### user_factory (function)

Creates a `User` with configurable attributes. Arguments:

- `name: str = "testuser"`
- `surname: str = "testsurname"`
- `email: str | None = None` (defaults to `"{name.lower()}@test.com"`)
- `password: str = "testpassword123"`
- `is_active: bool = True`
- `admin: bool = False`
- `roles: list[str] | None = None`

Behavior:

- If `admin` is True or `roles` are provided, creation uses `admin_context` (required for role assignments and admin users)
- Otherwise, user is created with a context where `user=None`

Example:

```python
def test_user_creation(user_factory):
    admin = user_factory(name="admin", admin=True)
    editor = user_factory(name="john", roles=["editor"])  # role must exist
    assert admin.is_active is True
    assert editor.email.startswith("john@")
```

### role_factory (function)

Creates a `Role` and assigns optional permissions.

- `name: str = "test_role"`
- `is_active: bool = True`
- `permissions: list[str] | None = None`

Example:

```python
def test_role_factory(role_factory):
    role = role_factory(name="editor", permissions=["posts:read", "posts:write"])
    assert role.name == "editor"
```

### permission_factory (function)

Creates a `Permission` by name.

- `name: str = "test_permission"`

Example:

```python
def test_permission_factory(permission_factory):
    perm = permission_factory(name="posts:read")
    assert perm.name == "posts:read"
```

## Overriding fixtures

You can override any fixture in your own `conftest.py`. Common patterns:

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
        SQLALCHEMY_DATABASE_URI="",  # not the one of the environment
    )
```

The database must be only for tests: the fixtures create the tables in it and drop them at the end.

### Run migrations instead of create_all

```python
import pytest
from sqlalchemy.engine import Engine
from kwik.database import create_engine


@pytest.fixture(scope="session")
def engine(settings) -> Engine:  # type: ignore[override]
    engine = create_engine(settings)
    # run_alembic_migrations(engine)
    try:
        yield engine
    finally:
        engine.dispose()
```

### Seed custom data or modify users

```python
import pytest
from kwik.crud import Context, crud_users
from kwik.schemas import UserRegistration
from kwik.testing.fixtures.core_fixtures import admin_user as base_admin_user


@pytest.fixture(scope="session")
def admin_user(engine, settings, base_admin_user):  # type: ignore[override]
    # Use the base admin_user fixture and add extra users/data
    _ = base_admin_user
    # create additional seed data here if needed
    return _
```

## Concurrency and performance

Running tests in parallel (e.g., `pytest -n auto`) will create session-scoped fixtures per worker process. That can mean multiple PostgreSQL containers in parallel. This is typically fine; just consider resource usage. If you need a single container, disable parallelization.

The `session` fixture isolates test data with a rolled-back outer transaction, so tests can call `commit()` freely and still leave nothing behind. A test that needs data to be really committed and visible to another connection has to use its own session and clean up in teardown.

`assert_max_queries` (`kwik.testing`) does not count `SAVEPOINT`, `RELEASE SAVEPOINT` or `ROLLBACK TO SAVEPOINT` statements: the rolled-back session emits them lazily, including after each commit, and they are not queries of the code under test.

## Interaction with IdentityAwareTestClient

The IdentityAwareTestClient mints a token for the user you pass, so these fixtures need no particular password for authenticated requests. The passwords below matter only for the deprecated fallback, which posts the login form when the client has no settings (see [IdentityAwareTestClient](testing.md)):

- `regular_user` uses the password `regularpassword123`
- unknown users default to `testpassword123`

These match the fixture defaults, so the fallback also works out of the box.

## Troubleshooting

- “Failed to connect to DB”: ensure Docker is running or override `settings` to use an existing DB.
- “Permission not found” during `Scenario.build`: make sure you passed `admin_user` and that roles/permissions exist or are created by the scenario.
- Excess containers with xdist: reduce workers or override fixtures to use a shared DB.

