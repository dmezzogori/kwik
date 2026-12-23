from kwik.crud import AutoCRUD, UserCtx
from pydantic import BaseModel

from app.models import Grant


class GrantIn(BaseModel):
    user_id: int
    name: str


class GrantsCRUD(AutoCRUD[UserCtx, Grant, GrantIn, GrantIn, int]): list_allowed_fields = set()


crud_grants = GrantsCRUD()
