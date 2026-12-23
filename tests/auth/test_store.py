"""Tests for the AuthSession record, the in-memory session store and the store lookup."""

from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial, wraps
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, FastAPI

from kwik.applications import Kwik
from kwik.auth import AuthSession, AuthSessionStore, InMemoryAuthSessionStore, revoke_user_sessions, store_for
from kwik.auth.store import _STORE_METHODS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from fastapi import Request

    from kwik.settings import BaseKwikSettings

NOW = datetime(2026, 1, 1, tzinfo=UTC)
EXPIRES = NOW + timedelta(days=30)
LATER = NOW + timedelta(hours=1)
ONE_SECOND = timedelta(seconds=1)
USER_ID = 7
ADMIN_ID = 1
OTHER_USER_ID = 8
# Stands in for the database session `store_for` hands to the factory; the factory only passes it on.
_SENTINEL_SESSION = object()


def _session(session_id: str = "s-1", **overrides: object) -> AuthSession:
    """Build a session record with fixed timestamps; keyword arguments override fields."""
    fields: dict[str, object] = {
        "id": session_id,
        "user_id": USER_ID,
        "created_at": NOW,
        "expires_at": EXPIRES,
        "refresh_token_id": "jti-1",
    }
    fields.update(overrides)
    return AuthSession(**fields)  # type: ignore[arg-type]


async def test_create_then_get_returns_equal_record() -> None:
    """A created record is returned by get with the same field values."""
    store = InMemoryAuthSessionStore()
    record = _session()
    await store.create(record)
    assert await store.get(record.id) == record


async def test_get_unknown_returns_none() -> None:
    """Get returns None for an id the store has never seen."""
    assert await InMemoryAuthSessionStore().get("missing") is None


async def test_update_replaces_record() -> None:
    """Update stores the new field values under the same id."""
    store = InMemoryAuthSessionStore()
    await store.create(_session())
    updated = _session(expires_at=LATER)
    await store.update(updated)
    assert await store.get(updated.id) == updated


async def test_revoke_sets_revoked_at_and_cascades_to_children() -> None:
    """Revoke marks the session and every session whose parent it is, and leaves others alone."""
    store = InMemoryAuthSessionStore()
    await store.create(_session("parent", user_id=ADMIN_ID))
    await store.create(_session("child", impersonator_user_id=ADMIN_ID, parent_session_id="parent"))
    await store.create(_session("unrelated"))

    await store.revoke("parent", at=LATER)

    assert (await store.get("parent")).revoked_at == LATER
    assert (await store.get("child")).revoked_at == LATER
    assert (await store.get("unrelated")).revoked_at is None


async def test_rotate_matches_expected_id_and_returns_new_record() -> None:
    """Rotate with the current token id moves it to previous and installs the new id and expiry."""
    store = InMemoryAuthSessionStore()
    await store.create(_session())
    new_expires = EXPIRES + timedelta(hours=1)

    rotated = await store.rotate(
        "s-1", expected_token_id="jti-1", new_token_id="jti-2", expires_at=new_expires, rotated_at=LATER
    )

    assert rotated is not None
    assert (rotated.refresh_token_id, rotated.previous_refresh_token_id) == ("jti-2", "jti-1")
    assert (rotated.expires_at, rotated.rotated_at) == (new_expires, LATER)
    assert await store.get("s-1") == rotated


async def test_rotate_with_stale_expected_id_returns_none_and_changes_nothing() -> None:
    """Rotate with a token id that is no longer current loses the compare-and-set."""
    store = InMemoryAuthSessionStore()
    original = _session(refresh_token_id="jti-2", previous_refresh_token_id="jti-1", rotated_at=NOW)
    await store.create(original)

    result = await store.rotate(
        "s-1", expected_token_id="jti-1", new_token_id="jti-3", expires_at=LATER, rotated_at=LATER
    )

    assert result is None
    assert await store.get("s-1") == original
    assert (
        await store.rotate("missing", expected_token_id="jti-1", new_token_id="x", expires_at=LATER, rotated_at=LATER)
        is None
    )


