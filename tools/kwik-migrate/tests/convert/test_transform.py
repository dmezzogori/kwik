"""Tests for the pass that rewrites a module, its hooks, and the pipeline around it."""

import sys
from pathlib import Path
from typing import ClassVar

import libcst
import pytest
from kwik_migrate.convert import pipeline
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert
from kwik_migrate.convert.rewrite_core import CoreRewrites
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.transform import FileStats, Hook, ModuleTransformer
from kwik_migrate.report import Entry

from .conftest import analyse_, project, symbol_row, write_files
from .snippets import convert_files, convert_module, imported

USERS = "from kwik.crud import crud_users\n"
CALL = "crud_users.get(entity_id=1, context=ctx)"
LOAD = f"def load(ctx):\n    return {CALL}\n"
LOADED = f"async def load(ctx):\n    return await {CALL}\n"
ROOTS = '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n'
CORRECT_IT = (
    "other files expect the converted version of this one: correct it, restore the other files, and convert the "
    "project again"
)


def rewritten(tmp_path: Path, source: str, *hooks: type[Hook]) -> tuple[str, ModuleTransformer]:
    """Rewrite ``app.m`` with the given hooks."""
    symbols = project(tmp_path, {"src/app/m.py": source, "pyproject.toml": ROOTS})
    analysis = analyse_(tmp_path, symbols)
    module = symbols.index.modules["app.m"]
    transformer = ModuleTransformer(analysis, symbols.manifest, Config.load(tmp_path), module, hooks)
    return transformer.rewrite(), transformer


# -- hooks -----------------------------------------------------------------------------------------------------


class _Sleeps(Hook):
    """Awaits another function in the place of ``pause()``, and reports it."""

    seen = ""
    """The function around the last call."""

    def visit_Call(self, _: libcst.Call) -> None:  # noqa: N802
        """Note where it is."""
        owner = self.context.owner
        self.seen = owner.name if isinstance(owner, FunctionInfo) else ""

    def leave_Call(self, original: libcst.Call, updated: libcst.Call) -> libcst.BaseExpression:  # noqa: N802
        """Import the name and report the call."""
        if not isinstance(original.func, libcst.Name) or original.func.value != "pause":
            return updated
        self.context.report("CV070", original, f"in {self.seen}, below {len(self.context.parents)}", "fix it")
        name = self.context.imports.name_for("anyio.sleep", self.context.scope)
        return libcst.Await(updated.with_changes(func=libcst.Name(name)))


class _Negates(Hook):
    """Changes what the hooks before it leave, and takes out ``pass``."""

    def leave_Call(self, _: libcst.Call, updated: libcst.BaseExpression) -> libcst.BaseExpression:  # noqa: N802
        """Put ``not`` before what the hook before has made of a call."""
        return libcst.UnaryOperation(libcst.Not(), updated) if isinstance(updated, libcst.Await) else updated

    def leave_SimpleStatementLine(  # noqa: N802
        self, _: libcst.SimpleStatementLine, updated: libcst.SimpleStatementLine
    ) -> libcst.SimpleStatementLine | libcst.RemovalSentinel:
        """Remove a line."""
        return libcst.RemoveFromParent() if isinstance(updated.body[0], libcst.Pass) else updated


class _AfterRemoval(Hook):
    """Fails when it gets what another hook has removed."""

    def leave_SimpleStatementLine(  # noqa: N802
        self, original: libcst.SimpleStatementLine, updated: libcst.SimpleStatementLine
    ) -> libcst.SimpleStatementLine:
        """Get what is left alone."""
        assert not isinstance(original.body[0], libcst.Pass)
        return updated


def test_hooks(tmp_path: Path) -> None:
    """Each gets the original node, and the node as the hook before it has left it; one can import and report."""
    method = "class A:\n    async def f(self):\n        x = pause(1)\n        pass\n"
    source = f"{USERS}from vendor import pause\n{method}{LOAD}"
    changed, transformer = rewritten(tmp_path, source, CoreRewrites, _Sleeps, _Negates, _AfterRemoval)
    assert changed == (
        f"{USERS}from anyio import sleep\nclass A:\n    async def f(self):\n        x = not await sleep(1)\n"
        f"async def load(ctx):\n    return not await {CALL}\n"
    )
    [entry] = transformer.context.entries
    assert (entry.path, entry.line, entry.code) == (tmp_path / "src/app/m.py", 5, "CV070")
    assert (entry.message, entry.fix) == ("in app.m.A.f, below 7", "fix it")
    assert (entry.severity, entry.family) == ("edit", "blocking")


class _AwaitsAgain(Hook):
    """Asks for an ``await`` wherever there is a call, whatever the hooks before have made of it."""

    def leave_Call(self, original: libcst.Call, updated: libcst.BaseExpression) -> libcst.BaseExpression:  # noqa: N802
        """Await a call."""
        return self.context.awaited(original, updated)


