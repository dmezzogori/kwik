from kwik.crud import AutoCRUD, UserCtx

from app.models import Book


class BooksCRUD(AutoCRUD[UserCtx, Book, Book, Book, int]): ...


crud_books = BooksCRUD()
