"""API keys: what makes them, lists them and revokes them. `kwik.routers.ApiKeyRouter` checks them."""

import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Final, cast

from sqlalchemy import inspect, select

from kwik._parts import PARTS, Part, handle_of
from kwik._removed_names import removed_names
from kwik._security_core import hash_api_key
from kwik.exceptions import BadRequestError, EntityNotFoundError
from kwik.models import ApiKeyColumns
from kwik.models._registry import declared_model, refuse_other_model

from ._generics import ModelAttribute, types_for
from ._query import is_out_of_range
from ._values import refuse_columns, who_writes

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from fastapi.requests import HTTPConnection
    from sqlalchemy import ColumnElement

    from .context import Context

# 256 bits, which nobody can try out. So the hash needs no salt, and no work that makes it slow.
_RANDOM_BYTES = 32
_SUFFIX_LENGTH = 4
# As the column has it.
_LONGEST_PREFIX = 8
# The arguments of `issue` that are columns too.
_ARGUMENTS: Final = frozenset({"expires_at", "name", "prefix", "user_id"})
_NO_CLASS = (
    "A class for API keys names the class that has the table: class AppApiKeys(CRUDApiKeys[ApiKey]), or none, as "
    "class AppApiKeys(CRUDApiKeys)"
)


@dataclass(frozen=True, slots=True)
class NewApiKey[K: ApiKeyColumns = ApiKeyColumns]:
    """A key that was just issued: its row, and the key itself, which is stored nowhere."""

    api_key: K
    key: str = field(repr=False)


