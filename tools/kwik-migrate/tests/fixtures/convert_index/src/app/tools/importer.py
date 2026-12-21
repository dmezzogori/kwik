from app.crud import books
from app.crud.books import BookIn

BOOK_IN = BookIn(title="Imported")


def run(ctx):
    return books.create(obj_in=BOOK_IN, context=ctx)
