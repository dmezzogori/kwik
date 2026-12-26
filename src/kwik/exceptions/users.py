"""Exception classes for users functionality."""

from typing import Literal

from fastapi import status

from kwik.core import BCRYPT_MAX_PASSWORD_BYTES

from .base import KwikError


class AuthenticationFailedError(KwikError):
    """
    Exception raised when user provides incorrect login credentials.

    ``reason`` and ``user_id`` are for the application, to record a failed login or to count them for an account. The
    client gets the same answer for every reason: neither of the two is in the response or in the text of the error.

    - ``"unknown"``: nobody has the email, so ``user_id`` is None.
    - ``"password"``: the password is wrong, whether the account is active or not.
    - ``"inactive"``: the password is right, and the account is not active.
    - ``"changed"``: the password was right, but it was replaced, or the user deactivated or deleted, while it was
      checked.
    - None: whoever raised the error did not say, as a class of the application that replaces ``authenticate``.
    """

    def __init__(
        self,
        detail: str = "Incorrect credentials",
        *,
        reason: Literal["unknown", "password", "inactive", "changed"] | None = None,
        user_id: int | None = None,
    ) -> None:
        """Initialize incorrect credentials exception with custom detail message, and what the client is not told."""
        super().__init__(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)
        self.reason = reason
        self.user_id = user_id


class UserNotFoundError(KwikError):
    """Exception raised when requested user does not exist."""

    def __init__(self, detail: str = "User not found") -> None:
        """Initialize user not found exception with custom detail message."""
        super().__init__(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


class InactiveUserError(KwikError):
    """Exception raised when attempting to authenticate inactive user."""

    def __init__(self, detail: str = "Inactive user") -> None:
        """Initialize inactive user exception with custom detail message."""
        super().__init__(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


class PasswordTooLongError(KwikError):
    """Exception raised when a password exceeds the byte length bcrypt accepts."""

    def __init__(self, actual_bytes: int | None = None) -> None:
        """Initialize password-too-long exception, optionally reporting the actual size."""
        detail = f"Password must not exceed {BCRYPT_MAX_PASSWORD_BYTES} bytes when UTF-8 encoded"
        if actual_bytes is not None:
            detail = f"{detail} (got {actual_bytes})"
        super().__init__(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)
