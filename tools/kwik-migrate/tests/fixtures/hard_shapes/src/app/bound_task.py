from celery import Celery
from kwik.crud import Context
from kwik.database import create_engine, create_session, session_scope
from sqlalchemy.exc import OperationalError

from app.crud_pkg import crud_books
from app.settings import Settings

queue = Celery("app")


@queue.task(bind=True, autoretry_for=(OperationalError,), retry_backoff=True)
def rename_book(self, book_id: int, title: str) -> str:
    engine = create_engine(Settings())
    with session_scope(session=create_session(engine), commit=True) as session:
        book = crud_books.get(entity_id=book_id, context=Context(session=session, user=None))
        book.title = title
        return f"{self.request.id}: {book.title}"
