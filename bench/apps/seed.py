"""
Fill an empty database with what the scenarios read and change.

It serves both versions: kwik's sync database functions are the same in both. The settings come from the environment,
as those of the server do; `BENCH_GROUPS` is the number of groups of items.
"""

import os

from real import Item
from sqlalchemy import insert, literal, select, text

from kwik.core.enum import Permissions
from kwik.database import create_engine, create_session_factory, session_scope
from kwik.models import Base, Permission, Role, RolePermission, User, UserRole
from kwik.security import get_password_hash
from kwik.settings import BaseKwikSettings

USERS = 1000
ITEMS_PER_GROUP = 500

settings = BaseKwikSettings()
engine = create_engine(settings)
Base.metadata.create_all(engine)

with session_scope(session=create_session_factory(engine)(), commit=True) as session:
    # Into the tables: SQLAlchemy's insert of many `User` objects fails on the hybrid property `User.permissions`.
    admin_id = session.scalar(
        insert(User.__table__).returning(User.id),
        {
            "name": "admin",
            "surname": "admin",
            "email": settings.FIRST_SUPERUSER,
            "hashed_password": get_password_hash(settings.FIRST_SUPERUSER_PASSWORD),
        },
    )
    session.execute(
        insert(User.__table__),
        [
            {"name": f"name {n}", "surname": f"surname {n}", "email": f"user{n}@example.com", "hashed_password": "-"}
            for n in range(1, USERS)
        ],
    )
    # The admin alone has a role, which grants every permission.
    role_id = session.scalar(insert(Role).returning(Role.id), {"name": "admin", "creator_user_id": admin_id})
    session.execute(insert(UserRole), {"user_id": admin_id, "role_id": role_id, "creator_user_id": admin_id})
    session.execute(insert(Permission), [{"name": name.value, "creator_user_id": admin_id} for name in Permissions])
    session.execute(
        insert(RolePermission).from_select(
            ["role_id", "permission_id", "creator_user_id"],
            select(literal(role_id), Permission.id, literal(admin_id)),
        )
    )
    if groups := int(os.environ["BENCH_GROUPS"]):
        session.execute(
            insert(Item),
            [
                {"group_id": group_id, "name": f"item {n}", "quantity": 0}
                for group_id in range(1, groups + 1)
                for n in range(ITEMS_PER_GROUP)
            ],
        )

with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
    # Now, so that autovacuum does not do it during a run.
    connection.execute(text("VACUUM ANALYZE"))
engine.dispose()
