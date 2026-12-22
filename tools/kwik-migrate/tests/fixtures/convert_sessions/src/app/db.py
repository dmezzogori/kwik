from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy
from kwik.database import create_engine, create_session, create_session_factory, session_scope
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session

from app.config import settings

engine = create_engine(settings)
SessionLocal = create_session_factory(engine)
archive = sqlalchemy.create_engine(settings.ARCHIVE_URL)
reports = create_async_engine(settings.REPORTS_URL)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_scoped_db() -> Iterator[Session]:
    with session_scope(session=create_session(engine), commit=True) as db:
        yield db


def get_archive() -> Iterator[Session]:
    with Session(archive) as db:
        yield db


def new_session() -> Session:
    return create_session(engine)


@contextmanager
def unit_of_work() -> Iterator[Session]:
    with create_session(engine) as db:
        yield db
        db.commit()


class SessionProvider:
    def __init__(self, bind):
        self.bind = bind

    def __call__(self) -> Iterator[Session]:
        with Session(self.bind) as db:
            yield db


get_archive_by_provider = SessionProvider(archive)
