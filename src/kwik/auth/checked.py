"""
Open an auth session for an account whose password was checked a while ago.

A check of a password takes long, and a second factor between it and the session takes longer. Whoever changes the
password, or deactivates the user, revokes the sessions that there are by then, and does not see one that is opened
later with what was checked before. So the account is compared again when the session is opened, with its row locked
until the commit. The login of kwik, `open_checked_session` and `open_linked_session` share the functions of this
module.
"""

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError

from kwik._security_core import password_fingerprint
from kwik.crud.users import _UserRow
from kwik.database import _commit_own_transaction, _session_itself
from kwik.exceptions import AuthenticationFailedError
from kwik.logging import logger

from ._records import _new_record, _pair
from .service import IssuedSession, revoke_session

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from sqlalchemy import Row
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.exceptions import KwikError
    from kwik.models import UserColumns
    from kwik.settings import BaseKwikSettings

    from .store import AuthSession, AuthSessionStore

__all__ = ["CheckedAccount", "open_checked_session"]


@dataclass(frozen=True, kw_only=True)
class CheckedAccount:
    """
    An account as it was when its password was checked, for `open_checked_session`.

    The values are plain ones, and the fingerprint does not give the hash away. So an application can keep them between
    two requests, as while it waits for a second factor: ``dataclasses.asdict(account)`` gives them, and
    ``CheckedAccount(**values)`` takes them back. It needs a place that nobody else can write to, and that forgets them
    after a while, since kwik sets no limit to how old they may be.
    """

    user_id: int
    is_active: bool
    password_fingerprint: str

    @classmethod
    async def of(cls, user: UserColumns, session: AsyncSession) -> CheckedAccount:
        """
        Return the account of `user`, as ``crud_users.authenticate`` has given it.

        What `user` has not loaded, as a class that replaces ``authenticate`` may leave it, is read through `session`.
        """
        return await _session_itself(session).run_sync(
            lambda _: cls(
                user_id=user.id,
                is_active=user.is_active,
                password_fingerprint=password_fingerprint(user.hashed_password),
            )
        )


async def _is_still(account: CheckedAccount, now: Row | None) -> bool:
    """
    Return whether the row, as `_UserRow` has read it, has the same password and was not deactivated.

    A coroutine because it is one of the checks for `_save_session`, and another one asks the store.
    """
    if now is None or password_fingerprint(now.hashed_password) != account.password_fingerprint:
        return False
    return now.is_active or not account.is_active


async def _remove(record: AuthSession, *, session: AsyncSession, store: AuthSessionStore) -> None:
    """
    Undo what the store has saved for a request that is refused. Nobody has got the tokens of this session.

    The rollback removes a session that was saved in the transaction of the request, and releases the row of the user,
    which the store may lock. What is left then is revoked, in a transaction of its own.
    """
    await session.rollback()
    try:
        if await store.get(record.id) is not None:
            await revoke_session(session_id=record.id, store=store)
        if _session_itself(session).in_transaction():
            await _commit_own_transaction(session)
    except Exception as error:  # noqa: BLE001 - the request is refused for its own reason
        await session.rollback()
        logger.error(
            "The auth session {} of a request that was refused could not be revoked: {}. Nobody has got its tokens",
            record.id,
            type(error).__name__,
        )


async def _save_session(  # noqa: PLR0913
    record: AuthSession,
    *,
    row: _UserRow,
    may_open: Callable[[Row | None], Awaitable[bool]],
    refusal: KwikError,
    session: AsyncSession,
    store: AuthSessionStore,
) -> None:
    """
    Let the store save the session, and undo it and raise `refusal` when `may_open` says no to what `row` has then.

    `row` is the user whose password, link to an external login, or own session, lets the request open this one. Whoever
    changes that password, or removes the link, revokes the sessions that there are, and does not see one that is opened
    meanwhile. So `may_open` is asked after the store has the session, with the row locked until the commit of the
    request: a change that was first is seen here, and one that comes later waits, and then finds the session and
    revokes it.

    Nothing is locked while the store saves the session, since it may lock the row on a connection of its own.
    """
    try:
        await store.create(record)
    except IntegrityError:
        # The session refers to a user who may have been deleted just now.
        await session.rollback()
        is_right = await may_open(await row.read())
        await session.rollback()
        if is_right:
            raise
        raise refusal from None
    try:
        is_right = await may_open(await row.lock())
    except Exception:
        await _remove(record, session=session, store=store)
        raise
    if not is_right:
        await _remove(record, session=session, store=store)
        raise refusal


