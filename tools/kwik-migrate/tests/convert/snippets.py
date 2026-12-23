"""
A module written in a test, with the usual imports, what its analysis says of its code, and its conversion.

A project that is analysed here is converted by the core of the rewriting and the split of the tasks, which do what the
tables say and nothing else: a second analysis finds nothing left to change in any of them.
"""

import importlib
import re
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Self
from unittest.mock import patch

import fastapi  # noqa: F401 - what a converted module imports stays loaded between two of them
import sqlalchemy.event
import sqlalchemy.orm  # noqa: F401
from kwik_migrate.convert import findings, purity
from kwik_migrate.convert.analysis import Analysis, Blocked, CallSite
from kwik_migrate.convert.annotations import RETYPED
from kwik_migrate.convert.celery import CeleryTasks, split_tasks
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.fixpoint import nearest
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.names import PLAIN_WITH, SESSIONMAKER
from kwik_migrate.convert.pipeline import ConvertResult, convert
from kwik_migrate.convert.rewrite_core import CoreRewrites
from kwik_migrate.convert.transform import ModuleTransformer
from kwik_migrate.convert.uses import KEPT
from kwik_migrate.report import Entry
from libcst import matchers

from tests.conftest import write

from .conftest import analyse_, check_invariants, project, write_files

HEADER = (
    "import asyncio\nimport functools\nfrom contextlib import contextmanager\nfrom functools import partial\n"
    "import anyio\nimport sqlalchemy\nfrom fastapi import APIRouter, Depends\n"
    "from kwik.crud import Context, crud_users\nfrom kwik.database import (\n"
    "    create_engine, create_session, create_session_factory, session_scope\n)\n"
    "from kwik.testing.fixtures import rolled_back_session\n"
    "from pydantic import BaseModel, field_validator\nfrom sqlalchemy import event\n"
    "from sqlalchemy.orm import Session\nfrom vendor import Hook, made, wrap\n"
    "router = APIRouter()\neng = sqlalchemy.create_engine('x')\n"
)
KWIK = "crud_users.get(entity_id=1, context=None)"
LOAD = f"def load():\n    return {KWIK}\n"
READ = "def read(session: Session):\n    return session.scalar(1)\n"
ROUTE = "@router.get('/')\ndef route(session: Session, ctx: Context):\n    "


def source_analysis(tmp_path: Path, source: str, **files: str) -> Analysis:
    """Analyse a module ``app.m`` with the usual imports before ``source``; ``app.kept`` stays sync."""
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n')
    others = {f"src/app/{name}.py": HEADER + text for name, text in files.items()}
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + source, **others}))
    check_invariants(a)
    assert_nothing_left(a)
    return a


EDITS = (
    *("to_async", "await_sites", "enter_sites", "factory_sites", "loop_sites", "offload_sites"),
    *("retyped_functions", "retyped_attributes", "retyped_elsewhere"),
)
"""The tables of an analysis that change the source."""


def edits(analysis: Analysis) -> dict[str, object]:
    """Return the tables that change something, by name."""
    return {name: table for name in EDITS if (table := getattr(analysis, name))}


def converted_sources(analysis: Analysis) -> dict[Path, str]:
    """Return the new source of each module that changes by what the tables of an analysis say, by its path."""
    facts, found = analysis.facts, {}
    for module in facts.symbols.index.iter_modules():
        transformer = ModuleTransformer(analysis, facts.manifest, facts.config, module, [CoreRewrites, CeleryTasks])
        source = transformer.rewrite()
        if source != module.code:
            compile(source, module.name, "exec", dont_inherit=True)
            found[module.path] = source
    return found


def copy_converted(analysis: Analysis, directory: Path) -> Path:
    """Write the converted project below a directory, and return its root."""
    root = analysis.facts.config.root
    target = Path(shutil.copytree(root, directory / root.name))
    for path, source in converted_sources(analysis).items():
        (target / path.resolve().relative_to(root.resolve())).write_text(source, encoding="utf-8")
    return target


def convert_analysed(path: Path) -> tuple[ConvertResult, Analysis]:
    """Convert the project at ``path``, and return its analysis as well: the last one, before ``purity`` adds to it."""
    found: list[Analysis] = []
    config, complete = Config.load(path), purity.with_pure_dependencies

    def keep(analysis: Analysis, config: Config) -> tuple[Analysis, list[Entry]]:
        found.append(analysis)
        return complete(analysis, config)

    with patch.object(purity, "with_pure_dependencies", keep):
        result = convert(path, config, Manifest.load(overlays=config.manifest_overlays))
    return result, found[-1]


