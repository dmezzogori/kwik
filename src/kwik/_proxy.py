"""
The proxies in front of an application: how many there are, and one that kwik does not know.

A proxy is the peer of every connection, and says in ``X-Forwarded-For`` and ``X-Forwarded-Proto`` who the client is.
Any client can send these headers too. uvicorn's middleware believes the proxies whose addresses it is given; the
middlewares here go by a number of proxies instead, and warn about a proxy that nobody has named.
"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from typing import TYPE_CHECKING, Any, Final, cast

from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp, Receive, Scope, Send

_HANDBOOK_PAGE: Final = "https://davide.mezzogori.com/kwik/proxy/"

# Where a proxy of one's own stands. `ipaddress` calls more networks private, as those for documentation, and not the
# one of Tailscale and of the pods of many Kubernetes clusters, which is the fifth here.
_PRIVATE_NETWORKS: Final = tuple(
    ip_network(network)
    for network in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "169.254.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)

_SECURE_SCHEMES: Final = {"https", "wss"}
_PLAIN_SCHEMES: Final = {"http", "ws"}

# A proxy that sets the header does so on each request, which so many tell.
_WATCHED_REQUESTS: Final = 20
# An intranet without a proxy has a peer for each client, so not all of them are watched.
_WATCHED_PEERS: Final = 100


def _parse_address(text: str) -> IPv4Address | IPv6Address | None:
    """Return the address that `text` is, where an IPv4 address that is written as IPv6 is the IPv4 one, or None."""
    try:
        address = ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _is_private(host: str) -> bool:
    """Return whether `host` is an address of a private network, or of this host."""
    address = _parse_address(host)
    return address is not None and any(address in network for network in _PRIVATE_NETWORKS)


def _addresses_in(trusted: str) -> Callable[[str], bool]:
    """Return what tells whether an address is among `trusted`, which is read as uvicorn reads it."""
    return ProxyHeadersMiddleware(cast("Any", None), trusted_hosts=trusted).trusted_hosts.__contains__


def _client_in(entry: str) -> str | None:
    """Return the address in an entry of ``X-Forwarded-For``, which may have a port, or None when it has none."""
    host = entry
    if entry.startswith("["):
        host, _, port = entry[1:].partition("]")
        port = port.removeprefix(":")
    elif entry.count(":") == 1:
        host, _, port = entry.partition(":")
    else:
        port = ""
    if port and not port.isdecimal():
        return None
    address = _parse_address(host)
    return None if address is None else str(address)


def _values(scope: Scope, name: bytes) -> list[str]:
    """Return the values of a header, one for each of its lines."""
    return [value.decode("latin-1").strip() for key, value in scope["headers"] if key == name]


def _was_read_by_the_server(peer: tuple[str, int] | None) -> bool:
    """Return whether the server has put the client into the place of the peer: no connection has the port 0."""
    return peer is not None and bool(peer[0]) and not peer[1]


class ProxyCountMiddleware:
    """
    Take the client from ``X-Forwarded-For`` by the number of proxies in front, and the scheme from their header.

    Each proxy adds the address of its peer at the right, so with two of them the second entry from the right is what
    the outermost one has seen. Whatever a client has invented is further left. The headers are believed only from a
    private address or a unix socket, or from the addresses in `trusted` where these are given.
    """

    def __init__(self, app: ASGIApp, *, count: int, trusted: str | None) -> None:
        """Wrap `app` behind `count` proxies."""
        self.app = app
        self.count = count
        self.trusted = None if trusted is None else _addresses_in(trusted)
        self._has_warned = False
        self._has_warned_about_the_server = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Rewrite the client and the scheme of a request or a WebSocket."""
        if scope["type"] in {"http", "websocket"}:
            peer = scope.get("client")
            if _was_read_by_the_server(peer):
                # The peer is not known any more, and the server has believed it. To count is no worse, and better than
                # the first entry, which the server takes when it believes everybody.
                self._warn_about_the_server(scope)
                self._rewrite(scope)
            elif self._believes(peer):
                self._rewrite(scope)
        await self.app(scope, receive, send)

    def _believes(self, peer: tuple[str, int] | None) -> bool:
        """Return whether the headers of a connection from `peer` are believed."""
        host = peer[0] if peer else ""
        if self.trusted is not None:
            return self.trusted(host)
        return not host or _is_private(host)

    def _rewrite(self, scope: Scope) -> None:
        """Put what the headers say into `scope`."""
        schemes = _values(scope, b"x-forwarded-proto")
        if schemes and schemes[-1] in _SECURE_SCHEMES | _PLAIN_SCHEMES:
            is_secure = schemes[-1] in _SECURE_SCHEMES
            plain = "ws" if scope["type"] == "websocket" else "http"
            scope["scheme"] = f"{plain}s" if is_secure else plain

        lines = _values(scope, b"x-forwarded-for")
        if not lines:
            # As a health check that does not come through the proxy.
            return
        entries = [entry.strip() for line in lines for entry in line.split(",") if entry.strip()]
        if len(entries) < self.count:
            self._warn("has fewer entries than KWIK_PROXY_COUNT={}", self.count)
            return
        client = _client_in(entries[-self.count])
        if client is None:
            self._warn("has an entry that is no address in place {} from the right", self.count)
            return
        # The port of the client is not known, for which uvicorn puts 0 too.
        scope["client"] = (client, 0)

    def _warn_about_the_server(self, scope: Scope) -> None:
        """Log once that the server reads the header too, which hides from kwik who has sent it."""
        if self._has_warned_about_the_server or not _values(scope, b"x-forwarded-for"):
            return
        self._has_warned_about_the_server = True
        logger.warning(
            "The server reads X-Forwarded-For before kwik counts the proxies, so kwik cannot see whether the header "
            "comes from a proxy: whoever reaches the server past it can choose an address. Start the server with "
            "--no-proxy-headers, or with `kwik`. See {}",
            _HANDBOOK_PAGE,
        )

    def _warn(self, problem: str, *values: object) -> None:
        """Log once what is wrong with the header; the client of such a request is the proxy."""
        if self._has_warned:
            return
        self._has_warned = True
        logger.warning(
            f"X-Forwarded-For {problem}: a proxy does not add the address of its client, or the number is too high. A "
            "client could choose its address then, so kwik does not believe such a header. See {}",
            *values,
            _HANDBOOK_PAGE,
        )


