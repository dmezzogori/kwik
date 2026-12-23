from sqlalchemy import event
from sqlalchemy.orm import Session

from app.bound_task import rename_book


class AfterCommitQueue:
    def __init__(self, session: Session):
        self._waiting: list[tuple[int, str]] = []
        event.listen(session, "after_commit", self._send)
        event.listen(session, "after_transaction_end", self._forget)

    def rename(self, book_id: int, title: str) -> None:
        self._waiting.append((book_id, title))

    def _send(self, session):
        for book_id, title in self._waiting:
            rename_book.delay(book_id, title)

    def _forget(self, session, transaction):
        if transaction.parent is None:
            self._waiting.clear()
