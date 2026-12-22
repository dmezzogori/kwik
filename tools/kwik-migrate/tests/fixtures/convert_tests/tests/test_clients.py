import httpx
from app.tasks import plain
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kwik.dependencies.session import _get_session

app = FastAPI()
client = TestClient(app)


def test_other_app():
    other_app = FastAPI()
    assert TestClient(other_app).get("/").is_error


def test_override(session):
    def override():
        yield session

    app.dependency_overrides[_get_session] = override
    assert client.get("/").is_error


def helper(c: TestClient) -> None:
    r: httpx.Response = c.get("/")
    assert r.is_success


def test_helper(client: TestClient):
    helper(client)


def test_task():
    assert plain(1)
