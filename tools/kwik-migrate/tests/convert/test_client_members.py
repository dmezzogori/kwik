"""Tests for what tests do with a client besides its requests: the hooks they give it, and what only a sync one has."""

from pathlib import Path
from textwrap import dedent

import pytest

from .test_tests_rewrite import converted, entries_at

HOOKS = """
from functools import partial
from unittest.mock import AsyncMock, MagicMock
import pytest
from app.crud import crud_books
from app.services import http
from fastapi import FastAPI
from fastapi.testclient import TestClient
from vendor import signed
seen = []
def sign(request): request.headers["x-name"] = "a"
def named(request, name): request.headers["x-name"] = name
def told(request) -> None: return request.headers.update({"x-name": "a"})
def through(request): return later(request)
def unsure(request): return signed(request)
async def later(request): request.headers["x-name"] = "a"
def audit(request): crud_books.get(entity_id=1, context=None)
class Signer:
    def __init__(self, name): self.name = name
    def sign(self, request): request.headers["x-name"] = self.name
    async def later(self, request): request.headers["x-name"] = self.name
    def through(self, request): return self.later(request)
    def plainly(self, request): return self.sign(request)
    @classmethod
    def made(cls, request): return cls("a").later(request)
def saving(signer, request): return signer.later(request)
TABLE = {"sign": sign, "later": later}
class Signing:
    def __call__(self, request): request.headers["x-name"] = "a"
@pytest.fixture
def signer(): return Signer("a")
@pytest.fixture
def other(): return TestClient(FastAPI())
"""


@pytest.mark.parametrize(
    ("adding", "severity"),
    [
        (
            """
            client.event_hooks["request"].append(sign)
            client.event_hooks["request"].insert(0, sign)
            client.event_hooks["response"].extend([later, sign])
            client.event_hooks["request"] = [sign]
            client.event_hooks["request"] = [*client.event_hooks["request"], sign]
            client.event_hooks["request"] += [sign]
            client.event_hooks = {"request": [sign], "response": [later]}
            client.event_hooks = {"request": own}
            client.event_hooks = dict(request=[sign])
            client.event_hooks.update({"request": [sign]})
            client.event_hooks |= {"request": [sign]}
            client.event_hooks.setdefault("request", []).append(sign)
            hooks = client.event_hooks["request"]; hooks.append(sign)
            client.sibling().event_hooks["request"].append(sign)
            client.event_hooks["request"].append(told)
            client.event_hooks["request"].append(partial(named, name="a"))
            client.event_hooks["request"].append(signer.sign)
            client.event_hooks["request"].append(Signer("a").sign)
            client.event_hooks["request"].append(signer.plainly)
            client.event_hooks["request"].append(Signing())
            client.event_hooks["request"].append(lambda request: None)
            client.event_hooks["request"].append(lambda request: sign(request))
            client.event_hooks["request"].append(lambda request: request.headers.update(a="b"))
            client.event_hooks["request"].append(seen.append)
            client.event_hooks["request"].append(print)
            client.event_hooks["request"].append(MagicMock())
            setattr(client, "event_hooks", {"request": [sign]})
            monkeypatch.setattr(client, "event_hooks", {"request": [sign]})
            monkeypatch.setitem(client.event_hooks, "request", [sign])
            monkeypatch.setitem(client.event_hooks, name="request", value=[sign])
            every = client.event_hooks; every["request"].append(sign)
            """,
            "edit",
        ),
        (
            """
            client.event_hooks["request"].append(signed)
            client.event_hooks["request"].append(unsure)
            client.event_hooks["request"].append(lambda request: signed(request))
            client.event_hooks["request"].append(unknown)
            client.event_hooks["request"].append(TABLE["later"])
            client.event_hooks = other.event_hooks
            client.event_hooks["request"].append(partial(saving, Signer("a")))
            client.event_hooks["request"].append(lambda request, signer=Signer("a"): signer.later(request))
            """,
            "review",
        ),
        (
            """
            client.event_hooks["request"].append(later)
            client.event_hooks["request"] = [later, signer.later]
            client.event_hooks["request"].append(through)
            client.event_hooks["request"].append(signer.through)
            client.event_hooks["request"].append(Signer("a").through)
            client.event_hooks["request"].append(Signer.made)
            client.event_hooks["request"].append(partial(later))
            client.event_hooks["request"].append(lambda request: later(request))
            client.event_hooks["response"].append(lambda response: response.aread())
            client.event_hooks["request"].append(AsyncMock())
            hooks = client.event_hooks
            client.event_hooks = {**client.event_hooks, "request": [later]}
            client.event_hooks = {**hooks, "request": [*hooks["request"], later]}
            client.event_hooks = hooks
            kept = client.event_hooks; kept = kept
            monkeypatch.setitem(client.event_hooks, "request", [*client.event_hooks["request"], later])
            monkeypatch.setattr(client, "base_url", sign)
            setattr(other, "event_hooks", {"request": [sign]})
            monkeypatch.setitem(other.event_hooks, "request", [sign])
            client.event_hooks["request"].remove(sign)
            client.event_hooks["request"].clear()
            client.event_hooks = {}
            assert sign not in client.event_hooks["request"]
            print(client.event_hooks, sign)
            other.event_hooks["request"].append(sign)
            http.event_hooks["request"].append(sign)
            """,
            None,
        ),
    ],
)
def test_the_hooks_of_the_client(tmp_path: Path, adding: str, severity: str | None) -> None:
    """An async client awaits its hooks, so each of them has to give something to await."""
    lines = dedent(adding).strip().splitlines()
    body = "".join(f"    {line}\n" for line in lines)
    source = f"{HOOKS.lstrip()}def test_a(client, signer, other, unknown, monkeypatch):\n    own = [sign]\n{body}"
    found = converted(tmp_path, test_a=source)
    at = entries_at(found, "test_a", source)
    assert at.pop("def other(): return TestClient(FastAPI())") == "CV061"
    assert at == ({} if severity is None else dict.fromkeys(lines, "CV061"))
    hooks = [entry for entry in found.entries if "hook" in entry.message]
    assert {entry.severity for entry in hooks} == ({severity} if severity else set())


