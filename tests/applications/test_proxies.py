"""Who the client is behind a number of proxies, and what kwik says about a proxy that it does not know."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi import APIRouter, Request, WebSocket
from sqlalchemy.ext.asyncio import async_sessionmaker

from kwik.applications import Kwik
from kwik.auth import InMemoryLoginLimiter
from kwik.settings import BaseKwikSettings, ServerSettings
from tests.applications.test_graceful_shutdown import HOST, production_server
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from starlette.types import ASGIApp

    type Address = tuple[str, int] | None

PROXY = "172.18.0.5"
INNER_PROXY = "172.18.0.7"
CLIENT = "203.0.113.9"
INVENTED = "6.6.6.6"
STRANGER = "8.8.8.8"
# The port of a connection. Uvicorn puts 0 where it has taken the address from a header.
PORT = 1234

FORWARDED_FOR = "X-Forwarded-For"
FORWARDED_PROTO = "X-Forwarded-Proto"
WATCHED_REQUESTS = 20
WATCHED_PEERS = 100

router = APIRouter()


@router.get("/seen")
async def seen_of_request(request: Request) -> list[str | None]:
    """Return who the client is, and the scheme."""
    return [request.client.host if request.client else None, request.url.scheme]


@router.websocket("/seen")
async def seen_of_socket(socket: WebSocket) -> None:
    """Return the same for a WebSocket."""
    await socket.accept()
    await socket.send_json([socket.client.host if socket.client else None, socket.url.scheme])
    await socket.close()


def application(settings: BaseKwikSettings, **changes: object) -> Kwik:
    """Return an application with these settings, which has not seen a request yet and needs no database."""
    kwik_app = Kwik(settings=BaseKwikSettings.model_validate(settings.model_dump() | changes), api_router=router)
    kwik_app.app.state.SessionLocal = async_sessionmaker()
    return kwik_app


async def ask(
    app: ASGIApp, *headers: tuple[str, str], peer: Address = (PROXY, PORT), websocket: bool = False
) -> list[str | None]:
    """Send a request over a connection from `peer`, and return what the endpoint sees."""
    kind = {"type": "websocket", "scheme": "ws"} if websocket else {"type": "http", "scheme": "http", "method": "GET"}
    scope = {
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "path": "/api/v1/seen",
        "raw_path": b"/api/v1/seen",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"app"), *((name.lower().encode(), value.encode()) for name, value in headers)],
        "client": peer,
        "server": ("app", 80),
        **kind,
    }
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "websocket.connect"} if websocket else {"type": "http.request", "body": b""}

    async def send(message: dict) -> None:
        sent.append(message)

    await app(scope, receive, send)
    body = next(message.get("text") or message.get("body") for message in sent if {"text", "body"} & message.keys())
    return httpx2.Response(200, content=body).json()


async def client_of(app: ASGIApp, *headers: str, peer: Address = (PROXY, PORT)) -> str | None:
    """Return who the client is, with one line of `X-Forwarded-For` for each of `headers`."""
    host, _ = await ask(app, *((FORWARDED_FOR, value) for value in headers), peer=peer)
    return host


class TestCount:
    """`KWIK_PROXY_COUNT` takes the entry that the outermost proxy has added."""

    @pytest.mark.parametrize(
        ("count", "headers", "client"),
        [
            (1, [CLIENT], CLIENT),
            (1, [f"{INVENTED}, {CLIENT}"], CLIENT),
            (2, [f"{INVENTED}, {CLIENT}, {INNER_PROXY}"], CLIENT),
            (2, [f"{INVENTED}, {CLIENT}", INNER_PROXY], CLIENT),
            (2, [f"{CLIENT},{INNER_PROXY}"], CLIENT),
            (1, [f"{INVENTED}, , {CLIENT}, "], CLIENT),
            (1, [f"{CLIENT}:4711"], CLIENT),
            (1, ["[2001:db8::9]:4711"], "2001:db8::9"),
            (1, ["[2001:db8::9]"], "2001:db8::9"),
            (1, ["2001:db8::9"], "2001:db8::9"),
            (1, [], PROXY),
            (2, [CLIENT], PROXY),
            (1, ["unknown"], PROXY),
            (1, [f"{CLIENT}, _hidden"], PROXY),
            (1, [f"{CLIENT}:port"], PROXY),
            (1, [""], PROXY),
        ],
    )
    async def test_the_client(self, settings: BaseKwikSettings, count: int, headers: list[str], client: str) -> None:
        """What a client has invented is further left, and what is no address changes nothing."""
        assert await client_of(application(settings, PROXY_COUNT=count).app, *headers) == client

    @pytest.mark.parametrize(
        "peer",
        [
            "127.0.0.1",
            "10.1.2.3",
            "172.31.0.1",
            "192.168.1.1",
            "100.64.0.5",
            "169.254.1.1",
            "::1",
            "fd00::1",
            "fe80::1",
            "fe80::1%eth0",
            "::ffff:172.18.0.5",
            "",
            None,
        ],
    )
    async def test_a_private_peer_is_believed(self, settings: BaseKwikSettings, peer: str | None) -> None:
        """And a unix socket, which has no address."""
        app = application(settings, PROXY_COUNT=1).app
        address = None if peer is None else (peer, PORT)
        assert await client_of(app, CLIENT, peer=address) == CLIENT

    @pytest.mark.parametrize("peer", [STRANGER, "203.0.113.7", "172.32.0.1", "2001:db8::1", "testclient"])
    async def test_another_one_is_not(self, settings: BaseKwikSettings, peer: str) -> None:
        """Whoever reaches kwik from the internet can write the header, also from a network for documentation."""
        app = application(settings, PROXY_COUNT=1).app
        assert await ask(app, (FORWARDED_FOR, CLIENT), (FORWARDED_PROTO, "https"), peer=(peer, PORT)) == [peer, "http"]

    async def test_with_an_address_only_that_one_is(self, settings: BaseKwikSettings) -> None:
        """For a network that others can use to reach kwik past the proxy."""
        app = application(settings, PROXY_COUNT=1, FORWARDED_ALLOW_IPS=f"{STRANGER},10.1.0.0/16").app
        peers = [STRANGER, "10.1.2.3", "10.2.0.1", PROXY, "127.0.0.1"]
        seen = [await client_of(app, CLIENT, peer=(peer, PORT)) for peer in peers]
        assert seen == [CLIENT, CLIENT, "10.2.0.1", PROXY, "127.0.0.1"]

    async def test_a_server_that_has_read_the_header_already(self, settings: BaseKwikSettings) -> None:
        """Uvicorn started by hand believes the proxy on its own host: the client is the same one."""
        app = application(settings, PROXY_COUNT=1).app
        assert await client_of(app, f"{INVENTED}, {CLIENT}", peer=(CLIENT, 0)) == CLIENT
        assert await client_of(app, f"{INVENTED}, 10.0.0.9", peer=("10.0.0.9", 0)) == "10.0.0.9"

    async def test_a_server_that_believes_everybody(
        self, settings: BaseKwikSettings, loguru_messages: list[str]
    ) -> None:
        """It takes what the client has invented, where kwik goes on counting, and says how to start the server."""
        app = application(settings, PROXY_COUNT=1).app
        for _ in range(3):
            assert await client_of(app, f"{INVENTED}, {CLIENT}", peer=(INVENTED, 0)) == CLIENT
        (message,) = (message for message in loguru_messages if FORWARDED_FOR in message)
        assert "--no-proxy-headers" in message

    async def test_nobody_is_believed_without_the_headers(self, settings: BaseKwikSettings) -> None:
        """`KWIK_PROXY_HEADERS=false` has the last word."""
        assert await client_of(application(settings, PROXY_COUNT=1, PROXY_HEADERS=False).app, CLIENT) == PROXY

    @pytest.mark.parametrize(
        ("headers", "says"),
        [([CLIENT], "fewer entries than KWIK_PROXY_COUNT=2"), ([f"unknown, {INNER_PROXY}"], "is no address")],
    )
    async def test_a_header_that_cannot_be_right_is_logged_once(
        self, settings: BaseKwikSettings, loguru_messages: list[str], headers: list[str], says: str
    ) -> None:
        """It is the only sign that the number is wrong."""
        app = application(settings, PROXY_COUNT=2).app
        for _ in range(3):
            assert await client_of(app, *headers) == PROXY
        (message,) = (message for message in loguru_messages if FORWARDED_FOR in message)
        assert says in message

    @pytest.mark.parametrize(
        ("given", "of_request", "of_socket"),
        [("https", "https", "wss"), ("wss", "https", "wss"), ("http", "http", "ws"), ("ftp", "http", "ws")],
    )
    async def test_the_scheme(self, settings: BaseKwikSettings, given: str, of_request: str, of_socket: str) -> None:
        """For a WebSocket it is that of a WebSocket, whichever of the two the proxy has written."""
        app = application(settings, PROXY_COUNT=1).app
        headers = (FORWARDED_FOR, CLIENT), (FORWARDED_PROTO, given)
        assert await ask(app, *headers) == [CLIENT, of_request]
        assert await ask(app, *headers, websocket=True) == [CLIENT, of_socket]

    @pytest.mark.parametrize("count", ["0", "-1", "two"])
    def test_what_is_no_number_of_proxies(self, monkeypatch: pytest.MonkeyPatch, count: str) -> None:
        """Without a proxy the setting is left out."""
        monkeypatch.setenv("KWIK_PROXY_COUNT", count)
        with pytest.raises(ValueError, match="PROXY_COUNT"):
            ServerSettings()


@pytest.fixture
def warnings(loguru_messages: list[str]) -> Callable[[], list[str]]:
    """Return what gives the warnings about a proxy."""
    return lambda: [message for message in loguru_messages if FORWARDED_FOR in message]


class TestUnknownProxy:
    """Kwik says so when every client seems to have the address of a proxy."""

    async def test_a_proxy_that_sets_the_header(
        self, settings: BaseKwikSettings, warnings: Callable[[], list[str]]
    ) -> None:
        """One line after twenty requests, with the setting to make."""
        app = application(settings).app
        for number in range(3 * WATCHED_REQUESTS):
            assert (len(warnings())) == (number >= WATCHED_REQUESTS)
            await client_of(app, CLIENT)
            await client_of(app, CLIENT, peer=(INNER_PROXY, PORT))
        (message,) = warnings()
        assert f"KWIK_FORWARDED_ALLOW_IPS={PROXY}" in message
        assert "KWIK_PROXY_COUNT" not in message

    async def test_a_proxy_that_only_passes_it_on(
        self, settings: BaseKwikSettings, warnings: Callable[[], list[str]]
    ) -> None:
        """Then the client may have written it, and to believe it would let every client choose its address."""
        app = application(settings).app
        await client_of(app)
        for _ in range(2 * WATCHED_REQUESTS):
            await client_of(app, CLIENT)
        (message,) = warnings()
        assert "with and without" in message
        # The proxy may also be right, and have asked a few times itself whether the application is well.
        assert "health check" in message
        assert f"KWIK_FORWARDED_ALLOW_IPS={PROXY}" in message

    @pytest.mark.parametrize(
        ("changes", "peer", "headers"),
        [
            ({}, (PROXY, PORT), []),
            ({}, (STRANGER, PORT), [CLIENT]),
            ({}, ("127.0.0.1", PORT), [CLIENT]),
            ({}, (PROXY, 0), [CLIENT]),
            ({}, None, [CLIENT]),
            ({"FORWARDED_ALLOW_IPS": "172.18.0.0/16"}, (PROXY, PORT), [CLIENT]),
            ({"FORWARDED_ALLOW_IPS": "*"}, (PROXY, PORT), [CLIENT]),
            ({"PROXY_HEADERS": False}, (PROXY, PORT), [CLIENT]),
            ({"PROXY_COUNT": 1}, (PROXY, PORT), [CLIENT]),
        ],
        ids=["no header", "public", "this host", "read", "unix", "network", "everybody", "off", "count"],
    )
    async def test_nothing_to_say(
        self,
        settings: BaseKwikSettings,
        warnings: Callable[[], list[str]],
        changes: dict[str, object],
        peer: Address,
        headers: list[str],
    ) -> None:
        """No header, nobody whom an administrator should trust, or a proxy that is known."""
        app = application(settings, **changes).app
        for _ in range(2 * WATCHED_REQUESTS):
            await client_of(app, *headers, peer=peer)
        assert warnings() == []

    async def test_an_intranet_without_a_proxy_is_not_watched_for_ever(
        self, settings: BaseKwikSettings, warnings: Callable[[], list[str]]
    ) -> None:
        """Each client there is an address of its own, and the first hundred have to do."""
        app = application(settings).app
        for number in range(WATCHED_PEERS):
            await client_of(app, peer=(f"10.0.0.{number}", PORT))
        for _ in range(2 * WATCHED_REQUESTS):
            await client_of(app, CLIENT)
        assert warnings() == []


async def send_nothing(_: object) -> None:
    """Stand for the function that sends a link."""


@pytest.mark.parametrize(
    ("changes", "arguments", "named"),
    [
        ({}, {"login_limiter": InMemoryLoginLimiter()}, "With FORWARDED_ALLOW_IPS=*"),
        ({"FORWARDED_ALLOW_IPS": "10.0.0.1, 0.0.0.0/0"}, {"login_limiter": InMemoryLoginLimiter()}, "0.0.0.0/0 every"),
        ({"FORWARDED_ALLOW_IPS": "::/0"}, {"login_limiter": InMemoryLoginLimiter()}, "=::/0 every"),
        ({"FORWARDED_ALLOW_IPS": "*"}, {"login_limiter": InMemoryLoginLimiter()}, "KWIK_FORWARDED_ALLOW_IPS=*"),
        ({"FORWARDED_ALLOW_IPS": "*"}, {"send_password_reset": send_nothing}, "KWIK_FORWARDED_ALLOW_IPS=*"),
        ({"FORWARDED_ALLOW_IPS": PROXY}, {"login_limiter": InMemoryLoginLimiter()}, None),
        ({"FORWARDED_ALLOW_IPS": "*"}, {}, None),
        ({"FORWARDED_ALLOW_IPS": "*", "PROXY_COUNT": 1}, {"login_limiter": InMemoryLoginLimiter()}, None),
        ({"FORWARDED_ALLOW_IPS": "*", "PROXY_HEADERS": False}, {"login_limiter": InMemoryLoginLimiter()}, None),
    ],
)
async def test_a_limit_with_an_address_that_the_client_chooses(  # noqa: PLR0913, PLR0917
    settings: BaseKwikSettings,
    loguru_messages: list[str],
    changes: dict[str, object],
    arguments: dict[str, object],
    named: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whoever believes everybody has no limit by address, and learns it at the start."""
    # The variable of uvicorn and gunicorn, which counts where the setting of kwik is not there.
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    settings = BaseKwikSettings.model_validate(settings.model_dump() | changes)
    app = Kwik(settings=settings, api_router=router, **arguments).app  # type: ignore[arg-type]
    async with running(app):
        found = [message for message in loguru_messages if "a limit by address stops nobody" in message]
    assert [named in message for message in found] == ([True] if named else [])


APPLICATION = """
from fastapi import APIRouter, Request

from kwik import Kwik
from kwik.settings import BaseKwikSettings

router = APIRouter()


@router.get("/seen")
async def seen(request: Request) -> list[str]:
    return [request.client.host, request.url.scheme]


kwik_app = Kwik(settings=BaseKwikSettings(), api_router=router)
"""


async def test_the_server_that_kwik_starts_leaves_the_headers_alone(tmp_path: Path) -> None:
    """Gunicorn's workers trust the host itself by default, and would take the address of the inner proxy."""
    headers = {FORWARDED_FOR: f"{INVENTED}, {CLIENT}, {INNER_PROXY}", FORWARDED_PROTO: "https"}
    with production_server(tmp_path, APPLICATION, KWIK_PROXY_COUNT="2", FORWARDED_ALLOW_IPS="*") as server:
        async with httpx2.AsyncClient(base_url=f"http://{HOST}:{server.port()}") as client:
            response = await client.get("/api/v1/seen", headers=headers)
    assert response.json() == [CLIENT, "https"]