def test_is_active_false_when_revoked_or_expired() -> None:
    """A session is active only while it is unrevoked and its expiry is in the future."""
    record = _session()
    assert record.is_active(now=NOW)
    assert not record.is_active(now=EXPIRES)
    assert not record.is_active(now=EXPIRES + ONE_SECOND)
    assert not replace(record, revoked_at=NOW).is_active(now=NOW)


async def test_store_returns_copies() -> None:
    """Mutating a returned record does not change what the store holds."""
    store = InMemoryAuthSessionStore()
    record = _session()
    await store.create(record)
    fetched = await store.get(record.id)
    assert fetched is not None
    fetched.revoked_at = LATER
    record.revoked_at = LATER
    assert (await store.get(record.id)).revoked_at is None


async def test_revoke_user_revokes_own_sessions_and_their_children() -> None:
    """The user's sessions and the impersonation sessions opened from them are revoked."""
    store = InMemoryAuthSessionStore()
    await store.create(_session("own-1"))
    await store.create(_session("own-2"))
    await store.create(
        _session("child", user_id=OTHER_USER_ID, impersonator_user_id=USER_ID, parent_session_id="own-1")
    )

    await store.revoke_user(USER_ID, at=LATER)

    assert {(await store.get(key)).revoked_at for key in ("own-1", "own-2", "child")} == {LATER}


async def test_revoke_user_spares_the_excepted_session_and_other_users() -> None:
    """The excepted session, other users, and sessions impersonating the user stay active."""
    store = InMemoryAuthSessionStore()
    await store.create(_session("current"))
    await store.create(_session("elsewhere"))
    await store.create(_session("other-user", user_id=OTHER_USER_ID))
    await store.create(_session("admin-parent", user_id=ADMIN_ID))
    await store.create(_session("impersonated", impersonator_user_id=ADMIN_ID, parent_session_id="admin-parent"))

    await store.revoke_user(USER_ID, at=LATER, except_session_id="current")

    assert (await store.get("elsewhere")).revoked_at == LATER
    for key in ("current", "other-user", "admin-parent", "impersonated"):
        assert (await store.get(key)).revoked_at is None


def test_store_for_prefers_instance_then_factory(settings: BaseKwikSettings) -> None:
    """
    `store_for` returns the configured store, else one from the factory, else None.

    The factory gets no request, the session it was handed, and the application's settings, which are read only
    when there is a factory.
    """
    instance = InMemoryAuthSessionStore()
    built = InMemoryAuthSessionStore()
    calls: list[tuple[Request | None, object, BaseKwikSettings]] = []

    def factory(request: Request | None, session: object, factory_settings: BaseKwikSettings) -> object:
        calls.append((request, session, factory_settings))
        return built

    app = FastAPI()
    assert store_for(app, _SENTINEL_SESSION) is None  # type: ignore[arg-type]

    app.state.auth_session_store = None
    app.state.auth_session_store_factory = None
    assert store_for(app, _SENTINEL_SESSION) is None  # type: ignore[arg-type]

    app.state.settings = settings
    app.state.auth_session_store_factory = factory
    assert store_for(app, _SENTINEL_SESSION) is built  # type: ignore[arg-type]
    assert calls == [(None, _SENTINEL_SESSION, settings)]
    assert calls[0][1] is _SENTINEL_SESSION
    assert calls[0][2] is settings

    app.state.auth_session_store = instance
    assert store_for(app, _SENTINEL_SESSION) is instance  # type: ignore[arg-type]
    assert len(calls) == 1


def app_with_factory(settings: BaseKwikSettings, factory: Callable[..., object]) -> FastAPI:
    """Return an application whose state holds the settings and `factory`."""
    app = FastAPI()
    app.state.settings = settings
    app.state.auth_session_store_factory = factory
    return app


