"""
JWT and password-hash helpers that need no database.

``kwik.security`` re-exports each of them, so applications keep importing them from there.
"""

import contextlib
import hashlib
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Final, Literal

import bcrypt
import jwt
from pydantic import ValidationError

from kwik import schemas
from kwik.concurrency import _run_password_function
from kwik.core import BCRYPT_MAX_PASSWORD_BYTES

# Re-exported: applications configure and read the password policy through kwik.security.
from kwik.core.password_policy import configure_password_policy, password_min_length  # noqa: F401
from kwik.exceptions.base import TokenValidationError
from kwik.exceptions.users import PasswordTooLongError
from kwik.settings import _plain

if TYPE_CHECKING:
    from kwik.settings import BaseKwikSettings

ALGORITHM: Final[str] = "HS256"
SECONDS_PER_MINUTE: Final[int] = 60
# The fingerprint of an account without a password. A real one has hexadecimal digits only.
_FINGERPRINT_OF_NO_PASSWORD: Final[str] = "none"  # noqa: S105 - what stands for none


class _Claim(Enum):
    """What `create_token` has for an argument that was left out, since None says that there is no password."""

    LEFT_OUT = "left out"


def _signing_key(settings: BaseKwikSettings) -> str:
    """Return the key that signs the tokens, which a class of settings may declare as a `SecretStr`."""
    return str(_plain(settings.SECRET_KEY))


def password_fingerprint(password_hash: str | None) -> str:
    """
    Return a short fingerprint of a stored password hash.

    Tokens carry it in their ``pwd`` claim so they stop verifying once the password changes. For None, which an account
    without a password has, it is ``"none"``, which is the fingerprint of no hash: such a token ends with the first
    password.
    """
    if password_hash is None:
        return _FINGERPRINT_OF_NO_PASSWORD
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def create_token(  # noqa: PLR0913
    *,
    user_id: int,
    impersonator_user_id: int | None = None,
    session_id: str | None = None,
    expires_at: datetime | None = None,
    password_hash: str | _Claim | None = _Claim.LEFT_OUT,
    settings: BaseKwikSettings,
) -> schemas.Token:
    """
    Create OAuth2 bearer token response for user authentication.

    With ``session_id`` the token also carries ``sid`` and ``typ``, and the response reports
    ``expires_in`` in seconds.

    The token lives for ``SESSION_ACCESS_TOKEN_EXPIRE_MINUTES`` with a ``session_id`` and for
    ``ACCESS_TOKEN_EXPIRE_MINUTES`` without. ``expires_at`` replaces this expiry;
    the impersonation endpoints pass the expiry of the token they were called with, so
    impersonating and stopping never extends a token's life. ``password_hash`` is the stored
    hash of the *acting* account (the impersonator under impersonation); when given, the token
    carries its fingerprint in ``pwd`` and is refused once that account's password changes.
    None means that the account has no password: the token is refused once it gets one, and at every
    account that has one. An argument that is left out makes a token that says nothing about the password.
    A token without a session cannot be revoked, so kwik's own endpoints always pass it.

    ``impersonator_user_id`` makes it the token of an impersonation. The impersonator has to hold
    the permission ``impersonification`` and, with the privilege escalation guard on, those that
    the user holds, whichever route makes the token: kwik refuses each request with it otherwise.
    """
    has_session = session_id is not None
    minutes = settings.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES if has_session else settings.ACCESS_TOKEN_EXPIRE_MINUTES
    now = datetime.now(UTC)
    expiry = expires_at or now + timedelta(minutes=minutes)
    claims: dict[str, object] = {
        "exp": expiry,
        "sub": str(user_id),
        "kwik_impersonate": "" if impersonator_user_id is None else str(impersonator_user_id),
    }
    if not isinstance(password_hash, _Claim):
        claims["pwd"] = password_fingerprint(password_hash)
    expires_in: int | None = None
    if session_id is not None:
        claims["sid"] = session_id
        claims["typ"] = "access"
        expires_in = max(0, int((expiry - now).total_seconds()))

    access_token = jwt.encode(claims, _signing_key(settings), algorithm=ALGORITHM)

    return schemas.Token(access_token=access_token, token_type="bearer", expires_in=expires_in)  # noqa: S106


