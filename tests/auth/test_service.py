"""Tests for the auth session service: open, refresh with rotation and reuse detection, revoke."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from kwik.auth import (
    AuthSession,
    InMemoryAuthSessionStore,
    issue_session,
    open_session,
    refresh_session,
    require_active_session,
    revoke_session,
    revoke_user_sessions,
    rotate_session,
)
from kwik.crud import Context, crud_users
from kwik.exceptions import (
    AuthSessionsNotConfiguredError,
    InvalidBearerTokenError,
    MissingBearerTokenError,
    RefreshTokenReusedError,
    SessionRevokedError,
    kwik_exception_handler,
)
from kwik.schemas import TokenPayload
from kwik.security import SECONDS_PER_MINUTE, decode_token

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from kwik.models import User
    from kwik.schemas import Token
    from kwik.settings import BaseKwikSettings

USER_ID = 7
ADMIN_ID = 1
ONE_SECOND = timedelta(seconds=1)
ONE_HOUR = timedelta(hours=1)
ROTATIONS = 3
# A refresh reads the accounts of the session with it: `users` stands for them, and the tests of an impersonation
# replace its check too.
CONTEXT = Context(session=AsyncSession(), user=None)


@pytest.fixture(autouse=True)
def users(monkeypatch: pytest.MonkeyPatch) -> set[int]:
    """Return the ids of the accounts that the service finds, without a database: those of the tests at first."""
    ids = {USER_ID, ADMIN_ID}

    async def get(*, entity_id: int, context: object) -> SimpleNamespace | None:  # noqa: ARG001
        return SimpleNamespace(id=entity_id, is_active=True) if entity_id in ids else None

    monkeypatch.setattr(crud_users, "get", get)
    return ids


def _grace(settings: BaseKwikSettings) -> timedelta:
    """Return the refresh reuse grace window configured in ``settings``."""
    return timedelta(seconds=settings.REFRESH_REUSE_GRACE_SECONDS)


@contextmanager
def _plain_refusal() -> Iterator[None]:
    """Expect an InvalidBearerTokenError that is not a SessionRevokedError: a refusal that revoked nothing."""
    with pytest.raises(InvalidBearerTokenError) as refused:
        yield
    assert not isinstance(refused.value, SessionRevokedError)


def _sid(token: Token, settings: BaseKwikSettings) -> str:
    """Return the session id carried by the access token of ``token``."""
    sid = decode_token(token=token.access_token, settings=settings).sid
    assert sid is not None
    return sid


async def _record(store: InMemoryAuthSessionStore, sid: str) -> AuthSession:
    """Return the stored record for ``sid``, failing the test when it is missing."""
    record = await store.get(sid)
    assert record is not None
    return record


class RacingStore(InMemoryAuthSessionStore):
    """
    A store whose first rotate loses, as if a concurrent request had rotated first.

    It delegates every call to an inner in-memory store. On the first :meth:`rotate` it runs
    ``other_request`` (the concurrent tab, refreshing through the inner store) and returns None
    without writing, as a compare-and-set that lost the race would.
    """

    def __init__(self, inner: InMemoryAuthSessionStore, other_request: Callable[[], Awaitable[object]]) -> None:
        """Wrap ``inner``; ``other_request`` runs once, inside the first rotate."""
        self.inner = inner
        self.other_request = other_request
        self.lost_once = False

    async def create(self, session: AuthSession) -> None:
        """Delegate to the inner store."""
        await self.inner.create(session)

    async def get(self, session_id: str) -> AuthSession | None:
        """Delegate to the inner store."""
        return await self.inner.get(session_id)

    async def update(self, session: AuthSession) -> None:
        """Delegate to the inner store."""
        await self.inner.update(session)

    async def rotate(
        self,
        session_id: str,
        *,
        expected_token_id: str,
        new_token_id: str,
        expires_at: datetime,
        rotated_at: datetime,
    ) -> AuthSession | None:
        """Lose the first compare-and-set to ``other_request``; delegate afterwards."""
        if not self.lost_once:
            self.lost_once = True
            await self.other_request()
            return None
        return await self.inner.rotate(
            session_id,
            expected_token_id=expected_token_id,
            new_token_id=new_token_id,
            expires_at=expires_at,
            rotated_at=rotated_at,
        )

    async def revoke(self, session_id: str, *, at: datetime) -> None:
        """Delegate to the inner store."""
        await self.inner.revoke(session_id, at=at)


async def test_open_session_persists_record_and_returns_pair(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """Opening a session stores its record and returns matching access and refresh tokens."""
    token = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    access = decode_token(token=token.access_token, settings=settings)
    refresh = decode_token(token=token.refresh_token, settings=settings, token_type="refresh")
    record = await _record(store, access.sid)
    assert (record.user_id, record.refresh_token_id, record.created_at) == (USER_ID, refresh.jti, now)
    assert record.expires_at == now + timedelta(minutes=settings.REFRESH_TOKEN_EXPIRE_MINUTES)
    assert (record.impersonator_user_id, record.parent_session_id, record.revoked_at) == (None, None, None)
    assert (access.sub, access.typ, access.kwik_impersonate) == (USER_ID, "access", "")
    assert (refresh.sub, refresh.sid) == (USER_ID, access.sid)
    assert token.expires_in == settings.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES * SECONDS_PER_MINUTE


async def test_open_session_issues_distinct_ids(settings: BaseKwikSettings, store: InMemoryAuthSessionStore) -> None:
    """Two sessions for the same user get different session and refresh token ids."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store)
    second = await open_session(user_id=USER_ID, settings=settings, store=store)
    assert _sid(first, settings) != _sid(second, settings)
    assert first.refresh_token != second.refresh_token