async def test_store_for_closes_the_coroutine_it_refuses(settings: BaseKwikSettings) -> None:
    """A coroutine is not a store: `store_for` closes it, so it is not reported as never awaited, and raises."""
    given: list[Coroutine[object, object, InMemoryAuthSessionStore]] = []

    async def build() -> InMemoryAuthSessionStore:
        return InMemoryAuthSessionStore()

    def coroutine_factory(*_: object) -> Awaitable[InMemoryAuthSessionStore]:
        given.append(build())
        return given[0]

    with pytest.raises(TypeError, match=r"\.coroutine_factory returns a coroutine, as an async def function does$"):
        store_for(app_with_factory(settings, coroutine_factory), _SENTINEL_SESSION)  # type: ignore[arg-type]

    assert inspect.getcoroutinestate(given[0]) == inspect.CORO_CLOSED


class _ReadOnlyStore:
    """A store with only some of the methods, and one of them not callable."""

    update = None

    async def create(self, session: AuthSession) -> None:
        """Store nothing."""

    async def get(self, session_id: str) -> AuthSession | None:
        """Return no session."""


class _OldStore(_ReadOnlyStore):
    """A store with every method of the protocol but `revoke_user`, which 1.18 could do without."""

    async def update(self, session: AuthSession) -> None:  # type: ignore[override]
        """Store nothing."""

    async def rotate(self, session_id: str, **_: object) -> AuthSession | None:
        """Rotate nothing."""

    async def revoke(self, session_id: str, *, at: datetime) -> None:
        """Revoke nothing."""


class _CompleteStore(_OldStore):
    """A store with every method of the protocol."""

    async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
        """Revoke nothing."""


class _DerivedStore(_OldStore, AuthSessionStore):
    """A store that derives from the protocol, and has `revoke_user` only from there."""


class _DelegatingStore(_DerivedStore):
    """A store that derives from the protocol, and whose instances have the `revoke_user` of another one."""

    def __init__(self) -> None:
        """Take the method of a store in memory."""
        self.revoke_user = partial(InMemoryAuthSessionStore().revoke_user)  # type: ignore[method-assign]


class _SyncStore(_CompleteStore):
    """A store of which only some methods are coroutine functions."""

    def get(self, session_id: str) -> AuthSession | None:  # type: ignore[override]
        """Return no session."""

    def revoke_user(  # type: ignore[override]
        self, user_id: int, *, at: datetime, except_session_id: str | None = None
    ) -> None:
        """Revoke nothing."""


@pytest.mark.parametrize(
    ("result", "returned"),
    [
        (_SyncStore(), f"{__name__}._SyncStore, whose methods get, revoke_user are not coroutine functions"),
        (
            _ReadOnlyStore(),
            f"{__name__}._ReadOnlyStore, which lacks the store methods update, rotate, revoke, revoke_user",
        ),
        (_OldStore(), f"{__name__}._OldStore, which lacks the store methods revoke_user"),
        (_DerivedStore(), f"{__name__}._DerivedStore, which lacks the store methods revoke_user"),
        ({}, "builtins.dict, which lacks the store methods create, rotate, revoke, revoke_user"),
        (False, "builtins.bool, which lacks the store methods create, get, update, rotate, revoke, revoke_user"),
        (None, "None, as a function without a return statement does"),
    ],
    ids=["sync-store", "partial-store", "old-store", "derived-store", "dict", "false", "none"],
)
def test_store_for_refuses_what_is_no_store(settings: BaseKwikSettings, result: object, returned: str) -> None:
    """The error names the factory, the type of what it returned, and the store methods that are missing or sync."""

    def factory(*_: object) -> object:
        return result

    with pytest.raises(TypeError, match=rf"<locals>\.factory returns {re.escape(returned)}$"):
        store_for(app_with_factory(settings, factory), _SENTINEL_SESSION)  # type: ignore[arg-type]