def test_an_await_that_is_there(tmp_path: Path) -> None:
    """A call that an earlier hook awaits gets no second one, and counts once."""
    source = f"{USERS}def load(ctx):\n    return {CALL}.name\n"
    changed, transformer = rewritten(tmp_path, source, CoreRewrites, _AwaitsAgain)
    assert changed == f"{USERS}async def load(ctx):\n    return (await {CALL}).name\n"
    assert transformer.stats == FileStats(functions_converted=1, awaits_inserted=1)


@pytest.mark.parametrize(("value", "expected"), [("other", "await other"), ("a or b", "await (a or b)")])
def test_another_value_for_an_await_that_is_there(tmp_path: Path, value: str, expected: str) -> None:
    """It takes the place of the call, and the parentheses around the ``await`` stay."""

    class Replaces(Hook):
        def leave_Call(self, original: libcst.Call, updated: libcst.BaseExpression) -> libcst.BaseExpression:  # noqa: N802
            return self.context.awaited(original, updated, libcst.parse_expression(value))

    source = f"{USERS}def load(ctx):\n    return {CALL}.name\n"
    changed, transformer = rewritten(tmp_path, source, CoreRewrites, Replaces)
    assert changed == f"async def load(ctx):\n    return ({expected}).name\n"
    assert transformer.stats == FileStats(functions_converted=1, awaits_inserted=1)


class _Enters(Hook):
    """Enters what ``pool()`` gives with ``async with``, which no table of the analysis asks for."""

    def visit_With(self, node: libcst.With) -> None:  # noqa: N802
        """Name the items before the core sorts them out."""
        for item in node.items:
            if isinstance(item.item, libcst.Call) and getattr(item.item.func, "value", "") == "pool":
                self.context.enter(item)


ENTERED = [
    ("with pool() as p:\n        p", "async with pool() as p:\n        p"),
    (
        "with lock(), pool() as p, lock(p):\n        p",
        "with lock():\n        async with pool() as p:\n            with lock(p):\n                p",
    ),
    (
        "with session_scope(session=1) as s, pool(s) as p, lock(p):\n        p",
        "async with async_session_scope(session=1) as s, pool(s) as p:\n        with lock(p):\n            p",
    ),
]


@pytest.mark.parametrize("hooks", [(CoreRewrites, _Enters), (_Enters, CoreRewrites)])
@pytest.mark.parametrize(("block", "expected"), ENTERED)
def test_an_item_that_a_hook_enters(tmp_path: Path, block: str, expected: str, hooks: tuple[type[Hook], ...]) -> None:
    """The statement is split and ordered as for the items that the analysis knows."""
    header = "from kwik.database import session_scope\nfrom vendor import lock, pool\n"
    changed, _ = rewritten(tmp_path, f"{header}async def f():\n    {block}\n", *hooks)
    assert changed.partition("async def f():\n    ")[2] == f"{expected}\n"
    compile(changed, "m", "exec")


class _EntersLate(_Enters):
    """Asks for it when the statement is left."""

    def visit_With(self, node: libcst.With) -> None:  # noqa: N802
        """Do nothing yet."""

    def leave_With(self, original: libcst.With, updated: libcst.With) -> libcst.With:  # noqa: N802
        """Name the items."""
        super().visit_With(original)
        return updated


def test_an_item_that_a_hook_enters_too_late(tmp_path: Path) -> None:
    """Once the core has sorted the items out, the error says where to ask; a hook before the core is in time."""
    source = "from vendor import pool\nasync def f():\n    with pool():\n        pass\n"
    with pytest.raises(RuntimeError, match=r"app\.m, line 3.*`visit_With`"):
        rewritten(tmp_path, source, CoreRewrites, _EntersLate)
    assert "async with pool()" in rewritten(tmp_path, source, _EntersLate, CoreRewrites)[0]


class _Removes(Hook):
    """Takes the argument ``gone`` and the item ``gone`` away in the way that the other hooks cannot follow."""

    def leave_Arg(self, original: libcst.Arg, updated: libcst.Arg) -> libcst.Arg | libcst.RemovalSentinel:  # noqa: N802
        """Remove an argument."""
        is_gone = isinstance(original.value, libcst.Name) and original.value.value == "gone"
        return libcst.RemoveFromParent() if is_gone else updated

    def leave_WithItem(  # noqa: N802
        self, original: libcst.WithItem, updated: libcst.WithItem
    ) -> libcst.WithItem | libcst.FlattenSentinel[libcst.WithItem]:
        """Put two items in the place of one."""
        is_gone = isinstance(original.item, libcst.Name) and original.item.value == "gone"
        return libcst.FlattenSentinel([updated, updated]) if is_gone else updated


