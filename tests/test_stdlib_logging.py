"""One log for kwik and the standard library: `capture_stdlib` takes what the others log, `forward_to_stdlib` gives."""

import io
import logging
import logging.config
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest

import kwik.logging
from kwik.logging import (
    LOG_LEVELS,
    RequestIdFilter,
    bind_request_id,
    capture_stdlib,
    configure_logging,
    forward_to_stdlib,
    logger,
)
from tests.support import environment_without_colours

if TYPE_CHECKING:
    from collections.abc import Generator

    from loguru import Record

SERVERS = ("uvicorn", "uvicorn.access", "uvicorn.error", "gunicorn.access", "gunicorn.error")
LIBRARY = "kwik_test_library.part"
NO_HANDLER = -1
OWN = "from-the-client"
NO_LEVEL_OF_LOGURU = 23
NO_LEVEL_OF_STDLIB = 22


@pytest.fixture(autouse=True)
def both_logs(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Put the loggers of the standard library and the state of kwik's log back after the test."""
    loggers = [logging.getLogger(name) for name in ("", LIBRARY, *SERVERS)]
    before = [(each, each.handlers[:], each.level, each.propagate) for each in loggers]
    for name, value in (("_handler_id", NO_HANDLER), ("_capture", None), ("_forwards", False), ("_level", "INFO")):
        monkeypatch.setattr(kwik.logging, name, value)
    yield
    if kwik.logging._handler_id != NO_HANDLER:
        logger.remove(kwik.logging._handler_id)
    for each, handlers, level, propagate in before:
        each.handlers, each.propagate = handlers, propagate
        each.setLevel(level)


@pytest.fixture
def records() -> Generator[list[Record]]:
    """Collect the records of loguru, whatever their level."""
    collected: list[Record] = []
    handler = logger.add(lambda message: collected.append(message.record), level=0)
    yield collected
    logger.remove(handler)


@pytest.fixture
def library() -> logging.Logger:
    """Return the logger of a library that has configured nothing."""
    return logging.getLogger(LIBRARY)


# --- capture_stdlib ---------------------------------------------------------------------------------------------------


def test_a_line_of_a_library_says_where_it_comes_from(library: logging.Logger, records: list[Record]) -> None:
    """The name of its logger, the file, the line and the function, and not those of the handler."""
    capture_stdlib()

    library.warning("%d of %s", 2, "<red>{things}</red>")
    line = sys._getframe().f_lineno - 1

    (record,) = records
    assert record["message"] == "2 of <red>{things}</red>"
    assert record["level"].name == "WARNING"
    assert (record["name"], record["function"]) == (LIBRARY, "test_a_line_of_a_library_says_where_it_comes_from")
    assert (record["file"].name, record["file"].path, record["line"]) == (Path(__file__).name, __file__, line)
    assert record["module"] == Path(__file__).stem


def test_a_line_of_a_library_has_the_id(library: logging.Logger, records: list[Record]) -> None:
    """As every other line of the request."""
    capture_stdlib()
    with bind_request_id(OWN):
        library.info("inside")
    library.info("outside")
    assert [record["extra"] for record in records] == [{"request_id": OWN}, {}]


@pytest.mark.parametrize(("level", "name"), [(logging.CRITICAL, "CRITICAL"), (NO_LEVEL_OF_LOGURU, "Level 23")])
def test_each_level_has_its_number(library: logging.Logger, records: list[Record], level: int, name: str) -> None:
    """Also one that loguru does not know."""
    capture_stdlib()
    library.log(level, "a line")
    assert [(record["level"].no, record["level"].name) for record in records] == [(level, name)]


def test_an_error_has_its_traceback(library: logging.Logger, records: list[Record]) -> None:
    """And a line that asks for the stack has it in the text."""
    capture_stdlib()
    error = LookupError("the reason")
    library.error("failed", exc_info=error)
    library.info("where am I", stack_info=True)

    assert records[0]["exception"] is not None
    assert records[0]["exception"].value is error
    text = records[1]["message"].splitlines()
    assert text[:2] == ["where am I", "Stack (most recent call last):"]


def test_a_wrong_argument_does_not_reach_the_caller(
    library: logging.Logger, records: list[Record], capsys: pytest.CaptureFixture[str]
) -> None:
    """The standard library says so on stderr, and the caller goes on."""
    # The one of pytest raises the error.
    logging.getLogger().handlers = []
    capture_stdlib()
    library.warning("%d things", "three")
    assert records == []
    assert "--- Logging error ---" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("kwiks", "own", "expected"),
    [
        ("INFO", None, ["info", "error"]),
        ("DEBUG", None, ["debug", "info", "error"]),
        ("ERROR", None, ["error"]),
        ("ERROR", "INFO", ["info", "error"]),
        ("DEBUG", "ERROR", ["error"]),
    ],
)
def test_the_level(
    library: logging.Logger, records: list[Record], kwiks: LOG_LEVELS, own: LOG_LEVELS | None, expected: list[str]
) -> None:
    """That of kwik's handler, whichever comes first, or one of its own."""
    configure_logging(level=kwiks)
    capture_stdlib(level=own)
    log_at_each_level(library)
    assert [record["message"] for record in records] == expected

    records.clear()
    configure_logging(level="CRITICAL")
    capture_stdlib(level=own)
    configure_logging(level=kwiks)
    log_at_each_level(library)
    assert [record["message"] for record in records] == expected


