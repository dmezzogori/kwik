"""Replaces the parts of kwik that an application gives, for the length of a block of a test."""

from contextlib import AbstractContextManager, ExitStack
from functools import wraps
from typing import TYPE_CHECKING

from kwik._callables import (
    describe_callable,
    is_async_generator_callable,
    is_coroutine_callable,
    is_generator_callable,
)
from kwik._parts import PARTS

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType
    from typing import Any

    from kwik.crud import CRUDApiKeys, CRUDPermissions, CRUDRoles, CRUDUsers
    from kwik.settings import BaseKwikSettings


class _Using(AbstractContextManager[None]):
    """What `using` returns: one block, or as a decorator a block around each call of a function."""

    def __init__(self, given: dict[str, object]) -> None:
        """Keep what the block gives, by the names of the parts. Not its `repr`: settings hold secrets."""
        self._given = given
        # The last one is the innermost, should somebody enter the same object twice.
        self._blocks: list[ExitStack] = []

    def __enter__(self) -> None:
        """Replace all parts, or none when one of them is of a wrong kind."""
        with ExitStack() as blocks:
            for name, other in self._given.items():
                blocks.enter_context(PARTS[name].replaced(other))
            self._blocks.append(blocks.pop_all())

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> None:
        """Put back what was there."""
        self._blocks.pop().__exit__(kind, error, traceback)

    def __call__[**P, T](self, function: Callable[P, T]) -> Callable[P, T]:
        """
        Return the function with a block around each call.

        Raises:
            TypeError: If it is a class, or if the body of the function runs after the call, as that of an ``async def``

        """
        if isinstance(function, type):
            # What is returned here is a function, in which pytest finds no tests.
            msg = (
                f"using(...) cannot stand above the class {describe_callable(function)}: it replaces nothing in the "
                "methods. Write `with using(...):` in each test, or in a fixture that they use"
            )
            raise TypeError(msg)
        if is_coroutine_callable(function) or is_generator_callable(function) or is_async_generator_callable(function):
            msg = (
                f"using(...) replaces nothing in {describe_callable(function)}, whose body runs after the call, when "
                "the block is over: write `with using(...):` inside of it"
            )
            raise TypeError(msg)

        @wraps(function)
        def with_the_parts(*args: P.args, **kwargs: P.kwargs) -> T:
            with _Using(self._given):
                return function(*args, **kwargs)

        return with_the_parts


def using(
    *,
    crud_users: CRUDUsers[Any] | None = None,
    crud_roles: CRUDRoles[Any] | None = None,
    crud_permissions: CRUDPermissions[Any] | None = None,
    crud_api_keys: CRUDApiKeys[Any] | None = None,
    settings: BaseKwikSettings | None = None,
) -> _Using:
    """
    Let kwik use other objects while the block runs, in place of its own or of those that the application has given.

    It counts for the whole process: for every thread, and for whoever has imported `crud_users` or has what
    `use_crud_users` returned. To patch a method in the block, patch the object that you give, and not `crud_users`:
    pytest takes a patch back after the block, when `crud_users` hands on to another object, and then fails or leaves
    a method of yours there.

    `settings` are those that the object of `use_settings` reads, also in a request and in a run of an `AsyncRunner`. An
    application that was made before the block keeps its own for what kwik does in a request, as for its tokens. So make
    the `Kwik` inside of the block, or give it the same settings.

    As a decorator it is a block around each call of a function. One whose body runs later, as an ``async def`` or a
    fixture with a ``yield``, is a `TypeError`, and so is a class: write the block inside of it.

    Example:
        with using(crud_users=AppUsers()):
            response = await client.get("/api/v1/users/me")

    Raises:
        TypeError: If an object is no instance of the class that kwik has for it; nothing is replaced then

    """
    given = {
        "crud_users": crud_users,
        "crud_roles": crud_roles,
        "crud_permissions": crud_permissions,
        "crud_api_keys": crud_api_keys,
        "settings": settings,
    }
    return _Using({name: other for name, other in given.items() if other is not None})