def assert_nothing_left(analysis: Analysis) -> None:
    """Assert that the conversion of a converted project changes nothing, and says again what is still to be done."""
    with tempfile.TemporaryDirectory() as directory:
        last, second = convert_analysed(copy_converted(analysis, Path(directory)))
        left = edits(second)
    assert left == {}, left
    check_nothing_is_forgotten(analysis, second, last)


AWAITS = matchers.Await() | matchers.With(asynchronous=matchers.Asynchronous())
"""What shows that a function had to become a coroutine."""
ASKING_FOR_EDITS = frozenset({"CV020", "CV022", "CV030", "CV031", "CV034", "CV054"})
"""The codes of what the analysis leaves to be edited."""
OF_GIVEN = frozenset({findings.OF_HANDLER, findings.LISTENED_ASYNC, findings.LISTENED_BOTH, findings.UNTYPED})
"""The reasons that are about an object which other code gives."""


def is_settled(item: Blocked, first: Analysis, second: Analysis) -> bool:
    """
    Tell whether what a first run asks to edit has no entry in a second one.

    - An engine that both sides share and that is only named or handed on, also to a function that awaits nothing on it,
      or a session that such code only makes: what is done with them is wrong.
    - A function that nothing in sight calls, where a test names it, which shows by itself that nothing awaits it, or
      where the function around it gives it back.
    - A function that was converted and awaits nothing: its code does not show that it was no coroutine before.
    - A function of a test under a decorator that is not known: the test shows by itself what that does.
    - A function that the framework calls as well, and that a split task gives away: what is a function like others by
      then may register it.
    - A function that a dependency gives the session: it is an async one by then, and right for a coroutine function.
    - An engine or a session factory that a function of a loaded module gets: right code gives it an async one too.
    """
    facts = first.facts
    if (
        item.target in first.to_async
        and matchers.findall(second.facts.symbols.functions[names_after(first)(item.target)].node, AWAITS) == []
    ):
        return True
    is_of_test = item.target in facts.symbols.functions and facts.is_test_code(item.target)
    is_given_back = item.target.startswith(f"{item.holder}.<locals>.")
    is_of_task = item.target in facts.roots.async_roots and facts.is_in_split_task(item.holder)
    is_alone = item.reason == findings.IN_TABLE and (is_of_test or is_given_back or is_of_task)
    is_decorated = is_of_test and item.reason == findings.UNDER_DECORATOR
    is_passed = item.reason in {findings.PASSES_ASYNC, findings.PASSES_ASYNC_ONE}
    is_injected = is_passed and item.target in facts.asynchronous and facts.is_injected(item.holder)
    is_handed_on = item.reason == findings.PASSES_ASYNC and item.target not in facts.reaching
    is_shared = item.reason == findings.SHARED or is_handed_on or is_injected
    is_for_loaded = item.reason in {findings.LOADED.format(kind) for kind in KEPT.values()}
    return is_alone or is_decorated or is_shared or is_for_loaded or item.target == SESSIONMAKER


def is_compared_by_place(one: Entry) -> bool:
    """
    Tell whether a second run has an entry with the same code in the same file for an edit of the first one.

    These are the edits in the tests that the reports make, and not the analysis. An override of a fixture of kwik
    (``CV081``) is one to look at once it is converted: what the conversion made of it may be right.
    """
    return (one.severity, one.family) == ("edit", "test") and one.code not in {*ASKING_FOR_EDITS, "CV081"}


def names_after(first: Analysis) -> Callable[[str], str]:
    """Return what gives the name that a function has after a conversion: the body of a split task has a new one."""
    bodies = split_tasks(first)

    def now(name: str) -> str:
        task, *inner = name.split(".<locals>.", 1)
        return ".<locals>.".join([bodies.get(task, task), *inner])

    return now


