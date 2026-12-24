"""Uvicorn's graceful shutdown must end before gunicorn kills the worker, whichever signal has stopped the master."""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from gunicorn.config import Config
from gunicorn.glogging import Logger

from kwik.applications.run import run
from kwik.applications.uvicorn import GRACEFUL_SHUTDOWN_MARGIN, KwikUvicornWorker

if TYPE_CHECKING:
    from collections.abc import Generator

GUNICORN_GRACEFUL = 30
SHORT_GRACEFUL = 3
CONFIGURED_GRACEFUL = 45
PRODUCTION_SECRET_KEY = "a-production-secret-key-of-at-least-32-bytes"
HOST = "127.0.0.1"
# Nothing listens there: the server starts without a database.
NO_PORT = "1"
WORKERS = 2
# Only ends a test that would otherwise hang.
SERVER_TIMEOUT = 60
POLL_SECONDS = 0.05
# A server that needs longer has waited for gunicorn to kill its workers.
QUICK_SECONDS = GUNICORN_GRACEFUL / 2
STARTED = "Kwik application lifespan started."
ENDED = "Kwik application lifespan ended."
BEGUN = "the request has begun"
ANSWER = "the answer of a request that has run on"
APPLICATION = f"""
import asyncio

from fastapi import APIRouter

from kwik import Kwik
from kwik.settings import BaseKwikSettings

router = APIRouter()


@router.get("/slow")
async def slow() -> str:
    print({BEGUN!r}, flush=True)
    await asyncio.sleep(1)
    return {ANSWER!r}


kwik_app = Kwik(settings=BaseKwikSettings(), api_router=router)
"""
REQUEST = f"GET /api/v1/slow HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode()


def _worker(graceful_timeout: int) -> KwikUvicornWorker:
    """Build a worker the way gunicorn's arbiter does, with the given graceful timeout."""
    cfg = Config()
    cfg.set("graceful_timeout", graceful_timeout)
    return KwikUvicornWorker(
        age=0,
        ppid=os.getpid(),
        sockets=[],
        app=MagicMock(),
        timeout=GUNICORN_GRACEFUL,
        cfg=cfg,
        log=Logger(cfg),
    )


def test_shutdown_timeout_is_graceful_timeout_minus_margin() -> None:
    """The worker leaves a margin below gunicorn's graceful timeout."""
    worker = _worker(GUNICORN_GRACEFUL)
    assert worker.config.timeout_graceful_shutdown == GUNICORN_GRACEFUL - GRACEFUL_SHUTDOWN_MARGIN


def test_shutdown_timeout_never_below_one_second() -> None:
    """A graceful timeout smaller than the margin still yields a positive timeout."""
    assert _worker(SHORT_GRACEFUL).config.timeout_graceful_shutdown == 1


def test_run_passes_graceful_timeout_to_gunicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production mode hands BACKEND_GRACEFUL_TIMEOUT to gunicorn."""
    monkeypatch.setenv("KWIK_APP_ENV", "production")
    monkeypatch.setenv("KWIK_SECRET_KEY", PRODUCTION_SECRET_KEY)
    monkeypatch.setenv("KWIK_BACKEND_GRACEFUL_TIMEOUT", str(CONFIGURED_GRACEFUL))
    with patch("kwik.applications.run.KwikGunicornApplication") as application:
        run("myproject.main")
    options = application.call_args.args[1]
    assert options["graceful_timeout"] == CONFIGURED_GRACEFUL


class ProductionServer:
    """A server that `kwik` has started in production, and what it writes."""

    def __init__(self, process: subprocess.Popen[bytes], log: Path) -> None:
        """Take the process of gunicorn's master, and the file with the output of all processes."""
        self.process = process
        self.log = log

    def wait_for(self, text: str, times: int = 1) -> None:
        """Return when the output has `text` so many times."""
        deadline = time.monotonic() + SERVER_TIMEOUT
        while self.log.read_text().count(text) < times:
            assert self.process.poll() is None, self.log.read_text()
            assert time.monotonic() < deadline, self.log.read_text()
            time.sleep(POLL_SECONDS)

    def connect(self) -> socket.socket:
        """Return a connection to the server."""
        found = re.search(rf"Listening at: http://{HOST}:(\d+)", self.log.read_text())
        assert found is not None
        return socket.create_connection((HOST, int(found[1])), timeout=SERVER_TIMEOUT)


@contextmanager
def production_server(directory: Path) -> Generator[ProductionServer, None, None]:
    """Run gunicorn with kwik's workers around the block, in a process group of its own, and leave none of them."""
    (directory / "main.py").write_text(APPLICATION)
    environment = os.environ | {
        "KWIK_APP_ENV": "production",
        "KWIK_SECRET_KEY": PRODUCTION_SECRET_KEY,
        "KWIK_BACKEND_HOST": HOST,
        "KWIK_BACKEND_PORT": "0",
        "KWIK_BACKEND_WORKERS": str(WORKERS),
        "KWIK_BACKEND_GRACEFUL_TIMEOUT": str(GUNICORN_GRACEFUL),
        "KWIK_LOG_LEVEL": "DEBUG",
        "KWIK_POSTGRES_SERVER": HOST,
        "KWIK_POSTGRES_PORT": NO_PORT,
    }
    log = directory / "output"
    with log.open("wb") as output:
        process = subprocess.Popen(  # noqa: S603 - the script of this environment
            [Path(sys.executable).with_name("kwik"), "main:kwik_app"],
            cwd=directory,
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        server = ProductionServer(process, log)
        server.wait_for(STARTED, times=WORKERS)
        yield server
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(SERVER_TIMEOUT)


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGQUIT, signal.SIGTERM], ids=lambda sent: sent.name)
def test_the_workers_stop_in_order_when_the_master_gets_a_signal(tmp_path: Path, stop_signal: signal.Signals) -> None:
    """The request that runs is answered, the lifespan of each worker ends, and nothing waits for a time limit."""
    with production_server(tmp_path) as server, server.connect() as connection:
        connection.sendall(REQUEST)
        server.wait_for(BEGUN)

        sent = time.monotonic()
        server.process.send_signal(stop_signal)
        answer = b"".join(iter(lambda: connection.recv(1024), b""))
        status = server.process.wait(SERVER_TIMEOUT)

        assert time.monotonic() - sent < QUICK_SECONDS
        assert status == 0
        assert ANSWER.encode() in answer
        assert server.log.read_text().count(ENDED) == WORKERS
