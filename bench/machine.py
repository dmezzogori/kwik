"""Processes, processors and PostgreSQL: what `run.py` needs of the machine, and gives back at its end."""

from __future__ import annotations

import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, Self

import psycopg

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

POSTGRES_IMAGE = "postgres:18.7"
POSTGRES_PORT = 5432

# Whole cores for each part, when the script chooses them.
SERVER_CORES, POSTGRES_CORES, LOCUST_CORES = 3, 2, 3
CPU_TOPOLOGY = "cpu[0-9]*/topology/thread_siblings_list"

START_SECONDS = 60
POLL_SECONDS = 0.2
SHOWN_LINES = 15
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

# Variables that would change a server, PostgreSQL's client or Locust.
DROPPED_VARIABLES = ("KWIK_", "BENCH_", "LOCUST_", "OTEL_", "PG", "PYTHONPATH", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")


class BenchError(Exception):
    """A configuration, or the whole call, cannot go on. The first line says why, the others are for the terminal."""


# --- Processes -------------------------------------------------------------------------------------------------------


def exit_on_signals() -> None:
    """Turn the first Ctrl-C, SIGTERM or SIGHUP into an exit, which cleans up, and ignore those that follow."""

    def stop(signum: int, _frame: object) -> NoReturn:
        ignore_signals()
        # Not `print`, which fails when the signal comes during another `print`. A closed terminal takes no text at all.
        with suppress(OSError):
            os.write(sys.stdout.fileno(), b"\nstopping\n")
        raise SystemExit(128 + signum)

    for each in STOP_SIGNALS:
        signal.signal(each, stop)


def ignore_signals() -> None:
    """Ignore Ctrl-C, SIGTERM and SIGHUP from now on: only the cleaning up is left."""
    for each in STOP_SIGNALS:
        signal.signal(each, signal.SIG_IGN)


@contextmanager
def signals_held() -> Iterator[None]:
    """
    Let a signal take effect only at the end of the block.

    A process is started and its handle kept in such a block: a signal in between would leave a process that nothing
    ends. The caller has the block inside of the `try` whose end uses the handle.
    """
    came: list[int] = []
    handlers = {each: signal.signal(each, lambda signum, _frame: came.append(signum)) for each in STOP_SIGNALS}
    try:
        yield
    finally:
        for each, handler in handlers.items():
            signal.signal(each, handler)
        if came:
            signal.raise_signal(came[0])


def environment(**variables: str) -> dict[str, str]:
    """Return this process's environment without the variables that would change the measurement, plus `variables`."""
    kept = {name: value for name, value in os.environ.items() if not name.startswith(DROPPED_VARIABLES)}
    return kept | variables


def signal_group(process: subprocess.Popen, signum: signal.Signals) -> None:
    """Send a signal to the process group that `process` leads, if any of it is left."""
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signum)


