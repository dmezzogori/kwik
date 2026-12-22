"""The auth session record, the store protocol an application implements to persist it, and the store lookup."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Protocol

from kwik._callables import describe_callable

# The record lives in a module shared with the 1.x store; it stays importable from here.
from kwik.auth._records import AuthSession

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from fastapi import FastAPI, Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.settings import BaseKwikSettings

__all__ = ["AuthSession", "AuthSessionStore", "store_for"]


class AuthSessionStore(Protocol):
    """
    What an application persists for auth sessions.

    Every method is a coroutine and every datetime is tz-aware UTC. ``get`` runs on every
    authenticated request, so it should be a primary-key lookup.

    A store should also implement the optional coroutine method
    ``revoke_user(user_id, *, at, except_session_id=None)``: revoke every session the user
    signed in to (``user_id`` matches and ``impersonator_user_id`` is null) and the impersonation
    sessions opened from them, except ``except_session_id``. kwik calls it when a password is
    changed or reset; a store without it keeps those sessions alive and kwik logs a warning.
    It is not part of the protocol so that stores without it keep type-checking.
    """

    async def create(self, session: AuthSession) -> None:
        """Persist a new session record."""

    async def get(self, session_id: str) -> AuthSession | None:
        """Return the session record with ``session_id``, or None when there is none."""

    async def update(self, session: AuthSession) -> None:
        """
        Replace the stored record with ``session``.

        For application use (hard caps, revoke-on-deactivation); ``refresh_session`` never calls it.
        """

    async def rotate(
        self,
        session_id: str,
        *,
        expected_token_id: str,
        new_token_id: str,
        expires_at: datetime,
        rotated_at: datetime,
    ) -> AuthSession | None:
        """
        Install a new refresh token id as one compare-and-set, returning the updated record.

        Only when the record's ``refresh_token_id`` equals ``expected_token_id``, set
        ``previous_refresh_token_id=expected_token_id``, ``refresh_token_id=new_token_id``,
        ``expires_at`` and ``rotated_at``, and return the new record. Return None when another
        rotation won or the session does not exist. In SQL this is one
        ``UPDATE ... WHERE id = :id AND refresh_token_id = :expected RETURNING *``.
        """

    async def revoke(self, session_id: str, *, at: datetime) -> None:
        """Set ``revoked_at`` on the session and on every session whose ``parent_session_id`` is it."""


def _async_factory_error(factory: Callable[..., object]) -> TypeError:
    """Return the error that refuses a store factory whose result has to be awaited."""
    return TypeError(
        "auth_session_store_factory must be a plain function that returns the store, "
        f"and {describe_callable(factory)} returns an awaitable"
    )


def _application_store(
    app: FastAPI, *, request: Request | None, session: AsyncSession, settings: BaseKwikSettings | None = None
) -> AuthSessionStore | None:
    """
    Return the store instance of ``app``, else the store its factory builds, else None.

    The factory is called with ``request``, ``session`` and ``settings``. Without ``settings`` it gets
    ``app.state.settings``, which is read only when there is a factory.

    Raises:
        TypeError: If the factory returns an awaitable, as a coroutine function does. Taken for a store, it would fail
            the requests with a token, and leave a user's sessions active when a password reset revokes them.

    """
    store: AuthSessionStore | None = getattr(app.state, "auth_session_store", None)
    if store is not None:
        return store
    factory = getattr(app.state, "auth_session_store_factory", None)
    if factory is None:
        return None
    built = factory(request, session, app.state.settings if settings is None else settings)
    if inspect.isawaitable(built):
        if inspect.iscoroutine(built):
            built.close()
        raise _async_factory_error(factory)
    return built


def store_for(app: FastAPI, session: AsyncSession) -> AuthSessionStore | None:
    """
    Return the auth session store of ``app`` for code that runs outside a request.

    The store instance in ``app.state.auth_session_store`` wins. Otherwise the factory in
    ``app.state.auth_session_store_factory`` builds one, called with no request, ``session``
    and ``app.state.settings``, so a store bound to the caller's database session works here as
    it does in a request. Without either, the application has no store and this returns None.

    Raises:
        TypeError: If the factory returns an awaitable; it must be a plain function that returns the store.

    """
    return _application_store(app, request=None, session=session)