def log_at_each_level(library: logging.Logger) -> None:
    """Log a line at three levels."""
    for level in ("debug", "info", "error"):
        getattr(library, level)(level)


def test_a_logger_with_a_level_of_its_own_keeps_it(library: logging.Logger, records: list[Record]) -> None:
    """A library that is too talkative is made quiet as always."""
    capture_stdlib()
    library.setLevel(logging.ERROR)
    library.warning("too much")
    assert records == []


def test_the_handlers_of_the_application_stay(
    library: logging.Logger, records: list[Record], caplog: pytest.LogCaptureFixture
) -> None:
    """Those on the root logger, among them the one of pytest, and it lets through at least what it did."""
    written = io.StringIO()
    root = logging.getLogger()
    root.addHandler(logging.StreamHandler(written))
    root.setLevel(logging.DEBUG)

    capture_stdlib()
    library.debug("a detail")
    library.info("a fact")

    assert written.getvalue().splitlines() == ["a detail", "a fact"] == caplog.messages
    assert [record["message"] for record in records] == ["a fact"]


def test_a_second_call_changes_the_level_and_repeats_no_line(library: logging.Logger, records: list[Record]) -> None:
    """A script and the application that it imports may both ask for it."""
    capture_stdlib()
    capture_stdlib(level="WARNING")
    library.info("a fact")
    library.warning("a warning")
    assert [record["message"] for record in records] == ["a warning"]


@pytest.mark.parametrize("name", SERVERS)
def test_the_servers_write_nothing_themselves(name: str, records: list[Record]) -> None:
    """They have handlers of their own, and give nothing to the root logger."""
    written = io.StringIO()
    server = logging.getLogger(name)
    server.handlers = [logging.StreamHandler(written)]
    server.propagate = False
    server.setLevel(logging.INFO)

    capture_stdlib()
    server.info("a line")

    assert written.getvalue() == ""
    assert [record["name"] for record in records] == [name]


def test_lines_are_there_when_the_application_silences_kwik(library: logging.Logger, records: list[Record]) -> None:
    """`logger.disable` goes by the module that logs, which is the library, and not kwik with its handler."""
    capture_stdlib()
    logger.disable("kwik")
    try:
        library.info("a fact")
    finally:
        logger.enable("kwik")
    assert [record["message"] for record in records] == ["a fact"]


