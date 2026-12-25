"""What the exceptions of kwik say of themselves in a log, a traceback or a task."""

from __future__ import annotations

import pytest

from kwik.exceptions import BadRequestError, EntityNotFoundError, KwikError
from kwik.exceptions.auth import InvalidBearerTokenError

TEXT = "Shelf 7 does not exist"
TEAPOT = 418


@pytest.mark.parametrize(
    "error",
    [KwikError(TEAPOT, TEXT), EntityNotFoundError(TEXT), BadRequestError(TEXT), InvalidBearerTokenError(detail=TEXT)],
    ids=lambda error: type(error).__name__,
)
def test_an_error_says_what_it_tells_the_client(error: KwikError) -> None:
    """The text of an error is its detail."""
    assert str(error) == TEXT