@pytest.mark.parametrize(("line", "name"), [("f(1, gone)", "leave_Arg"), ("with a, gone: pass", "leave_WithItem")])
def test_what_a_hook_cannot_take_away(tmp_path: Path, line: str, name: str) -> None:
    """The core finds arguments and items by their positions: the error names the hook and the place."""
    with pytest.raises(TypeError, match=rf"_Removes\.{name}.*app\.m, line 2"):
        rewritten(tmp_path, f"x = 1\n{line}\n", CoreRewrites, _Removes)


class _Places(Hook):
    """Notes the function around each call, and removes an import."""

    seen: ClassVar[list[str]] = []

    def visit_Call(self, _: libcst.Call) -> None:  # noqa: N802
        """Note where it is."""
        owner = self.context.owner
        assert owner is None or self.context.scope is owner.scope
        self.seen.append("" if owner is None else owner.name)

    def leave_ImportFrom(self, _: libcst.ImportFrom, __: libcst.ImportFrom) -> libcst.RemovalSentinel:  # noqa: N802
        """Remove a statement that nothing else changes any more."""
        return libcst.RemoveFromParent()


def test_where_a_hook_is(tmp_path: Path) -> None:
    """A decorator and a default belong to what is around the function, and a name without its import gets one."""
    source = (
        "from kwik.database import create_session\n@deco(1)\ndef f(x=g(1)):\n    create_session(1).commit()\n"
        "class A(h(1)):\n    y = i(1)\n"
    )
    _Places.seen.clear()
    changed, _ = rewritten(tmp_path, source, CoreRewrites, _Places)
    assert sorted(_Places.seen) == ["", "", "", "app.m.A", "app.m.f", "app.m.f"]
    assert changed.startswith("from kwik.database import create_async_session\n@deco(1)\nasync def f(")


def test_without_a_change(tmp_path: Path) -> None:
    """The source is the same text."""
    source = "import os\n\n\ndef f(x):\n\treturn (x)   # odd\n"
    changed, transformer = rewritten(tmp_path, source, CoreRewrites)
    assert (changed, transformer.stats) == (source, FileStats(0, 0))


# -- the pipeline ----------------------------------------------------------------------------------------------


def test_what_a_conversion_gives(tmp_path: Path) -> None:
    """The new sources, all entries in the order of a report, and what was done in each file."""
    done = convert_files(
        tmp_path,
        {
            "src/app/m.py": f"{USERS}{LOAD}def g(ctx):\n    return load(ctx), {CALL}, crud_users.has_roles(user=1)\n",
            "src/app/broken.py": "def f(:\n",
            "src/app/plain.py": "x = 1\n",
            "tests/test_m.py": "from app.m import load\ndef test_load():\n    assert load(1)\n",
        },
    )
    root = tmp_path.resolve()
    names = [path.relative_to(root).as_posix() for path in done.result.sources]
    assert names == ["src/app/m.py", "tests/test_m.py"]
    assert {path.name: stats for path, stats in done.result.stats.items()} == {
        "m.py": FileStats(functions_converted=2, awaits_inserted=4),
        "test_m.py": FileStats(functions_converted=1, awaits_inserted=1),
    }
    assert [(entry.code, entry.path.name) for entry in done.entries] == [("PARSE", "broken.py"), ("CV023", "m.py")]
    assert (done.entries[0].severity, done.entries[0].fix) == ("edit", CORRECT_IT)
    assert "async def test_load():\n    assert await load(1)\n" in done.files["tests/test_m.py"]


LONG = {
    "elif": "def size(n):\n    if n:\n        return 0\n" + "    elif made():\n        return 1\n" * 400,
    "text": "TEXT = (\n" + "    'a'\n" * 1500 + ")\n",
    "calls": f"def read(q):\n    return q{'.where(1)' * 400}\n",
}
"""Code of which LibCST makes a tree that is as deep as it is long."""


@pytest.mark.parametrize("shape", LONG)
def test_a_file_whose_tree_is_too_deep(tmp_path: Path, shape: str) -> None:
    """It has an entry, and the others are converted, also those that are nearly as deep."""
    load = "from kwik.crud import crud_users\ndef load():\n    return crud_users.get(entity_id=1, context=None)\n"
    files = {"src/app/long.py": LONG[shape], "src/app/m.py": load, "src/app/n.py": f"{load}ALL = {'1 + ' * 270}1\n"}
    write_files(tmp_path, files)
    done = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    assert sorted(path.name for path in done.sources) == ["m.py", "n.py"]
    [entry] = done.entries
    assert (entry.code, entry.path.name, entry.severity, entry.fix) == ("PARSE", "long.py", "edit", CORRECT_IT)
    assert "too deep" in entry.message


