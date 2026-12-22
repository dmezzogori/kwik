from sqlalchemy.orm import Session

from app.db import archive
from app.services import LoanService


def write_rows(session: Session, stmt):
    return session.execute(stmt).all()


def export(stmt):
    with Session(archive) as session:
        rows = write_rows(session, stmt)
        LoanService(session, None).lend(rows)
