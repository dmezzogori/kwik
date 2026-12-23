"""
Compare kwik 2.0 with kwik 1.18 under load.

    uv run python bench/run.py --scenario list --kwik 1.18 2.0
    uv run python bench/run.py --scenario all --workers 1 2 --markdown bench/results/2.0.0.md

A configuration is a scenario, a version of kwik and a number of workers. Each gets a new database and a new server, a
few seconds of load that do not count, and then its runs. `bench/README.md` says what the scenarios are and how to read
the output. Everything that the script starts ends with it, also after an error or Ctrl-C.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
from machine import (
    POLL_SECONDS,
    POSTGRES_IMAGE,
    START_SECONDS,
    BenchError,
    Pinning,
    Postgres,
    call,
    choose_pinning,
    environment,
    exit_on_signals,
    free_port,
    ignore_signals,
    last_lines,
    parse_cpus,
    physical_cores,
    pinned,
    running,
)
from report import NEW, OLD, Numbers, Result, count, in_order, markdown, notes, read_numbers, result_table, text_table

BENCH = Path(__file__).resolve().parent
CHECKOUT = BENCH.parent
APPS = BENCH / "apps"
LOCUST_FILES = BENCH / "locustfiles"
RAW = BENCH / "results" / "raw"

LOCUST_VERSION = "2.48.0"
OLD_TAG = "v1.18.0"
# Connections of each worker. kwik's default is a pool of 10 and an overflow of 20, for both versions.
DEFAULT_POOL = 30
# With its default, and with less than 61 connections for 100 users, 1.18 can block itself: see the README.
OLD_POOL = 65
# Connections of the scripts, and those that PostgreSQL keeps for administrators.
SPARE_CONNECTIONS = 20
PACKAGES = {
    "kwik": "kwik",
    "fastapi": "FastAPI",
    "sqlalchemy": "SQLAlchemy",
    "psycopg": "psycopg",
    "uvicorn": "Uvicorn",
}

# How long Locust waits, at the end of a run, for the requests that are open.
OPEN_REQUESTS_SECONDS = 30
# How long a part gets to end by itself. kwik gives the requests of a server 30 seconds.
SERVER_PATIENCE, LOCUST_PATIENCE = 35, 5
HTTP_OK = 200

# As in apps/minimal.py, apps/seed.py and the Locust files.
PAGE_SIZE = 20
USERS = 1000
ITEMS_PER_GROUP = 500


@dataclass(frozen=True)
class Scenario:
    """What a configuration measures. `locustfiles/<name>.py` sends the requests."""

    name: str
    users: int = 100
    app: str = "real"
    store: bool = False
    items: bool = False
    # Locust's names of the requests where there are several kinds, which then have numbers of their own.
    requests: tuple[str, ...] = ()
    # What a reader of the tables has to know.
    note: str = ""

    def labels(self) -> dict[str, str]:
        """Return what the tables call each kind of request, by Locust's name of it."""
        return {request: f"{self.name}: {request}" for request in self.requests} or {self.name: self.name}


LIST_NOTE = (
    "1.18 sends eight statements for a request and 2.0 four, because 2.0 no longer loads the roles and permissions of "
    "every user that it reads. This is part of the difference here and in the scenarios that send the same request."
)
STORE_NOTE = (
    "nearly all that 1.18 loses against `list` is the price of its dependency override, the documented way to such a "
    "store there: with any override FastAPI works out the dependencies of the route again for each request. 1.18 also "
    "reads the row of the session twice for each request, 2.0 once. So the ratio says little about async."
)
LOGIN_NOTE = "bcrypt works outside of the interpreter's lock, so one worker already uses all CPUs of the server."
MIXED_NOTE = (
    "read both rows together. The version that answers `burn` faster gets more of it to do, and `list` pays for that."
)
MIXED_RATE_NOTE = (
    "`burn` is asked for at a fixed rate. As long as both versions keep up with it they do the same slow work, and "
    "their rows of `list` can be compared."
)

SCENARIOS = {
    scenario.name: scenario
    for scenario in (
        Scenario("minimal", app="minimal"),
        Scenario("list", note=LIST_NOTE),
        Scenario("list_store", store=True, note=STORE_NOTE),
        Scenario("login", users=20, note=LOGIN_NOTE),
        Scenario("bulk_update", users=20, items=True),
        Scenario("mixed", requests=("list", "burn"), note=MIXED_NOTE),
        Scenario("mixed_rate", requests=("list", "burn"), note=MIXED_RATE_NOTE),
    )
}


