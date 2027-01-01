"""
Pytest fixtures for testing kwik applications.

Load the package as a plugin, `pytest_plugins = ("kwik.testing.fixtures",)`, and set `asyncio_mode = "auto"` and
`asyncio_default_fixture_loop_scope = "session"` in the pytest configuration; a run without them, or with
`-p no:warnings` or `-p no:unraisableexception`, is refused. The plugin's hooks, the bcrypt memo fixtures, the engine
registry and the registry of lifespans are part of the plugin but not of the public names.

An application overrides a fixture by defining one with the same name, in a conftest or in a test module. `postgres`,
`settings`, `engine`, `kwik_schema` and `kwik_user_columns` are overridden in the root conftest only: a worker has one
database, with one `admin_user` and one `regular_user`, and with an override for some of the tests it would depend on
their order which one they get. An override of `kwik_user_columns` for some of the tests still reaches their `Scenario`
and `user_factory`, while each of the two users has the values of the test that needed it first. What an override has to
keep, and what it can rely on:

| Fixture | Scope | Contract |
|---|---|---|
| `postgres` | session | Needs `get_container_host_ip()` and `get_exposed_port(5432)`, which `settings` reads, and may \
have a `dbname`. With the pytest setting `kwik_shared_postgres` it is no container in a worker of pytest-xdist, but \
the worker's database on the server that all of them share. |
| `settings` | session | Settings of the test database. An override without `postgres` starts no container; with \
pytest-xdist it has to name another database for each worker. |
| `engine` | session | A pooled `AsyncEngine` on the worker's database. |
| `kwik_schema` | session | Creates the tables on `engine`; an override may do nothing when they exist. |
| `kwik_user_columns` | session | A mapping of values for the columns that the application has added to its users, \
empty by default. `admin_user`, `regular_user`, `user_factory` and `Scenario` take them. It may request `engine` and \
`kwik_schema`, to make the row that a value refers to. |
| `admin_user`, `regular_user` | session | Seeded once, idempotently, and shared: every test of a worker gets the same \
two detached objects. What a test changes on them is put back after it, also when a session took one in because an \
object that refers to it was added; only a user that nothing but `request.getfixturevalue` asks for is not put back. \
An override may return any committed user. `session`, `sync_session` and `concurrent_client` request \
both. Without a class for kwik's tables nothing is seeded: each of the two is an object that raises \
`ModelNotDeclaredError` when a test reads or sets an attribute of it, and `admin_context` and the factories raise at \
once. |
| `session` | function | Rolled back after the test; an override makes it with `rolled_back_session(engine)`, and \
names `kwik_user_columns` among its arguments, so that a `Scenario` has its values. The \
application gets sessions of its own on the same connection, from which the six rules below follow. A statement of \
either fails when it waits more than five seconds for a lock. The test fails if it leaves asyncio tasks \
running, which are cancelled; an override does not check that. A fixture that stops such a task requests `session` \
itself, so that it is torn down before the check. |
| `kwik_app` | session | Any `Kwik`. Its lifespan starts once per worker, for the first test whose `client` or \
`concurrent_client` uses it, and stops at the end of the test session, where it must leave no thread or task running. \
When directories have a `kwik_app` each, what the later ones request may be torn down before that: a shutdown must not \
need it. The code of the lifespan, its tasks included, keeps the application's own session factory during a test: it \
does not see what the requests of the test commit, and what it commits is committed for real, on the worker's \
database. The same holds for a job that a request puts into a queue of the lifespan: it commits for real, also into \
the row of a shared user, and waits for a row that the request changed until the test ends. A plain \
`threading.Thread`, and a scheduler whose timer a request sets again, run without the lifespan's context and still get \
the test's connection. |
| `auth_store` | session | The store of the default `kwik_app`, which alone requests it; an application that overrides \
`kwik_app` with a store of its own, or one it builds per request, ignores it. |
| `client` | function | Binds the application's sessions to the test, enforces the six rules below where it can, and \
checks for what the test left running. `concurrent_client` is for tests of concurrency. An override extends it by \
requesting `client`. |
| `identity_aware_client` | function | An `IdentityAwareTestClient` for the `client` of the test. |
| `kwik_allowed_thread_prefixes` | session | `DEFAULT_ALLOWED_THREAD_PREFIXES` plus the prefixes of the application's \
own threads; `client` and `concurrent_client` read it for each test. |
| `sync_engine` | session | A sync engine on the worker's database, for code that stays sync. |
| `sync_session` | function | A sync session on its own rolled-back connection of `sync_engine`; it does not see what \
`session` flushed. |
| `sibling_session` | function | A second session on the test's connection, entered once with `async with`. While it \
is in a transaction, the test fails at once when it sends a request or uses `session` on the connection. |
| `task_runner` | function | Puts the transactions of every `AsyncRunner` on the test's connection, where a block that \
begins while another one is open is inside that. The test fails when a block is rolled back with what another one \
wrote and committed, since that is lost only in the test. |
| `client.sibling` | method | A second client of the same application and test, with another peer address \
(`client_address`) or one that returns the 500 response (`raise_server_exceptions=False`). |
| `concurrent_client` | function | A client whose requests may run at the same time, with real commits, on a clone of \
the worker's database that is dropped after the test. It is refused with `session` and `sync_session`, and needs the \
right to create databases. Nobody else may be connected to the worker's database: an engine there that neither kwik \
nor the `engine` fixture made is added to the `engine_registry` fixture, and a task of the lifespan that holds a \
connection makes it fail. An override extends it by requesting `concurrent_client`. |

Six rules hold for a test that sends requests with `client`:

1. What the test adds or changes is flushed before a request, or the test fails and names the objects.
2. After a request the columns of the objects that `session` holds are current. Their relationships and deferred columns
   are unloaded, except for those that the model itself loads with the object, as with `lazy="selectin"`. Reading an
   unloaded one raises, as `MissingGreenlet` for example, until `await session.refresh(shelf, ["books"])` or a query
   with a loader option loads it again.
3. One request runs at a time, besides those that the running request makes itself, and only its code uses `session` or
   a sibling of it meanwhile. Any other use fails the test at once.
4. `await session.rollback()` also discards what a request before it committed, if `session` was in a transaction when
   that request began. Its first statement or flush after a commit begins one.
5. A relationship that an endpoint reads without its loader option raises as in production, also when the test has it
   loaded.
6. A session that the application opens besides that of the request shares its transaction: what it commits is lost when
   the request is rolled back, and it must end before the session of the request commits.
"""

