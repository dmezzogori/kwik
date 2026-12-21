"""Dotted names the conversion relies on that have no row in the API table: one name for each class or function."""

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
ASYNC_RUNNER = "kwik.runner.AsyncRunner"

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
}
"""The other import paths of those classes."""

FACTORY_RESULTS = {
    "kwik.database.create_engine": ENGINE,
    "kwik.database.create_async_engine": ASYNC_ENGINE,
    "kwik.database.create_session_factory": SESSIONMAKER,
    "kwik.database.create_async_session_factory": ASYNC_SESSIONMAKER,
    "kwik.database.create_session": SESSION,
    "kwik.database.create_async_session": ASYNC_SESSION,
}
"""What a call of each factory of kwik gives."""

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

APP_SESSION_FACTORY = ("state", "SessionLocal")
"""The attributes that lead from the FastAPI application to the session factory ``Kwik`` creates."""
