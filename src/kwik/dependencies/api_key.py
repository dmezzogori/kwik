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
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Final

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import or_, select, update

from kwik.crud import Context, UserCtx
from kwik.database import after_commit, async_session_scope
from kwik.models.api_key import ApiKey

from .session import Session  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession

LAST_USED_INTERVAL: Final[timedelta] = timedelta(minutes=1)
"""How old ``ApiKey.last_used_at`` becomes before a request writes it again."""


async def _record_use(sessions: Callable[[], AsyncSession], key_id: int, used_at: datetime) -> None:
    """
    Write when a key was used, in a short transaction of its own that waits for nobody.

    Requests with one key come at the same time. If each wrote the time in its own transaction, they would run one after
    the other, each with a connection of the pool. So a row that another transaction holds is left as it is, and so is
    a time that another request has written meanwhile.
    """
    is_old = or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at <= used_at - LAST_USED_INTERVAL)
    # The lock that an update needs: it lets others insert rows that refer to the key.
    free = select(ApiKey.id).where(ApiKey.id == key_id, is_old).with_for_update(skip_locked=True, key_share=True)
    async with async_session_scope(session=sessions(), commit=True) as session:
        await session.execute(
            update(ApiKey).where(ApiKey.id == free.scalar_subquery()).values(last_used_at=used_at),
            execution_options={"synchronize_session": False},
        )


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

    # The query for the key has loaded its user.
    user = api_key.user
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key owner is inactive",
        )

    if api_key.last_used_at is None or api_key.last_used_at <= now - LAST_USED_INTERVAL:
        after_commit(session, _record_use, request.app.state.SessionLocal, api_key.id, now)

    # Store user on request state so has_permission can resolve it
    # without triggering the JWT dependency chain.
    request.state.api_key_user = user

    return Context(session=session, user=user)


verify_api_key = _verify_api_key

ApiKeyContext = Annotated[UserCtx, Depends(_verify_api_key)]


__all__ = ["ApiKeyContext", "verify_api_key"]
