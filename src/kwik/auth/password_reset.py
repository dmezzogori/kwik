"""What an application gets to send the link for a new password, and the limits on asking for one."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from kwik.auth.limiter import _RESET_MAIL, InMemoryLoginLimiter, LoginAttempt, LoginLimiter, _check_limiter

if TYPE_CHECKING:
    from datetime import datetime

    from fastapi import Request

    from kwik.models import User

__all__ = ["PasswordReset", "PasswordResetLimiters"]


def _attempt_to_mail(user_id: int, request: Request) -> LoginAttempt:
    """
    Return the attempt that stands for a mail to an account.

    It has the id, since the email can be spelled in several ways, and no address, since any client may ask.
    """
    return LoginAttempt(purpose=_RESET_MAIL, username=str(user_id), address=None, request=request)


@dataclass(frozen=True, kw_only=True)
class PasswordReset:
    """
    A link for a new password that an application is asked to send: what ``send_password_reset`` gets.

    The ``token`` belongs into the link, and works until ``expires_at``, a time in UTC, or until the password changes.
    ``POST /login/reset-password`` takes it. ``settings`` are those of the application, and ``request`` is the one that
    has asked for the link. A later kwik can add to these. The token is not in the text of the object, since whoever has
    it can set the password.
    """

    user: User
    token: str = field(repr=False)
    expires_at: datetime
    # Any, so that a type checker lets the function read what the settings class of the application adds.
    settings: Any = field(repr=False)
    request: Request = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class PasswordResetLimiters:
    """
    The two limits on asking for a link: ``address`` for the client that asks, ``account`` for the mails of an account.

    They are limiters as that of the login. By default they count in the memory of each worker: ten requests from one
    address, then one every six minutes, and three mails for one account, then one after five minutes, which doubles up
    to an hour.

    Raises:
        TypeError: If one of the two is no limiter.

    """

    address: LoginLimiter = field(default_factory=lambda: InMemoryLoginLimiter(failures=10, wait=360, longest_wait=360))
    account: LoginLimiter = field(default_factory=lambda: InMemoryLoginLimiter(failures=3, wait=300, longest_wait=3600))

    def __post_init__(self) -> None:
        """Refuse what is no limiter."""
        _check_limiter(self.address, "address")
        _check_limiter(self.account, "account")
