"""The schema of the answer to an error."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class ErrorResponse(BaseModel):
    """What an error is answered with: the code only if the setting ``ERROR_CODES`` is on and the error has one."""

    detail: str | dict[str, Any] | list[Any]
    code: str | None = None