SINK_THAT_LOGS = """
import logging
import os
import sys
import threading

from kwik.logging import capture_stdlib, logger

capture_stdlib()
sending, over = threading.Event(), threading.Event()


def send_away(message):
    if threading.current_thread() is first:
        sending.set()
        # The other thread has the time to come as far as this sink.
        over.wait(0.3)
        logging.getLogger("a_client").info("sent")


logger.add(send_away, level="ERROR")
first = threading.Thread(target=lambda: logger.error("by loguru"), daemon=True)
second = threading.Thread(target=lambda: (sending.wait(), logging.error("by logging")), daemon=True)
for thread in (first, second):
    thread.start()
for thread in (first, second):
    thread.join(10)
sys.stdout.flush()
os._exit(first.is_alive() or second.is_alive())
"""


def test_two_threads_do_not_wait_for_each_other(tmp_path: Path) -> None:
    """One is in a sink that logs with the standard library, as httpx does, and the other in the standard library."""
    result = subprocess.run(  # noqa: S603 - this interpreter, and a script of this module
        [sys.executable, "-c", SINK_THAT_LOGS], capture_output=True, text=True, check=False, cwd=tmp_path
    )
    assert result.returncode == 0, result.stderr
    assert "| by loguru" in result.stderr
    assert "| by logging" in result.stderr


def test_the_filters_of_the_handler_count(library: logging.Logger, records: list[Record]) -> None:
    """An application may add one, which may also replace the record."""
    capture_stdlib()
    (handler,) = [each for each in logging.getLogger().handlers if type(each).__module__ == "kwik.logging"]
    handler.addFilter(lambda record: record.msg != "secret")
    handler.addFilter(lambda _: logging.makeLogRecord({"msg": "another", "levelname": "INFO"}))
    library.info("secret")
    library.info("a fact")
    assert [record["message"] for record in records] == ["another"]


# --- forward_to_stdlib ------------------------------------------------------------------------------------------------


@pytest.fixture
def forwarded() -> Generator[list[logging.LogRecord]]:
    """Collect what arrives at the root logger of the standard library."""
    collected: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = collected.append
    handler.addFilter(RequestIdFilter())
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    yield collected
    root.removeHandler(handler)


def test_a_line_of_kwik_goes_to_the_logger_of_its_module(forwarded: list[logging.LogRecord]) -> None:
    """With the place in the code, and with the id for a format that has it."""
    forward_to_stdlib()

    with bind_request_id(OWN):
        logger.warning("100% of {}", "{braces}")
        line = sys._getframe().f_lineno - 1

    (record,) = forwarded
    assert record.getMessage() == "100% of {braces}"
    assert (record.name, record.levelname, record.levelno) == (__name__, "WARNING", logging.WARNING)
    assert (record.pathname, record.lineno) == (__file__, line)
    assert record.funcName == "test_a_line_of_kwik_goes_to_the_logger_of_its_module"
    assert vars(record)["request_id"] == OWN


def test_a_forwarded_error_has_its_traceback(forwarded: list[logging.LogRecord]) -> None:
    """For the handlers that look at it, as those of error trackers do, and for a format."""
    error = LookupError("the reason")
    forward_to_stdlib()
    logger.opt(exception=error).error("failed")
    (record,) = forwarded
    assert record.exc_info == (LookupError, error, None)
    assert logging.Formatter("%(message)s").format(record) == "failed\nLookupError: the reason"


def test_the_levels_that_only_loguru_has(forwarded: list[logging.LogRecord]) -> None:
    """They have a name there, for a format and for a configuration. One of the application has its name too."""
    logger.level("AUDIT", no=NO_LEVEL_OF_STDLIB)
    forward_to_stdlib()
    logging.getLogger().setLevel("TRACE")
    logger.trace("a trace")
    logger.success("a success")
    logger.log("AUDIT", "a line")
    assert [record.levelname for record in forwarded] == ["TRACE", "SUCCESS", "AUDIT"]


def test_the_level_of_the_standard_library_decides(forwarded: list[logging.LogRecord]) -> None:
    """Also that of a single module."""
    forward_to_stdlib()
    logger.debug("a detail")
    logging.getLogger(__name__).setLevel(logging.ERROR)
    try:
        logger.warning("a warning")
    finally:
        logging.getLogger(__name__).setLevel(logging.NOTSET)
    assert forwarded == []


