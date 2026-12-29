"""What the exceptions of kwik say of themselves, and how an application makes some of its own."""

from __future__ import annotations

import copy
import inspect
import json
import pickle
import re
from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest

import kwik.exceptions
from kwik.exceptions import (
    AuthenticationFailedError,
    BadRequestError,
    DuplicatedEntityError,
    EntityNotFoundError,
    InvalidBearerTokenError,
    KwikError,
    PasswordTooLongError,
    SessionRevokedError,
    TooManyRequestsError,
)

TEXT = "Shelf 7 does not exist"
TEAPOT = 418
CLOSED = "The order is closed"
CLOSED_CODE = "order_closed"
OTHER_CODE = "order_paid"
HEADERS = {"X-Order": "7"}
A_NUMBER = 42
# Status, detail, headers, text and `args` of each error in kwik 2.8.0, without an argument and with "x".
OF_2_8 = json.loads((Path(__file__).parent / "data" / "errors_2_8.json").read_text("utf-8"))
# What they need besides the detail.
ARGUMENTS: dict[str, tuple[object, ...]] = {"TooManyRequestsError": (3,)}


class OrderClosedError(KwikError):
    """An error of an application that says everything in its class."""

    status_code = HTTPStatus.CONFLICT
    detail = CLOSED
    code = CLOSED_CODE


class OldError(KwikError):
    """An error of an application as they were written before 2.9."""

    def __init__(self, order_id: int) -> None:
        """Keep the id."""
        super().__init__(status_code=HTTPStatus.GONE, detail=f"Order {order_id} is gone", headers=HEADERS)
        self.order_id = order_id


class OrderNotFoundError(EntityNotFoundError):
    """An error of an application that changes one of kwik's."""

    detail = "Order not found"
    code = "order_not_found"


def of_kwik() -> dict[str, type[KwikError]]:
    """Return the errors of kwik by their names."""
    return {
        name: value
        for name, value in vars(kwik.exceptions).items()
        if inspect.isclass(value) and issubclass(value, KwikError) and value is not KwikError
    }


def shown(error: KwikError) -> list[Any]:
    """Return what an error says, as the reference has it."""
    return [error.status_code, error.detail, error.headers, str(error), list(error.args)]


@pytest.mark.parametrize(
    "error",
    [KwikError(TEAPOT, TEXT), EntityNotFoundError(TEXT), BadRequestError(TEXT), InvalidBearerTokenError(detail=TEXT)],
    ids=lambda error: type(error).__name__,
)
def test_an_error_says_what_it_tells_the_client(error: KwikError) -> None:
    """The text of an error is its detail."""
    assert str(error) == TEXT


@pytest.mark.parametrize("name", OF_2_8)
def test_the_errors_of_kwik_say_what_they_said_in_2_8(name: str) -> None:
    """Without an argument, and with a text as the detail."""
    error, arguments = of_kwik()[name], ARGUMENTS.get(name, ())

    assert [*shown(error(*arguments)), *shown(error(*arguments, "x"))] == OF_2_8[name]


