"""Tests for ``WorkerClient``, the per-worker client behind the ``client`` fixture."""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.dependencies.session import _get_session
from kwik.models import Permission
from kwik.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES, WorkerClient, rolled_back_session

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session as OrmSession

    from kwik.models import User

EXPECTED_LIFESPAN_STARTS = 1


@dataclass
class _App:
    """A small application whose routes read the session ``_get_session`` yields."""

    app: FastAPI
    lifespan_starts: int = 0


def _permission_exists(session: OrmSession, name: str) -> bool:
    return session.scalar(select(Permission.id).where(Permission.name == name)) is not None


def _permission_exists_outside(engine: Engine, name: str) -> bool:
    """Check ``name`` through a fresh connection, which only sees committed data."""
    with engine.connect() as connection:
        return connection.execute(select(Permission.id).where(Permission.name == name)).first() is not None


def _build_app(admin_user: User | None = None, thread_name: str = "", release: threading.Event | None = None) -> _App:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        holder.lifespan_starts += 1
        yield

    app = FastAPI(lifespan=lifespan)
    holder = _App(app=app)
    started: list[threading.Thread] = []

    @app.get("/ping")
    def ping(session: Session) -> dict[str, int]:
        return {"one": session.scalar(select(1)) or 0}

    @app.post("/permissions/{name}")
    def create_permission(name: str, session: Session) -> dict[str, str]:
        assert admin_user is not None
        session.add(Permission(name=name, creator_user_id=admin_user.id))
        session.flush()
        return {"name": name}

    @app.post("/threads")
    def start_thread() -> dict[str, str]:
        assert release is not None
        thread = threading.Thread(name=thread_name, target=release.wait)
        thread.start()
        started.append(thread)
        return {"name": thread_name}

    app.state.started_threads = started
    return holder


class TestWorkerClient:
    """One client per worker, handed to each test with its own session and a clean configuration."""

    def test_lifespan_runs_once_per_worker_client(self, engine: Engine) -> None:
        """Binding the client to several sessions does not restart the application."""
        holder = _build_app()
        with WorkerClient(holder.app, allowed_thread_prefixes=DEFAULT_ALLOWED_THREAD_PREFIXES) as worker_client:
            for _ in range(2):
                with rolled_back_session(engine) as session, worker_client.bind(session) as client:
                    assert client.get("/ping").status_code == HTTPStatus.OK

        assert holder.lifespan_starts == EXPECTED_LIFESPAN_STARTS

    def test_bind_restores_client_and_app_state(self, engine: Engine) -> None:
        """Headers, cookies, ``app.state`` and dependency overrides set in one test do not reach the next."""
        holder = _build_app()
        app = holder.app

        def _extra_dependency() -> None:
            return None

        with WorkerClient(app, allowed_thread_prefixes=DEFAULT_ALLOWED_THREAD_PREFIXES) as worker_client:
            with rolled_back_session(engine) as session:
                bound = worker_client.bind(session)
                client = bound.__enter__()
                client.headers["X-Test"] = "set"
                client.cookies.set("test-cookie", "set")
                app.state.x = "set"
                app.dependency_overrides[_extra_dependency] = _extra_dependency
                with pytest.raises(AssertionError, match="left dependency overrides behind"):
                    bound.__exit__(None, None, None)

                assert "X-Test" not in client.headers
                assert "test-cookie" not in client.cookies
                assert not hasattr(app.state, "x")
                assert _extra_dependency not in app.dependency_overrides
                assert _get_session not in app.dependency_overrides

            with rolled_back_session(engine) as session, worker_client.bind(session) as client:
                assert "X-Test" not in client.headers
                assert "test-cookie" not in client.cookies
                assert not hasattr(app.state, "x")
                assert set(app.dependency_overrides) == {_get_session}

    def test_removed_session_override_fails_bind(self, engine: Engine) -> None:
        """Removing the session override would let requests commit for real, so ``bind`` fails the test."""
        holder = _build_app()
        app = holder.app
        with WorkerClient(app, allowed_thread_prefixes=DEFAULT_ALLOWED_THREAD_PREFIXES) as worker_client:
            with rolled_back_session(engine) as session:
                bound = worker_client.bind(session)
                bound.__enter__()
                app.state.x = "set"
                app.dependency_overrides.pop(_get_session)
                with pytest.raises(AssertionError, match="removed dependency overrides"):
                    bound.__exit__(None, None, None)

                assert not hasattr(app.state, "x")
                assert not app.dependency_overrides

            with rolled_back_session(engine) as session, worker_client.bind(session) as client:
                assert client.get("/ping").status_code == HTTPStatus.OK
                assert set(app.dependency_overrides) == {_get_session}

    def test_api_write_visible_in_test_session_and_discarded(self, engine: Engine, admin_user: User) -> None:
        """The application writes through the test's session: visible at once, rolled back with it."""
        name = f"worker-client-{uuid4()}"
        holder = _build_app(admin_user)
        with WorkerClient(holder.app, allowed_thread_prefixes=DEFAULT_ALLOWED_THREAD_PREFIXES) as worker_client:
            with rolled_back_session(engine) as session, worker_client.bind(session) as client:
                assert client.post(f"/permissions/{name}").status_code == HTTPStatus.OK
                assert _permission_exists(session, name)

            assert not _permission_exists_outside(engine, name)

    def test_unexpected_thread_fails_bind(self, engine: Engine) -> None:
        """A thread the test leaves running fails the test when ``bind`` exits."""
        release = threading.Event()
        holder = _build_app(thread_name="leaky", release=release)
        with WorkerClient(holder.app, allowed_thread_prefixes=DEFAULT_ALLOWED_THREAD_PREFIXES) as worker_client:
            try:
                with rolled_back_session(engine) as session:
                    bound = worker_client.bind(session)
                    bound.__enter__().post("/threads")
                    with pytest.raises(AssertionError, match="leaky"):
                        bound.__exit__(None, None, None)
            finally:
                release.set()
                for thread in holder.app.state.started_threads:
                    thread.join()

    def test_allowed_thread_prefix_passes(self, engine: Engine) -> None:
        """A thread whose name starts with an allowed prefix may keep running."""
        release = threading.Event()
        holder = _build_app(thread_name="allowed-x", release=release)
        with WorkerClient(
            holder.app, allowed_thread_prefixes=(*DEFAULT_ALLOWED_THREAD_PREFIXES, "allowed-")
        ) as worker_client:
            try:
                with rolled_back_session(engine) as session, worker_client.bind(session) as client:
                    assert client.post("/threads").status_code == HTTPStatus.OK
                    assert [thread.is_alive() for thread in holder.app.state.started_threads] == [True]
            finally:
                release.set()
                for thread in holder.app.state.started_threads:
                    thread.join()