@dataclass(frozen=True)
class Kwik:
    """An installed version of kwik: its Python, and the versions of what it runs on."""

    python: str
    versions: list[str]


def describe_kwik(python: str, source: str) -> Kwik:
    """Ask an environment for its versions."""
    script = f"import json, platform; from importlib.metadata import version; packages = {list(PACKAGES)}; "
    script += "print(json.dumps([platform.python_version(), *map(version, packages)]))"
    of_python, of_kwik, *others = json.loads(call(python, "-c", script))
    return Kwik(python, [f"{of_kwik} ({source})", of_python, *others])


def new_kwik() -> Kwik:
    """Return kwik as it is in this checkout, whose environment runs this script."""
    commit = call("git", "rev-parse", "--short", "HEAD", cwd=CHECKOUT).strip()
    is_changed = call("git", "status", "--porcelain", "--", "src", "uv.lock", cwd=CHECKOUT)
    return describe_kwik(sys.executable, f"commit {commit}{' and changes' if is_changed else ''}")


def old_kwik(directory: Path) -> Kwik:
    """Build kwik 1.18 in `directory` from its tag and its lock file, with the Python that runs this script."""
    print(f"building kwik {OLD} from {OLD_TAG}", flush=True)
    archive, source = directory / "kwik.tar", directory / "kwik"
    call("git", "archive", "--output", str(archive), OLD_TAG, cwd=CHECKOUT)
    with tarfile.open(archive) as tar:
        tar.extractall(source, filter="data")
    python = str(Path(sys.executable).resolve())
    call("uv", "sync", "--frozen", "--no-dev", "--python", python, cwd=source)
    return describe_kwik(str(source / ".venv" / "bin" / "python"), f"tag {OLD_TAG}")


