"""Exception classes for users functionality."""

from typing import TYPE_CHECKING, Literal

from fastapi import status

from kwik.core import BCRYPT_MAX_PASSWORD_BYTES

from .base import KwikError

if TYPE_CHECKING:
    from .base import _Detail


class AuthenticationFailedError(KwikError):
    """
    Exception raised when user provides incorrect login credentials.

    ``reason`` and ``user_id`` are for the application, to record a failed login or to count them for an account. The
    client gets the same answer for every reason, with the same code: neither of the two is in the response or in the
    text of the error.

    - ``"unknown"``: nobody has the email, so ``user_id`` is None.
    - ``"password"``: the password is wrong, whether the account is active or not.
    - ``"no_password"``: the account has no password, whether it is active or not, so that none is right.
    - ``"inactive"``: the password is right, or the external login is linked, and the account is not active. At a
      login by a link it is also an account that ``crud_users.get`` does not find.
    - ``"changed"``: the password was right, but it was replaced, or the user deactivated or deleted, while it was
      checked. Or the link to an external login was removed, or the user deactivated or deleted, while the session was
      opened.
    - ``"not_linked"``: no account is linked to the external login, so ``user_id`` is None, see
      `kwik.auth.open_linked_session`.
    - None: whoever raised the error did not say, as a class of the application that replaces ``authenticate``.
    """

    status_code = status.HTTP_401_UNAUTHORIZED
    detail = "Incorrect credentials"
    code = "authentication_failed"

    def __init__(
        self,
        detail: _Detail | None = None,
        *,
        reason: Literal["unknown", "password", "no_password", "inactive", "changed", "not_linked"] | None = None,
        user_id: int | None = None,
    ) -> None:
        """Initialize incorrect credentials exception with custom detail message, and what the client is not told."""
        super().__init__(detail)
        self.reason = reason
        self.user_id = user_id


class UserNotFoundError(KwikError):
    """Exception raised when requested user does not exist."""

    status_code = status.HTTP_404_NOT_FOUND
    detail = "User not found"
    code = "user_not_found"


class InactiveUserError(KwikError):
    """Exception raised when attempting to authenticate inactive user."""

    status_code = status.HTTP_400_BAD_REQUEST
    detail = "Inactive user"
    code = "inactive_user"


class PasswordAlreadySetError(KwikError):
    """Exception raised when somebody is invited to set a first password for an account that has one."""

    status_code = status.HTTP_409_CONFLICT
    detail = "The user has a password already"
    code = "password_already_set"


class PasswordTooLongError(KwikError):
    """Exception raised when a password exceeds the byte length bcrypt accepts."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    detail = f"Password must not exceed {BCRYPT_MAX_PASSWORD_BYTES} bytes when UTF-8 encoded"
    code = "password_too_long"

    def __init__(self, actual_bytes: int | None = None) -> None:
        """Initialize password-too-long exception, optionally reporting the actual size."""
        super().__init__(None if actual_bytes is None else f"{type(self).detail} (got {actual_bytes})")
