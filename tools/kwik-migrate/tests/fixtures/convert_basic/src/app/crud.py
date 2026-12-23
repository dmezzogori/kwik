from kwik.crud import AutoCRUD, UserCtx

from app.models import Book


class BooksCRUD(AutoCRUD[UserCtx, Book, Book, Book, int]): list_allowed_fields = set()


crud_books = BooksCRUD()
