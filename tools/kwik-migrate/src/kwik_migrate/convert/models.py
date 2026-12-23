"""
What the source says of the mapped classes of a project, and of the classes that load them.

The lazy relationships are those of the static list of ``prepare.lazy_static``. Everything else is read from the bodies
of the classes: nothing is known of a class outside the project but what ``names`` says of those of kwik.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Literal

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import WITHOUT_MEMBERS, _elements, _string, argument, is_none, without_subscript
from kwik_migrate.convert.scopes import Assigned, Defined
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.index import ProjectIndex
from kwik_migrate.prepare import lazy_static

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.symbols import ClassInfo, SymbolIndex
    from kwik_migrate.prepare.lazy_static import LazyRelationship

SQLALCHEMY = "sqlalchemy."
DYNAMIC = "dynamic"
WRITE_ONLY = "write_only"
"""The kinds of relationships that are read with a query of their own: ``write_only`` never loads on access."""
RAISE = "raise"
DEFERRED = "deferred"

Moment = Literal["flush", "update"]
"""After which statements an attribute that the database makes has no value: any of a flush, or an update."""

COMPUTED = "Computed"
ON_UPDATE = "onupdate"
SERVER_ON_UPDATE = "server_onupdate"
"""What gives a column a value when its row is updated."""
COLUMN_PROPERTY = "column_property"
RELATIONSHIP = "relationship"
MAPPED_BY = frozenset(
    {
        *("mapped_column", "Column", RELATIONSHIP, COLUMN_PROPERTY, "deferred", "query_expression", "composite"),
        *("synonym", "dynamic_loader"),
    }
)
"""The functions of SQLAlchemy whose value in a class body makes an attribute that is loaded."""
MAPPED_FORMS = frozenset({"Mapped", "DynamicMapped", "WriteOnlyMapped"})
TABLE_NAMES = ("__tablename__", "__table__")
MODEL_BASES = frozenset({"DeclarativeBase", "DeclarativeBaseNoMeta"})
WITHOUT_COLUMNS = frozenset({"DeclarativeBase", "DeclarativeBaseNoMeta", "MappedAsDataclass", "AsyncAttrs"})
"""The bases of SQLAlchemy that define no column."""
KWIK_WITHOUT_COLUMNS = "kwik.models."
"""The models and mixins of kwik: the database makes no value in them that a flush leaves out."""
UNMAPPED = frozenset({"awaitable_attrs", "metadata", "registry"})
"""What those bases do define."""
COLLECTIONS = frozenset(
    {"list", "set", "frozenset", "tuple", "dict", "List", "Set", "Dict", "Sequence", "Collection", "Iterable"}
)
MODEL = "model"
SELECT_OPTIONS = "select_options"


@dataclass(frozen=True)
class Target:
    """What a relationship gives: objects of ``cls``, None when it is not known, one or ``is_many`` of them."""

    cls: str | None
    is_many: bool | None


def _is_true(call: libcst.Call, option: str) -> bool:
    return m.matches(argument(call, None, option) or call, m.Name("True"))


def models_of(symbols: SymbolIndex) -> Models:
    """Return the mapped classes of a project, which are read once."""
    if symbols.models is None:
        symbols.models = Models(symbols)
    return symbols.models


class Models:
    """The mapped classes of a project."""

    def __init__(self, symbols: SymbolIndex) -> None:
        """Read the relationships of the classes of a project."""
        self._symbols = symbols
        self._mapped: dict[str, bool] = {}
        self._lazy = {(item.model, item.attribute): item.lazy for item in self._lazy_relationships()}
        self.lazy_names = {name: RAISE for (_, name), (_, is_many) in names.KWIK_RELATIONSHIPS.items() if is_many}
        for (_, attribute), lazy in sorted(self._lazy.items(), key=lambda item: item[1] != DYNAMIC):
            if lazy != WRITE_ONLY:
                self.lazy_names[attribute] = lazy
        """The names of the relationships that some model does not load with its objects, each with how it is loaded."""
        plain = {
            attribute
            for name, info in symbols.classes.items()
            for attribute in info.scope.bindings
            if (name, attribute) not in self.deferred and self.is_mapped(name)
        }
        for name in sorted({attribute for _, attribute in self.deferred} - plain):
            self.lazy_names.setdefault(name, DEFERRED)  # a column has a name like many others: each has to be deferred
        self._by_last_name: dict[str, list[str]] = {}
        for name, info in symbols.classes.items():
            if info.scope.parent is symbols.module_scopes[info.module]:
                self._by_last_name.setdefault(name.rpartition(".")[2], []).append(name)
        for name, _ in names.KWIK_RELATIONSHIPS:
            self._by_last_name.setdefault(name.rpartition(".")[2], [name])

    def _lazy_relationships(self) -> list[LazyRelationship]:
        """Return the static list, made from the modules that have a relationship alone."""
        modules = {
            info.module
            for info in self._symbols.classes.values()
            for bindings in info.scope.bindings.values()
            for call, scope in self._calls_of(bindings)
            if self._last_name(call.func, scope) == RELATIONSHIP
        }
        index = self._symbols.index
        found, _ = lazy_static.analyse(ProjectIndex({name: index.modules[name] for name in modules}, root=index.root))
        return found

    # -- classes -----------------------------------------------------------------------------------------------

    def is_mapped(self, cls: str) -> bool:
        """Tell whether a class is a model: a base says so, or its body has a table or an attribute that is mapped."""
        if cls not in self._mapped:
            self._mapped[cls] = self._is_mapped(cls)
        return self._mapped[cls]

    def _is_mapped(self, cls: str) -> bool:
        for name in self._symbols.mro(cls):
            info = self._symbols.classes.get(name)
            if info is None:
                is_base = name == names.KWIK_BASE or self._is_of_sqlalchemy(name, MODEL_BASES)
                if is_base or self._symbols.results_of.get(name) == names.DECLARATIVE_BASE:
                    return True
            elif any(name in info.scope.bindings for name in TABLE_NAMES) or any(
                self._is_mapped_by(bindings) for bindings in info.scope.bindings.values()
            ):
                return True
        return False

    @staticmethod
    def _is_of_sqlalchemy(name: str, last_names: frozenset[str]) -> bool:
        return name.startswith(SQLALCHEMY) and name.rpartition(".")[2] in last_names

    def _last_name(self, node: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the last part of a name of SQLAlchemy."""
        name = self._symbols.resolve(node, scope) or ""
        return name.rpartition(".")[2] if name.startswith(SQLALCHEMY) else None

    def _definition(self, cls: str, attribute: str) -> ClassInfo | None:
        """Return the class of the project that gives ``cls`` an attribute, None when none is certain to."""
        for name in self._symbols.mro(cls):
            info = self._symbols.classes.get(name)
            if info is not None and attribute in info.scope.bindings:
                return info
            if info is None and not self._has_no_other(name):
                return None
        return None

    def _has_no_other(self, name: str) -> bool:
        """Tell whether a class outside the project defines no attribute that is not known here."""
        is_known = name in WITHOUT_MEMBERS or name.startswith(KWIK_WITHOUT_COLUMNS)
        is_base = self._symbols.results_of.get(name) == names.DECLARATIVE_BASE
        return is_known or is_base or self._is_of_sqlalchemy(name, WITHOUT_COLUMNS)

    # -- relationships -----------------------------------------------------------------------------------------

    def lazy(self, cls: str, attribute: str) -> str | None:
        """Return how a relationship or column is loaded when that is not with the object, None for any other."""
        info = self._definition(cls, attribute)
        if info is not None:
            if (info.name, attribute) in self.deferred:
                return DEFERRED
            lazy = self._lazy.get((info.name, attribute))
            return None if lazy == WRITE_ONLY else lazy
        return RAISE if self.raises(cls, attribute) else self._of_kwik(names.KWIK_DEFERRED, cls, attribute)

    @cached_property
    def deferred(self) -> dict[tuple[str, str], str | None]:
        """
        The columns that only a read of them loads, each with its group.

        They are made with ``deferred(...)`` or an option, also by a function of the project that returns the call. One
        that raises when it is read does so in 1.x too.
        """
        found: dict[tuple[str, str], str | None] = {}
        for name, info in self._symbols.classes.items():
            for attribute, bindings in info.scope.bindings.items():
                for call, scope in (made for one in self._calls_of(bindings) for made in self._made_by(*one)):
                    made = self._last_name(call.func, scope)
                    group = argument(call, None, "deferred_group")
                    is_deferred = made == DEFERRED or group is not None or _is_true(call, DEFERRED)
                    group = group or argument(call, None, "group")
                    is_raising = _is_true(call, "raiseload") or _is_true(call, "deferred_raiseload")
                    if made in MAPPED_BY and is_deferred and not is_raising:
                        found[name, attribute] = None if group is None else _string(group)
        return found

    def _made_by(self, call: libcst.Call, scope: Scope) -> Iterator[tuple[libcst.Call, Scope]]:
        """Yield a call, and those that a function of the project returns when it is the call of one."""
        yield call, scope
        function = self._symbols.functions.get(self._symbols.resolve(call.func, scope) or "")
        for node in () if function is None else self._symbols.raw_functions[function.scope].returned:
            if isinstance(node, libcst.Call):
                yield node, function.scope

    def is_deferred(self, cls: str, attribute: str) -> bool:
        """Tell whether an attribute of a class is one of these."""
        info = self._definition(cls, attribute)
        return info is not None and (info.name, attribute) in self.deferred

    def raises(self, cls: str, attribute: str) -> bool:
        """Tell whether an attribute is a relationship of a model of kwik that raises where it is not loaded."""
        target = self.target(cls, attribute) if self._definition(cls, attribute) is None else None
        return target is not None and target.is_many is True

    def reads(self, cls: str | None, attribute: str) -> tuple[str, ...]:
        """Return the relationships that lead to what an attribute gives: itself, but for a property of kwik."""
        is_own = cls is None or self._definition(cls, attribute) is not None
        return (None if is_own else self._of_kwik(names.KWIK_PROPERTIES, cls, attribute)) or (attribute,)

    def _of_kwik[Row](self, table: Mapping[tuple[str, str], Row], cls: str, attribute: str) -> Row | None:
        """Return what a table says of an attribute of a model of kwik, or of a class of the project that is one too."""
        names_of_kwik = (name for name in self._symbols.mro(cls) if name not in self._symbols.classes)
        return next((table[name, attribute] for name in names_of_kwik if (name, attribute) in table), None)

    def inverse(self, cls: str, attribute: str) -> str | None:
        """
        Return the relationship that leads back from what a relationship gives, when it takes no query.

        It leads to one object then, by a key that is not on the side of ``cls``: the session has the object already.
        """
        info, target = self._definition(cls, attribute), self.target(cls, attribute)
        has_key = self._definition(cls, f"{attribute}_id") is not None
        if info is None or target is None or target.cls is None or has_key:
            return None
        for call, _ in self._calls_of(info.scope.bindings[attribute]):
            named = _string(argument(call, None, "back_populates"))
            back = None if named is None else self.target(target.cls, named)
            if back is not None:
                return named if back.is_many is False else None
        return None

    def target(self, cls: str, attribute: str) -> Target | None:
        """Return what a relationship gives, None when the attribute is no relationship or is read with a query."""
        info = self._definition(cls, attribute)
        if info is None:
            given = self._of_kwik(names.KWIK_RELATIONSHIPS, cls, attribute)
            return None if given is None else Target(*given)
        bindings = info.scope.bindings[attribute]
        calls = self._calls_of(bindings)
        made = next((made for made in calls if self._last_name(made[0].func, made[1]) == RELATIONSHIP), None)
        if made is None or self._lazy.get((info.name, attribute)) in {DYNAMIC, WRITE_ONLY}:
            return None
        for binding in bindings:
            if isinstance(binding, Assigned) and binding.annotation is not None:
                found = self._annotated_target(binding.annotation, binding.scope)
                if found is not None:
                    return found
        return self._named_target(*made)

    def _annotated_target(self, annotation: libcst.BaseExpression, scope: Scope) -> Target | None:
        node = self._parsed(annotation)
        if not isinstance(node, libcst.Subscript) or self._last_name(node.value, scope) is None:
            return None
        return self.named_in(_elements(node)[0], scope)

    def declared(self, function: FunctionInfo) -> Target | None:
        """Return the model in the return annotation of a function."""
        returns = function.node.returns
        scope = self._symbols.raw_functions[function.scope].outer
        return None if returns is None else self.named_in(returns.annotation, scope)

    def named_in(self, annotation: libcst.BaseExpression, scope: Scope) -> Target | None:
        """Return the only model that an annotation names: many of them in a collection, as ``list[Book] | None``."""
        node, is_many = self._parsed(annotation), False
        match node:
            case libcst.BinaryOperation(left=left, right=right):
                parts = [left, right]
            case libcst.Subscript(value=form):
                parts = _elements(node)
                is_many = (self._symbols.resolve(form, scope) or "").rpartition(".")[2] in COLLECTIONS
            case _:
                cls = None if node is None else self._symbols.annotated_type(node, scope)
                return None if cls is None or not self.is_mapped(cls) else Target(cls, is_many=False)
        found = [target for part in parts if (target := self.named_in(part, scope)) is not None]
        return Target(found[0].cls, is_many or found[0].is_many) if len(found) == 1 else None

    def _parsed(self, node: libcst.BaseExpression) -> libcst.BaseExpression | None:
        return self._symbols.parse(node) if isinstance(node, libcst.SimpleString) else node

    def _named_target(self, call: libcst.Call, scope: Scope) -> Target:
        """Return what ``relationship(X)`` gives by its first argument: the class, its name, or a lambda with it."""
        given = next((arg.value for arg in call.args if arg.keyword is None or arg.keyword.value == "argument"), None)
        if isinstance(given, libcst.Lambda):
            given = given.body
        if isinstance(given, libcst.SimpleString):
            named = self._by_last_name.get(str(given.evaluated_value).rpartition(".")[2], [])
            return Target(named[0] if len(named) == 1 else None, is_many=None)
        name = None if given is None else self._symbols.resolve(given, scope)
        return Target(name if name is not None and self.is_mapped(name) else None, is_many=None)

    # -- attributes --------------------------------------------------------------------------------------------

    def is_loaded(self, cls: str, attribute: str) -> bool:
        """
        Tell whether an attribute has a value that an expiration removes.

        One that no class in sight defines counts; a constant, a method or a property does not.
        """
        info = self._definition(cls, attribute)
        return info is None or self._is_mapped_by(info.scope.bindings[attribute])

    def made_by_database(self, cls: str | None, *, is_update: bool) -> frozenset[str]:
        """
        Return the attributes that a flush leaves without a value, because the database makes it.

        These are those of any model when the class is not known, and also when a base that is not known may have them.
        An insert gives all back but those that a query of their own reads.
        """
        made = self._made if cls is None else {cls: self._made.get(cls, {})}
        moments = {"flush", "update"} if is_update else {"flush"}
        found = frozenset(name for attributes in made.values() for name, at in attributes.items() if at in moments)
        if cls is None or cls not in self._made:
            return found
        is_closed = all(name in self._symbols.classes or self._has_no_other(name) for name in self._symbols.mro(cls))
        others = frozenset() if is_closed else self.made_by_database(None, is_update=is_update)
        return found | (others - self._made[cls].keys())

    @cached_property
    def _made(self) -> dict[str, dict[str, Moment | None]]:
        """When a flush leaves each attribute of each model without a value, as far as its definition is in sight."""
        found: dict[str, dict[str, Moment | None]] = {}
        for cls in filter(self.is_mapped, self._symbols.classes):
            is_eager, moments = self._has_eager_defaults(cls), found.setdefault(cls, {})
            for name in self._symbols.mro(cls):
                info = self._symbols.classes.get(name)
                for attribute, bindings in () if info is None else info.scope.bindings.items():
                    made = {self._moment(call, scope) for call, scope in self._calls_of(bindings)}
                    left = made - {"update", None} if is_eager else made - {None}
                    moments.setdefault(attribute, min(left, default=None))
        return found

    def _has_eager_defaults(self, cls: str) -> bool:
        """Tell whether the mapper has ``eager_defaults: True``, with which an update gives the values back too."""
        value, _ = self.value_of(cls, "__mapper_args__") or (None, None)
        elements = value.elements if isinstance(value, libcst.Dict) else ()
        given = {_string(one.key): one.value for one in elements if isinstance(one, libcst.DictElement)}
        eager = given.get("eager_defaults")
        return isinstance(eager, libcst.Name) and eager.value == "True"

    def _moment(self, call: libcst.Call, scope: Scope) -> Moment | None:
        """Return with which statements a flush leaves an attribute without its value, by the call that defines it."""
        if self._last_name(call.func, scope) == COLUMN_PROPERTY:
            return "flush"
        for arg in call.args:
            name = None if arg.keyword is None else arg.keyword.value
            is_computed = isinstance(arg.value, libcst.Call) and self._last_name(arg.value.func, scope) == COMPUTED
            is_made = name == SERVER_ON_UPDATE and not is_none(arg.value)
            if is_computed or is_made or (name == ON_UPDATE and self.is_sql(arg.value, scope)):
                return "update"
        return None

    def is_sql(self, node: libcst.BaseExpression | None, scope: Scope) -> bool:
        """Tell whether the database evaluates an expression, as ``func.now()`` or ``Book.visits + 1``."""
        match node:
            case libcst.BinaryOperation(left=left, right=right):
                return self.is_sql(left, scope) or self.is_sql(right, scope)
            case libcst.UnaryOperation(expression=inner):
                return self.is_sql(inner, scope)
            case libcst.Call(func=func):
                return self.is_sql(func, scope)
            case libcst.Attribute(value=value, attr=libcst.Name(value=attribute)):
                owner = self._symbols.resolve(value, scope) or ""
                is_model = owner in self._symbols.classes and self.is_mapped(owner)
                return self.is_loaded(owner, attribute) if is_model else self.is_sql(value, scope)
            case libcst.Name():
                return (self._symbols.resolve(node, scope) or "").startswith(SQLALCHEMY)
        return False

    def _is_mapped_by(self, bindings: list[Binding]) -> bool:
        """Tell whether what a class body gives to a name makes an attribute that is mapped."""
        for binding in bindings:
            if isinstance(binding, Assigned) and binding.annotation is not None:
                node = self._parsed(binding.annotation)
                if node is not None and self._last_name(without_subscript(node), binding.scope) in MAPPED_FORMS:
                    return True
        return any(self._last_name(call.func, scope) in MAPPED_BY for call, scope in self._calls_of(bindings))

    def _calls_of(self, bindings: list[Binding]) -> Iterator[tuple[libcst.Call, Scope]]:
        """Yield the calls that define an attribute: its value, or what ``Annotated`` or ``declared_attr`` has."""
        for binding in bindings:
            match binding:
                case Assigned(value=value, scope=scope, annotation=annotation):
                    if isinstance(value, libcst.Call):
                        yield value, scope
                    for node, at in () if annotation is None else self._symbols.annotation_metadata(annotation, scope):
                        if isinstance(node, libcst.Call):
                            yield node, at
                case Defined(name=name):
                    info = self._symbols.functions.get(name)
                    if isinstance(info, FunctionInfo) and any("declared_attr" in item for item in info.decorators):
                        for node in self._symbols.raw_functions[info.scope].returned:
                            if isinstance(node, libcst.Call):
                                yield node, info.scope

    # -- CRUD classes ------------------------------------------------------------------------------------------

    def is_crud(self, cls: str | None) -> bool:
        """Tell whether a class is a CRUD class of kwik, or derives from one."""
        return cls is not None and self._symbols.is_subclass(cls, names.AUTO_CRUD)

    def model_of(self, cls: str) -> str | None:
        """Return the model of a CRUD class, by the type arguments that it, or the nearest base, gives to a base."""
        for name in self._symbols.mro(cls):
            if name in names.CRUD_MODELS and name not in self._symbols.classes:
                return names.CRUD_MODELS[name]
            info = self._symbols.classes.get(name)
            if info is None:
                continue
            scope = info.scope.parent or info.scope
            for base in (arg.value for arg in info.node.bases):
                if isinstance(base, libcst.Subscript) and self.is_crud(self._symbols.resolve(base.value, scope)):
                    given = [item.slice.value for item in base.slice if isinstance(item.slice, libcst.Index)]
                    classes = [self._symbols.resolve(node, scope) for node in given]
                    return next((name for name in classes if name is not None and self.is_mapped(name)), None)
        return None

    def value_of(self, cls: str, name: str) -> tuple[libcst.BaseExpression, Scope] | None:
        """Return the value that a class body gives an attribute, with its scope, when it is certain that it counts."""
        match self._symbols.attribute_bindings(cls, name) if cls in self._symbols.classes else ():
            case [(Assigned(value=value, scope=scope), True)] if value is not None and scope.kind == "class":
                return value, scope
        return None
