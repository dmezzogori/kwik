"""Does to the letter what the entry of a test of sync code says, so that the test can be run again."""

import ast
import re
from collections.abc import Iterable, Iterator
from textwrap import dedent, indent
from typing import override

from kwik_migrate.report import Entry

NAME = r"(?<![.'\"\w]){0}(?![='\"\w])|(?<=getfixturevalue\('){0}(?='\))"
"""A name where it stands for a fixture: no attribute, argument name or key."""
INSTEAD = re.compile(r"use `(sync_\w+)` in the place of `(\w+)`")
OWN = re.compile(r"give this test a fixture of its own on `sync_\w+` in the place of (`\w+`(?:(?:, | and )`\w+`)*)")
MADE = re.compile(r"create_(?:async_)?session\(create_(?:async_)?engine\(settings\)\)")
"""A session that a test makes itself: the next fixture gives it when the entry names none to take the place of."""
MADE_HERE = "@pytest.fixture\ndef made_here(sync_session):\n    return sync_session\n"
OWN_MADE = re.compile(r"give this test a fixture of its own on `sync_session`(?! in the place of)")
SYNC = {"session": "sync_session", "engine": "sync_engine"}
AS_ASYNC = re.compile(r"make the test async .*await the coroutines in it")
THROUGH = "run what stays sync as `await session.run_sync(<function>, ...)`"
SYNC_CODE = ("total", "untyped", "total_on")
"""The functions that stay sync and get a session as their first argument."""
OF_CONTEXT = ("of_context",)
"""Those that get an object with one."""
NO_CONTEXT = (
    "in the place of kwik's `Context`, which refuses a sync session, `types.SimpleNamespace(session=..., user=...)`"
)
AWAITED = """
async def awaited(given):
    import inspect
    if isinstance(given, list | tuple):
        return [await awaited(one) for one in given]
    return await given if inspect.iscoroutine(given) else given
"""
"""Awaits what a call gives when it is a coroutine, or has some, as who reads the entry would."""


def follow(entries: Iterable[Entry], sources: dict[str, str]) -> set[str]:
    """
    Change a converted project as its entries say, and return the tests that are changed.

    ``sources`` has the files as they were written for 1.x.
    """
    modules = [text for name, text in sources.items() if name.endswith(".py")]
    done = set[str]()
    for entry in entries:
        fix, test = str(entry.fix), entry.message.split("`")[1]
        own = [name for named in OWN.findall(fix) for name in re.findall(r"`(\w+)`", named)]
        changes = {before: after for after, before in INSTEAD.findall(fix)} | {name: f"own_{name}" for name in own}
        is_async, is_made = AS_ASYNC.search(fix) is not None, OWN_MADE.search(fix) is not None
        if entry.code != "CV054" or not (changes or is_async or is_made):
            continue
        text = entry.path.read_text(encoding="utf-8")
        before, body, after = _around(text, test.partition(f".{entry.path.stem}.")[2])
        for name, other in changes.items():
            assert re.search(NAME.format(name), body), (name, body)
            body = re.sub(NAME.format(name), other, body)
        if is_made:
            assert MADE.search(body), body
            body = MADE.sub("made_here", body.replace("(settings", "(made_here, settings", 1))
        if NO_CONTEXT in fix and not is_async:
            before, body = _without_context(before, called_in=body), _without_context(body)
        fixtures = [_own_fixture(name, modules) for name in own if f"def own_{name}(" not in text]
        fixtures += [MADE_HERE] if is_made and MADE_HERE not in text else []
        if is_async:
            body = _as_async(body, is_through=THROUGH in fix)
            fixtures += [] if AWAITED in text else [AWAITED]
        entry.path.write_text("".join([before, body, after, *fixtures]), encoding="utf-8")
        done.add(test)
    return done


