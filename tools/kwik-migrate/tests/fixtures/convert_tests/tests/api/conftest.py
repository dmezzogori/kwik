import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(kwik_app):
    with TestClient(kwik_app.app) as c:
        yield c
