"""
nginx, Caddy and Traefik, set up as the handbook page `proxy.md` says, in front of an application that `kwik` serves.

The tests take the files from the page, so a page that has gone wrong fails here. Only the ports and the address
of the application are replaced, and the certificate is one that nobody trusts. The proxies run in containers with the
network of this host, since a firewall may keep a container from it otherwise. The client sends from 127.0.0.2, to tell
it from a proxy.

They run with `pytest -m proxies`, and in a workflow of their own.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import ssl
import subprocess
import time
from contextlib import contextmanager, suppress
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2
import pytest
from testcontainers.core.container import DockerContainer
from websockets.asyncio.client import connect

from kwik.settings import BaseKwikSettings
from tests.applications.test_graceful_shutdown import production_server

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

pytestmark = pytest.mark.proxies

PAGE = Path(__file__).resolve().parents[2] / "docs" / "handbook" / "docs" / "proxy.md"
# A version each, so that a page that was right does not fail on a day when nothing in the repository has changed.
IMAGE_OF_NGINX = "nginx:1.30.9-alpine"
IMAGE_OF_CADDY = "caddy:2.11.9-alpine"
IMAGE_OF_TRAEFIK = "traefik:v3.6.25"

HOST = "127.0.0.1"
CLIENT = "127.0.0.2"
INVENTED = "6.6.6.6"
PUBLIC_NAME = "api.example.com"
OTHER_NAME = "evil.example"
UPSTREAM = "app:8080"
PREFIX = "/api/v1"
UPLOAD_BYTES = 20_000_000
GZIP = {"Accept-Encoding": "gzip"}
# Only ends a test that would otherwise hang.
START_LIMIT = 20
LINE_LIMIT = 10

APPLICATION = f"""
import asyncio

from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import StreamingResponse

from kwik import Kwik
from kwik.settings import BaseKwikSettings

router = APIRouter()


@router.get("/seen")
async def seen(request: Request) -> list[str]:
    return [request.client.host, request.url.scheme, request.headers["host"]]


@router.websocket("/echo")
async def echo(socket: WebSocket) -> None:
    await socket.accept()
    await socket.send_json([socket.client.host, socket.url.scheme])
    await socket.send_text(await socket.receive_text())
    await socket.close()


@router.get("/stream")
async def stream(media_type: str) -> StreamingResponse:
    async def lines():
        yield "data: 1\\n\\n"
        # Longer than the test waits for the first line.
        await asyncio.sleep({3 * LINE_LIMIT})
        yield "data: 2\\n\\n"

    return StreamingResponse(lines(), media_type=media_type)


@router.post("/upload")
async def upload(request: Request) -> int:
    return sum([len(chunk) async for chunk in request.stream()])


@router.get("/long")
async def long() -> list[str]:
    return ["a line of a long answer"] * 1000


