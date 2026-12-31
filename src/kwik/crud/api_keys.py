"""API keys: what makes them, lists them and revokes them. `kwik.routers.ApiKeyRouter` checks them."""

import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from sqlalchemy import select

from kwik._parts import PARTS, Part, handle_of
from kwik._removed_names import removed_names
from kwik._security_core import hash_api_key
from kwik.exceptions import BadRequestError, EntityNotFoundError
from kwik.models._registry import declared

from ._query import is_out_of_range

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import ColumnElement

    from kwik.models import ApiKeyColumns

    from .context import Context

# 256 bits, which nobody can try out. So the hash needs no salt, and no work that makes it slow.
_RANDOM_BYTES = 32
_SUFFIX_LENGTH = 4
# As the column has it.
_LONGEST_PREFIX = 8


@dataclass(frozen=True, slots=True)
class NewApiKey:
    """A key that was just issued: its row, and the key itself, which is stored nowhere."""

    api_key: ApiKeyColumns
    key: str = field(repr=False)


class CRUDApiKeys:
    """
    Issue, list and revoke API keys.

    Whose keys somebody may issue, see or revoke is for the caller to say. Each method flushes and leaves the commit to
    the caller.
    """

    async def issue(
        self,
        *,
        name: str,
        user_id: int,
        context: Context,
        prefix: str = "kwik_",
        expires_at: datetime | None = None,
    ) -> NewApiKey:
        """
        Make a key with which requests are those of the user, and return it with its row.

        This is the only time that the key can be shown. The row has its hash and its last four characters.

        Do not offer it to a request that has an API key itself, nor to one of an impersonation: the new key would
        outlive both.

        Args:
            name: What the key is for, at most 255 characters
            user_id: The user whose permissions the key has
            context: The session that writes the row
            prefix: What the key begins with, so that people and scanners for secrets recognise it: at most 8 printable
                ASCII characters
            expires_at: When the key stops working, with a time zone. Without it, never.

        Raises:
            BadRequestError: If the expiry has passed
            ValueError: If the prefix is too long or has another character, or if the expiry has no time zone

        """
        if len(prefix) > _LONGEST_PREFIX or not all("!" <= character <= "~" for character in prefix):
            msg = f"the prefix of a key has at most {_LONGEST_PREFIX} printable ASCII characters and no space"
            raise ValueError(msg)
        if expires_at is not None:
            if expires_at.utcoffset() is None:
                msg = "expires_at needs a time zone"
                raise ValueError(msg)
            if expires_at <= datetime.now(UTC):
                msg = "The expiry has passed"
                raise BadRequestError(msg)
        key = prefix + secrets.token_urlsafe(_RANDOM_BYTES)
        api_key = declared.ApiKey(
            user_id=user_id,
            name=name,
            prefix=prefix,
            key_hash=hash_api_key(key),
            key_suffix=key[-_SUFFIX_LENGTH:],
            expires_at=expires_at,
        )
        context.session.add(api_key)
        await context.session.flush()
        return NewApiKey(api_key, key)

    async def keys_of(self, *, user_id: int, context: Context) -> list[ApiKeyColumns]:
        """Return the keys of a user, the newest first, with those that are revoked or have expired."""
        if is_out_of_range(user_id, declared.ApiKey.user_id.type):
            return []
        statement = select(declared.ApiKey).where(declared.ApiKey.user_id == user_id)
        newest_first = statement.order_by(declared.ApiKey.created_at.desc(), declared.ApiKey.id.desc())
        return list((await context.session.scalars(newest_first)).all())

    async def revoke(self, *, key_id: int, user_id: int, context: Context) -> ApiKeyColumns:
        """
        Revoke a key of the user, which stops working with the commit, and return it.

        A key that is revoked already keeps its time.

        Raises:
            EntityNotFoundError: If there is no such key, or if it belongs to somebody else

        """
        if is_out_of_range(user_id, declared.ApiKey.user_id.type):
            raise self._no_such_key()
        return await self._revoke(key_id, context, declared.ApiKey.user_id == user_id)

    async def revoke_any(self, *, key_id: int, context: Context) -> ApiKeyColumns:
        """
        Revoke a key, whoever it belongs to, for somebody who administers them; as `revoke` in all else.

        Raises:
            EntityNotFoundError: If there is no such key

        """
        return await self._revoke(key_id, context)

    async def revoke_all_of(self, *, user_id: int, context: Context) -> int:
        """
        Revoke all keys of a user, and return how many were not revoked before.

        For an account that somebody else has had: a new password ends its sessions, and not its keys.
        """
        if is_out_of_range(user_id, declared.ApiKey.user_id.type):
            return 0
        not_revoked = declared.ApiKey.revoked_at.is_(None)
        return len(await self._revoke_those(context, declared.ApiKey.user_id == user_id, not_revoked))

    async def _revoke(self, key_id: int, context: Context, *conditions: ColumnElement[bool]) -> ApiKeyColumns:
        """Revoke the key with this id, if it meets the conditions, and return it."""
        if is_out_of_range(key_id, declared.ApiKey.id.type):
            raise self._no_such_key()
        revoked = await self._revoke_those(context, declared.ApiKey.id == key_id, *conditions)
        if not revoked:
            raise self._no_such_key()
        return revoked[0]

    async def _revoke_those(self, context: Context, *conditions: ColumnElement[bool]) -> Sequence[ApiKeyColumns]:
        """Lock the keys that meet the conditions, and set when each was revoked unless that is known."""
        # Only the keys are locked: their user comes with an outer join, for which PostgreSQL has no lock. The order
        # keeps two calls from waiting for each other.
        locked = (
            select(declared.ApiKey).where(*conditions).order_by(declared.ApiKey.id).with_for_update(of=declared.ApiKey)
        )
        # What the session has read before may be older than the lock. What it has changed is written first, or the
        # statement would overwrite it, also on the user of a key.
        await context.session.flush()
        keys = (await context.session.scalars(locked.execution_options(populate_existing=True))).all()
        now = datetime.now(UTC)
        for key in keys:
            if key.revoked_at is None:
                key.revoked_at = now
        await context.session.flush()
        return keys

    def _no_such_key(self) -> EntityNotFoundError:
        """Return the error for a key that the caller cannot have, which does not say why."""
        return EntityNotFoundError("API key not found")


_part = Part("crud_api_keys", kind=CRUDApiKeys, make=CRUDApiKeys)
PARTS[_part.name] = _part

crud_api_keys = handle_of(_part)


def use_crud_api_keys[C: CRUDApiKeys](own: C) -> C:
    """
    Let kwik use `own` for API keys, and return `crud_api_keys` with the type of `own`.

    An application calls it once, beside its models, as `use_crud_users`.

    Raises:
        TypeError: If `own` is no instance of `CRUDApiKeys`
        RuntimeError: If it was called already, or if kwik has used its own object

    """
    _part.use(own)
    return cast("C", crud_api_keys)


__all__ = ["CRUDApiKeys", "NewApiKey", "crud_api_keys", "use_crud_api_keys"]

if not TYPE_CHECKING:
    __getattr__ = removed_names(__name__, in_3_0={"_CRUDApiKeys": "kwik.crud.CRUDApiKeys"})
