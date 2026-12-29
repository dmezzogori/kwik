"""What an error is answered with, for the handlers of kwik and for code that answers in another way than by HTTP."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm.exc import StaleDataError
from starlette.exceptions import HTTPException

from kwik.database import _is_not_connected
from kwik.schemas.error import ErrorResponse

from .base import KwikError

if TYPE_CHECKING:
    from collections.abc import Sequence

RETRY_AFTER_SECONDS: Final[int] = 5
"""After how long a client that got no database connection is asked to come back."""

# The SQLSTATE codes of a violated foreign key. Since PostgreSQL 18 one with RESTRICT has a code of its own.
_FOREIGN_KEY_CODES: Final = frozenset({"23503", "23001"})


@dataclass(frozen=True, slots=True)
class ErrorAnswer:
    """What the client learns of an error: the status, the detail, the code if the error has one, and the headers."""

    status_code: int
    detail: Any
    code: str | None = None
    headers: dict[str, str] | None = None


def answer_for(error: BaseException) -> ErrorAnswer | None:
    """
    Return what kwik answers an error with, or None for one that nobody answers.

    For code that refuses in another way than by an HTTP response: a WebSocket, a task, another protocol::

        except Exception as error:
            answer = answer_for(error)
            if answer is None:
                raise
            await websocket.close(code=1008, reason=answer.code or f"error {answer.status_code}")

    It knows a `KwikError`, an ``HTTPException``, a violated foreign key, a row that has changed meanwhile, and a
    database without a free connection. It logs nothing.

    The application may answer the same error in another way over HTTP. A plain `ValueError` has no answer here, and is
    a 400 there until kwik 3. A handler that the application has registered is not asked. And the code is here whether
    the setting ``ERROR_CODES`` is on or not.
    """
    answer = None
    match error:
        case KwikError():
            answer = ErrorAnswer(error.status_code, error.detail, _code_of(error), error.headers)
        case HTTPException():
            headers = None if error.headers is None else dict(error.headers)
            answer = ErrorAnswer(error.status_code, error.detail, headers=headers)
        case PoolTimeoutError():
            answer = _busy()
        case OperationalError() if _is_not_connected(error):
            answer = _busy()
        case IntegrityError() if getattr(error.orig, "sqlstate", None) in _FOREIGN_KEY_CODES:
            answer = ErrorAnswer(409, "The request conflicts with other data", "conflict")
        case StaleDataError():
            answer = ErrorAnswer(409, "The data has changed meanwhile, read it again", "data_changed")
    return answer


def _code_of(error: KwikError | type[KwikError]) -> str | None:
    """Return the code that the answer has: one that is no text is in none."""
    return error.code if isinstance(error.code, str) else None


def _busy() -> ErrorAnswer:
    """Return the answer to a request that got no database connection."""
    headers = {"Retry-After": str(RETRY_AFTER_SECONDS)}
    return ErrorAnswer(503, "The server is busy, try again later", "server_busy", headers)


def error_responses(*errors: type[KwikError]) -> dict[int | str, dict[str, Any]]:
    """
    Return the ``responses`` of a route or a router that raises `errors`, for the OpenAPI document.

    For example::

        @router.post("/orders/{order_id}/lines", responses=error_responses(OrderClosedError, StockTooLowError))

    Errors with the same status share one entry, which has an example for each. A route that has an entry for a status
    replaces the one that its router has. The codes are in the answers only when the setting ``ERROR_CODES`` is on.

    Raises:
        TypeError: If a class has no ``status_code`` or no ``detail``, as one that gives them in its ``__init__``.

    """
    by_status: dict[int, list[type[KwikError]]] = {}
    for error in errors:
        for name in ("status_code", "detail"):
            if getattr(error, name, None) is None:
                msg = f"{error.__name__} has no {name}: give it to the class, not only to its __init__"
                raise TypeError(msg)
        by_status.setdefault(int(error.status_code), []).append(error)
    return {status: _response(same) for status, same in by_status.items()}


def _response(errors: Sequence[type[KwikError]]) -> dict[str, Any]:
    """Return the entry of the errors with one status."""
    with_codes = [(error, _code_of(error)) for error in errors]
    examples = {
        code or error.__name__: {"value": {"detail": error.detail} | ({"code": code} if code is not None else {})}
        for error, code in with_codes
    }
    return {
        "model": ErrorResponse,
        "description": "; ".join(
            f"{error.detail}" if code is None else f"`{code}`: {error.detail}" for error, code in with_codes
        ),
        "content": {"application/json": {"examples": examples}},
    }