def test_a_recursion_that_no_file_explains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It is an error of the tool, and none of the files is left out for it."""
    write_files(tmp_path, {"src/app/m.py": "x = 1\n"})
    monkeypatch.setattr(pipeline, "analyse", lambda *_: (_ for _ in ()).throw(RecursionError))
    with pytest.raises(RecursionError):
        convert(tmp_path, Config.load(tmp_path), Manifest.load())


@pytest.mark.usefixtures("reports_may_fail")
@pytest.mark.parametrize("is_for_file", [True, False])
def test_a_report_that_a_deep_tree_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, is_for_file: bool) -> None:
    """The file is left out, as when the analysis cannot read it; what still fails then is an error of the report."""

    def report(analysis: Analysis, _: Config) -> list[Entry]:
        if is_for_file and "app.n" not in analysis.facts.symbols.index.modules:
            return []
        raise RecursionError

    load = "from kwik.crud import crud_users\ndef load():\n    return crud_users.get(entity_id=1, context=None)\n"
    write_files(tmp_path, {"src/app/m.py": load, "src/app/n.py": f"{load}ALL = {'1 + ' * 270}1\n"})
    monkeypatch.setattr(pipeline, "REPORTS", (report,))
    done = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    assert [path.name for path in done.sources] == ["m.py"]
    assert [entry.code for entry in done.entries] == [*["REPORT"] * (not is_for_file), "PARSE"]


def test_the_reports_get_what_is_converted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A module of reports is one function, and its entries go with the others."""
    page = "from fastapi import Depends\ndef page():\n    return 1\ndef g(x=Depends(page)): ...\n"
    root = tmp_path
    project(root, {"src/app/m.py": page})
    seen = []
    monkeypatch.setattr(pipeline, "REPORTS", (lambda analysis, config: seen.append((analysis.to_async, config)) or [],))
    config = Config.load(root)
    convert(root, config, Manifest.load())
    assert seen == [(frozenset({"app.m.page"}), config)]


@pytest.mark.usefixtures("reports_may_fail")
def test_a_report_that_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It costs its own entries, and the list says that these are missing: all else is as without the error."""

    def report(*_: object) -> list[Entry]:
        msg = "no\nway"
        raise RuntimeError(msg)

    source = (
        f"import time\n{USERS}{LOAD}def g(ctx):\n    time.sleep(1)\n    return crud_users.has_roles(user=load(ctx))\n"
    )
    whole = convert_files(tmp_path / "whole", {"src/app/m.py": source})
    assert whole.codes == ["CV070", "CV023"]
    of_calls = "CV010, CV011, CV022, CV030, CV034 and CV035"
    for name, codes in (("report_blocking", "CV070 and CV071"), ("report_calls", of_calls)):
        failing = getattr(pipeline, name)
        report.__module__ = failing.__name__
        monkeypatch.setitem(pipeline.CODES_OF, report, pipeline.CODES_OF[failing.report])
        reports = tuple(report if one is failing.report else one for one in pipeline.REPORTS)
        with monkeypatch.context() as patched:
            patched.setattr(pipeline, "REPORTS", reports)
            result = convert_files(tmp_path / name, {"src/app/m.py": source})
        assert result.files["src/app/m.py"] == whole.files["src/app/m.py"]
        [missing] = [entry for entry in result.entries if entry.code == "REPORT"]
        assert (missing.path, missing.severity) == (tmp_path / name, "edit")
        lacks = f"this list is not complete: it lacks all {codes}"
        assert missing.message == f"{lacks}, since `{name}` failed with RuntimeError: no way"
        left = [code for code in whole.codes if code not in codes]
        assert [entry.code for entry in result.entries if entry is not missing] == left


@pytest.mark.usefixtures("reports_may_fail")
def test_a_report_that_fails_for_a_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The message has the code that the error is about, and not its tree."""

    def report(*_: object) -> list[Entry]:
        raise KeyError(libcst.parse_expression("session.expire(\n    book)"))

    monkeypatch.setattr(pipeline, "REPORTS", (report,))
    [entry] = convert_files(tmp_path, {"src/app/m.py": LOAD}).entries
    assert entry.message.endswith(" failed with KeyError: Call `session.expire( book)`")


def test_every_report_has_its_codes() -> None:
    """What is missing after an error is named by them."""
    assert list(pipeline.CODES_OF) == list(pipeline.REPORTS)


@pytest.mark.parametrize("names", [("m.py",), ("src/m.py", "src/tests/test_m.py")])
def test_where_the_code_is(tmp_path: Path, names: tuple[str, ...]) -> None:
    """In ``src``, or below the root without it; the tests may be inside either, and count once."""
    tests = "tests_path = 'src/tests'\n" if len(names) > 1 else ""
    done = convert_files(
        tmp_path, dict.fromkeys(names, f"{USERS}{LOAD}") | {"pyproject.toml": f"[tool.kwik-migrate]\n{tests}"}
    )
    assert [done.files[name] for name in names] == [f"{USERS}{LOADED}"] * len(names)
    assert done.codes == []


