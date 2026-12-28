"""Tests of the cookies that kwik writes, and of the guard against requests that a page of another origin has caused."""

from __future__ import annotations

from http import HTTPStatus

import pytest
from fastapi import FastAPI, Request, Response
from pydantic import ValidationError

from kwik.auth._cookies import _cookie_name, _deletion, _read_cookie, _refuse_other_sites, _write_cookie
from kwik.exceptions import NotSignedInError, OtherOriginError
from kwik.settings import BaseKwikSettings
from kwik.testing.client import KwikClient

LISTED = "https://app.example.com"
HOST = "api.example.com"
OWN = f"https://{HOST}"
SIBLING = "https://blog.example.com"
PATH = "/api/v1/login"
AGE = 60
TOKEN = "a-token-that-nobody-may-see"


def request_with(headers: dict[str, str], method: str = "POST") -> Request:
    """Return a request with these headers, as an application gets it."""
    raw = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    return Request({"type": "http", "method": method, "path": PATH, "headers": raw, "query_string": b""})


def settings_with(**values: object) -> BaseKwikSettings:
    """Return settings with one origin in the CORS list."""
    return BaseKwikSettings(BACKEND_CORS_ORIGINS=[LISTED], **values)  # type: ignore[arg-type]


class TestGuard:
    """Which requests are refused."""

    @pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
    def test_a_request_that_changes_nothing_passes(self, method: str) -> None:
        """Whatever its headers say."""
        headers = {"Host": HOST, "Origin": SIBLING, "Sec-Fetch-Site": "cross-site"}
        _refuse_other_sites(request_with(headers, method), settings_with())

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Sec-Fetch-Site": "same-origin"},
            {"Sec-Fetch-Site": "none"},
            {"Sec-Fetch-Site": "same-origin", "Origin": "null"},
            {"Sec-Fetch-Site": "same-site", "Origin": LISTED},
            {"Sec-Fetch-Site": "cross-site", "Origin": LISTED},
            {"Origin": LISTED},
            {"Origin": OWN},
            {"Origin": "https://API.example.com:443"},
            {"Origin": f"http://{HOST}"},
            {"Origin": f"http://{HOST}:80"},
            {"Origin": OWN, "Host": f"{HOST}:443"},
            {"Origin": OWN, "Host": "API.Example.com"},
            {"Origin": f"{OWN}:8443", "Host": f"{HOST}:8443"},
            {"Origin": "http://[::1]:8080", "Host": "[::1]:8080"},
        ],
    )
    def test_a_request_that_passes(self, headers: dict[str, str], loguru_messages: list[str]) -> None:
        """From the own origin or a listed one, or from no browser, and nothing is logged."""
        _refuse_other_sites(request_with({"Host": HOST} | headers), settings_with())
        assert loguru_messages == []

    @pytest.mark.parametrize(
        "headers",
        [
            {"Sec-Fetch-Site": "same-site"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "something-new", "Origin": OWN},
            {"Sec-Fetch-Site": "same-site", "Origin": SIBLING},
            # A browser that says `cross-site` for the own host comes from http to https.
            {"Sec-Fetch-Site": "cross-site", "Origin": f"http://{HOST}"},
            {"Origin": SIBLING},
            {"Origin": "null"},
            {"Origin": f"{OWN}.evil.example"},
            {"Origin": f"{OWN}:8443"},
            {"Origin": f"{OWN}:no-port"},
            {"Origin": "https://[broken"},
            {"Origin": OWN, "Host": f"{HOST}:8443"},
            {"Origin": OWN, "Host": ""},
            {"Origin": "null", "Host": ""},
            {"Origin": f"app://{HOST}"},
        ],
    )
    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_a_request_that_is_refused(self, method: str, headers: dict[str, str], loguru_messages: list[str]) -> None:
        """With 403, and one line in the log with what decided."""
        headers = {"Host": HOST} | headers
        with pytest.raises(OtherOriginError) as refusal:
            _refuse_other_sites(request_with(headers, method), settings_with())
        assert refusal.value.status_code == HTTPStatus.FORBIDDEN
        (line,) = loguru_messages
        assert all(value in line for value in (method, PATH, *headers.values()))