@pytest.mark.parametrize("store_class", [_CompleteStore, _ReadOnlyStore])
def test_store_for_refuses_a_store_class(settings: BaseKwikSettings, store_class: type) -> None:
    """A class has the methods of its instances, but it is no store: the error says that the factory did not call it."""

    def factory(*_: object) -> object:
        return store_class

    returned = f"the class {__name__}.{store_class.__name__} itself: it forgot to call it"
    with pytest.raises(TypeError, match=rf"<locals>\.factory returns {re.escape(returned)}$"):
        store_for(app_with_factory(settings, factory), _SENTINEL_SESSION)  # type: ignore[arg-type]


async def test_store_for_refuses_a_future(settings: BaseKwikSettings) -> None:
    """An awaitable that is not a coroutine has no store methods either."""
    future = asyncio.get_running_loop().create_future()

    with pytest.raises(TypeError, match=r"Future, which lacks the store methods .*, revoke, revoke_user$"):
        store_for(app_with_factory(settings, lambda *_: future), _SENTINEL_SESSION)  # type: ignore[arg-type]


@pytest.mark.parametrize("store_class", [_CompleteStore, _DelegatingStore])
def test_store_for_accepts_an_object_with_every_store_method(settings: BaseKwikSettings, store_class: type) -> None:
    """A store needs no base class, and a method may belong to the object alone."""
    store = store_class()

    assert store_for(app_with_factory(settings, lambda *_: store), _SENTINEL_SESSION) is store  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("store", "problem"),
    [
        (_SyncStore(), f"{__name__}._SyncStore, whose methods get, revoke_user are not coroutine functions"),
        (
            _ReadOnlyStore(),
            f"{__name__}._ReadOnlyStore, which lacks the store methods update, rotate, revoke, revoke_user",
        ),
        (_OldStore(), f"{__name__}._OldStore, which lacks the store methods revoke_user"),
        (_DerivedStore(), f"{__name__}._DerivedStore, which lacks the store methods revoke_user"),
        (_CompleteStore, f"the class {__name__}._CompleteStore itself"),
    ],
    ids=["sync-store", "partial-store", "old-store", "derived-store", "class"],
)
def test_application_refuses_what_is_no_store(settings: BaseKwikSettings, store: object, problem: str) -> None:
    """`Kwik` refuses at construction a store whose first use would fail, and says what is wrong with it."""
    message = f"auth_session_store must be a store whose methods are coroutine functions (async def), not {problem}"

    with pytest.raises(TypeError, match=f"^{re.escape(message)}$"):
        Kwik(settings=settings, api_router=APIRouter(), auth_session_store=store)  # type: ignore[arg-type]


def _logged[**P, T](method: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    """Wrap `method` in a sync function that returns what it returns, as many decorators do."""

    @wraps(method)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> Awaitable[T]:
        return method(*args, **kwargs)

    return wrapper


class _LoggedStore(_CompleteStore):
    """A store with decorated coroutine methods."""

    get = _logged(_CompleteStore.get)

    @_logged
    async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
        """Revoke nothing."""


async def test_a_store_method_may_be_decorated(settings: BaseKwikSettings) -> None:
    """The sync wrapper of a coroutine method, made with `functools.wraps`, gives a coroutine that kwik awaits."""
    store = _LoggedStore()

    app = Kwik(settings=settings, api_router=APIRouter(), auth_session_store=store).app  # type: ignore[arg-type]

    assert app.state.auth_session_store is store
    assert await revoke_user_sessions(user_id=USER_ID, store=store)


def test_required_store_methods_are_those_of_the_protocol() -> None:
    """The methods a factory's result must have are the ones `AuthSessionStore` declares."""
    declared = [name for name, member in vars(AuthSessionStore).items() if inspect.iscoroutinefunction(member)]

    assert list(_STORE_METHODS) == declared