def check_nothing_is_forgotten(
    first: Analysis,
    second: Analysis,
    last: ConvertResult,
    *,
    without: Collection[str] = (),
    before: ConvertResult | None = None,
) -> None:
    """
    Assert that a second run names again what the first one left to be edited, when nothing was corrected in between.

    Each such place has an entry of any code, which names the function that is called there, the code around it or one
    that leads to that. ``is_settled`` has the exceptions, besides the functions ``without``: those that gave something
    to await before the first run, which what gets it awaits as it did. Nor is it known in a second run what a function
    that nothing calls gets by an alias, as ``Db = Annotated[Session, Depends(get_db)]``, which keeps its class. And of
    code that nothing async leads to, a first run may take the session that it is given for the one that it makes.

    With ``before``, the result of the first run, what a report of that run found to be right does not count: it has no
    entry there, as a lambda that gives a coroutine in the place of another one.
    """
    now, callers = names_after(first), dict[str, list[str]]()
    for caller, callees in second.facts.calls_that(lambda _: True).items():
        for callee in callees:
            callers.setdefault(callee, []).append(caller)
    for call in second.facts.uses.handed:  # a ``partial`` in a variable, for example
        callers.setdefault(call.edge.callee, []).append(call.edge.caller)
    by_alias = {
        info.name
        for info in second.facts.symbols.function_of.values()
        if any(one.type in RETYPED and one.annotation not in RETYPED for one in info.parameters)
    } - second.in_event_loop
    named = {name for entry in last.entries for name in re.findall(r"`([^`]+)`", entry.message)}
    # A class that a plain ``with`` enters has one entry for both of its methods, which begins with its name.
    entered = {entry.message.split("`")[1] for entry in last.entries if entry.code == "CV030"}
    named |= {f"{name}{end}" for name in entered for end in PLAIN_WITH}
    # One that makes a sync session has one that speaks for the functions which enter it: they change once it has.
    managers = {item.holder for item in second.blocked if item.reason == findings.MANAGES and item.cause is None}
    named |= {caller for name in managers & named for caller in callers.get(name, ())}
    # The entry of a listener that something of kwik takes the place of speaks for all that the listener does.
    heard = second.listeners.replaced.functions if any(entry.code == "CV072" for entry in last.entries) else set()
    modules = first.facts.symbols.index.modules
    said = None if before is None else {(entry.path, entry.line, entry.code) for entry in before.entries}
    for item in first.blocked:
        # A call in sight of what is found by a name that is made when it runs has an entry until something awaits it.
        is_called = item.reason == findings.BY_NAME and second.facts.read_by_name.calls_of(now(item.target))
        is_open = (item.code in ASKING_FOR_EDITS or is_called) and item.cause is None and item.target not in without
        place = modules[item.site.module].path, item.site.line, item.code
        is_said = item.entry is not None or said is None or place in said
        if is_open and is_said and not is_settled(item, first, second):
            holder = now(item.holder)
            outer = holder.partition(".<locals>.")[0]
            # What is in a function that has to be split goes with it.
            split = holder if item.code != "CV020" else outer
            own = {item.target} & first.facts.symbols.functions.keys() | {*second.facts.families.of(split)}
            leading = nearest({holder: ""}, callers).keys()
            around = {*leading, outer}
            is_unknown = not by_alias.isdisjoint(around)
            if item.reason in OF_GIVEN and not is_unknown:
                makers = nearest(dict.fromkeys({*around, f"{holder.rpartition('.')[0]}.__init__"}, ""), callers)
                is_unknown = first.in_event_loop.isdisjoint(makers)
            assert is_unknown or not (named | heard).isdisjoint(own | leading), item
    if before is not None:
        left = Counter((one.path, one.code) for one in before.entries if is_compared_by_place(one))
        left.subtract((one.path, one.code) for one in last.entries)
        assert max(left.values(), default=0) <= 0, left


def text_at(analysis: Analysis, site: CallSite) -> str:
    """Return the code at a place, which is on one line."""
    code = analysis.facts.symbols.index.modules[site.module].wrapper.module.code
    return code.splitlines()[site.line - 1][site.column : site.end_column]


def awaited(analysis: Analysis) -> list[str]:
    """Return the code of the calls that get an ``await``."""
    return [text_at(analysis, site) for site in analysis.await_sites]


def blocked(analysis: Analysis) -> list[tuple[str, str | None]]:
    """Return the code of what is not awaited, each with the code of its finding."""
    return [(text_at(analysis, item.site), item.code) for item in analysis.blocked]


def codes(analysis: Analysis) -> list[str]:
    """Return the codes of the entries."""
    return [entry.code for entry in analysis.entries]


def names(analysis: Analysis) -> set[str]:
    """Return the converted functions, without the module they are in."""
    return {name.split(".", 2)[2] for name in analysis.to_async}


