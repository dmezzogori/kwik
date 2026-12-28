"""
The cookies that kwik writes and reads, and the guard that goes with them.

A browser sends a cookie by itself, also with a request that a page of another host has caused. ``SameSite=Strict``
stops that for other sites, but not for another host of the same domain. So whoever reads or writes a cookie here asks
`_refuse_other_sites` first.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from fastapi import Response

from kwik.exceptions import OtherOriginError
from kwik.logging import logger
from kwik.settings import _COOKIE_PREFIX

if TYPE_CHECKING:
    from fastapi import Request

    from kwik.settings import BaseKwikSettings

_HANDBOOK_SECTION: Final = "https://davide.mezzogori.com/kwik/authentication/#other-origins"

_SAFE_METHODS: Final = {"GET", "HEAD", "OPTIONS"}
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}

# The names of which kwik has said already that a browser sends two. They come from the application, so they are few.
_seen_twice: set[str] = set()


def _is_own(origin: str, host: str) -> bool:
    """
    Return whether an ``Origin`` names the host of the request, with its port.

    The scheme is left out: behind a proxy the application may not know its own.
    """
    try:
        page, own = urlsplit(origin), urlsplit(f"//{host}")
        ports = page.port, own.port
    except ValueError:
        # A port that is no number, or an address that is none.
        return False
    default = _DEFAULT_PORTS.get(page.scheme)
    if default is None or not page.hostname or page.hostname != own.hostname:
        return False
    return (ports[0] or default) == (ports[1] or default)


def _refuse_other_sites(request: Request, settings: BaseKwikSettings) -> None:
    """
    Raise `OtherOriginError` for a request that can change something and that a page of another origin has caused.

    It is the rule of the standard library of Go, with the CORS list in front. A page cannot forge either header. A
    request without both comes from no browser, so it has no cookie that somebody could abuse.
    """
    if request.method in _SAFE_METHODS:
        return
    origin, site = request.headers.get("origin"), request.headers.get("sec-fetch-site")
    # str(AnyHttpUrl) ends in "/", which no browser Origin header does.
    if origin and origin in {str(listed).rstrip("/") for listed in settings.BACKEND_CORS_ORIGINS}:
        return
    host = request.headers.get("host", "")
    # A browser that does not send the first header, as over plain http, sends ``Origin``.
    is_own = site in {"same-origin", "none"} if site else not origin or _is_own(origin, host)
    if is_own:
        return
    logger.warning(
        "{} {} refused, since it counts as one that a page of another origin has caused: Origin {}, Host {}, "
        "Sec-Fetch-Site {}. If the page is yours, put its origin into KWIK_BACKEND_CORS_ORIGINS, or let the proxy hand "
        "on Host with its port. See {}",
        request.method,
        request.url.path,
        origin,
        host,
        site,
        _HANDBOOK_SECTION,
    )
    raise OtherOriginError


def _cookie_name(name: str, settings: BaseKwikSettings) -> str:
    """Return the name that the cookie has in the browser: without its prefix when it is not `Secure`."""
    return name if settings.COOKIE_SECURE else _COOKIE_PREFIX.sub("", name, count=1)


def _write_cookie(  # noqa: PLR0913
    response: Response, name: str, value: str, *, path: str, max_age: int, settings: BaseKwikSettings
) -> None:
    """Add a cookie to `response` that no script reads and no other site sends."""
    response.set_cookie(
        _cookie_name(name, settings),
        value,
        max_age=max_age,
        path=path,
        secure=settings.COOKIE_SECURE,
        httponly=True,
        samesite="strict",
    )


def _deletion(name: str, *, path: str, settings: BaseKwikSettings) -> str:
    """Return the ``Set-Cookie`` header that deletes a cookie, for a response or for the ``headers`` of an error."""
    response = Response()
    _write_cookie(response, name, "", path=path, max_age=0, settings=settings)
    return response.headers["set-cookie"]


def _read_cookie(request: Request, name: str, settings: BaseKwikSettings) -> str | None:
    """
    Return the value of a cookie, or None.

    It is None too when the browser has sent two of the name: another host of the domain can set one, and nothing tells
    which is the one of kwik. ``request.cookies`` has the last one only.
    """
    name = _cookie_name(name, settings)
    pairs = [pair.partition("=") for line in request.headers.getlist("cookie") for pair in line.split(";")]
    values = [value.strip() for key, _, value in pairs if key.strip() == name]
    if len(values) > 1 and name not in _seen_twice:
        _seen_twice.add(name)
        logger.warning(
            "A browser has sent two cookies with the name {}, and kwik uses neither: another host of the domain may "
            "have set one, or the application itself, as with another path before. Kwik says this once. See {}",
            name,
            _HANDBOOK_SECTION,
        )
    return values[0] if len(values) == 1 else None