class TestCookie:
    """The attributes, the name and what is read."""

    def test_the_attributes(self) -> None:
        """No script reads it, no other site sends it, and it goes over https only."""
        response = Response()
        _write_cookie(response, "session", TOKEN, path=PATH, max_age=AGE, settings=settings_with())
        pair, *attributes = response.headers["set-cookie"].split("; ")
        assert pair == f"session={TOKEN}"
        assert sorted(attributes) == ["HttpOnly", f"Max-Age={AGE}", f"Path={PATH}", "SameSite=strict", "Secure"]

    def test_the_deletion(self) -> None:
        """It has the name and the path of the cookie, without which the browser keeps it."""
        pair, *attributes = _deletion("session", path=PATH, settings=settings_with()).split("; ")
        assert pair.partition("=")[0] == "session"
        assert sorted(attributes) == ["HttpOnly", "Max-Age=0", f"Path={PATH}", "SameSite=strict", "Secure"]

    @pytest.mark.parametrize("prefix", ["", "__Host-", "__Secure-", "__host-", "__Http-"])
    def test_without_secure(self, prefix: str) -> None:
        """The prefix goes too, since a browser drops a cookie that has it and is not `Secure`."""
        settings = settings_with(COOKIE_SECURE=False)
        response = Response()
        _write_cookie(response, f"{prefix}session", TOKEN, path="/", max_age=AGE, settings=settings)
        for header in (response.headers["set-cookie"], _deletion(f"{prefix}session", path="/", settings=settings)):
            assert header.startswith("session=")
            assert "Secure" not in header
        request = request_with({"Cookie": f"session={TOKEN}"})
        assert _read_cookie(request, f"{prefix}session", settings) == TOKEN

    def test_only_the_beginning_of_a_name_is_a_prefix(self) -> None:
        """What stands further in belongs to the name."""
        assert _cookie_name("my__Secure-session", settings_with(COOKIE_SECURE=False)) == "my__Secure-session"

    def test_a_prefix_stays_with_secure(self) -> None:
        """It is what keeps another host from setting the cookie."""
        assert _cookie_name("__Host-session", settings_with()) == "__Host-session"

    def test_what_is_read(self) -> None:
        """The cookie of this very name, or None."""
        request = request_with({"Cookie": f"other=1; session={TOKEN};Session=2; flag"})
        assert _read_cookie(request, "session", settings_with()) == TOKEN
        assert _read_cookie(request, "missing", settings_with()) is None
        assert _read_cookie(request_with({}), "session", settings_with()) is None

    @pytest.mark.parametrize(
        "cookies",
        [
            [f"{{0}}=planted; {{0}}={TOKEN}"],
            [f"{{0}}={TOKEN}; other=1; {{0}}=planted"],
            [f"{{0}}={TOKEN}", "{0}=planted"],
        ],
    )
    def test_two_of_one_name(
        self, cookies: list[str], request: pytest.FixtureRequest, loguru_messages: list[str]
    ) -> None:
        """Neither counts, since another host of the domain may have set one. The log says so once, without a value."""
        name = f"twice{request.node.callspec.indices['cookies']}"
        headers = [(b"cookie", header.format(name).encode()) for header in cookies]
        scope = {"type": "http", "method": "POST", "path": PATH, "headers": headers, "query_string": b""}
        assert [_read_cookie(Request(scope), name, settings_with()) for _ in range(3)] == [None] * 3
        (line,) = loguru_messages
        assert name in line
        assert "planted" not in line
        assert TOKEN not in line

    async def test_the_test_client_sends_it_back(self) -> None:
        """Although it is `Secure` and the client speaks http, so that a test sees the cookies of production."""
        app, settings = FastAPI(), settings_with()

        @app.post("/set")
        async def set_cookie(response: Response) -> None:
            _write_cookie(response, "__Host-session", TOKEN, path="/", max_age=AGE, settings=settings)

        @app.get("/get")
        async def get_cookie(request: Request) -> str | None:
            return _read_cookie(request, "__Host-session", settings)

        async with KwikClient(app) as client, client.sibling() as sibling:
            await client.post("/set")
            assert (await client.get("/get")).json() == TOKEN
            assert (await sibling.get("/get")).json() is None


class TestSettings:
    """The names that a cookie can have."""

    def test_no_cookie_by_default(self) -> None:
        """An empty variable is none either."""
        assert BaseKwikSettings().REFRESH_TOKEN_COOKIE is None
        assert BaseKwikSettings(REFRESH_TOKEN_COOKIE="").REFRESH_TOKEN_COOKIE is None

    @pytest.mark.parametrize("name", ["myapp_refresh", "__Secure-refresh"])
    def test_a_name(self, name: str) -> None:
        """It stays as it is."""
        assert name == BaseKwikSettings(REFRESH_TOKEN_COOKIE=name).REFRESH_TOKEN_COOKIE

    @pytest.mark.parametrize("name", ["my app", "refresh;", "a=b", "é", "__Secure-", "path", "__Host-r", "__host-r"])
    def test_a_name_that_makes_no_cookie(self, name: str) -> None:
        """It is refused at the start, and so is a prefix that a browser wants to see with the path `/` only."""
        with pytest.raises(ValidationError, match="REFRESH_TOKEN_COOKIE"):
            BaseKwikSettings(REFRESH_TOKEN_COOKIE=name)


def test_the_error_without_a_session() -> None:
    """It is a 401 without a challenge: there is no header with which the client could answer one."""
    error = NotSignedInError()
    assert (error.status_code, error.detail, error.headers) == (HTTPStatus.UNAUTHORIZED, "Not signed in", None)
