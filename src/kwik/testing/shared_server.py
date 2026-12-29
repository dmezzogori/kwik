"""
The PostgreSQL server of the tests, and the one that all workers of a run with pytest-xdist share.

With `kwik_shared_postgres = true` in the pytest configuration the process that starts the workers starts one container
before them, and removes it when they have ended. Each worker finds its address in what pytest-xdist hands on to it, and
makes a database of its own there. The hooks do nothing in a run without the setting or without workers, where the
fixture `postgres` starts a container when the first test needs it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import psycopg
import pytest
from psycopg import sql
from testcontainers.community.postgres import PostgresContainer

if TYPE_CHECKING:
    from collections.abc import Sized

    from xdist.workermanage import WorkerController

POSTGRES_PORT = 5432
DATABASE = "kwik_test"
USER = "postgres"
PASSWORD = "root"  # noqa: S105 - the throwaway test container's password

_SHARED_SETTING = "kwik_shared_postgres"
_IMAGE_SETTING = "kwik_postgres_image"
_DEFAULT_IMAGE = "postgres:15-alpine"
# The database to connect to for a statement about another one; every PostgreSQL server has it.
_MAINTENANCE_DATABASE = "postgres"
# Nothing in the server outlives the run, so it need not wait for the disk.
_WITHOUT_THE_DISK = {"fsync": "off", "synchronous_commit": "off", "full_page_writes": "off"}
# As many as a server of its own allows a worker by default.
_CONNECTIONS_OF_A_WORKER = 100
# The key of the server's address in the `workerinput` of pytest-xdist.
_ADDRESS = "kwik_postgres_address"
_CONTAINER = pytest.StashKey[PostgresContainer]()


@dataclass(frozen=True)
class SharedPostgres:
    """
    The database of a worker on the server that all workers share, which the fixture `postgres` yields there.

    It has what `settings` needs of a `PostgresContainer`, under the same names, and is no container.
    """

    host: str
    exposed_port: int
    dbname: str
    username: str = USER
    password: str = PASSWORD

    def get_container_host_ip(self) -> str:
        """Return the host of the server."""
        return self.host

    def get_exposed_port(self, port: int) -> int:  # noqa: ARG002 - the port in the container, of which there is one
        """Return the port of the server on that host."""
        return self.exposed_port


def new_container(config: pytest.Config, *, workers: int | None = None) -> PostgresContainer:
    """Return the container of the test server, not started, for a number of workers that share it."""
    options = dict(_WITHOUT_THE_DISK)
    if workers is not None:
        options["max_connections"] = str(workers * _CONNECTIONS_OF_A_WORKER)
    container = PostgresContainer(
        config.getini(_IMAGE_SETTING), driver="psycopg", dbname=DATABASE, username=USER, password=PASSWORD
    )
    return container.with_command(["postgres", *(f"--{name}={value}" for name, value in options.items())])


def worker_database(config: pytest.Config) -> SharedPostgres | None:
    """Make the database of this worker on the server that the workers share, or return None when there is none."""
    workerinput = getattr(config, "workerinput", {})
    if _ADDRESS not in workerinput:
        return None
    host, port = workerinput[_ADDRESS]
    database = f"{DATABASE}_{workerinput['workerid']}"
    with psycopg.connect(
        host=host, port=port, user=USER, password=PASSWORD, dbname=_MAINTENANCE_DATABASE, autocommit=True
    ) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    return SharedPostgres(host=host, exposed_port=port, dbname=database)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the settings of the test server."""
    parser.addini(
        _SHARED_SETTING,
        "Start one PostgreSQL server for all workers of pytest-xdist, with a database for each",
        type="bool",
        default=False,
    )
    parser.addini(_IMAGE_SETTING, "The image of the PostgreSQL server of the tests", default=_DEFAULT_IMAGE)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_setupnodes(config: pytest.Config, specs: Sized) -> None:
    """Start the server before the workers, if the run asks for it."""
    if not config.getini(_SHARED_SETTING):
        return
    try:
        # `pytest_unconfigure` stops it also when the start fails or is interrupted.
        container = config.stash[_CONTAINER] = new_container(config, workers=len(specs))
        container.start()
    except Exception as error:
        msg = (
            f"{_SHARED_SETTING} starts a PostgreSQL server ({config.getini(_IMAGE_SETTING)}) for the workers of "
            f"pytest-xdist, which has failed. Is Docker running? {type(error).__name__}: {error}"
        )
        raise pytest.UsageError(msg) from error


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: WorkerController) -> None:
    """Tell a worker, also one that replaces another, where the server is."""
    container = node.config.stash.get(_CONTAINER, None)
    if container is not None:
        address = [container.get_container_host_ip(), int(container.get_exposed_port(POSTGRES_PORT))]
        node.workerinput[_ADDRESS] = address


def pytest_unconfigure(config: pytest.Config) -> None:
    """Remove the server that the workers shared."""
    container = config.stash.get(_CONTAINER, None)
    if container is not None:
        container.stop()
