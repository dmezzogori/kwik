from kwik.crud import AutoCRUD, UserCtx
from pydantic import BaseModel

from app.models import Grant


class GrantIn(BaseModel):
    user_id: int
    name: str


class GrantsCRUD(AutoCRUD[UserCtx, Grant, GrantIn, GrantIn, int]): ...


crud_grants = GrantsCRUD()
