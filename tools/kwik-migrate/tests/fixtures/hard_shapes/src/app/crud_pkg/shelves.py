from kwik.crud import AutoCRUD, UserCtx
from pydantic import BaseModel

from app.models import Shelf


class ShelfIn(BaseModel):
    name: str


class ShelvesCRUD(AutoCRUD[UserCtx, Shelf, ShelfIn, ShelfIn, int]): list_allowed_fields = set()


crud_shelves = ShelvesCRUD()
