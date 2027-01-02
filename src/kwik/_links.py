"""
The tokens of the two links with which somebody sets a password: that for a forgotten one, and that of an invitation.

`kwik.security` has the public functions for each of them. The routes for a new password take both.
"""

from typing import TYPE_CHECKING, Any, NamedTuple, cast

import jwt

from kwik._security_core import ALGORITHM, _signing_key, password_fingerprint
from kwik.crud import crud_users
from kwik.crud.users import _account_of_reset, _expect_reset, _forget_reset_token, _passes_as_active
from kwik.database import _connection_given_back

if TYPE_CHECKING:
    from kwik.crud import MaybeUserCtx
    from kwik.settings import BaseKwikSettings


def _is_reset_token(claims: dict[str, Any]) -> bool:
    """
    Return whether the claims of a decoded token are those of a password reset token.

    One without ``typ`` may come from kwik 1.18, whose reset tokens have none and are valid for 48 hours. The only
    other tokens without it are the access tokens that belong to no session, and each of those carries
    ``kwik_impersonate``, which a reset token never does.
    """
    if "typ" not in claims:
        return "kwik_impersonate" not in claims
    return claims["typ"] == "reset"


def _is_invitation(claims: dict[str, Any]) -> bool:
    """Return whether the claims of a decoded token are those of an invitation, which has always had a ``typ``."""
    return claims.get("typ") == "invite"


def _claims_of(token: str, settings: BaseKwikSettings) -> dict[str, Any]:
    """Return what the token of a link says, whatever kind it is, or nothing if it is not valid."""
    try:
        return jwt.decode(token, _signing_key(settings), algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return {}


async def _check_reset(claims: dict[str, Any], context: MaybeUserCtx) -> str | None:
    """Do what `kwik.security.verify_password_reset_token` describes, for a token that was decoded."""
    _forget_reset_token(context.session)
    if not _is_reset_token(claims):
        return None

    email = claims.get("sub")
    fingerprint = claims.get("pwd")
    if email is None or fingerprint is None:
        return None

    async with _connection_given_back(context.session):
        user = await crud_users.get_by_email(email=email, context=context)
    if user is None or not user.is_active:
        return None

    # A token that says "no password" would fit an account without one, and a reset replaces a password.
    if user.hashed_password is None or password_fingerprint(user.hashed_password) != fingerprint:
        return None

    _expect_reset(user, context.session)
    return email


async def _check_invitation(claims: dict[str, Any], context: MaybeUserCtx) -> tuple[int, str] | None:
    """Do what `kwik.security.verify_invitation_token` describes, for a token that was decoded."""
    if not _is_invitation(claims):
        return None
    try:
        user_id = int(claims["sub"])
    except KeyError, ValueError:
        return None

    async with _connection_given_back(context.session):
        # With the `select_options`: `is_active` of an application may read them.
        user = await crud_users.get(entity_id=user_id, context=context)
    if user is None or not _passes_as_active(user, crud_users):
        return None
    if user.hashed_password is not None or user.email != claims.get("email"):
        return None
    return user_id, user.email


class _Link(NamedTuple):
    """Whose password a link sets that works."""

    email: str
    user_id: int
    # Whether it is the first one, and otherwise it replaces one that was forgotten.
    is_invitation: bool


async def _check_link(token: str, settings: BaseKwikSettings, context: MaybeUserCtx) -> _Link | None:
    """
    Verify the token of a link, whichever of the two kinds it is, or return None for a link that does not work.

    The routes for a new password take both, so that one page of the application serves both links.
    """
    claims = _claims_of(token, settings)
    if _is_invitation(claims):
        invited = await _check_invitation(claims, context)
        return None if invited is None else _Link(email=invited[1], user_id=invited[0], is_invitation=True)
    email = await _check_reset(claims, context)
    if email is None:
        return None
    # A token that is right leaves the id there.
    user_id = cast("int", _account_of_reset(context.session))
    return _Link(email=email, user_id=user_id, is_invitation=False)
