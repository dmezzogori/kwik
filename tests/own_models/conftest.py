"""An application with classes of its own for kwik's tables, whose tests and scripts run in processes of their own."""

import os
import subprocess
import sys
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.testing.inner_run import (
    DATABASE_VARIABLE,
    HOST_VARIABLE,
    INI,
    LIMIT_SECONDS,
    PORT_VARIABLE,
    WARNINGS_ARE_ERRORS,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.settings import BaseKwikSettings


class Application:
    """An application in a directory of its own, with an empty database. Its models are in `myapp/models.py`."""

    def __init__(self, pytester: pytest.Pytester) -> None:
        """Make the package of the application in the directory."""
        self.pytester = pytester
        self.write("myapp/__init__.py", "")

    def write(self, path: str, content: str) -> None:
        """Write a file of the application."""
        file = self.pytester.path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, "utf-8")

    def test(self, passed: int, files: dict[str, str]) -> None:
        """Write the files of a test suite, run it, and expect this many tests to pass."""
        self.pytester.makeini(f"{INI}filterwarnings =\n    error\n")
        for path, content in files.items():
            self.write(path, content)
        result = self.pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)
        result.assert_outcomes(passed=passed)

    def run(self, script: str) -> None:
        """Run a script of the application, where every warning is an error."""
        done = subprocess.run(  # noqa: S603 - the scripts of the tests beside this file
            [sys.executable, *WARNINGS_ARE_ERRORS, "-c", f"import myapp.models\n{script}"],
            cwd=self.pytester.path,
            env={**os.environ, "PYTHONPATH": str(self.pytester.path)},
            capture_output=True,
            text=True,
            check=False,
            timeout=LIMIT_SECONDS,
        )
        assert done.returncode == 0, done.stderr


@pytest.fixture
async def empty_application(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    engine: AsyncEngine,
    settings: BaseKwikSettings,
) -> AsyncGenerator[Application]:
    """Return an application, still without models, whose database is an empty one on the server of this run."""
    name = f"kwik_application_{uuid4().hex}"
    autocommit = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with autocommit.connect() as connection:
        await connection.execute(text(f"CREATE DATABASE {name}"))
    environment = {
        HOST_VARIABLE: settings.POSTGRES_SERVER,
        PORT_VARIABLE: settings.POSTGRES_PORT,
        DATABASE_VARIABLE: name,
        "KWIK_SECRET_KEY": "a-secret-key-that-is-only-for-this-test",
        "KWIK_POSTGRES_SERVER": settings.POSTGRES_SERVER,
        "KWIK_POSTGRES_PORT": settings.POSTGRES_PORT,
        "KWIK_POSTGRES_USER": settings.POSTGRES_USER,
        "KWIK_POSTGRES_PASSWORD": settings.POSTGRES_PASSWORD,
        "KWIK_POSTGRES_DB": name,
    }
    for variable, value in environment.items():
        monkeypatch.setenv(variable, str(value))
    try:
        yield Application(pytester)
    finally:
        async with autocommit.connect() as connection:
            await connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
