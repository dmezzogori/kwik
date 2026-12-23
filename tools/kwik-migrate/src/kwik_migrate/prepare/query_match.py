"""Find ``session.query(...)`` chains and classify them for the translation to ``select(...)``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import libcst
import libcst.matchers as m
from libcst.metadata import (
    Assignment,
    FunctionScope,
    GlobalScope,
    ParentNodeProvider,
    PositionProvider,
    Scope,
    ScopeProvider,
)

from kwik_migrate.prepare.model_names import ModelNames
from kwik_migrate.report import Entry

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from libcst.metadata import BaseAssignment, MetadataWrapper

SESSION_NAMES = frozenset({"session", "db", "db_session"})
SESSION_ANNOTATION = "Session"
QUERY_ANNOTATION = "Query"
METHODS = frozenset(
    {
        "filter",
        "filter_by",
        "where",
        "join",
        "outerjoin",
        "options",
        "order_by",
        "group_by",
        "having",
        "limit",
        "offset",
        "distinct",
        "execution_options",
        "with_for_update",
    }
)
JOINS = frozenset({"join", "outerjoin"})
TERMINATORS = frozenset(
    {
        *("all", "first", "one", "one_or_none", "scalar", "count", "exists", "get", "update", "delete"),
        *("subquery", "scalar_subquery"),
    }
)
COLUMN_FUNCTIONS = frozenset(
    {"func", "label", "cast", "case", "literal", "literal_column", "coalesce", "column", "distinct"}
)
STRING_NODES = (libcst.SimpleString, libcst.ConcatenatedString, libcst.FormattedString)

Kind = Literal["entity", "row", "column"]
Context = Literal["call", "for", "comprehension"]
Argument = Literal["entity", "column"]


@dataclass(frozen=True)
class _Tail:
    """What follows ``query(...)``: the methods, the terminator and the last node of the chain."""

    methods: list[tuple[str, Sequence[libcst.Arg]]]
    terminator: str | None
    end: libcst.CSTNode


@dataclass(frozen=True)
class Chain:
    """
    A ``session.query(...)`` chain that can be translated.

    ``node`` is the expression the translation replaces: the terminating call, the ``for`` statement or the
    comprehension clause that iterates the query. It belongs to the module of the wrapper given to ``match_chains``.
    """

    node: libcst.Call | libcst.For | libcst.CompFor
    receiver: libcst.BaseExpression
    args: Sequence[libcst.Arg]
    methods: list[tuple[str, Sequence[libcst.Arg]]]
    terminator: str | None
    kind: Kind
    context: Context
    line: int


def _final_name(expr: libcst.BaseExpression) -> str | None:
    if isinstance(expr, libcst.Name):
        return expr.value
    if isinstance(expr, libcst.Attribute):
        return expr.attr.value
    return None


def _leading_name(expr: libcst.BaseExpression) -> libcst.Name | None:
    """Return the first name of a plain dotted name such as ``models`` or ``app.models``, else ``None``."""
    while isinstance(expr, libcst.Attribute):
        expr = expr.value
    return expr if isinstance(expr, libcst.Name) else None


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _is_class_name(name: str) -> bool:
    """Tell whether ``name`` follows the class convention: upper-case initial, and not a CONSTANT_STYLE name."""
    return _is_upper(name) and not (len(name) > 1 and name.isupper())


def _is_upper(name: str) -> bool:
    return name[:1].isupper()


def _annotation_is(annotation: libcst.BaseExpression, name: str) -> bool:
    if isinstance(annotation, libcst.BinaryOperation) and isinstance(annotation.operator, libcst.BitOr):
        return _annotation_is(annotation.left, name) or _annotation_is(annotation.right, name)
    if isinstance(annotation, libcst.SimpleString):
        return annotation.evaluated_value == name
    return _final_name(annotation) == name


_QUERY_SUBSCRIPT = m.Subscript(value=m.OneOf(m.Name(QUERY_ANNOTATION), m.Attribute(attr=m.Name(QUERY_ANNOTATION))))


def _has_query_annotation(annotation: libcst.BaseExpression) -> bool:
    if m.findall(annotation, _QUERY_SUBSCRIPT):
        return True
    for string in m.findall(annotation, m.SimpleString()):
        assert isinstance(string, libcst.SimpleString)  # noqa: S101
        text = string.evaluated_value
        if not isinstance(text, str):
            continue
        try:
            parsed = libcst.parse_expression(text.strip())
        except libcst.ParserSyntaxError:
            continue
        if m.findall(parsed, _QUERY_SUBSCRIPT):
            return True
    return False


class _Matcher(libcst.CSTVisitor):
    def __init__(self, wrapper: MetadataWrapper, path: Path, models: ModelNames) -> None:
        super().__init__()
        self.wrapper = wrapper
        self.path = path
        self.models = models
        self.results: list[Chain | Entry] = []
        self.positions = wrapper.resolve(PositionProvider)
        self.scopes = wrapper.resolve(ScopeProvider)
        self.parents = wrapper.resolve(ParentNodeProvider)
        self._resolving: set[str] = set()

    # -- helpers -----------------------------------------------------------------------------------------------

    def _line(self, node: libcst.CSTNode) -> int:
        return self.positions[node].start.line

    def _report(self, code: str, node: libcst.CSTNode, message: str, fix: str | None = None) -> None:
        severity = "review" if code == "QY013" else "edit"
        self.results.append(Entry(code, self.path, self._line(node), message, fix, severity))

    def _assignment_kind(self, assignment: BaseAssignment) -> Argument | None:
        if not isinstance(assignment, Assignment):
            return None
        node = assignment.node
        if isinstance(node, libcst.ClassDef | libcst.Import | libcst.ImportFrom):
            # ``import app.models as M`` gives a module, whatever its name looks like.
            is_import = isinstance(node, libcst.ImportFrom) and _is_class_name(assignment.name)
            is_class = isinstance(node, libcst.ClassDef) or is_import
            return self._entity(libcst.Name(assignment.name), assignment.scope, is_class=is_class)
        if not isinstance(node, libcst.Name):
            return None
        parent = self.parents.get(node)
        grandparent = self.parents.get(parent) if parent is not None else None
        if isinstance(parent, libcst.AssignTarget) and isinstance(grandparent, libcst.Assign):
            return self._classify(grandparent.value) if len(grandparent.targets) == 1 else None
        if isinstance(parent, libcst.AnnAssign) and parent.target is node and parent.value is not None:
            return self._classify(parent.value)
        return None

    def _entity(self, name: libcst.BaseExpression, scope: Scope | None, *, is_class: bool) -> Argument | None:
        """Classify a name by the files of the run or, where these say nothing, by whether it looks like a class."""
        is_model = None if scope is None else self.models.is_model(self.models.dotted(name, scope, self.path))
        return "entity" if is_model or (is_model is None and is_class) else None

    def _classify_name(self, name: libcst.Name) -> Argument | None:
        scope = self.scopes.get(name)
        assignments = list(scope[name.value]) if scope is not None else []
        if scope is None or not assignments:
            return self._entity(name, scope, is_class=_is_class_name(name.value))
        key = f"{id(scope)}:{name.value}"
        if key in self._resolving:
            return None
        self._resolving.add(key)
        try:
            kinds = {self._assignment_kind(a) for a in assignments}
        finally:
            self._resolving.discard(key)
        return kinds.pop() if len(kinds) == 1 else None

    def _classify(self, expr: libcst.BaseExpression) -> Argument | None:
        if isinstance(expr, libcst.Name):
            return self._classify_name(expr)
        if isinstance(expr, libcst.Attribute):
            return self._classify_attribute(expr)
        if isinstance(expr, libcst.Call) and self._is_column_call(expr):
            return "column"
        return None

    def _classify_attribute(self, expr: libcst.Attribute) -> Argument | None:
        attr = expr.attr.value
        if _is_dunder(attr):
            return None
        leading = _leading_name(expr)
        receiver, scope = self._classify(expr.value), self.scopes.get(leading)
        if receiver == "entity":
            # an attribute of a mapped class is a column, however it is capitalised
            is_constant = scope is not None and self.models.is_constant(self.models.dotted(expr, scope, self.path))
            return None if is_constant or self._is_of_function(leading) else "column"
        if receiver == "column":
            return None if _is_upper(attr) else "column"
        # a module-like receiver: a CapWords attribute is taken as a mapped class, as a CapWords name is, and any other
        # one when the files of the run say so
        is_module = self._is_module_like(expr.value)
        return self._entity(expr, scope, is_class=_is_class_name(attr)) if is_module else None

    def _is_of_function(self, name: libcst.Name | None) -> bool:
        """Tell whether a function gives a name its value, and not by an import: the files do not show what it is."""
        scope = self.scopes.get(name)
        assignments = [] if scope is None or name is None else list(scope[name.value])
        return any(
            isinstance(a, Assignment)
            and not isinstance(a.scope, GlobalScope)
            and not isinstance(a.node, libcst.Import | libcst.ImportFrom)
            for a in assignments
        )

    def _is_module_like(self, receiver: libcst.BaseExpression) -> bool:
        """Tell whether ``receiver`` is a dotted name whose first name is only imported or not bound at all."""
        leading = _leading_name(receiver)
        if leading is None:
            return False
        scope = self.scopes.get(leading)
        assignments = list(scope[leading.value]) if scope is not None else []
        return all(
            isinstance(a, Assignment) and isinstance(a.node, libcst.Import | libcst.ImportFrom) for a in assignments
        )

    def _is_column_call(self, call: libcst.Call) -> bool:
        func = call.func
        if isinstance(func, libcst.Name):
            return func.value in COLUMN_FUNCTIONS
        if not isinstance(func, libcst.Attribute):
            return False
        node: libcst.BaseExpression = func
        while isinstance(node, libcst.Attribute):
            if node.attr.value == "func":
                return True
            node = node.value
        if isinstance(node, libcst.Name) and node.value == "func":
            return True
        return self._classify(func.value) == "column"

    def _is_session(self, receiver: libcst.BaseExpression) -> bool:
        name = _final_name(receiver)
        if name in SESSION_NAMES:
            return True
        if not isinstance(receiver, libcst.Name):
            return False
        scope = self.scopes.get(receiver)
        return isinstance(scope, Scope) and self._annotated_session(receiver.value, scope)

    def _annotated_session(self, name: str, scope: Scope) -> bool:
        current: Scope = scope
        while isinstance(current, FunctionScope):
            assignments = current.assignments[name]
            if assignments:
                return any(self._assignment_annotation_is_session(a.node) for a in assignments)
            current = current.parent
        return False

    def _assignment_annotation_is_session(self, node: libcst.CSTNode) -> bool:
        if isinstance(node, libcst.Param) and node.annotation is not None:
            return _annotation_is(node.annotation.annotation, SESSION_ANNOTATION)
        parent = self.parents.get(node)
        if isinstance(parent, libcst.AnnAssign) and parent.target is node:
            return _annotation_is(parent.annotation.annotation, SESSION_ANNOTATION)
        return False

    # -- visitors ----------------------------------------------------------------------------------------------

    def visit_Param(self, node: libcst.Param) -> None:
        if node.annotation is not None:
            self._check_annotation(node.annotation.annotation)

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> None:
        if node.returns is not None:
            self._check_annotation(node.returns.annotation)

    def _check_annotation(self, annotation: libcst.BaseExpression) -> None:
        if _has_query_annotation(annotation):
            self._report(
                "QY014",
                annotation,
                "annotation uses Query[...], which does not exist on the 2.0 session",
                "annotate with the entity type or Select[...] and update the callers",
            )

    def visit_Call(self, node: libcst.Call) -> None:
        func = node.func
        if not (isinstance(func, libcst.Attribute) and func.attr.value == "query"):
            return
        if self._is_session(func.value):
            self._match_chain(node, func.value)
            return
        self._foreign_query(node)

    def _foreign_query(self, node: libcst.Call) -> None:
        if not node.args:
            return
        first = node.args[0].value
        if isinstance(first, STRING_NODES) or node.args[0].keyword is not None:
            return
        if self._classify(first) == "entity" and not isinstance(first, libcst.Call):
            self._report(
                "QY013",
                node,
                ".query(...) on a receiver that is not recognised as a session; left unchanged",
                "if the receiver is a session, name it session/db/db_session or annotate it with Session",
            )

    def _classify_arguments(self, args: Sequence[libcst.Arg]) -> tuple[Kind | None, str]:
        if not args:
            return None, "query() without arguments"
        kinds: list[Argument] = []
        for arg in args:
            kind = None if arg.star or arg.keyword is not None else self._classify(arg.value)
            if kind is None:
                return None, "cannot tell whether a query argument is an entity or a column"
            kinds.append(kind)
        entities = kinds.count("entity")
        if entities and entities != len(kinds):
            return None, "entities and columns are mixed in one query"
        if not entities:
            return "column", ""
        return ("entity" if entities == 1 else "row"), ""

    def _match_chain(self, query: libcst.Call, receiver: libcst.BaseExpression) -> None:
        kind, why = self._classify_arguments(query.args)
        if kind is None:
            self._report("QY012", query, why, "rewrite this query by hand")
            return
        methods: list[tuple[str, Sequence[libcst.Arg]]] = []
        current: libcst.CSTNode = query
        terminator: str | None = None
        while True:
            parent = self.parents.get(current)
            if isinstance(parent, libcst.Subscript) and parent.value is current:
                self._report("QY011", parent, "slicing a query is not supported", "use limit()/offset() by hand")
                return
            if not (isinstance(parent, libcst.Attribute) and parent.value is current):
                break
            name = parent.attr.value
            call = self.parents.get(parent)
            called = isinstance(call, libcst.Call) and call.func is parent
            if not called or not (name in METHODS or name in TERMINATORS):
                if name in METHODS or name in TERMINATORS:
                    break
                self._report("QY011", parent.attr, f"query method {name!r} is not supported", "rewrite by hand")
                return
            assert isinstance(call, libcst.Call)  # noqa: S101
            if name in TERMINATORS:
                terminator, current = name, call
                break
            methods.append((name, call.args))
            current = call
        self._finish(query, receiver, kind, _Tail(methods, terminator, current))

    def _finish(self, query: libcst.Call, receiver: libcst.BaseExpression, kind: Kind, tail: _Tail) -> None:
        methods, terminator, end = tail.methods, tail.terminator, tail.end
        names = [name for name, _ in methods]
        joined = False
        for name in names:
            joined = joined or name in JOINS
            if name == "filter_by" and joined:
                self._report(
                    "QY016",
                    query,
                    "filter_by after join/outerjoin is ambiguous on 2.1",
                    "use filter() with explicit columns",
                )
                return
        context: Context
        node: libcst.Call | libcst.For | libcst.CompFor
        if terminator is not None:
            context, node = "call", end  # type: ignore[assignment]
        else:
            parent = self.parents.get(end)
            if isinstance(parent, libcst.For) and parent.iter is end:
                context, node = "for", parent
            elif isinstance(parent, libcst.CompFor) and parent.iter is end:
                context, node = "comprehension", parent
            else:
                self._report(
                    "QY010",
                    query,
                    "query is not terminated in the same expression (stored, passed, returned or extended)",
                    "rewrite by hand: build a select(...) and execute it",
                )
                return
        self.results.append(Chain(node, receiver, query.args, methods, terminator, kind, context, self._line(query)))


def match_chains(wrapper: MetadataWrapper, *, path: Path, models: ModelNames | None = None) -> list[Chain | Entry]:
    """
    Return the translatable query chains and the entries for what cannot be translated.

    ``models`` tells which imported names are models where they do not show it themselves.

    The nodes of the chains belong to ``wrapper.module``; callers must transform that module, not the one the
    wrapper was built from.
    """
    matcher = _Matcher(wrapper, path, models or ModelNames())
    wrapper.module.visit(matcher)
    return matcher.results
