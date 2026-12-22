import pytest


@pytest.fixture
def session(sync_session):
    return sync_session
