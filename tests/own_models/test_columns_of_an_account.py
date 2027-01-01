"""
Accounts whose columns the database calls by other names than kwik does.

A database that is older than the application may have them, and passwords and logins find them all the same.

The application runs in a process of its own, with an empty database, since its classes belong to the process. So the
tests run with both sets of models.
"""

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from tests.own_models.conftest import Application

MODELS = """
from sqlalchemy import ForeignKey
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, synonym
from kwik.models import Base, UserColumns
from kwik.models.plain import Permission, Role

class User(UserColumns, Base):
    __tablename__ = "users"

    {columns}
"""

SCRIPT = """
from kwik.auth import CheckedAccount, InMemoryAuthSessionStore, open_checked_session
from kwik.crud import Context, crud_users
from kwik.models import Base
from kwik.runner import AsyncRunner
from kwik.schemas import UserPasswordChange
from kwik.security import verify_invitation_token
from kwik.settings import BaseKwikSettings, use_settings
from myapp.models import User

settings = use_settings(BaseKwikSettings)
EMAIL = "ada@example.com"
FIRST, SECOND, THIRD = "the-first-password", "the-second-password", "the-third-password"

async def main():
    async with runner.transaction() as session:
        await (await session.connection()).run_sync(Base.metadata.create_all)
        context = Context(session=session, user=None)
        user = User(name="Ada", surname="Lovelace", email=EMAIL, is_active=True)
        session.add(user)
        await session.flush()
        invitation = await crud_users.invite(user=user)
        user_id, email = await verify_invitation_token(invitation.token, settings, context)
        await crud_users.set_first_password(user_id=user_id, email=email, password=FIRST, context=context)
        await crud_users.authenticate(email=email, password=FIRST, context=context)
        await crud_users.reset_password(email=email, password=SECOND, context=context)
        change = UserPasswordChange(old_password=SECOND, new_password=THIRD)
        await crud_users.change_password(user_id=user_id, obj_in=change, context=context)
        user = await crud_users.authenticate(email=email, password=THIRD, context=context)
        account = await CheckedAccount.of(user, session)
        await open_checked_session(account, session=session, settings=settings, store=InMemoryAuthSessionStore())

runner = AsyncRunner()
runner.run(main)
"""


@pytest.mark.parametrize(
    "columns",
    [
        'email: Mapped[str] = mapped_column("mail", unique=True)',
        'hashed_password: Mapped[str | None] = mapped_column("password")',
        'is_active: Mapped[bool] = mapped_column("enabled")',
        """
    mail: Mapped[str] = mapped_column(unique=True)
    email = synonym("mail")
    """,
        """
    mail: Mapped[str] = mapped_column(unique=True)

    @hybrid_property
    def email(self):
        return self.mail

    @email.inplace.setter
    def _set_email(self, value):
        self.mail = value
    """,
        """
    kind: Mapped[str] = mapped_column(default="user")
    __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "user", "with_polymorphic": "*"}

class Staff(User):
    __tablename__ = "staff"

    id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    desk: Mapped[str]
    __mapper_args__ = {"polymorphic_identity": "staff"}
    """,
    ],
    ids=[
        "another name for the email",
        "for the password",
        "for the activity",
        "a synonym",
        "a hybrid property",
        "joined",
    ],
)
def test_an_account_whose_columns_are_others_in_the_database(empty_application: Application, columns: str) -> None:
    """A database that is older than the application has them, and passwords and logins find them."""
    empty_application.write("myapp/models.py", MODELS.format(columns=columns))
    empty_application.run(SCRIPT)
