"""
The pass that rewrites a module, and the hooks that do the edits.

A module is visited once, and each hook in turn may change each node on the way out. Everything the conversion knows is
keyed by the original source, so a hook gets the original node, to look things up, and the node as its children and the
hooks before it have left it, to build the new one from. What only the finished module shows, such as which imports
have no use left, is done afterwards by ``imports``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import astuple, dataclass, replace
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.brackets import CLOSE, OPEN, primary
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.import_edits import ImportEdits
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo
    from kwik_migrate.index import ModuleInfo
    from kwik_migrate.report import Entry, Severity

    Left = libcst.CSTNode | libcst.RemovalSentinel | libcst.FlattenSentinel[libcst.CSTNode]

LINE_END = re.compile(r"\r\n|\r|\n")
OPERATORS = (
    libcst.Attribute,
    libcst.BinaryOperation,
    libcst.BooleanOperation,
    libcst.Call,
    libcst.Comparison,
    libcst.ComparisonTarget,
    libcst.FormattedStringExpression,
    libcst.Subscript,
)
"""What needs parentheses around an ``await`` that is a part of it: what is between brackets has a node of its own."""
ONE_FOR_ONE = (libcst.Arg, libcst.WithItem)
"""What the core pairs with the original by its position: no hook removes one, or puts several in its place."""


@dataclass(frozen=True)
class FileStats:
    """What the conversion did in a file."""

    functions_converted: int
    """How many ``def`` became ``async def``."""
    awaits_inserted: int
    """How many ``await`` are new; those that an ``async with`` or a call in a thread had already do not count."""


class ModuleContext:
    """
    The module that is rewritten: what the hooks know of it, where they are in it, and what they can ask for.

    A hook looks a node up with ``at(original)`` in the tables of ``analysis``. It asks for the name of something to
    import with ``imports.replace(old, new, scope)``, which takes the place of a name in the source, or with
    ``imports.name_for(new, scope)``, puts ``await`` before a call with ``awaited``, and has an item of a ``with``
    entered by ``async with`` with ``enter``. It adds an entry with ``report``.
    """

    def __init__(self, analysis: Analysis, manifest: Manifest, config: Config, module: ModuleInfo) -> None:
        """Start at the top of ``module``."""
        self.analysis, self.manifest, self.config, self.module = analysis, manifest, config, module
        self.symbols = analysis.facts.symbols
        self.parents: list[libcst.CSTNode] = []
        """The original nodes around the original node, the innermost last."""
        self.imports = ImportEdits(module, self.symbols, self.parents)
        self.scope: Scope = self.symbols.module_scopes[module.name]
        """The scope that evaluates the original node: for a decorator, default or annotation, the one around it."""
        self.owner: FunctionInfo | ClassInfo | None = None
        """The function or class of that scope, None at the top of the module."""
        self.entries: list[Entry] = []
        self.functions_converted = 0
        self.awaits_inserted = 0
        self._entered: set[libcst.WithItem] = set()
        self._sorted: set[libcst.WithItem] = set()
        """The items of the statements that the core has left."""
        self._lines: list[str] | None = None

    def at(self, original: libcst.CSTNode) -> CallSite:
        """Return the place of an original node, without the parentheses around it: the key of the tables."""
        return CallSite(self.module.name, *astuple(self.symbols.span_of(self.module.name, original)))

    def enter(self, item: libcst.WithItem) -> None:
        """
        Have an original item entered with ``async with``, as those that the analysis lists.

        A hook asks for it in ``visit_With``: the core sorts the items out when it leaves the statement, and it is a
        ``RuntimeError`` to ask later.
        """
        if item in self._sorted:
            place = f"{self.module.name}, line {self.at(item).line}"
            message = f"it is too late to enter an item with `async with` ({place}): ask for it in `visit_With`"
            raise RuntimeError(message)
        self._entered.add(item)

    def is_entered(self, item: libcst.WithItem) -> bool:
        """Tell whether an original item is entered with ``async with``."""
        return item in self._entered or self.at(item.item) in self.analysis.enter_sites

    def sort_out(self, node: libcst.With) -> list[bool]:
        """Return which items of an original statement are entered with ``async with``, now that the core leaves it."""
        self._sorted.update(node.items)
        return [self.is_entered(item) for item in node.items]

    def _is_beside_a_word(self, original: libcst.CSTNode) -> bool:
        """Tell whether a word touches an original node, as in ``return(a or b).load()if c else d``."""
        if self._lines is None:
            self._lines = LINE_END.split(self.module.code)
        site = self.at(original)
        before = self._lines[site.line - 1][: site.column][-1:]
        after = self._lines[site.end_line - 1][site.end_column :][:1]
        return before.isalnum() or after.isalnum()

    def awaited(
        self,
        original: libcst.Call,
        updated: libcst.Call | libcst.Await,
        value: libcst.BaseExpression | None = None,
    ) -> libcst.Await:
        """
        Return ``await`` before a call, or before the ``value`` that takes its place.

        It has the parentheses of the call, or new ones where the code around it needs them. The ``await`` of an
        earlier hook stays as it is, before the ``value`` if there is one.
        """
        if isinstance(updated, libcst.Await) and value is None:
            return updated
        value = updated.with_changes(lpar=[], rpar=[]) if value is None else primary(value)
        if isinstance(updated, libcst.Await):
            return updated.with_changes(expression=value)
        lpar, rpar = updated.lpar, updated.rpar
        if not lpar and (isinstance(self.parents[-1], OPERATORS) or self._is_beside_a_word(original)):
            lpar, rpar = [OPEN], [CLOSE]
        self.awaits_inserted += 1
        return libcst.Await(value, lpar=lpar, rpar=rpar)

    def report(
        self,
        code: str,
        original: libcst.CSTNode,
        message: str,
        fix: str | None = None,
        severity: Severity | None = None,
    ) -> None:
        """Add an entry at the line of an original node, with the severity of its code unless another one is given."""
        found = entry(code, self.module.path, self.at(original).line, message, fix)
        self.entries.append(found if severity is None else replace(found, severity=severity))


class Hook:
    """
    A group of edits.

    A hook defines ``leave_<Node>(original, updated)`` for the kinds of nodes it changes, by their names in LibCST. The
    first argument is the node of the index, the only one with a place in the tables; the second is what the edits
    inside the node and the hooks before this one have made of it, which may be of another kind: a call that is awaited
    now is an ``Await``, which ``context.awaited`` gives back as it is. The hook returns the new node, ``updated``
    itself for no change, or ``libcst.RemoveFromParent()`` or ``libcst.FlattenSentinel([...])`` where LibCST allows
    them; the hooks after it do not get the node then. ``visit_<Node>(node)`` is called before the children of an
    original node are visited, and returns nothing: every node is visited.

    The core finds the arguments of a call and the items of a ``with`` by their positions in the original, which sets
    three limits:

    - ``leave_Arg`` and ``leave_WithItem`` give one node back; anything else is a ``TypeError``. An argument is taken
      away in ``leave_Call``, from the ``updated`` call, and an item in ``leave_With``, from the ``updated`` statement.
    - An item that the analysis does not list is entered with ``async with`` by ``context.enter(item)``, called with the
      original ``WithItem`` in ``visit_With``. The core leaves the statement after every ``visit_With``, and splits it
      and orders its parts as for its own items.
    - A ``with`` of both kinds is split. The hooks after the core get the outermost statement, which has the first items
      only; the others are in its body. So ``leave_With`` changes what does not depend on the other items.

    There is one object for each module, so what it keeps is of that module.
    """

    def __init__(self, context: ModuleContext) -> None:
        """Take the module to rewrite."""
        self.context = context


class ModuleTransformer(libcst.CSTTransformer):
    """Rewrites one module, with the edits of ``hooks`` in their order."""

    def __init__(
        self,
        analysis: Analysis,
        manifest: Manifest,
        config: Config,
        module: ModuleInfo,
        hooks: Sequence[Callable[[ModuleContext], Hook]],
    ) -> None:
        """Make the hooks for ``module``, which is one of the index the analysis was made from."""
        super().__init__()
        self.context = ModuleContext(analysis, manifest, config, module)
        self._visit: dict[str, list[Callable[[libcst.CSTNode], None]]] = defaultdict(list)
        self._leave: dict[str, list[Callable[[libcst.CSTNode, libcst.CSTNode], Left]]] = defaultdict(list)
        for hook in [make(self.context) for make in hooks]:
            for name in dir(hook):
                kind, _, node = name.partition("_")
                if kind in {"visit", "leave"}:
                    (self._visit if kind == "visit" else self._leave)[node].append(getattr(hook, name))
        self._outer: list[tuple[Scope, FunctionInfo | ClassInfo | None]] = []

    def rewrite(self) -> str:
        """Return the new source of the module, the one it has when nothing changes."""
        module, imports = self.context.module, self.context.imports
        changed = module.wrapper.module.visit(self)
        return imports.apply(changed).code if imports.renamed or changed.code != module.code else module.code

    @property
    def stats(self) -> FileStats:
        """What was done, once the module is rewritten."""
        return FileStats(self.context.functions_converted, self.context.awaits_inserted)

    # -- the traversal -----------------------------------------------------------------------------------------

    def on_visit(self, node: libcst.CSTNode) -> bool:
        """Tell the hooks of a node."""
        self.context.imports.here = node
        for visit in self._visit.get(type(node).__name__, ()):
            visit(node)
        self.context.parents.append(node)
        return True

    def on_leave(self, original_node: libcst.CSTNode, updated_node: libcst.CSTNode) -> Left:
        """Give a node to each hook in turn."""
        context = self.context
        context.parents.pop()
        context.imports.here = original_node
        result: Left = updated_node
        if isinstance(updated_node, libcst.FunctionDef):
            result = context.imports.left_function(context.symbols.owners[original_node].scope, updated_node)
        for leave in self._leave.get(type(original_node).__name__, ()):
            if not isinstance(result, libcst.CSTNode):
                break
            result = leave(original_node, result)
            if isinstance(original_node, ONE_FOR_ONE) and not isinstance(result, type(original_node)):
                raise TypeError(self._refused(leave, original_node))
        if isinstance(original_node, libcst.Import | libcst.ImportFrom):
            context.imports.left(original_node, result)
        return result

    def _refused(self, leave: Callable[..., Left], original: libcst.CSTNode) -> str:
        place = f"{self.context.module.name}, line {self.context.at(original).line}"
        return f"{leave.__qualname__} has to give one {type(original).__name__} back ({place}): see `Hook`"

    def on_visit_attribute(self, node: libcst.CSTNode, attribute: str) -> None:
        """Enter the body of a function or class."""
        if attribute == "body" and isinstance(node, libcst.FunctionDef | libcst.ClassDef):
            context = self.context
            self._outer.append((context.scope, context.owner))
            context.owner = context.symbols.owners[node]
            context.scope = context.owner.scope

    def on_leave_attribute(self, original_node: libcst.CSTNode, attribute: str) -> None:
        """Leave the body of a function or class."""
        if attribute == "body" and isinstance(original_node, libcst.FunctionDef | libcst.ClassDef):
            self.context.scope, self.context.owner = self._outer.pop()