@pytest.mark.usefixtures("forwarded")
def test_kwik_itself_writes_nothing_then(monkeypatch: pytest.MonkeyPatch) -> None:
    """Until `configure_logging` makes a handler of kwik again, which takes the place of the forwarding."""
    written = io.StringIO()
    monkeypatch.setattr(sys, "stderr", written)
    configure_logging(format_string="{message}", colorize=False)

    forward_to_stdlib()
    logger.info("forwarded")
    assert written.getvalue() == ""

    configure_logging(format_string="{message}", colorize=False)
    logger.info("written")
    assert written.getvalue() == "written\n"


def test_a_second_call_repeats_no_line(forwarded: list[logging.LogRecord]) -> None:
    """There is one handler of kwik, whatever it does."""
    forward_to_stdlib()
    forward_to_stdlib()
    logger.info("once")
    assert len(forwarded) == 1


# --- both -------------------------------------------------------------------------------------------------------------


def test_one_direction_at_a_time() -> None:
    """Each line would go round for ever."""
    capture_stdlib()
    with pytest.raises(RuntimeError, match="capture_stdlib"):
        forward_to_stdlib()


def test_one_direction_at_a_time_the_other_way_round() -> None:
    """And nothing has changed when it raises."""
    before = logging.getLogger().handlers[:]
    forward_to_stdlib()
    with pytest.raises(RuntimeError, match="forward_to_stdlib"):
        capture_stdlib()
    assert logging.getLogger().handlers == before


def test_a_direction_that_is_over_is_no_obstacle(library: logging.Logger, records: list[Record]) -> None:
    """A configuration of the application ends either."""
    forward_to_stdlib()
    configure_logging()
    capture_stdlib()
    library.info("captured")
    assert [record["message"] for record in records] == ["captured"]

    logging.config.dictConfig({"version": 1, "disable_existing_loggers": False, "root": {"level": "INFO"}})
    forward_to_stdlib()


# --- with servers -----------------------------------------------------------------------------------------------------

HOST = "127.0.0.1"
APPLICATION = """
import logging

from fastapi import APIRouter

from kwik import Kwik
from kwik.logging import capture_stdlib
from kwik.settings import BaseKwikSettings

capture_stdlib()
router = APIRouter()


@router.get("/ok")
async def ok() -> None:
    logging.getLogger("library").info("a line of a library")


@router.get("/boom")
async def boom() -> None:
    raise RuntimeError("the reason")


kwik_app = Kwik(settings=BaseKwikSettings(), api_router=router)
app = kwik_app.app
"""
WITH_AN_OBJECT = """
import kwik
from main import kwik_app

kwik.run(kwik_app)
"""
GUNICORN = ("gunicorn", "-k", "kwik.applications.uvicorn.KwikUvicornWorker", "-b", f"{HOST}:0")
COMMANDS = {
    "uvicorn": ("uvicorn", "--port", "0", "main:app"),
    "kwik with a string": ("kwik", "main:kwik_app"),
    "kwik with an object": ("python", "serve.py"),
    "gunicorn": (*GUNICORN, "main:app"),
    "gunicorn with preload": (*GUNICORN, "--preload", "main:app"),
}
# The time, the level, the logger with its place, the id and the message.
LINE = re.compile(r"[\d-]{10} [\d:.]{12} \| (\w+) +\| ([\w.]+) \[[\w.]+:\d+\] \| (?:([\w.-]+) \| )?(.*)")
# Only ends a test that would otherwise hang.
SERVER_TIMEOUT = 60
POLL_SECONDS = 0.05