async def _read_before(row: _UserRow, *, goes_on: bool, session: AsyncSession) -> Row | None:
    """
    Return what `row` has before a session is opened for the user.

    The transaction is committed before the store saves the session, unless it `goes_on`, so the store has no lock and
    no held connection in front of it. What is pending in the session is flushed first: what a class that replaces
    ``authenticate`` has set on the user is no change by somebody else.
    """
    await session.flush()
    now = await row.read()
    if not goes_on:
        await _commit_own_transaction(session)
    return now


async def _is_unchanged(account: CheckedAccount, *, row: _UserRow, goes_on: bool, session: AsyncSession) -> bool:
    """Return whether the account is as it was, before a session is opened: none is, for what has changed already."""
    return await _is_still(account, await _read_before(row, goes_on=goes_on, session=session))


async def _open(  # noqa: PLR0913
    user_id: int,
    *,
    row: _UserRow,
    may_open: Callable[[Row | None], Awaitable[bool]],
    refusal: KwikError,
    session: AsyncSession,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    continues: AuthSession | None = None,
    now: datetime | None = None,
) -> IssuedSession:
    """Open a session for a user after `_read_before`, as `_save_session` describes, and return it with its tokens."""
    record = _new_record(user_id=user_id, settings=settings, continues=continues, now=now)
    await _save_session(record, row=row, may_open=may_open, refusal=refusal, session=session, store=store)
    return IssuedSession(record, _pair(record, settings))


async def open_checked_session(  # noqa: PLR0913
    account: CheckedAccount,
    *,
    session: AsyncSession,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    continues: AuthSession | None = None,
    now: datetime | None = None,
) -> IssuedSession:
    """
    Open an auth session for an account whose password was checked before, if it is active and has not changed since.

    For a login of your own, with whatever comes between the check of the password and the session. Call it instead of
    ``open_session``, which compares nothing. `session` is the database session of the request. The row of the user
    stays locked until its commit, so that a change of the password that comes later finds the new session and revokes
    it: commit soon after.

    A transaction that `session` has begun before the call goes on, with what you have written in it. A store that
    locks the row of the user on a connection of its own waits without end if that transaction holds the row, because
    it has written to the user or opened another session for them: commit first. Without such a transaction none is
    open while the store saves the session.

    ``continues`` and ``now`` are those of ``open_session``.

    Raises:
        AuthenticationFailedError: With the reason ``"changed"``, if the password was replaced, or the user deactivated
            or deleted; with ``"inactive"``, if the account was not active when it was checked, whatever it is now. No
            session is left, and `session` has been rolled back, with all that the request has written in this
            transaction. The objects that it holds are expired by that; the error has the id of the user.

    """
    if not account.is_active:
        await session.rollback()
        raise AuthenticationFailedError(reason="inactive", user_id=account.user_id)
    goes_on = _session_itself(session).in_transaction()
    row = _UserRow(account.user_id, session)
    refusal = AuthenticationFailedError(reason="changed", user_id=account.user_id)
    if not await _is_unchanged(account, row=row, goes_on=goes_on, session=session):
        await session.rollback()
        raise refusal
    return await _open(
        account.user_id,
        row=row,
        may_open=partial(_is_still, account),
        refusal=refusal,
        session=session,
        settings=settings,
        store=store,
        continues=continues,
        now=now,
    )
