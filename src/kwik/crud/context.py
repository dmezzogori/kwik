"""
CRUD context module for database session and user management.

This module provides context classes for passing database sessions and user
information through the CRUD layer of the application. It includes:

- Context: Generic context class for holding session and user data
- UserCtx: Type alias for authenticated user context
- MaybeUserCtx: Type alias for optionally authenticated user context
- NoUserCtx: Type alias for unauthenticated context

The user of these aliases has the columns of kwik. An application that reads its own columns from the user of a context
has an alias for that: ``type UserCtx = Context[User]``. Such a context fits wherever kwik takes one of its own.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from sqlalchemy.orm import Session

from kwik.models import UserColumns

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


# Not in brackets after the name of the class, as everywhere else in kwik, since these cannot say that a parameter is
# covariant. mypy finds that out. pyright takes a frozen dataclass as invariant from Python 3.13 on, and would refuse a
# context that has a user where one is wanted that may have none.
# `Context` without a type argument says nothing of the user. With another default than `Any` a type checker would
# refuse `context.user.id` in a function that takes such a context.
U_co = TypeVar("U_co", bound=UserColumns | None, covariant=True, default=Any)


@dataclass(slots=True, frozen=True)
class Context(Generic[U_co]):
    """
    A context object that holds database session and user information meant to be used at the CRUD layer level.

    This generic class provides a way to pass both database session and user
    context through the application. The user type parameter allows for
    different authentication states.

    Parameters
    ----------
    U_co : type
        A class with `UserColumns`, as the ``User`` of the application, None, or
        either of the two, to represent different authentication states.

    Attributes
    ----------
    session : AsyncSession
        The SQLAlchemy async database session.
    user : U_co
        The user object, or None, depending on the authentication state.

    Raises
    ------
    TypeError
        When the session is a sync ``Session``, whose methods no CRUD class can await.

    """

    session: AsyncSession
    user: U_co

    def __post_init__(self) -> None:
        """Refuse a sync session."""
        if isinstance(self.session, Session):
            msg = (
                f"Context needs an AsyncSession, not {type(self.session).__name__}: make it with create_async_session, "
                "or in a task or script with AsyncRunner.transaction"
            )
            raise TypeError(msg)


type UserCtx = Context[UserColumns]
type MaybeUserCtx = Context[UserColumns | None]
type NoUserCtx = Context[None]
