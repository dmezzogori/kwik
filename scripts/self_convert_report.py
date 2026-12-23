"""
Print what `kwik-migrate` reported about a project, and how its converted tests did.

`scripts/kwik_self_convert.sh` runs it on what it made:

    python scripts/self_convert_report.py REPORT                            # the entries by code and severity
    python scripts/self_convert_report.py REPORT --junit DIR --tests TESTS  # and the results of the converted tests

REPORT is what `kwik-migrate convert --format json` printed. DIR holds the junit files of the converted tests, and
TESTS is the directory of the tests as they were before the conversion, since the entries have the lines of then.

A failed test has an entry when there is one on the code that the test leads to: the test, the helpers and fixtures that
it names, and those that they name. Such an entry may be about something else than the failure, and code that a test
reaches in another way, as by a mark, is not looked at: the tests of kwik 1.18 have no failure for which that matters. A
file that cannot be imported is listed with the number of its test functions, since pytest does not collect them.

The exit status is 1 when there are no results: no test ran, or a container of the tests did not start.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from functools import cache
from pathlib import Path, PurePosixPath
from typing import NamedTuple

TEST_PREFIX = "test"
CONFTEST = "conftest.py"
# What pytest writes before an exception that a fixture raises, and somewhere below for a fixture that is not there.
IN_FIXTURE = re.compile(r'^failed on \w+ with "')
NO_FIXTURE = re.compile(r"\bfixture '\w+' not found$", re.MULTILINE)
EXCEPTION = re.compile(r"^(?:\w+\.)*(\w+)(?::|$)")
# What says that a container did not start: Docker, the library that asks it, and that library's wait for PostgreSQL.
NO_CONTAINER = re.compile(r"^(?:docker|testcontainers|requests)\.|^TimeoutError: Command execution did not succeed")
MESSAGE_WIDTH = 100
NO_RESULTS = 1


class Result(NamedTuple):
    """A test with what it failed with in a line, None when it passed; without a name, a file that is not imported."""

    path: str
    name: str
    failure: str | None


@cache
def definitions_of(path: Path) -> dict[str, ast.stmt]:
    """Return the functions and classes of the test file at `path` by name, a method as `TestGroup.test_a`."""
    found: dict[str, ast.stmt] = {}
    for node in ast.parse(path.read_text("utf-8")).body:
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                found[node.name] = node
            case ast.ClassDef():
                methods = (one for one in node.body if isinstance(one, ast.FunctionDef | ast.AsyncFunctionDef))
                found |= {node.name: node} | {f"{node.name}.{method.name}": method for method in methods}
    return found


def led_to(tests: Path, path: str, test: str) -> list[tuple[str, int, int]]:
    """Return the code that `test` in the file `path` leads to: files relative to `tests`, first and last lines."""
    conftests = [(directory / CONFTEST).as_posix() for directory in PurePosixPath(path).parents]
    files = [path, *(one for one in conftests if (tests / one).is_file())]
    waiting = [(path, test)]
    places: dict[tuple[str, str], tuple[str, int, int]] = {}
    while waiting:
        file, name = current = waiting.pop()
        definition = definitions_of(tests / file).get(name)
        if definition is None or current in places:
            continue
        places[current] = (file, definition.lineno, definition.end_lineno or definition.lineno)
        for node in ast.walk(definition):
            match node:
                case ast.Name(id=used):
                    waiting.append((file, used))
                case ast.arg(arg=used):  # a fixture, of the nearest file that has one of that name
                    waiting += [(one, used) for one in files if used in definitions_of(tests / one)][:1]
    return list(places.values())


def file_and_group(tests: Path, dotted: str) -> tuple[str, str]:
    """Split the dotted name of a converted module or class into its file, relative to `tests`, and the rest."""
    parts = dotted.split(".")[1:]
    for length in range(len(parts), 0, -1):
        path = "/".join(parts[:length]) + ".py"
        if (tests / path).is_file():
            return path, ".".join(parts[length:])
    msg = f"self_convert_report: {tests} has no file for {dotted}"
    raise SystemExit(msg)


def read_results(junit: Path, tests: Path) -> list[Result]:
    """Return the results in the junit files under `junit`; a test that fails in its teardown too is there once."""
    failures: dict[tuple[str, str], str | None] = {}
    for file in sorted(junit.glob("*.xml")):
        for case in ET.parse(file).iter("testcase"):  # noqa: S314 - written by this repository's own pytest
            owner, name = case.get("classname"), case.get("name", "")
            path, group = file_and_group(tests, owner or name)
            test = f"{group}.{name}".removeprefix(".") if owner else ""
            messages = [one.get("message", "") for one in case if one.tag in {"failure", "error"}]
            failures[path, test] = failures.get((path, test)) or (in_a_line(messages[0]) if messages else None)
    return [Result(path, test, failure) for (path, test), failure in failures.items()]


def in_a_line(message: str) -> str:
    """Return the line that says most in the message of a failure."""
    missing = NO_FIXTURE.search(message)
    return missing[0] if missing else IN_FIXTURE.sub("", message.partition("\n")[0])


def kind_of(failure: str) -> str:
    """Return the name of the exception in the line of a failure, or that line when it names none."""
    if failure.startswith("assert "):
        return AssertionError.__name__
    if NO_FIXTURE.match(failure):
        return "fixture not found"
    found = EXCEPTION.match(failure)
    return found[1] if found else failure[:MESSAGE_WIDTH]


def print_entries(entries: list[dict[str, str]]) -> None:
    """Print the number of entries by severity, then by code and severity."""
    severities = Counter(entry["severity"] for entry in entries)
    print(f"{len(entries)} entries:", ", ".join(f"{number} {name}" for name, number in sorted(severities.items())))
    for (code, severity), number in sorted(Counter((entry["code"], entry["severity"]) for entry in entries).items()):
        print(f"  {number:4} {code} {severity}")


def print_results(results: list[Result], entries: list[dict[str, str]], tests: Path) -> None:
    """Print how many tests passed, the failures by exception, and those without an entry."""
    lines: dict[str, list[int]] = {}
    for entry in entries:
        lines.setdefault(entry["path"].partition("/")[2], []).append(int(entry["line"]))
    missing = [result for result in results if not result.name]
    failed = [result for result in results if result.name and result.failure is not None]
    passed = len(results) - len(failed) - len(missing)
    print(f"{passed} passed, {len(failed)} failed, {len(missing)} files not imported")
    for name, number in Counter(kind_of(result.failure or "") for result in failed).most_common():
        print(f"  {number:4} {name}")
    for result in missing:
        names = [name.rpartition(".")[2] for name in definitions_of(tests / result.path)]
        number = sum(name.startswith(TEST_PREFIX) for name in names)
        print(f"  not imported: {result.path}, {number} test functions, {len(lines.get(result.path, []))} entries")
    unforetold = [
        result
        for result in failed
        if not any(
            first <= line <= last
            for file, first, last in led_to(tests, result.path, result.name.partition("[")[0])
            for line in lines.get(file, [])
        )
    ]
    foretold = len(failed) - len(unforetold)
    print(f"{foretold} failures with an entry on the code that the test leads to, which may be about something else")
    print(f"{len(unforetold)} failures without one:")
    for result in unforetold:
        print(f"  {result.path}::{result.name.replace('.', '::')}: {(result.failure or '')[:MESSAGE_WIDTH]}")


def main(argv: list[str] | None = None) -> int:
    """Parse the arguments and print the numbers."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument("report", type=Path, metavar="REPORT", help="the JSON report of kwik-migrate")
    parser.add_argument("--junit", type=Path, metavar="DIR", help="the junit files of the converted tests")
    parser.add_argument("--tests", type=Path, metavar="TESTS", help="the tests before the conversion")
    arguments = parser.parse_args(argv)
    if (arguments.junit is None) != (arguments.tests is None):
        parser.error("--junit and --tests go together")
    entries = json.loads(arguments.report.read_text("utf-8"))["entries"]
    print_entries(entries)
    if arguments.junit is None:
        return 0
    results = read_results(arguments.junit, arguments.tests)
    lost = [result.failure for result in results if result.failure and NO_CONTAINER.match(result.failure)]
    if lost or not results:
        problem = (
            f"{len(lost)} tests had no container: {lost[0]}" if lost else f"no test ran: {arguments.junit} is empty"
        )
        print(f"self_convert_report: {problem}", file=sys.stderr)
        return NO_RESULTS
    print_results(results, entries, arguments.tests)
    return 0


if __name__ == "__main__":
    sys.exit(main())