@pytest.mark.parametrize(
    "adding",
    [
        'client.event_hooks["request"].append(audit)',
        'client.event_hooks["request"] = [later, audit]',
        'client.event_hooks = {"request": [audit]}',
        'hooks = client.event_hooks["request"]; hooks.append(audit)',
        'monkeypatch.setitem(client.event_hooks, "request", [audit])',
        'client.event_hooks["request"].append(partial(audit))',
        'client.event_hooks["request"].append(lambda request: audit(request))',
        'client.event_hooks["request"].append(lambda request: crud_books.get(entity_id=1, context=None))',
        'kept = [audit]; client.event_hooks["request"] = kept',
        'given = audit; client.event_hooks["request"].append(given)',
        'client.event_hooks["request"].append(audit); audit(1)',
    ],
)
def test_a_hook_that_becomes_a_coroutine_function(tmp_path: Path, adding: str) -> None:
    """The client awaits it, so nothing is left to do, neither now nor in a second run."""
    source = f"{HOOKS.lstrip()}def test_a(client, monkeypatch):\n    {adding}\n"
    found = converted(tmp_path, test_a=source)
    assert "async def audit(request): await crud_books.get" in found.files["tests/test_a.py"]
    assert set(entries_at(found, "test_a", source)) == {"def other(): return TestClient(FastAPI())"}


@pytest.mark.parametrize(
    ("adding", "code"),
    [
        # What else gets it, or calls it out of the list, does not await it.
        ('kept = [audit]; client.event_hooks["request"] = kept; kept[0](1)', "CV022"),
        ('client.event_hooks["request"].append(audit); unknown(audit)', "CV022"),
        ('other.event_hooks["request"].append(audit)', "CV022"),
        # The entry of the hook is enough.
        ('client.event_hooks["request"].append(MagicMock(spec=audit))', "CV061"),
    ],
)
def test_a_coroutine_function_that_more_than_the_client_gets(tmp_path: Path, adding: str, code: str) -> None:
    """A hook has one entry, where nothing awaits it."""
    source = f"{HOOKS.lstrip()}def test_a(client, other, unknown):\n    {adding}\n"
    at = entries_at(converted(tmp_path, test_a=source), "test_a", source)
    del at["def other(): return TestClient(FastAPI())"]
    assert at == {adding: code}


def test_what_the_entry_of_a_hook_says(tmp_path: Path) -> None:
    """It names the function to change, which may be behind an object, a parameter or ``partial``."""
    source = f"""{HOOKS.lstrip()}def read(response): seen.append(response.read())
def with_hook(client, hook):
    client.event_hooks["request"].append(hook)
def test_a(client):
    with_hook(client, sign)
    client.event_hooks["response"] = [read, Signing(), partial(named, name="a")]
    client.event_hooks["request"] += [seen.append, MagicMock()]
"""
    found = converted(tmp_path, test_a=source)
    fixes = [entry.fix for entry in found.entries if "hook" in entry.message]
    [of_parameter, of_list, of_others] = fixes
    assert of_parameter == "write `tests.test_a.sign` as `async def`, and `await` its other calls"
    names = ("tests.test_a.read", "tests.test_a.Signing.__call__", "tests.test_a.named")
    written = [f"write `{name}` as `async def`, and `await` its other calls" for name in names]
    body = "in a hook of a response, `await response.aread()` takes the place of `response.read()`"
    assert of_list == "; ".join([written[0], body, *written[1:]])
    another = "write an `async def` function that does the same as `seen.append`, and take it here"
    assert of_others == f"{another}; make `MagicMock()` an `AsyncMock`"


