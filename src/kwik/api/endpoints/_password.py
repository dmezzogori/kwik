"""The limit around the passwords that the routes of kwik check."""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING

from kwik.auth.limiter import _limited
from kwik.core import BCRYPT_MAX_PASSWORD_BYTES
from kwik.crud import crud_users
from kwik.exceptions import AuthenticationFailedError

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from fastapi import Request


def limited_password(
    request: Request | None,
    *,
    username: str,
    password: str,
    methods: tuple[str, ...],
    wrong: tuple[type[Exception], ...] = (AuthenticationFailedError,),
) -> AbstractAsyncContextManager[None]:
    """
    Put the login limiter around the check of `password`, which goes through these `methods` of `crud_users`.

    A password that is too long for bcrypt is not counted: it cannot be right, and nothing is spent on it. But where
    the application has replaced one of the methods, it may check passwords in another way.
    """
    is_too_long = len(password.encode("utf-8", "surrogatepass")) > BCRYPT_MAX_PASSWORD_BYTES
    if is_too_long and all(crud_users._is_kwiks_own(name) for name in methods):  # noqa: SLF001 - kwik's own
        return nullcontext()
    return _limited(request, username=username, wrong=wrong)
