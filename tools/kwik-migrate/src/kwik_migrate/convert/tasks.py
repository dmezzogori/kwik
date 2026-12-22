"""
The tasks of Celery: each is split into an async body and a sync wrapper, or reported, or needs nothing.

A worker calls a task without awaiting it, so the function that has the decorator never becomes a coroutine.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex

TaskState = Literal["split", "reported", "untouched"]

Shape = object
"""What a matcher returns: whatever the rewrite of the shape needs."""

SHAPES: tuple[Callable[[FunctionInfo, SymbolIndex], Shape | None], ...] = ()
"""
The matchers of the supported shapes; the first that returns something decides.

A task that fits one is split: its body becomes async, so its calls are awaited as in a function that is converted.
"""


@dataclass(frozen=True)
class Task:
    """
    A task of Celery.

    ``split``: it reaches a coroutine and has a supported ``shape``. ``reported``: it reaches one and has none, so its
    source is left as it is. ``untouched``: it reaches none.
    """

    function: str
    state: TaskState
    shape: Shape | None = None


def find_tasks(symbols: SymbolIndex, graph: CallGraph) -> dict[str, FunctionInfo]:
    """Return the functions of the project that are tasks of Celery, by their decorator."""
    found = {info.name: info for site, info in graph.code.decorators if not info.is_async and _is_task(site, symbols)}
    return {name: found[name] for name in sorted(found)}


def classify_tasks(tasks: dict[str, FunctionInfo], symbols: SymbolIndex, reaching: Collection[str]) -> dict[str, Task]:
    """Classify the tasks, given the functions that reach a coroutine."""
    found = {}
    for name, info in tasks.items():
        if name not in reaching:
            found[name] = Task(name, "untouched")
            continue
        shape = next((shape for match in SHAPES if (shape := match(info, symbols)) is not None), None)
        found[name] = Task(name, "reported" if shape is None else "split", shape)
    return found


def _is_task(site: Site[libcst.BaseExpression], symbols: SymbolIndex) -> bool:
    node = site.node.func if isinstance(site.node, libcst.Call) else site.node
    name = symbols.resolve(node, site.scope) or ""
    if name.startswith(names.CELERY):
        return name.rpartition(".")[2] in {names.TASK, names.SHARED_TASK}
    if not isinstance(node, libcst.Attribute) or node.attr.value != names.TASK or name in symbols.functions:
        return False
    # ``@app.task``: the application is one of Celery, or nothing says what it is.
    app = symbols.type_of(node.value, site.scope)
    if app is None:
        app = symbols.results_of.get(symbols.resolve(node.value, site.scope) or "")
    return app is None or app in symbols.functions or app.startswith(names.CELERY) or _derives(app, symbols)


def _derives(cls: str, symbols: SymbolIndex) -> bool:
    return cls in symbols.classes and any(base.startswith(names.CELERY) for base in symbols.order_behind(cls))
