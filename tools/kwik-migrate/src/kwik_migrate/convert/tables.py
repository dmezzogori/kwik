"""
Where the project calls a function that it keeps in a table or in an object.

A table is a list, tuple, set or dictionary that is written out, and an object is what a call gives, as
``Spec(handler=load)``. Each expression is read back to what it takes out of them: an item, or the argument that an
attribute of the object has. For an object that only a type shows, these are the arguments of all objects of its class
that are made in sight. So a call of ``spec.handler`` is one of ``load``, and a call of ``spec.prepare`` is not.

A function may also leave the code that is in sight, when a table is given to something, returned or read in a way that
is not known here. What looks at a table, or awaits what it takes out of it, does not count. An object of the project
may go anywhere, since its class shows what reads it; only a parameter without a type, of a function of the project,
hides that.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import FIRST_ITEM, PARAMETRIZE, argument, parametrized_names, without_subscript
from kwik_migrate.convert.scopes import Assigned, Derived, Received
from kwik_migrate.convert.sites import TABLES
from kwik_migrate.convert.solver import Solver

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

COMPREHENSIONS = (libcst.ListComp, libcst.SetComp, libcst.GeneratorExp, libcst.DictComp)
CONTAINERS = (*TABLES, *COMPREHENSIONS)
"""What has items: a table, or what a comprehension makes of another one."""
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


class Tables:
    """Reads what the tables and objects of a project are used for."""

    def __init__(
        self,
        symbols: SymbolIndex,
        graph: CallGraph,
        only_awaits: Callable[[libcst.Call, libcst.BaseExpression, Scope], bool],
    ) -> None:
        """
        Read the code of ``graph``.

        ``only_awaits`` tells whether a function of the project that a call gives a function awaits it, or only looks at
        it.
        """
        self._symbols = symbols
        self._code = graph.code
        self._only_awaits = only_awaits
        self._solver: Solver[Things] = Solver(NOTHING, _all)
        self._named = {reference.node for reference in graph.references}
        self._made: dict[str, list[Site[libcst.Call]]] = {}
        for site in graph.code.calls:
            if not site.is_quoted and (cls := self._class_of(site.node, site.scope)) is not None:
                self._made.setdefault(cls, []).append(site)
        self._calls: dict[libcst.BaseExpression, list[Site[libcst.Call]]] = {}
        self._asking: dict[libcst.BaseExpression, set[str]] = {}
        for site in graph.code.calls:
            if site.is_quoted:
                continue
            for thing in self._read(site.node.func, site.scope):
                if thing.node in self._named:
                    self._calls.setdefault(thing.node, []).append(site)
            if self._symbols.resolve(site.node.func, site.scope) in names.ASKS_FOR_COROUTINE:
                for thing in _all(self._read(arg.value, site.scope) for arg in site.node.args):
                    self._asking.setdefault(thing.node, set()).add(site.caller)
        self._gone: dict[libcst.BaseExpression, tuple[Scope, libcst.BaseExpression]] | None = None

    # -- the questions -----------------------------------------------------------------------------------------

    def calls_of(self, name: libcst.BaseExpression) -> Sequence[Site[libcst.Call]]:
        """Return the calls of the function that ``name`` puts in a table, an object or a variable, from there."""
        return self._calls.get(name, ())

    def asked_by(self, name: libcst.BaseExpression) -> set[str]:
        """Return the functions that ask whether it is a coroutine function."""
        return self._asking.get(name, set())

    def given_away(self, name: libcst.BaseExpression) -> tuple[Scope, libcst.BaseExpression] | None:
        """Return the first place where it goes to code that is not in sight, with the scope of the place."""
        if self._gone is None:
            self._gone = {}
            _Uses(self, self._gone).read()
        return self._gone.get(name)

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
        return frozenset({Thing(node, scope)}) if isinstance(node, CONTAINERS) else NOTHING

    def _own(self, node: libcst.Name | libcst.Attribute, scope: Scope) -> Things:
        return frozenset({Thing(node, scope)}) if node in self._named else NOTHING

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
        return self._own(node, scope) | _all(map(self._bound, bindings))

    def _of_attribute(self, node: libcst.Attribute, scope: Scope) -> Things:
        name, holders = node.attr.value, self._read(node.value, scope)
        bindings = [*self._symbols.variable_bindings(self._symbols.resolve(node, scope))]
        found = self._own(node, scope) | _all(self._attribute(holder, name) for holder in holders)
        if name == "__call__":
            found |= holders
        if (cls := self._symbols.type_of(node.value, scope)) in self._symbols.classes and cls is not None:
            bindings += [binding for binding, _ in self._symbols.attribute_bindings(cls, name)]
            found |= self._solver.solve((cls, name), lambda: self._of_objects(cls, name))
        return found | _all(map(self._bound, bindings))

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
                return _all(self._item(table, None) for table in tables)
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
                return self._parametrized(function, position)
        return NOTHING

    def _parametrized(self, function: RawFunction, position: int) -> Things:
        """Return what ``pytest.mark.parametrize`` gives a parameter of a test."""
        name, scope = function.parameters[position][1].name.value, function.enclosing
        found = NOTHING
        for decorator in function.node.decorators:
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
            case libcst.Call(args=args) if not thing.view:  # what is made of another table, as ``dict(...)`` is
                named = [arg for arg in args if arg.keyword is not None and self._copies(thing.node, thing.scope)]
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
                return self._each_of_call(node, thing, place)
        return NOTHING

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
            is_named_tuple = self._symbols.is_subclass(cls, names.NAMED_TUPLE)
            fields = self._symbols.declared_fields(cls) if is_named_tuple else []
            return (fields or self._symbols.origins.fields_by_place(cls))[place:][:1]
        return [keyword]

    # -- for the uses ------------------------------------------------------------------------------------------

    @property
    def symbols(self) -> SymbolIndex:
        """The symbols of the project."""
        return self._symbols

    def read(self, node: libcst.BaseExpression, scope: Scope) -> Things:
        """Return everything that an expression may give."""
        return self._read(node, scope)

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
        """Return what an object of the project is given."""
        call = thing.node
        if not isinstance(call, libcst.Call) or not self.is_known(call, thing.scope):
            return NOTHING
        return _all(self._read(arg.value, thing.scope) for arg in call.args)

    def is_known(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call makes an object of a class of the project."""
        return self._class_of(call, scope) is not None

    def _copies(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call makes a table of what it is given, as ``dict(...)`` does."""
        return self._symbols.resolve(call.func, scope) in names.MAKES_TABLE

    def is_open(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call is one of a function of the project."""
        return not self.is_known(call, scope) and bool(self._symbols.definitions_behind(call.func, scope))

    def is_followed(self, call: libcst.Call, arg: libcst.Arg, scope: Scope) -> bool:
        """
        Tell whether it is known what a call does with an argument, or that it only looks at it.

        That is so for what an object of the project has as an attribute, for what a test is parametrized with, and for
        a function of the project that has the class of an object as the type of its parameter, or that awaits.
        """
        symbols, callee = self._symbols, self._symbols.resolve(without_subscript(call.func), scope) or ""
        is_given_back = arg.value is self._passed_through(call, scope) or (callee in FIRST_ITEM and arg is call.args[0])
        is_written_out = isinstance(arg.value, CONTAINERS) or arg.keyword is not None
        if callee in names.ONLY_LOOKED_AT or is_given_back or (is_written_out and self._copies(call, scope)):
            return True
        if callee in {PARAMETRIZE, names.PYTEST_PARAM} or self._class_of(call, scope) is not None:
            return callee in {PARAMETRIZE, names.PYTEST_PARAM} or bool(self._attributes_of(call, arg, scope))
        found = self._read(arg.value, scope)
        if not found or self._only_awaits(call, arg.value, scope):
            return True
        definitions = symbols.definitions_behind(call.func, scope)
        if len(definitions) != 1 or not all(isinstance(thing.node, libcst.Call) for thing in found):
            return False
        is_bound = definitions[0].scope.owner is not None and isinstance(call.func, libcst.Attribute)
        parameter = parameter_of(definitions[0], call, arg.value, is_bound=is_bound)
        info = symbols.function_of[definitions[0].scope]
        return any(one.name == parameter and one.type in symbols.classes for one in info.parameters)


READ = (
    *CONTAINERS,
    *(libcst.Name, libcst.Attribute, libcst.Subscript, libcst.Call),
    *(libcst.IfExp, libcst.BooleanOperation, libcst.NamedExpr),
)
"""The expressions that are followed."""


class _Uses:
    """Goes through the code of a project for what leaves it."""

    def __init__(self, tables: Tables, gone: dict[libcst.BaseExpression, tuple[Scope, libcst.BaseExpression]]) -> None:
        self._tables = tables
        self._symbols = tables.symbols
        self._gone = gone
        infos = (
            self._symbols.function_of.values(),
            self._symbols.classes.values(),
            *self._symbols.redefinitions.values(),
        )
        self._scopes = {info.node: info.scope for some in infos for info in some}

    def read(self) -> None:
        """Fill the table of what is given away."""
        for module in self._symbols.index.iter_modules():
            self._visit(module.wrapper.module, self._symbols.module_scopes[module.name])

    def _leaves(self, node: libcst.BaseExpression, scope: Scope, *, with_objects: bool = False) -> None:
        """Note all that an expression gives, and what is in it, as given away here; also what its objects have."""
        pending, seen = [*self._tables.read(node, scope)], set()
        while pending:
            thing = pending.pop()
            if thing not in seen:
                seen.add(thing)
                self._gone.setdefault(thing.node, (scope, node))
                pending += self._tables.inside(thing) | (self._tables.had_by(thing) if with_objects else NOTHING)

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
                for part in node.children:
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
        for part in node.children:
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
                self._visit_call(node, scope)
            case _:
                # The items of a table are followed with it, or have left with it, and an index is only looked at.
                self._visit_all(node, scope, is_known=isinstance(node, (*CONTAINERS, libcst.Subscript)))

    def _visit_call(self, call: libcst.Call, scope: Scope) -> None:
        func = call.func
        if isinstance(func, libcst.Attribute):
            for thing in self._tables.read(func.value, scope):
                # A method of an object that is not known may do anything with what the object has.
                made = thing.node
                if isinstance(made, libcst.Call) and not self._tables.is_known(made, thing.scope):
                    kept = {arg.keyword.value for arg in made.args if arg.keyword is not None}
                    if func.attr.value not in kept:
                        self._leaves(func.value, scope)
        self._visit(func, scope, is_known=True)
        for arg in call.args:
            is_known = self._tables.is_followed(call, arg, scope)
            if not is_known and self._tables.is_open(call, scope):
                self._leaves(arg.value, scope, with_objects=True)
            self._visit(arg.value, scope, is_known=is_known)

    def _is_followed(self, target: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether what is assigned to a target is found where it is read."""
        match target:
            case libcst.Name():
                return True
            case libcst.Attribute(value=holder):
                return self._symbols.type_of(holder, scope) in self._symbols.classes
            case libcst.Tuple(elements=elements) | libcst.List(elements=elements):
                return all(self._is_followed(element.value, scope) for element in elements)
        return False
