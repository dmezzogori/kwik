"""
API key authentication dependency for FastAPI.

Provides ``verify_api_key``, a FastAPI dependency that authenticates
requests via the ``X-API-Key`` HTTP header. The key is hashed with
SHA-256 and looked up in the ``api_keys`` table. On success, the
dependency returns a ``Context(session, user)`` identical to what
JWT-based authentication produces, so the CRUD code that receives it works
unchanged.

The resolved user is also stored on ``request.state.api_key_user``
so that shared dependencies like ``has_permission`` can resolve the
user without triggering the JWT dependency chain.
"""

from __future__ import annotations

import hashlib
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Final

import anyio
from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import Connection, event, inspect, or_, select, text, update
from sqlalchemy.ext.asyncio import async_session

from kwik.crud import Context, UserCtx
from kwik.database import KwikAsyncSession, after_commit
from kwik.logging import logger
from kwik.models.api_key import ApiKey

from .session import Session  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy import Engine, orm

LAST_USED_INTERVAL: Final[timedelta] = timedelta(minutes=1)
"""How old ``ApiKey.last_used_at`` becomes before a request writes it again."""


_LOCK_TIMEOUT = text("SET LOCAL lock_timeout = '100ms'")
"""
How long the write of a use waits for a lock of the table, such as that of a migration or of the creation of an index.

The client gets its answer after the write, and the time is not worth more than that: the next request writes it. On an
engine in ``AUTOCOMMIT`` the setting has no effect, and the write waits until the lock is free.
"""

_POOL_TIMEOUT: Final[float] = 0.5
"""How many seconds the write of a use waits for a connection, whatever the pool allows: the client waits too."""

_USE_KEY = "kwik_api_key_use"


@dataclass(slots=True)
class _Use:
    """The use of a key, to be written once the transaction in which a session has read the key has committed."""

    transaction: orm.SessionTransaction
    key_id: int
    key_hash: str
    used_at: datetime
    # Those of the connections that the transaction had, such as the name of a schema. None until it has committed.
    options: dict[Engine, Mapping[str, object]] | None = None


def _connect(engine: Engine) -> Connection:
    """Take a connection from the pool, or give up soon."""
    with anyio.move_on_after(_POOL_TIMEOUT):  # noqa: ASYNC100 - the pool awaits a connection in it
        return engine.connect()
    msg = f"no database connection within {_POOL_TIMEOUT} seconds"
    raise TimeoutError(msg)


def _write_use(session: orm.Session, use: _Use) -> None:
    """
    Write when a key was used, in a short transaction of its own that waits for no other request.

    Requests with one key come at the same time. If each wrote the time in its own transaction, they would run one after
    the other. So a row that another transaction holds is left as it is, and so is a time that another request has
    written meanwhile. The hash names the row, and not the id, which another database or schema can have too.

    The connection is one of the engine to which `session` sends its updates.
    """
    is_old = or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at <= use.used_at - LAST_USED_INTERVAL)
    # The lock that an update needs: it lets others insert rows that refer to the key.
    free = (
        select(ApiKey.id)
        .where(ApiKey.key_hash == use.key_hash, is_old)
        .with_for_update(skip_locked=True, key_share=True)
    )
    statement = update(ApiKey).where(ApiKey.id == free.scalar_subquery()).values(last_used_at=use.used_at)
    # As SQLAlchemy asks for it, since an application can have a method of its own there.
    bind = session.get_bind(mapper=inspect(ApiKey), clause=statement)
    with nullcontext(bind) if isinstance(bind, Connection) else _connect(bind) as connection:
        if connection is not bind:
            connection.execution_options(**(use.options or {}).get(bind, session.execution_options))
        if connection.in_transaction():
            # That of a test, or of whoever made the session. The timeout would last until its end, so there is none.
            with connection.begin_nested():
                connection.execute(statement)
        else:
            with connection.begin():
                connection.execute(_LOCK_TIMEOUT)
                connection.execute(statement)


def _try_to_write_use(session: orm.Session, use: _Use) -> None:
    """Write a use after the commit of a request, which has succeeded: a failure is only logged, in one line."""
    try:
        with anyio.CancelScope(shield=True):  # noqa: ASYNC100 - the session awaits the statements in it
            _write_use(session, use)
    except Exception as error:  # noqa: BLE001 - the transaction has committed, so the request goes on
        reason = str(error).partition("\n")[0]
        logger.warning("The time of the last use of API key {} was not written: {}", use.key_id, reason)


