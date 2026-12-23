"""
The methods that convert together, and those that must be coroutines because kwik awaits them.

A method and what overrides it are called through the same name, so they become coroutines together or not at all: they
are one family. A family is forced when kwik itself awaits one of its methods.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import CallableReader
from kwik_migrate.convert.inference import PROPERTIES, argument, without_subscript
from kwik_migrate.convert.roots import SEED
from kwik_migrate.convert.scopes import Assigned

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.roots import Roots
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex


@dataclass(frozen=True)
class MissingParameters:
    """A method that takes the place of one of kwik without the parameters that 2.0 passes to it."""

    function: str
    overridden: str
    parameters: tuple[str, ...]


@dataclass(frozen=True)
class Unfit:
    """A method that kwik awaits, in the place of ``overridden``; ``member`` of its family gives no coroutine."""

    function: str
    overridden: str
    member: str


@dataclass(frozen=True)
class Families:
    """The families of a project; a function that is alone in its family is not listed."""

    members: Mapping[str, tuple[str, ...]]
    """For each method of a family, all of them in alphabetical order."""

    def of(self, function: str) -> tuple[str, ...]:
        """Return the functions that convert together with ``function``, which is one of them."""
        return self.members.get(function, (function,))

    @classmethod
    def build(cls, graph: CallGraph) -> Families:
        """Join each method with the methods some class has in its place."""
        parents: dict[str, str] = {}

        def root(name: str) -> str:
            while (parent := parents.setdefault(name, name)) != name:
                parents[name] = name = parents[parent]
            return name

        for method, others in graph.overrides.items():
            for other in others:
                first, second = sorted((root(method), root(other)))
                parents[second] = first
        groups: dict[str, list[str]] = {}
        for name in sorted(parents):
            groups.setdefault(root(name), []).append(name)
        return cls({name: tuple(group) for group in groups.values() for name in group})


def given_to_kwik(symbols: SymbolIndex, manifest: Manifest, stores: Iterable[str], roots: Roots) -> dict[str, str]:
    """
    Return the functions that an application gives to kwik, which awaits them, with what they are there.

    They are the methods of a store, and what an application gets as ``seed_db``: 2.0 refuses a plain function there.
    """
    found = {name: names.SEED_OPTION for name, reasons in roots.async_reasons.items() if SEED in reasons}
    for store in stores:
        for method in manifest.protocols.get(names.STORE_PROTOCOL, ()):
            if (name := symbols.find_method(store, method)) in symbols.functions:
                found.setdefault(name or "", f"{names.STORE_PROTOCOL}.{method}")
    return found


def overridden_in_kwik(info: FunctionInfo, symbols: SymbolIndex, manifest: Manifest) -> str | None:
    """Return the coroutine of kwik that a method of the project takes the place of, None when there is none."""
    behind = () if info.class_name is None else symbols.order_behind(info.class_name)
    found = (f"{base}.{info.node.name.value}" for base in behind if base not in symbols.classes)
    return next(filter(manifest.is_coroutine, found), None)


def find_forced(
    symbols: SymbolIndex,
    manifest: Manifest,
    families: Families,
    awaited: Mapping[str, str],
    test_modules: frozenset[str],
) -> tuple[frozenset[str], tuple[MissingParameters, ...], tuple[Unfit, ...]]:
    """
    Return the functions that must be coroutines, those that miss a parameter added in 2.0, and those that cannot be.

    They are the methods that override a coroutine of kwik, what an application gives it that is ``awaited``, the
    functions of kwik itself when it is the project, and their families. A family with a property or a generator is left
    out: neither can be awaited. One in the tests only leaves itself out.
    """

    def counts(member: str, name: str) -> bool:
        """Tell whether a member of the family of ``name`` that gives no coroutine leaves ``name`` out."""
        module, own = symbols.functions[member].module, symbols.functions[name].module
        return member == name or module not in test_modules or own in test_modules

    first: dict[str, str] = {name: name for name in symbols.functions if manifest.is_coroutine(name)}
    missing: list[MissingParameters] = []
    for name, info in symbols.functions.items():
        if (overridden := overridden_in_kwik(info, symbols, manifest)) is None:
            continue
        first.setdefault(name, overridden)
        given = {parameter.name for parameter in info.parameters}
        is_open = any(parameter.kind == "var_keyword" for parameter in info.parameters)
        lacking = tuple(param for param in manifest.added_params(overridden) if param not in given)
        if lacking and not is_open:
            missing.append(MissingParameters(name, overridden, lacking))
    first = {**awaited, **first}
    unfit = {
        name: next((m for m in families.of(name) if counts(m, name) and _gives_no_coroutine(m, symbols)), None)
        for name in first
    }
    forced = {
        member
        for name in first
        if unfit[name] is None
        for member in families.of(name)
        if not symbols.functions[member].is_async and not _gives_no_coroutine(member, symbols)
    }
    return (
        frozenset(forced),
        tuple(sorted(missing, key=lambda item: item.function)),
        tuple(Unfit(name, first[name], member) for name, member in sorted(unfit.items()) if member is not None),
    )


def _gives_no_coroutine(function: str, symbols: SymbolIndex) -> bool:
    info = symbols.functions[function]
    return info.is_generator or not PROPERTIES.isdisjoint(info.decorators)


# -- stores ----------------------------------------------------------------------------------------------------


def find_stores(symbols: SymbolIndex, config: Config, graph: CallGraph) -> frozenset[str]:
    """
    Return the classes of the project whose objects kwik uses as a store of auth sessions.

    They are named in the configuration, given to ``Kwik`` as the store or made by the factory it is given, made by
    what takes the place of the dependency that gives the store, or passed as ``store=`` to a function of kwik.
    """
    finder = _Stores(symbols, graph)
    for site in graph.code.calls:
        if not site.is_quoted:
            finder.read_call(site)
    for target, value in graph.code.stored:
        if isinstance(target, libcst.Subscript):
            keys = [item.slice.value for item in target.slice if isinstance(item.slice, libcst.Index)]
            if len(keys) == 1 and finder.is_dependency(keys[0], value.scope):
                finder.add_made(value.node, value.scope)
        finder.read_table(value.node, value.scope)
    return frozenset(finder.found | {name for name in config.stores if name in symbols.classes})


class _Stores:
    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        self.found: set[str] = set()
        self._symbols = symbols
        self._reader = CallableReader(symbols, graph.code, graph.callers)

    def is_dependency(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is the dependency of kwik that gives the store."""
        return self._symbols.resolve(node, scope) == names.GET_STORE

    def _add(self, node: libcst.BaseExpression, scope: Scope) -> None:
        """Add the classes of the objects an expression may give."""
        things = self._reader.read(node, scope)
        self.found.update(t.name for t in things if t.kind == "instance" and t.name in self._symbols.classes)

    def add_made(self, node: libcst.BaseExpression, scope: Scope) -> None:
        """Add the classes of the objects a call of ``node`` may give."""
        if isinstance(node, libcst.Lambda):
            self._add(node.body, scope)
            return
        for thing in self._reader.read(node, scope):
            if thing.kind == "class":
                self.found.add(thing.name)
            for raw in self._symbols.definitions_of(thing.name, rebound=True) if thing.kind == "function" else ():
                for value in raw.yielded if raw.is_generator else raw.returned:
                    self._add(value, raw.scope)

    def read_table(self, node: libcst.CSTNode, scope: Scope) -> None:
        """Read a dictionary that puts functions in the place of dependencies."""
        for element in node.elements if isinstance(node, libcst.Dict) else ():
            if isinstance(element, libcst.DictElement) and self.is_dependency(element.key, scope):
                self.add_made(element.value, scope)

    def read_call(self, site: Site[libcst.Call]) -> None:
        """Read what a call passes: to ``Kwik``, to a function of kwik, or to one that sets an override."""
        call, scope = site.node, site.scope
        given = {arg.keyword.value: arg.value for arg in call.args if arg.keyword is not None}
        if not given.keys().isdisjoint({names.STORE_OPTION, names.STORE_FACTORY_OPTION}) and self._builds(call, scope):
            if (store := given.get(names.STORE_OPTION)) is not None:
                self._add(store, scope)
            if (factory := given.get(names.STORE_FACTORY_OPTION)) is not None:
                self.add_made(factory, scope)
        if (store := given.get(names.STORE_ARGUMENT)) is not None:
            symbol = self._symbols.manifest.symbols.get(self._symbols.resolve(call.func, scope) or "")
            if symbol is not None and symbol.kind == "function":
                self._add(store, scope)
        for arg in call.args:
            self.read_table(arg.value, scope)
        key, value = argument(call, 1, "name"), argument(call, 2, "value")
        if key is not None and value is not None and self.is_dependency(key, scope):
            self.add_made(value, scope)  # ``monkeypatch.setitem``

    def _builds(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call makes an application of kwik, also from the constructor of a subclass."""
        func = without_subscript(call.func)
        if isinstance(func, libcst.Attribute) and func.attr.value == "__init__":
            parent = self._symbols.super_class(func.value, scope)
            return parent is not None and self._symbols.is_subclass(parent, names.KWIK)
        name = self._symbols.resolve(func, scope)
        return name is not None and self._symbols.is_subclass(name, names.KWIK)


def store_sessions(symbols: SymbolIndex, stores: frozenset[str]) -> dict[str, frozenset[str]]:
    """Return the attributes that hold the session a store is given, by the class that has them."""
    found: dict[str, set[str]] = {}
    for store in sorted(stores):
        for name in symbols.written_attributes(store):
            bindings = [binding for binding, _ in symbols.attribute_bindings(store, name)]
            assigned = [b for b in bindings if isinstance(b, Assigned) and b.value is not None]
            if assigned and all(map(_is_given_session, assigned)):
                for cls in symbols.order_behind(store):
                    if cls in symbols.classes:
                        found.setdefault(cls, set()).add(name)
    return {cls: frozenset(attributes) for cls, attributes in found.items()}


def _is_given_session(binding: Assigned) -> bool:
    is_constructor = binding.scope.kind == "function" and binding.scope.name.endswith(".__init__")
    return is_constructor and isinstance(binding.value, libcst.Name) and binding.value.value == names.STORE_SESSION


def is_store_session(
    node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex, sessions: Mapping[str, frozenset[str]]
) -> bool:
    """Tell whether ``node`` reads, from ``self``, one of the attributes ``store_sessions`` returns."""
    if not sessions or not isinstance(node, libcst.Attribute) or not isinstance(node.value, libcst.Name):
        return False
    cls = symbols.type_of(node.value, scope)
    return cls is not None and any(node.attr.value in sessions.get(base, ()) for base in symbols.order_behind(cls))
