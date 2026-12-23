from kwik.crud import AutoCRUD, UserCtx
from pydantic import BaseModel

from app.models import Book


class BookIn(BaseModel):
    title: str


class BookUp(BaseModel):
    title: str | None = None


class BooksCRUD(AutoCRUD[UserCtx, Book, BookIn, BookUp, int]):
    list_allowed_fields = {"id", "title"}

    def create(self, *, obj_in, context):
        return super().create(obj_in=obj_in, context=context)


books = BooksCRUD()
