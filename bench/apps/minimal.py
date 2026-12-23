"""
The application of the scenario `minimal`: one route that reads a page of users, without authentication.

It serves both versions. The route is written as a user of each would write it, and both send the same single statement.
"""

from importlib.util import find_spec

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.orm import raiseload

from kwik import Kwik
from kwik.dependencies import Session
from kwik.models import User
from kwik.schemas import UserProfile
from kwik.settings import BaseKwikSettings

PAGE_SIZE = 20
# 1.18 loads the roles of the users with a second statement unless it is told not to.
PAGE = select(User).order_by(User.id).limit(PAGE_SIZE).options(raiseload(User.roles))

router = APIRouter()

if find_spec("kwik.concurrency") is None:  # kwik 1.18

    @router.get("/page", response_model=list[UserProfile])
    def read_page(session: Session) -> list[User]:
        """Return the first page of users."""
        return session.scalars(PAGE).all()

else:

    @router.get("/page", response_model=list[UserProfile])
    async def read_page(session: Session) -> list[User]:
        """Return the first page of users."""
        return (await session.scalars(PAGE)).all()


app = Kwik(settings=BaseKwikSettings(), api_router=router)
