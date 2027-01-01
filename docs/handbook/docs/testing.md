---
title: Testing
---

# Testing with kwik.testing

Kwik ships testing utilities to speed up end‑to‑end and CRUD testing against a real PostgreSQL database. The `kwik.testing` module includes:

- Scenario: a fluent builder for users, roles, and permissions
- KwikClient: an async HTTP client that calls the application in the same process
- IdentityAwareTestClient: a wrapper around it that authenticates as specific users
- Pytest fixtures: ready‑made DB/session/contexts and factory helpers

This page shows how to enable them and use them effectively. The names that this handbook documents are kept stable; other modules and names of `kwik.testing` can change in any release.

## Quickstart

Prerequisites:

- Docker running locally (for Testcontainers)
- Kwik with the extra `testing` among the development dependencies of your application: `uv add --dev "kwik[testing]"`, or `pip install "kwik[testing]"`. It installs pytest, pytest-asyncio, Testcontainers and `httpx2`. If one of them is missing or too old, the test run stops with an error that names the extra.

All async tests and fixtures of a run share one event loop, so that they can share the database engine. Two settings of pytest-asyncio make it so:

```toml
# pyproject.toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "session"
pythonpath = ["."]  # so that the tests can import myapp
```

Enable the fixtures in the `conftest.py` at the root of your tests, and tell them which application to test:

```python
# conftest.py
import pytest
from kwik import Kwik
from kwik.settings import BaseKwikSettings

from myapp.main import api_router

pytest_plugins = ["kwik.testing.fixtures"]


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    return Kwik(settings=settings, api_router=api_router)
```

If your settings are a class of your own, override `settings` there too. Without that the application has a `BaseKwikSettings` in its tests, and reading a field of yours is an `AttributeError`:

```python
from myapp.settings import Settings


@pytest.fixture(scope="session")
def settings(postgres) -> Settings:
    return Settings(
        POSTGRES_SERVER=postgres.get_container_host_ip(),
        POSTGRES_PORT=str(postgres.get_exposed_port(5432)),
        POSTGRES_DB=postgres.dbname,
        POSTGRES_USER=postgres.username,
        POSTGRES_PASSWORD=postgres.password,
        POSTGRES_HIDE_PARAMETERS=False,
        FIRST_SUPERUSER="admin@example.com",
    )
```

A test is an `async def` function, without a marker:

```python
from kwik.testing import IdentityAwareTestClient, Scenario

from myapp.models import Project


async def test_renaming_a_project(client, session, admin_user):
    scenario = await (
        Scenario()
        .with_role("member", permissions=["project_read", "project_update"])
        .with_user(name="john", roles=["member"])
        .build(session=session, admin_user=admin_user)
    )
    project = Project(name="alpha", creator_user_id=admin_user.id)
    session.add(project)
    await session.flush()

    response = await IdentityAwareTestClient(client).put_as(
        scenario.users["john"], f"/api/v1/projects/{project.id}", json={"name": "beta"}
    )

    assert response.status_code == 200
    assert project.name == "beta"
```

The plugin makes these fixtures available:

- `postgres`, `settings`, `engine`, `kwik_schema` (session-scoped, DB lifecycle, started by the first test that needs the database)
- `session` (per-test, everything rolled back, commits included)
- `admin_user`, `regular_user`
- `admin_context`, `no_user_context`
- `user_factory`, `role_factory`, `permission_factory`
- `kwik_app`, `auth_store`, `client` (per-test HTTP client on the test's connection), `kwik_allowed_thread_prefixes`
- `concurrent_client`, `task_runner`, `sibling_session`, `sync_engine`, `sync_session` for the cases below

The plugin also memoizes bcrypt hashing at the real cost; see the bcrypt memo section of the fixtures page for what that means for tests that compare hashes.

Tip: You can override any fixture locally in your project’s `conftest.py` if you need to customize behavior.

For a full, in-depth explanation of each fixture (scope, lifecycle, parameters, and override patterns), see the dedicated page: [Testing → Fixtures](testing-fixtures.md).

A run without the two settings is refused with a usage error. So is one with `-p no:warnings` or `-p no:unraisableexception`, which hide a [missing `await`](#missing-awaits); `--disable-warnings` only shortens the summary and is fine.

## Database setup (Testcontainers)

The core fixtures start a disposable PostgreSQL 15 container using Testcontainers and wire `BaseKwikSettings` to point to it. The schema is created by the first test that needs the database and dropped at the end of the test session. Tests run against a real database, not mocks. With pytest-xdist each worker has a container, or a database on one that all share, with [`kwik_shared_postgres = true`](testing-fixtures.md#shared-server).

If you prefer an existing DB, override `settings` in your `conftest.py` to point at an empty database that is only for tests, as [Use an existing database](testing-fixtures.md#use-an-existing-database-no-container) shows.

## Scenario: fluent test data

`Scenario` lets you declare users, roles, and permissions with a chainable API and builds them in the correct order. `build` is a coroutine.

```python
from kwik.testing import Scenario


async def test_business_flow(session, admin_user):
    scenario = await (
        Scenario()
        .with_role("editor", permissions=["posts:read", "posts:write"])
        .with_user(name="john", email="john@test.com", roles=["editor"])
        .with_admin_user(name="alice")
        .build(session=session, admin_user=admin_user)
    )

    john = scenario.users["john"]
    editor = scenario.roles["editor"]
    assert john.id is not None
    assert editor.name == "editor"
    assert [role.name for role in john.roles] == ["editor"]
```

Notes:

- Supplying `admin_user` to `build(...)` is required when your scenario involves roles, permissions, or admin users.
- The result gives you dictionaries for `users`, `roles`, and `permissions` by name.
- The users come with their roles and the roles' permissions loaded, the roles with their permissions.
- A role must have a new name; `admin` exists with `admin_user`, and admin users of the scenario get that role. A permission that exists is used.
- `with_user(columns={"company": "Mill"})` gives the user values for [columns of yours](own-models.md), over those of the fixture [`kwik_user_columns`](testing-fixtures.md#user-columns).

## Factories: quick entities in tests

Factory fixtures create one entity at a time:

```python
from kwik.crud import crud_roles


async def test_role_and_user(user_factory, role_factory, admin_context):
    role = await role_factory(name="editor", permissions=["posts:read"])
    user = await user_factory(name="john")
    await crud_roles.assign_user(role=role, user=user, context=admin_context)

    assert role.name == "editor"
    assert user.email.endswith("@test.com")
```

- `await user_factory(...)` returns a `User`
- `await role_factory(...)` returns a `Role`
- `await permission_factory(name=...)` returns a `Permission`

These use `admin_context` automatically for operations that require elevated privileges, and flush what they create. To create a user together with its roles, use a `Scenario`.

What the factories and a `Scenario` give are objects of [your classes](own-models.md), and for a type checker `UserColumns`, `RoleColumns` and `PermissionColumns`: for a column of yours, narrow first, as with `assert isinstance(user, User)`.

## IdentityAwareTestClient: authenticated requests

The fixture `identity_aware_client` makes requests “as a user” without manually handling tokens. It wraps the client of the `client` fixture, and `IdentityAwareTestClient(...)` does the same with any other, for example that of `concurrent_client`. It mints a bearer token for the user from the application settings, opens an auth session when the application has an auth session store, and caches the token per user.

```python
async def test_protected_endpoint(identity_aware_client, admin_user):
    # Perform request as admin_user
    res = await identity_aware_client.get_as(admin_user, "/api/v1/users/")
    assert res.status_code == 200
```

Settings come from the `settings` argument or, when you omit it, from the application, which has them once its lifespan runs. The auth session store comes from the `auth_session_store` argument or from the application, whether it was given a store or a store factory. A store that is built on a database session gets the test's. An application without a store gets a token without a session.

`token_for(user)` returns the token itself, for example to call the API with another HTTP client:

```python
token = await identity_aware_client.token_for(admin_user)
headers = {"Authorization": f"Bearer {token}"}
```

A user object only needs an `id`: the token is not checked against the database until a request uses it, and a request is then refused with 401 if the account is inactive.

Available methods mirror HTTP verbs: `get_as`, `post_as`, `put_as`, `patch_as`, `delete_as`. For public endpoints, use the wrapped client’s regular methods (e.g., `await client.get("/public")`).

**An impersonation.** With `impersonator` a request is that of an administrator who [impersonates](authentication.md#impersonation) the user, for a route that treats it differently. `token_for` takes it too:

```python
async def test_no_order_during_an_impersonation(identity_aware_client, admin_user, regular_user):
    response = await identity_aware_client.post_as(
        regular_user, "/api/v1/orders/", impersonator=admin_user, json={"item": "book"}
    )
    assert response.status_code == 403
```

The token is as in production: with an auth session store its session is a child of that of the impersonator, and ends with it. The application checks it as usual, and answers `401` when the impersonator may not impersonate the user.

The client is an `httpx2.AsyncClient`. An exception that the application raises comes out of the request, so a test sees it; `client.sibling(raise_server_exceptions=False)` returns a client that gets the 500 response instead.

## Six rules for the session {#session-rules}

The test and the application have sessions of their own on one connection, inside a transaction that is rolled back after the test. So they see each other's writes, and nothing persists. Six rules follow from it:

1. **Flush before a request.** The application sees what is flushed. The test fails before the request if `session` holds changes that are not, and names the objects. Factories and scenarios flush by themselves.
2. **Load relationships again after a request.** The columns of the objects that `session` holds are current then, but relationships and deferred columns are unloaded, see [below](#refresh).
3. **A running request has the connection for itself.** Await one request before the next one, and do not use `session` in another task meanwhile. Either fails the test at once.
4. **A rollback reaches back.** `await session.rollback()` in a test also discards what a request before it committed, if `session` was in a transaction when that request began. Its first statement or flush after a commit begins one. To keep what a request writes, commit right before it, or roll back only a part with `async with session.begin_nested():`. An auth session store on the database session writes each new token through `session`: call `await users.token_for(user)` of the `IdentityAwareTestClient` before that commit, or `users.clear_token_cache()` after a rollback that discarded the token's session.
5. **An endpoint loads what it reads.** A relationship that it reads without loading it raises, as in production, also when the test has it loaded.
6. **A second session of the application is inside the request's transaction.** What it commits is lost when the request is rolled back, and it has to end before the request's own session commits. In production the two are independent: a test that needs that uses [`concurrent_client`](#concurrency).

What the lifespan does is not part of the test, and is committed for real. That holds for [`seed_db`](database.md#engine-and-sessions), for a background task that the lifespan starts, and for a job that a request puts into a queue which the lifespan serves. This code does not see what the test wrote, and what it writes stays for the next tests.

## After a request {#refresh}

The application writes through sessions of its own, so after each request the client reads the objects again that `session` holds. Their columns are current, as `project.name` in the first example. Their relationships and deferred columns are unloaded, except for those that the model itself loads with the object, as with `lazy="selectin"`. Reading an unloaded one raises until you load it again:

```python
await users.put_as(john, f"/api/v1/projects/{project.id}", json={"name": "beta"})

assert project.name == "beta"
await session.refresh(project, ["creator"])
assert project.creator.id == admin_user.id
```

A row that the request deleted leaves the session; of its object only the primary key can be read.

After a write that `session` does not know of, such as a statement in SQL or a write through another session, do the same yourself:

```python
from kwik.testing import refresh_held_objects

await session.execute(text("UPDATE projects SET archived = true"))
await refresh_held_objects(session)
```

It writes what is pending first, and then reads each object again that the session holds, with one statement for each class.

## Concurrency {#concurrency}

`concurrent_client` replaces `client` and `session` for a test whose requests run at the same time, or that depends on a commit being real. It works on a clone of the test database, which is dropped after the test. Each request has a connection of its own from a pool, as in production:

```python
import asyncio

from kwik.models.plain import Role  # or your own
from kwik.testing import IdentityAwareTestClient


async def test_reading_at_the_same_time(concurrent_client, admin_user):
    async with concurrent_client.app.state.SessionLocal.begin() as session:
        session.add(Role(name="reader", is_active=True, creator_user_id=admin_user.id))
    users = IdentityAwareTestClient(concurrent_client)

    responses = await asyncio.gather(*(users.get_as(admin_user, "/api/v1/roles/") for _ in range(2)))

    assert [response.status_code for response in responses] == [200, 200]
```

It cannot be combined with `session` or a fixture that uses it, such as the factories. Write and read test data with sessions of the application, as above. Cloning takes a moment, so keep `client` for all other tests.

## Tasks and scripts {#tasks}

With the `task_runner` fixture the transactions of every [`AsyncRunner`](database.md#tasks-and-scripts) are on the test's connection, so a task sees the data of the test and is rolled back with it. Await the coroutine function of the task:

```python
async def test_rename_task(session, admin_user, task_runner):
    project = Project(name="alpha", creator_user_id=admin_user.id)
    session.add(project)
    await session.flush()

    await _rename_project(project.id, "beta", admin_user.id)

    await session.refresh(project)
    assert project.name == "beta"
```

## A failed statement that is caught {#caught-failure}

When a statement fails, the code catches the error and commits without a rollback, PostgreSQL rolls back and says nothing. In a test with `session` or `client` the commit raises `InternalError` instead, because it only releases a savepoint there. Put a statement that may fail into `async with session.begin_nested():`, which is right in production and in the test.

## Missing awaits {#missing-awaits}

A coroutine that nobody awaited fails the test, with the message `coroutine '...' was never awaited`. Python notices it only when the object is destroyed, so the failure can appear at a later test than the one that caused it: look for the name of the coroutine. A test that needs such a coroutine opts out with `@pytest.mark.filterwarnings`. No filter in the configuration of pytest switches the check off, but `-W ignore` on the command line does, for the whole run and without a message.

## What a test leaves behind {#leaks}

A test that uses `session`, `client` or `concurrent_client` fails when it leaves asyncio tasks running; they are cancelled. With one of the clients it also fails for threads that still run and for dependency overrides that it did not remove. The state and the middleware of the application are put back. Threads that your application keeps on purpose go into [`kwik_allowed_thread_prefixes`](testing-fixtures.md#kwik_allowed_thread_prefixes-session).

## Counting queries {#counting-queries}

`assert_max_queries` fails when a block sends more statements than expected. Its message lists them, which shows an N+1 at once:

```python
from kwik.crud import crud_users
from kwik.testing import assert_max_queries


async def test_listing_users(session, admin_context):
    with assert_max_queries(session, 2):  # one counts, one reads the page
        await crud_users.get_multi(context=admin_context)
```

Around a request it counts the statements of the application. It leaves out those with which the client reads the objects of the test again. In place of the session it takes an `AsyncEngine`.

`captured_statements` gives the statements themselves, for a test that wants an exact number or looks at their text:

```python
from kwik.testing import captured_statements


async def test_listing_users(session, admin_context):
    with captured_statements(session) as statements:
        await crud_users.get_multi(context=admin_context)

    assert len(statements) == 2
```

## Another object in place of `crud_users` {#using}

`using(crud_users=...)` replaces the object behind `crud_users`, `crud_roles`, `crud_permissions` or `crud_api_keys` while a block runs: [another object in a test](autocrud.md#replacing-in-tests).

## Code that runs in a request {#in-application}

`is_in_application()` is true in the code of the application while a request runs it, and in a task that a request has left behind, and false in the code of the test. A stand-in of yours that both can call, as for a service that writes to the database, can tell by it who has called. While a request runs, the connection is [the request's](#session-rules): keep what such a stand-in has to write until the request is over.

## Tips and best practices

- Keep fixtures lean and override locally when you need specific data or lifecycle changes.
- Use factories for readability and to avoid duplicating setup steps across tests.
- Avoid magic numbers/constants in tests to satisfy ruff rules; use named variables or fixtures.
- For faster local feedback: `pytest --disable-warnings --tb=short` or run by markers (e.g., `-m "not slow"`).
- Parallel runs: `pytest -n auto` with pytest-xdist; disable with `-n 0` when debugging.

## Related

- Settings reference: `kwik.settings.BaseKwikSettings`
- Testing utilities: `kwik.testing` (Scenario, KwikClient, IdentityAwareTestClient, assert_max_queries, fixtures)
- Moving the tests of an application from kwik 1.x: [Migrating to kwik 2.0](migration-2.0.md)
