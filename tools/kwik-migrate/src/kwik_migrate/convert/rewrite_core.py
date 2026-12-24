"""
The edits that the tables of the analysis ask for, all of them: applied in part, they leave a project that is broken.

Nothing is decided here. What a function, call, ``with`` or annotation becomes is looked up by its place, and what is
in no table stays as it is.

One edit shows in what the code does: ``f"{load()=}"`` prints the text of its expression, which has an ``await`` now.
"""

from __future__ import annotations

from collections import Counter
from itertools import groupby
from operator import itemgetter
from typing import TYPE_CHECKING, cast

import libcst

from kwik_migrate.convert import names, signatures
from kwik_migrate.convert.annotations import RETURN
from kwik_migrate.convert.arguments import direct_call, keyword_of
from kwik_migrate.convert.brackets import Listed
from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.class_checks import classes_named
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.families import overridden_in_kwik
from kwik_migrate.convert.inference import without_subscript
from kwik_migrate.convert.loops import in_its_place
from kwik_migrate.convert.mentions import NameReader
from kwik_migrate.convert.resolve import Resolved, resolve_call
from kwik_migrate.convert.scopes import Imported
from kwik_migrate.convert.signatures import of_function
from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo
from kwik_migrate.convert.transform import Hook
from kwik_migrate.convert.type_names import type_names
from kwik_migrate.convert.uses import call_in_thread, connection_with_options

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.convert.transform import ModuleContext
    from kwik_migrate.report import Entry

    Edit = Callable[[libcst.BaseExpression], libcst.BaseExpression]
    """Returns what takes the place of an expression, given what the edits inside it have made of it."""
    Edits = dict[libcst.CSTNode, Edit]

YIELDED_AND_SENT = 2
"""How many arguments ``AsyncGenerator`` has: it returns nothing."""
WITHOUT_USER = frozenset({"kwik.auth.service.refresh_session", "kwik.api.endpoints.login.refresh"})
"""The functions with a new ``context`` that run where nobody is signed in: no other call has one to pass."""
AS_OTHERS = "pass {}, as the other calls of kwik in the same code do"
NOBODY_SIGNED_IN = (
    "pass `context`: in a route, that of a parameter `context: NoUserContext`, of `kwik.dependencies`, since "
    "nobody is signed in there"
)


