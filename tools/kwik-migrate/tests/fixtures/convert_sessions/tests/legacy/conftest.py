import pytest


@pytest.fixture
def session(session):
    session.expire_all()
    yield session