def _use_at_commit(session: orm.Session) -> None:
    """
    Have the use written when the commit is over; a handler of the event ``after_commit``.

    For a session of kwik that is a callback of `kwik.database.after_commit`. Registered here, it runs with this commit
    and after those of the endpoint, so whoever cancels the request during the write finds all else done.
    """
    use = session.info.get(_USE_KEY)
    # The release of a savepoint is no commit, and after a rollback the session has another transaction.
    if use is None or session.in_nested_transaction() or session.get_transaction() is not use.transaction:
        return
    use.options = {connection.engine: connection.get_execution_options() for connection in use.transaction.connections}
    proxy = async_session(session)
    if isinstance(proxy, KwikAsyncSession):
        session.info[_USE_KEY] = None
        after_commit(proxy, proxy.run_sync, _try_to_write_use, use)


def _use_at_end(session: orm.Session, transaction: orm.SessionTransaction) -> None:
    """Write the use for a session that has no callbacks, if it has committed; for ``after_transaction_end``."""
    use = session.info.get(_USE_KEY)
    if use is None or transaction is not use.transaction:
        return
    session.info[_USE_KEY] = None
    if use.options is not None:
        _try_to_write_use(session, use)


def _record_use(session: orm.Session, key: ApiKey, used_at: datetime) -> None:
    """
    Have the time of a use written when the transaction in which `session` has read the key has committed.

    Each time that is after the transaction has given its connection back. So no request holds a connection while it
    waits for another, and it mostly gets the same one again. Events of SQLAlchemy say when, since a session that an
    application gives its requests can be a plain ``AsyncSession``.
    """
    if _USE_KEY not in session.info:
        event.listen(session, "after_commit", _use_at_commit)
        event.listen(session, "after_transaction_end", _use_at_end)
    session.info[_USE_KEY] = _Use(session.get_transaction(), key.id, key.key_hash, used_at)


async def _verify_api_key(
    *,
    request: Request,
    x_api_key: Annotated[str | None, Header()] = None,
    session: Session,
) -> UserCtx:
    """
    Validate an API key from the ``X-API-Key`` request header.

    Performs the following checks in order:

    1. Header is present.
    2. Key hash matches a row in ``api_keys``.
    3. Key is not revoked (``revoked_at`` is null).
    4. Key is not expired (``expires_at`` is null or in the future).
    5. Linked user is active.

    On success, stores the resolved user on ``request.state.api_key_user``,
    and returns a ``Context(session, user)`` for the CRUD services the endpoint
    calls. When ``last_used_at`` is older than ``LAST_USED_INTERVAL``, it is
    written once the request has committed, so no lock is held while the
    endpoint runs; a request that fails does not write it.

    Args:
        request: The incoming HTTP request (used to store resolved user).
        x_api_key: Value of the ``X-API-Key`` HTTP header.
        session: Database session injected by FastAPI.

    Returns:
        Authenticated user context.

    Raises:
        HTTPException: 401 Unauthorized if any validation check fails.

    """
    if x_api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key",
        )

    key_hash = hashlib.sha256(x_api_key.encode()).hexdigest()

    api_key = (await session.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))).scalar_one_or_none()

    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key",
        )

    if api_key.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key has been revoked",
        )

    now = datetime.now(UTC)
    if api_key.expires_at is not None and api_key.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key has expired",
        )

    # The query for the key has loaded its user, or none if the application leaves that user out of all queries.
    user = api_key.user
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key owner is inactive",
        )

    if api_key.last_used_at is None or api_key.last_used_at <= now - LAST_USED_INTERVAL:
        _record_use(session.sync_session, api_key, now)

    # Store user on request state so has_permission can resolve it
    # without triggering the JWT dependency chain.
    request.state.api_key_user = user

    return Context(session=session, user=user)


verify_api_key = _verify_api_key

ApiKeyContext = Annotated[UserCtx, Depends(_verify_api_key)]


__all__ = ["ApiKeyContext", "verify_api_key"]