class CoreRewrites(Hook):
    """Functions, awaits, sessions and their factories, annotations, and symbols of kwik with a new name."""

    def __init__(self, context: ModuleContext) -> None:
        """Start without any expression to edit."""
        super().__init__(context)
        self._edits: Edits = {}
        """What is known of an expression before it is visited: names that are replaced, for the most part."""
        self._comments: dict[libcst.CSTNode, list[libcst.Comment]] = {}
        """The comments of what was replaced in each original statement, for the lines above it."""
        self._noted: set[libcst.Comment] = set()
        """All of them."""
        self._elsewhere = frozenset(context.analysis.retyped_elsewhere)
        symbols = context.manifest.symbols
        self._renamed = {name: symbol for name, symbol in symbols.items() if symbol.fate == "renamed"}
        context.imports.renamed = {name: symbol.replacement for name, symbol in self._renamed.items()}
        self._read = _Read(context.symbols)
        """The names that the code uses, when one of them may have another name."""
        if self._renamed:
            context.module.wrapper.module.visit(self._read)

    # -- functions ---------------------------------------------------------------------------------------------

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> None:
        """Note what changes in the annotations of a function."""
        info, analysis = self._info(node), self.context.analysis
        changed = analysis.retyped_functions.get(info.name, ())
        raw = self.context.symbols.raw_functions[info.scope]
        scope = raw.outer
        for _, param in raw.parameters:
            if param.name.value in changed and param.annotation is not None:
                self._edits |= self._annotated(param.annotation.annotation, scope)
        if node.returns is not None:
            self._edits |= self._annotated(
                node.returns.annotation,
                scope,
                retypes=RETURN in changed,
                of_generator=info.is_generator and info.name in analysis.to_async,
            )

    def leave_FunctionDef(self, original: libcst.FunctionDef, updated: libcst.FunctionDef) -> libcst.FunctionDef:
        """Make a function a coroutine, or a generator an async one."""
        updated = self._commented(original, updated)
        if self._info(original).name not in self.context.analysis.to_async:
            return updated
        self.context.functions_converted += 1
        return updated.with_changes(asynchronous=libcst.Asynchronous())

    def _info(self, node: libcst.FunctionDef) -> FunctionInfo:
        return cast("FunctionInfo", self.context.symbols.owners[node])

    # -- annotations -------------------------------------------------------------------------------------------

    def visit_AnnAssign(self, node: libcst.AnnAssign) -> None:
        """Note the annotation of an attribute or variable that holds an async session, or the value of an alias."""
        owner, target = self.context.owner, node.target
        attributes = self.context.analysis.retyped_attributes
        if isinstance(owner, ClassInfo) and isinstance(target, libcst.Name):
            if target.value in attributes.get(owner.name, ()):
                self._edits |= self._annotated(node.annotation.annotation, self.context.scope)
        else:
            self._note_elsewhere(node.annotation.annotation)
            self._note_elsewhere(node.value)

    def visit_Assign(self, node: libcst.Assign) -> None:
        """Note the value of an alias."""
        self._note_elsewhere(node.value)

    def visit_TypeAlias(self, node: libcst.TypeAlias) -> None:
        """Note the value of an alias."""
        self._note_elsewhere(node.value)

    def _note_elsewhere(self, node: libcst.BaseExpression | None) -> None:
        if node is not None and self._elsewhere and self.context.at(node) in self._elsewhere:
            self._edits |= self._annotated(node, self.context.scope)

    def _annotated(
        self, annotation: libcst.BaseExpression, scope: Scope, *, retypes: bool = True, of_generator: bool = False
    ) -> Edits:
        """
        Return the edits of an annotation.

        With ``retypes`` it names the async class of a session or the like, and ``of_generator`` says that it is what
        an async generator gives. One in quotes that has an escape gets none: its text is not that of an expression.
        """
        symbols = self.context.symbols
        if isinstance(annotation, libcst.SimpleString):
            parsed = symbols.parse(annotation) if annotation.raw_value == annotation.evaluated_value else None
            edits = {} if parsed is None else self._annotated(parsed, scope, retypes=retypes, of_generator=of_generator)
            return {annotation: _in_quotes(annotation, parsed, edits)} if parsed is not None and edits else {}
        edits = {}
        if of_generator:
            form = without_subscript(annotation)
            if new := names.ASYNC_ITERATORS.get(symbols.resolve(form, scope) or ""):
                edits[annotation] = self._without_result
                edits[form] = self._replacing(form, new, scope)
        for name in type_names(annotation, scope, symbols) if retypes else ():
            if isinstance(name, libcst.SimpleString):
                edits |= self._annotated(name, scope)
            elif new := names.ASYNC_CLASSES.get(symbols.resolve(name, scope) or ""):
                edits[name] = self._replacing(name, new, scope)
        return edits

    def _without_result(self, updated: libcst.BaseExpression) -> libcst.BaseExpression:
        """Return ``Generator[item, sent, result]`` without the result, and any other iterator as it is."""
        if not isinstance(updated, libcst.Subscript) or len(updated.slice) <= YIELDED_AND_SENT:
            return updated
        items = Listed.of(updated.slice, updated.lbracket, updated.rbracket)
        arguments, comments = items.without(YIELDED_AND_SENT)
        self._note(comments)
        written, opening, closing = arguments.written()
        return updated.with_changes(
            slice=written,
            lbracket=updated.lbracket.with_changes(whitespace_after=opening),
            rbracket=updated.rbracket.with_changes(whitespace_before=closing),
        )

    # -- names -------------------------------------------------------------------------------------------------

    def _replacing(self, old: libcst.BaseExpression, new: str, scope: Scope) -> Edit:
        return lambda _: self.context.imports.replace(old, new, scope)

    def _edited(self, original: libcst.BaseExpression, updated: libcst.BaseExpression) -> libcst.BaseExpression:
        edit = self._edits.get(original)
        return updated if edit is None else edit(updated)

    def leave_SimpleString(self, original: libcst.SimpleString, updated: libcst.SimpleString) -> libcst.BaseExpression:
        """Give an annotation in quotes its edit."""
        return self._edited(original, updated)

    def leave_Subscript(self, original: libcst.Subscript, updated: libcst.Subscript) -> libcst.BaseExpression:
        """Give an annotation its edit."""
        return self._edited(original, updated)

    def leave_Name(self, original: libcst.Name, updated: libcst.Name) -> libcst.BaseExpression:
        """Give a name its edit, or the new name of what it stands for."""
        return self._renamed_or_edited(original, updated)

    def leave_Attribute(self, original: libcst.Attribute, updated: libcst.Attribute) -> libcst.BaseExpression:
        """Give a dotted name its edit, or the new name of what it stands for."""
        return self._renamed_or_edited(original, updated)

    def _renamed_or_edited(
        self, original: libcst.BaseExpression, updated: libcst.BaseExpression
    ) -> libcst.BaseExpression:
        if original in self._edits or original not in self._read.found:
            return self._edited(original, updated)
        scope, symbols = self.context.scope, self.context.symbols
        symbol = self._renamed.get(symbols.resolve(original, scope) or "")
        if symbol is None:
            return updated
        if isinstance(updated, libcst.Attribute) and symbol.kind in {"method", "attribute"}:
            return updated.with_changes(attr=libcst.Name(symbol.replacement.rpartition(".")[2]))
        if isinstance(original, libcst.Name):
            _, bindings = symbols.possible_bindings(original.value, scope)
            if not all(isinstance(binding, Imported) for binding in bindings):
                return updated  # a variable of the project that holds it keeps its name
        return self.context.imports.replace(original, symbol.replacement, scope)

    # -- calls -------------------------------------------------------------------------------------------------

    def visit_Comparison(self, node: libcst.Comparison) -> None:
        """Note the classes that ``type(x)`` is compared with."""
        for side in (node.left, *(target.comparator for target in node.comparisons)):
            self._note_classes(side)

    def visit_MatchClass(self, node: libcst.MatchClass) -> None:
        """Note the class of a pattern."""
        self._note_classes(node.cls)

    def _note_classes(self, node: libcst.BaseExpression) -> None:
        for cls in classes_named(node) if self._elsewhere else ():
            self._note_elsewhere(cls)

    def visit_Call(self, node: libcst.Call) -> None:
        """Note the factory whose async counterpart is called, and the classes that a call is given."""
        for arg in node.args if self._elsewhere else ():
            self._note_elsewhere(arg.value)
            self._note_classes(arg.value)
        factory = self.context.analysis.factory_sites.get(self.context.at(node), "")
        if new := names.ASYNC_FACTORIES.get(factory):
            func = without_subscript(node.func)
            if self.context.symbols.resolve(func, self.context.scope) == names.PARTIAL:
                func = node.args[0].value
            self._edits[func] = self._replacing(func, new, self.context.scope)

    def leave_Call(self, original: libcst.Call, updated: libcst.Call) -> libcst.BaseExpression:
        """Await a coroutine, in the place of what ran it in another way."""
        site, analysis = self.context.at(original), self.context.analysis
        if site in analysis.offload_sites:
            return self._keeping_comments(original, direct_call(original, updated, self._extra(original)))
        if site in analysis.loop_sites:
            value = in_its_place(original, updated, self.context.scope, self.context.symbols)
            return self._keeping_comments(original, self.context.awaited(original, updated, value))
        if site in analysis.await_sites:
            return self.context.awaited(original, updated)
        if site in analysis.enter_sites and connection_with_options(original):
            return _with_options_first(updated)
        return updated

    def _extra(self, original: libcst.Call) -> frozenset[str]:
        """Return the names of the arguments of an offload that are for the thread."""
        offload = self.context.symbols.resolve(original.func, self.context.scope) or ""
        return names.THREAD_ONLY_KEYWORDS.get(offload, frozenset())

    # -- comments ----------------------------------------------------------------------------------------------

    def _keeping_comments[Node: libcst.BaseExpression](self, original: libcst.CSTNode, new: Node) -> Node:
        """Return ``new``, and note the comments that it no longer has."""
        kept = Counter(comment.value for comment in _comments_in(new))
        lost = []
        for comment in _comments_in(original):
            if kept[comment.value]:
                kept[comment.value] -= 1
            elif comment not in self._noted:
                lost.append(comment)
        self._note(lost)
        return new

    def _note(self, comments: Sequence[libcst.Comment]) -> None:
        """Keep the comments of what is replaced for the statement that has it, simple or compound."""
        around = next(node for node in reversed(self.context.parents) if isinstance(node, libcst.BaseStatement))
        self._comments.setdefault(around, []).extend(comments)
        self._noted.update(comments)

    def _commented[Node: libcst.BaseStatement](self, original: Node, updated: Node) -> Node:
        """Put the comments of what was replaced in a statement above it."""
        comments = self._comments.pop(original, ())
        if not comments:
            return updated
        lines = [libcst.EmptyLine(comment=comment) for comment in comments]
        return updated.with_changes(leading_lines=[*updated.leading_lines, *lines])  # type: ignore[attr-defined]

    leave_SimpleStatementLine = leave_If = leave_For = leave_While = leave_Match = _commented  # noqa: N815
    leave_Try = leave_TryStar = leave_ClassDef = _commented  # noqa: N815

    # -- with --------------------------------------------------------------------------------------------------

    def leave_With(self, original: libcst.With, updated: libcst.With) -> libcst.With:
        """
        Enter with ``async with``.

        When only some of the items are async, each run of items of one kind gets a ``with`` of its own, inside the one
        before it, so that an item still sees the names of those before.
        """
        updated = self._commented(original, updated)
        kinds = self.context.sort_out(original)
        if not any(kinds):
            return updated
        places = [(kind, [place for place, _ in group]) for kind, group in groupby(enumerate(kinds), itemgetter(1))]
        if len(places) == 1:
            return updated.with_changes(asynchronous=libcst.Asynchronous())
        items = Listed.of(updated.items, updated.lpar, updated.rpar)
        parts = [
            _with_items(updated, items.part(own[0], own[-1] + 1))
            | {"asynchronous": libcst.Asynchronous() if is_async else None}
            for is_async, own in places
        ]
        body: libcst.BaseSuite = updated.body
        for part in reversed(parts[1:]):
            body = libcst.IndentedBlock([libcst.With(**part, body=body)])
        return updated.with_changes(**parts[0], body=body)


