"""Statements of SQLAlchemy with many rows work for each of kwik's models."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import insert, inspect, select, update

from kwik.models import ApiKey, Permission, Role, RolePermission, User, UserRole
from kwik.security import get_password_hash

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from kwik.database import KwikAsyncSession
    from kwik.models import Base

    type Row = dict[str, object]

NAMES = ("bulk-one", "bulk-two")
UNUSED_HASH = get_password_hash("nobody-has-this-password")
CHANGED = "changed"


async def rows_of(model: type[Base], session: KwikAsyncSession, admin: User) -> list[Row]:
    """Return a new row of `model` for each of `NAMES`, and add the roles and permissions that they link."""
    made = {"creator_user_id": admin.id}
    if model is User:
        return [
            {"name": name, "surname": name, "email": f"{name}@example.com", "hashed_password": UNUSED_HASH}
            for name in NAMES
        ]
    if model is ApiKey:
        return [{"user_id": admin.id, "name": name, "key_hash": name, "key_suffix": name[-4:]} for name in NAMES]
    if model in {Role, Permission}:
        return [{"name": name, **made} for name in NAMES]
    roles = [Role(name=name, **made) for name in NAMES]
    permission = Permission(name=NAMES[0], **made)
    session.add_all([*roles, permission])
    await session.flush()
    if model is UserRole:
        return [{"user_id": admin.id, "role_id": role.id, **made} for role in roles]
    return [{"role_id": role.id, "permission_id": permission.id, **made} for role in roles]


async def insert_list(model: type[Base], rows: list[Row], session: KwikAsyncSession) -> None:
    """Insert with the rows as parameters."""
    await session.execute(insert(model), rows)


async def insert_returning(model: type[Base], rows: list[Row], session: KwikAsyncSession) -> None:
    """Insert with the rows as parameters, and get the objects back."""
    objects: Sequence[Base] = (await session.scalars(insert(model).returning(model), rows)).all()
    assert [type(one) for one in objects] == [model for _ in rows]


async def insert_values(model: type[Base], rows: list[Row], session: KwikAsyncSession) -> None:
    """Insert with the rows in the statement."""
    await session.execute(insert(model).values(rows))


@pytest.mark.parametrize("insert_rows", [insert_list, insert_returning, insert_values])
@pytest.mark.parametrize("model", [User, Role, Permission, UserRole, RolePermission, ApiKey])
async def test_rows_are_inserted_and_updated(
    session: KwikAsyncSession, admin_user: User, model: type[Base], insert_rows: Callable[..., object]
) -> None:
    """Each way to insert a list of rows writes them, and an update takes a list of rows by their primary keys."""
    rows = await rows_of(model, session, admin_user)
    before = set(await session.scalars(select(model.id)))

    await insert_rows(model, rows, session)

    columns = [getattr(model, name) for name in rows[0]]
    new = select(model.id, *columns).where(model.id.not_in(before)).order_by(model.id)
    written = (await session.execute(new)).mappings().all()
    assert [{name: row[name] for name in rows[0]} for row in written] == rows

    # A value for a column of the model that is text, or else for the one that says who has changed the row.
    has_name = "name" in inspect(model).columns
    column, value = ("name", CHANGED) if has_name else ("last_modifier_user_id", admin_user.id)
    changes = [{"id": row["id"], column: f"{value}-{row['id']}" if has_name else value} for row in written]
    await session.execute(update(model), changes)

    changed = select(model.id, getattr(model, column)).where(model.id.not_in(before)).order_by(model.id)
    assert [dict(row) for row in (await session.execute(changed)).mappings()] == changes
