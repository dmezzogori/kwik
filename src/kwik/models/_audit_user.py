"""
Who has written a row: two events of the models that put the audit user of the session on it.

`kwik.database.set_audit_user` says who that is. The events come for each row right before its ``INSERT`` or ``UPDATE``,
when the keys that come from relationships are there too. ``propagate`` makes them those of each model, also of one that
is defined later.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy.orm import attributes

from kwik.database import _AUDIT_USER_KEY

from .base import Base

if TYPE_CHECKING:
    from sqlalchemy import Connection
    from sqlalchemy.orm import InstanceState, Mapper

_CREATOR = "creator_user_id"
_MODIFIER = "last_modifier_user_id"


def _audit_user_of(state: InstanceState[Base]) -> int | None:
    """Return the audit user of the session that writes the row, if there is one."""
    session = state.session
    return None if session is None else session.info.get(_AUDIT_USER_KEY)


@event.listens_for(Base, "before_insert", propagate=True)
def _note_the_creator(mapper: Mapper[Base], _connection: Connection, row: Base) -> None:
    """Set who creates the row, unless somebody has set that, be it to None."""
    state = attributes.instance_state(row)
    user_id = _audit_user_of(state)
    if user_id is not None and _CREATOR in mapper.column_attrs and _CREATOR not in state.dict:
        setattr(row, _CREATOR, user_id)


@event.listens_for(Base, "before_update", propagate=True)
def _note_the_modifier(mapper: Mapper[Base], _connection: Connection, row: Base) -> None:
    """
    Set who changes the row, unless somebody has set that, be it to the value that it has already.

    The event comes for a row whose relationships alone have changed too, which gets no ``UPDATE`` and must not get one
    by this. So a column has to have another value.
    """
    state = attributes.instance_state(row)
    user_id = _audit_user_of(state)
    if user_id is None or _MODIFIER not in mapper.column_attrs or _MODIFIER in state.committed_state:
        return
    if any(
        name in mapper.column_attrs and state.get_history(name, attributes.PASSIVE_NO_INITIALIZE).has_changes()
        for name in tuple(state.committed_state)
    ):
        setattr(row, _MODIFIER, user_id)