class _Read(NameReader):
    """Finds the names that the code uses."""

    def __init__(self, symbols: SymbolIndex) -> None:
        super().__init__(symbols)
        self.found: set[libcst.CSTNode] = set()

    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        self.found.add(node)


class _Editor(libcst.CSTTransformer):
    """Applies edits to an expression."""

    def __init__(self, edits: Edits) -> None:
        super().__init__()
        self._edits = edits

    def on_leave(self, original_node: libcst.CSTNode, updated_node: libcst.CSTNode) -> libcst.CSTNode:
        edit = self._edits.get(original_node)
        return updated_node if edit is None else edit(cast("libcst.BaseExpression", updated_node))


def _in_quotes(node: libcst.SimpleString, parsed: libcst.BaseExpression, edits: Edits) -> Edit:
    """Return the edit of an annotation in quotes, from the edits of the expression in it."""

    def edit(updated: libcst.BaseExpression) -> libcst.BaseExpression:
        code = libcst.Module([]).code_for_node(cast("libcst.CSTNode", parsed.visit(_Editor(edits))))
        return updated.with_changes(value=f"{node.prefix}{node.quote}{code}{node.quote}")

    return edit


def _with_options_first(updated: libcst.Call) -> libcst.Call:
    """Return ``engine.execution_options(...).connect()`` for ``engine.connect().execution_options(...)``."""
    options = cast("libcst.Attribute", updated.func)
    connect = cast("libcst.Call", options.value)
    if connection_with_options(connect):
        connect = _with_options_first(connect)
    engine = cast("libcst.Attribute", connect.func)
    inner = connect.with_changes(
        func=engine.with_changes(attr=options.attr),
        args=updated.args,
        whitespace_before_args=updated.whitespace_before_args,
    )
    return updated.with_changes(
        func=options.with_changes(value=inner, attr=engine.attr),
        args=connect.args,
        whitespace_before_args=connect.whitespace_before_args,
    )


