"""
Tests for `scripts/swap_next.py`, which turns the tree into the 2.0 tree, and for the import rules the 2.0 code follows.

The 2.0 request stack is built in `kwik._next`, and its tests in `tests._next`, next to the 1.x code they replace. An
import in them must mean the same before and after the swap: it may not import a 1.x module that a `_next` twin
replaces at the swap (its own 1.x counterpart included), climb out of `_next` with a relative import, or name the
`_next` package in a form the swap does not rewrite.
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import kwik

if TYPE_CHECKING:
    from collections.abc import Generator

ROOT = Path(__file__).resolve().parents[1]
SWAP_SCRIPT = ROOT / "scripts" / "swap_next.py"
NEXT = "_next"
# Each tree the swap replaces: its directory, relative to the repository root, and its package.
NEXT_TREES = ((Path("src", "kwik"), "kwik"), (Path("tests"), "tests"))
# A `_next` package in a dotted name, a path or a sentence, but not in a longer word such as `kwik_test_next_role`.
NEXT_NAME = re.compile(rf"(?<!\w){NEXT}(?!\w)")
# It finds out from its own module name whether the swap has been made.
NEXT_AWARE_PLUGIN = "src/kwik/testing/plugin.py"
# Dropped at the swap, so its imports never run in the 2.0 tree.
EXPAND_ONLY_CONFTEST = Path("tests", NEXT, "conftest.py")
SWAPPED_IMPORTS = (
    "kwik",
    "kwik.api",
    "kwik.auth",
    "kwik.crud",
    "kwik.dependencies",
    "kwik.security",
    "kwik.testing",
    "kwik.testing.fixtures",
)
FAILED = 1
# Runs a test suite inside a swapped copy, which first installs the copy's environment: opt in with KWIK_SWAP_SUITE=1.
requires_swap_suite = pytest.mark.skipif(
    os.environ.get("KWIK_SWAP_SUITE") != "1", reason="runs a suite in a swapped copy; set KWIK_SWAP_SUITE=1"
)
# Variables that would tie a pytest run in a swapped copy to this run: its xdist worker, its test, its extra options,
# its environment, and the opt-in above. PYTEST_XDIST_AUTO_NUM_WORKERS, which limits the workers of any run, stays.
INHERITED_RUN_VARIABLES = ("KWIK_SWAP_SUITE", "PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST", "VIRTUAL_ENV")
INHERITED_RUN_PREFIXES = ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_TESTRUNUID")
# The plugin contract, plus a test that needs a fixture of the shared module, run in the swapped copy.
SWAPPED_CONTRACT_TESTS = (
    "tests/testing/test_plugin_contract.py",
    "tests/test_settings_split.py::test_server_settings_read_the_environment",
)
LOOP_SCOPE_LINE = 'asyncio_default_fixture_loop_scope = "session"'
# A run in a swapped copy installs the copy's environment first; past this many seconds it is a hang, not a slow run.
COPY_RUN_TIMEOUT_SECONDS = 900
# How long a run that timed out may take to stop its workers and remove its containers before it is killed.
CLEAN_UP_SECONDS = 60
# A run that times out takes the processes it started with it: a child that outlives it, and how long to wait.
HUNG_CHILD_SECONDS = 60
SHORT_TIMEOUT_SECONDS = 1
REAP_SECONDS = 10
POLL_SECONDS = 0.05
# The first letter of the state `ps` reports for a zombie.
ZOMBIE_STATE = "Z"


def module_file(module: str, root: Path) -> Path | None:
    """Return the file that defines `module` in the tree at `root`, or None when no tree holds it."""
    for directory, package in NEXT_TREES:
        if module != package and not module.startswith(f"{package}."):
            continue
        rest = module.split(".")[1:]
        base = root / directory / Path(*rest)
        candidates = (base / "__init__.py", base.with_suffix(".py")) if rest else (base / "__init__.py",)
        return next((candidate for candidate in candidates if candidate.is_file()), None)
    return None


def twin(module: str, root: Path) -> Path | None:
    """Return the `_next` file that replaces the 1.x `module` at the swap, or None when nothing replaces it."""
    package, _, rest = module.partition(".")
    if rest.split(".")[0] == NEXT:
        return None
    return module_file(f"{package}.{NEXT}.{rest}" if rest else f"{package}.{NEXT}", root)


def file_module(path: Path, root: Path) -> str:
    """Return the dotted module name of `path` under the tree at `root`."""
    for directory, package in NEXT_TREES:
        if path.is_relative_to(root / directory):
            parts = list(path.relative_to(root / directory).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            return ".".join([package, *parts])
    raise ValueError(path)


def import_problems(node: ast.Import | ast.ImportFrom, package: str, next_package: str, root: Path) -> list[str]:
    """Return what is wrong with one import statement of a module in `package`, inside `next_package`."""
    if isinstance(node, ast.Import):
        return [f"imports {name}, which {path.relative_to(root)} replaces" for name, path in twins(node, root)]
    if node.level:
        base_parts = package.split(".")[: len(package.split(".")) - node.level + 1]
        base = ".".join([*base_parts, node.module] if node.module else base_parts)
        if base != next_package and not base.startswith(f"{next_package}."):
            return [f"relative import resolves to {base}, outside {next_package}"]
        return []
    problems: list[str] = []
    for alias in node.names:
        if alias.name == NEXT:
            problems.append(f"imports {NEXT} from {node.module}; the swap rewrites only the dotted form")
            continue
        submodule = f"{node.module}.{alias.name}"
        imported = submodule if module_file(submodule, root) is not None else node.module or ""
        replacement = twin(imported, root)
        if replacement is not None:
            problems.append(f"imports {imported}, which {replacement.relative_to(root)} replaces")
    return problems


def twins(node: ast.Import, root: Path) -> list[tuple[str, Path]]:
    """Return each module `import a.b` names that a `_next` twin replaces, with the twin."""
    return [(alias.name, path) for alias in node.names if (path := twin(alias.name, root)) is not None]


def import_violations(root: Path) -> list[str]:
    """Name each import in `kwik._next` and `tests._next` whose meaning the swap would change or break."""
    found: list[str] = []
    for directory, package in NEXT_TREES:
        next_root = root / directory / NEXT
        next_package = f"{package}.{NEXT}"
        if not next_root.is_dir():
            continue
        for path in sorted(next_root.rglob("*.py")):
            if path == root / EXPAND_ONLY_CONFTEST:
                continue
            own = file_module(path, root)
            current = own if path.name == "__init__.py" else own.rpartition(".")[0]
            for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                if isinstance(node, ast.Import | ast.ImportFrom):
                    found.extend(
                        f"{path.relative_to(root).as_posix()}:{node.lineno}: {problem}"
                        for problem in import_problems(node, current, next_package, root)
                    )
    return found


def run_swap(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run the swap script with `args` from `cwd`; with `check`, fail on a non-zero exit."""
    return subprocess.run(  # noqa: S603 - the interpreter and the script path are this checkout's own
        [sys.executable, str(SWAP_SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
    )


def write(path: Path, text: str) -> None:
    """Write `text` to `path`, creating its parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")


def snapshot(root: Path) -> dict[str, bytes]:
    """Return every file under `root` with its content."""
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def make_miniature(
    root: Path,
    removed: str = '"tests/test_gone.py" = "no 2.0 counterpart"',
    removed_modules: str = '"src/kwik/gone.py" = "no 2.0 counterpart"',
) -> None:
    """Write a miniature tree with 1.x code, its `_next` twin, the four scaffolding files and the removal tables."""
    write(root / "src" / "kwik" / "__init__.py", "")
    write(root / "src" / "kwik" / "a.py", "VALUE = 1\n")
    write(root / "src" / "kwik" / "b.py", "SHARED = 1\n")
    write(root / "src" / "kwik" / "gone.py", "OLD = 1\n")
    write(root / "src" / "kwik" / NEXT / "__init__.py", "")
    write(root / "src" / "kwik" / NEXT / "a.py", "from kwik._next.c import VALUE\n")
    write(root / "src" / "kwik" / NEXT / "c.py", "VALUE = 2\n")
    write(root / "tests" / "__init__.py", "")
    write(root / "tests" / "conftest.py", "OLD_ROOT = True\n")
    write(root / "tests" / "test_a.py", "def test_a(): pass\n")
    write(root / "tests" / "test_gone.py", "def test_gone(): pass\n")
    write(root / "tests" / "sub" / "conftest.py", "OLD_SUB = True\n")
    write(root / "tests" / NEXT / "__init__.py", "")
    write(root / "tests" / NEXT / "test_a.py", "from tests._next.support import x\n")
    write(root / "tests" / NEXT / "conftest.py", "EXPAND_ONLY = True\n")
    write(root / "tests" / NEXT / "root_conftest.py", "from tests._next.support import *\n")
    write(root / "tests" / NEXT / "support.py", "x = 1\n")
    write(root / "tests" / NEXT / "sub" / "conftest.py", "NEW_SUB = True\n")
    tables = f"[dropped]\n\n[remove]\n{removed}\n\n[remove_modules]\n{removed_modules}\n\n[keep]\n"
    write(root / "tests" / NEXT / "DROPPED_TESTS.toml", tables)
    for scaffolding in ("scripts/swap_next.py", "scripts/check_test_mirror.py"):
        write(root / scaffolding, "")
    for scaffolding in ("tests/test_swap_next.py", "tests/test_check_test_mirror.py"):
        write(root / scaffolding, "")


def test_no_import_violations() -> None:
    """No import in `kwik._next` or `tests._next` changes meaning or breaks at the swap."""
    assert import_violations(ROOT) == []


def test_import_check_finds_each_violation(tmp_path: Path) -> None:
    """The check reports imports of replaced 1.x modules, relative imports out of `_next` and `_next` by name."""
    kwik = tmp_path / "src" / "kwik"
    for module in ("__init__", "shared", "settings", "api/__init__", "crud/__init__", "crud/autocrud", "crud/_query"):
        write(kwik / f"{module}.py", "")
    write(kwik / NEXT / "__init__.py", "from kwik import api\nfrom ..settings import A\nfrom kwik import _next\n")
    write(kwik / NEXT / "app.py", "from kwik import Kwik\nimport kwik.settings\nfrom kwik import shared\n")
    write(
        kwik / NEXT / "crud" / "__init__.py", "from kwik.crud import thing\nfrom kwik.crud._query import sort_query\n"
    )
    write(kwik / NEXT / "crud" / "autocrud.py", "import kwik.crud.autocrud\nfrom . import users\n")
    write(
        kwik / NEXT / "crud" / "users.py", "from kwik.crud.autocrud import AutoCRUD\nfrom kwik.crud import autocrud\n"
    )
    write(kwik / NEXT / "pkg" / "m.py", "from ...shared import SHARED\nfrom ..crud import users\n")
    tests = tmp_path / "tests"
    write(tests / "__init__.py", "")
    write(tests / "shared.py", "")
    write(tests / "test_x.py", "")
    write(tests / NEXT / "__init__.py", "")
    write(tests / NEXT / "conftest.py", "from tests import test_x\n")
    write(tests / NEXT / "test_x.py", "from ..shared import y\nfrom tests.shared import *\nfrom tests import test_x\n")
    write(tests / NEXT / "test_y.py", "from tests._next.support import x\nfrom . import test_x\n")

    assert import_violations(tmp_path) == [
        "src/kwik/_next/__init__.py:2: relative import resolves to kwik.settings, outside kwik._next",
        "src/kwik/_next/__init__.py:3: imports _next from kwik; the swap rewrites only the dotted form",
        "src/kwik/_next/app.py:1: imports kwik, which src/kwik/_next/__init__.py replaces",
        "src/kwik/_next/crud/__init__.py:1: imports kwik.crud, which src/kwik/_next/crud/__init__.py replaces",
        "src/kwik/_next/crud/autocrud.py:1: imports kwik.crud.autocrud, which src/kwik/_next/crud/autocrud.py replaces",
        "src/kwik/_next/crud/users.py:1: imports kwik.crud.autocrud, which src/kwik/_next/crud/autocrud.py replaces",
        "src/kwik/_next/crud/users.py:2: imports kwik.crud.autocrud, which src/kwik/_next/crud/autocrud.py replaces",
        "src/kwik/_next/pkg/m.py:1: relative import resolves to kwik.shared, outside kwik._next",
        "tests/_next/test_x.py:1: relative import resolves to tests.shared, outside tests._next",
        "tests/_next/test_x.py:3: imports tests.test_x, which tests/_next/test_x.py replaces",
    ]


def output_in_copy(copy: Path, script: str) -> str:
    """Run the Python `script` in the swapped tree at `copy`, on its own sources, and return what it prints."""
    result = subprocess.run(  # noqa: S603 - the interpreter and the scripts are these tests' own
        [sys.executable, "-c", script],
        cwd=copy,
        env={**os.environ, "PYTHONPATH": str(copy / "src")},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def swapped(tmp_path: Path) -> Generator[Path, None, None]:
    """Return a swapped copy of the working tree, deleted after the test with the environment a run installs in it."""
    copy = tmp_path / "swapped"
    run_swap("--into", str(copy), cwd=ROOT)
    try:
        yield copy
    finally:
        shutil.rmtree(copy)


def test_swapped_tree_imports(swapped: Path) -> None:
    """A swapped copy of the working tree imports kwik's public packages from its own sources."""
    origin = output_in_copy(swapped, f"import {', '.join(SWAPPED_IMPORTS)}; print(kwik.__file__)")

    assert Path(origin).is_relative_to(swapped / "src")


def test_swapped_root_package(swapped: Path) -> None:
    """In a swapped copy `kwik` exports the names it exports in 1.x, and the command line's module imports."""
    script = (
        "import json, kwik, kwik.__main__; "
        "print(json.dumps([kwik.__all__, [name for name in kwik.__all__ if not hasattr(kwik, name)]]))"
    )

    exported, missing = json.loads(output_in_copy(swapped, script))

    assert exported == kwik.__all__
    assert missing == []


def test_swapped_tree_has_nothing_of_the_expand_phase(swapped: Path) -> None:
    """In a swapped copy no file but the plugin's names a `_next` package, and the modules 2.0 deletes are gone."""
    from tests.test_api_table import DELETED_MODULES  # noqa: PLC0415 - that module is skipped where the tool is missing

    files = [path for directory, _ in NEXT_TREES for path in (swapped / directory).rglob("*") if path.is_file()]
    naming = {path.relative_to(swapped).as_posix() for path in files if NEXT_NAME.search(path.read_text("utf-8"))}

    assert naming == {NEXT_AWARE_PLUGIN}
    assert [module for module in DELETED_MODULES if module_file(module, swapped) is not None] == []


def child_environment() -> dict[str, str]:
    """Return this process's environment without the variables that tie a child pytest run to this one."""
    return {
        name: value
        for name, value in os.environ.items()
        if name not in INHERITED_RUN_VARIABLES and not name.startswith(INHERITED_RUN_PREFIXES)
    }


def run_in_process_group(
    argv: list[str], *, environment: dict[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """
    Run `argv` in a process group of its own and return the result.

    On a timeout the command is interrupted as by Ctrl-C, on which a pytest run tears its fixtures down and so removes
    its containers. Then the whole group is killed, so a command that starts others, as `uv run` starts pytest, leaves
    none behind, and the timeout is re-raised.
    """
    with subprocess.Popen(  # noqa: S603 - the argument list is this test's own
        argv,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Not the group: `uv run` passes the signal on, and pytest does not tear down when a second one comes.
            process.send_signal(signal.SIGINT)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.communicate(timeout=CLEAN_UP_SECONDS)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def is_zombie(pid: int) -> bool:
    """
    Return whether `pid` names a zombie: a process that has exited and waits for its parent to reap it.

    `ps` reports the state on Linux and macOS alike; a process it does not list is not a zombie.
    """
    ps = shutil.which("ps")
    assert ps is not None
    result = subprocess.run(  # noqa: S603 - ps resolved on PATH, fixed arguments
        [ps, "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    return result.stdout.strip().startswith(ZOMBIE_STATE)


def process_is_running(pid: int) -> bool:
    """
    Return whether `pid` names a process that has not exited.

    Signal 0 probes for the process without signalling it. A zombie has exited, though signal 0 still finds it until
    its parent reaps it, which a reparented process may wait for indefinitely where no init process reaps orphans.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # The process exists and belongs to another user.
        return True
    return not is_zombie(pid)


def run_in_copy(copy: Path, *command: str) -> subprocess.CompletedProcess[str]:
    """Run `command` with `uv run` in the project at `copy`, from its locked environment."""
    uv = shutil.which("uv")
    assert uv is not None
    return run_in_process_group(
        [uv, "run", "--frozen", "--directory", str(copy), *command],
        environment=child_environment(),
        timeout=COPY_RUN_TIMEOUT_SECONDS,
    )


@requires_swap_suite
def test_swapped_full_suite(swapped: Path) -> None:
    """In a swapped copy the whole suite passes, with the command an ordinary run uses."""
    suite = run_in_copy(swapped, "pytest", "-q", "-p", "no:cacheprovider")

    assert suite.returncode == pytest.ExitCode.OK, suite.stdout + suite.stderr


@requires_swap_suite
def test_swapped_plugin_contract(tmp_path: Path, swapped: Path) -> None:
    """In a swapped copy the plugin contract holds, and a project without the loop-scope setting gets a usage error."""
    suite = run_in_copy(swapped, "pytest", *SWAPPED_CONTRACT_TESTS, "-p", "no:cacheprovider")

    assert suite.returncode == pytest.ExitCode.OK, suite.stdout + suite.stderr

    consumer = tmp_path / "consumer"
    write(consumer / "pytest.ini", "[pytest]\nasyncio_mode = auto\n")
    write(consumer / "conftest.py", 'pytest_plugins = ("kwik.testing.fixtures",)\n')
    write(consumer / "test_consumer.py", "def test_consumer():\n    pass\n")

    result = run_in_copy(swapped, "pytest", str(consumer), "-p", "no:cacheprovider")

    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert LOOP_SCOPE_LINE in result.stderr


def test_process_is_running_tells_a_live_process_from_a_dead_one() -> None:
    """A live process is running; a killed one is not, whether it waits to be reaped as a zombie or is gone."""
    sleep = shutil.which("sleep")
    assert sleep is not None
    with subprocess.Popen([sleep, str(HUNG_CHILD_SECONDS)]) as process:  # noqa: S603 - the argument list is this test's own
        try:
            assert process_is_running(process.pid)
        finally:
            process.kill()
        deadline = time.monotonic() + REAP_SECONDS
        while time.monotonic() < deadline and not is_zombie(process.pid):
            time.sleep(POLL_SECONDS)
        assert is_zombie(process.pid)
        assert not process_is_running(process.pid)
        process.wait()
    assert not process_is_running(process.pid)


def test_a_timed_out_run_leaves_no_process_behind(tmp_path: Path) -> None:
    """When a run times out, the processes it started are killed with it, not only the one that was waited on."""
    pid_file = tmp_path / "child.pid"
    script = f"sleep {HUNG_CHILD_SECONDS} >/dev/null 2>&1 & echo $! > {pid_file}; wait"
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_process_group(["sh", "-c", script], environment=child_environment(), timeout=SHORT_TIMEOUT_SECONDS)

    child = int(pid_file.read_text("utf-8"))
    deadline = time.monotonic() + REAP_SECONDS
    while time.monotonic() < deadline and process_is_running(child):
        time.sleep(POLL_SECONDS)
    assert not process_is_running(child)


def test_a_timed_out_run_can_clean_up(tmp_path: Path) -> None:
    """When a run times out, the command is interrupted before it is killed, so it can put away what it made."""
    cleaned = tmp_path / "cleaned"
    script = f"trap 'touch {cleaned}; exit' INT; sleep {HUNG_CHILD_SECONDS} >/dev/null 2>&1 & wait"
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_process_group(["sh", "-c", script], environment=child_environment(), timeout=SHORT_TIMEOUT_SECONDS)

    assert cleaned.exists()


def test_child_environment_drops_the_run_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child pytest run inherits nothing that ties it to this run, but the limit on the number of workers."""
    run_variables = {
        "PYTEST_XDIST_WORKER": "gw0",
        "PYTEST_XDIST_WORKER_COUNT": "2",
        "PYTEST_XDIST_TESTRUNUID": "a-run",
        "PYTEST_CURRENT_TEST": "tests/test_x.py::test_x (call)",
        "PYTEST_ADDOPTS": "-x",
        "VIRTUAL_ENV": "/somewhere/.venv",
        "KWIK_SWAP_SUITE": "1",
    }
    others = {"PYTEST_XDIST_AUTO_NUM_WORKERS": "2", "KWIK_KEPT": "kept"}
    for name, value in {**run_variables, **others}.items():
        monkeypatch.setenv(name, value)

    environment = child_environment()

    assert not run_variables.keys() & environment.keys()
    assert {name: environment[name] for name in others} == others


def test_swap_on_a_miniature_tree(tmp_path: Path) -> None:
    """In place, the `_next` files replace their counterparts, the root conftest is installed and `_next` is gone."""
    make_miniature(tmp_path)

    run_swap("--in-place", cwd=tmp_path)

    kwik = tmp_path / "src" / "kwik"
    tests = tmp_path / "tests"
    assert (kwik / "a.py").read_text("utf-8") == "from kwik.c import VALUE\n"
    assert (kwik / "b.py").read_text("utf-8") == "SHARED = 1\n"
    assert (kwik / "c.py").read_text("utf-8") == "VALUE = 2\n"
    assert not (kwik / "gone.py").exists()
    assert not (kwik / NEXT).exists()
    assert (tests / "test_a.py").read_text("utf-8") == "from tests.support import x\n"
    assert (tests / "support.py").read_text("utf-8") == "x = 1\n"
    assert (tests / "conftest.py").read_text("utf-8") == "from tests.support import *\n"
    assert (tests / "sub" / "conftest.py").read_text("utf-8") == "NEW_SUB = True\n"
    assert not (tests / "test_gone.py").exists()
    assert not (tests / NEXT).exists()
    assert not (tests / "root_conftest.py").exists()
    assert not (tests / "DROPPED_TESTS.toml").exists()
    assert not (tmp_path / "scripts" / "swap_next.py").exists()
    assert not (tmp_path / "scripts" / "check_test_mirror.py").exists()
    assert not (tests / "test_swap_next.py").exists()
    assert not (tests / "test_check_test_mirror.py").exists()
    for path in tmp_path.rglob("*"):
        assert NEXT not in path.name
        if path.is_file():
            assert NEXT not in path.read_text("utf-8"), path


def test_rewrite_respects_identifier_boundaries(tmp_path: Path) -> None:
    """Only the dotted `kwik._next` and `tests._next` are rewritten, not names that merely contain them."""
    make_miniature(tmp_path)
    text = "import kwik._next.c\nNAMES = ('kwik._nextish', 'mytests._next', 'tests._next_one', 'tests._next')\n"
    write(tmp_path / "src" / "kwik" / NEXT / "d.py", text)

    run_swap("--in-place", cwd=tmp_path)

    assert (tmp_path / "src" / "kwik" / "d.py").read_text("utf-8") == (
        "import kwik.c\nNAMES = ('kwik._nextish', 'mytests._next', 'tests._next_one', 'tests')\n"
    )


def test_swap_without_next_package_is_a_no_op(tmp_path: Path) -> None:
    """Without `src/kwik/_next` the swap changes nothing and succeeds."""
    write(tmp_path / "src" / "kwik" / "a.py", "VALUE = 1\n")
    write(tmp_path / "tests" / "__init__.py", "")
    write(tmp_path / "scripts" / "swap_next.py", "")
    before = snapshot(tmp_path)

    result = run_swap("--in-place", cwd=tmp_path)

    assert snapshot(tmp_path) == before
    assert "nothing to swap" in result.stdout


def test_swap_refuses_to_run_outside_the_repository_root(tmp_path: Path) -> None:
    """Run from a directory without `src/kwik` and `tests`, the swap fails and changes nothing."""
    write(tmp_path / "src" / "kwik" / NEXT / "a.py", "")
    before = snapshot(tmp_path)

    result = run_swap("--in-place", cwd=tmp_path, check=False)

    assert result.returncode == FAILED
    assert "repository root" in result.stderr
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        ("../outside.txt", "climbs out"),
        ("OUTSIDE", "absolute"),
        ("", "empty"),
        (".", "the root"),
        ("tests", "a directory"),
        ("tests/sub", "a directory"),
        ("tests/./test_gone.py", "not normalised"),
        ("tests/missing.py", "no such file"),
        ("src/kwik/b.py", "not under tests"),
        ("tests/_next/support.py", "under tests/_next"),
        ("tests/test_a.py", "provided by tests/_next"),
        ("tests/conftest.py", "provided by the root conftest"),
        ("tests/link.py", "a symlink out of the tree"),
    ],
)
def test_swap_rejects_unsafe_remove_entries(tmp_path: Path, key: str, reason: str) -> None:
    """A `[remove]` key that is not an existing 1.x test file the 2.0 suite leaves behind fails before any change."""
    root = tmp_path / "tree"
    outside = tmp_path / "outside.txt"
    write(outside, "keep me\n")
    entry_key = str(outside) if key == "OUTSIDE" else key
    make_miniature(root, removed=f'"{entry_key}" = "{reason}"')
    (root / "tests" / "link.py").symlink_to(outside)
    before = snapshot(root)

    result = run_swap("--in-place", cwd=root, check=False)

    assert result.returncode == FAILED
    assert f"[remove] entry {entry_key!r}" in result.stderr
    assert snapshot(root) == before
    assert outside.read_text("utf-8") == "keep me\n"


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        ("../outside.txt", "climbs out"),
        ("OUTSIDE", "absolute"),
        ("src/kwik", "a directory"),
        ("src/kwik/./gone.py", "not normalised"),
        ("src/kwik/missing.py", "no such file"),
        ("src/other.py", "not under src/kwik"),
        ("tests/test_gone.py", "not under src/kwik"),
        ("src/kwik/_next/c.py", "under src/kwik/_next"),
        ("src/kwik/a.py", "provided by src/kwik/_next"),
        ("src/kwik/link.py", "a symlink out of the tree"),
    ],
)
def test_swap_rejects_unsafe_remove_modules_entries(tmp_path: Path, key: str, reason: str) -> None:
    """A `[remove_modules]` key that is not an existing 1.x module 2.0 does not replace fails before any change."""
    root = tmp_path / "tree"
    outside = tmp_path / "outside.txt"
    write(outside, "keep me\n")
    entry_key = str(outside) if key == "OUTSIDE" else key
    make_miniature(root, removed_modules=f'"{entry_key}" = "{reason}"')
    write(root / "src" / "other.py", "")
    (root / "src" / "kwik" / "link.py").symlink_to(outside)
    before = snapshot(root)

    result = run_swap("--in-place", cwd=root, check=False)

    assert result.returncode == FAILED
    assert f"[remove_modules] entry {entry_key!r}" in result.stderr
    assert snapshot(root) == before
    assert outside.read_text("utf-8") == "keep me\n"


@pytest.mark.parametrize(
    "tables",
    [{"removed": '"tests/test_gone.py" = ""'}, {"removed_modules": '"src/kwik/gone.py" = ""'}],
    ids=["remove", "remove_modules"],
)
def test_swap_rejects_a_remove_entry_without_a_reason(tmp_path: Path, tables: dict[str, str]) -> None:
    """An entry of either removal table needs a non-empty reason."""
    make_miniature(tmp_path, **tables)

    result = run_swap("--in-place", cwd=tmp_path, check=False)

    assert result.returncode == FAILED
    assert "reason" in result.stderr


def test_into_refuses_a_non_empty_destination(tmp_path: Path) -> None:
    """`--into` will not write over a directory that already holds files."""
    destination = tmp_path / "out"
    write(destination / "stale.py", "")

    result = run_swap("--into", str(destination), cwd=ROOT, check=False)

    assert result.returncode == FAILED
    assert "empty" in result.stderr
    assert snapshot(destination) == {"stale.py": b""}


def test_into_refuses_a_destination_inside_the_tree(tmp_path: Path) -> None:
    """`--into` will not copy the tree into itself."""
    make_miniature(tmp_path)

    result = run_swap("--into", str(tmp_path / "out"), cwd=tmp_path, check=False)

    assert result.returncode == FAILED
    assert "inside" in result.stderr
    assert not (tmp_path / "out").exists()


def test_into_copies_the_working_tree_git_lists(tmp_path: Path) -> None:
    """`--into` copies tracked and untracked files, leaves out ignored and deleted ones, and leaves the source as is."""
    git = shutil.which("git")
    assert git is not None
    source = tmp_path / "source"
    make_miniature(source)
    write(source / ".gitignore", "ignored.txt\n")
    write(source / "deleted.txt", "")
    subprocess.run([git, "init", "-q"], cwd=source, check=True)  # noqa: S603 - git resolved on PATH
    subprocess.run([git, "add", "."], cwd=source, check=True)  # noqa: S603 - git resolved on PATH
    (source / "deleted.txt").unlink()
    write(source / "untracked.txt", "new\n")
    write(source / "ignored.txt", "secret\n")
    before = snapshot(source)
    destination = tmp_path / "out"

    run_swap("--into", str(destination), cwd=source)

    assert snapshot(source) == before
    copied = snapshot(destination)
    assert copied["untracked.txt"] == b"new\n"
    assert copied["src/kwik/c.py"] == b"VALUE = 2\n"
    assert "ignored.txt" not in copied
    assert "deleted.txt" not in copied
    assert not any(name.startswith(".git/") for name in copied)