@dataclass(frozen=True)
class Project:
    """A converted project: the text of its files, changed or not, and the entries of the first run."""

    files: dict[str, str]
    entries: list[Entry]
    result: ConvertResult

    @property
    def codes(self) -> list[str]:
        """Return the codes of the entries."""
        return [entry.code for entry in self.entries]


def convert_files(tmp_path: Path, files: dict[str, str]) -> Project:
    """
    Write ``files``, whose module ``app.m`` is async, and convert them, as the command would.

    The result is written back and converted again, which must change nothing, and which gives no code that the first
    run did not. A coroutine that goes out of sight, or that code which cannot await calls, has another one then, since
    it is one before the conversion; and what nothing in sight calls may be right by then, and is a question. What is
    left of an entry that says several things of a fixture has one of its own.
    """
    write_files(tmp_path, {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n'} | files)
    result, first = convert_analysed(tmp_path)
    for path, source in result.sources.items():
        path.write_bytes(source.encode(result.encodings[path]))
    assert not any("was not converted" in entry.message for entry in result.entries)
    again, second = convert_analysed(tmp_path)
    assert again.sources == {}
    check_nothing_is_forgotten(first, second, again, before=result)
    codes = {entry.code for entry in result.entries}
    codes |= {"CV010"} if codes & {"CV011", "CV022", "CV030", "CV034", "CV051", "CV054"} else set()
    codes |= {"CV011"} if "CV022" in codes else set()
    codes |= {"CV083"} if any("kwik_schema" in (entry.fix or "") for entry in result.entries) else set()
    assert {entry.code for entry in again.entries} <= codes
    texts = {tmp_path / name: text for name, text in files.items() if name.endswith(".py")} | result.sources
    return Project(
        {path.relative_to(tmp_path).as_posix(): text for path, text in texts.items()}, result.entries, result
    )


def convert_module(tmp_path: Path, source: str, **files: str) -> str:
    """Return the new source of ``app.m``, which has no imports but its own, in a project with other modules."""
    others = {f"src/app/{name}.py": text for name, text in files.items()}
    return convert_files(tmp_path, {"src/app/m.py": source} | others).files["src/app/m.py"]


# -- what a converted module runs with -------------------------------------------------------------------------


class AsyncStandIn:
    """What a factory of kwik 2.0 gives: a session that is awaited and entered as an async one, and keeps a log."""

    def __init__(self, *_: object, **__: object) -> None:
        """Start without any call."""
        self.log: list[str] = []

    async def commit(self) -> None:
        """Note the call."""
        self.log.append("commit")

    async def __aenter__(self) -> Self:
        """Give the session."""
        self.log.append("enter")
        return self

    async def __aexit__(self, *_: object) -> None:
        """Note the end."""
        self.log.append("exit")


class SyncStandIn:
    """What a factory of kwik 1.x gives."""

    def __init__(self, *_: object, **__: object) -> None:
        """Take anything."""

    def commit(self) -> None:
        """Do nothing."""

    def __enter__(self) -> Self:
        """Give the session."""
        return self

    def __exit__(self, *_: object) -> None:
        """Do nothing."""


class _StandIn(ModuleType):
    """A module that has every name: sessions for those that start with ``create``, a class for the others."""

    __path__: tuple[str, ...] = ()

    def __getattr__(self, name: str) -> object:
        """Make a name the first time that it is read."""
        if name.startswith("__"):
            raise AttributeError(name)
        made = AsyncStandIn if name.startswith("create_async") else SyncStandIn
        value = made if name.startswith("create_") else type(name, (), {"__init__": lambda *_, **__: None})
        setattr(self, name, value)
        return value


STAND_INS = (
    *("kwik", "kwik.crud", "kwik.database", "kwik.dependencies", "kwik.new", "kwik.old"),
    *("sqlalchemy.ext.asyncio", "vendor"),
)
"""The last but one needs a library that the tool has no use for."""


@contextmanager
def imported(root: Path, name: str = "app.m") -> Iterator[ModuleType]:
    """Import a module of the project at ``root`` as Python does, with stand-ins for kwik and others while it runs."""
    stand_ins = {one: _StandIn(one) for one in STAND_INS}
    for one, module in stand_ins.items():
        package, _, last = one.rpartition(".")
        if package in stand_ins:
            setattr(stand_ins[package], last, module)
    with patch.dict(sys.modules, stand_ins), patch.object(sys, "path", [str(root / "src"), *sys.path]):
        importlib.invalidate_caches()
        yield importlib.import_module(name)