ENCODINGS = [
    ("latin-1", "# coding: latin-1\n", b""),
    ("cp1252", "# coding: cp1252\n", b""),
    ("utf-8", "", b"\xef\xbb\xbf"),
]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(("encoding", "header", "mark"), ENCODINGS)
def test_bytes(tmp_path: Path, encoding: str, header: str, mark: bytes, newline: str) -> None:
    """The encoding and the ends of the lines are those of the file, also in what is new."""
    source = (
        f"{header}{USERS}from sqlalchemy.orm import Session\n"
        "def f(ctx, s: Session):\n    # più\n    s.commit()\n    with s, open('é') as g:\n        pass\n"
    )
    path = tmp_path / "src/app/m.py"
    project(tmp_path, {"src/app/m.py": "", "pyproject.toml": ROOTS})
    path.write_bytes(mark + source.replace("\n", newline).encode(encoding))
    config = Config.load(tmp_path)
    result = convert(tmp_path, config, Manifest.load())
    changed = (
        f"{header}{USERS}from sqlalchemy.ext.asyncio import AsyncSession\n"
        "async def f(ctx, s: AsyncSession):\n    # più\n    await s.commit()\n    async with s:\n"
        "        with open('é') as g:\n            pass\n"
    )
    done = result.sources[path].encode(result.encodings[path])
    assert done == mark + changed.replace("\n", newline).encode(encoding)


class _Breaks(Hook):
    """Gives what LibCST or Python cannot read, or fails, in the module that says so."""

    def leave_Name(self, original: libcst.Name, updated: libcst.Name) -> libcst.BaseExpression:  # noqa: N802
        """Break a name."""
        match original.value:
            case "invalid":
                return libcst.BinaryOperation(updated, libcst.In(), updated, lpar=[libcst.LeftParen()])
            case "unreadable":
                return libcst.SimpleString("'a'b'")
            case "misplaced":
                return libcst.Await(updated)
            case "failing":
                message = "no such\nname"
                raise LookupError(message)
        return updated


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("invalid", "CSTValidationError: Cannot have left paren without right paren"),
        ("unreadable", "SyntaxError: unterminated string literal"),
        ("misplaced", "SyntaxError: 'await' outside function, in the line `await sleep()`"),
        ("failing", "LookupError: no such name"),
    ],
)
def test_a_file_that_cannot_be_converted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, reason: str
) -> None:
    """It stays as it is and has one entry, also when it had others from the hooks; the other files are converted."""
    monkeypatch.setattr(pipeline, "HOOKS", (CoreRewrites, _Sleeps, _Breaks))
    page = "from fastapi import Depends\ndef page():\n    return 1\ndef g(x=Depends(page)): ...\n"
    broken = f"{USERS}from vendor import pause\npause()\n{LOAD}{page}{name}\n"
    files = {"src/app/m.py": f"{USERS}{LOAD}", "src/app/a.py": broken, "src/app/z.py": f"{USERS}{LOAD}"}
    write_files(tmp_path, files | {"pyproject.toml": ROOTS})
    result = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    assert [path.name for path in result.sources] == [path.name for path in result.stats] == ["m.py", "z.py"]
    [entry] = [entry for entry in result.entries if entry.path.name == "a.py"]
    assert (entry.code, entry.line, entry.severity, entry.fix) == ("PARSE", 1, "edit", CORRECT_IT)
    assert entry.message.startswith("the file was not converted: ")
    assert reason in entry.message
    assert "\n" not in entry.message


LATER = "def g():\n    try: ...\n    except ValueError, TypeError: ...\n"
"""Python reads this from 3.14 on, and LibCST always."""


@pytest.mark.skipif(sys.version_info >= (3, 14), reason="this Python reads it")
def test_a_file_for_a_later_python(tmp_path: Path) -> None:
    """Nothing in it is to correct: the entry names the Python that the tool runs on, and how to take another one."""
    write_files(tmp_path, {"src/app/m.py": f"{USERS}{LOAD}{LATER}", "src/app/z.py": LATER, "pyproject.toml": ROOTS})
    result = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    [entry] = result.entries
    assert (result.sources, entry.code, entry.path.name, entry.severity) == ({}, "PARSE", "m.py", "edit")
    here = f"Python {sys.version_info.major}.{sys.version_info.minor}"
    assert entry.message == (
        f"the file was not converted: the tool runs on {here}, which cannot read it: multiple exception types must be "
        "parenthesized, in the line `except ValueError, TypeError: ...`"
    )
    assert entry.fix == (
        "other files expect the converted version of this one: restore them, and convert the project again on the "
        "Python that it is written for, as with `UV_PYTHON=3.14 kwik-migrate`"
    )