class UnknownProxyMiddleware:
    """
    Log once when requests seem to come from a proxy that is not in `trusted`, and change nothing.

    Every client seems to have the address of the proxy then. A proxy that sets ``X-Forwarded-For`` sets it on every
    request, so kwik looks at the first requests of a peer before it says something. It says nothing about a public
    address, since anybody can send the header, and nobody is to be told to believe a stranger.
    """

    def __init__(self, app: ASGIApp, *, trusted: str) -> None:
        """Wrap `app`, where the proxies in `trusted` are known."""
        self.app = app
        self.trusted = _addresses_in(trusted)
        self._has_warned = False
        # For each peer the number of its requests, and how many of them had the header.
        self._seen: dict[str, tuple[int, int]] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Look at a request or a WebSocket, and pass it on as it is."""
        if not self._has_warned and scope["type"] in {"http", "websocket"}:
            self._look_at(scope)
        await self.app(scope, receive, send)

    def _look_at(self, scope: Scope) -> None:
        """Count the request for its peer, and log at the last one that counts."""
        peer = scope.get("client")
        if not peer or not peer[0] or _was_read_by_the_server(peer):
            return
        host = peer[0]
        if host in self._seen:
            requests, with_header = self._seen[host]
        elif len(self._seen) < _WATCHED_PEERS and _is_private(host) and not self.trusted(host):
            requests = with_header = 0
        else:
            return
        if requests == _WATCHED_REQUESTS:
            return
        requests += 1
        with_header += bool(_values(scope, b"x-forwarded-for"))
        self._seen[host] = (requests, with_header)
        if requests == _WATCHED_REQUESTS and with_header:
            self._has_warned = True
            self._warn(host, sets_it_itself=with_header == requests)

    @staticmethod
    def _warn(host: str, *, sets_it_itself: bool) -> None:
        """Log what an administrator can do about the peer `host`."""
        if sets_it_itself:
            logger.warning(
                "Requests come from {} with X-Forwarded-For, which kwik does not believe: every client seems to have "
                "that address. If it is your proxy and sets the header itself, set KWIK_FORWARDED_ALLOW_IPS={}. If it "
                "is the gateway of Docker, or a proxy that passes on what the client sends, set nothing: the client "
                "can write what it wants. See {}",
                host,
                host,
                _HANDBOOK_PAGE,
            )
        else:
            logger.warning(
                "Requests come from {} with and without X-Forwarded-For, which kwik does not believe. If it is your "
                "proxy, sets the header for every client, and those without are its own, as a health check, set "
                "KWIK_FORWARDED_ALLOW_IPS={}. If it passes on what the client sends, as nginx does with proxy_pass "
                "alone, let it set the header first. See {}",
                host,
                host,
                _HANDBOOK_PAGE,
            )
