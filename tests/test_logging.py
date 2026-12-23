"""kwik takes away its own log handler and the default one of loguru, and leaves those of the application."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

HANDLERS_BEFORE_THE_IMPORT = """
import sys
from loguru import logger

{before}
logger.add(sys.argv[1], format="{{message}}")
from kwik.logging import configure_logging
logger.info("after the import")
configure_logging(level="WARNING", colorize=False)
configure_logging(level="WARNING", colorize=False)
logger.info("only in the file")
logger.warning("once")
"""


def run(script: str, log: Path, **environment: str) -> str:
    """Run a script in an interpreter that has not imported kwik, and return what it writes to stderr."""
    # The path of this interpreter and a script of this module.
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(log)],
        capture_output=True,
        text=True,
        check=True,
        env=os.environ | environment,
    )
    return result.stderr


def test_the_handlers_of_the_application_stay(tmp_path: Path) -> None:
    """Whether they were added before the import or before `configure_logging`, which replaces the one of kwik."""
    log = tmp_path / "application.log"

    printed = run(HANDLERS_BEFORE_THE_IMPORT.format(before=""), log)

    assert log.read_text().splitlines() == ["after the import", "only in the file", "once"]
    assert printed.count("after the import") == 1
    assert printed.count("only in the file") == 0
    assert printed.count("once") == 1


@pytest.mark.parametrize("word", ["False", "0", "off"])
def test_loguru_without_a_handler_of_its_own(tmp_path: Path, word: str) -> None:
    """The first handler that the application adds has then the number of the default one, and stays too."""
    log = tmp_path / "application.log"

    printed = run(HANDLERS_BEFORE_THE_IMPORT.format(before=""), log, LOGURU_AUTOINIT=word)

    assert log.read_text().splitlines() == ["after the import", "only in the file", "once"]
    assert printed.count("after the import") == 1


def test_handlers_that_are_gone_already(tmp_path: Path) -> None:
    """An application may have removed the default one, and all of them later."""
    log = tmp_path / "application.log"
    script = HANDLERS_BEFORE_THE_IMPORT.format(before="logger.remove()")

    printed = run(script + "\nlogger.remove()\nconfigure_logging(colorize=False)\nlogger.info('again')", log)

    assert log.read_text().splitlines() == ["after the import", "only in the file", "once"]
    assert printed.count("again") == 1
