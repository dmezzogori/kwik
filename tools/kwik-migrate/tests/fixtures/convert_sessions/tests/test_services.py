from app.export import write_rows
from app.services import LoanService
from sqlalchemy.orm import Session


def test_lend(session: Session, stmt):
    LoanService(session, None).lend(None)
    assert session.scalar(stmt)


def test_unannotated(session, stmt):
    assert session.scalar(stmt)


def test_created_session(created_session: Session, stmt):
    created_session.execute(stmt)


def test_export(legacy_session: Session, stmt):
    write_rows(legacy_session, stmt)
    legacy_session.commit()


class TestLoans:
    session: Session

    def test_refresh(self, admin_context, stmt):
        admin_context.session.execute(stmt)
        self.session.execute(stmt)
