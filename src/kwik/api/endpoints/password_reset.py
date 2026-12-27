"""
The routes for a password that somebody has forgotten.

An application has them when it gives ``Kwik`` a ``send_password_reset``. ``POST /login/reset-password``, which takes
the token of the link, is there in any case.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, BackgroundTasks, Request

from kwik._security_core import _make_password_reset_token
from kwik.auth import LoginAttempt, PasswordReset
from kwik.auth.limiter import _RESET_MAIL, _RESET_REQUEST, _address_of
from kwik.crud import crud_users
from kwik.dependencies import NoUserContext, Settings  # noqa: TC001 - as above
from kwik.exceptions import TooManyRequestsError
from kwik.logging import logger
from kwik.schemas import PasswordResetRequest, ResetTokenCheck  # noqa: TC001 - as above
from kwik.security import verify_password_reset_token

if TYPE_CHECKING:
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

password_reset_router = APIRouter(prefix="/login", tags=["login"])


async def _send_link(user: User | None, *, settings: BaseKwikSettings, request: Request) -> None:
    """Give the application a link for `user` to send, unless there is no such account or it has got enough of them."""
    if user is None or not user.is_active:
        return
    state, user_id = request.app.state, user.id
    try:
        # By the id, since the email can be spelled in several ways, and without the address, which can be any.
        attempt = LoginAttempt(purpose=_RESET_MAIL, username=str(user_id), address=None, request=request)
        if await state.password_reset_limiters.account.admit(attempt) is not None:
            return
        token, expires_at = _make_password_reset_token(
            email=user.email, settings=settings, password_hash=user.hashed_password
        )
        reset = PasswordReset(user=user, token=token, expires_at=expires_at, settings=settings, request=request)
        await state.send_password_reset(reset)
    except Exception:  # noqa: BLE001 - the client has its answer, so nobody else can handle the error
        logger.exception("The link for a new password was not sent to user {}", user_id)


@password_reset_router.post("/request-password-reset")
async def request_password_reset(
    body: PasswordResetRequest, request: Request, tasks: BackgroundTasks, settings: Settings, context: NoUserContext
) -> dict:
    """
    Send a link for a new password to an account, if there is one with this email and it is active.

    The answer is the same for every email. Whatever depends on the account happens after it.

    Raises:
        TooManyRequestsError: If the address of the client has asked too often, for whatever account

    """
    attempt = LoginAttempt(purpose=_RESET_REQUEST, username="", address=_address_of(request), request=request)
    seconds = await request.app.state.password_reset_limiters.address.admit(attempt)
    if seconds is not None:
        raise TooManyRequestsError(seconds)
    user = await crud_users.get_by_email(email=body.email, context=context)
    tasks.add_task(_send_link, user, settings=settings, request=request)
    return {"msg": "If the account exists, a message with a link is on its way"}


@password_reset_router.post("/check-reset-token")
async def check_reset_token(body: ResetTokenCheck, settings: Settings, context: NoUserContext) -> dict[str, bool]:
    """
    Say whether a token for a new password works, as ``valid``, before somebody types the password.

    It changes nothing: the token works afterwards as before.
    """
    email = await verify_password_reset_token(token=body.token, settings=settings, context=context)
    return {"valid": email is not None}


__all__ = ["password_reset_router"]