@dataclass(frozen=True)
class Bench:
    """What the configurations of a call share."""

    options: argparse.Namespace
    pinning: Pinning
    postgres: Postgres
    kwiks: dict[str, Kwik]
    raw: Path
    scratch: Path
    # The admin and the key of the servers, made for this call.
    email: str = "admin@example.com"
    password: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    secret_key: str = field(default_factory=lambda: secrets.token_urlsafe(48))

    def conditions(self) -> list[str]:
        """Return what the results depend on, a line for each thing."""
        options, cores = self.options, physical_cores()
        old_pool = "default" if options.default_pool else f"{options.old_pool} connections"
        runs = f"{count(options.runs, 'run')} of {options.duration} seconds after {options.warm_up} that do not count"
        return [
            f"{datetime.now(UTC):%Y-%m-%d}, {runs}, closed loop, no wait between requests",
            f"Processor: {f'{count(len(cores), "core")}, ' if cores else ''}{count(os.cpu_count() or 0, 'CPU')}",
            f"Pinning: {self.pinning}",
            f"Pool of each worker: kwik {NEW} default ({DEFAULT_POOL} connections), kwik {OLD} {old_pool}",
            f"PostgreSQL {self.postgres.version} ({POSTGRES_IMAGE}, max_connections={self.postgres.max_connections})",
            f"Locust {LOCUST_VERSION}",
        ]

    def versions(self) -> list[list[str]]:
        """Return the versions as rows, with a column for each kwik."""
        kwik, *others = PACKAGES.values()
        rows = zip([kwik, "Python", *others], *(each.versions for each in self.kwiks.values()), strict=True)
        return [["", *(f"kwik {name}" for name in self.kwiks)], *map(list, rows)]

    def measure(self, scenario: Scenario, kwik: str, workers: int) -> Result:
        """Measure one configuration. What keeps it from its end is in the result, and the next one goes on."""
        users = self.options.users or scenario.users
        result = Result(scenario.name, scenario.labels(), kwik, workers, users, scenario.note)
        result.load_before = os.getloadavg()
        directory = self.raw / f"{scenario.name}-{kwik}-{workers}w"
        directory.mkdir(parents=True)
        try:
            self._measure(scenario, result, directory)
        except BenchError as error:
            result.problem = str(error).partition("\n")[0]
            print(f"  NOT MEASURED: {error}", flush=True)
        result.load_after = os.getloadavg()
        return result

    def _measure(self, scenario: Scenario, result: Result, directory: Path) -> None:
        port = free_port()
        python = self.kwiks[result.kwik].python
        env = self._environment(scenario, result, port)
        self.postgres.new_database()
        call(python, str(APPS / "seed.py"), env=env)
        log = directory / "server.log"
        command = [*pinned(self.pinning.server), python, "-m", "kwik", f"{scenario.app}:app"]
        with running(command, log=log, env=env, cwd=APPS, patience=SERVER_PATIENCE) as server:
            wait_for_server(server, log, result.workers)
            url = f"http://127.0.0.1:{port}"
            token = self._check_answers(scenario, url)
            warm_up = self._run_locust(result, url, token, directory / "warm-up", self.options.warm_up)
            for name, numbers in warm_up.items():
                if numbers is None or numbers.failures:
                    failed = f"{numbers.failures} of {numbers.requests} failed" if numbers else "none came to its end"
                    result.findings.append(f"requests of the warm-up, {result.labels[name]}: {failed}")
                    print(f"  warm-up, {name}: {failed}", flush=True)
            refuse_dead_server(server, log, "the warm-up")
            for number in range(1, self.options.runs + 1):
                run = self._run_locust(result, url, token, directory / f"run-{number}", self.options.duration)
                if None not in run.values():
                    result.runs.append(run)
                    for name, numbers in run.items():
                        print(f"  run {number}, {name}: {numbers}", flush=True)
                refuse_dead_server(server, log, f"run {number}")
                if None in run.values():
                    msg = f"no request came to its end in run {number}"
                    raise BenchError(msg)

    def _environment(self, scenario: Scenario, result: Result, port: int) -> dict[str, str]:
        """Return the environment of the server and of the seed. What is not here keeps kwik's default."""
        pool: dict[str, str] = {}
        if result.kwik == OLD and not self.options.default_pool:
            # All of them stay open. Those of an overflow are closed when they are not needed, and opened again.
            pool = {"KWIK_POSTGRES_POOL_SIZE": str(self.options.old_pool), "KWIK_POSTGRES_MAX_OVERFLOW": "0"}
        return environment(
            **pool,
            KWIK_APP_ENV="production",
            KWIK_SECRET_KEY=self.secret_key,
            KWIK_FIRST_SUPERUSER=self.email,
            KWIK_FIRST_SUPERUSER_PASSWORD=self.password,
            KWIK_BACKEND_HOST="127.0.0.1",
            KWIK_BACKEND_PORT=str(port),
            KWIK_BACKEND_WORKERS=str(result.workers),
            KWIK_POSTGRES_SERVER=self.postgres.host,
            KWIK_POSTGRES_PORT=str(self.postgres.port),
            KWIK_POSTGRES_PASSWORD=self.postgres.password,
            KWIK_POSTGRES_DB="bench",
            KWIK_POSTGRES_MAX_CONNECTIONS=str(self.postgres.max_connections),
            # gunicorn has a control socket there, and would take the place of that of another gunicorn of this user.
            XDG_RUNTIME_DIR=str(self.scratch),
            BENCH_STORE="1" if scenario.store else "0",
            # A group of items for each user of Locust.
            BENCH_GROUPS=str(result.users) if scenario.items else "0",
        )

    def _check_answers(self, scenario: Scenario, url: str) -> str:
        """Send the requests of the scenario once, compare the answers with what they must be, and return a token."""
        with httpx2.Client(base_url=f"{url}/api/v1", timeout=START_SECONDS) as client:
            if scenario.app == "minimal":
                expect(len(ask(client, "GET", "/page")), PAGE_SIZE, "users on the page")
                return ""
            form = {"username": self.email, "password": self.password}
            login = ask(client, "POST", "/login/access-token", data=form)
            # Only a token whose session is in a store can be refreshed.
            expect(login["refresh_token"] is not None, scenario.store, "a refresh token with the login")
            client.headers["Authorization"] = f"Bearer {login['access_token']}"
            page = ask(client, "GET", "/users/", params={"limit": PAGE_SIZE})
            expect([page["total"], len(page["data"])], [USERS, PAGE_SIZE], "users in all and in the list")
            if scenario.items:
                expect(ask(client, "POST", "/items/1/update"), {"updated": ITEMS_PER_GROUP}, "the answer to an update")
            if "burn" in scenario.requests:
                ask(client, "GET", "/burn")
            return login["access_token"]

    def _run_locust(self, result: Result, url: str, token: str, files: Path, seconds: int) -> dict[str, Numbers | None]:
        """
        Put the server under load for some seconds and return the numbers of each kind of request.

        The names of what Locust writes begin with `files`.
        """
        users = str(result.users)
        command = [*pinned(self.pinning.locust), "uv", "run", "--no-project", "--python", sys.executable]
        command += ["--with", f"locust=={LOCUST_VERSION}", "locust", "--headless", "--only-summary"]
        command += ["--locustfile", str(LOCUST_FILES / f"{result.scenario}.py"), "--host", url, "--csv", str(files)]
        # All users start at once, and the statistics start when they are there.
        command += ["--users", users, "--spawn-rate", users, "--reset-stats", "--run-time", f"{seconds}s"]
        # The requests that are open at the end count too: without them a server that is stuck would look well. This is
        # why Locust is one process: with several, its master does not wait for them.
        command += ["--stop-timeout", str(OPEN_REQUESTS_SECONDS), "--exit-code-on-error", "0"]
        env = environment(BENCH_TOKEN=token, BENCH_EMAIL=self.email, BENCH_PASSWORD=self.password)
        log = files.with_name(f"{files.name}.log")
        with running(command, log=log, env=env, cwd=files.parent, patience=LOCUST_PATIENCE) as locust:
            try:
                status = locust.wait(timeout=seconds + OPEN_REQUESTS_SECONDS + START_SECONDS)
            except subprocess.TimeoutExpired:
                status = "none, it did not end"
        if status != 0:
            msg = f"Locust failed in {files.name}, status {status}\n{last_lines(log)}"
            raise BenchError(msg)
        text = log.read_text(errors="replace")
        if "Not all users finished" in text:
            msg = f"requests of {files.name} were still open {OPEN_REQUESTS_SECONDS} seconds after its end"
            raise BenchError(msg)
        if "CPU usage" in text:
            result.findings.append(f"Locust used more than 90% of a CPU in {files.name} and may be the limit")
        return {name: read_numbers(files.with_name(f"{files.name}_stats.csv"), name) for name in result.labels}


