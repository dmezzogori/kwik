"""
Tests for `kwik_shared_postgres`: one PostgreSQL server for a run with pytest-xdist, and a database for each worker.

Most of them are a run in a process of its own. Its tests write down which database they have and on which container,
and the test outside looks at that when the run has ended. The last ones call the hooks with a container that does
nothing.
"""

import json
import os
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import docker
import pytest
from docker.errors import NotFound

from kwik.testing import shared_server
from tests.testing.inner_run import INI, LIMIT_SECONDS

if TYPE_CHECKING:
    from collections.abc import Iterable

IMAGE_SETTING = "kwik_postgres_image"
SHARED = f"{INI}kwik_shared_postgres = true\n"
# The default image under another name, which costs no download.
IMAGE = "docker.io/library/postgres:15-alpine"
DEFAULT_IMAGE = "postgres:15-alpine"
# An address where no Docker answers.
NO_DOCKER = "tcp://127.0.0.1:1"
CONNECTIONS_OF_A_WORKER = 100
POLL_SECONDS = 0.05

# The fixture `record` writes down what the worker of its test has.
CONFTEST = """
import json
from pathlib import Path

import docker
import pytest
from sqlalchemy import text

from kwik.models.plain import ApiKey, Permission, Role, User

pytest_plugins = ("kwik.testing.fixtures",)


@pytest.fixture
async def record(session, settings):
    async def show(name):
        return await session.scalar(text(f"SELECT current_setting('{name}')"))

    # Docker gives a container the beginning of its id as its host name.
    container = (await session.scalar(text("SELECT pg_read_file('/etc/hostname')"))).strip()
    found = {
        "database": await session.scalar(text("SELECT CAST(current_database() AS text)")),
        "container": container,
        "image": docker.from_env().containers.get(container).attrs["Config"]["Image"],
        "fsync": await show("fsync"),
        "max_connections": int(await show("max_connections")),
    }
    assert found["database"] == settings.POSTGRES_DB
    Path(f"{found['database']}.json").write_text(json.dumps(found))
"""

# Overrides as applications have them: settings of their own on the server of the fixture, and tables made by hand.
OVERRIDES = """

@pytest.fixture(scope="session")
def settings(postgres):
    from kwik.settings import BaseKwikSettings

    return BaseKwikSettings(
        POSTGRES_SERVER=postgres.get_container_host_ip(),
        POSTGRES_PORT=str(postgres.get_exposed_port(5432)),
        POSTGRES_DB=postgres.dbname,
        POSTGRES_USER=postgres.username,
        POSTGRES_PASSWORD=postgres.password,
        PROJECT_NAME="overridden",
    )


@pytest.fixture(scope="session")
async def kwik_schema(engine):
    from kwik.models import Base

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
"""

# The commit of the second test is real, and would be in the way of the same one on the other worker.
TWO_TESTS = """
from http import HTTPStatus

from kwik.models.plain import Role
from kwik.testing import IdentityAwareTestClient


async def test_a_session(record):
    pass


async def test_a_clone(concurrent_client, admin_user):
    async with concurrent_client.app.state.SessionLocal.begin() as session:
        session.add(Role(name="reader", is_active=True, creator_user_id=admin_user.id))
    response = await IdentityAwareTestClient(concurrent_client).get_as(admin_user, "/api/v1/roles/")
    assert response.status_code == HTTPStatus.OK
"""

A_CRASH = """
import os


async def test_that_kills_its_worker(record):
    os._exit(1)


async def test_on_the_next_worker(record, settings):
    assert settings.PROJECT_NAME == "overridden"
"""

# A shell starts a job in the background with Ctrl-C switched off, and the processes of that job inherit it.
INTERRUPTIBLE_PYTEST = """
import signal
import sys

import pytest

signal.signal(signal.SIGINT, signal.default_int_handler)
sys.exit(pytest.main(sys.argv[1:]))
"""

A_LONG_TEST = """
import asyncio


async def test_that_takes_long(record):
    await asyncio.sleep(60)
"""


def _records(pytester: pytest.Pytester) -> dict[str, dict[str, object]]:
    """Return what the tests of the run have written down, by the name of the database."""
    return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in pytester.path.glob("*.json")}


def _exists(container: object) -> bool:
    """Return whether Docker still has the container."""
    try:
        docker.from_env().containers.get(container)
    except NotFound:
        return False
    return True


def _only_container(records: Iterable[dict[str, object]]) -> object:
    """Return the one container that all the databases were on."""
    (container,) = {record["container"] for record in records}
    return container


def test_each_worker_has_a_database_on_the_one_server(pytester: pytest.Pytester) -> None:
    """Both create their tables and clone their database, on one container, which is gone afterwards."""
    pytester.makeini(f"{SHARED}{IMAGE_SETTING} = {IMAGE}\n")
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(test_first=TWO_TESTS, test_second=TWO_TESTS)
    workers = 2

    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-n", str(workers), "--dist", "loadfile", timeout=LIMIT_SECONDS
    )

    result.assert_outcomes(passed=4)
    records = _records(pytester)
    assert set(records) == {"kwik_test_gw0", "kwik_test_gw1"}
    for record in records.values():
        assert record["image"] == IMAGE
        assert record["fsync"] == "off"
        assert record["max_connections"] == workers * CONNECTIONS_OF_A_WORKER
    assert not _exists(_only_container(records.values()))


