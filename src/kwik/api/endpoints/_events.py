"""What the sign-in events of the routes have in common."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kwik.schemas import TokenPayload


def impersonator_of(token: TokenPayload | None) -> int | None:
    """Return the id of whoever impersonates the user of `token`, or None when nobody does."""
    return int(token.kwik_impersonate) if token is not None and token.kwik_impersonate else None


def acting_on(user_id: int, *, account_id: int, token: TokenPayload | None) -> dict[str, Any]:
    """
    Return the fields of an event about the account `user_id` that say who has done it, and in which session.

    `account_id` is the account of the request. The one who did it is the person behind it: during an impersonation the
    impersonator. Nobody else did it when the account is that person's own.
    """
    person = impersonator_of(token) or account_id
    return {
        "user_id": user_id,
        "by_user_id": None if person == user_id else person,
        "session_id": None if token is None else token.sid,
    }
