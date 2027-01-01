"""
Who has issued and revoked an API key, and what a use of one writes, for classes for the keys with audit columns.

Those are kwik's, or a time of the last change of the application's own.

The application runs in a process of its own, with an empty database, since its classes belong to the process. So the
tests run with both sets of models.
"""

from typing import TYPE_CHECKING

import pytest

from tests.testing.inner_run import OUTER_POSTGRES

if TYPE_CHECKING:
    from tests.own_models.conftest import Application

MODELS = """
from kwik.models import ApiKeyColumns, Base, RecordInfoMixin
from kwik.models.plain import Permission, Role, User


class ApiKey(ApiKeyColumns, RecordInfoMixin, Base):
    __tablename__ = "api_keys"
"""

CONFTEST = f"""
import os

import pytest

import myapp.models

pytest_plugins = ("kwik.testing.fixtures",)

{OUTER_POSTGRES}
"""

# A route of the application that an API key opens, and a request to it.
ROUTES = """
from kwik.applications import Kwik
from kwik.dependencies import ApiKeyContext
from kwik.routers import ApiKeyRouter
from kwik.testing import KwikClient
from kwik.testing.fixtures import bind_app_sessions

router = ApiKeyRouter(prefix="/keys")


@router.get("/owner")
async def owner_of_the_key(context: ApiKeyContext) -> int:
    return context.user.id


async def send(session, settings, key):
    app = Kwik(settings=settings, api_router=router).app
    async with bind_app_sessions(app, session), KwikClient(app) as client:
        return await client.get("/api/v1/keys/owner", headers={"X-API-Key": key})
"""

# Classes whose time of the last change is no column that an update can set.
AN_EXPRESSION = """
from sqlalchemy import func
from sqlalchemy.orm import column_property

from kwik.models import ApiKeyColumns, Base
from kwik.models.plain import Permission, Role, User


class ApiKey(ApiKeyColumns, Base):
    __tablename__ = "api_keys"


ApiKey.last_modification_time = column_property(func.coalesce(ApiKey.revoked_at, ApiKey.created_at))
"""

A_COMPUTED_COLUMN = """
from datetime import datetime

from sqlalchemy import Computed, DateTime
from sqlalchemy.orm import Mapped, mapped_column

from kwik.models import ApiKeyColumns, Base
from kwik.models.plain import Permission, Role, User


class ApiKey(ApiKeyColumns, Base):
    __tablename__ = "api_keys"

    last_modification_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), Computed("revoked_at", persisted=True)
    )
"""

THE_USE = """
from myapp.routes import send

from kwik.crud import crud_api_keys


async def test_the_use_of_a_key(session, settings, admin_context, admin_user):
    issued = await crud_api_keys.issue(name="till", user_id=admin_user.id, context=admin_context)

    answer = await send(session, settings, issued.key)

    assert answer.json() == admin_user.id, answer.text
    await session.refresh(issued.api_key)
    assert issued.api_key.last_used_at is not None
"""

