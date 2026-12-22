from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from kwik.crud import Context
from kwik.routers import AuthenticatedRouter
from sqlalchemy.orm import Session

from app import db
from app.db import get_archive, get_archive_by_provider, get_db
from app.models import Book, User
from app.services import BookRepository, LoanService, get_context, get_repository

router = AuthenticatedRouter("/books")
DbSession = Annotated[Session, Depends(get_db)]
ArchiveSession = Annotated[Session, Depends(get_archive)]


def load_user(session: DbSession):
    return session.get(User, 1)


@dataclass
class Sessions:
    main: DbSession
    archive: ArchiveSession


@router.get("/")
def list_books(stmt, session: Session = Depends(get_db)):
    return session.scalars(stmt).all()


@router.get("/annotated")
def list_annotated(stmt, session: DbSession):
    return session.scalars(stmt).all()


@router.get("/scoped")
def list_scoped(stmt, session: Annotated[Session, Depends(db.get_scoped_db)]):
    return session.scalars(stmt).all()


@router.get("/archived")
def list_archived(stmt, session: Session = Depends(get_archive)):
    return session.scalars(stmt).all()


@router.get("/archived-annotated")
def list_archived_annotated(stmt, session: ArchiveSession):
    return session.scalars(stmt).all()


@router.get("/{book_id}")
def get_book(book_id, repository: BookRepository = Depends(get_repository)):
    return repository.find(book_id) or repository.session.get(Book, 0)


@router.get("/context")
def get_with_context(stmt, ctx: Context = Depends(get_context)):
    return ctx.session.execute(stmt)


@router.post("/{book_id}/loans")
def lend(book, session: DbSession, user: Annotated[User, Depends(load_user)]):
    service = LoanService(session, user)
    service.lend(book)
    service._session.commit()


@router.get("/provided")
def list_provided(stmt, session: Session = Depends(get_archive_by_provider)):
    return session.scalars(stmt).all()


@router.post("/copy")
def copy(stmt, sessions: Annotated[Sessions, Depends()]):
    sessions.main.execute(stmt)
    sessions.archive.execute(stmt)