def call(*command: str, cwd: Path | None = None, env: dict[str, str] | None = None, to_the_end: bool = False) -> str:
    """
    Run a command and return what it printed.

    It has a process group of its own, so Ctrl-C reaches only this script, which then ends the command, or lets it come
    `to_the_end` first: a `docker run` that is cut short does not tell whether there is a container.
    """
    process = None
    try:
        with signals_held():
            process = subprocess.Popen(  # noqa: S603
                command,
                cwd=cwd,
                env=env or environment(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        output, errors = process.communicate()
    except BaseException:
        if process is not None:
            if not to_the_end:
                signal_group(process, signal.SIGTERM)
            process.communicate()
        raise
    if process.returncode != 0:
        name = " ".join(Path(part).name for part in command[:2])
        msg = f"{name} failed with status {process.returncode}\n{errors.strip() or output.strip()}"
        raise BenchError(msg)
    return output


@contextmanager
def running(
    command: Sequence[str], *, log: Path, env: dict[str, str], cwd: Path, patience: int
) -> Iterator[subprocess.Popen]:
    """
    Run a command in the background and end it with the block.

    It has a process group of its own. At the end the group gets SIGTERM and, after `patience` seconds, SIGKILL.
    """
    process = None
    try:
        with log.open("wb") as output, signals_held():
            process = subprocess.Popen(  # noqa: S603
                command,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        yield process
    finally:
        if process is not None:
            _end(process, patience)


def _end(process: subprocess.Popen, patience: int) -> None:
    """End the process group that `process` leads."""
    try:
        signal_group(process, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=patience)
    finally:
        # Also after a clean end, for children that outlived their parent.
        signal_group(process, signal.SIGKILL)
        process.wait()


def free_port() -> int:
    """Return a port of the loopback interface that nothing uses now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def last_lines(log: Path) -> str:
    """Return the end of a log and its path."""
    return "\n".join([*log.read_text(errors="replace").splitlines()[-SHOWN_LINES:], f"(from {log})"])


# --- Processors ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pinning:
    """The CPUs of the server, of PostgreSQL and of Locust, or the reason why they have none of their own."""

    server: tuple[int, ...] = ()
    postgres: tuple[int, ...] = ()
    locust: tuple[int, ...] = ()
    reason: str = ""

    def parts(self) -> dict[str, tuple[int, ...]]:
        """Return the CPUs by the name of the part."""
        return {"server": self.server, "PostgreSQL": self.postgres, "Locust": self.locust}

    def __str__(self) -> str:
        """Say which part has which CPUs."""
        if self.reason:
            return f"not pinned ({self.reason})"
        return ", ".join(f"{part} on CPUs {cpu_list(cpus)}" for part, cpus in self.parts().items())


def cpu_list(cpus: Iterable[int]) -> str:
    """Return CPUs in the form that `taskset` and Docker take."""
    return ",".join(str(cpu) for cpu in cpus)


def parse_cpus(text: str) -> tuple[int, ...]:
    """Read a list of CPUs such as `0-2,8-10`."""
    cpus: set[int] = set()
    for part in text.strip().split(","):
        first, _, last = part.partition("-")
        numbers = range(int(first), int(last or first) + 1)
        if not numbers:
            raise ValueError(text)
        cpus.update(numbers)
    return tuple(sorted(cpus))


def physical_cores() -> list[tuple[int, ...]]:
    """
    Return the cores that this process may use, each as its CPUs, which are the threads of the core.

    The list is empty without Linux's description of the processor, as on macOS.
    """
    if not hasattr(os, "sched_getaffinity"):
        return []
    allowed = os.sched_getaffinity(0)
    cores = {parse_cpus(path.read_text()) for path in Path("/sys/devices/system/cpu").glob(CPU_TOPOLOGY)}
    return sorted(core for core in cores if allowed.issuperset(core))


def choose_pinning(by_hand: tuple[tuple[int, ...], ...], *, wanted: bool) -> Pinning:
    """Return the CPUs of the three parts that were given by hand, else whole cores, else the reason for having none."""
    cores = physical_cores()
    needed = SERVER_CORES + POSTGRES_CORES + LOCUST_CORES
    if not wanted:
        return Pinning(reason="--no-pinning")
    if shutil.which("taskset") is None:
        return Pinning(reason="this system has no taskset")
    if any(by_hand):
        pinning = Pinning(*by_hand)
        _check_pinning(pinning, cores)
        return pinning
    if len(cores) < needed:
        return Pinning(reason=f"{len(cores)} cores are not enough, it takes {needed}")
    free = iter(cores)
    sizes = (SERVER_CORES, POSTGRES_CORES, LOCUST_CORES)
    return Pinning(*(tuple(sorted(cpu for _ in range(size) for cpu in next(free))) for size in sizes))


def _check_pinning(pinning: Pinning, cores: list[tuple[int, ...]]) -> None:
    """Refuse CPUs that this process cannot use or that two parts have, and tell when two parts share a core."""
    owners: dict[int, str] = {}
    for part, cpus in pinning.parts().items():
        if not cpus:
            msg = "give --server-cpus, --postgres-cpus and --locust-cpus together, or none of them"
            raise BenchError(msg)
        if unusable := set(cpus) - os.sched_getaffinity(0):
            msg = f"{part} cannot run on CPUs {cpu_list(sorted(unusable))}"
            raise BenchError(msg)
        if common := owners.keys() & cpus:
            msg = f"CPUs {cpu_list(sorted(common))} are given to {part} and to another part"
            raise BenchError(msg)
        owners |= dict.fromkeys(cpus, part)
    for core in cores:
        parts = sorted({owners[cpu] for cpu in core if cpu in owners})
        if len(parts) > 1:
            print(f"Note: CPUs {cpu_list(core)} are one core, and {' and '.join(parts)} share it.")


def pinned(cpus: tuple[int, ...]) -> list[str]:
    """Return the start of a command that runs on `cpus` only."""
    return ["taskset", "--cpu-list", cpu_list(cpus)] if cpus else []


# --- PostgreSQL ------------------------------------------------------------------------------------------------------


class Postgres:
    """A PostgreSQL server in a container of its own, removed with its data at the end of the block."""

    def __init__(self, cpus: tuple[int, ...], max_connections: int) -> None:
        """Choose a name and a password; the container starts with the block."""
        self.name = f"kwik-bench-{secrets.token_hex(4)}"
        self.password = secrets.token_urlsafe(24)
        self.cpus = cpus
        self.max_connections = max_connections
        self.host, self.port = "127.0.0.1", 0
        self.version = ""

    def __enter__(self) -> Self:
        """Start the container and wait for the server."""
        if shutil.which("docker") is None:
            msg = "Docker is needed: PostgreSQL runs in a container"
            raise BenchError(msg)
        try:
            self._start()
        except BaseException:
            self._remove()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        """Remove the container."""
        self._remove()

    def _start(self) -> None:
        try:
            call("docker", "image", "inspect", POSTGRES_IMAGE)
        except BenchError:
            print(f"pulling {POSTGRES_IMAGE}", flush=True)
            call("docker", "pull", POSTGRES_IMAGE)
        run = ["docker", "run", "--detach", "--name", self.name, "--label", "kwik-bench", "--env", "POSTGRES_PASSWORD"]
        run += ["--publish", f"127.0.0.1::{POSTGRES_PORT}"]
        if self.cpus:
            run += ["--cpuset-cpus", cpu_list(self.cpus)]
        run += [POSTGRES_IMAGE, "-c", f"max_connections={self.max_connections}"]
        call(*run, env=environment(POSTGRES_PASSWORD=self.password), to_the_end=True)
        self.port = int(call("docker", "port", self.name, str(POSTGRES_PORT)).splitlines()[0].rpartition(":")[2])
        deadline = time.monotonic() + START_SECONDS
        while not self._answers(self.host, self.port):
            if time.monotonic() > deadline:
                logs = call("docker", "logs", "--tail", str(SHOWN_LINES), self.name)
                msg = f"PostgreSQL did not start in {START_SECONDS} seconds\n{logs}"
                raise BenchError(msg)
            time.sleep(POLL_SECONDS)
        # Behind the published port is a process of Docker, which is not pinned and takes time of its own. On Linux the
        # host reaches the address of the container without it.
        template = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
        address = call("docker", "inspect", "--format", template, self.name).strip()
        if address and self._answers(address, POSTGRES_PORT):
            self.host, self.port = address, POSTGRES_PORT
        with self._connect(self.host, self.port) as connection:
            self.version = connection.execute("SHOW server_version").fetchone()[0].split()[0]

    def _connect(self, host: str, port: int) -> psycopg.Connection:
        login = {"user": "postgres", "password": self.password, "dbname": "postgres"}
        return psycopg.connect(host=host, port=port, **login, connect_timeout=2, autocommit=True)

    def _answers(self, host: str, port: int) -> bool:
        try:
            self._connect(host, port).close()
        except psycopg.OperationalError:
            return False
        return True

    def new_database(self) -> None:
        """Replace the database `bench` with an empty one."""
        try:
            with self._connect(self.host, self.port) as connection:
                connection.execute("DROP DATABASE IF EXISTS bench WITH (FORCE)")
                connection.execute("CREATE DATABASE bench")
        except psycopg.Error as error:
            msg = f"PostgreSQL made no new database: {type(error).__name__}\n{error}"
            raise BenchError(msg) from error

    def _remove(self) -> None:
        try:
            call("docker", "rm", "--force", "--volumes", self.name, to_the_end=True)
        except BenchError as error:
            print(f"The container {self.name} may still be there: {error}", file=sys.stderr)