KEYS = """
import pytest
from myapp.routes import send
from sqlalchemy.exc import IntegrityError

from kwik.crud import Context, CRUDApiKeys, crud_api_keys
from kwik.database import set_audit_user
from kwik.testing import using


async def issue(context, owner):
    return await crud_api_keys.issue(name="till", user_id=owner.id, context=context)


def who(key):
    return (key.creator_user_id, key.last_modifier_user_id)


async def test_who_has_issued_a_key(admin_context, admin_user, regular_user):
    key = (await issue(admin_context, regular_user)).api_key

    assert key.user_id == regular_user.id
    assert who(key) == (admin_user.id, None)


async def test_who_has_revoked_a_key(session, admin_context, admin_user, regular_user, user_factory):
    other = await user_factory()
    first, second, third = [(await issue(admin_context, regular_user)).api_key for _ in range(3)]

    await crud_api_keys.revoke(key_id=first.id, user_id=regular_user.id, context=Context(session, regular_user))
    await crud_api_keys.revoke_any(key_id=second.id, context=admin_context)
    assert await crud_api_keys.revoke_all_of(user_id=regular_user.id, context=Context(session, other)) == 1

    for key in (first, second, third):
        await session.refresh(key)
    assert [who(key) for key in (first, second, third)] == [
        (admin_user.id, regular_user.id),
        (admin_user.id, admin_user.id),
        (admin_user.id, other.id),
    ]
    # Revoking it again changes nothing, neither the time nor who has done it.
    await crud_api_keys.revoke_any(key_id=first.id, context=Context(session, other))
    await session.refresh(first)
    assert first.last_modifier_user_id == regular_user.id


async def test_a_context_without_a_user(session, admin_user, regular_user):
    nobody = Context(session=session, user=None)
    set_audit_user(session, admin_user.id)
    first, second = [(await issue(nobody, regular_user)).api_key for _ in range(2)]
    assert who(first) == (admin_user.id, None)

    set_audit_user(session, None)
    await crud_api_keys.revoke_any(key_id=first.id, context=nobody)
    set_audit_user(session, regular_user.id)
    await crud_api_keys.revoke_any(key_id=second.id, context=nobody)

    assert who(first) == (admin_user.id, None)
    assert who(second) == (admin_user.id, regular_user.id)


async def test_a_revoke_that_nobody_does(session, admin_user, regular_user):
    set_audit_user(session, admin_user.id)
    key = (await issue(Context(session=session, user=None), regular_user)).api_key
    key.name = "renamed"
    await session.flush()

    set_audit_user(session, None)
    await crud_api_keys.revoke_any(key_id=key.id, context=Context(session=session, user=None))

    # The column stays as it was, so it names whoever has changed the key before.
    assert who(key) == (admin_user.id, admin_user.id)


async def test_the_user_of_the_context_counts(session, admin_context, admin_user, regular_user):
    set_audit_user(session, regular_user.id)
    key = (await issue(admin_context, regular_user)).api_key
    await crud_api_keys.revoke_any(key_id=key.id, context=admin_context)

    assert who(key) == (admin_user.id, admin_user.id)


async def test_a_key_that_nobody_issues(session, regular_user):
    with pytest.raises(IntegrityError, match="creator_user_id"):
        await issue(Context(session=session, user=None), regular_user)


async def test_the_use_of_a_key(session, settings, admin_context, admin_user):
    issued = await issue(admin_context, admin_user)
    issued.api_key.name = "renamed"
    await session.flush()
    changed = issued.api_key.last_modification_time
    assert changed is not None

    answer = await send(session, settings, issued.key)
    assert answer.json() == admin_user.id, answer.text

    await session.refresh(issued.api_key)
    assert issued.api_key.last_used_at is not None
    assert issued.api_key.last_modification_time == changed


class Renaming(CRUDApiKeys):
    async def check(self, api_key, request):
        api_key.name = "used"


async def test_a_check_that_changes_the_key(session, settings, admin_context, admin_user):
    issued = await issue(admin_context, admin_user)
    assert issued.api_key.last_modification_time is None

    with using(crud_api_keys=Renaming()):
        answer = await send(session, settings, issued.key)
    assert answer.json() == admin_user.id, answer.text

    await session.refresh(issued.api_key)
    assert (issued.api_key.name, issued.api_key.last_used_at is not None) == ("used", True)
    assert issued.api_key.last_modification_time is not None
"""


def test_the_audit_columns_of_a_key(empty_application: Application) -> None:
    """The user of the context issues and revokes, or else the audit user, and the use of a key changes nothing."""
    empty_application.write("myapp/models.py", MODELS)
    empty_application.write("myapp/routes.py", ROUTES)

    empty_application.test(8, {"conftest.py": CONFTEST, "test_keys.py": KEYS})


@pytest.mark.parametrize("models", [AN_EXPRESSION, A_COMPUTED_COLUMN], ids=["an expression", "a computed column"])
def test_a_time_of_the_last_change_that_no_update_can_set(empty_application: Application, models: str) -> None:
    """A use of a key writes when it was used, and leaves what the database or the class computes alone."""
    empty_application.write("myapp/models.py", models)
    empty_application.write("myapp/routes.py", ROUTES)

    empty_application.test(1, {"conftest.py": CONFTEST, "test_use.py": THE_USE})
