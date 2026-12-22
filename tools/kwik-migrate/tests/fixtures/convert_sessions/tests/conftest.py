import pytest
from app.models import Book
from kwik.database import create_session
from sqlalchemy.orm import Session

pytest_plugins = ("kwik.testing.fixtures",)


@pytest.fixture
def session(session: Session):
    session.add(Book())
    session.flush()
    yield session


@pytest.fixture
def created_session(engine):
    db = create_session(engine)
    yield db
    db.close()


@pytest.fixture
def legacy_session(sync_session) -> Session:
    return sync_session
