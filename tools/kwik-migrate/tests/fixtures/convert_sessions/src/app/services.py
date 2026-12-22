from fastapi import Depends
from kwik.crud import Context
from kwik.database import create_session
from sqlalchemy.orm import Session

from app import db
from app.models import Book, User


class BookRepository:
    def __init__(self, session: Session = Depends(db.get_db)):
        self.session = session

    def find(self, book_id):
        return self.session.get(Book, book_id)


class LoanService:
    def __init__(self, session: Session, user: User):
        self._session = session
        self.user = user

    def lend(self, book):
        self._session.add(book)
        self._session.flush()


class Catalogue:
    _session: Session | None = None

    @property
    def session(self) -> Session:
        if self._session is None:
            self._session = create_session(db.engine)
        return self._session

    def count(self, stmt):
        return self.session.scalar(stmt)


class Archive:
    session: Session

    def __init__(self):
        self.session = Session(db.archive)

    def count(self, stmt):
        return self.session.scalar(stmt)


class Job:
    def __init__(self, session: Session):
        self.session = session

    def close(self):
        self.session.close()


class ArchiveJob(Job):
    def __init__(self):
        super().__init__(Session(db.archive))

    def run(self, stmt):
        self.session.execute(stmt)


class ImportJob(Job):
    def __init__(self):
        super().__init__(db.new_session())

    def run(self, stmt):
        self.session.execute(stmt)


class Report:
    session: Session

    def rows(self, stmt):
        return self.session.execute(stmt)


class LoanReport(Report):
    def __init__(self):
        self.session = create_session(db.engine)


class Counter[Ctx: Context]:
    def count(self, stmt, context: Ctx):
        return context.session.scalar(stmt)


def get_repository(session: Session = Depends(db.get_db)) -> BookRepository:
    return BookRepository(session)


def get_context(session: Session = Depends(db.get_scoped_db)) -> Context:
    return Context(user=None, session=session)
