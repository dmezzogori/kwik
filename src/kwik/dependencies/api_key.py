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

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Final

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import inspect, or_, select, update

from kwik._security_core import hash_api_key
from kwik._state import settings_if_any
from kwik.crud import Context, UserCtx, crud_api_keys, crud_users
from kwik.database import _audit_user_unless_it_raises, _commit_own_transaction, _session_itself
from kwik.models._registry import declared

from .session import Session  # noqa: TC001
from .token import _HttpRequest  # noqa: TC001

if TYPE_CHECKING:
    from sqlalchemy import Update

    from kwik.models import UserColumns

LAST_USED_INTERVAL: Final[timedelta] = timedelta(minutes=1)
"""How old ``ApiKey.last_used_at`` becomes before a request writes it again."""


def _write_of_use(key_id: int, now: datetime) -> Update:
    """
    Return the statement that writes when a key was used.

    Requests with one key come at the same time and must not wait for each other. So it leaves a row alone that another
    transaction holds, and a time that another request has written meanwhile.
    """
    is_old = or_(declared.ApiKey.last_used_at.is_(None), declared.ApiKey.last_used_at <= now - LAST_USED_INTERVAL)
    # The lock that an update needs: it lets others insert rows that refer to the key.
    free = (
        select(declared.ApiKey.id)
        .where(declared.ApiKey.id == key_id, is_old)
        .with_for_update(skip_locked=True, key_share=True)
    )
    # A use is no change of the key. An update sets a column that has an `onupdate` by itself, unless it gets a value.
    # Another time of the last change, as one that is computed, is left out: an update may not be able to set it.
    columns = inspect(declared.ApiKey).columns
    unchanged = {
        name: columns[name]
        for name in ("last_modification_time",)
        if getattr(columns.get(name), "onupdate", None) is not None
    }
    write = (
        update(declared.ApiKey)
        .where(declared.ApiKey.id == free.scalar_subquery())
        .values(last_used_at=now, **unchanged)
    )
    # A key that is loaded already stays as it is. SQLAlchemy could expire some of its values.
    return write.execution_options(synchronize_session=False)


async def _verify_api_key(
    *,
    request: _HttpRequest,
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
    5. Linked user is found by ``crud_users.get`` and active.
    6. ``crud_api_keys.check`` does not raise. What it raises is the answer.

    With ``RECORD_AUDIT_USER`` the user of the key is the audit user of the session from before ``check`` on. If this
    raises, the session says who writes as it did before.

    The user comes with the key, in one query. ``crud_users.get`` is asked for
    them as for a bearer token, so somebody whom a rule of the application
    hides there does not come in with a key either. It sends a query only when
    `crud_users` has ``select_options``: the user is read again with them, and
    nothing else that the session holds.

    On success, stores the resolved user on ``request.state.api_key_user``,
    and returns a ``Context(session, user)`` for the CRUD services the endpoint
    calls.

    The transaction that has read the key is committed, so the endpoint begins
    outside of one. When ``last_used_at`` is older than ``LAST_USED_INTERVAL``,
    it is written and committed before that too: a key that was accepted counts
    as used also if the endpoint fails. With ``REPEATABLE READ`` or
    ``SERIALIZABLE`` the write itself can fail the request, when another one
    has written the time at the same moment.

    A session that is in a transaction already, as after a dependency that
    queries before this one, is not committed: the time is written in that
    transaction and is lost if it rolls back. The row of the key stays locked
    until it ends, and an endpoint that changes this row after others can meet
    a deadlock with a request that has the same key.

    Args:
        request: The incoming HTTP request (used to store resolved user).
        x_api_key: Value of the ``X-API-Key`` HTTP header.
        session: Database session injected by FastAPI.

    Returns:
        Authenticated user context.

    Raises:
        HTTPException: 401 Unauthorized if any check but the last fails.

    """
    if x_api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key",
        )

    key_hash = hash_api_key(x_api_key)

    has_begun = _session_itself(session).in_transaction()
    api_key = (
        await session.execute(select(declared.ApiKey).where(declared.ApiKey.key_hash == key_hash))
    ).scalar_one_or_none()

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
    user: UserColumns | None = api_key.user
    if user is not None:
        # As for a bearer token, so that a rule of the application in `get` holds here too, and what its options load is
        # there. Without options this sends nothing, since the session has the user.
        user = await crud_users.get(entity_id=user.id, context=Context(session=session, user=None))
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key owner is inactive",
        )

    # An application may call this itself, without the settings of kwik.
    records = getattr(settings_if_any(request), "RECORD_AUDIT_USER", False)
    # Before `check`, so that what it writes is written by the owner of the key. An error takes that back.
    with _audit_user_unless_it_raises(session, user.id) if records else nullcontext():
        # What the application asks of a key. Before anything of kwik is written: a refused key does not count as used.
        await crud_api_keys.check(api_key, request)

        # Whether the time is due or not, so that an endpoint always begins in the same state. And before the write,
        # since a session may send that to another engine: no request holds one connection while it waits for another.
        if not has_begun:
            await _commit_own_transaction(session)
        if api_key.last_used_at is None or api_key.last_used_at <= now - LAST_USED_INTERVAL:
            await session.execute(_write_of_use(api_key.id, now))
            if not has_begun:
                await _commit_own_transaction(session)

    # Store user on request state so has_permission can resolve it
    # without triggering the JWT dependency chain.
    request.state.api_key_user = user

    return Context(session=session, user=user)


verify_api_key = _verify_api_key

ApiKeyContext = Annotated[UserCtx, Depends(_verify_api_key)]


__all__ = ["ApiKeyContext", "verify_api_key"]