def create_refresh_token(
    *,
    user_id: int,
    session_id: str,
    token_id: str,
    expires_at: datetime,
    settings: BaseKwikSettings,
) -> str:
    """
    Encode a refresh token for one generation of a session.

    The token has no ``iat`` (PyJWT rejects an ``iat`` in the future, which breaks callers
    driving an injected clock) and ``jti`` identifies the generation, so encoding the same
    arguments twice yields the same string.
    """
    return jwt.encode(
        {
            "typ": "refresh",
            "sub": str(user_id),
            "sid": session_id,
            "jti": token_id,
            "exp": expires_at,
        },
        _signing_key(settings),
        algorithm=ALGORITHM,
    )


def decode_token(
    *,
    token: str,
    settings: BaseKwikSettings,
    token_type: Literal["access", "refresh"] = "access",  # noqa: S107
) -> schemas.TokenPayload:
    """Decode and validate a JWT, returning its payload; the token must be of ``token_type``."""
    return _decode(token, settings, token_type, verify_exp=True)


def _decode_expired_refresh_token(*, token: str, settings: BaseKwikSettings) -> schemas.TokenPayload:
    """Decode a refresh token that may have expired, which still names its session. Its signature is checked."""
    return _decode(token, settings, "refresh", verify_exp=False)


def _decode(token: str, settings: BaseKwikSettings, token_type: str, *, verify_exp: bool) -> schemas.TokenPayload:
    """Decode a token of kwik, or raise `TokenValidationError`."""
    try:
        claims = jwt.decode(token, _signing_key(settings), algorithms=[ALGORITHM], options={"verify_exp": verify_exp})
        if claims.get("typ") == "refresh":
            # Refresh tokens carry no impersonation claim; the payload schema requires one.
            claims.setdefault("kwik_impersonate", "")
        payload = schemas.TokenPayload(**claims)
    except jwt.PyJWTError, ValidationError:
        raise TokenValidationError from None
    if payload.typ != token_type:
        raise TokenValidationError
    return payload


# The hash of no account, at the cost that `get_password_hash` gives. It is not made at the first use, which would take
# the time of two checks.
_HASH_OF_NO_ACCOUNT: Final[str] = "$2b$12$cSafhuNfmS8Vg9ZaEdVsE.oCVVLKSApTHB9J/8/1tGoUy4PwwRiUm"


def burn_password_check(plain_password: str) -> None:
    """
    Spend the time of one password verification without checking anything.

    Login calls it when no account matches the email, so the response time does not reveal
    whether an email is registered.
    """
    verify_password(plain_password, _HASH_OF_NO_ACCOUNT)


def verify_password(plain_password: str, hashed_password: str | None) -> bool:
    """
    Verify plain password against bcrypt hashed password.

    None is the hash of an account without a password, for which no password is right. It takes the time of a check
    too, so the caller does not call :func:`burn_password_check` for it.

    Returns ``False`` rather than raising for malformed hashes and for passwords
    longer than :data:`~kwik.core.BCRYPT_MAX_PASSWORD_BYTES`, which bcrypt >=5.0.0
    rejects outright. A malformed hash takes the time of a check all the same, so
    that a login does not tell the account from an unknown one.
    """
    if hashed_password is None:
        burn_password_check(plain_password)
        return False
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
    except ValueError, TypeError:
        # Either the hash is malformed, or bcrypt refuses the password, as it does here again, at once.
        with contextlib.suppress(ValueError):
            bcrypt.checkpw(plain_password.encode("utf-8"), _HASH_OF_NO_ACCOUNT.encode("utf-8"))
        return False


