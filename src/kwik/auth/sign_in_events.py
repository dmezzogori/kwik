"""Tell an application who signs in: the event, and when the function of the application gets it."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

import anyio

from kwik.auth.limiter import _address_of
from kwik.database import after_commit, async_session_scope
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping

    from fastapi.requests import HTTPConnection
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.database import KwikAsyncSession

    type OnSignInEvent = Callable[["SignInEvent", KwikAsyncSession], Awaitable[object]]

__all__ = ["SignInEvent", "emit_sign_in_event"]

# Where the scope of a request has the events that wait until its route has ended.
_WAITING: Final = "kwik.sign_in_events"


@dataclass(frozen=True, kw_only=True)
class SignInEvent:
    """
    Something that happened to an account or to its sessions: what ``on_sign_in_event`` gets.

    ``name`` says what, ``at`` when, in UTC, and ``user_id`` to which account. ``by_user_id`` is the person who did it,
    when that is somebody else: an administrator, or whoever impersonates the account. ``session_id`` is the session
    that the event is about: the one that was opened or has ended, and otherwise the one of the request.
    ``ended_session_ids`` are all that ended with it, in no order, as far as the store says. ``reason`` says why
    something was refused, or how a password was changed. ``details`` are for the events of the application.

    A later kwik can add names and fields. No field has a password, a token or an email that somebody has typed, but
    ``request`` is the whole request, and is not in the text of the event.
    """

    name: str
    at: datetime
    user_id: int | None = None
    by_user_id: int | None = None
    session_id: str | None = None
    ended_session_ids: tuple[str, ...] = ()
    reason: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)
    request: HTTPConnection | None = field(default=None, repr=False)

    @property
    def address(self) -> str | None:
        """The address of the client, as the login limiter sees it."""
        return None if self.request is None else _address_of(self.request)


def _function_of(request: HTTPConnection | None) -> OnSignInEvent | None:
    """Return the function of the application that serves `request`, or None when there is none."""
    return None if request is None else getattr(request.app.state, "on_sign_in_event", None)


async def _tell(event: SignInEvent, request: HTTPConnection) -> None:
    """
    Call the function of the application with a database session of its own, and commit that.

    What has happened has happened, so an error goes into the log, and a cancel scope of AnyIO does not interrupt this,
    as with the callbacks of `kwik.database.after_commit`.
    """
    function = _function_of(request)
    if function is None:
        return
    with anyio.CancelScope(shield=True):
        try:
            async with async_session_scope(session=request.app.state.SessionLocal(), commit=True) as session:
                await function(event, session)
        except Exception:  # noqa: BLE001 - whatever it is, the answer does not depend on it
            logger.exception("on_sign_in_event failed, and the event {!r} is lost", event.name)


async def _tell_waiting(request: HTTPConnection) -> None:
    """
    Send the events that have waited for the end of the transaction of the request.

    What is emitted from now on, as by a background task or by the handler of an error, goes at once.
    """
    for event in request.scope.pop(_WAITING, ()):
        await _tell(event, request)


async def _hand_over(event: SignInEvent, request: HTTPConnection) -> None:
    """Send the event when the route of the request has ended, or at once where no route is running."""
    waiting: list[SignInEvent] | None = request.scope.get(_WAITING)
    if waiting is None:
        await _tell(event, request)
    else:
        waiting.append(event)


async def emit_sign_in_event(  # noqa: PLR0913
    request: HTTPConnection | None,
    name: str,
    *,
    user_id: int | None = None,
    by_user_id: int | None = None,
    session_id: str | None = None,
    ended_session_ids: Iterable[str] = (),
    reason: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> None:
    """
    Tell the application of something that kwik cannot know, as of a second factor, through ``on_sign_in_event``.

    In a route the function is called when the route has ended, and its transaction with it: before the answer goes out,
    and also when the request is refused and rolled back. Outside one, as in a background task or a WebSocket, it is
    called at once. For something that counts only when the request succeeds, use `kwik.database.after_commit`:
    ``after_commit(session, emit_sign_in_event, request, "second_factor_added", user_id=user.id)``.

    The arguments are the fields of `SignInEvent`. Without a request, or when the application has no such function, this
    does nothing. An error of the function goes into the log.
    """
    if request is None or _function_of(request) is None:
        return
    event = SignInEvent(
        name=name,
        at=datetime.now(UTC),
        user_id=user_id,
        by_user_id=by_user_id,
        session_id=session_id,
        ended_session_ids=tuple(ended_session_ids),
        reason=reason,
        details=dict(details or {}),
        request=request,
    )
    await _hand_over(event, request)


def _emit_after_commit(
    session: AsyncSession,
    request: HTTPConnection | None,
    name: str,
    **fields: Any,  # noqa: ANN401 - those of `SignInEvent`
) -> None:
    """Emit an event for something that has happened now, and that counts only when `session` is committed."""
    if request is None or _function_of(request) is None:
        return
    event = SignInEvent(name=name, at=datetime.now(UTC), request=request, **fields)
    after_commit(session, _hand_over, event, request)


@asynccontextmanager
async def _events_wait(request: HTTPConnection) -> AsyncGenerator[None, None]:
    """
    Let the events of the block wait until it has ended, or until `_tell_waiting` is called in it.

    The block has the database session of the request. When it has ended, the request holds no connection and no lock,
    so the function of the application can get the last connection, and write to whatever the request has written to.
    The events of a WebSocket do not wait: its route may go on for hours.
    """
    if request.scope.get("type") != "http" or _function_of(request) is None:
        yield
        return
    request.scope[_WAITING] = []
    try:
        yield
    except Exception:
        await _tell_waiting(request)
        raise
    await _tell_waiting(request)
