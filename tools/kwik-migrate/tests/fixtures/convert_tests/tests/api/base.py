from app.crud import crud_books
from app.models import Book

BOOK_IN = Book(title="three")


class ApiTestBase:
    def create_book(self, ctx):
        return crud_books.create(obj_in=BOOK_IN, context=ctx)