async def test_open_impersonation_session_records_both_users(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """An impersonation session records the impersonator and the parent session."""
    parent = await open_session(user_id=ADMIN_ID, settings=settings, store=store, now=now)
    parent_sid = _sid(parent, settings)
    child = await open_session(
        user_id=USER_ID,
        impersonator_user_id=ADMIN_ID,
        parent_session_id=parent_sid,
        settings=settings,
        store=store,
        now=now,
    )
    payload = decode_token(token=child.access_token, settings=settings)
    assert (payload.sub, payload.kwik_impersonate) == (USER_ID, str(ADMIN_ID))
    record = await _record(store, payload.sid)
    assert (record.impersonator_user_id, record.parent_session_id) == (ADMIN_ID, parent_sid)


async def test_open_impersonation_requires_parent(settings: BaseKwikSettings, store: InMemoryAuthSessionStore) -> None:
    """An impersonator without a parent session is a programming error."""
    with pytest.raises(ValueError, match="parent_session_id"):
        await open_session(user_id=USER_ID, impersonator_user_id=ADMIN_ID, settings=settings, store=store)


async def test_open_session_that_continues_another_keeps_its_age_and_expires_no_later(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A session that goes on from another is as old as that one, and the earlier of the two expiries is its own."""
    lifetime = timedelta(minutes=settings.REFRESH_TOKEN_EXPIRE_MINUTES)
    token = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    short = await _record(store, _sid(token, settings))
    long = replace(short, expires_at=now + lifetime * 2)
    later = now + ONE_HOUR

    for continued, expiry in ((short, short.expires_at), (long, later + lifetime)):
        token = await open_session(user_id=USER_ID, settings=settings, store=store, continues=continued, now=later)
        record = await _record(store, _sid(token, settings))
        assert (record.created_at, record.expires_at) == (now, expiry)


async def test_refresh_rotates_and_extends(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """Refreshing installs a new refresh token id, remembers the old one and moves the expiry."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    later = now + ONE_HOUR
    second = await refresh_session(
        refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT, now=later
    )
    old = decode_token(token=first.refresh_token, settings=settings, token_type="refresh")
    new = decode_token(token=second.refresh_token, settings=settings, token_type="refresh")
    record = await _record(store, old.sid)
    assert new.sid == old.sid
    assert new.jti != old.jti
    assert (record.refresh_token_id, record.previous_refresh_token_id, record.rotated_at) == (new.jti, old.jti, later)
    assert record.expires_at == later + timedelta(minutes=settings.REFRESH_TOKEN_EXPIRE_MINUTES)
    assert _sid(second, settings) == old.sid
    assert second.expires_in == settings.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES * SECONDS_PER_MINUTE


async def test_refresh_stores_whole_second_expiry(settings: BaseKwikSettings, store: InMemoryAuthSessionStore) -> None:
    """The stored expiry has no microseconds, so it equals the refresh token's exp claim."""
    first = await open_session(
        user_id=USER_ID, settings=settings, store=store, now=datetime.now(UTC).replace(microsecond=1)
    )
    await refresh_session(refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT)
    record = await _record(store, _sid(first, settings))
    assert record.expires_at.microsecond == 0


@pytest.mark.usefixtures("users")
async def test_refresh_keeps_impersonation_claim(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refreshed impersonation session still names the impersonator in the access token."""
    parent = await open_session(user_id=ADMIN_ID, settings=settings, store=store, now=now)
    child = await open_session(
        user_id=USER_ID,
        impersonator_user_id=ADMIN_ID,
        parent_session_id=_sid(parent, settings),
        settings=settings,
        store=store,
        now=now,
    )
    monkeypatch.setattr("kwik.auth.service.impersonation_may_go_on", AsyncMock(return_value=True))
    refreshed = await refresh_session(
        refresh_token=child.refresh_token, settings=settings, store=store, context=CONTEXT, now=now + ONE_SECOND
    )
    payload = decode_token(token=refreshed.access_token, settings=settings)
    assert (payload.sub, payload.kwik_impersonate) == (USER_ID, str(ADMIN_ID))


async def test_refresh_within_grace_returns_identical_successor(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """The previous refresh token presented inside the grace window yields the same successor."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    second = await refresh_session(
        refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT, now=now + ONE_SECOND
    )
    again = await refresh_session(
        refresh_token=first.refresh_token,
        settings=settings,
        store=store,
        context=CONTEXT,
        now=now + ONE_SECOND + _grace(settings),
    )
    sid = _sid(second, settings)
    assert again.refresh_token == second.refresh_token
    assert _sid(again, settings) == sid
    assert (await _record(store, sid)).revoked_at is None


async def test_refresh_previous_after_grace_revokes_session(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """The previous refresh token presented after the grace window revokes the whole session."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    second = await refresh_session(
        refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT, now=now + ONE_SECOND
    )
    sid = _sid(second, settings)
    late = now + ONE_SECOND + _grace(settings) + ONE_SECOND
    with pytest.raises(RefreshTokenReusedError) as reused:
        await refresh_session(
            refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT, now=late
        )
    assert reused.value.detail == "Refresh token reused; session revoked"
    assert reused.value.record is not None
    assert reused.value.record.id == sid
    assert (await _record(store, sid)).revoked_at == late
    with _plain_refusal():  # the successor is dead too
        await refresh_session(
            refresh_token=second.refresh_token, settings=settings, store=store, context=CONTEXT, now=late + ONE_SECOND
        )


async def test_refresh_unknown_generation_revokes_session(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A refresh token older than the previous generation is reuse, even inside the grace window."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    current = first
    for _ in range(ROTATIONS):
        current = await refresh_session(
            refresh_token=current.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
        )
    with pytest.raises(SessionRevokedError) as reused:
        await refresh_session(
            refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
        )
    assert reused.value.detail == "Refresh token reused; session revoked"
    assert (await _record(store, _sid(first, settings))).revoked_at == now
    with _plain_refusal():
        await refresh_session(
            refresh_token=current.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
        )


async def test_an_issued_and_a_rotated_session_come_with_their_record(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """The record is the one that the store has, and the tokens are those of the functions without it."""
    issued = await issue_session(user_id=USER_ID, settings=settings, store=store, now=now)
    assert issued.record == await _record(store, _sid(issued.token, settings))

    later = now + ONE_SECOND
    rotated = await rotate_session(
        refresh_token=issued.token.refresh_token, settings=settings, store=store, context=CONTEXT, now=later
    )

    assert rotated.record == await _record(store, issued.record.id)
    assert rotated.record.rotated_at == later
    again = await refresh_session(
        refresh_token=issued.token.refresh_token, settings=settings, store=store, context=CONTEXT, now=later
    )
    assert again.refresh_token == rotated.token.refresh_token


async def test_what_the_error_of_a_revoked_session_knows_stays_in_the_application(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """The record and the ids are on the error, and neither in its text nor in the response."""
    record = (await issue_session(user_id=USER_ID, settings=settings, store=store, now=now)).record

    for error in (SessionRevokedError, RefreshTokenReusedError):
        with_record, without = error(record=record, ended_session_ids=(record.id,)), error()
        assert (with_record.record, without.record) == (record, None)
        assert (with_record.ended_session_ids, without.ended_session_ids) == ((record.id,), ())
        assert str(with_record) == str(without) == without.detail
        assert repr(with_record) == repr(without)
        assert vars(with_record.http_exc) == vars(without.http_exc)


async def test_refresh_without_the_account_revokes_the_session(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, users: set[int], now: datetime
) -> None:
    """The session of a user who has been deleted ends at its next refresh."""
    token = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    users.discard(USER_ID)

    with pytest.raises(SessionRevokedError):
        await refresh_session(
            refresh_token=token.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
        )

    assert (await _record(store, _sid(token, settings))).revoked_at == now


async def test_refresh_revoked_session_refused(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A revoked session cannot be refreshed, and the refusal changes nothing."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    sid = _sid(first, settings)
    await revoke_session(session_id=sid, store=store, now=now)
    before = await _record(store, sid)
    assert before.revoked_at == now
    with _plain_refusal():
        await refresh_session(
            refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT, now=now + ONE_SECOND
        )
    assert await _record(store, sid) == before


async def _impersonation(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime, *, parent_sid: str | None = None
) -> tuple[str, Token]:
    """Open an impersonation session under ``parent_sid`` (a fresh admin session when None); return both."""
    if parent_sid is None:
        parent_sid = _sid(await open_session(user_id=ADMIN_ID, settings=settings, store=store, now=now), settings)
    child = await open_session(
        user_id=USER_ID,
        impersonator_user_id=ADMIN_ID,
        parent_session_id=parent_sid,
        settings=settings,
        store=store,
        now=now,
    )
    return parent_sid, child


async def test_refresh_child_refused_when_parent_revoked_without_cascade(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A parent revoked by a plain update (no cascade) refuses the child's refresh and revokes the child."""
    parent_sid, child = await _impersonation(settings, store, now)
    await store.update(replace(await _record(store, parent_sid), revoked_at=now))
    later = now + ONE_SECOND
    with pytest.raises(SessionRevokedError) as revoked:
        await refresh_session(
            refresh_token=child.refresh_token, settings=settings, store=store, context=CONTEXT, now=later
        )
    assert revoked.value.detail == "Invalid or expired token"
    assert (await _record(store, _sid(child, settings))).revoked_at == later


@pytest.mark.usefixtures("users")
async def test_refresh_of_an_impersonation_that_may_not_go_on_revokes_it(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the check of the accounts refuses is revoked; the session of the impersonator goes on, without a check."""
    asked: list[tuple[int, int]] = []

    async def refuse(*, impersonator: User, target: User, settings: object, context: object) -> bool:  # noqa: ARG001
        asked.append((impersonator.id, target.id))
        return False

    monkeypatch.setattr("kwik.auth.service.impersonation_may_go_on", refuse)
    own = await open_session(user_id=ADMIN_ID, settings=settings, store=store, now=now)
    _, child = await _impersonation(settings, store, now, parent_sid=_sid(own, settings))

    with pytest.raises(SessionRevokedError):
        await refresh_session(
            refresh_token=child.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
        )
    await refresh_session(refresh_token=own.refresh_token, settings=settings, store=store, context=CONTEXT, now=now)

    assert asked == [(ADMIN_ID, USER_ID)]
    assert (await _record(store, _sid(child, settings))).revoked_at == now
    assert (await _record(store, _sid(own, settings))).revoked_at is None


@pytest.mark.parametrize("deleted", [USER_ID, ADMIN_ID])
async def test_refresh_of_an_impersonation_without_one_of_its_accounts_revokes_it(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime, users: set[int], deleted: int
) -> None:
    """Neither a user who is gone can be impersonated, nor does somebody who is gone impersonate."""
    users.remove(deleted)
    _, child = await _impersonation(settings, store, now)

    with pytest.raises(SessionRevokedError):
        await refresh_session(
            refresh_token=child.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
        )

    assert (await _record(store, _sid(child, settings))).revoked_at == now


async def test_refresh_child_refused_when_parent_expired(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A child cannot outlive an expired parent by refreshing itself."""
    parent_sid, child = await _impersonation(settings, store, now)
    await store.update(replace(await _record(store, parent_sid), expires_at=now + ONE_HOUR))
    with pytest.raises(SessionRevokedError):
        await refresh_session(
            refresh_token=child.refresh_token, settings=settings, store=store, context=CONTEXT, now=now + 2 * ONE_HOUR
        )
    assert (await _record(store, _sid(child, settings))).revoked_at is not None


async def test_refresh_child_refused_when_parent_missing(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A child whose parent session is unknown to the store cannot be refreshed."""
    _, child = await _impersonation(settings, store, now, parent_sid="unknown-session")
    with pytest.raises(SessionRevokedError):
        await refresh_session(
            refresh_token=child.refresh_token, settings=settings, store=store, context=CONTEXT, now=now + ONE_SECOND
        )
    assert (await _record(store, _sid(child, settings))).revoked_at is not None


async def test_revoke_session_defaults_to_wall_clock(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore
) -> None:
    """Without an injected clock, revoke_session stamps the current UTC time."""
    sid = _sid(await open_session(user_id=USER_ID, settings=settings, store=store), settings)
    before = datetime.now(UTC)
    await revoke_session(session_id=sid, store=store)
    revoked_at = (await _record(store, sid)).revoked_at
    assert revoked_at is not None
    assert revoked_at >= before


async def test_what_has_ended_is_returned_and_on_the_error(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """`revoke_session` returns the ids of the sessions that it ends, and the error of a reused token has them."""
    late = now + _grace(settings) + ONE_HOUR

    parent = await open_session(user_id=ADMIN_ID, settings=settings, store=store, now=now)
    parent_sid = _sid(parent, settings)
    _, child = await _impersonation(settings, store, now, parent_sid=parent_sid)
    await refresh_session(refresh_token=parent.refresh_token, settings=settings, store=store, context=CONTEXT, now=now)

    with pytest.raises(RefreshTokenReusedError) as reused:
        await refresh_session(
            refresh_token=parent.refresh_token, settings=settings, store=store, context=CONTEXT, now=late
        )
    assert isinstance(reused.value.ended_session_ids, tuple)
    assert set(reused.value.ended_session_ids) == {parent_sid, _sid(child, settings)}

    other_sid, other_child = await _impersonation(settings, store, now)
    ended = await revoke_session(session_id=other_sid, store=store)
    assert isinstance(ended, tuple)
    assert set(ended) == {other_sid, _sid(other_child, settings)}
    assert await revoke_session(session_id=other_sid, store=store) == ()


async def test_a_session_that_may_not_go_on_has_its_id_on_the_error(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime, users: set[int]
) -> None:
    """The other error of a refresh that ends a session has the ids too."""
    token = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    users.discard(USER_ID)

    with pytest.raises(SessionRevokedError) as revoked:
        await refresh_session(
            refresh_token=token.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
        )

    assert revoked.value.ended_session_ids == (_sid(token, settings),)


class TellingStore(InMemoryAuthSessionStore):
    """A store that revokes, and returns something else than the ids, as one of an application may do."""

    says: object = None

    async def revoke(self, session_id: str, *, at: datetime) -> object:  # type: ignore[override]
        """Revoke, and return what the test wants."""
        await super().revoke(session_id, at=at)
        return self.says

    async def revoke_user(  # type: ignore[override]
        self, user_id: int, *, at: datetime, except_session_id: str | None = None
    ) -> object:
        """Revoke, and return what the test wants."""
        await super().revoke_user(user_id, at=at, except_session_id=except_session_id)
        return self.says


@pytest.mark.parametrize("says", [None, 3, True, "abc", [1, 2], {"s-1": 1}], ids=repr)
async def test_a_store_that_returns_something_else(
    says: object, settings: BaseKwikSettings, now: datetime, loguru_messages: list[str]
) -> None:
    """Only a collection of strings is taken for ids. The sessions end all the same, and one line in the log tells."""

    class Store(TellingStore):
        """A class of its own, since the log has one line for each."""

    store = Store()
    store.says = says
    late = now + _grace(settings) + ONE_HOUR
    token = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    await refresh_session(refresh_token=token.refresh_token, settings=settings, store=store, context=CONTEXT, now=now)

    with pytest.raises(RefreshTokenReusedError) as reused:
        await refresh_session(
            refresh_token=token.refresh_token, settings=settings, store=store, context=CONTEXT, now=late
        )
    assert reused.value.ended_session_ids == ()
    assert (await _record(store, _sid(token, settings))).revoked_at == late

    other = _sid(await open_session(user_id=USER_ID, settings=settings, store=store, now=now), settings)
    assert await revoke_session(session_id=other, store=store, now=now) == ()
    assert await revoke_user_sessions(user_id=USER_ID, store=store) is True

    lines = [line for line in loguru_messages if "ended" in line]
    assert len(lines) == (0 if says is None else 1)
    assert all("Store" in line and "WARNING" in line for line in lines)


@pytest.mark.parametrize("reused", [True, False])
async def test_a_refusal_that_another_request_has_seen_first(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime, users: set[int], *, reused: bool
) -> None:
    """Of two at the same moment only one ends the session, and the other is refused as one a little later is."""
    late = now + _grace(settings) + ONE_HOUR
    token = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    refresh = partial(refresh_session, refresh_token=token.refresh_token, settings=settings, context=CONTEXT)
    if reused:
        await refresh(store=store, now=now)
    else:
        users.discard(USER_ID)

    class SlowStore(InMemoryAuthSessionStore):
        get, rotate = store.get, store.rotate

        async def revoke(self, session_id: str, *, at: datetime) -> list[str] | None:
            await store.revoke(session_id, at=now)
            return await store.revoke(session_id, at=at)

    with _plain_refusal():
        await refresh(store=SlowStore(), now=late)
    assert (await _record(store, _sid(token, settings))).revoked_at == now


async def test_refresh_refused_when_the_store_ends_the_session_in_rotate(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A store whose limit has passed returns a record that is over: no tokens are made of it, and none is reused."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    sid = _sid(first, settings)

    class LimitedStore(InMemoryAuthSessionStore):
        async def rotate(self, session_id: str, **values: Any) -> AuthSession | None:  # noqa: ANN401
            return await store.rotate(session_id, **values | {"expires_at": now - ONE_SECOND})

        get = store.get

    with _plain_refusal():
        await refresh_session(
            refresh_token=first.refresh_token, settings=settings, store=LimitedStore(), context=CONTEXT, now=now
        )
    assert (await _record(store, sid)).revoked_at is None


async def test_refresh_refused_when_store_expired_session(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A store that shortens expires_at (a hard cap) is obeyed even while the token's exp is ahead."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    sid = _sid(first, settings)
    await store.update(replace(await _record(store, sid), expires_at=now - ONE_SECOND))
    with _plain_refusal():
        await refresh_session(
            refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
        )


async def test_refresh_unknown_session_refused(settings: BaseKwikSettings, store: InMemoryAuthSessionStore) -> None:
    """A valid refresh token whose session the store does not know is refused."""
    token = await open_session(user_id=USER_ID, settings=settings, store=InMemoryAuthSessionStore())
    with _plain_refusal():
        await refresh_session(refresh_token=token.refresh_token, settings=settings, store=store, context=CONTEXT)


async def test_lost_rotation_race_takes_grace_path(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """A refresh that loses the compare-and-set re-reads the record and returns the winner's successor."""
    winners: list[Token] = []
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)

    async def other_tab() -> None:
        """Refresh the same token through the inner store, winning the race."""
        winners.append(
            await refresh_session(
                refresh_token=first.refresh_token, settings=settings, store=store, context=CONTEXT, now=now
            )
        )

    racing_store = RacingStore(store, other_tab)
    loser = await refresh_session(
        refresh_token=first.refresh_token, settings=settings, store=racing_store, context=CONTEXT, now=now + ONE_SECOND
    )
    assert racing_store.lost_once
    [winner] = winners
    assert loser.refresh_token == winner.refresh_token
    assert (await _record(store, _sid(first, settings))).revoked_at is None


async def test_lost_rotation_race_on_revoked_session_refused(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """When the concurrent request revoked the session, the re-read refuses the loser."""
    first = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    sid = _sid(first, settings)
    racing_store = RacingStore(store, lambda: revoke_session(session_id=sid, store=store, now=now))
    with _plain_refusal():
        await refresh_session(
            refresh_token=first.refresh_token, settings=settings, store=racing_store, context=CONTEXT, now=now
        )
    assert racing_store.lost_once


async def test_refresh_rejects_access_token(settings: BaseKwikSettings, store: InMemoryAuthSessionStore) -> None:
    """An access token is not a refresh token."""
    token = await open_session(user_id=USER_ID, settings=settings, store=store)
    with _plain_refusal():
        await refresh_session(refresh_token=token.access_token, settings=settings, store=store, context=CONTEXT)


async def test_refresh_rejects_garbage(settings: BaseKwikSettings, store: InMemoryAuthSessionStore) -> None:
    """A string that is not a JWT is refused with the 401 error, not the decoder's 400."""
    with _plain_refusal():
        await refresh_session(refresh_token="not-a-token", settings=settings, store=store, context=CONTEXT)


async def test_require_active_session_without_store_returns_none(settings: BaseKwikSettings) -> None:
    """Without a store kwik behaves as 1.13: no session check."""
    store = InMemoryAuthSessionStore()
    token = await open_session(user_id=USER_ID, settings=settings, store=store)
    with_sid = decode_token(token=token.access_token, settings=settings)
    without_sid = TokenPayload(sub=USER_ID, kwik_impersonate="")
    assert await require_active_session(payload=with_sid, store=None) is None
    assert await require_active_session(payload=without_sid, store=None) is None


async def test_require_active_session_rejects_missing_sid(store: InMemoryAuthSessionStore) -> None:
    """With a store configured, a token without a session id is refused."""
    with pytest.raises(InvalidBearerTokenError):
        await require_active_session(payload=TokenPayload(sub=USER_ID, kwik_impersonate=""), store=store)


async def test_require_active_session_rejects_refresh_payload(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore
) -> None:
    """A refresh token payload does not authenticate a request."""
    token = await open_session(user_id=USER_ID, settings=settings, store=store)
    payload = decode_token(token=token.refresh_token, settings=settings, token_type="refresh")
    with pytest.raises(InvalidBearerTokenError):
        await require_active_session(payload=payload, store=store)


async def test_require_active_session_rejects_unknown_revoked_expired(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """Unknown, revoked and expired sessions are all refused."""
    unknown = TokenPayload(sub=USER_ID, kwik_impersonate="", sid="missing", typ="access")
    with pytest.raises(InvalidBearerTokenError):
        await require_active_session(payload=unknown, store=store, now=now)

    revoked = decode_token(
        token=(await open_session(user_id=USER_ID, settings=settings, store=store)).access_token, settings=settings
    )
    await revoke_session(session_id=revoked.sid, store=store, now=now)
    with pytest.raises(InvalidBearerTokenError):
        await require_active_session(payload=revoked, store=store, now=now)

    expired = decode_token(
        token=(await open_session(user_id=USER_ID, settings=settings, store=store)).access_token, settings=settings
    )
    expires_at = (await _record(store, expired.sid)).expires_at
    with pytest.raises(InvalidBearerTokenError):
        await require_active_session(payload=expired, store=store, now=expires_at)


@pytest.mark.parametrize("parent_is", ["revoked", "expired", "missing"])
async def test_require_active_session_looks_at_the_parent_of_an_impersonation(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime, parent_is: str
) -> None:
    """The impersonator may sign out while the impersonation begins, and the store has then missed it."""
    parent_sid, child = await _impersonation(settings, store, now)
    payload = decode_token(token=child.access_token, settings=settings)
    assert (await require_active_session(payload=payload, store=store, now=now)) is not None

    parent = await _record(store, parent_sid)
    if parent_is == "missing":
        del store._sessions[parent_sid]
    else:
        ends = {"revoked_at": now} if parent_is == "revoked" else {"expires_at": now}
        await store.update(replace(parent, **ends))

    with _plain_refusal():
        await require_active_session(payload=payload, store=store, now=now)


async def test_require_active_session_returns_record(
    settings: BaseKwikSettings, store: InMemoryAuthSessionStore, now: datetime
) -> None:
    """An active session's record is returned."""
    token = await open_session(user_id=USER_ID, settings=settings, store=store, now=now)
    payload = decode_token(token=token.access_token, settings=settings)
    assert await require_active_session(payload=payload, store=store, now=now) == await _record(store, payload.sid)
    assert await require_active_session(payload=payload, store=store) == await _record(store, payload.sid)


def test_exceptions_carry_www_authenticate() -> None:
    """The 401 errors carry the RFC 6750 challenge; the unconfigured-store error is a 501."""
    invalid = InvalidBearerTokenError()
    missing = MissingBearerTokenError()
    not_configured = AuthSessionsNotConfiguredError()
    assert (invalid.status_code, invalid.detail) == (HTTPStatus.UNAUTHORIZED, "Invalid or expired token")
    assert invalid.headers == {"WWW-Authenticate": 'Bearer error="invalid_token"'}
    assert (missing.status_code, missing.detail) == (HTTPStatus.UNAUTHORIZED, "Not authenticated")
    assert missing.headers == {"WWW-Authenticate": "Bearer"}
    assert (not_configured.status_code, not_configured.detail) == (
        HTTPStatus.NOT_IMPLEMENTED,
        "Auth sessions are not configured",
    )
    assert not_configured.headers is None


def test_session_revoked_error_is_an_invalid_bearer_token_error() -> None:
    """SessionRevokedError answers exactly as InvalidBearerTokenError: 401 with the invalid_token challenge."""
    revoked = SessionRevokedError()
    assert isinstance(revoked, InvalidBearerTokenError)
    assert (revoked.status_code, revoked.detail) == (HTTPStatus.UNAUTHORIZED, "Invalid or expired token")
    assert revoked.headers == {"WWW-Authenticate": 'Bearer error="invalid_token"'}


async def test_http_exc_and_handler_pass_headers() -> None:
    """KwikError headers reach both the HTTPException and the JSON response."""
    error = InvalidBearerTokenError()
    assert error.http_exc.headers == error.headers
    response = await kwik_exception_handler(None, error)  # type: ignore[arg-type]
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
