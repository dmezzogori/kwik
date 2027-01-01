"""The auth session record, the store protocol an application implements to persist it, and the store lookup."""

import inspect
from typing import TYPE_CHECKING, Protocol
from weakref import WeakSet

from kwik._callables import (
    describe_callable,
    is_async_generator_callable,
    is_coroutine_callable,
    is_generator_callable,
)

# The record lives in a module of its own; it stays importable from here.
from kwik.auth._records import AuthSession
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from fastapi import FastAPI
    from fastapi.requests import HTTPConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from starlette.datastructures import State

    from kwik.settings import BaseKwikSettings

__all__ = ["AuthSession", "AuthSessionStore", "store_for"]


class AuthSessionStore(Protocol):
    """
    What an application persists for auth sessions.

    Every method is a coroutine and every datetime is tz-aware UTC. ``get`` runs on every
    authenticated request, so it should be a primary-key lookup.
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

        A store that limits the age of a session gives the record a nearer ``expires_at``. When the limit has passed
        already, it returns the record all the same, and kwik refuses the refresh: None would say that the token was
        used before, and kwik would take it for a stolen one.
        """

    async def revoke(self, session_id: str, *, at: datetime) -> Sequence[str] | None:
        """
        Set ``revoked_at`` on the session and on every session whose ``parent_session_id`` is it.

        Return the ids of the sessions that this call has ended, or None from a store that does not say. One that was
        revoked before, or that had expired at ``at``, had ended before.
        """

    async def revoke_user(
        self, user_id: int, *, at: datetime, except_session_id: str | None = None
    ) -> Sequence[str] | None:
        """
        Set ``revoked_at`` on every session the user signed in to, except ``except_session_id``.

        Those are the sessions whose ``user_id`` is ``user_id`` and whose ``impersonator_user_id`` is null, and with
        them the impersonation sessions opened from them. kwik calls it when a password is changed or reset, and when
        the user is deactivated. Return what ``revoke`` does.
        """


# The classes of stores whose answer to a revocation was no collection of ids, each of which the log has named once.
_named_in_the_log: WeakSet[type] = WeakSet()


def _ids_of(ended: object, store: AuthSessionStore) -> tuple[str, ...] | None:
    """
    Return the ids of the sessions that `store` says it has `ended`, or None when it does not say.

    Up to 2.5 nobody has read what ``revoke`` returns, so a store may return anything there, as the number of its rows.
    """
    if ended is None:
        return None
    if isinstance(ended, list | tuple | set | frozenset) and all(isinstance(each, str) for each in ended):
        return tuple(ended)
    if type(store) not in _named_in_the_log:
        _named_in_the_log.add(type(store))
        logger.warning(
            "{} has returned {} for the sessions that it has ended, and not their ids: the sessions have ended, "
            "and kwik cannot say which. Let revoke and revoke_user return a list of strings, or None",
            describe_callable(type(store)),
            type(ended).__name__,
        )
    return None


# The methods a store must have: those the protocol declares.
_STORE_METHODS = ("create", "get", "update", "rotate", "revoke", "revoke_user")

# What a factory gives instead of a store when it is written as another kind of function, and what gives it away.
_COROUTINE = "a coroutine, as an async def function does"
_GENERATOR = "a generator, as a function that yields the store does"
_ASYNC_GENERATOR = "an async generator, as an async def function that yields the store does"
_NOTHING = "None, as a function without a return statement does"


def _factory_error(factory: Callable[..., object], returned: str) -> TypeError:
    """Return the error that refuses `factory`, which returns what `returned` describes instead of a store."""
    return TypeError(
        "auth_session_store_factory must be a plain function that returns the store, "
        f"and {describe_callable(factory)} returns {returned}"
    )


def _check_store_factory(factory: Callable[..., object]) -> None:
    """
    Refuse a store factory that by its kind of function cannot return a store, without calling it.

    Raises:
        TypeError: If the factory is a coroutine function, a generator function or an async generator function.

    """
    if is_coroutine_callable(factory):
        raise _factory_error(factory, _COROUTINE)
    if is_generator_callable(factory):
        raise _factory_error(factory, _GENERATOR)
    if is_async_generator_callable(factory):
        raise _factory_error(factory, _ASYNC_GENERATOR)


