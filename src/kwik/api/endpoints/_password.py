"""The limit around the passwords that the routes of kwik check, and the events of those that are refused."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from kwik.auth.limiter import _limited
from kwik.auth.sign_in_events import emit_sign_in_event
from kwik.core import BCRYPT_MAX_PASSWORD_BYTES
from kwik.crud import crud_users
from kwik.exceptions import AuthenticationFailedError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    from fastapi import Request


def _can_be_hashed(password: str) -> bool:
    """Return whether bcrypt takes `password`: it is not too long, and has no half characters."""
    try:
        return len(password.encode()) <= BCRYPT_MAX_PASSWORD_BYTES
    except UnicodeEncodeError:
        return False


@asynccontextmanager
async def limited_password(  # noqa: PLR0913
    request: Request | None,
    *,
    username: str,
    password: str,
    methods: tuple[str, ...],
    event: str,
    about: Mapping[str, Any] | None = None,
    wrong: tuple[type[Exception], ...] = (AuthenticationFailedError,),
) -> AsyncGenerator[None, None]:
    """
    Put the login limiter around the check of `password`, which goes through these `methods` of `crud_users`.

    A refusal gives the sign-in event of that name. The error says to which account and for which reason, where it
    knows, and `about` has fields that come before that.

    A password of which bcrypt makes no hash is not counted: it cannot be right, and nothing is spent on it. For the
    same reason it gives no event, of which anybody could cause as many as they like. But where the application has
    replaced one of the methods, it may check passwords in another way.
    """
    if not _can_be_hashed(password) and all(crud_users._is_kwiks_own(name) for name in methods):  # noqa: SLF001 - kwik's own
        yield
        return
    try:
        async with _limited(request, username=username, wrong=wrong):
            yield
    except wrong as error:
        known = {name: getattr(error, name, None) for name in ("user_id", "reason")}
        await emit_sign_in_event(request, event, **{**known, **(about or {})})
        raise
