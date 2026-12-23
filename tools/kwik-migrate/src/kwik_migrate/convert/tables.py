"""
Where the project calls a function that it keeps in a table or in an object.

A table is a list, tuple, set or dictionary that is written out, and an object is what a call gives, as
``Spec(handler=load)``. Each expression is read back to what it takes out of them: an item, or the argument that an
attribute of the object has. For an object that only a type shows, these are the arguments of all objects of its class
that are made in sight. So a call of ``spec.handler`` is one of ``load``, and a call of ``spec.prepare`` is not.

A function may also leave the code that is in sight, when a table is given to something, returned or read in a way that
is not known here. What looks at a table, or awaits what it takes out of it, does not count. An object of the project
may go anywhere, since its class shows what reads it; only a parameter without a type, of a function of the project,
hides that. An object of which nothing says what it is may be any: what reads ``handler`` of one may have ``load``.

What code puts in a table later counts like what is written in it: ``HANDLERS[key] = load``, also with a parameter in
the place of the function, as in the decorators that fill one. What a call gives a parameter with a star, as in
``Pipeline(load, store)`` for ``def __init__(self, *steps)``, is a table as well.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from functools import cache, cached_property, partial
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import UNTYPED
from kwik_migrate.convert.inference import (
    FIRST_ITEM,
    PARAMETRIZE,
    WITHOUT_MEMBERS,
    argument,
    parametrized_names,
    without_subscript,
)
from kwik_migrate.convert.scopes import ADDING, Assigned, Derived, Entered, Received
from kwik_migrate.convert.several import SeveralClasses
from kwik_migrate.convert.sites import TABLES
from kwik_migrate.convert.solver import Solver

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph, ValueReference
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

COMPREHENSIONS = (libcst.ListComp, libcst.SetComp, libcst.GeneratorExp, libcst.DictComp)
CONTAINERS = (*TABLES, *COMPREHENSIONS)
"""What has items: a table, or what a comprehension makes of another one."""
WRITTEN_OUT = (*CONTAINERS, libcst.BaseString, libcst.BaseNumber)
"""What is no object with a function as an attribute."""
FILLING = ADDING.keys() - {"put", "put_nowait"}
"""The methods that put something in a table, without those of queues."""
View = Literal["", "values", "items", "pair"]
"""What of a dictionary it is: itself, its ``values()`` or ``items()``, or one of these; ``enumerate`` has pairs too."""


@dataclass(frozen=True)
class Thing:
    """
    What an expression gives: a table, a call that makes an object, or the name of a function in one of them.

    ``scope`` evaluates the ``node``.
    """

    node: libcst.BaseExpression
    scope: Scope
    view: View = ""


@dataclass(frozen=True, eq=False)
class Gone:
    """A place in the code of ``scope`` where ``node`` gives a function to code that is not in sight: to a ``call``."""

    scope: Scope
    node: libcst.BaseExpression
    call: libcst.Call | None


Things = frozenset[Thing]
NOTHING: Things = frozenset()


def _all(found: Iterable[Things]) -> Things:
    return NOTHING.union(*found)


def parameter_of(
    function: RawFunction, call: libcst.Call, node: libcst.BaseExpression, *, is_bound: bool
) -> str | None:
    """
    Return the parameter of a function that a call gives ``node``, None when that is not certain.

    With ``is_bound``, Python fills the first one: the object of a method.
    """
    named = [param.name.value for kind, param in function.parameters if not kind.startswith("var_")]
    by_place = [param.name.value for kind, param in function.parameters if kind.startswith("positional")][is_bound:]
    for place, arg in enumerate(call.args):
        if arg.star:
            return None
        if arg.value is node:
            if arg.keyword is not None:
                return arg.keyword.value if arg.keyword.value in named else None
            return next(iter(by_place[place:]), None)
    return None


def parameter_given(
    function: RawFunction, call: libcst.Call, node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex
) -> str | None:
    """Return the parameter of a function that a call in ``scope`` gives ``node``: of a class, that of ``__init__``."""
    receiver, func = function.scope.receiver, call.func
    is_named = isinstance(func, libcst.Attribute) and func.attr.value == function.node.name.value
    # As in ``Shelf.add(shelf, book)``, where the object is an argument too.
    is_read = is_named and receiver == "instance" and symbols.reads_class(func.value, scope)
    return parameter_of(function, call, node, is_bound=receiver is not None and not is_read)


class Tables:
    """Reads what the tables and objects of a project are used for."""

    def __init__(
        self,
        symbols: SymbolIndex,
        graph: CallGraph,
        handled_by: Callable[[libcst.Call, libcst.BaseExpression, Scope], str | None],
        others: Sequence[ValueReference] = (),
        unsure: Sequence[ValueReference] = (),
    ) -> None:
        """
        Read the code of ``graph``; ``others`` name functions that are not of the project.

        So do those that are ``unsure``, methods of objects of which nothing says what they are.

        ``handled_by`` tells what a function of the project does with one that a call gives it: whether it awaits it, or
        only looks at it.
        """
        self._symbols = symbols
        self._code = graph.code
        self._handled_by = handled_by
        self._classes = SeveralClasses(symbols, graph.code)
        self._awaited: dict[libcst.BaseExpression, Gone] = {}
        """Where a function of the project gets one from a table and awaits it, by the name that puts it there."""
        self._solver: Solver[Things] = Solver(NOTHING, _all)
        references = (*graph.references, *others, *unsure)
        self._named = {reference.node: reference.module for reference in references}
        self._unsure = {reference.node for reference in unsure}
        self._put: dict[object, list[Assigned]] = {}
        """What code puts in the table that a variable or attribute is, each time as a table with that alone."""
        self._filling: set[libcst.Call] = set()
        """The calls that do, as ``HANDLERS.append(load)``."""
        self._filled_elsewhere: list[tuple[libcst.BaseExpression, Scope]] = []
        """What something is put in that is no such table: a parameter may be one."""
        self.put_later: dict[libcst.Name, list[object]] = {}
        """The names in what is put there, each with what stands for its tables."""
        self._under: dict[libcst.BaseExpression, frozenset[str]] = {}
        """For the functions that an object has, the attributes that may have them."""
        self._objects: dict[libcst.BaseExpression, tuple[Scope, list[libcst.Call]]] = {}
        """The calls around each name in what is put in a table later, as ``Spec(load)``, after its scope."""
        self._read_filled()
        self._callers = graph.callers
        self._packages = {name.partition(".")[0] for name in symbols.module_scopes}
        for reference in references:
            scope = symbols.scope_named(reference.holder, reference.module, reference.span)
            if found := self._attributes_with(reference.node, reference.call, scope):
                self._under[reference.node] = found
        self._read_as = frozenset().union(*self._under.values())
        self._unknown: dict[libcst.Attribute, Scope] = {}
        """The reads of such an attribute where no type says what the object is, each with its scope."""
        self._reads_of: dict[str, list[libcst.Attribute]] | None = None
        self._related_to: dict[str, list[str]] = {}
        self._loose: dict[str, list[Gone]] = {}
        self._known: dict[str, list[tuple[Gone, set[str | None]]]] = {}
        self._had: dict[Gone | Things, set[libcst.BaseExpression]] = {}
        self._stars: dict[tuple[libcst.Call, str], libcst.Tuple | libcst.Dict] = {}
        """What the calls give the parameters with a star, by the kind of these."""
        self._made: dict[str, list[Site[libcst.Call]]] = {}
        for site in graph.code.calls:
            if not site.is_quoted and (cls := self._class_of(site.node, site.scope)) is not None:
                self._made.setdefault(cls, []).append(site)
        self._calls: dict[libcst.BaseExpression, list[Site[libcst.Call]]] = {}
        self._asking: dict[libcst.BaseExpression, set[str]] = {}
        self._read_calls()
        self._gone: dict[libcst.BaseExpression, dict[str, list[Gone]]] = {}
        """Where the code of each function gives one of a table away, by the name that puts it there."""
        self._given: dict[libcst.BaseExpression, set[libcst.BaseExpression]] = {}
        self._walked: set[str] = set()
        """The modules that have been read for what leaves them."""

    def _read_filled(self) -> None:
        """Note what the project puts in its tables after they are made."""
        for target, value in self._code.stored:
            if isinstance(target, libcst.Subscript):
                self._fill(target, value.node, value.scope)
        for site in self._code.calls:
            call = site.node
            if site.is_quoted or not isinstance(call.func, libcst.Attribute) or not call.args:
                continue
            holder, method = call.func.value, call.func.attr.value
            # An object in a table may have a method of that name, which gets more than an item.
            if method not in FILLING or (method in {"add", "append", "appendleft"} and len(call.args) > 1):
                continue
            for arg in call.args if ADDING[method] else call.args[-1:]:
                if self._fill(holder, _added_by(method, arg), site.scope):
                    self._filling.add(call)

    def _fill(self, holder: libcst.BaseExpression, value: libcst.BaseExpression, scope: Scope) -> bool:
        """Note that ``holder`` has a value, when it is a table of the project or an item of one, and tell whether."""
        while (table := table_of(holder)) is not None:
            holder, value = table, _item(value)
        name = self.table_name(holder, scope)
        if name is None:
            self._filled_elsewhere.append((holder, scope))
            return False
        self._put.setdefault(name, []).append(Assigned(value, scope))
        is_own = name == (scope, getattr(holder, "value", None))
        for one in names_in(value):
            self.put_later.setdefault(one, []).append(name)
            _, bindings = self._symbols.possible_bindings(one.value, scope)
            if not is_own and any(isinstance(binding, Received) for binding in bindings):
                # What a function is given and keeps for others is followed from there.
                self._named.setdefault(one, scope.module)
        for call in _calls_in(value):
            for one in (name for arg in call.args for name in names_in(arg.value) if _gives(arg.value, name)):
                self._objects[one] = scope, [*_calls_in(value)]
                if found := self._attributes_with(one, call, scope):
                    self._under[one] = found
        return True

    def table_name(self, node: libcst.BaseExpression, scope: Scope) -> object:
        """Return what stands for a variable or attribute that a table is assigned to, None for anything else."""
        symbols, name, bindings = self._symbols, None, []
        resolved = symbols.resolve(node, scope)
        if bindings := [*symbols.variable_bindings(resolved)]:
            name = self._key(resolved)
        elif isinstance(node, libcst.Name):
            binder, bindings = symbols.possible_bindings(node.value, scope)
            name = (binder, node.value)
        elif isinstance(node, libcst.Attribute) and (cls := symbols.type_of(node.value, scope)) in symbols.classes:
            bindings = [binding for binding, _ in symbols.attribute_bindings(cls or "", node.attr.value)]
            owners = [binding.scope.name for binding in bindings if self._is_shared(binding)]  # type: ignore[union-attr]
            name = (next(iter(owners), cls), node.attr.value)
        return name if any(map(self._binds_table, bindings)) else None

    def _key(self, variable: str | None) -> object:
        """Return what stands for a variable: for one of a class, the class and the name, as for any attribute."""
        owner, _, name = (variable or "").rpartition(".")
        return (owner, name) if owner in self._symbols.classes else variable

    def _in_attribute(self, classes: Iterable[str], name: str) -> list[Binding]:
        """Return what gives an attribute of some classes or their objects its value, and what is put in its table."""
        related = dict.fromkeys(one for cls in classes for one in self._related(cls))
        found: list[Binding] = [binding for one in related for binding in self._put.get((one, name), ())]
        return found + [binding for one in related for binding, _ in self._symbols.attribute_bindings(one, name)]

    def _is_shared(self, binding: Binding) -> bool:
        """Tell whether the body of a class makes a table, which is that of all classes that derive from it."""
        match binding:
            case Assigned(value=value, scope=scope) if scope.kind == "class":
                return isinstance(value, CONTAINERS) or (isinstance(value, libcst.Call) and self.copies(value, scope))
        return False

    def _binds_table(self, binding: Binding) -> bool:
        match binding:
            case Assigned(value=libcst.Call() as call, scope=scope):
                return self.makes_table(call, scope)
            case Assigned(value=value):
                return isinstance(value, CONTAINERS)
        return False

    def _read_calls(self) -> None:
        """Note what each call of the project calls, and what it asks about."""
        for site in self._code.calls:
            if site.is_quoted:
                continue
            for thing in self._read(site.node.func, site.scope):
                if isinstance(thing.node, libcst.Name | libcst.Attribute | libcst.Lambda):
                    self._calls.setdefault(thing.node, []).append(site)
            if self._symbols.resolve(site.node.func, site.scope) in names.ASKS_FOR_COROUTINE:
                asked, askers = self._asked(site)
                for thing in asked:
                    self._asking.setdefault(thing.node, set()).update(askers)
        for read in self._code.reads:
            if read.node.attr.value in self._read_as:
                self._read(read.node, read.scope)

    def _asked(self, site: Site[libcst.Call]) -> tuple[Things, set[str]]:
        """
        Return what a call asks about, and the functions that know the answer.

        For a constructor, these are all methods of the class: it keeps the answer, or it asks for nothing. It may ask
        about the parameter that it keeps as an attribute.
        """
        asked = _all(self._read(arg.value, site.scope) for arg in site.node.args)
        cls, _, method = site.caller.rpartition(".")
        if method != "__init__" or cls not in self._symbols.classes:
            return asked, {site.caller}
        named = {node.value for arg in site.node.args if isinstance(node := _innermost(arg.value), libcst.Name)}
        for name in self._symbols.written_attributes(cls):
            for binding, _ in self._symbols.attribute_bindings(cls, name):
                if isinstance(binding, Assigned) and isinstance(binding.value, libcst.Name):
                    asked |= self._of_objects(cls, name) if binding.value.value in named else NOTHING
        family = self._symbols.family(cls)
        return asked, {f"{one}.{name}" for one in family for name in self._symbols.defined_names(one)}

    # -- the questions -----------------------------------------------------------------------------------------

    def put_in(self, node: libcst.BaseExpression) -> list[libcst.Name]:
        """Return the names in some code that put a function in a table, of which the questions below can be asked."""
        return [name for name in names_in(node) if name in self._named]

    def calls_of(self, name: libcst.BaseExpression) -> Sequence[Site[libcst.Call]]:
        """Return the calls of the function that ``name`` puts in a table, an object or a variable, from there."""
        return self._calls.get(name, ())

    def is_compared(self, name: libcst.BaseExpression) -> bool:
        """
        Tell whether code compares the function that ``name`` puts in a table, or looks for one among the items.

        It does not count when the code calls what it compares with them, as in ``if rule in RULES: rule(book)``, and
        does not await the call. Nor does it when an attribute of a class has the table and a base of the class is not
        in sight, which may call what is in it.
        """
        return name in self._compared and not any(
            self._is_open_class(owner) for owner, _ in self._holders.get(name, ())
        )

    def _is_open_class(self, name: str) -> bool:
        """Tell whether a class of the project, or one that derives from it, has a base that is not in sight."""
        known = self._symbols.classes.keys() | WITHOUT_MEMBERS
        return name in known and any(not known.issuperset(self._symbols.mro(one)) for one in self._symbols.family(name))

    @cached_property
    def _compared(self) -> set[libcst.BaseExpression]:
        """
        The names of these functions; ``key in handlers`` looks for a key of a dictionary, and for none of them.

        What a test compares says nothing of a table of the application: other code has that for a reason.
        """
        found, in_tests = list[Things](), list[Things]()
        called = {
            (site.scope, site.node.func.value)
            for site in self._code.calls
            if isinstance(site.node.func, libcst.Name) and site.node not in self._code.awaited
        }
        for site in (site for site in self._code.comparisons if not site.is_quoted):
            sides = [site.node.left, *(target.comparator for target in site.node.comparisons)]
            if any(isinstance(side, libcst.Name) and (site.scope, side.value) in called for side in sides):
                continue
            compared = in_tests if site.module in self._symbols.test_modules else found
            for target in site.node.comparisons:
                things = self._read(target.comparator, site.scope)
                is_among = isinstance(target.operator, libcst.In | libcst.NotIn)
                compared += [self._each(thing, None) for thing in things] if is_among else [things]
            compared.append(self._read(site.node.left, site.scope))
        own = {thing for thing in _all(in_tests) if thing.scope.module in self._symbols.test_modules}
        return {thing.node for thing in _all(found) | own}

    @cached_property
    def made_elsewhere(self) -> dict[Site[libcst.Call], list[str]]:
        """The calls that make an object of a class which a table or a variable has, each with the classes."""
        found: dict[Site[libcst.Call], list[str]] = {}
        for name, cls in self._of_classes.items():
            for site in self.calls_of(name):
                found.setdefault(site, []).append(cls)
        return {site: sorted({*classes}) for site, classes in found.items()}

    def classes_made(self, node: libcst.BaseExpression, scope: Scope) -> set[str]:
        """Return the classes of an object when all calls that may make it are in ``made_elsewhere``."""
        made = {site.node: classes for site, classes in self.made_elsewhere.items()}
        calls = {thing.node for thing in self._read(node, scope) if not thing.view} if made else set()
        return {cls for call in calls for cls in made[call]} if calls <= made.keys() else set()

    def asked_by(self, name: libcst.BaseExpression) -> set[str]:
        """Return the functions that ask whether it is a coroutine function."""
        return self._asking.get(name, set())

    def given_away(self, name: libcst.BaseExpression, *, without: AbstractSet[str]) -> Gone | None:
        """Return the first place where it goes to code that is not in sight, but for the functions ``without``."""
        modules = self._modules_with(name) - self._walked
        self._walked |= modules
        if modules:
            _Uses(self, self._gone).read(modules)
        found = [gone for holder, (gone, *_) in self._gone.get(name, {}).items() if holder not in without]
        return min(found, key=self._place, default=None)

    def given_to(self, name: libcst.BaseExpression) -> list[tuple[libcst.Call, libcst.BaseExpression]]:
        """Return the calls that get the function itself from there, as of a thread, each with that argument."""
        self.given_away(name, without=frozenset())  # reads the modules
        gone = sorted((one for some in self._gone.get(name, {}).values() for one in some), key=self._place)
        found = [(one.call, one.node) for one in gone if one.call is not None and self.gives(one.node, one.scope, name)]
        return [*self._in_partial.get(name, ()), *found]

    @cached_property
    def _in_partial(self) -> dict[libcst.BaseExpression, list[tuple[libcst.Call, libcst.BaseExpression]]]:
        """The calls of ``partial``, by the names that put their functions in a table."""
        found: dict[libcst.BaseExpression, list[tuple[libcst.Call, libcst.BaseExpression]]] = {}
        for site in self._code.calls:
            if not site.is_quoted and self._symbols.resolve(site.node.func, site.scope) == names.PARTIAL:
                given = argument(site.node, 0) or site.node.func
                for thing in self._read(given, site.scope):
                    found.setdefault(thing.node, []).append((site.node, given))
        return found

    def _related(self, cls: str) -> list[str]:
        """Return the classes that may share their attributes with one: the bases of all that an object of it may be."""
        if cls not in self._related_to:
            symbols = self._symbols
            found = dict.fromkeys(base for one in symbols.family(cls) for base in symbols.order_behind(one))
            self._related_to[cls] = [*dict.fromkeys((cls, *found))]
        return self._related_to[cls]

    def read_elsewhere(self, name: libcst.BaseExpression) -> tuple[Gone, str] | None:
        """
        Return a place that may take a function out of its table where that is not followed.

        ``name`` puts it there. The place reads the attribute that has the table, which comes with it, of an object that
        may be the one with it, or gives such an object to code that is not in sight: then there is no attribute.

        Not seen: a read by ``__dict__``, ``attrgetter``, ``popitem`` or a pattern, one of an object with a protocol as
        its type, and an object that is set on one of a library, but for the state of an application. Nor is a library
        that gets a table which is written with objects that have the function, or by ``dict(a=load)``.
        """
        inside = frozenset(self.attributes_with(name))  # these have the function, and not its table
        if named := sorted(inside & self._read_by_name.keys()):
            return self._read_by_name[named[0]], named[0]
        holders = sorted(one for one in self._holders.get(name, ()) if one[1] not in inside)
        related = {base for cls, _ in holders if cls in self._symbols.classes for base in self._related(cls)}
        for attribute in dict.fromkeys(attribute for _, attribute in holders):
            if (gone := self._loose_read(attribute, name) or self._lost_read(attribute, related, name)) is not None:
                return gone, attribute
        given = [gone for cls in related if (gone := self._given_objects.get(cls)) is not None]
        calls = [call for one in self._names_of(name) if one in self._objects for call in self._objects[one][1]]
        given += [gone for call in calls for gone, *_ in self._gone.get(call, {}).values() if gone.call is not None]
        return (min(given, key=self._place), "") if given else None

    @cached_property
    def _by_attribute(self) -> dict[str, list[Gone]]:
        """The reads of each attribute, by its name, in the order of the source."""
        found: dict[str, list[Gone]] = {}
        for read in self._code.reads:
            found.setdefault(read.node.attr.value, []).append(Gone(read.scope, read.node, None))
        return {name: sorted(reads, key=self._place) for name, reads in found.items()}

    def _loose_read(self, attribute: str, name: libcst.BaseExpression) -> Gone | None:
        """
        Return the first read of an attribute where it is not known what the object is, also by ``getattr``.

        ``self.commit = session.commit`` reads another object where it names the function.
        """
        if attribute not in self._loose:
            reads = self._by_attribute.get(attribute, ())
            self._loose[attribute] = [one for one in reads if self._is_loose(one.node.value, one.scope)]  # type: ignore[attr-defined]
        found = (one for one in self._loose[attribute] if one.node is not name)
        return next(found, None) or self._read_by_name.get(attribute)

    @cached_property
    def _read_by_name(self) -> dict[str, Gone]:
        """The first call of ``getattr`` with each name."""
        found: dict[str, list[Gone]] = {}
        for site in self._code.calls:
            match site.node.args:
                case [_, libcst.Arg(value=libcst.SimpleString() as text), *_] if (
                    self._symbols.resolve(site.node.func, site.scope) == "builtins.getattr"
                ):
                    found.setdefault(str(text.evaluated_value), []).append(Gone(site.scope, site.node, None))
        return {name: min(calls, key=self._place) for name, calls in found.items()}

    def _lost_read(self, attribute: str, related: AbstractSet[str], name: libcst.BaseExpression) -> Gone | None:
        """Return the first read of an attribute of ``related`` classes that is not seen to have what ``name`` puts."""
        if attribute not in self._known:
            self._known[attribute] = [
                (read, {*self._symbols.classes_read(holder, read.scope)[0], self._symbols.type_of(holder, read.scope)})
                for read in self._by_attribute.get(attribute, ())
                for holder in [read.node.value]  # type: ignore[attr-defined]
            ]
        for read, classes in self._known[attribute]:
            if related.isdisjoint(classes):
                continue
            if read not in self._had:
                things = self._read(read.node, read.scope)
                if things not in self._had:  # most reads of one table give the same
                    self._had[things] = {thing.node for thing in self.all_in(things, with_objects=True)}
                self._had[read] = self._had[things]
            if name not in self._had[read]:
                return read
        return None

    def _is_loose(self, holder: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether nothing says what an object is whose attribute is read: it is no module or class either."""
        symbols, name = self._symbols, self._symbols.resolve(holder, scope) or ""
        is_named = name in symbols.module_scopes or name in symbols.functions or symbols.reads_class(holder, scope)
        # What is kept in the state of an application is named after its class.
        is_outside = bool(name) and name.partition(".")[0] not in self._packages and ".state." not in name
        is_known = is_named or is_outside or not self._has_no_type(holder, scope)
        return not is_known and not self._is_foreign(holder, scope, set())

    def _has_no_type(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether the type of an object says nothing, as ``Any``, or is not known."""
        type_ = self._symbols.type_of(node, scope)
        return type_ is None or type_ in UNTYPED

    @cached_property
    def _given_objects(self) -> dict[str, Gone]:
        """The first call that gives each class of the project, or an object of it, to code that is not in sight."""
        found: dict[str, list[Gone]] = {}
        for site in self._code.calls:
            call, scope = site.node, site.scope
            is_own = self.is_open(call, scope) or self.is_known(call, scope)
            if site.is_quoted or is_own or call in self._filling or self.is_looked_at(call, scope):
                continue
            for arg in call.args:
                items = [arg.value, *(one.value for one in getattr(arg.value, "elements", ()))]
                classes = {self._symbols.type_of(item, scope) or "" for item in items}
                classes |= {cls for item in items for cls in self._symbols.classes_read(item, scope)[0]}
                for cls in classes & self._symbols.classes.keys():
                    found.setdefault(cls, []).append(Gone(scope, arg.value, call))
        return {cls: min(gone, key=self._place) for cls, gone in found.items()}

    def awaited_at(self, name: libcst.BaseExpression) -> Gone | None:
        """Return a place that gives it to a function which awaits it, once ``given_away`` has been asked for it."""
        return self._awaited.get(name)

    def _place(self, gone: Gone) -> tuple[str, int, int]:
        span = self._symbols.span_of(gone.scope.module, gone.node)
        return gone.scope.module, span.line, span.column

    def attributes_with(self, name: libcst.BaseExpression) -> Sequence[str]:
        """Return the attributes that an object has the function under which ``name`` gives it."""
        return sorted({attribute for one in self._names_of(name) for attribute in self._under.get(one, ())})

    def _names_of(self, name: libcst.BaseExpression) -> list[libcst.BaseExpression]:
        """Return a name of a function, with those under which an object in a table gets it, as in a loop."""
        return [name, *self._given_as.get(name, ())]

    @cached_property
    def _given_as(self) -> dict[libcst.BaseExpression, list[libcst.BaseExpression]]:
        """The names in what is put in a table later, by what each of them stands for."""
        found: dict[libcst.BaseExpression, list[libcst.BaseExpression]] = {}
        for one, (scope, _) in self._objects.items():
            for thing in self._read(one, scope):
                found.setdefault(thing.node, []).append(one)
        return found

    def unknown_reads(self, attribute: str) -> Sequence[libcst.Attribute]:
        """Return the reads of an attribute of objects of which nothing says what they are."""
        if self._reads_of is None:
            self._reads_of = {}
            for node, scope in self._unknown.items():
                # When it was read first, not all of its tables may have been.
                if self.is_unknown(node.value, scope) and not self._is_in_sight(node, scope):
                    self._reads_of.setdefault(node.attr.value, []).append(node)
        return self._reads_of.get(attribute, ())

    def _is_in_sight(self, node: libcst.Attribute, scope: Scope) -> bool:
        """Tell whether an attribute is one of an object whose construction gives it, in sight."""
        things = self._read(node.value, scope)
        return bool(self._classes_made(things)) or any(
            node.attr.value in self._attributes_of(thing.node, arg, thing.scope)
            for thing in things
            if isinstance(thing.node, libcst.Call) and not thing.view
            for arg in thing.node.args
        )

    def _classes_of_unknown(self, node: libcst.Attribute, holders: Things, scope: Scope) -> set[str]:
        """Return the classes of an object without a type, by an annotation of its container or of its function."""
        if node.attr.value not in self._read_as:
            return set()
        return self._classes_made(holders) | self._classes.classes(node.value, scope)

    def _classes_made(self, things: Things) -> set[str]:
        """Return the classes of the project that functions are annotated to give an object of, for calls of them."""
        calls = [
            (thing.node, thing.scope) for thing in things if isinstance(thing.node, libcst.Call) and not thing.view
        ]
        found = {self._symbols.type_of(*call) for call in calls if self._class_of(*call) is None}
        return {cls for cls in found if cls is not None and cls in self._symbols.classes}

    def _attributes_with(self, node: libcst.BaseExpression, call: libcst.Call | None, scope: Scope) -> frozenset[str]:
        """Return the attributes that have a function which a call gives to the constructor of an object."""
        while call is not None and self._passed_through(call, scope) is node:
            node, call = call, self._code.receivers.get(call)
        if call is None or self.is_open(call, scope):
            return frozenset()
        return frozenset(
            name for arg in call.args if _gives(arg.value, node) for name in self._attributes_of(call, arg, scope)
        )

    def _modules_with(self, name: libcst.BaseExpression) -> set[str]:
        """
        Return the modules that may give a function away which ``name`` puts somewhere.

        These are its own, those that have the name of an attribute or of a variable with it, and those with a function
        that gets a table with it.
        """
        unknown = self._unknown.get(name)  # type: ignore[call-overload]
        own = self._named[name] if unknown is None else unknown.module
        words = {*self._under.get(name, ()), *(word for _, word in self._holders.get(name, ()))}
        return {own, *self._getting.get(name, ())} | {
            module for module, others in self._code.words.items() if not words.isdisjoint(others)
        }

    @cached_property
    def _holders(self) -> dict[libcst.BaseExpression, set[tuple[str, str]]]:
        """The variables of modules and attributes that have what is put somewhere, each after its module or class."""
        scopes = [*self._symbols.module_scopes.values(), *(cls.scope for cls in self._symbols.classes.values())]
        bindings = [
            ((scope.name, name), binding) for scope in scopes for name, own in scope.bindings.items() for binding in own
        ]
        for cls in self._symbols.classes:
            for name in self._symbols.written_attributes(cls):
                bindings += [((cls, name), binding) for binding, _ in self._symbols.attribute_bindings(cls, name)]
        for key, put in self._put.items():
            owner, name = key if isinstance(key, tuple) else str(key).rpartition(".")[::2]
            if getattr(owner, "kind", "") != "function":
                bindings += [((getattr(owner, "name", owner), name), binding) for binding in put]
        given = [(holder, self._bound(binding)) for holder, binding in bindings]
        for cls, sites in self._made.items():
            for site in sites:
                for arg in site.node.args:
                    names_ = self._attributes_of(site.node, arg, site.scope)
                    given += [((cls, name), self._read(arg.value, site.scope)) for name in names_]
        found: dict[libcst.BaseExpression, set[tuple[str, str]]] = {}
        for holder, things in given:
            for thing in self.all_in(things, with_objects=True):
                found.setdefault(thing.node, set()).add(holder)
        return found

    @cached_property
    def _getting(self) -> dict[libcst.BaseExpression, set[str]]:
        """The modules with functions that get a table with what is put somewhere."""
        found: dict[libcst.BaseExpression, set[str]] = {}
        for function in self._callers:
            for position in range(len(function.parameters)):
                for thing in self.all_in(self._from_callers(function, position), with_objects=True):
                    found.setdefault(thing.node, set()).add(function.scope.module)
        return found

    def classes_in(self, holder: libcst.BaseExpression, scope: Scope) -> set[str] | None:
        """Return the classes of all objects that a table of the project has, None when that is not certain."""
        if not isinstance(holder, CONTAINERS) and self.table_name(holder, scope) is None:
            return None
        tables = self._read(holder, scope)
        if not self._changed.isdisjoint(thing.node for thing in tables):
            return None
        items = [(item.value, thing.scope) for thing in tables for item in getattr(thing.node, "elements", ())]
        found = {self._symbols.type_of(*item) or "" for item in items}
        is_whole = all(isinstance(thing.node, TABLES) for thing in tables)
        return found if is_whole and found and found <= self._symbols.classes.keys() else None

    def classes_given(self, node: libcst.BaseExpression, scope: Scope) -> set[str]:
        """Return the classes of the project of which an expression may give an object that is made in sight."""
        things = [thing for thing in self._read(node, scope) if isinstance(thing.node, libcst.Call) and not thing.view]
        return {cls for thing in things if (cls := self._class_of(thing.node, thing.scope)) is not None}

    @cached_property
    def _changed(self) -> set[libcst.BaseExpression]:
        """The tables that a call gets, or that are filled under another name: they may have more than is seen."""
        looking = names.SAME_ITEMS.keys() | names.JOINED_ITEMS | names.MAKES_TABLE | FIRST_ITEM | {PARAMETRIZE}
        given = [*self._filled_elsewhere]
        for site in self._code.calls:
            call, scope = site.node, site.scope
            is_same = self._symbols.resolve(call.func, scope) in looking or call in self._filling
            if site.is_quoted or is_same or self.is_looked_at(call, scope):
                continue
            for arg in call.args:
                # A function of the project has it as its parameter, and what that one does with it is read there.
                if not self._is_received(call, arg, scope):
                    items = [arg.value, *(one.value for one in getattr(arg.value, "elements", ()))]
                    given += [(one, scope) for one in items if isinstance(one, libcst.Name | libcst.Attribute)]
        return {thing.node for one in given for thing in self._read(*one)}

    def _is_received(self, call: libcst.Call, arg: libcst.Arg, scope: Scope) -> bool:
        """Tell whether a function of the project gets an argument as a parameter that is followed."""
        definitions = self._symbols.definitions_behind(call.func, scope)
        return len(definitions) == 1 and self._parameter(definitions[0], call, arg.value) is not None

    # -- what an expression gives ------------------------------------------------------------------------------

    def _class_of(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return the class of the project that a call makes an object of."""
        name = self._symbols.resolve(without_subscript(call.func), scope)
        return name if name in self._symbols.classes else None

    def _read(self, node: libcst.BaseExpression, scope: Scope) -> Things:
        """Return everything that an expression may give, as far as it is followed."""
        if not isinstance(node, READ):
            return NOTHING
        return self._solver.solve((node, scope), lambda: self._compute(node, scope))

    def _compute(self, node: libcst.BaseExpression, scope: Scope) -> Things:  # noqa: PLR0911
        match node:
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                return self._read(left, scope) | self._read(right, scope)
            case libcst.NamedExpr(value=value):
                return self._read(value, scope)
            case libcst.Name():
                return self._of_name(node, scope)
            case libcst.Attribute():
                return self._of_attribute(node, scope)
            case libcst.Subscript(value=value, slice=[libcst.SubscriptElement(slice=part)]):
                holders = self._read(value, scope)
                index = part.value if isinstance(part, libcst.Index) else None
                place = index.evaluated_value if isinstance(index, libcst.Integer) else None
                return holders if index is None else _all(self._item(holder, place) for holder in holders)
            case libcst.Call():
                return self._of_call(node, scope)
        return frozenset({Thing(node, scope)}) if isinstance(node, (*CONTAINERS, libcst.Lambda)) else NOTHING

    @cached_property
    def _of_classes(self) -> dict[libcst.BaseExpression, str]:
        """The names of classes of the project that are values, each with the class."""
        named = ((site.node, self._symbols.resolve(site.node, site.scope)) for site, _, _ in self._code.named)
        return {node: cls for node, cls in named if cls in self._symbols.classes}

    def _own(self, node: libcst.Name | libcst.Attribute, scope: Scope) -> Things:
        return frozenset({Thing(node, scope)}) if node in self._named or node in self._of_classes else NOTHING

    def _of_name(self, node: libcst.Name, scope: Scope) -> Things:
        """Return what a name is bound to; in a loop over its values, that is what this loop gives."""
        binder, bindings = self._symbols.possible_bindings(node.value, scope)
        loop = self._code.loops.get(node)
        if loop is None and self._code.is_bound(node):
            return NOTHING  # the parameter of a lambda
        looped = [binding for binding in bindings if isinstance(binding, Derived) and binding.source is loop]
        if looped and all(isinstance(binding, Derived) for binding in bindings):
            bindings = looped
        elif binder is None or binder.kind != "function":
            bindings = [*looped, *self._symbols.variable_bindings(self._symbols.resolve(node, scope))]
        variable = self._key(self._symbols.resolve(node, scope))
        put = self._put.get(variable, ()) or self._put.get((binder, node.value), ())
        return self._own(node, scope) | _all(map(self._bound, (*bindings, *put)))

    def _of_attribute(self, node: libcst.Attribute, scope: Scope) -> Things:
        name, holders = node.attr.value, self._read(node.value, scope)
        resolved = self._symbols.resolve(node, scope)
        bindings = [*self._symbols.variable_bindings(resolved), *self._put.get(resolved, ())]
        bindings += self._in_attribute(self._symbols.classes_read(node.value, scope)[0], name)
        found = self._own(node, scope) | _all(self._attribute(holder, name) for holder in holders)
        if name == "__call__":
            found |= holders
        if (cls := self._symbols.type_of(node.value, scope)) in self._symbols.classes and cls is not None:
            bindings += self._in_attribute([cls], name)
            found |= self._solver.solve((cls, name), lambda: self._of_objects(cls, name))
        elif classes := self._classes_of_unknown(node, holders, scope):
            for one in sorted(classes):
                found |= self._solver.solve((one, name), partial(self._of_objects, one, name))
        elif (
            name in self._read_as
            and (node not in self._named or node in self._unsure)
            and self.is_unknown(node.value, scope)
        ):
            self._unknown[node] = scope
            found |= {Thing(node, scope)}
        return found | _all(map(self._bound, bindings))

    def is_unknown(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether nothing says what an object is: it is no module or class either."""
        name = self._symbols.resolve(node, scope)
        is_object = name is None or bool(self._symbols.variable_bindings(name))
        return is_object and self._has_no_type(node, scope) and not self._is_foreign(node, scope, set())

    def _is_foreign(self, node: libcst.BaseExpression, scope: Scope, seen: set[object]) -> bool:
        """
        Tell whether an expression certainly gives no object of the project.

        That is so for a container, text or number that is written out, or a copy of one, for what a class of a library
        makes, for an item of a container that has nothing else, and for a variable with nothing else. A class is known
        by its name, which begins with a capital letter.

        A variable may be made of itself, as in ``rows = rows or []``: what is in ``seen`` is being asked already, and
        its other values decide.
        """
        if (node, scope) in seen:
            return True
        seen.add((node, scope))
        match node:
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                found = self._is_foreign(left, scope, seen) and self._is_foreign(right, scope, seen)
            case libcst.Name() if self._code.is_bound(node):  # by a comprehension, or by a lambda
                found = node in self._code.loops and self._has_foreign(self._code.loops[node], scope, seen)
            case libcst.Name(value=value):
                bindings = self._symbols.variable_bindings(self._symbols.resolve(node, scope))
                bindings = bindings or self._symbols.possible_bindings(value, scope)[1]
                found = bool(bindings) and all(self._binds_foreign(binding, seen) for binding in bindings)
            case libcst.Subscript(value=holder):
                found = self._has_foreign(holder, scope, seen)
            case libcst.Call(func=libcst.Attribute(value=copied, attr=libcst.Name(value="copy"))):
                found = self._is_foreign(copied, scope, seen)
            case libcst.Call(func=func):
                name = self._symbols.resolve(without_subscript(func), scope) or ""
                module, _, last = name.rpartition(".")
                is_outside = bool(module) and module.partition(".")[0] not in self._packages
                found = name in names.MAKES_NO_OBJECT or (is_outside and last[:1].isupper())
            case _:
                found = isinstance(node, WRITTEN_OUT)
        return found

    def _has_foreign(self, holder: libcst.BaseExpression, scope: Scope, seen: set[object]) -> bool:
        """Tell the same for the items of a container: it is written out, with all that is in it."""
        tables = self._read(holder, scope)
        items = [(item.value, thing.scope) for thing in tables for item in getattr(thing.node, "elements", ())]
        is_whole = bool(items) and all(isinstance(thing.node, TABLES) for thing in tables)
        return is_whole and self._is_foreign(holder, scope, seen) and all(self._is_foreign(*one, seen) for one in items)

    def _binds_foreign(self, binding: Binding, seen: set[object]) -> bool:
        match binding:
            case Assigned(value=value, scope=scope):
                return value is not None and self._is_foreign(value, scope, seen)
            case Entered(context=context, scope=scope):
                return self._is_foreign(context, scope, seen)
            case Received(function=function, position=position):
                type_ = self._symbols.function_of[function.scope].parameters[position].type
                is_typed = type_ is not None and type_ not in self._symbols.classes and type_ not in UNTYPED
                return function.parameters[position][0].startswith("var_") or is_typed
            case Derived(source=source, scope=scope, path=(None,)):
                return self._has_foreign(source, scope, seen)
        return False

    def _of_objects(self, cls: str, name: str) -> Things:
        """Return what an attribute may be of an object of a class, by all that are made in sight."""
        made = [site for one in self._symbols.family(cls) for site in self._made.get(one, ())]
        return _all(self._attribute(Thing(site.node, site.scope), name) for site in made)

    def _of_call(self, call: libcst.Call, scope: Scope) -> Things:
        """Return what a method of a table takes out of it, what ``partial`` is given, or else the call itself."""
        passed = self._passed_through(call, scope)
        if passed is not None:
            return self._read(passed, scope)
        if self._symbols.resolve(call.func, scope) in FIRST_ITEM and call.args:
            return _all(self._each(thing, None) for thing in self._read(call.args[0].value, scope))
        if isinstance(call.func, libcst.Attribute):
            tables = [thing for thing in self._read(call.func.value, scope) if isinstance(thing.node, CONTAINERS)]
            method = call.func.attr.value
            if tables and method in names.ITEM_METHODS:
                default = argument(call, 1) if method in names.WITH_DEFAULT else None
                other = NOTHING if default is None else self._read(default, scope)
                return other | _all(self._item(table, None) for table in tables)
            if tables and method in {"values", "items"}:
                return frozenset(replace(table, view=method) for table in tables)  # type: ignore[arg-type]
            if tables:
                return frozenset(tables) if method == "copy" else NOTHING
        return frozenset({Thing(call, scope)})

    def _passed_through(self, call: libcst.Call, scope: Scope) -> libcst.BaseExpression | None:
        """Return the argument that a call of ``partial``, ``cast`` or the like gives back, or calls in its place."""
        callee = self._symbols.resolve(call.func, scope) or ""
        place = 0 if callee == names.PARTIAL else names.WRAPPER_ARGUMENTS.get(callee)
        return None if place is None else argument(call, place)

    def _bound(self, binding: Binding) -> Things:
        match binding:
            case Assigned(value=value, scope=scope) if value is not None:
                return self._read(value, scope)
            case Derived(source=source, scope=scope, path=path):
                found = self._read(source, scope)
                for place in path:
                    found = _all(self._each(thing, place) for thing in found)
                return found
            case Received(function=function, position=position):
                return self._parametrized(function, position) | self._from_callers(function, position)
        return NOTHING

    def _from_callers(self, function: RawFunction, position: int) -> Things:
        """Return the tables that the calls in sight give a parameter, and the one that it has without them."""

        def compute() -> Things:
            kind, param = function.parameters[position]
            name = param.name.value
            if kind.startswith("var_"):
                calls = [(one.call, one.scope) for one in self._callers.get(function, ()) if one.call is not None]
                return frozenset(Thing(self._gathered(function, call, kind), scope) for call, scope in calls)
            given = [
                self._read(arg.value, passing.scope)
                for passing in self._callers.get(function, ())
                for arg in (() if passing.call is None else passing.call.args)
                if passing.call is not None and self._parameter(function, passing.call, arg.value) == name
            ]
            given += [] if param.default is None else [self._read(param.default, function.enclosing)]
            return frozenset(thing for thing in _all(given) if isinstance(thing.node, CONTAINERS))

        return self._solver.solve(("given", function, position), compute)

    def _gathered(self, function: RawFunction, call: libcst.Call, kind: str) -> libcst.Tuple | libcst.Dict:
        """Return the tuple or dictionary that a call gives a parameter with a star or two."""
        if (call, kind) not in self._stars:
            places = [kind for kind, _ in function.parameters if kind.startswith("positional")]
            named = {param.name.value for kind, param in function.parameters if kind in {"positional", "keyword_only"}}
            args = [arg for arg in call.args if arg.keyword is None and arg.star != "**"]
            first = len(places) - self._is_bound(function, call)
            items = [libcst.StarredElement(arg.value) if arg.star else libcst.Element(arg.value) for arg in args]
            rest = [item for place, item in enumerate(items) if place >= first or args[place].star]
            others = [
                libcst.StarredDictElement(arg.value)
                if arg.keyword is None
                else libcst.DictElement(libcst.SimpleString(repr(arg.keyword.value)), arg.value)
                for arg in call.args
                if arg.star == "**" or (arg.keyword is not None and arg.keyword.value not in named)
            ]
            self._stars[call, kind] = libcst.Tuple(rest) if kind == "var_positional" else libcst.Dict(others)
        return self._stars[call, kind]

    def is_gathered(self, call: libcst.Call | None, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a function of the project gets an argument among those that a parameter with a star has."""
        if call is None:
            return False
        found = self._run_by(call, scope)
        if len(found) != 1 or self._symbols.function_of[found[0].scope].decorators:
            return False
        is_plain = parameter_of(found[0], call, node, is_bound=self._is_bound(found[0], call)) is not None
        return not is_plain and self._parameter(found[0], call, node) is not None

    def _run_by(self, call: libcst.Call, scope: Scope) -> Sequence[RawFunction]:
        """Return the definitions of the function that a call runs, also of the constructor of a class."""
        constructor = self._symbols.find_method(self._class_of(call, scope) or "", "__init__")
        return self._symbols.definitions_of(constructor or "") or self._symbols.definitions_behind(call.func, scope)

    def _is_bound(self, function: RawFunction, call: libcst.Call) -> bool:
        """Tell whether Python fills the first parameter: so it does for the constructor of a class that is called."""
        is_made = function.node.name.value == "__init__"
        return function.scope.owner is not None and (is_made or isinstance(call.func, libcst.Attribute))

    def _parameter(self, function: RawFunction, call: libcst.Call, node: libcst.BaseExpression) -> str | None:
        """Return the parameter that gets an argument, also one with a star."""
        found = parameter_of(function, call, node, is_bound=self._is_bound(function, call))
        if found is not None:
            return found
        stars = [(kind, param.name.value) for kind, param in function.parameters if kind.startswith("var_")]
        gathered = ((name, self._gathered(function, call, kind)) for kind, name in stars)
        return next((name for name, table in gathered if any(one.value is node for one in table.elements)), None)

    def _parametrized(self, function: RawFunction, position: int) -> Things:
        """Return what ``pytest.mark.parametrize`` gives a parameter of a test, also through its class."""
        name, scope = function.parameters[position][1].name.value, function.enclosing
        found = NOTHING
        marks = [*function.node.decorators]
        if (cls := self._symbols.classes.get(scope.name)) is not None and cls.scope is scope:
            marks += cls.node.decorators
        for decorator in marks:
            call = decorator.decorator
            if not isinstance(call, libcst.Call) or self._symbols.resolve(call.func, scope) != PARAMETRIZE:
                continue
            given, values = parametrized_names(call), argument(call, 1, "argvalues")
            if given is None or name not in given or values is None:
                continue
            rows = _all(self._each(thing, None) for thing in self._read(values, scope))
            is_row = len(given) > 1
            found |= _all(
                self._each(row, given.index(name)) if is_row or self._is_param(row) else frozenset({row})
                for row in rows
            )
        return found

    def _is_param(self, thing: Thing) -> bool:
        call = thing.node
        return isinstance(call, libcst.Call) and self._symbols.resolve(call.func, thing.scope) == names.PYTEST_PARAM

    # -- what is in a thing ------------------------------------------------------------------------------------

    def _item(self, thing: Thing, place: int | None) -> Things:
        """
        Return what ``thing[key]`` gives: any item, or the one at a ``place`` of a tuple.

        A table may be made of itself, as in ``rows = [*rows, row]``: this is a question of its own, like ``_each``.
        """
        return self._solver.solve(("item", thing, place), lambda: self._find_item(thing, place))

    def _find_item(self, thing: Thing, place: int | None) -> Things:
        match thing.node:
            case libcst.Dict() | libcst.DictComp() if not thing.view:
                return self._each(replace(thing, view="values"), None)
            case libcst.List() | libcst.Set() | libcst.Tuple() | libcst.ListComp():
                return self._each(thing, place if isinstance(thing.node, libcst.Tuple) else None)
            case libcst.Call() if self._fields(thing):
                return self._each(thing, place)
            case libcst.Call(args=args) if not thing.view:  # what is made of another table, as ``dict(...)`` is
                named = [arg for arg in args if arg.keyword is not None and self.copies(thing.node, thing.scope)]
                return _all(self._read(arg.value, thing.scope) for arg in named) | _all(
                    self._item(table, place) for arg in args for table in self._tables_in(arg, thing.scope)
                )
        return self._each(thing, place) if thing.view == "pair" else NOTHING

    def _each(self, thing: Thing, place: int | None) -> Things:
        """Return what a loop over a thing gives, or an unpacking: the item at a ``place``, or any."""
        return self._solver.solve(("each", thing, place), lambda: self._find_each(thing, place))

    def _find_each(self, thing: Thing, place: int | None) -> Things:
        node, scope = thing.node, thing.scope
        match node:
            case libcst.Dict() | libcst.DictComp():
                if thing.view == "items":
                    return frozenset({replace(thing, view="pair")})
                is_value = thing.view == "values" or (thing.view == "pair" and place != 0)
                return self.inside(thing) if is_value else NOTHING  # it is one of the keys
            case libcst.ListComp(elt=item) | libcst.SetComp(elt=item) | libcst.GeneratorExp(elt=item):
                return self._read(item, scope)
            case libcst.List(elements=elements) | libcst.Set(elements=elements) | libcst.Tuple(elements=elements):
                is_fixed = place is not None and not any(isinstance(e, libcst.StarredElement) for e in elements)
                chosen = elements[place : place + 1] if is_fixed and place is not None else elements
                return _all(self._element(element, scope) for element in chosen)
            case libcst.Call():
                fields = self._fields(thing)
                chosen = fields if place is None else fields[place:][:1]
                return (
                    _all(self._attribute(thing, name) for name in chosen)
                    if fields
                    else self._each_of_call(node, thing, place)
                )
        return NOTHING

    def _fields(self, thing: Thing) -> list[str]:
        """Return the fields of a named tuple of the project, in the order of its items."""
        cls = self._class_of(thing.node, thing.scope) if isinstance(thing.node, libcst.Call) else None
        is_tuple = cls is not None and not thing.view and self._symbols.is_subclass(cls, names.NAMED_TUPLE)
        return self._symbols.declared_fields(cls) if is_tuple and cls is not None else []

    def _each_of_call(self, call: libcst.Call, thing: Thing, place: int | None) -> Things:
        """Return the same for ``enumerate(table)``, ``zip(table, table)``, ``sorted(table)`` and the like."""
        callee = self._symbols.resolve(call.func, thing.scope) or ""
        args = [arg for arg in call.args if arg.keyword is None]
        if callee == names.PYTEST_PARAM:
            return _all(self._read(arg.value, thing.scope) for arg in (args if place is None else args[place:][:1]))
        if callee in names.JOINED_ITEMS:
            if thing.view != "pair":
                return frozenset({replace(thing, view="pair")})
            if callee == names.ENUMERATE:
                args = [] if place == 0 else args[:1]
            args, place = args if place is None or callee == names.ENUMERATE else args[place:][:1], None
        return _all(self._each(table, place) for arg in args for table in self._tables_in(arg, thing.scope))

    def _tables_in(self, arg: libcst.Arg, scope: Scope) -> list[Thing]:
        """Return the tables that an argument is, also inside a call that makes one of them."""
        found = [] if arg.keyword is not None else self._read(arg.value, scope)
        return [thing for thing in found if isinstance(thing.node, (*CONTAINERS, libcst.Call))]

    def _element(self, element: libcst.BaseElement | libcst.BaseDictElement, scope: Scope) -> Things:
        found = self._read(element.value, scope)  # type: ignore[attr-defined]
        if isinstance(element, libcst.StarredDictElement):
            return _all(self._item(thing, None) for thing in found)
        return _all(self._each(thing, None) for thing in found) if isinstance(element, libcst.StarredElement) else found

    def _attribute(self, thing: Thing, name: str) -> Things:
        """Return what an attribute of an object is, by the call that makes it."""
        if not isinstance(thing.node, libcst.Call) or thing.view:
            return NOTHING
        given = [arg for arg in thing.node.args if name in self._attributes_of(thing.node, arg, thing.scope)]
        return _all(self._read(arg.value, thing.scope) for arg in given)

    def _attributes_of(self, call: libcst.Call, arg: libcst.Arg, scope: Scope) -> list[str]:
        """
        Return the attributes that get an argument of a call which makes an object.

        For a class of the project, these are the ones that its constructor assigns it to, or the field of that name or
        place. Of any other object, an attribute has the name of the argument.
        """
        cls = self._class_of(call, scope)
        keyword = None if arg.keyword is None else arg.keyword.value
        if arg.star:
            return []
        if cls is None:
            return [] if keyword is None else [keyword]
        constructor = self._symbols.definitions_of(self._symbols.find_method(cls, "__init__") or "")
        if constructor:
            parameter = parameter_of(constructor[0], call, arg.value, is_bound=True)
            return [
                name
                for name in self._symbols.written_attributes(cls)
                for binding, _ in self._symbols.attribute_bindings(cls, name)
                if isinstance(binding, Assigned) and binding.scope is constructor[0].scope
                if isinstance(binding.value, libcst.Name) and binding.value.value == parameter
            ]
        if keyword is None:
            place = next(place for place, one in enumerate(call.args) if one is arg)
            return (self._fields(Thing(call, scope)) or self._symbols.origins.fields_by_place(cls))[place:][:1]
        return [keyword]

    # -- for the uses ------------------------------------------------------------------------------------------

    @property
    def symbols(self) -> SymbolIndex:
        """The symbols of the project."""
        return self._symbols

    def read(self, node: libcst.BaseExpression, scope: Scope) -> Things:
        """Return everything that an expression may give."""
        return self._read(node, scope)

    def gives(self, node: libcst.BaseExpression, scope: Scope, name: libcst.BaseExpression) -> bool:
        """Tell whether an expression gives the function that ``name`` puts somewhere, and not something with it."""
        if node not in self._given:
            self._given[node] = {thing.node for thing in self._read(node, scope)}
        return name in self._given[node]

    def all_in(self, things: Iterable[Thing], *, with_objects: bool) -> Iterator[Thing]:
        """Yield some things and all that is in them, also what their objects have ``with_objects``."""
        pending, seen = [*things], set()
        while pending:
            thing = pending.pop()
            if thing not in seen:
                seen.add(thing)
                yield thing
                pending += self.inside(thing) | (self.had_by(thing) if with_objects else NOTHING)

    def inside(self, thing: Thing) -> Things:
        """Return all that is in a table."""
        match thing.node:
            case libcst.Dict() | libcst.List() | libcst.Set() | libcst.Tuple():
                return _all(self._element(element, thing.scope) for element in thing.node.elements)
            case (
                libcst.ListComp(elt=item)
                | libcst.SetComp(elt=item)
                | libcst.GeneratorExp(elt=item)
                | libcst.DictComp(value=item)
            ):
                return self._read(item, thing.scope)
        return NOTHING

    def had_by(self, thing: Thing) -> Things:
        """Return what an object of the project is given, or a table that a call makes."""
        call = thing.node
        if not isinstance(call, libcst.Call):
            return NOTHING
        if not (self.is_known(call, thing.scope) or self.copies(call, thing.scope)):
            return NOTHING
        return _all(self._read(arg.value, thing.scope) for arg in call.args)

    def is_known(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call makes an object of a class of the project."""
        return self._class_of(call, scope) is not None

    def copies(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call makes a table of what it is given, as ``dict(...)`` does."""
        return self._symbols.resolve(call.func, scope) in names.MAKES_TABLE

    def makes_table(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell the same for one that may do it later, as ``field(default_factory=dict)``."""
        return self.copies(call, scope) or self._symbols.resolve(call.func, scope) == names.DATACLASS_FIELD

    def _has_keys(self, thing: Thing) -> bool:
        """Tell whether a loop over a thing gives the keys of a dictionary, and nothing that is in it."""
        if isinstance(thing.node, libcst.Call):
            is_dictionary = self._symbols.resolve(thing.node.func, thing.scope) in names.MAKES_DICTIONARY
        else:
            is_dictionary = isinstance(thing.node, libcst.Dict | libcst.DictComp)
        return is_dictionary and not thing.view

    def is_open(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call is one of a function of the project."""
        return not self.is_known(call, scope) and bool(self._symbols.definitions_behind(call.func, scope))

    def is_looked_at(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call only looks at what it is given, or makes a text of it."""
        name = self._symbols.resolve(without_subscript(call.func), scope)
        return name in names.ONLY_LOOKED_AT or (makes_text(call) and not self.is_open(call, scope))

    def is_followed(self, call: libcst.Call, arg: libcst.Arg, scope: Scope) -> bool:
        """
        Tell whether it is known what a call does with an argument, or that it only looks at it.

        That is so for what an object of the project has as an attribute, for what a test is parametrized with, and for
        a function of the project that gets a table, also with a star, has the class of an object as the type of its
        parameter, or awaits.
        """
        symbols, callee = self._symbols, self._symbols.resolve(without_subscript(call.func), scope) or ""
        is_given_back = arg.value is self._passed_through(call, scope) or (callee in FIRST_ITEM and arg is call.args[0])
        is_written_out = isinstance(arg.value, CONTAINERS) or arg.keyword is not None
        if (
            self.is_looked_at(call, scope)
            or call in self._filling
            or is_given_back
            or (is_written_out and self.copies(call, scope))
            or self.is_gathered(call, arg.value, scope)
        ):
            return True
        if callee in {PARAMETRIZE, names.PYTEST_PARAM} or self._class_of(call, scope) is not None:
            made = self._run_by(call, scope)
            is_table = all(isinstance(thing.node, CONTAINERS) for thing in self._read(arg.value, scope))
            is_read = is_table and len(made) == 1 and self._parameter(made[0], call, arg.value) is not None
            is_kept = is_read or bool(self._attributes_of(call, arg, scope))
            return callee in {PARAMETRIZE, names.PYTEST_PARAM} or is_kept
        found = self._read(arg.value, scope)
        gives_keys = (
            callee in names.SAME_ITEMS.keys() - {"copy.copy"} and bool(found) and all(map(self._has_keys, found))
        )
        handling = self._handled_by(call, arg.value, scope) if found else "read"
        for thing in found if handling == "awaited" else ():
            self._awaited.setdefault(thing.node, Gone(scope, arg.value, call))
        if gives_keys or handling in {"awaited", "read"}:
            return True
        definitions = symbols.definitions_behind(call.func, scope)
        if len(definitions) != 1:
            return False
        parameter, info = self._parameter(definitions[0], call, arg.value), symbols.function_of[definitions[0].scope]
        if all(isinstance(thing.node, CONTAINERS) for thing in found):
            return parameter is not None and not info.decorators
        is_object = all(isinstance(thing.node, libcst.Call) for thing in found)
        return is_object and any(one.name == parameter and one.type in symbols.classes for one in info.parameters)


READ = (
    *CONTAINERS,
    *(libcst.Name, libcst.Attribute, libcst.Subscript, libcst.Call),
    *(libcst.IfExp, libcst.BooleanOperation, libcst.NamedExpr, libcst.Lambda),
)
"""The expressions that are followed."""


@cache
def _fields_of(kind: type[libcst.CSTNode]) -> tuple[str, ...]:
    """Return the fields of a kind of nodes that may have code in them, and not only spaces or signs."""
    others = ("whitespace", "trailing", "leading", "lines_", "lpar", "rpar", "comma", "header", "footer")
    return tuple(field.name for field in fields(kind) if not field.name.startswith(others))


def code_in(node: libcst.CSTNode) -> Iterator[libcst.CSTNode]:
    """Yield the code that is directly in some other: like ``node.children``, which copies each node for it."""
    for name in _fields_of(type(node)):
        value = getattr(node, name)
        for part in value if isinstance(value, list | tuple) else (value,):
            if isinstance(part, libcst.CSTNode):
                yield part


def makes_text(call: libcst.Call) -> bool:
    """Tell whether a call is that of a logger, with a text before the other arguments, or ``", ".join(...)``."""
    texts = libcst.SimpleString | libcst.FormattedString | libcst.ConcatenatedString
    match call.func:
        case libcst.Attribute(value=holder, attr=libcst.Name(value=method)):
            is_logger = method in names.LOG_METHODS and any(isinstance(arg.value, texts) for arg in call.args[:2])
            return is_logger or (method == "join" and isinstance(holder, texts))
    return False


def names_in(node: libcst.CSTNode) -> Iterator[libcst.Name]:
    """Yield the names in some code, without those of attributes and keywords."""
    if isinstance(node, libcst.Name):
        yield node
    for part in code_in(node):
        if part is not getattr(node, "attr", None) and part is not getattr(node, "keyword", None):
            yield from names_in(part)


def _calls_in(node: libcst.CSTNode) -> Iterator[libcst.Call]:
    """Yield the calls in some code, those around others first."""
    if isinstance(node, libcst.Call):
        yield node
    for part in code_in(node):
        yield from _calls_in(part)


def _item(value: libcst.BaseExpression) -> libcst.Dict:
    """Return a table with one value, whose key is of no matter."""
    return libcst.Dict([libcst.DictElement(libcst.Ellipsis(), value)])


def _added_by(method: str, arg: libcst.Arg) -> libcst.BaseExpression:
    """Return a table with all that a method of a container adds by one of its arguments."""
    if method == "setdefault" or (ADDING[method] and arg.keyword is not None):
        return _item(arg.value)
    if not ADDING[method]:
        return libcst.List([libcst.Element(arg.value)])
    if isinstance(arg.value, CONTAINERS):
        return arg.value
    if method == "update":
        return libcst.Dict([libcst.StarredDictElement(arg.value)])
    return libcst.List([libcst.StarredElement(arg.value)])


def table_of(node: libcst.BaseExpression) -> libcst.BaseExpression | None:
    """Return the table that an expression takes an item of, None when it does something else."""
    match node:
        case (
            libcst.Subscript(value=table)
            | libcst.Call(func=libcst.Attribute(value=table, attr=libcst.Name(value="get" | "setdefault")))
        ):
            return table
    return None


def _innermost(node: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return the first argument of a call, as that of ``inspect.unwrap(function)``, or an expression itself."""
    while isinstance(node, libcst.Call) and node.args:
        node = node.args[0].value
    return node


def _gives(value: libcst.BaseExpression, node: libcst.BaseExpression) -> bool:
    """Tell whether an expression is another one, or gives it as one of several."""
    match value:
        case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
            return _gives(left, node) or _gives(right, node)
        case libcst.NamedExpr(value=inner):
            return _gives(inner, node)
    return value is node


class _Uses:
    """Goes through the code of a project for what leaves it."""

    def __init__(self, tables: Tables, gone: dict[libcst.BaseExpression, dict[str, list[Gone]]]) -> None:
        self._tables = tables
        self._symbols = tables.symbols
        self._gone = gone
        infos = (
            self._symbols.function_of.values(),
            self._symbols.classes.values(),
            *self._symbols.redefinitions.values(),
        )
        self._scopes = {info.node: info.scope for some in infos for info in some}

    def read(self, modules: AbstractSet[str]) -> None:
        """Fill the table of what is given away, by the code of some modules."""
        for module in self._symbols.index.iter_modules():
            if module.name in modules:
                self._visit(module.wrapper.module, self._symbols.module_scopes[module.name])

    def _leaves(
        self,
        node: libcst.BaseExpression,
        scope: Scope,
        *,
        with_objects: bool = False,
        call: libcst.Call | None = None,
    ) -> None:
        """Note all that an expression gives, and what is in it, as given away here; also what its objects have."""
        for thing in self._tables.all_in(self._tables.read(node, scope), with_objects=with_objects):
            self._gone.setdefault(thing.node, {}).setdefault(scope.name, []).append(Gone(scope, node, call))

    def _visit(self, node: libcst.CSTNode, scope: Scope, *, is_known: bool = False) -> None:  # noqa: C901, PLR0912
        """Read some code; with ``is_known``, what an expression gives is followed, or only looked at."""
        match node:
            case libcst.FunctionDef() | libcst.ClassDef():
                self._visit_definition(node, scope)
            case (
                libcst.Import()
                | libcst.ImportFrom()
                | libcst.Global()
                | libcst.Nonlocal()
                | libcst.Annotation()
                | libcst.TypeAlias()
            ):
                pass
            case libcst.Assign(targets=targets, value=value):
                self._visit(value, scope, is_known=all(self._is_followed(one.target, scope) for one in targets))
            case libcst.AnnAssign(target=target, value=libcst.BaseExpression() as value):
                self._visit(value, scope, is_known=self._is_followed(target, scope))
            case libcst.AugAssign(target=target, value=value):
                self._visit(value, scope, is_known=isinstance(target, libcst.Name))
            case libcst.For(iter=source, body=body, orelse=orelse):
                self._visit_loop(source, scope)
                for part in (body, orelse):
                    if part is not None:
                        self._visit(part, scope)
            case libcst.CompFor(iter=source, ifs=ifs, inner_for_in=inner):
                self._visit_loop(source, scope)
                for part in (*ifs, *([] if inner is None else [inner])):
                    self._visit(part, scope)
            case libcst.Match(subject=subject, cases=cases):
                self._visit(subject, scope, is_known=True)  # a pattern binds what is in it
                for case in cases:
                    if case.guard is not None:
                        self._visit(case.guard, scope, is_known=True)
                    self._visit(case.body, scope)
            case libcst.Expr() | libcst.Comparison() | libcst.UnaryOperation() | libcst.Assert() | libcst.Del():
                self._visit_all(node, scope, is_known=True)
            case libcst.FormattedString() | libcst.FormattedStringExpression() | libcst.ComparisonTarget():
                self._visit_all(node, scope, is_known=True)
            case libcst.If(test=test) | libcst.While(test=test) | libcst.IfExp(test=test) | libcst.CompIf(test=test):
                self._visit(test, scope, is_known=True)
                for part in code_in(node):
                    if part is not test:
                        self._visit(part, scope, is_known=is_known)
            case libcst.BooleanOperation() | libcst.NamedExpr() | libcst.StarredElement():
                self._visit_all(node, scope, is_known=is_known)
            case libcst.Lambda(params=params, body=body):
                for part in (params, body):
                    self._visit(part, scope)
            case libcst.Param(default=default):
                if default is not None:
                    self._visit(default, scope)
            case libcst.BaseExpression():
                self._visit_expression(node, scope, is_known=is_known)
            case _:
                self._visit_all(node, scope, is_known=is_known)

    def _visit_all(self, node: libcst.CSTNode, scope: Scope, *, is_known: bool = False) -> None:
        for part in code_in(node):
            self._visit(part, scope, is_known=is_known)

    def _visit_definition(self, node: libcst.FunctionDef | libcst.ClassDef, scope: Scope) -> None:
        for decorator in node.decorators:
            self._visit(decorator.decorator, scope)
        if isinstance(node, libcst.FunctionDef):
            self._visit(node.params, scope)
        self._visit(node.body, self._scopes[node])

    def _visit_loop(self, source: libcst.BaseExpression, scope: Scope) -> None:
        """Read what a loop goes over: its variables are followed, also through ``sorted`` and the like."""
        callee = self._symbols.resolve(source.func, scope) if isinstance(source, libcst.Call) else None
        if isinstance(source, libcst.Call) and callee in {*names.SAME_ITEMS, *names.JOINED_ITEMS}:
            for arg in source.args:
                if arg.keyword is None and not arg.star:
                    self._visit_loop(arg.value, scope)
                else:
                    self._visit(arg.value, scope)
        else:
            self._visit(source, scope, is_known=True)

    def _visit_expression(self, node: libcst.BaseExpression, scope: Scope, *, is_known: bool) -> None:
        if not is_known and isinstance(node, READ):
            self._leaves(node, scope)
        match node:
            case libcst.Name():
                pass
            case libcst.Attribute(value=value):
                self._visit(value, scope, is_known=True)
            case libcst.Call():
                self._visit_call(node, scope, is_kept=is_known)
            case _:
                # The items of a table are followed with it, or have left with it, and an index is only looked at.
                self._visit_all(node, scope, is_known=isinstance(node, (*CONTAINERS, libcst.Subscript)))

    def _visit_call(self, call: libcst.Call, scope: Scope, *, is_kept: bool) -> None:
        """Read a call; with ``is_kept``, what it gives is followed, and so are the items of a table that it copies."""
        func, is_copy = call.func, is_kept and self._tables.copies(call, scope)
        if isinstance(func, libcst.Attribute):
            for thing in self._tables.read(func.value, scope):
                # A method of an object that is not known may do anything with what the object has.
                made = thing.node
                if isinstance(made, libcst.Call) and not (
                    self._tables.is_known(made, thing.scope) or self._tables.makes_table(made, thing.scope)
                ):
                    kept = {arg.keyword.value for arg in made.args if arg.keyword is not None}
                    if func.attr.value not in kept:
                        self._leaves(func.value, scope)
        self._visit(func, scope, is_known=True)
        for arg in call.args:
            is_known = is_copy or self._tables.is_followed(call, arg, scope)
            if not is_known:
                self._leaves(arg.value, scope, with_objects=self._tables.is_open(call, scope), call=call)
            self._visit(arg.value, scope, is_known=is_known)

    def _is_followed(self, target: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether what is assigned to a target is found where it is read."""
        match target:
            case libcst.Name():
                return True
            case libcst.Attribute(value=holder):
                return self._symbols.type_of(holder, scope) in self._symbols.classes
            case libcst.Subscript():
                while (table := table_of(target)) is not None:
                    target = table
                return self._tables.table_name(target, scope) is not None
            case libcst.Tuple(elements=elements) | libcst.List(elements=elements):
                return all(self._is_followed(element.value, scope) for element in elements)
        return False