kwik_app = Kwik(settings=BaseKwikSettings(), api_router=router)
"""


def block(title: str) -> str:
    """Return the code block of the page with this title."""
    (found,) = re.findall(
        rf'^```\w+ title="{re.escape(title)}"\n(.*?)^```$', PAGE.read_text(), re.DOTALL | re.MULTILINE
    )
    return found


def settings_in(title: str) -> dict[str, str]:
    """Return the settings of kwik in a block of the page, all of which kwik knows."""
    found = dict(line.split("=", 1) for line in block(title).splitlines())
    assert {name.removeprefix("KWIK_") for name in found} <= BaseKwikSettings.model_fields.keys()
    return found


def adapted(title: str, replacements: dict[str, str]) -> str:
    """Return a file of the page with other values for what belongs to one deployment."""
    text = block(title)
    for old, new in replacements.items():
        assert old in text, f"{title} has no {old}"
        text = text.replace(old, new)
    return text


def free_port() -> int:
    """Return a port of this host on which nobody listens."""
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]


@contextmanager
def container(image: str, files: dict[Path, str], port: int, command: str | None = None) -> Generator[None, None, None]:
    """Run a proxy with these files around the block, from the time when it listens on `port`."""
    proxy = DockerContainer(image).with_kwargs(network_mode="host")
    for path, inside in files.items():
        proxy = proxy.with_volume_mapping(str(path), inside, "ro")
    if command is not None:
        proxy = proxy.with_command(command)
    with proxy:
        deadline = time.monotonic() + START_LIMIT
        while True:
            with socket.socket() as probe:
                if probe.connect_ex((HOST, port)) == 0:
                    break
            assert time.monotonic() < deadline, proxy.get_logs()
            time.sleep(0.05)
        yield


@contextmanager
def nginx(directory: Path, upstream: str, certificate: tuple[Path, Path]) -> Generator[tuple[int, int], None, None]:
    """Run nginx as the page says, and give its ports for http and https."""
    http, https = free_port(), free_port()
    replacements = {
        "listen 80": f"listen {HOST}:{http}",
        "listen 443 ssl": f"listen {HOST}:{https} ssl",
        UPSTREAM: upstream,
    }
    path = directory / "nginx.conf"
    path.write_text(adapted("nginx.conf", replacements))
    files = {
        path: "/etc/nginx/nginx.conf",
        certificate[0]: "/etc/nginx/certs/fullchain.pem",
        certificate[1]: "/etc/nginx/certs/privkey.pem",
    }
    with container(IMAGE_OF_NGINX, files, https):
        yield http, https


@contextmanager
def caddy(directory: Path, upstream: str, _: tuple[Path, Path]) -> Generator[tuple[int, int], None, None]:
    """Run Caddy as the page says, but let it make the certificate itself and ask nobody for one."""
    http, https = free_port(), free_port()
    options = ["admin off", "local_certs", "skip_install_trust", f"default_bind {HOST}"]
    ports = [f"http_port {http}", f"https_port {https}"]
    path = directory / "Caddyfile"
    path.write_text("\n".join(["{", *options, *ports, "}", adapted("Caddyfile", {UPSTREAM: upstream})]))
    with container(IMAGE_OF_CADDY, {path: "/etc/caddy/Caddyfile"}, https):
        yield http, https


@contextmanager
def traefik(directory: Path, upstream: str, certificate: tuple[Path, Path]) -> Generator[tuple[int, int], None, None]:
    """Run Traefik as the page says."""
    http, https = free_port(), free_port()
    static, dynamic = directory / "traefik.yml", directory / "dynamic.yml"
    static.write_text(adapted("traefik.yml", {'":80"': f'"{HOST}:{http}"', '":443"': f'"{HOST}:{https}"'}))
    dynamic.write_text(adapted("dynamic.yml", {UPSTREAM: upstream}))
    files = {
        static: "/etc/traefik/traefik.yml",
        dynamic: "/etc/traefik/dynamic.yml",
        certificate[0]: "/etc/traefik/certs/fullchain.pem",
        certificate[1]: "/etc/traefik/certs/privkey.pem",
    }
    with container(IMAGE_OF_TRAEFIK, files, https):
        yield http, https


PROXIES = {"nginx": nginx, "Caddy": caddy, "Traefik": traefik}


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Return a certificate that nobody has signed, and its key."""
    directory = tmp_path_factory.mktemp("certificate")
    public, private = directory / "fullchain.pem", directory / "privkey.pem"
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=kwik"]
    names = ["-addext", f"subjectAltName=DNS:{PUBLIC_NAME}", "-keyout", str(private), "-out", str(public)]
    subprocess.run([*command, *names], check=True, capture_output=True)  # noqa: S603 - a command of this module
    return public, private


