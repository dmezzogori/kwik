from sqlalchemy import select
from sqlalchemy.orm import Session

from app.crud import crud_books
from app.models import Book

stmt = select(Book)


def load(ctx):
    return crud_books.get(entity_id=1, context=ctx)


def count_users(session: Session):
    return session.execute(stmt)