def _protocol_problem(candidate: object, *, protocol: type, methods: tuple[str, ...], kind: str) -> str | None:
    """
    Describe what keeps `candidate` from being a `kind` with the `methods` of `protocol`, or return None.

    A class needs to be called first, and every method must be a coroutine function: a sync one would fail only when its
    result is awaited, at the first login. The wrapper that a decorator makes of a coroutine function with
    ``functools.wraps`` counts as one.

    A method that the candidate only inherits from the protocol is missing too: that one does nothing. One that the
    object itself has, in place of the inherited one, counts.
    """
    if inspect.isclass(candidate):
        return f"the class {describe_callable(candidate)} itself"
    name = describe_callable(type(candidate))
    missing = [
        method
        for method in methods
        if not callable(getattr(candidate, method, None))
        or getattr(getattr(candidate, method), "__func__", None) is getattr(protocol, method)
    ]
    if missing:
        return f"{name}, which lacks the {kind} methods {', '.join(missing)}"
    sync = [
        method
        for method in methods
        if not is_coroutine_callable(found := getattr(candidate, method))
        and not is_coroutine_callable(inspect.unwrap(found))
    ]
    if sync:
        return f"{name}, whose methods {', '.join(sync)} are not coroutine functions"
    return None


def _refuse(argument: str, *, kind: str, problem: str | None) -> None:
    """Raise `TypeError` for an `argument` that is to be a `kind` and has a `problem`."""
    if problem is not None:
        msg = f"{argument} must be a {kind} whose methods are coroutine functions (async def), not {problem}"
        raise TypeError(msg)


def _store_problem(candidate: object) -> str | None:
    """Describe what keeps `candidate` from being a store, or return None when nothing does."""
    return _protocol_problem(candidate, protocol=AuthSessionStore, methods=_STORE_METHODS, kind="store")


def _check_store(store: object) -> None:
    """
    Refuse an object that cannot serve as the application's store.

    Raises:
        TypeError: If it is a class, lacks a method of ``AuthSessionStore``, or has one that is no coroutine function.

    """
    _refuse("auth_session_store", kind="store", problem=_store_problem(store))


def _describe_result(result: object, problem: str) -> str:
    """
    Describe what a factory returned instead of a store, where `problem` is what `_store_problem` says of it.

    A coroutine is closed.
    """
    if result is None:
        return _NOTHING
    if inspect.isclass(result):
        return f"{problem}: it forgot to call it"
    if inspect.iscoroutine(result):
        # Closed, so that it is not reported as never awaited.
        result.close()
        return _COROUTINE
    if inspect.isgenerator(result):
        return _GENERATOR
    if inspect.isasyncgen(result):
        return _ASYNC_GENERATOR
    return problem


def _application_store(
    state: State, *, request: HTTPConnection | None, session: AsyncSession, settings: BaseKwikSettings | None = None
) -> AuthSessionStore | None:
    """
    Return the store instance of a ``state``, else the store its factory builds, else None.

    The factory is called with ``request``, ``session`` and ``settings``. Without ``settings`` it gets
    ``state.settings``, which is read only when there is a factory.

    Only an application that configures neither has no store. Whatever a factory returns that is no store, as
    ``_store_problem`` tells, is refused, None included: taken for the absence of a store, it would let tokens pass
    without a check of their session, or a password reset leave the user's sessions active.

    Raises:
        TypeError: If the factory returns anything that is no store.

    """
    store: AuthSessionStore | None = getattr(state, "auth_session_store", None)
    if store is not None:
        return store
    factory = getattr(state, "auth_session_store_factory", None)
    if factory is None:
        return None
    built = factory(request, session, state.settings if settings is None else settings)
    problem = _store_problem(built)
    if problem is not None:
        raise _factory_error(factory, _describe_result(built, problem))
    return built


def store_for(app: FastAPI, session: AsyncSession) -> AuthSessionStore | None:
    """
    Return the auth session store of ``app`` for code that runs outside a request.

    The store instance in ``app.state.auth_session_store`` wins. Otherwise the factory in
    ``app.state.auth_session_store_factory`` builds one, called with no request, ``session``
    and ``app.state.settings``, so a store bound to the caller's database session works here as
    it does in a request. Without either, the application has no store and this returns None.

    Raises:
        TypeError: If the factory returns anything that is no store, None included: it must be a plain function that
            returns an instance with every method of ``AuthSessionStore``, all of them coroutine functions.

    """
    return _application_store(app.state, request=None, session=session)