def test_a_mistake_in_a_file_is_one_for_every_python(tmp_path: Path) -> None:
    """What Python reads, and refuses for its meaning, is to be corrected."""
    write_files(tmp_path, {"src/app/m.py": f"{USERS}{LOAD}return 1\n", "pyproject.toml": ROOTS})
    [entry] = convert(tmp_path, Config.load(tmp_path), Manifest.load()).entries
    assert "SyntaxError: 'return' outside function, in the line `return 1`" in entry.message
    assert entry.fix == CORRECT_IT


@pytest.mark.parametrize(
    "lost", [b"def g():\n    pass\n   # odd\n\x0cy = 1\n", b"y = 1\r"], ids=["a comment", "the last end of a line"]
)
@pytest.mark.parametrize("newline", [b"\n", b"\r"])
def test_a_file_that_does_not_come_back_whole(tmp_path: Path, lost: bytes, newline: bytes) -> None:
    """LibCST drops some text: such a file is not written, and has an entry when the conversion would change it."""
    lost = lost.replace(b"\n", newline)
    sources = {"m.py": f"{USERS}{LOAD}".encode().replace(b"\n", newline) + lost, "plain.py": lost}
    project(tmp_path, dict.fromkeys((f"src/app/{name}" for name in sources), "") | {"pyproject.toml": ROOTS})
    for name, source in sources.items():
        (tmp_path / "src/app" / name).write_bytes(source)
    is_whole = {name: libcst.parse_module(source).bytes == source for name, source in sources.items()}
    result = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    assert [path.name for path in result.sources] == ["m.py"] * is_whole["m.py"]
    found = [(entry.code, entry.path.name) for entry in result.entries]
    assert found == [("PARSE", "m.py")] * (not is_whole["m.py"])
    assert is_whole["m.py"] or "gives back" in result.entries[0].message


# -- new names of kwik -----------------------------------------------------------------------------------------

ROWS = (
    symbol_row("kwik.old.make", kind="function", fate="renamed", replacement="kwik.new.build")
    + symbol_row("kwik.old.Thing", kind="class", fate="renamed", replacement="kwik.old.Item", aliases=["kwik.Thing"])
    + symbol_row("kwik.old.Thing.load", kind="method", fate="renamed", replacement="kwik.old.Thing.fetch")
    + symbol_row("kwik.old.start", kind="function", fate="renamed", replacement="kwik.old.trigger")
)
RENAMED = [
    ("from kwik.old import make\nx = make(1)\n", "from kwik.new import build\nx = build(1)\n"),
    (
        "from kwik.old import make as m, other\nx = m(m)\n",
        "from kwik.new import build\nfrom kwik.old import other\nx = build(build)\n",
    ),
    ("import kwik.old\nx = kwik.old.Thing\n", "import kwik.old\nx = kwik.old.Item\n"),
    ("from kwik import Thing\ndef f(x: Thing): ...\n", "from kwik.old import Item\ndef f(x: Item): ...\n"),
    ("from kwik.old import Thing\nThing().load(load=1)\n", "from kwik.old import Item\nItem().fetch(load=1)\n"),
    ("from kwik.old import make\n", "from kwik.new import build as make\n"),
    (
        "from kwik.old import make, Thing\n__all__ = ['make']\nprint(Thing)\n",
        "from kwik.new import build as make\nfrom kwik.old import Item\n__all__ = ['make']\nprint(Item)\n",
    ),
    (
        "from kwik.old import make\ndef build(): ...\nmake()\n",
        "from kwik.new import build as kwik_build\ndef build(): ...\nkwik_build()\n",
    ),
    ("from kwik.old import make\nm = make\nm(1)\n", "from kwik.new import build\nm = build\nm(1)\n"),
    ("from kwik.old import make\nmake(make=1).make\n", "from kwik.new import build\nbuild(make=1).make\n"),
    ("def make(make): ...\nx.make(make=1)\n", "def make(make): ...\nx.make(make=1)\n"),
    # the last name of a statement, whose new one would come after it
    ("from kwik.old import start\nstart(1)\n", "from kwik.old import trigger\ntrigger(1)\n"),
    (
        "from kwik.old import (\n    other,\n    start,  # it\n)\nstart(other)\n",
        "from kwik.old import (\n    other,\n    trigger,  # it\n)\ntrigger(other)\n",
    ),
    (
        "from kwik.old import start\nstart(1)\n__all__ = ['start']\n",
        "from kwik.old import trigger\nfrom kwik.old import trigger as start\ntrigger(1)\n__all__ = ['start']\n",
    ),
]


