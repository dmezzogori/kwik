"""`wait_for_database` returns when PostgreSQL answers, and says what it waits for."""

from __future__ import annotations

import asyncio
import socket
import time
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.pool import NullPool

from kwik.database import on_engine_created, wait_for_database
from tests.support import forwarding

if TYPE_CHECKING:
    from collections.abc import Generator

    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.settings import BaseKwikSettings

INTERVAL = 0.05
SHORT = 0.4
# What a slow computer may add.
MARGIN = 2.0
FOR_EVER = 3600
PASSWORD = "a-password-that-no-log-shows"


def free_port() -> int:
    """Return a port on which nobody listens yet."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


@pytest.fixture
def engines() -> Generator[list[AsyncEngine], None, None]:
    """Collect the engines that kwik makes."""
    collected: list[AsyncEngine] = []
    unregister = on_engine_created(collected.append)
    yield collected
    unregister()


def lines(messages: list[str]) -> list[str]:
    """Return the lines of the log about the database."""
    return [line for message in messages for line in message.splitlines() if "database" in line]


async def test_a_server_that_is_there(
    settings: BaseKwikSettings, engines: list[AsyncEngine], loguru_messages: list[str]
) -> None:
    """There is nothing to say, and nothing is left."""
    await wait_for_database(settings)
    assert not loguru_messages
    (engine,) = engines
    assert isinstance(engine.pool, NullPool)


async def test_a_server_that_comes_later(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """One line says what it waits for, and one how long it has waited."""
    async with forwarding(settings) as forwarder:
        port = free_port()
        waiting = asyncio.create_task(wait_for_database(forwarder.in_front_of(port), interval=INTERVAL))
        await asyncio.sleep(4 * INTERVAL)
        assert not waiting.done()
        await forwarder.start(port)
        await waiting

    begun, over = lines(loguru_messages)
    assert "WARNING" in begun
    assert f"127.0.0.1:{port}/" in begun
    assert "Connection refused" in begun
    assert "INFO" in over
    assert "seconds" in over


async def test_a_server_that_does_not_come(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """The error has the last reason, and comes in time."""
    port = free_port()
    started = time.monotonic()
    async with forwarding(settings) as forwarder:
        with pytest.raises(TimeoutError, match=rf"127\.0\.0\.1:{port}/.*{SHORT} seconds.*Connection refused"):
            await wait_for_database(forwarder.in_front_of(port), timeout=SHORT, interval=INTERVAL)
    assert SHORT <= time.monotonic() - started < SHORT + MARGIN
    assert len(lines(loguru_messages)) == 1


async def test_a_long_interval_ends_with_the_time(settings: BaseKwikSettings) -> None:
    """The last attempt comes when the time is up, and not later."""
    started = time.monotonic()
    async with forwarding(settings) as forwarder:
        with pytest.raises(TimeoutError):
            await wait_for_database(forwarder.in_front_of(free_port()), timeout=SHORT, interval=FOR_EVER)
    assert time.monotonic() - started < SHORT + MARGIN


async def test_the_last_attempt_has_no_time_left(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """It says nothing about the server, so the error has the reason that was there before."""
    async with forwarding(settings) as forwarder:
        port = free_port()
        waiting = asyncio.create_task(
            wait_for_database(forwarder.in_front_of(port), timeout=2 * SHORT, interval=INTERVAL)
        )
        await asyncio.sleep(SHORT)
        forwarder.flows.clear()
        await forwarder.start(port)
        with pytest.raises(TimeoutError, match="Connection refused"):
            await waiting
    assert len(lines(loguru_messages)) == 1


async def test_a_server_that_hangs(
    settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each attempt has an end, and a server that comes to itself is found."""
    monkeypatch.setattr("kwik.database._ATTEMPT_SECONDS", SHORT)
    async with forwarding(settings) as forwarder:
        forwarder.flows.clear()
        behind = forwarder.in_front_of(await forwarder.start())
        waiting = asyncio.create_task(wait_for_database(behind, interval=INTERVAL))
        while forwarder.connections <= 1:  # noqa: ASYNC110 - the forwarder only counts
            await asyncio.sleep(INTERVAL)
        forwarder.flows.set()
        await waiting
    assert f"no answer within {SHORT} seconds" in lines(loguru_messages)[0]


async def test_a_wrong_password(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """It looks like a server that is not up yet, so it is tried again. The log has what the server says."""
    wrong = type(settings).model_validate(
        settings.model_dump(exclude={"SQLALCHEMY_DATABASE_URI"}) | {"POSTGRES_PASSWORD": PASSWORD}
    )
    with pytest.raises(TimeoutError, match="password authentication failed") as caught:
        await wait_for_database(wrong, timeout=SHORT, interval=INTERVAL)
    assert "password authentication failed" in lines(loguru_messages)[0]
    assert PASSWORD not in "".join(loguru_messages) + str(caught.value)


async def test_a_reason_that_changes(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """Each reason has a line, and not each attempt."""
    async with forwarding(settings) as forwarder:
        port = free_port()
        wrong = forwarder.in_front_of(port, POSTGRES_PASSWORD=PASSWORD)
        waiting = asyncio.create_task(wait_for_database(wrong, timeout=4 * SHORT, interval=INTERVAL))
        await asyncio.sleep(SHORT)
        await forwarder.start(port)
        with pytest.raises(TimeoutError):
            await waiting
    first, second = lines(loguru_messages)
    assert "Connection refused" in first
    assert "password authentication failed" in second


async def test_a_single_attempt(settings: BaseKwikSettings, engines: list[AsyncEngine]) -> None:
    """With `timeout=0` it asks once."""
    await wait_for_database(settings, timeout=0)
    async with forwarding(settings) as forwarder:
        with pytest.raises(TimeoutError):
            await wait_for_database(forwarder.in_front_of(free_port()), timeout=0, interval=FOR_EVER)
    assert len(engines) == 1 + 1


async def test_an_error_that_waiting_does_not_help(
    settings: BaseKwikSettings, engines: list[AsyncEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is raised at once."""
    monkeypatch.setattr("kwik.database._PING", "SELECT nothing_of_that_name")
    with pytest.raises(ProgrammingError):
        await wait_for_database(settings, interval=FOR_EVER)
    assert len(engines) == 1


async def test_a_connection_that_is_lost(settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server has gone down between the connection and the statement, as when it starts for the first time."""
    monkeypatch.setattr("kwik.database._PING", "SELECT pg_terminate_backend(pg_backend_pid())")
    with pytest.raises(TimeoutError, match="terminating connection"):
        await wait_for_database(settings, timeout=SHORT, interval=INTERVAL)


@pytest.mark.parametrize("arguments", [{"timeout": -1}, {"interval": 0}, {"interval": -1}])
async def test_arguments_that_cannot_be(settings: BaseKwikSettings, arguments: dict[str, float]) -> None:
    """Without an interval it would keep the server busy."""
    with pytest.raises(ValueError, match=next(iter(arguments))):
        await wait_for_database(settings, **arguments)


async def test_the_caller_can_give_up(settings: BaseKwikSettings) -> None:
    """The wait ends at once."""
    async with forwarding(settings) as forwarder:
        waiting = asyncio.create_task(wait_for_database(forwarder.in_front_of(free_port()), interval=FOR_EVER))
        await asyncio.sleep(SHORT)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