@pytest.mark.parametrize(("other", "count"), [("TestClient(FastAPI())", 1), ("client.sibling()", 0)])
def test_the_hooks_of_a_client_that_is_kwiks_for_some(tmp_path: Path, other: str, count: int) -> None:
    """No hook is right for a client that awaits it and for one that does not."""
    source = f"""{HOOKS.lstrip()}def with_hook(client):
    client.event_hooks["request"].append(later)
def test_a(client):
    with_hook(client)
    with_hook({other})
"""
    found = converted(tmp_path, test_a=source)
    assert [entry.code for entry in found.entries if "for some callers" in entry.message] == ["CV061"] * count


def test_the_hooks_of_a_client_of_2_0(tmp_path: Path) -> None:
    """They may be an argument too; coroutine functions have no entry, wherever they are."""
    source = f"""{HOOKS.lstrip()}from kwik.testing import KwikClient
KEPT = {{"request": [later], "response": []}}
async def test_a(client: KwikClient, signer):
    client.event_hooks = {{**KEPT, "request": [later, signer.later]}}
    async def inner(request): ...
    client.event_hooks["request"].append(inner)
    async with KwikClient(FastAPI(), event_hooks=KEPT) as own:
        await own.get("/")
async def test_b():
    client = KwikClient(FastAPI(), event_hooks={{"request": [later, sign]}})
    await client.get("/")
"""
    found = converted(tmp_path, test_a=source)
    [entry] = [entry for entry in found.entries if "hook" in entry.message]
    assert (entry.severity, "`sign` gives nothing" in entry.message) == ("edit", True)


def test_the_members_that_only_a_sync_client_has(tmp_path: Path) -> None:
    """They have an entry that says what to do in their place; those of another client are right as they are."""
    lines = """
        client.portal.call(later, None)
        assert client.portal is not None
        with client.portal.wrap_async_context_manager(opened()) as inside: print(inside)
        client.app_state["name"] = "a"
        print(client.async_backend)
        print(client.backend)
        client.wait_startup()
        client.wait_shutdown()
        client.lifespan()
        client.websocket_connect("/")
        portal = client.sibling().portal
    """
    lines = dedent(lines).strip().splitlines()
    right = "    print(other.portal, other.app_state, client.app, unknown.portal)\n"
    body = right + "".join(f"    {line}\n" for line in lines)
    source = f"{HOOKS.lstrip()}def test_a(client: TestClient, other, unknown, opened):\n{body}"
    found = converted(tmp_path, test_a=source)
    at = entries_at(found, "test_a", source)
    assert at.pop("def other(): return TestClient(FastAPI())") == "CV061"
    assert at == dict.fromkeys(lines, "CV061")
    fixes = [entry.fix or "" for entry in found.entries if "`httpx2.AsyncClient`" in entry.message]
    of_portal = [fix for fix in fixes if "in the place of `client.portal.call(function, ...)`" in fix]
    assert len(of_portal) == len([line for line in lines if ".portal" in line])
    assert "call a function that is no coroutine function without `await`" in of_portal[0]
    [of_state] = [fix for fix in fixes if "`client.app.state`" in fix]
    assert "have the application read it from `request.app.state` in the place of `request.state`" in of_state
    [of_socket] = [fix for fix in fixes if "TestClient(client.app).websocket_connect(...)" in fix]
    assert "`await session.refresh(x)`" in of_socket
    assert "receive what the route sends last before that" in of_socket


def test_a_websocket_beside_the_client(tmp_path: Path) -> None:
    """What the entry says to write has none itself, unlike the client for another application or for requests."""
    lines = """
        with TestClient(client.app).websocket_connect("/") as socket: print(socket)
        with TestClient(other.app).websocket_connect("/") as socket: print(socket)
        TestClient(client.app).get("/")
        both = TestClient(client.app)
    """
    lines = dedent(lines).strip().splitlines()
    source = f"{HOOKS.lstrip()}def test_a(client, other):\n" + "".join(f"    {line}\n" for line in lines)
    at = entries_at(converted(tmp_path, test_a=source), "test_a", source)
    assert at.pop("def other(): return TestClient(FastAPI())") == "CV061"
    assert at == dict.fromkeys(lines[1:], "CV061")


@pytest.mark.parametrize("member", ["portal.call(later, None)", "wait_startup()", "app_state.clear()", "close()"])
def test_a_member_of_a_client_that_is_kwiks_for_some(tmp_path: Path, member: str) -> None:
    """Neither what replaces it nor the member itself is right there for both."""
    source = f"""{HOOKS.lstrip()}def use(client):
    client.{member}
def test_a(client):
    use(client)
    use(TestClient(FastAPI()))
"""
    found = converted(tmp_path, test_a=source)
    assert [entry.line for entry in found.entries if "for some callers" in entry.message] == [
        source.splitlines().index(f"    client.{member}") + 1
    ]