def get_password_hash(password: str) -> str:
    """
    Generate bcrypt hash for password using direct bcrypt implementation.

    The request schemas reject over-long passwords before they reach this point;
    the check is repeated here so callers that bypass schema validation get a
    typed error instead of the bare ``ValueError`` bcrypt >=5.0.0 raises.

    Raises:
        PasswordTooLongError: If the UTF-8 encoding of ``password`` exceeds
            :data:`~kwik.core.BCRYPT_MAX_PASSWORD_BYTES`.

    """
    encoded = password.encode("utf-8")
    if len(encoded) > BCRYPT_MAX_PASSWORD_BYTES:
        raise PasswordTooLongError(len(encoded))
    return bcrypt.hashpw(encoded, bcrypt.gensalt()).decode("utf-8")


async def hash_password(password: str) -> str:
    """
    Hash ``password`` with bcrypt in a worker thread, keeping the event loop free.

    The coroutine counterpart of :func:`get_password_hash`.

    Raises:
        PasswordTooLongError: If the UTF-8 encoding of ``password`` exceeds
            :data:`~kwik.core.BCRYPT_MAX_PASSWORD_BYTES`.

    """
    return await _run_password_function(get_password_hash, password)


async def check_password(plain_password: str, hashed_password: str | None) -> bool:
    """
    Check ``plain_password`` against a bcrypt hash in a worker thread, keeping the event loop free.

    The coroutine counterpart of :func:`verify_password`: it returns ``False`` rather than raising
    for malformed hashes and over-long passwords, and for None after the time of a check.
    """
    return await _run_password_function(verify_password, plain_password, hashed_password)


async def burn_password_check_async(plain_password: str) -> None:
    """
    Spend the time of one password verification without checking anything, keeping the event loop free.

    The coroutine counterpart of :func:`burn_password_check`.
    """
    await _run_password_function(burn_password_check, plain_password)


def hash_api_key(key: str) -> str:
    """
    Return the hash of an API key as a model with `ApiKeyColumns` stores it: SHA-256, in hexadecimal digits.

    A password needs a slow hash with a salt. A key that `kwik.crud.crud_api_keys` has issued needs neither, since it
    has 256 random bits; one of your own should have at least 128.
    """
    return hashlib.sha256(key.encode()).hexdigest()


def _make_password_reset_token(*, email: str, settings: BaseKwikSettings, password_hash: str) -> tuple[str, datetime]:
    """Return the token that `generate_password_reset_token` makes, and the time until which it works."""
    if password_hash is None:
        msg = "password_hash is None: an account with no password has none that a reset token could replace"
        raise ValueError(msg)
    now = datetime.now(tz=UTC)
    expires = now + timedelta(minutes=settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES)
    claims = {
        "typ": "reset",
        "exp": expires.timestamp(),
        "nbf": now,
        "sub": email,
        "pwd": password_fingerprint(password_hash),
    }
    return jwt.encode(claims, _signing_key(settings), algorithm=ALGORITHM), expires


def generate_password_reset_token(*, email: str, settings: BaseKwikSettings, password_hash: str) -> str:
    """
    Generate a self-invalidating JWT password reset token.

    Embeds a fingerprint ("pwd") of the user's current hashed password so the
    token stops verifying once the password changes. Its type ("typ") is "reset", so
    that no other token passes for one, nor it for another. It works for ``PASSWORD_RESET_TOKEN_EXPIRE_MINUTES``.

    Raises:
        ValueError: If ``password_hash`` is None, as for an account without a password

    """
    token, _ = _make_password_reset_token(email=email, settings=settings, password_hash=password_hash)
    return token


def _make_invitation_token(*, user_id: int, email: str, settings: BaseKwikSettings) -> tuple[str, datetime]:
    """
    Return a token with which somebody sets a first password, and the time until which it works, to the second.

    It names the account by its id and its email, so it is for nobody who gets one of the two later. It says nothing
    about the password, since it is for an account that has none. Its type ("typ") is "invite", so that no other token
    passes for one, nor it for another.
    """
    now = datetime.now(tz=UTC)
    expires = (now + timedelta(minutes=settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES)).replace(microsecond=0)
    claims = {"typ": "invite", "exp": expires, "nbf": now, "sub": str(user_id), "email": email}
    return jwt.encode(claims, _signing_key(settings), algorithm=ALGORITHM), expires
