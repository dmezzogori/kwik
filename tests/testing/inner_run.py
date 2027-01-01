"""The configuration of the pytest runs that tests start in a process of their own."""

# The environment variables that tell an inner run where the outer run's PostgreSQL is.
HOST_VARIABLE = "KWIK_TEST_OUTER_POSTGRES_HOST"
PORT_VARIABLE = "KWIK_TEST_OUTER_POSTGRES_PORT"
DATABASE_VARIABLE = "KWIK_TEST_OUTER_POSTGRES_DATABASE"
# An inner run takes a few seconds; past this many it is a hang.
LIMIT_SECONDS = 120
# For a Python in which each warning is an error, but for the one of pytest-asyncio before 1.4, which `kwik.testing`
# imports: Python 3.14 warns of a class that it uses. Pytest itself lets that one pass.
WARNINGS_ARE_ERRORS = (
    *("-W", "error"),
    *("-W", "ignore:'asyncio.AbstractEventLoopPolicy' is deprecated:DeprecationWarning"),
)

INI = """
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = session
asyncio_default_test_loop_scope = session
"""

# The fixture `postgres` of an inner run, which has the database of the outer one or another one on its server.
OUTER_POSTGRES = f'''
class OuterContainer:
    """The outer run's PostgreSQL."""

    def get_container_host_ip(self) -> str:
        return os.environ["{HOST_VARIABLE}"]

    def get_exposed_port(self, port: int) -> int:
        assert port == 5432
        return int(os.environ["{PORT_VARIABLE}"])

    @property
    def dbname(self) -> str:
        return os.environ["{DATABASE_VARIABLE}"]


@pytest.fixture(scope="session")
def postgres() -> OuterContainer:
    return OuterContainer()
'''

# Puts an inner run on the database of the outer one, whose tables it neither creates nor drops.
CONFTEST = f'''
import os

import pytest

from kwik.models.plain import ApiKey, Permission, Role, User

pytest_plugins = ("kwik.testing.fixtures",)

{OUTER_POSTGRES}

@pytest.fixture(scope="session")
def kwik_schema() -> None:
    """The tables exist already."""
'''