def _comments_in(node: libcst.CSTNode) -> list[libcst.Comment]:
    found = _Comments()
    node.visit(found)
    return found.found


class _Comments(libcst.CSTVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[libcst.Comment] = []

    def visit_Comment(self, node: libcst.Comment) -> None:
        self.found.append(node)


# -- the arguments of a call in a thread -----------------------------------------------------------------------


# -- the items of a with ---------------------------------------------------------------------------------------


def _with_items(node: libcst.With, items: Listed[libcst.WithItem]) -> dict[str, object]:
    """Return the items and parentheses of one of the statements that a ``with`` is split into."""
    written, opening, closing = items.written()
    if not isinstance(node.lpar, libcst.LeftParen) or not isinstance(node.rpar, libcst.RightParen):
        return {"items": written}
    lpar, rpar = node.lpar.with_changes(whitespace_after=opening), node.rpar.with_changes(whitespace_before=closing)
    return {"items": written, "lpar": lpar, "rpar": rpar}


# -- what is reported ------------------------------------------------------------------------------------------


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """
    Return an entry for each call of a function of kwik that lacks a parameter added in 2.0, converted or not.

    So has one of a method in the place of such a function, which has to take the parameter as well.
    A call that a thread makes counts as one: it takes the place of the thread. So does one of the function that a
    ``Depends`` of kwik has, which may take other arguments in 2.0.
    ``**kwargs`` does not count as giving it: what fills the mapping was written before the parameter was there.
    """
    symbols = analysis.facts.symbols
    manifest, found = symbols.manifest, []
    for site in CallGraph.build(symbols).code.calls:
        function = analysis.facts.fixtures.calls.get(site.node, "")
        if function in names.OTHER_PARAMETERS and (lacking := _lacking(site.node, function)):
            path, line = symbols.index.modules[site.module].path, symbols.span_of(site.module, site.node).line
            message = f"`{function}` takes {lacking} in 2.0, which this call does not give"
            found.append(entry("CV023", path, line, message, names.OTHER_PARAMETERS[function][1]))
        call = call_in_thread(site.node, site.scope, symbols) or site.node
        target = resolve_call(call, module=site.module, function=site.owner, symbols=symbols, manifest=manifest)
        if not isinstance(target, Resolved) or site.is_quoted:
            continue
        info = None if target.kind == "kwik" else symbols.functions.get(target.target)
        name = target.target if target.kind == "kwik" else info and overridden_in_kwik(info, symbols, manifest)
        symbol = manifest.symbols.get(name) if name else None
        if symbol is None:
            continue
        given = {*symbol.optional_params, *(keyword_of(arg) for arg in call.args)}
        given |= set() if info is None else _given_to_override(info, call, symbol.added_params, site.scope, symbols)
        if lacking := [name for name in symbol.added_params if name not in given]:
            listed = " and ".join(f"`{name}`" for name in lacking)
            line = symbols.span_of(site.module, site.node).line
            takes = f"`{symbol.name}` takes {listed} in 2.0"
            if info is not None:
                takes = f"`{info.name}` takes {listed} in 2.0, as `{symbol.name}` does"
            is_public = symbol.name in WITHOUT_USER
            fix = NOBODY_SIGNED_IN if is_public else AS_OTHERS.format(listed)
            if "context" in lacking and site.module in analysis.facts.test_modules:
                fixture = "no_user_context" if is_public else "admin_context"
                fix = f"{fix}, or request the fixture `{fixture}` for it"
            message = f"{takes}, which this call does not give"
            found.append(entry("CV023", symbols.index.modules[site.module].path, line, message, fix))
    return found


def _lacking(call: libcst.Call, function: str) -> str:
    """Return the new parameters of a dependency of kwik that a call does not give, nothing for one that is right."""
    now, before = signatures.read(names.OTHER_PARAMETERS[function][0]), signatures.of_kwik(function) or ()
    written = call.with_changes(args=[arg for arg in call.args if arg.star != "**"])
    given = {*(one.name for one in before), *(keyword_of(arg) for arg in call.args)}
    new = [f"`{one.name}`" for one in now if one.name not in given]
    return "" if signatures.fits(written, now) else " and ".join(new)


def _given_to_override(
    info: FunctionInfo, call: libcst.Call, added: Sequence[str], scope: Scope, symbols: SymbolIndex
) -> set[str]:
    """Return what a call gives a method of the project by its place, and those ``added`` that it may leave out."""
    parameters, func = of_function(info), call.func
    if info.scope.receiver == "instance" and isinstance(func, libcst.Attribute):
        is_unbound = symbols.reads_class(func.value, scope) and symbols.super_class(func.value, scope) is None
        parameters = info.parameters if is_unbound else parameters  # its first argument is the object
    is_open = any(one.kind == "var_keyword" for one in parameters)
    has_default = {one.name: one.has_default for one in parameters}
    places = [one.name for one in parameters if one.kind.startswith("positional")]
    if all(arg.star != "*" for arg in call.args):
        places = places[: sum(arg.keyword is None and not arg.star for arg in call.args)]
    return {*places, *(name for name in added if has_default.get(name, is_open))}