class CRUDApiKeys[K: ApiKeyColumns = ApiKeyColumns]:
    """
    Issue, list and revoke API keys, and with `check` refuse one at its use.

    Whose keys somebody may issue, see or revoke is for the caller to say. Each method that writes flushes and leaves
    the commit to the caller. Where the class for the keys has the audit columns of kwik, the method notes the user of
    its context, as `AutoCRUD` does.
    """

    if TYPE_CHECKING:
        model: type[K]
    else:
        model = ModelAttribute()

    def __init__(self) -> None:
        """
        Find the class for the keys: the one that the class names in brackets, or else the one of the application.

        Raises:
            ValueError: If it names something else than a class

        """
        self.model = self._model_from(type(self))

    def _model_from(self, annotation: object) -> type[K]:
        """Return the class for the keys of a class, or of one with types in brackets."""
        (model,) = types_for(CRUDApiKeys, annotation, model_at=0, example=_NO_CLASS)
        return declared_model(model)

    async def issue(  # noqa: PLR0913 - what a key has, each by its name
        self,
        *,
        name: str,
        user_id: int,
        context: Context[Any],
        prefix: str = "kwik_",
        expires_at: datetime | None = None,
        columns: Mapping[str, object] | None = None,
    ) -> NewApiKey[K]:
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
            columns: Values for the columns of the application, by the names of their attributes. They are written as
                they are, so do not hand on what a client has sent under names of its choice.

        Raises:
            BadRequestError: If the expiry has passed
            TypeError: If `columns` names a column that kwik has or sets, audit columns among them, or what is no
                column of the class
            ValueError: If the prefix is too long or has another character, or if the expiry has no time zone

        """
        own = dict(columns or {})
        self._refuse_columns(own)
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
        api_key = self.model(
            user_id=user_id,
            name=name,
            prefix=prefix,
            key_hash=hash_api_key(key),
            key_suffix=key[-_SUFFIX_LENGTH:],
            expires_at=expires_at,
            **own,
            **self._who_writes("creator_user_id", context),
        )
        context.session.add(api_key)
        await context.session.flush()
        return NewApiKey(api_key, key)

    def _who_writes(self, column: str, context: Context[Any]) -> dict[str, int]:
        """Return who writes a key, as a value for an audit column of the class, as `who_writes` does."""
        return who_writes(column, kept=column in inspect(self.model).columns, context=context)

    def _refuse_columns(self, columns: Mapping[str, object]) -> None:
        """Raise a `TypeError` for a name that is no column of the application."""

        def said_of_kwiks(taken: list[str]) -> str:
            msg = f"kwik sets these columns itself: {', '.join(taken)}"
            if arguments := [f"`{name}`" for name in taken if name in _ARGUMENTS]:
                *others, last = arguments
                said = f"{', '.join(others)} and {last} are arguments" if others else f"{last} is an argument"
                msg = f"{msg}; {said} of `issue`"
            return msg

        refuse_columns(columns, self.model, said_of_kwiks)

    async def check(self, api_key: K, request: HTTPConnection) -> None:
        """
        Refuse, by raising, a request with a key that is valid. It does nothing: override it, as for scopes.

        `verify_api_key` awaits it at each request with an API key, once the key was found, is not revoked, has not
        expired and its user is active. What it raises is the answer, as an ``AccessDeniedError``. The key does not
        count as used then, and kwik has committed nothing before. Override it with ``async def``.

        ``async_object_session(api_key)`` is the session of the request. With ``RECORD_AUDIT_USER`` the user of the key
        is its audit user. What is written for a key that passes is committed before the endpoint, or with the request
        if the session was in a transaction before. For a key that is refused it is rolled back with the request; code
        that catches the error of `verify_api_key` and goes on rolls back itself.

        Args:
            api_key: The row of the key, with its user
            request: The request that has the key

        """

    async def keys_of(self, *, user_id: int, context: Context[Any]) -> list[K]:
        """Return the keys of a user, the newest first, with those that are revoked or have expired."""
        if is_out_of_range(user_id, self.model.user_id.type):
            return []
        statement = select(self.model).where(self.model.user_id == user_id)
        newest_first = statement.order_by(self.model.created_at.desc(), self.model.id.desc())
        return list((await context.session.scalars(newest_first)).all())

    async def revoke(self, *, key_id: int, user_id: int, context: Context[Any]) -> K:
        """
        Revoke a key of the user, which stops working with the commit, and return it.

        A key that is revoked already keeps its time, and who is noted as having changed it.

        Raises:
            EntityNotFoundError: If there is no such key, or if it belongs to somebody else

        """
        if is_out_of_range(user_id, self.model.user_id.type):
            raise self._no_such_key()
        return await self._revoke(key_id, context, self.model.user_id == user_id)

    async def revoke_any(self, *, key_id: int, context: Context[Any]) -> K:
        """
        Revoke a key, whoever it belongs to, for somebody who administers them; as `revoke` in all else.

        Raises:
            EntityNotFoundError: If there is no such key

        """
        return await self._revoke(key_id, context)

    async def revoke_all_of(self, *, user_id: int, context: Context[Any]) -> int:
        """
        Revoke all keys of a user, and return how many were not revoked before.

        For an account that somebody else has had: a new password ends its sessions, and not its keys.
        """
        if is_out_of_range(user_id, self.model.user_id.type):
            return 0
        not_revoked = self.model.revoked_at.is_(None)
        return len(await self._revoke_those(context, self.model.user_id == user_id, not_revoked))

    async def _revoke(self, key_id: int, context: Context[Any], *conditions: ColumnElement[bool]) -> K:
        """Revoke the key with this id, if it meets the conditions, and return it."""
        if is_out_of_range(key_id, self.model.id.type):
            raise self._no_such_key()
        revoked = await self._revoke_those(context, self.model.id == key_id, *conditions)
        if not revoked:
            raise self._no_such_key()
        return revoked[0]

    async def _revoke_those(self, context: Context[Any], *conditions: ColumnElement[bool]) -> Sequence[K]:
        """Lock the keys that meet the conditions, and set when each was revoked unless that is known."""
        # Only the keys are locked: their user comes with an outer join, for which PostgreSQL has no lock. The order
        # keeps two calls from waiting for each other.
        locked = select(self.model).where(*conditions).order_by(self.model.id).with_for_update(of=self.model)
        # What the session has read before may be older than the lock. What it has changed is written first, or the
        # statement would overwrite it, also on the user of a key.
        await context.session.flush()
        keys = (await context.session.scalars(locked.execution_options(populate_existing=True))).all()
        revoked = {"revoked_at": datetime.now(UTC), **self._who_writes("last_modifier_user_id", context)}
        for key in keys:
            if key.revoked_at is None:
                for name, value in revoked.items():
                    setattr(key, name, value)
        await context.session.flush()
        return keys

    def _no_such_key(self) -> EntityNotFoundError:
        """Return the error for a key that the caller cannot have, which does not say why."""
        return EntityNotFoundError("API key not found")


_part = Part[CRUDApiKeys](
    "crud_api_keys", kind=CRUDApiKeys, make=CRUDApiKeys, check=partial(refuse_other_model, "api_keys")
)
PARTS[_part.name] = _part

crud_api_keys = handle_of(_part)


def use_crud_api_keys[C: CRUDApiKeys[Any]](own: C) -> C:
    """
    Let kwik use `own` for API keys, and return `crud_api_keys` with the type of `own`.

    An application calls it once, beside its models, as `use_crud_users`.

    Raises:
        TypeError: If `own` is no instance of `CRUDApiKeys`, or if its class is for another one than the application's
            ``ApiKey``
        ModelNotDeclaredError: If the application has no class for the table ``api_keys``
        RuntimeError: If it was called already, or if kwik has used its own object

    """
    _part.use(own)
    return cast("C", crud_api_keys)


__all__ = ["CRUDApiKeys", "NewApiKey", "crud_api_keys", "use_crud_api_keys"]

if not TYPE_CHECKING:
    __getattr__ = removed_names(__name__, in_3_0={"_CRUDApiKeys": "kwik.crud.CRUDApiKeys"})
