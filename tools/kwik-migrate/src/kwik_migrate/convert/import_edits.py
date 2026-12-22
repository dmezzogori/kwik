"""
The names that new code uses, and the imports that go with them.

A name of 2.0 is reached through the module object where the old one was, as in ``db.create_session``. Otherwise the
module may have it already, which counts when an import of it has always run before the code that needs it. If not, it
is imported beside the import of the old name, and beside each of them when it is not certain which one has run: in the
same function or branch, and under the same ``if TYPE_CHECKING``. When there is none, or the old name comes from
anywhere else, the new one is imported at the top of the module, beside an import from the same module if there is one,
or at the start of the function that binds the old one. What the finished module does not use is not imported.

The old import goes when the rewrite took the last use of its name in the module, and nothing else needs it: it stays
in an ``__init__.py``, when ``__all__`` lists it, and when another module of the project takes the name from this one.
What had no use before stays too.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from itertools import chain, count, pairwise, takewhile
from typing import TYPE_CHECKING, cast

import libcst
import libcst.matchers as m
from libcst.helpers import get_absolute_module_from_package_for_import, get_full_name_for_node

from kwik_migrate.convert.import_blocks import Change, ImportEditor, NewImport, new_statements, with_imports
from kwik_migrate.convert.inference import binds_none
from kwik_migrate.convert.mentions import NameReader, names_taken
from kwik_migrate.convert.places import (
    IMPORTS,
    WITHOUT_STATEMENTS,
    Bindings,
    is_direct,
    place_of,
    run_together,
    runs_before,
)
from kwik_migrate.convert.scopes import TypeAliased

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.places import ImportedName, Place, Statement
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.index import ModuleInfo

WORD = re.compile(r"[^\W\d]\w*")


@dataclass
class _Added:
    """A name of 2.0 to import in a scope: beside each of ``homes``, or at the start."""

    new: str
    homes: list[ImportedName] = field(default_factory=list)
    is_at_start: bool = False


class ImportEdits:
    """The imports of one module: what the hooks ask for, and what is done once the module is rewritten."""

    def __init__(self, module: ModuleInfo, symbols: SymbolIndex, parents: Sequence[libcst.CSTNode]) -> None:
        """Start without any change; ``parents`` always has the original nodes around ``here``."""
        self.renamed: Mapping[str, str] = {}
        """The new name of what has another one in 2.0: no import of the old name can stay."""
        self.here: libcst.CSTNode = module.wrapper.module
        """The original node that is visited."""
        self._parents = parents
        self._module = module
        self._symbols = symbols
        self._top = symbols.module_scopes[module.name]
        self._is_package = module.path.name == "__init__.py"
        self._package = module.name if self._is_package else module.name.rpartition(".")[0]
        self._added: dict[tuple[Scope, str], _Added] = {}
        self._inside: dict[tuple[Scope, str], str] = {}
        """What the names that functions import for themselves stand for."""
        self._left: dict[Statement, Statement] = {}
        self._found: Bindings | None = None

    @property
    def _bindings(self) -> Bindings:
        if self._found is None:
            self._found = Bindings(self._symbols, self._module.name)
            self._module.wrapper.module.visit(self._found)
        return self._found

    # -- what the hooks ask for --------------------------------------------------------------------------------

    def replace(self, old: libcst.BaseExpression, new: str, scope: Scope) -> libcst.BaseExpression:
        """
        Return what takes the place of the name ``old``, plain or dotted, to stand for ``new``.

        ``old`` is an original node, and ``new`` the dotted name of something in a module, such as
        ``kwik.database.create_async_session``. ``scope`` is the one that evaluates ``old``.
        """
        module, _, name = new.rpartition(".")
        if isinstance(old, libcst.Attribute) and self._symbols.resolve(old.value, scope) == module:
            return old.with_changes(attr=old.attr.with_changes(value=name))
        local = self._name_for(new, scope, get_full_name_for_node(old) or "")
        return libcst.Name(local, lpar=getattr(old, "lpar", ()), rpar=getattr(old, "rpar", ()))

    def name_for(self, new: str, scope: Scope) -> str:
        """Return the name that ``new`` has for the code of ``scope``; it is imported at the top when it has none."""
        return self._name_for(new, scope, "")

    def name_inside(self, new: str, scope: Scope) -> tuple[str, libcst.SimpleStatementLine | None]:
        """
        Return the name that ``new`` has for the code of ``scope``, a function that imports it for itself.

        The second value is the import, for the function to have; None when the module has one already.
        """
        known = self._known(new, scope, place_of([*self._parents, self.here]), ())
        if known is not None:
            return known, None
        asked = (
            local for (where, local), other in self._inside.items() if (where, other) == (scope, self._meaning(new))
        )
        local = next(asked, None) or self._free_name(new, scope, scope)
        self._inside[scope, local] = self._meaning(new)
        return local, libcst.SimpleStatementLine(new_statements([NewImport.of(new, local)]))

    def _meaning(self, new: str) -> str:
        """Return the full name of what a module of the project offers at a path; any other path stands for itself."""
        module, _, name = new.rpartition(".")
        return self._symbols.module_globals.get(module, {}).get(name, new)

    def _name_for(self, new: str, scope: Scope, old: str) -> str:
        here = place_of([*self._parents, self.here])
        homes, are_all = self._homes(old, scope)
        if (known := self._known(new, scope, here, homes if are_all else ())) is not None:
            return known
        always = [home for home in homes if self._has_run(home.place, here, scope, home.scope)]
        chosen = always[:1] or (homes if are_all else [])
        target = homes[0].scope if homes and (chosen or homes[0].scope.kind == "function") else self._top
        if not chosen and target is self._top:
            chosen = self._beside(new.rpartition(".")[0], here, scope)
        local = self._free_name(new, scope, target)
        added = self._added.setdefault((target, local), _Added(new))
        statements = {home.statement for home in added.homes}
        added.homes += [home for home in chosen if home.statement not in statements]
        added.is_at_start = added.is_at_start or not chosen
        return local

    def _beside(self, module: str, here: Place, scope: Scope) -> list[ImportedName]:
        """Return a name that the module imports from ``module`` at its top, before the code that needs another."""
        for item in self._bindings.imports:
            is_there = is_direct(item.place) and self._has_run(item.place, here, scope, self._top)
            if is_there and self._path_of(item) == module:
                return [item]
        return []

    def _path_of(self, item: ImportedName) -> str | None:
        """Return the module that a name is imported from, None for ``import a.b``."""
        if isinstance(item.statement, libcst.Import):
            return None
        return get_absolute_module_from_package_for_import(self._package, item.statement)

    def _has_run(self, place: Place, here: Place, scope: Scope, binder: Scope) -> bool:
        """Tell whether a statement that binds a name in ``binder`` has always run before the code of ``scope``."""
        is_later = binder is self._top and any(one.kind == "function" for one in _around(scope))
        return runs_before(place, here, is_later=is_later)

    def _homes(self, old: str, scope: Scope) -> tuple[list[ImportedName], bool]:
        """
        Return the imports that may give a scope the first word of ``old``, those of the longest path first.

        The second value tells whether nothing else may. ``name = None``, for an import that fails, gives nothing that
        code could call, but an annotation or the value of an alias may well be None when it is evaluated. In a class
        body, a name of the module may take the place of one that the class does not have yet. Code that runs sees no
        import for a type checker.
        """
        local = old.partition(".")[0]
        binder, bindings = self._symbols.possible_bindings(local, scope)
        found = [item for item in self._bindings.imports if item.local == local and item.scope is binder]
        modules = {self._path_of(item) for item in found}
        is_offered = binder is not None and (
            # All that is known of a library is that it has what this module imports from it.
            local in self._symbols.names_from_stars(binder) or any(path in modules for path, _ in binder.stars)
        )
        is_only_read = self._is_only_read(scope)
        is_called = bool(self._parents) and isinstance(self._parents[-1], libcst.Call)
        is_evaluated = not is_only_read and not is_called
        has_none = is_evaluated or local in self._bindings.none
        others = [binding for binding in bindings if has_none or not binds_none(binding)]
        is_seen = is_only_read or not all(item.is_typing for item in found)
        is_only = len(found) == len(others) and not is_offered
        are_all = bool(found) and is_seen and is_only and binder.kind != "class"
        return sorted(found, key=lambda item: -len(item.path) * f"{old}.".startswith(f"{item.path}.")), are_all

    def _is_only_read(self, scope: Scope) -> bool:
        """
        Tell whether the code here, in ``scope``, is an annotation that Python does not evaluate.

        That is one in quotes, that of a variable or attribute in a function, and any with the import of ``__future__``.
        """
        if isinstance(self.here, libcst.SimpleString):
            return True
        annotated = [outer for outer, node in pairwise(self._parents) if isinstance(node, libcst.Annotation)]
        if scope.kind == "function" and any(isinstance(outer, libcst.AnnAssign) for outer in annotated):
            return True
        origins = {self._path_of(item) for item in self._bindings.imports if item.path == "annotations"}
        return bool(annotated) and "__future__" in origins

    def _known(self, new: str, scope: Scope, here: Place, homes: Sequence[ImportedName]) -> str | None:
        """Return the name that ``new`` has already at a place, or wherever one of ``homes`` gives the old name."""
        module, _, name = new.rpartition(".")
        locals_ = [
            local
            for local in dict.fromkeys([name, *(item.local for item in self._bindings.imports)])
            if self._symbols.lookup(local, scope) == self._meaning(new) and local not in self._bindings.taken_away
        ]
        if module == self._module.name and name in locals_:
            return name  # which it cannot import from itself
        found = [(self._symbols.possible_bindings(local, scope)[0], local) for local in locals_]
        found += [key for key, added in self._added.items() if added.new == new]
        for binder, local in found:
            if binder not in _around(scope) or self._is_hidden(local, scope, binder):
                continue
            places = self._places(binder, local)
            if any(self._has_run(place, here, scope, binder) for place in places) or (
                homes and all(any(run_together(place, home.place, here) for place in places) for home in homes)
            ):
                return local
        return None

    def _places(self, scope: Scope, local: str) -> list[Place]:
        """Return where a scope gets a name, in the source or by what is added."""
        added = self._added.get((scope, local), _Added(""))
        start: list[Place] = [()] if added.is_at_start else []
        return [*start, *(home.place for home in added.homes), *self._bindings.places_of(scope, local)]

    def _is_hidden(self, local: str, scope: Scope, binder: Scope) -> bool:
        """Tell whether the code of ``scope`` sees another binding of a name than that of ``binder``."""
        inner = takewhile(lambda one: one is not binder, _around(scope))
        return any(local in {*one.bindings, *one.inner_names} or (one, local) in self._added for one in inner)

    def _free_name(self, new: str, scope: Scope, target: Scope) -> str:
        """Return the last part of ``new``, or a name made from it when the module gives that one to something else."""
        module, _, name = new.rpartition(".")
        top = module.partition(".")[0]
        longer = f"{top.capitalize()}{name}" if name[0].isupper() else f"{top}_{name}"
        candidates = chain((name, longer), (f"{longer}_{number}" for number in count(2)))
        return next(one for one in candidates if not self._is_taken(one, new, scope, target))

    def _is_taken(self, name: str, new: str, scope: Scope, target: Scope) -> bool:
        """Tell whether a name in ``target`` may be anything but ``new``, for the code of ``scope`` or any other."""
        lookup, meaning = self._symbols.lookup, self._meaning(new)
        if name in self._bindings.taken_away or self._is_hidden(name, scope, target):
            return True
        others = {**self._inside, **{key: self._meaning(added.new) for key, added in self._added.items()}}
        if any(local == name and other != meaning for (_, local), other in others.items()):
            return True
        # A function that imports a name loses the one that it sees around it.
        if target.kind == "function" and name not in target.bindings and (target, name) not in self._added:
            is_around = self._symbols.possible_bindings(name, target)[0] is not None
            if is_around or (self._top, name) in self._added:
                return True
        bound = [one for one in self._scopes() if name in {*one.bindings, *one.inner_names}]
        return lookup(name, self._top) not in {None, meaning} or any(lookup(name, one) != meaning for one in bound)

    def _scopes(self) -> Iterator[Scope]:
        yield self._top
        for info in self._symbols.owners.values():
            if info.module == self._module.name:
                yield info.scope
                yield info.scope.parent or self._top  # that of its type parameters, when it has some
        aliases = (binding for bindings in self._top.bindings.values() for binding in bindings)
        yield from (alias.scope for alias in aliases if isinstance(alias, TypeAliased))

    # -- once the module is rewritten --------------------------------------------------------------------------

    def left(self, original: Statement, updated: object) -> None:
        """Take what the hooks have made of an import statement."""
        if isinstance(updated, IMPORTS):
            self._left[original] = updated

    def left_function(self, scope: Scope, updated: libcst.FunctionDef) -> libcst.FunctionDef:
        """Return a function, once its body is rewritten, with the names that it imports at its start."""
        new = []
        for (where, local), added in self._added.items():
            if where is scope and added.is_at_start:
                added.is_at_start = False
                new.append(NewImport.of(added.new, local))
        return with_imports(updated, new) if new else updated

    def apply(self, module: libcst.Module) -> libcst.Module:
        """Return the rewritten module with the imports it needs, and without those it has no use for any more."""
        # A later hook may have dropped the code that an earlier one asked for a name.
        words = set(WORD.findall(module.code)) if self._added else set()
        self._added = {key: added for key, added in self._added.items() if key[1] in words}
        changes: dict[Statement, Change] = {}
        start: list[NewImport] = []
        gone = self._without_use(module)
        for item, new in self._stale(gone):
            change = changes.setdefault(self._left[item.statement], Change())
            change.removed.add(item.path)
            change.added.append(NewImport.of(new, item.local, item.path))
        for (scope, local), added in self._added.items():
            homes = self._needed(scope, local)
            for home in homes:
                if home.statement in self._left:
                    change = changes.setdefault(self._left[home.statement], Change())
                    change.added.append(NewImport.of(added.new, local, home.path))
            if added.is_at_start or any(home.statement not in self._left for home in homes):
                start.append(NewImport.of(added.new, local))
            if added.is_at_start or any(is_direct(home.place) for home in homes):
                same = (item for item in self._bindings.imports if (item.scope, item.local) == (scope, local))
                gone += [item for item in same if item.is_typing and item.statement in self._left]
        for item in gone:
            changes.setdefault(self._left[item.statement], Change()).removed.add(item.path)
        changed = module.visit(ImportEditor(changes, self._package)) if changes else module
        return with_imports(changed, start) if start else changed

    def _needed(self, scope: Scope, local: str) -> list[ImportedName]:
        """Return where a name is added, without the places that have it already when they run, or need it no more."""
        places = self._places(scope, local)
        has_direct = any(map(is_direct, places))
        return [
            home
            for home in self._added[scope, local].homes
            if not (home.is_typing and has_direct) and not any(runs_before(place, home.place) for place in places)
        ]

    def _without_use(self, module: libcst.Module) -> list[ImportedName]:
        """Return the imports whose last use the rewrite took, and that nothing else needs."""
        words = Counter(WORD.findall(self._module.code))
        words.subtract(WORD.findall(module.code))
        fewer = [item for item in self._bindings.imports if words[item.local] > 0 and item.statement in self._left]
        if not fewer:
            return []
        before = _Uses(self._symbols, fewer, {item.statement: item.statement for item in fewer})
        self._module.wrapper.module.visit(before)
        after = _Uses(self._symbols, fewer, self._left)
        module.visit(after)
        # ``import a.b`` binds ``a``, which other code may need.
        return [item for item in fewer if before.count[item] and not after.first[item] and not self._is_needed(item)]

    def _stale(self, without: Iterable[ImportedName]) -> Iterator[tuple[ImportedName, str]]:
        """Yield the other imports of a name that has a new one, which the module still uses or offers as the old."""
        for item in self._bindings.imports if self.renamed else ():
            if item in without or item.statement not in self._left:
                continue
            new = self.renamed.get(f"{self._path_of(item)}.{item.alias.evaluated_name}")
            if new is not None:
                yield item, new

    def _is_needed(self, item: ImportedName) -> bool:
        """Tell whether an import is there for others than the code of its module."""
        if item.scope is not self._top:
            return False
        is_offered = item.alias.asname is not None and get_full_name_for_node(item.alias.name) == item.local
        return (
            self._is_package
            or is_offered
            or ("__all__" in self._module.code and item.local in _listed(self._module.wrapper.module))
            or item.local in names_taken(self._symbols).get(self._module.name, ())
        )


def _around(scope: Scope | None) -> list[Scope]:
    """Return the scopes whose names the code of a scope sees: those of a class only in its own body."""
    found, sees_class = [], True
    while scope is not None:
        if scope.kind != "class" or sees_class:
            found.append(scope)
        sees_class = sees_class and scope.kind == "type_parameters"
        scope = scope.parent
    return found


class _Uses(NameReader):
    """
    Counts the uses of what imports bind: in ``count``, and in ``first`` those of its first name alone.

    A name in a function is that of the innermost one around it that imports the name itself, and else that of the
    module. Names in quotes count where a type may be, and so does any variable of the same name: when in doubt an
    import stays.
    """

    def __init__(
        self, symbols: SymbolIndex, imports: Iterable[ImportedName], statements: Mapping[Statement, Statement]
    ) -> None:
        super().__init__(symbols)
        self.count: Counter[ImportedName] = Counter()
        self.first: Counter[ImportedName] = Counter()
        self._by_statement: dict[Statement, list[ImportedName]] = {}
        for item in imports:
            self._by_statement.setdefault(statements[item.statement], []).append(item)
        self._frames: list[dict[str, list[ImportedName]]] = []

    def _enter(self, node: libcst.CSTNode) -> None:
        own = _Own()
        for child in node.children:
            child.visit(own)
        frame: dict[str, list[ImportedName]] = {}
        for statement in own.found:
            for item in self._by_statement.get(statement, ()):
                frame.setdefault(item.local, []).append(item)
        self._frames.append(frame)

    def visit_Module(self, node: libcst.Module) -> None:
        self._enter(node)

    def visit_body(self, node: libcst.FunctionDef | libcst.ClassDef) -> None:
        if isinstance(node, libcst.ClassDef):
            super().visit_body(node)
            return
        self._enter(node.body)
        super().visit_body(node)
        self._frames.pop()

    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        path = get_full_name_for_node(node) or ""
        local = path.partition(".")[0]
        found = next((frame[local] for frame in reversed(self._frames) if local in frame), ())
        self.count.update(item for item in found if item.path == path)
        self.first.update(found)


class _Own(libcst.CSTVisitor):
    """Finds the import statements of a function or module, without those of the functions in it."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[Statement] = []

    def on_visit(self, node: libcst.CSTNode) -> bool:
        if isinstance(node, IMPORTS):
            self.found.append(node)
        return not isinstance(node, WITHOUT_STATEMENTS | libcst.FunctionDef)


def _listed(module: libcst.Module) -> set[str]:
    """Return the strings in the statements of a module that say what ``__all__`` is or add to it."""
    statements = m.findall(module, m.Assign() | m.AnnAssign() | m.AugAssign() | m.Expr())
    listing = (one for one in statements if m.findall(one, m.Name("__all__")))
    return {cast("libcst.SimpleString", text).raw_value for one in listing for text in m.findall(one, m.SimpleString())}
