"""
What a person or an installer starts, and how a coroutine function is started there.

The block under ``if __name__ == "__main__":``, what ``pyproject.toml`` names, and the commands of ``typer`` and
``click`` are called without ``await``: the coroutine is dropped, and the process ends as if all went well. The runner
of kwik starts it. No application of 1.x has one, so the texts say how to make it, unless the ``runner`` setting has it.

A command is a function under a decorator of an application or a group of one of these libraries, or one that such a
decorator, ``typer.run``, an application or a command object is given. Not seen: an application or group that a function
gives, or that an object keeps.
"""

from __future__ import annotations

from dataclasses import astuple
from typing import TYPE_CHECKING

import libcst
from libcst.metadata import PositionProvider

from kwik_migrate.convert.runners import values_behind
from kwik_migrate.convert.uses import CallSite, code_of

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from kwik_migrate.convert.calls import ValueReference
    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.index import ModuleInfo

COMMANDS = {"click.command": "click", "click.group": "click"}
"""The decorators that make a command, with their library."""
APPLICATIONS = {"typer.Typer": "typer", "typer.main.Typer": "typer", "click.Group": "click"}
"""The classes whose objects have such decorators."""
REGISTERS = frozenset({"callback", "command", "group", "result_callback"})
CALLERS = {"typer.run": "typer", "click.Command": "click"} | APPLICATIONS
"""What calls the functions that it is given as commands, or as callbacks around these."""

MAX_ARGUMENTS = 60
"""How long the arguments of a call may be to be repeated in a text."""
MAKE_RUNNER = "make a runner once, `runner = AsyncRunner(Settings)` from `kwik.runner` with your settings class; {}"
WITH_RUNNER = "{}, with `{}` of `{}`"
START = "call `{}` in its place"
START_BLOCK = "move the block to an `async def`, and call `{}.script(...)` with it"
NAME_PLAIN = "name a plain function there that returns `{}`"
KEEP_PLAIN = (
    "move the code to an `async def _{0}({1})`, and leave `{3}.run(_{0}{4})` in the plain `def {0}` that {2} calls"
)
RUN_IT = "run the coroutine function with {}, as in `{}.run(load, 1)`{}, or keep a sync version of what it needs"
NEW_RUNNER = ("`AsyncRunner.run` of `kwik.runner`", "runner", "")
CALLS_COMMAND = "{}, which calls it as a command, does not await it"


# -- what is started -------------------------------------------------------------------------------------------


def main_blocks(info: ModuleInfo) -> Iterator[libcst.If]:
    """Yield the ``if __name__ == "__main__":`` statements of a module."""
    for statement in info.wrapper.module.body:
        if isinstance(statement, libcst.If) and _is_main_test(statement.test):
            yield statement


def is_in_main(site: CallSite, symbols: SymbolIndex) -> bool:
    """Tell whether a place is in the ``if __name__ == "__main__":`` block of its module."""
    info = symbols.index.modules[site.module]
    spans = (info.wrapper.resolve(PositionProvider)[statement] for statement in main_blocks(info))
    return any(span.start.line <= site.line <= span.end.line for span in spans)


def _is_main_test(test: libcst.BaseExpression) -> bool:
    match test:
        case libcst.Comparison(
            left=left, comparisons=[libcst.ComparisonTarget(operator=libcst.Equal(), comparator=right)]
        ):
            sides = (left, right)
            is_name = any(isinstance(side, libcst.Name) and side.value == "__name__" for side in sides)
            return is_name and any(
                isinstance(side, libcst.SimpleString) and side.evaluated_value == "__main__" for side in sides
            )
    return False


def find_commands(facts: Facts) -> dict[str, str]:
    """Return the functions that ``typer`` or ``click`` calls as a command, each with its library."""
    symbols, graph = facts.symbols, facts.graph
    found = {}
    for site, info in graph.code.decorators:
        if (library := _library_of(site.node, site.scope, symbols)) is not None:
            found[info.name] = library
    for reference in graph.references:
        if (library := gets_command(reference, symbols)) is not None:
            found[reference.function] = library
    return found


def gets_command(reference: ValueReference, symbols: SymbolIndex) -> str | None:
    """Return the library that is given a function as a command where the code names it."""
    if (call := reference.receiver) is None:
        return None
    scope = symbols.scope_named(reference.holder, reference.module, reference.span)
    if isinstance(call.func, libcst.Call):
        return _library_of(call.func, scope, symbols)
    return CALLERS.get(symbols.resolve(call.func, scope) or "")