@pytest.mark.parametrize(("source", "expected"), RENAMED)
def test_a_symbol_with_a_new_name(tmp_path: Path, source: str, expected: str) -> None:
    """It gets it wherever the code reads it; an import that others need keeps the old name for them."""
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nmanifest_overlays = ["extra.toml"]\n',
        "extra.toml": ROWS,
        "src/app/m.py": source,
    }
    assert convert_files(tmp_path, files).files["src/app/m.py"] == expected
    if "start" in source:  # the others read what the stand-ins do not have
        with imported(tmp_path) as module:
            assert module.trigger


# -- parameters added in 2.0 -----------------------------------------------------------------------------------

IMPORT = "from kwik.dependencies import forbid_privilege_escalation"


@pytest.mark.parametrize(
    ("call", "is_reported"),
    [
        ("crud_users.has_permissions(user=1, permissions=2)", True),
        ("crud_users.has_permissions(user=1, permissions=2, **more)", True),
        ("crud_users.has_permissions(user=1, permissions=2, context=ctx)", False),
        ("crud_users.get(entity_id=1)", False),
        ("other.has_permissions(user=1, permissions=2)", False),
        ("Kwik(settings=1)", False),
    ],
)
def test_a_call_without_a_new_parameter(tmp_path: Path, call: str, is_reported: bool) -> None:  # noqa: FBT001
    """It is reported wherever it is, and awaited as well."""
    source = (
        f"from kwik import Kwik\n{USERS}from vendor import more, other\ndef f(ctx):\n    # one\n    return {call}\n"
        "def g():\n    return lambda ctx: crud_users.has_roles(user=1, roles=2)\n"
    )
    done = convert_files(tmp_path, {"src/app/m.py": source})
    found = [entry for entry in done.entries if entry.code == "CV023"]
    assert [entry.line for entry in found] == [6] * is_reported + [8]
    assert {(entry.severity, entry.family) for entry in found} == {("edit", "conversion")}
    assert not is_reported or "`kwik.crud.users._CRUDUsers.has_permissions` takes `context`" in found[0].message
    assert not is_reported or f"return await {call}" in done.files["src/app/m.py"]


def test_a_refresh_route_of_the_application_lacks_the_context(tmp_path: Path) -> None:
    """The call is awaited, and the entry says that it needs the context with which an impersonation is checked."""
    source = (
        "from fastapi import APIRouter, Request\nfrom kwik.auth import refresh_session\n"
        "from kwik.dependencies import AuthSessions, Settings\nrouter = APIRouter()\n"
        '@router.post("/login/refresh")\ndef refresh(request: Request, settings: Settings, store: AuthSessions):\n'
        '    token = request.cookies["refresh_token"]\n'
        "    return refresh_session(refresh_token=token, settings=settings, store=store)\n"
    )
    test = (
        "from kwik.auth import refresh_session\ndef test_a(settings, store):\n"
        "    refresh_session(refresh_token='', settings=settings, store=store)\n"
    )
    done = convert_files(tmp_path, {"src/app/m.py": source, "tests/test_a.py": test})
    found = [entry for entry in done.entries if entry.code == "CV023"]
    assert [(entry.path.name, entry.line, entry.severity) for entry in found] == [
        ("m.py", 8, "edit"),
        ("test_a.py", 3, "edit"),
    ]
    assert "`kwik.auth.service.refresh_session` takes `context`" in found[0].message
    assert "return await refresh_session(refresh_token=token" in done.files["src/app/m.py"]
    fix = (
        "pass `context`: in a route, that of a parameter `context: NoUserContext`, of `kwik.dependencies`, since "
        "nobody is signed in there"
    )
    assert [entry.fix for entry in found] == [fix, f"{fix}, or request the fixture `no_user_context` for it"]


def test_what_to_give_for_a_new_parameter(tmp_path: Path) -> None:
    """A test may have no other call of kwik to look at: it gets a context from a fixture."""
    test = f"{USERS}def test_a(user):\n    crud_users.has_roles(user=user, roles=2)\n"
    done = convert_files(
        tmp_path, {"src/app/m.py": f"{USERS}def f(ctx): crud_users.has_roles(user=1)\n", "tests/test_a.py": test}
    )
    fixes = {entry.path.name: entry.fix for entry in done.entries if entry.code == "CV023"}
    as_others = "pass `context`, as the other calls of kwik in the same code do"
    assert fixes == {"m.py": as_others, "test_a.py": f"{as_others}, or request the fixture `admin_context` for it"}