from typing import TYPE_CHECKING

from kwik._removed_names import removed_names
from kwik.testing.fixtures.app_client import (
    DEFAULT_ALLOWED_THREAD_PREFIXES,
    _kwik_lifespans,  # noqa: F401
    auth_store,
    client,
    identity_aware_client,
    kwik_allowed_thread_prefixes,
    kwik_app,
    sibling_session,
    sync_engine,
    sync_session,
)
from kwik.testing.fixtures.bcrypt_memo import _kwik_bcrypt_memo, _kwik_bcrypt_memo_scope  # noqa: F401
from kwik.testing.fixtures.concurrent import concurrent_client
from kwik.testing.fixtures.core_fixtures import (
    _kwik_columns_for_scenarios,  # noqa: F401
    _kwik_shared_users,  # noqa: F401
    admin_context,
    admin_user,
    engine,
    engine_registry,  # noqa: F401
    kwik_schema,
    kwik_user_columns,
    no_user_context,
    postgres,
    regular_user,
    session,
    settings,
)
from kwik.testing.fixtures.factories import permission_factory, role_factory, user_factory
from kwik.testing.fixtures.runner_fixture import task_runner
from kwik.testing.fixtures.transactions import bind_app_sessions, rolled_back_session
from kwik.testing.plugin import pytest_collection_modifyitems, pytest_configure  # noqa: F401
from kwik.testing.seed import seed_admin_user, seed_regular_user
from kwik.testing.shared_server import (  # noqa: F401
    pytest_addoption,
    pytest_configure_node,
    pytest_unconfigure,
    pytest_xdist_setupnodes,
)

__all__ = [
    "DEFAULT_ALLOWED_THREAD_PREFIXES",
    "admin_context",
    "admin_user",
    "auth_store",
    "bind_app_sessions",
    "client",
    "concurrent_client",
    "engine",
    "identity_aware_client",
    "kwik_allowed_thread_prefixes",
    "kwik_app",
    "kwik_schema",
    "kwik_user_columns",
    "no_user_context",
    "permission_factory",
    "postgres",
    "regular_user",
    "role_factory",
    "rolled_back_session",
    "seed_admin_user",
    "seed_regular_user",
    "session",
    "settings",
    "sibling_session",
    "sync_engine",
    "sync_session",
    "task_runner",
    "user_factory",
]

if not TYPE_CHECKING:
    __getattr__ = removed_names(__name__, dict.fromkeys(("WorkerClient", "_kwik_worker_clients")))