def ask(client: httpx2.Client, method: str, path: str, **request: object) -> object:
    """Send a request and return the JSON of its answer."""
    try:
        response = client.request(method, path, **request)
    except httpx2.HTTPError as error:
        msg = f"{method} {path} got no answer: {error!r}"
        raise BenchError(msg) from error
    if response.status_code != HTTP_OK:
        msg = f"{method} {path} got the answer {response.status_code}\n{response.text}"
        raise BenchError(msg)
    return response.json()


def expect(found: object, wanted: object, what: str) -> None:
    """Refuse an answer that is not what the scenario says it measures."""
    if found != wanted:
        msg = f"wrong answer: {what}: {found!r} instead of {wanted!r}"
        raise BenchError(msg)


def wait_for_server(server: subprocess.Popen, log: Path, workers: int) -> None:
    """Wait until every worker has started: the first one answers while the others still start."""
    deadline = time.monotonic() + START_SECONDS
    while log.read_text(errors="replace").count("Application startup complete") < workers:
        if server.poll() is not None or time.monotonic() > deadline:
            msg = f"the server did not start\n{last_lines(log)}"
            raise BenchError(msg)
        time.sleep(POLL_SECONDS)


def refuse_dead_server(server: subprocess.Popen, log: Path, when: str) -> None:
    """Refuse a server that has ended, or one of whose workers has: gunicorn starts another in its place."""
    is_dead = server.poll() is not None
    if is_dead or re.search(r"Worker \(pid:\d+\) (was sent|exited)|WORKER TIMEOUT", log.read_text(errors="replace")):
        msg = f"{'the server' if is_dead else 'a worker of the server'} died in {when}\n{last_lines(log)}"
        raise BenchError(msg)


def positive(text: str) -> int:
    """Read a whole number above zero."""
    if (number := int(text)) < 1:
        raise ValueError(text)
    return number


