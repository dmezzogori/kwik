"""
Dotted names the conversion relies on, and what the API table says of them only in prose.

The classes of SQLAlchemy and FastAPI have no row in the table: each has one name here, whatever path imports it. The
factories and session context managers of kwik are rows of the table, but what they give is not.
"""

from __future__ import annotations

SESSION = "sqlalchemy.orm.Session"
SESSIONMAKER = "sqlalchemy.orm.sessionmaker"
ENGINE = "sqlalchemy.Engine"
CONNECTION = "sqlalchemy.Connection"
ASYNC_SESSION = "sqlalchemy.ext.asyncio.AsyncSession"
ASYNC_SESSIONMAKER = "sqlalchemy.ext.asyncio.async_sessionmaker"
ASYNC_ENGINE = "sqlalchemy.ext.asyncio.AsyncEngine"
ASYNC_CONNECTION = "sqlalchemy.ext.asyncio.AsyncConnection"
API_ROUTER = "fastapi.APIRouter"
FASTAPI = "fastapi.FastAPI"
STARLETTE = "starlette.applications.Starlette"
KWIK = "kwik.applications.kwik.Kwik"
ASYNC_RUNNER = "kwik.runner.AsyncRunner"
MAPPED = "sqlalchemy.orm.Mapped"
DECLARATIVE_BASE = "sqlalchemy.orm.declarative_base"
CONTEXT = "kwik.crud.context.Context"
SESSION_FACTORY = "kwik.database.create_session_factory"

EXTERNAL_CLASSES = frozenset(
    {
        SESSION,
        SESSIONMAKER,
        ENGINE,
        CONNECTION,
        ASYNC_SESSION,
        ASYNC_SESSIONMAKER,
        ASYNC_ENGINE,
        ASYNC_CONNECTION,
        API_ROUTER,
        FASTAPI,
        ASYNC_RUNNER,
    }
)
"""Classes outside the project and the manifest whose call is known to give an instance."""

SPELLINGS = {
    "sqlalchemy.orm.session.Session": SESSION,
    "sqlalchemy.orm.session.sessionmaker": SESSIONMAKER,
    "sqlalchemy.engine.Engine": ENGINE,
    "sqlalchemy.engine.base.Engine": ENGINE,
    "sqlalchemy.engine.Connection": CONNECTION,
    "sqlalchemy.engine.base.Connection": CONNECTION,
    "sqlalchemy.ext.asyncio.session.AsyncSession": ASYNC_SESSION,
    "sqlalchemy.ext.asyncio.session.async_sessionmaker": ASYNC_SESSIONMAKER,
    "sqlalchemy.ext.asyncio.engine.AsyncEngine": ASYNC_ENGINE,
    "sqlalchemy.ext.asyncio.engine.AsyncConnection": ASYNC_CONNECTION,
    "fastapi.routing.APIRouter": API_ROUTER,
    "fastapi.applications.FastAPI": FASTAPI,
    "sqlalchemy.orm.base.Mapped": MAPPED,
    "sqlalchemy.orm.decl_api.declarative_base": DECLARATIVE_BASE,
    "sqlalchemy.ext.declarative.declarative_base": DECLARATIVE_BASE,
    "sqlalchemy.engine.create_engine": "sqlalchemy.create_engine",
    "sqlalchemy.engine.create.create_engine": "sqlalchemy.create_engine",
    "sqlalchemy.ext.asyncio.engine.create_async_engine": "sqlalchemy.ext.asyncio.create_async_engine",
}
"""The other import paths of those names."""

FACTORY_RESULTS = {
    "kwik.database.create_engine": ENGINE,
    "kwik.database.create_async_engine": ASYNC_ENGINE,
    SESSION_FACTORY: SESSIONMAKER,
    "kwik.database.create_async_session_factory": ASYNC_SESSIONMAKER,
    "kwik.database.create_session": SESSION,
    "kwik.database.create_async_session": ASYNC_SESSION,
}
"""What a call of each factory of kwik gives."""

LIBRARY_FACTORIES = {
    "sqlalchemy.create_engine": ENGINE,
    "sqlalchemy.ext.asyncio.create_async_engine": ASYNC_ENGINE,
}
"""What a call of each factory of SQLAlchemy gives."""