@pytest.fixture(scope="module", params=PROXIES)
async def ports(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, certificate: tuple[Path, Path]
) -> AsyncGenerator[tuple[int, int, int], None]:
    """Run an application behind each proxy in turn, and give the ports of the proxy and of the application."""
    directory = tmp_path_factory.mktemp("proxy")
    with (
        production_server(directory, APPLICATION, **settings_in(f"Kwik behind {request.param}")) as server,
        PROXIES[request.param](directory, f"{HOST}:{server.port()}", certificate) as (http, https),
    ):
        # Here and not in the tests, so that a page that does not work at all fails after one wait.
        async with client_for("https", https) as client:
            await until_it_serves(client)
        yield http, https, server.port()


def trusting() -> ssl.SSLContext:
    """Return a context that takes every certificate."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class ToThisHost(httpx2.AsyncHTTPTransport):
    """Ask this host for the public name, as if the name led here, from an address of its own."""

    def __init__(self) -> None:
        """Take every certificate."""
        super().__init__(local_address=CLIENT, verify=trusting())

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """Send the name in the request and in the TLS handshake."""
        if request.headers["Host"].startswith(HOST):
            request.headers["Host"] = PUBLIC_NAME
        request.extensions = {"sni_hostname": PUBLIC_NAME, **request.extensions}
        return await super().handle_async_request(request)


def client_for(scheme: str, port: int) -> httpx2.AsyncClient:
    """Return a client of whoever listens on a port of this host."""
    url = f"{scheme}://{HOST}:{port}{PREFIX}"
    return httpx2.AsyncClient(transport=ToThisHost(), base_url=url, timeout=START_LIMIT)


async def until_it_serves(client: httpx2.AsyncClient) -> None:
    """Return when the proxy reaches the application: it listens before it has its certificate or its routes."""
    async with asyncio.timeout(START_LIMIT):
        while True:
            with suppress(httpx2.TransportError):
                if (await client.get("/seen")).status_code == HTTPStatus.OK:
                    return
            await asyncio.sleep(0.05)


@pytest.fixture
async def client(ports: tuple[int, int, int]) -> AsyncGenerator[httpx2.AsyncClient, None]:
    """Return a client of the proxy."""
    async with client_for("https", ports[1]) as client:
        yield client


async def test_the_client_and_the_scheme(client: httpx2.AsyncClient) -> None:
    """The application sees both, although the proxy has opened the connection, without TLS."""
    assert (await client.get("/seen")).json() == [CLIENT, "https", PUBLIC_NAME]


async def test_the_port_of_the_public_name(client: httpx2.AsyncClient) -> None:
    """The application gets it too: a page says it in ``Origin``, with which kwik compares the host."""
    name = f"{PUBLIC_NAME}:8443"
    assert (await client.get("/seen", headers={"Host": name})).json() == [CLIENT, "https", name]


async def test_what_the_client_has_invented(client: httpx2.AsyncClient) -> None:
    """Its headers do not make it somebody else, however many it sends."""
    headers = [
        ("X-Forwarded-For", INVENTED),
        ("X-Forwarded-For", f"{INVENTED}, 10.0.0.1"),
        ("X-Forwarded-Proto", "http"),
    ]
    assert (await client.get("/seen", headers=headers)).json() == [CLIENT, "https", PUBLIC_NAME]


@pytest.mark.parametrize("media_type", ["text/event-stream", "application/jsonl", "application/x-ndjson"])
async def test_the_first_line_of_a_stream(client: httpx2.AsyncClient, media_type: str) -> None:
    """It arrives while the stream is open, also for a client to whom the proxy may send it compressed."""
    async with (
        asyncio.timeout(LINE_LIMIT),
        client.stream("GET", "/stream", params={"media_type": media_type}, headers=GZIP) as response,
    ):
        assert await anext(response.aiter_lines()) == "data: 1"


async def test_a_websocket(client: httpx2.AsyncClient) -> None:
    """The proxy passes the upgrade on, and says who the client is there too."""
    url, port = f"wss://{PUBLIC_NAME}{PREFIX}/echo", client.base_url.port
    async with connect(url, host=HOST, port=port, ssl=trusting(), local_addr=(CLIENT, 0), proxy=None) as socket_:
        assert json.loads(await socket_.recv()) == [CLIENT, "wss"]
        await socket_.send("hello")
        assert await socket_.recv() == "hello"


async def test_an_upload(client: httpx2.AsyncClient) -> None:
    """Twenty megabytes arrive, of which kwik takes a hundred."""
    response = await client.post("/upload", content=b"x" * UPLOAD_BYTES)
    assert (response.status_code, response.json()) == (HTTPStatus.OK, UPLOAD_BYTES)


async def test_who_compresses(client: httpx2.AsyncClient, ports: tuple[int, int, int]) -> None:
    """The proxy does, and kwik does not."""
    through_the_proxy = await client.get("/long", headers=GZIP)
    async with client_for("http", ports[2]) as direct:
        from_kwik = await direct.get("/long", headers=GZIP)
    assert through_the_proxy.headers.get("Content-Encoding") == "gzip"
    assert "Content-Encoding" not in from_kwik.headers
    assert through_the_proxy.json() == from_kwik.json()


async def test_http_leads_to_https(ports: tuple[int, int, int]) -> None:
    """Nothing is served in the clear."""
    async with client_for("http", ports[0]) as client:
        response = await client.get("/seen")
    assert response.is_redirect
    assert response.headers["Location"].startswith(f"https://{PUBLIC_NAME}")


@pytest.mark.parametrize("tls_name", [PUBLIC_NAME, OTHER_NAME])
async def test_another_name_does_not_reach_the_application(ports: tuple[int, int, int], tls_name: str) -> None:
    """Otherwise the application would take a name that somebody has invented for its own, as in a link."""
    async with client_for("https", ports[1]) as client:
        with suppress(httpx2.TransportError):
            response = await client.get("/seen", headers={"Host": OTHER_NAME}, extensions={"sni_hostname": tls_name})
            # The application would answer with the name.
            assert OTHER_NAME not in response.text


async def test_another_name_beside_that_of_the_address(client: httpx2.AsyncClient) -> None:
    """A request may have the whole address in its first line. The proxy goes by that, and so must the application."""
    whole = f"https://{PUBLIC_NAME}{PREFIX}/seen".encode()
    response = await client.get("/seen", headers={"Host": OTHER_NAME}, extensions={"target": whole})
    assert OTHER_NAME not in response.text


async def test_two_proxies_in_a_row(tmp_path: Path, certificate: tuple[Path, Path]) -> None:
    """Traefik in front of nginx: the client is the one that Traefik has seen, and so is the scheme."""
    inner_port = free_port()
    inner = tmp_path / "inner.conf"
    with production_server(tmp_path, APPLICATION, **settings_in("Kwik behind two proxies")) as server:
        replacements = {"listen 80;": f"listen {HOST}:{inner_port};", UPSTREAM: f"{HOST}:{server.port()}"}
        inner.write_text(adapted("nginx.conf behind another proxy", replacements))
        with (
            container(IMAGE_OF_NGINX, {inner: "/etc/nginx/nginx.conf"}, inner_port),
            traefik(tmp_path, f"{HOST}:{inner_port}", certificate) as (_, https),
        ):
            headers = {"X-Forwarded-For": f"{INVENTED}, {INVENTED}, {INVENTED}", "X-Forwarded-Proto": "http"}
            async with client_for("https", https) as client:
                await until_it_serves(client)
                assert (await client.get("/seen", headers=headers)).json() == [CLIENT, "https", PUBLIC_NAME]
                await test_the_port_of_the_public_name(client)
                await test_another_name_beside_that_of_the_address(client)
                await test_a_websocket(client)
                await test_the_first_line_of_a_stream(client, "application/jsonl")
                await test_an_upload(client)