def test_a_worker_that_replaces_a_crashed_one_has_a_database_too(pytester: pytest.Pytester) -> None:
    """It is on the same server, also for an application that overrides `settings` and `kwik_schema`."""
    pytester.makeini(SHARED)
    pytester.makeconftest(CONFTEST + OVERRIDES)
    pytester.makepyfile(A_CRASH)

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-n", "1", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1, failed=1)
    records = _records(pytester)
    assert set(records) == {"kwik_test_gw0", "kwik_test_gw1"}
    assert not _exists(_only_container(records.values()))


def test_an_interrupted_run_leaves_no_server(pytester: pytest.Pytester) -> None:
    """Ctrl-C reaches the run and its workers, in the middle of a test."""
    pytester.makeini(SHARED)
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(A_LONG_TEST)
    process = pytester.popen(
        [sys.executable, "-c", INTERRUPTIBLE_PYTEST, "-p", "no:cacheprovider", "-n", "1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + LIMIT_SECONDS
        while not (records := _records(pytester)):
            assert process.poll() is None
            assert time.monotonic() < deadline
            time.sleep(POLL_SECONDS)
        container = _only_container(records.values())
        assert _exists(container)

        os.killpg(process.pid, signal.SIGINT)

        assert process.wait(LIMIT_SECONDS) == pytest.ExitCode.INTERRUPTED
    finally:
        process.kill()
        process.wait()
    assert not _exists(container)


def test_a_run_without_xdist_has_a_server_of_its_own(pytester: pytest.Pytester) -> None:
    """The setting may stay on: the fixture starts the container, for the tests that need it."""
    pytester.makeini(SHARED)
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(TWO_TESTS)

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:xdist", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=2)
    ((database, record),) = _records(pytester).items()
    assert database == "kwik_test"
    assert record["image"] == DEFAULT_IMAGE
    assert record["fsync"] == "off"
    assert not _exists(record["container"])


@pytest.mark.parametrize(("ini", "workers"), [(INI, "1"), (SHARED, "0")], ids=["not asked for", "no workers"])
def test_nothing_starts_before_a_test_needs_it(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, ini: str, workers: str
) -> None:
    """Without the setting, and in a run without workers, tests that need no database need no Docker."""
    monkeypatch.setenv("DOCKER_HOST", NO_DOCKER)
    pytester.makeini(ini)
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile("def test_x(): pass")

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-n", workers, timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1)


def test_a_server_that_does_not_start_ends_the_run_with_one_error(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It names Docker and the setting, and there is no traceback of a library."""
    monkeypatch.setenv("DOCKER_HOST", NO_DOCKER)
    pytester.makeini(SHARED)
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile("def test_x(): pass")

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-n", "2", timeout=LIMIT_SECONDS)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f"ERROR: kwik_shared_postgres*{DEFAULT_IMAGE}*Docker*"])
    result.stderr.no_fnmatch_line("*Traceback*")


class Configuration:
    """What the hooks use of the configuration of a run."""

    def __init__(self, *, is_shared: bool) -> None:
        """Set what the setting says."""
        self.stash = pytest.Stash()
        self._values = {"kwik_shared_postgres": is_shared, IMAGE_SETTING: DEFAULT_IMAGE}

    def getini(self, name: str) -> object:
        """Return the value of a setting."""
        return self._values[name]


class Container:
    """A container that does not start, and notes what is asked of it."""

    def __init__(self) -> None:
        """Note nothing yet."""
        self.calls: list[str] = []

    def start(self) -> None:
        """Fail, as when PostgreSQL does not answer in time."""
        self.calls.append("start")
        msg = "no answer"
        raise TimeoutError(msg)

    def stop(self) -> None:
        """Remove the container."""
        self.calls.append("stop")


@pytest.mark.parametrize("is_shared", [True, False])
def test_a_container_whose_start_fails_is_removed(monkeypatch: pytest.MonkeyPatch, *, is_shared: bool) -> None:
    """It may be there although PostgreSQL has not answered. Without the setting there is none."""
    container, config = Container(), Configuration(is_shared=is_shared)
    monkeypatch.setattr(shared_server, "new_container", lambda _config, *, workers: container)  # noqa: ARG005

    if is_shared:
        with pytest.raises(pytest.UsageError, match=r"kwik_shared_postgres.*Docker.*TimeoutError: no answer"):
            shared_server.pytest_xdist_setupnodes(config, ["popen"])  # type: ignore[arg-type] - all that it uses
    else:
        shared_server.pytest_xdist_setupnodes(config, ["popen"])  # type: ignore[arg-type] - all that it uses
    shared_server.pytest_unconfigure(config)  # type: ignore[arg-type] - all that it uses

    assert container.calls == (["start", "stop"] if is_shared else [])


def test_a_worker_without_a_shared_server_makes_no_database() -> None:
    """The fixture starts a container then."""
    assert shared_server.worker_database(Configuration(is_shared=True)) is None  # type: ignore[arg-type] - as above