METHOD_RESULTS = {
    (ENGINE, "connect"): CONNECTION,
    (SESSION, "connection"): CONNECTION,
    (ASYNC_ENGINE, "connect"): ASYNC_CONNECTION,
}
"""What a call of a method gives, by the class that defines it."""

AWAITED_RESULTS = {
    (ASYNC_ENGINE, "connect"): ASYNC_CONNECTION,
    (ASYNC_SESSION, "connection"): ASYNC_CONNECTION,
}
"""What awaiting the call of a method gives."""

ENTERED_RESULTS = {
    (ENGINE, "connect"): CONNECTION,
    (ENGINE, "begin"): CONNECTION,
    (ASYNC_ENGINE, "connect"): ASYNC_CONNECTION,
    (ASYNC_ENGINE, "begin"): ASYNC_CONNECTION,
    (ASYNC_RUNNER, "transaction"): ASYNC_SESSION,
}
"""What ``with <instance>.<method>(...) as target`` binds."""

CLASS_ALIASES = {
    "kwik.crud.context.UserCtx": CONTEXT,
    "kwik.crud.context.MaybeUserCtx": CONTEXT,
    "kwik.crud.context.NoUserCtx": CONTEXT,
    "kwik.dependencies.context.UserContext": CONTEXT,
    "kwik.dependencies.context.NoUserContext": CONTEXT,
    "kwik.dependencies.api_key.ApiKeyContext": CONTEXT,
    "kwik.dependencies.session.Session": ASYNC_SESSION,
    "kwik.dependencies.token.AuthSessions": "kwik.auth.store.AuthSessionStore",
}
"""Rows of the table that are a class under another name in 2.0: they are taken as subclasses of it."""

ATTRIBUTE_TYPES = {
    (CONTEXT, "session"): ASYNC_SESSION,
    (KWIK, "app"): FASTAPI,
    (FASTAPI, "router"): API_ROUTER,
}
"""The types of attributes of the classes of kwik, in 2.0, and of FastAPI."""

SESSION_CONTEXTS = {
    "kwik.database.session_scope": SESSION,
    "kwik.database.async_session_scope": ASYNC_SESSION,
    "kwik.testing.fixtures.transactions.rolled_back_session": SESSION,
}
"""
What ``with <call> as target`` binds, for each session context manager of kwik.

``rolled_back_session`` is a sync context manager in 1.x and an async one in 2.0: under ``async with`` it gives an
``AsyncSession``.
"""

DEPENDENCY_MARKERS = frozenset(
    f"{module}.{name}"
    for module in ("fastapi", "fastapi.params", "fastapi.param_functions")
    for name in ("Depends", "Security")
)
"""What says, in a default or in ``Annotated``, that FastAPI fills a parameter with the result of a function."""

SESSION_SCOPES = frozenset({"kwik.database.session_scope", "kwik.database.async_session_scope"})
"""The context managers that give the session they are given."""

LINKS = frozenset({"bind", "get_bind", "engine", "sync_session", "sync_engine", "sync_connection"})
"""Members of a session, engine or connection that lead to another one; what the others give is data."""

CONTEXT_NAMES = frozenset({"ctx", "context"})
"""Names that hold a kwik context by convention, when nothing says what they are."""

SYNC_LINKS = frozenset({"sync_session", "sync_engine", "sync_connection"})
"""The members of an async session, engine or connection that are the sync one inside it."""

SYNC_FIXTURES = frozenset({"sync_session", "sync_engine"})
"""The fixtures of kwik that stay sync in 2.0."""

RUN_SYNC = "run_sync"
"""The method of ``AsyncSession`` and ``AsyncConnection`` that calls a function with their sync counterpart."""

THREAD_RUN_SYNC = "anyio.to_thread.run_sync"
"""A function of the same name that runs another one in a thread."""

THREAD_OFFLOADS = frozenset(
    {
        THREAD_RUN_SYNC,
        "asyncio.to_thread",
        "starlette.concurrency.run_in_threadpool",
        "fastapi.concurrency.run_in_threadpool",
    }
)
"""The functions that run their first argument in a thread."""

PARTIAL = "functools.partial"

APP_SESSION_FACTORY = ("state", "SessionLocal")
"""The attributes that lead from the FastAPI application to the session factory ``Kwik`` creates."""
