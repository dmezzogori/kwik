import pytest
from sqlalchemy.orm import Session


class TestArchive:
    session: Session

    @pytest.fixture(autouse=True)
    def setup(self, sync_session):
        self.session = sync_session

    def test_count(self, stmt):
        self.session.scalar(stmt)


def test_nested_override(session: Session, stmt):
    session.scalar(stmt)