@contextmanager
def served(directory: Path, command: tuple[str, ...], **variables: str) -> Generator[tuple[str, Path]]:
    """Serve the application around the block; give its address and the file with everything that is written."""
    (directory / "main.py").write_text(APPLICATION)
    (directory / "serve.py").write_text(WITH_AN_OBJECT)
    log = directory / "output"
    program, *arguments = command
    environment = environment_without_colours() | {
        "KWIK_SECRET_KEY": "a-secret-key-of-at-least-thirty-two-bytes",
        "KWIK_REQUEST_ID_HEADER": "X-Request-ID",
        "KWIK_HOTRELOAD": "false",
        "KWIK_BACKEND_HOST": HOST,
        "KWIK_BACKEND_PORT": "0",
        "KWIK_POSTGRES_SERVER": HOST,
        "KWIK_POSTGRES_PORT": "1",
        **variables,
    }
    with log.open("wb") as output:
        process = subprocess.Popen(  # noqa: S603 - a program of this environment
            [Path(sys.executable).with_name(program), *arguments],
            cwd=directory,
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        found = wait_for(process, log, rf"http://{HOST}:([1-9]\d*)")
        wait_for(process, log, r"Application startup complete|Kwik App running")
        yield f"http://{HOST}:{found[1]}/api/v1", log
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(SERVER_TIMEOUT)


def wait_for(process: subprocess.Popen[bytes], log: Path, pattern: str) -> re.Match[str]:
    """Return the first match in what is written, when it is there."""
    deadline = time.monotonic() + SERVER_TIMEOUT
    while (found := re.search(pattern, log.read_text())) is None:
        assert process.poll() is None, log.read_text()
        assert time.monotonic() < deadline, log.read_text()
        time.sleep(POLL_SECONDS)
    return found


def parse(log: Path) -> list[tuple[Any, ...]]:
    """Return the level, the logger, the id and the message of each line that has kwik's format."""
    return [found.groups() for line in log.read_text().splitlines() if (found := LINE.fullmatch(line))]


def accesses(lines: list[tuple[Any, ...]]) -> list[tuple[str, str]]:
    """
    Return the id and the request of each access line for the API, which only the test asks for.

    Another program on the computer may send `GET /` to each port that is opened.
    """
    requests = ((line[2], line[3].partition(" - ")[2]) for line in lines if line[1] == "uvicorn.access")
    return [(request_id, request) for request_id, request in requests if " /api/v1/" in request]


@pytest.mark.parametrize("command", COMMANDS.values(), ids=COMMANDS)
def test_the_servers_write_into_the_log_of_kwik(tmp_path: Path, command: tuple[str, ...]) -> None:
    """A server may set its handlers after it has imported the application, and has them taken all the same."""
    production = {"KWIK_APP_ENV": "production"} if command[0] == "gunicorn" else {}
    with served(tmp_path, command, **production) as (address, log), httpx2.Client() as client:
        client.get(f"{address}/ok", headers={"X-Request-ID": "one"})
        client.get(f"{address}/boom", headers={"X-Request-ID": "two"})
        deadline = time.monotonic() + SERVER_TIMEOUT
        while "request id: two" not in log.read_text() and time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)

    lines = parse(log)
    text = log.read_text()
    assert ("INFO", "library", "one", "a line of a library") in lines, text
    assert accesses(lines) == [
        ("one", '"GET /api/v1/ok HTTP/1.1" 200'),
        ("two", '"GET /api/v1/boom HTTP/1.1" 500'),
    ], text
    assert text.count("RuntimeError: the reason") == text.count("Exception in ASGI application") == 1, text
    assert text.count("request id: two") == 1, text


def test_the_access_log_can_be_switched_off(tmp_path: Path) -> None:
    """With a filter, which the configuration of a server leaves alone, whenever it comes."""
    (tmp_path / "quiet.py").write_text(
        "import logging\nfrom main import app\n"
        'logging.getLogger("uvicorn.access").addFilter(lambda record: "/ok" not in record.getMessage())\n'
    )
    with served(tmp_path, ("uvicorn", "--port", "0", "quiet:app")) as (address, log), httpx2.Client() as client:
        client.get(f"{address}/ok")
        client.get(f"{address}/nowhere")
        lines = parse(log)
    assert [request for _, request in accesses(lines)] == ['"GET /api/v1/nowhere HTTP/1.1" 404']