def _without_context(source: str, *, called_in: str | None = None) -> str:
    """Return code with another object in the place of each context, or only its helpers that a test calls so."""
    if called_in is None:
        return re.sub(r"\bContext\((?:session=)?(\w+)\)", r"SimpleNamespace(session=\1, user=None)", source)
    for name, _ in _functions(source):
        if f"{name}(" in called_in and not name.startswith("test"):
            before, helper, after = _around(source, name)
            source = before + _without_context(helper) + after
    return source


class _Awaiting(ast.NodeTransformer):
    """Awaits the coroutines in the code of a test, and may run what stays sync through its session."""

    def __init__(self, *, is_through: bool) -> None:
        self._is_through = is_through

    @override
    def visit_Lambda(self, node: ast.Lambda) -> ast.expr:
        return node

    @override
    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> ast.AST:
        return self.generic_visit(ast.ListComp(node.elt, node.generators))

    @override
    def visit_Call(self, node: ast.Call) -> ast.expr:
        if self._is_through and isinstance(node.func, ast.Name) and node.func.id in SYNC_CODE:
            given = ", ".join([node.func.id, *map(ast.unparse, node.args[1:])])
            return ast.parse(f"(await session.run_sync({given}))", mode="eval").body
        if self._is_through and isinstance(node.func, ast.Name) and node.func.id in OF_CONTEXT:
            call = f"{node.func.id}(SimpleNamespace(session=s, user=None))"
            return ast.parse(f"(await session.run_sync(lambda s: {call}))", mode="eval").body
        self.generic_visit(node)
        return ast.Await(ast.Call(ast.Name("awaited"), [node], []))


def _as_async(source: str, *, is_through: bool) -> str:
    """Return a test as an ``async def`` that awaits its coroutines, with ``session`` when it runs code through it."""
    [test] = ast.parse(dedent(source)).body
    assert isinstance(test, ast.FunctionDef | ast.AsyncFunctionDef)
    if is_through and all(arg.arg != "session" for arg in test.args.args):
        test.args.args.append(ast.arg("session"))
    test.body = [_Awaiting(is_through=is_through).visit(line) for line in test.body]
    text = re.sub(r"^def ", "async def ", ast.unparse(test), count=1, flags=re.MULTILINE)
    return indent(f"{text}\n", source[: len(source) - len(source.lstrip())])


def _functions(source: str) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Yield the functions of a module and of its classes, each with its name there."""
    for node in ast.parse(source).body:
        for one in node.body if isinstance(node, ast.ClassDef) else [node]:
            if isinstance(one, ast.FunctionDef | ast.AsyncFunctionDef):
                yield f"{node.name}.{one.name}" if isinstance(node, ast.ClassDef) else one.name, one


def _around(source: str, name: str) -> tuple[str, str, str]:
    """Return what is before a function, the function with its decorators, and what is after it."""
    node, lines = dict(_functions(source))[name], source.splitlines(keepends=True)
    start = min([node.lineno, *(one.lineno for one in node.decorator_list)]) - 1
    return "".join(lines[:start]), "".join(lines[start : node.end_lineno]), "".join(lines[node.end_lineno :])


def _own_fixture(name: str, sources: list[str]) -> str:
    """Return a copy of a fixture on the sync session, with those that it requests: as it was written for 1.x."""
    if name in SYNC:
        return f"@pytest.fixture\ndef own_{name}({SYNC[name]}):\n    return {SYNC[name]}\n"
    source = next((one for one in sources if name in dict(_functions(one))), None)
    if source is None:
        return ""
    text, before = _around(source, name)[1], ""
    for arg in dict(_functions(source))[name].args.args:
        other = "" if arg.arg in SYNC else _own_fixture(arg.arg, sources)
        if other or arg.arg in SYNC:
            text = re.sub(NAME.format(arg.arg), SYNC.get(arg.arg, f"own_{arg.arg}"), text)
        before += other
    return before + text.replace(f"def {name}(", f"def own_{name}(")