@pytest.mark.parametrize("name", of_kwik())
def test_the_code_of_an_error_of_kwik_is_its_name(name: str) -> None:
    """In snake case and without `Error`. A session that was revoked is an invalid token, as its text says too."""
    named = "InvalidBearerTokenError" if name == SessionRevokedError.__name__ else name

    assert of_kwik()[name].code == re.sub(r"(?<!^)(?=[A-Z])", "_", named.removesuffix("Error")).lower()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OrderClosedError(), (HTTPStatus.CONFLICT, CLOSED, CLOSED_CODE, None)),
        (OrderClosedError(TEXT), (HTTPStatus.CONFLICT, TEXT, CLOSED_CODE, None)),
        (OrderClosedError(detail=TEXT), (HTTPStatus.CONFLICT, TEXT, CLOSED_CODE, None)),
        (OrderClosedError({"order": 7}), (HTTPStatus.CONFLICT, {"order": 7}, CLOSED_CODE, None)),
        (OrderClosedError(code=OTHER_CODE), (HTTPStatus.CONFLICT, CLOSED, OTHER_CODE, None)),
        (OrderClosedError(TEXT, status_code=TEAPOT), (TEAPOT, TEXT, CLOSED_CODE, None)),
        (OrderClosedError(headers=HEADERS), (HTTPStatus.CONFLICT, CLOSED, CLOSED_CODE, HEADERS)),
        (OrderClosedError(TEAPOT, TEXT), (TEAPOT, TEXT, CLOSED_CODE, None)),
        (OrderClosedError(None), (HTTPStatus.CONFLICT, CLOSED, CLOSED_CODE, None)),
        (KwikError(TEAPOT, TEXT, HEADERS), (TEAPOT, TEXT, None, HEADERS)),
        (KwikError(TEAPOT, detail=TEXT), (TEAPOT, TEXT, None, None)),
        (KwikError(status_code=TEAPOT, detail=TEXT, code=OTHER_CODE), (TEAPOT, TEXT, OTHER_CODE, None)),
        (KwikError(TEXT, status_code=TEAPOT), (TEAPOT, TEXT, None, None)),
        (OldError(7), (HTTPStatus.GONE, "Order 7 is gone", None, HEADERS)),
        (OrderNotFoundError(), (HTTPStatus.NOT_FOUND, "Order not found", "order_not_found", None)),
        (OrderNotFoundError(TEXT), (HTTPStatus.NOT_FOUND, TEXT, "order_not_found", None)),
        # One argument is the detail, also a number.
        (EntityNotFoundError(A_NUMBER), (HTTPStatus.NOT_FOUND, A_NUMBER, "entity_not_found", None)),
        (BadRequestError(code=OTHER_CODE), (HTTPStatus.BAD_REQUEST, "Bad request", OTHER_CODE, None)),
        # Nothing to say is allowed, as before there were classes that say it.
        (KwikError(TEAPOT, None), (TEAPOT, None, None, None)),  # type: ignore[arg-type] - as an old call
        (KwikError(status_code=TEAPOT), (TEAPOT, None, None, None)),
    ],
)
def test_an_error_takes_what_is_given_and_the_rest_from_its_class(error: KwikError, expected: tuple[object]) -> None:
    """The class says the status, the detail, the code and the headers, and each can be given at the raise."""
    assert (error.status_code, error.detail, error.code, error.headers) == expected


@pytest.mark.parametrize(
    ("arguments", "given", "says"),
    [
        ((), {}, "KwikError has no status_code"),
        ((TEXT,), {}, "KwikError has no status_code"),
        ((TEAPOT, TEXT), {"kode": "x"}, "kode"),
    ],
)
def test_an_error_without_a_status_fails_where_it_is_raised(
    arguments: tuple[object], given: dict[str, object], says: str
) -> None:
    """The text names the class and what it lacks."""
    with pytest.raises(TypeError, match=says):
        KwikError(*arguments, **given)  # type: ignore[call-overload] - what a checker would refuse


def test_a_header_that_one_error_gets_is_not_in_the_next() -> None:
    """An application may add a header to an error that it has caught."""
    first = InvalidBearerTokenError()
    assert first.headers is not None
    first.headers["Set-Cookie"] = "session="

    assert InvalidBearerTokenError().headers == {"WWW-Authenticate": 'Bearer error="invalid_token"'}


@pytest.mark.parametrize("copied", [copy.copy, lambda error: pickle.loads(pickle.dumps(error))])  # noqa: S301 - its own
@pytest.mark.parametrize(
    "error", [OrderClosedError(TEXT, code=OTHER_CODE), OrderNotFoundError(), BadRequestError(TEXT)]
)
def test_a_copy_of_an_error_says_the_same(copied: Any, error: KwikError) -> None:  # noqa: ANN401 - either way
    """Also one that went to another process and came back."""
    again = copied(error)

    assert type(again) is type(error)
    assert (shown(again), again.code) == (shown(error), error.code)


def test_the_errors_with_data_of_their_own_keep_it() -> None:
    """Their arguments are those of 2.8."""
    limited = TooManyRequestsError(2.5, TEXT)

    assert (limited.detail, limited.headers) == (TEXT, {"Retry-After": "3"})
    assert DuplicatedEntityError(constraint="uq_name").constraint == "uq_name"
    assert AuthenticationFailedError(reason="password", user_id=A_NUMBER).user_id == A_NUMBER
    assert PasswordTooLongError(80).detail == "Password must not exceed 72 bytes when UTF-8 encoded (got 80)"
