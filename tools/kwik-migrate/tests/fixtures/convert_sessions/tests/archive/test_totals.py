from sqlalchemy.orm import Session


def test_totals(session: Session, stmt):
    session.scalar(stmt)
