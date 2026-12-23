from sqlalchemy.orm import Query, Session

from app.models import Book


def all_books(session: Session) -> Query[Book]:
    return session.query(Book)


def on_shelf(query: Query[Book], shelf_id: int) -> Query[Book]:
    return query.filter(Book.shelf_id == shelf_id)


def newest(query: Query[Book]) -> Query[Book]:
    return query.order_by(Book.id.desc())


def titles(query: Query[Book], size: int) -> list[str]:
    return [book.title for book in query.limit(size)]
