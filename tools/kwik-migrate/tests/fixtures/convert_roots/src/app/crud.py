from kwik.crud import AutoCRUD

from app.models import Book


class BooksCRUD(AutoCRUD[Book, Book, Book, int]): ...


crud_books = BooksCRUD()