def entry_points(facts: Facts) -> Iterator[str]:
    """Yield the functions of the project that ``pyproject.toml`` names as a script or entry point."""
    symbols = facts.symbols
    for entry_point in facts.config.entry_points:
        module, _, path = entry_point.partition(":")
        if module in symbols.module_scopes and all(part.isidentifier() for part in path.split(".")):
            name = symbols.resolve(libcst.parse_expression(path), symbols.module_scopes[module])
            if name in symbols.functions:
                yield name


def _library_of(decorator: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> str | None:
    """Return the library whose decorator for commands an expression is."""
    func = decorator.func if isinstance(decorator, libcst.Call) else decorator
    if (library := COMMANDS.get(symbols.resolve(func, scope) or "")) is not None:
        return library
    if not isinstance(func, libcst.Attribute) or func.attr.value not in REGISTERS:
        return None
    group = symbols.functions.get(symbols.resolve(func.value, scope) or "")
    if group is not None:  # a function under ``click.group``
        outer = symbols.raw_functions[group.scope].enclosing
        around = (_library_of(one.decorator, outer, symbols) for one in group.node.decorators)
        return next(filter(None, around), None)
    made = (
        APPLICATIONS.get(symbols.resolve(value.func, at) or "")
        for value, at in values_behind(func.value, scope, symbols)
        if isinstance(value, libcst.Call)
    )
    return next(filter(None, made), None)


# -- how it is started -----------------------------------------------------------------------------------------


def _with_runner(facts: Facts, text: str) -> str:
    """Return what to do with a runner, and where that comes from."""
    module, _, name = (facts.config.runner or "").partition(":")
    return WITH_RUNNER.format(text, name, module) if name else MAKE_RUNNER.format(text)


def _runner(facts: Facts) -> str:
    return (facts.config.runner or "").partition(":")[2] or "runner"


def start_in_main(facts: Facts, place: CallSite, targets: Sequence[str]) -> str:
    """Return how to start what a ``__main__`` block does: it calls one function, or needs one that does all of it."""
    calls = (site for site in facts.graph.code.calls if site.module == place.module)
    call = next((one.node for one in calls if _at(facts, place.module, one.node) == place), None)
    is_entered = any(site.node is call for site in facts.graph.code.entered)
    if call is None or is_entered or len(set(targets)) > 1 or targets[0] not in facts.symbols.functions:
        return _with_runner(facts, START_BLOCK.format(_runner(facts)))
    function = code_of(call.func)
    args = ", ".join(code_of(arg.with_changes(comma=libcst.MaybeSentinel.DEFAULT)) for arg in call.args)
    if not args and _ends_block(call, facts.symbols.index.modules[place.module]):
        return _with_runner(facts, START.format(f"{_runner(facts)}.script({function})"))
    given = f"{function}, {args if len(args) <= MAX_ARGUMENTS else '...'}" if args else function
    return _with_runner(facts, START.format(f"{_runner(facts)}.run({given})"))


def _at(facts: Facts, module: str, node: libcst.CSTNode) -> CallSite:
    return CallSite(module, *astuple(facts.symbols.span_of(module, node)))


def _ends_block(call: libcst.Call, info: ModuleInfo) -> bool:
    """Tell whether a call is the last statement of a block: ``script`` ends the process, and gives nothing back."""
    for block in main_blocks(info):
        match block.body.body:
            case [*_, libcst.SimpleStatementLine(body=[*_, libcst.Expr(value=value)])] if value is call:
                return True
    return False


def start_of_entry_point(facts: Facts, info: FunctionInfo) -> str:
    """Return how to start a function that ``pyproject.toml`` names: what is there may give an exit status."""
    name = info.node.name.value
    return _with_runner(facts, NAME_PLAIN.format(f"{_runner(facts)}.run({name}{_passed(info)})"))


def start_of_command(facts: Facts, info: FunctionInfo, library: str) -> str:
    """Return how to start a command."""
    name, stars = info.node.name.value, {"var_positional": "*", "var_keyword": "**"}
    parameters = ", ".join(f"{stars.get(one.kind, '')}{one.name}" for one in info.parameters)
    return _with_runner(facts, KEEP_PLAIN.format(name, parameters, library, _runner(facts), _passed(info)))


def start_in_code(facts: Facts) -> str:
    """Return how code that stays sync and starts by itself runs a coroutine, as a callback of a library does."""
    module, _, name = (facts.config.runner or "").partition(":")
    return (
        RUN_IT.format(f"`{name}.run`", name, f", with `{name}` of `{module}`") if name else RUN_IT.format(*NEW_RUNNER)
    )


def _passed(info: FunctionInfo) -> str:
    """Return the parameters of a function as the arguments of a call that passes them on."""
    stars: Mapping[str, str] = {"var_positional": "*{0}", "var_keyword": "**{0}", "keyword_only": "{0}={0}"}
    return "".join(f", {stars.get(one.kind, '{0}').format(one.name)}" for one in info.parameters)