def parse_options() -> argparse.Namespace:
    """Read the command line."""
    parser = argparse.ArgumentParser(description="Compare kwik 2.0 with kwik 1.18 under load. See bench/README.md.")
    several = {"action": "extend", "nargs": "+"}
    parser.add_argument("--scenario", required=True, choices=[*SCENARIOS, "all"], **several, help="one, several or all")
    parser.add_argument("--kwik", choices=[OLD, NEW], **several, help="one or both, which is the default")
    parser.add_argument("--workers", type=positive, **several, help="processes of the server; 1 by default")
    parser.add_argument("--users", type=positive, help="of Locust; 100 by default, 20 for login and bulk_update")
    parser.add_argument("--runs", type=positive, default=3, help="3 by default")
    parser.add_argument("--duration", type=positive, default=30, help="seconds of a run; 30 by default")
    parser.add_argument("--warm-up", type=positive, default=5, help="seconds that do not count; 5 by default")
    pool = parser.add_mutually_exclusive_group()
    pool_help = f"connections of each worker of kwik {OLD}; {OLD_POOL} by default"
    pool.add_argument("--old-pool", type=positive, default=OLD_POOL, metavar="N", help=pool_help)
    pool.add_argument("--default-pool", action="store_true", help=f"give kwik {OLD} its default pool")
    parser.add_argument(
        "--markdown", type=Path, metavar="FILE", help="write the conditions and the tables to a new file"
    )
    for part in ("server", "postgres", "locust"):
        parser.add_argument(f"--{part}-cpus", type=parse_cpus, default=(), metavar="LIST", help="such as 0-2,8-10")
    parser.add_argument("--no-pinning", action="store_true", help="let every part run on every CPU")
    options = parser.parse_args()
    options.scenario = list(SCENARIOS) if "all" in options.scenario else list(dict.fromkeys(options.scenario))
    options.kwik = [kwik for kwik in (OLD, NEW) if kwik in (options.kwik or (OLD, NEW))]
    options.workers = list(dict.fromkeys(options.workers or [1]))
    return options


def check_new_file(file: Path) -> None:
    """Refuse a file that exists or cannot be made, before anything is measured."""
    try:
        is_there = file.exists()
        file.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        msg = f"{file} cannot be written: {error}"
        raise BenchError(msg) from error
    if is_there:
        msg = f"{file} is there already, and may have text written by hand: move it, or name another"
        raise BenchError(msg)
    if not os.access(file.parent, os.W_OK):
        msg = f"{file} cannot be written: no permission for its directory"
        raise BenchError(msg)


def measure_all(options: argparse.Namespace, results: list[Result]) -> None:
    """Measure what the command line asks for. `results` has what is measured so far, also when this is cut short."""
    by_hand = (options.server_cpus, options.postgres_cpus, options.locust_cpus)
    pinning = choose_pinning(by_hand, wanted=not options.no_pinning)
    if options.markdown:
        check_new_file(options.markdown)
    raw = RAW / f"{datetime.now(UTC):%Y-%m-%dT%H%M%SZ}"
    connections = max(options.workers) * max(DEFAULT_POOL, options.old_pool) + SPARE_CONNECTIONS
    with TemporaryDirectory(prefix="kwik-bench-") as name, Postgres(pinning.postgres, connections) as postgres:
        try:
            scratch = Path(name)
            kwiks = {kwik: old_kwik(scratch) if kwik == OLD else new_kwik() for kwik in options.kwik}
            bench = Bench(options, pinning, postgres, kwiks, raw, scratch)
            print("", *bench.conditions(), "", text_table(bench.versions()), "", f"Files: {raw}", "", sep="\n")
            # The versions swap their order from one scenario to the next: what changes slowly on the machine, such as
            # its temperature, then does not always meet the same one second.
            pairs = enumerate(product(options.workers, options.scenario))
            todo = [(*pair, kwik) for n, pair in pairs for kwik in options.kwik[:: -1 if n % 2 else 1]]
            for number, (workers, scenario, kwik) in enumerate(todo, start=1):
                print(f"{number}/{len(todo)}: {scenario}, kwik {kwik}, {count(workers, 'worker')}", flush=True)
                results.append(bench.measure(SCENARIOS[scenario], kwik, workers))
            if options.markdown:
                options.markdown.write_text(markdown(bench.conditions(), bench.versions(), results))
        finally:
            ignore_signals()


def main() -> int:
    """Run the command and return its status: 1 when something was not measured or a request failed, 2 for an error."""
    options = parse_options()
    exit_on_signals()
    started = time.monotonic()
    results: list[Result] = []
    try:
        measure_all(options, results)
    except BenchError as error:
        print(f"bench: {error}", file=sys.stderr)
        return 2
    finally:
        if results:
            remarks = [remark for result in in_order(results) for remark in result.remarks()]
            print("", result_table(results), "", *notes(results), *remarks, sep="\n")
            print(f"\n{(time.monotonic() - started) / 60:.1f} minutes")
    return 0 if all(result.is_clean() for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
