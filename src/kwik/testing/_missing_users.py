"""
What the testing plugin has in place of its users when the application has no class for kwik's tables.

`session` and what is built on it take the two users as arguments, so that pytest sets them up first and knows their
parameters. An application without kwik's tables has no such users, and its tests need the session all the same. So the
fixtures of the users give them an object that raises only when a test uses it.
"""

from typing import NoReturn

from kwik.models._registry import ModelNotDeclaredError, has_models, what_to_write

__all__ = ["MissingUser", "raise_missing", "refuse_without_models"]


def raise_missing(what: str) -> NoReturn:
    """Raise the error for `what`, with a text that is also for somebody who does without the tables on purpose."""
    msg = (
        f"{what} works with the users of kwik, and the application has no class for their table. The tests of an "
        "application without kwik's tables have `session`, `client` and the other fixtures that need no user. "
        "If yours has users of kwik, import the module with your models in the conftest.py. "
        f"{what_to_write('users', 'roles', 'permissions')}"
    )
    raise ModelNotDeclaredError(msg)


def refuse_without_models(what: str) -> None:
    """
    Raise for `what`, which works with users, in the tests of an application that has no class for kwik's tables.

    Raises:
        ModelNotDeclaredError: If there is none

    """
    if not has_models():
        raise_missing(what)


class MissingUser:
    """
    The value of `admin_user` or `regular_user` when there can be none.

    Reading, setting or deleting an attribute raises `ModelNotDeclaredError`. A name that begins with an underscore is
    only missing, since pytest, `mock` and SQLAlchemy ask an object for some of their own.
    """

    __slots__ = ("_fixture",)
    _fixture: str

    def __init__(self, fixture: str) -> None:
        """Keep the name of the fixture, for the texts."""
        object.__setattr__(self, "_fixture", fixture)

    def __getattr__(self, name: str) -> NoReturn:
        """Raise the error for an attribute that a user would have."""
        if name.startswith("_"):
            msg = f"{type(self).__name__!r} object has no attribute {name!r}"
            raise AttributeError(msg)
        raise_missing(self._fixture)

    def __setattr__(self, name: str, value: object) -> NoReturn:
        """Raise the same error."""
        raise_missing(self._fixture)

    def __delattr__(self, name: str) -> NoReturn:
        """Raise the same error."""
        raise_missing(self._fixture)

    def __repr__(self) -> str:
        """Say what it is: pytest shows the values of fixtures."""
        return f"<no {self._fixture}: the application has no class for kwik's users>"