@pytest.mark.parametrize(("given", "count"), [("", 1), (", context=ctx", 0)])
def test_a_thread_that_calls_without_a_new_parameter(tmp_path: Path, given: str, count: int) -> None:
    """The call takes the place of the thread, so the first run says already what it lacks."""
    calls = f"asyncio.to_thread(crud_users.has_roles, user=1, roles=2{given})"
    partial = f"asyncio.to_thread(partial(crud_users.has_roles, user=1{given}), roles=2)"
    source = f"import asyncio\nfrom functools import partial\n{USERS}async def f(ctx):\n    await {{}}\n"
    for name, call in (("call", calls), ("partial", partial)):
        done = convert_files(tmp_path / name, {"src/app/m.py": source.format(call)})
        assert done.codes == ["CV023"] * count


OVERRIDE = (
    "from kwik.crud.users import _CRUDUsers\nfrom vendor import more\nclass Users(_CRUDUsers):\n"
    "    def has_roles(self, {}):\n        return user\n    def other(self, *, user): ...\nusers = Users()\n"
)


@pytest.mark.parametrize(
    ("parameters", "given", "is_reported"),
    [
        # The override has to take it, and then the call has to give it.
        ("*, user, roles", "user=1, roles=2", True),
        ("*, user, roles, context", "user=1, roles=2", True),
        ("user, roles, context", "1, 2", True),
        ("user, roles, context", "1, 2, ctx", False),
        ("user, roles, context", "*more", False),
        ("*, user, roles, context", "user=1, roles=2, context=ctx", False),
        ("*, user, roles, context=None", "user=1, roles=2", False),
        ("*, user, **others", "user=1, roles=2", False),
    ],
)
def test_a_call_of_an_override_without_a_new_parameter(
    tmp_path: Path, parameters: str, given: str, *, is_reported: bool
) -> None:
    """What takes the place of a method of kwik takes the parameter too, unless a call may leave it out there."""
    call = f"async def f(ctx):\n    users.other(user=1)\n    return users.has_roles({given})\n"
    source = OVERRIDE.format(parameters) + call
    found = [entry for entry in convert_files(tmp_path, {"src/app/m.py": source}).entries if entry.code == "CV023"]
    assert [entry.line for entry in found] == [10] * is_reported
    assert all(
        "`app.m.Users.has_roles` takes `context` in 2.0, as `kwik.crud.users._CRUDUsers.has_roles` does"
        in entry.message
        for entry in found
    )


@pytest.mark.parametrize(
    ("call", "count"),
    [
        ("Users.has_roles(users, 1, 2)", 1),
        ("Users.has_roles(users, 1, 2, ctx)", 0),
        ("Users.has_roles(self=users, user=1, roles=2, context=ctx)", 0),
        ("Users.has_roles(*more)", 0),
    ],
)
def test_a_call_of_an_override_on_its_class(tmp_path: Path, call: str, count: int) -> None:
    """The first argument is the object then, and no parameter of the call."""
    source = f"{OVERRIDE.format('user, roles, context')}async def f(ctx):\n    return {call}\n"
    assert convert_files(tmp_path, {"src/app/m.py": source}).codes.count("CV023") == count


def test_a_class_with_a_new_parameter(tmp_path: Path) -> None:
    """The table says which of them a call may leave out."""
    row = symbol_row(
        "kwik.new.Pool", kind="class", fate="retyped", added_params=["size", "name"], optional_params=["name"]
    )
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nmanifest_overlays = ["extra.toml"]\n',
        "extra.toml": row,
        "src/app/m.py": "from kwik.new import Pool\nPool(1)\nPool(1, size=2)\nPool(1, name='x')\n",
    }
    found = convert_files(tmp_path, files).entries
    assert [(entry.code, entry.line) for entry in found] == [("CV023", 2), ("CV023", 4)]
    assert all("`kwik.new.Pool` takes `size` in 2.0" in entry.message for entry in found)


def test_a_function_of_the_project_with_a_name_of_kwik(tmp_path: Path) -> None:
    """In the source of kwik itself, a function takes what its own definition says."""
    source = "def forbid_privilege_escalation(*, actor): ...\nforbid_privilege_escalation(actor=1)\n"
    assert "CV023" not in convert_files(tmp_path, {"src/kwik/dependencies/permissions.py": source}).codes
    source = source.replace("def forbid_privilege_escalation(*, actor): ...", IMPORT)
    assert convert_files(tmp_path / "other", {"src/app/m.py": source}).codes.count("CV023") == 1


def test_a_report_is_sorted(tmp_path: Path) -> None:
    """A comprehension is read inside out."""
    calls = "    return [crud_users.has_roles(user=x)\n        for x in crud_users.get_roles(user=1)]\n"
    source = f"{USERS}def f(ctx):\n{calls}"
    done = convert_files(tmp_path, {"src/app/m.py": source})
    assert [entry.line for entry in done.entries] == [3, 4]
    assert convert_module(tmp_path / "again", source).count("await") == len(done.entries)
