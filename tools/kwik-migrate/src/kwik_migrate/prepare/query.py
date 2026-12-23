"""
Translate ``session.query(...)`` chains to 2.0-style ``select(...)`` statements, and the ``prepare query`` run.

Report codes, next to the matcher's (``QY010``-``QY014``, ``QY016``): ``QY001`` (info) a translated site; ``QY011``
(edit) a chain left unchanged because its translation cannot be proven right; ``QY017`` a legacy ``Query`` hook
(``before_compile*``, ``after_bulk_update``/``after_bulk_delete`` listeners, ``query_cls``) that translated queries no
longer pass through: ``edit`` and no file written, or ``review`` when the hooks are explicitly allowed.
"""

from __future__ import annotations

import dataclasses
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m
from libcst.codemod import CodemodContext
from libcst.codemod.visitors import AddImportsVisitor
from libcst.helpers import get_full_name_for_node
from libcst.metadata import (
    FunctionScope,
    GlobalScope,
    ImportAssignment,
    MetadataWrapper,
    ParentNodeProvider,
    PositionProvider,
    Scope,
    ScopeProvider,
)

from kwik_migrate.diffs import unified_diff
from kwik_migrate.index import iter_python_files
from kwik_migrate.prepare.model_names import ModelNames
from kwik_migrate.prepare.query_match import Chain, match_chains
from kwik_migrate.report import Entry, Report, display_path
from kwik_migrate.writing import Rewrites

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from libcst.metadata import BaseAssignment

SQLALCHEMY = "sqlalchemy"
NO_ARGUMENT_TERMINATORS = frozenset(
    {"all", "first", "one", "one_or_none", "scalar", "count", "exists", "scalar_subquery"}
)
WITHOUT_EXECUTION = frozenset({"exists", "scalar_subquery", "subquery"})
"""The terminators that make an expression of the statement, as the methods of ``select()`` with these names do."""
BULK_TERMINATORS = frozenset({"update", "delete"})
BULK_METHODS = frozenset({"filter", "where", "filter_by"})
BULK_OPTION = "synchronize_session"
ENTITY_ONLY = frozenset({"get", *BULK_TERMINATORS})
FIX = "rewrite this query by hand"
TRANSLATED = "session.query(...) chain translated to a select(...) statement"
DROPS_COMMENT = "the translation would drop a comment of this chain"
SHAPE_CHANGED = "the chain no longer has the expected shape once the chains inside it are translated"
LEGACY_HOOKS = frozenset(
    {"before_compile", "before_compile_update", "before_compile_delete", "after_bulk_update", "after_bulk_delete"}
)
LISTEN_FUNCTIONS = frozenset({"listen", "listens_for"})
QUERY_CLASS = "query_cls"
# a file without any of these cannot hold a query chain, a Query annotation or a legacy hook
RELEVANT = re.compile(rb"(?i:query)|before_compile|after_bulk_")
HOOK_FIX = "move the logic to a do_orm_execute session event or apply it to the select() statements"


@dataclass(frozen=True)
class _Plan:
    """A chain accepted for translation; ``used`` tells whether the value of an update/delete is read."""

    chain: Chain
    used: bool
    imports: tuple[str, ...]


class _Refusal(Exception):  # noqa: N818
    """A chain whose translation cannot be proven right."""

    def __init__(self, message: str, code: str = "QY011") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _names_needed(chain: Chain) -> list[str]:
    """Return the ``sqlalchemy`` names the translation of ``chain`` calls."""
    if chain.terminator == "get":
        return []
    if chain.terminator in BULK_TERMINATORS:
        return [chain.terminator]
    if chain.terminator == "count":
        return ["func", "select"]
    return ["select"]


def _check_kind(chain: Chain) -> None:
    if chain.terminator in ENTITY_ONLY and chain.kind != "entity":
        target = "several entities" if chain.kind == "row" else "columns"
        msg = f"query method {chain.terminator!r} on a query of {target} has no 2.0 form"
        raise _Refusal(msg)
    if chain.kind != "entity" and any(name == "filter_by" for name, _ in chain.methods):
        target = "several entities" if chain.kind == "row" else "columns"
        msg = f"filter_by on a query of {target} may pick another entity in select()"
        raise _Refusal(msg, code="QY016")


def _check_arguments(chain: Chain) -> None:
    if not isinstance(chain.node, libcst.Call):
        return
    args = chain.node.args
    terminator = chain.terminator
    if terminator in NO_ARGUMENT_TERMINATORS and args:
        msg = f"query method {terminator!r} called with arguments"
        raise _Refusal(msg)
    if terminator == "subquery" and not (not args or (len(args) == 1 and _is_name_of_subquery(args[0]))):
        msg = "query method 'subquery' takes no more than a name in select()"
        raise _Refusal(msg)
    if terminator == "count" and any(name == "execution_options" for name, _ in chain.methods):
        msg = "the options of 'execution_options' would be those of the subquery that select() counts, and be lost"
        raise _Refusal(msg)
    if terminator == "count" and any(name == "with_for_update" for name, _ in chain.methods):
        msg = "'with_for_update' also locks the count itself here, which PostgreSQL refuses, and select() does not"
        raise _Refusal(msg)
    if terminator == "get":
        if chain.methods:
            msg = f"query method 'get' after {chain.methods[0][0]!r} is not supported"
            raise _Refusal(msg)
        if len(args) != 1 or args[0].star or args[0].keyword is not None:
            msg = "query method 'get' needs exactly one positional primary key"
            raise _Refusal(msg)
    if terminator in BULK_TERMINATORS:
        _check_bulk(chain, terminator, args)


def _is_name_of_subquery(arg: libcst.Arg) -> bool:
    return not arg.star and (arg.keyword is None or arg.keyword.value == "name")


def _check_bulk(chain: Chain, terminator: str, args: Sequence[libcst.Arg]) -> None:
    for name, _ in chain.methods:
        if name not in BULK_METHODS:
            msg = f"query method {name!r} before {terminator!r} is not supported"
            raise _Refusal(msg)
    options = args
    if terminator == "update":
        if not args or args[0].star or args[0].keyword is not None:
            msg = "query method 'update' needs the values as its first positional argument"
            raise _Refusal(msg)
        options = args[1:]
    for arg in options:
        keyword = arg.keyword.value if arg.keyword is not None else None
        if arg.star or keyword != BULK_OPTION:
            what = f"argument {keyword!r}" if keyword is not None else "a positional or unpacked argument"
            msg = f"query method {terminator!r} with {what} is not supported"
            raise _Refusal(msg)


def _is_sqlalchemy_import(assignment: BaseAssignment, name: str) -> bool:
    if not isinstance(assignment, ImportAssignment):
        return False
    node = assignment.node
    if not isinstance(node, libcst.ImportFrom) or node.relative or node.module is None:
        return False
    module = get_full_name_for_node(node.module) or ""
    if module != SQLALCHEMY and not module.startswith(f"{SQLALCHEMY}."):
        return False
    if isinstance(node.names, libcst.ImportStar):
        return False
    for alias in node.names:
        bound = alias.evaluated_alias or alias.evaluated_name
        if bound == name:
            return alias.evaluated_name == name
    return False


class _Planner:
    """Decide which chains are translated and which names must be imported."""

    def __init__(self, wrapper: MetadataWrapper, path: Path) -> None:
        self.path = path
        self.parents = wrapper.resolve(ParentNodeProvider)
        self.scopes = wrapper.resolve(ScopeProvider)
        self.positions = wrapper.resolve(PositionProvider)
        self.star_import = bool(m.findall(wrapper.module, m.ImportStar()))

    def plan(self, chain: Chain) -> _Plan | Entry:
        try:
            _check_kind(chain)
            _check_arguments(chain)
            imports = self._check_names(chain)
        except _Refusal as refusal:
            return Entry(refusal.code, self.path, chain.line, refusal.message, FIX, "edit")
        used = not isinstance(self.parents.get(chain.node), libcst.Expr)
        return _Plan(chain, used, tuple(imports))

    def _container(self, assignment: BaseAssignment) -> libcst.CSTNode | None:
        """Return the node whose body holds the import statement of ``assignment``."""
        statement = self.parents.get(assignment.node)
        block = self.parents.get(statement) if statement is not None else None
        if isinstance(block, libcst.IndentedBlock):
            return self.parents.get(block)
        return block

    def _available(self, assignment: BaseAssignment, chain: Chain, scope: Scope) -> bool:
        """Tell whether an import binds its name unconditionally before ``chain`` runs."""
        container = self._container(assignment)
        imported = self.positions[assignment.node].start
        used = self.positions[chain.receiver].start
        before = (imported.line, imported.column) < (used.line, used.column)
        if isinstance(container, libcst.Module):
            return before or _deferred(scope)
        return isinstance(container, libcst.FunctionDef) and before

    def _conditional_module_import(self, assignment: BaseAssignment) -> bool:
        return isinstance(assignment.scope, GlobalScope) and not isinstance(self._container(assignment), libcst.Module)

    def _check_names(self, chain: Chain) -> list[str]:
        """Return the names to import; refuse when one is bound to something other than sqlalchemy's."""
        needed = _names_needed(chain)
        if needed and self.star_import:
            msg = f"a star import may bind {', '.join(needed)}; the translation needs sqlalchemy's"
            raise _Refusal(msg)
        scope = self.scopes.get(chain.receiver)
        if needed and scope is None:
            msg = "cannot tell which names are visible here"
            raise _Refusal(msg)
        missing: list[str] = []
        for name in needed:
            assignments = list(scope[name]) if scope is not None else []
            if not assignments:
                missing.append(name)
                continue
            if not all(_is_sqlalchemy_import(a, name) for a in assignments):
                msg = f"name {name!r} is bound to something other than sqlalchemy's {name} here"
                raise _Refusal(msg)
            if scope is not None and any(self._available(a, chain, scope) for a in assignments):
                continue
            if not all(self._conditional_module_import(a) for a in assignments):
                msg = f"name {name!r} is imported from sqlalchemy only conditionally or after this use"
                raise _Refusal(msg)
            missing.append(name)
        return missing


def _deferred(scope: Scope) -> bool:
    """Tell whether code in ``scope`` runs inside a function, after the module has been executed."""
    current: Scope = scope
    while not isinstance(current, GlobalScope):
        if isinstance(current, FunctionScope):
            return True
        current = current.parent
    return False


# -- building the translation ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Spine:
    """The ``session.query(...)`` call and the method calls that follow it, from the transformed tree."""

    query: libcst.Call
    receiver: libcst.BaseExpression
    links: list[tuple[libcst.Attribute, libcst.Call]]


class _ShapeError(Exception):
    """The transformed chain no longer has the shape the matcher found."""


def _spine(end: libcst.BaseExpression, methods: int) -> _Spine:
    links: list[tuple[libcst.Attribute, libcst.Call]] = []
    node = end
    for _ in range(methods):
        if not (isinstance(node, libcst.Call) and isinstance(node.func, libcst.Attribute)):
            raise _ShapeError
        links.append((node.func, node))
        node = node.func.value
    if not (isinstance(node, libcst.Call) and isinstance(node.func, libcst.Attribute)):
        raise _ShapeError
    links.reverse()
    return _Spine(node, node.func.value, links)


def _call(value: libcst.BaseExpression, name: str, args: Sequence[libcst.Arg] = ()) -> libcst.Call:
    return libcst.Call(func=libcst.Attribute(value=value, attr=libcst.Name(name)), args=args)


def _statement(spine: _Spine, function: str, renames: Mapping[str, str] | None = None) -> libcst.BaseExpression:
    """Return ``function(<query args>)`` followed by the methods of the chain, renamed by ``renames``."""
    node: libcst.BaseExpression = spine.query.with_changes(func=libcst.Name(function))
    for attribute, call in spine.links:
        name = attribute.attr.value
        renamed = (renames or {}).get(name, name)
        node = call.with_changes(func=attribute.with_changes(value=node, attr=libcst.Name(renamed)))
    return node


def _result(spine: _Spine, kind: str, statement: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return ``S.execute(stmt)`` followed by the calls that give the rows the legacy query gave."""
    result: libcst.BaseExpression = _call(spine.receiver, "execute", [libcst.Arg(statement)])
    if kind == "entity":
        result = _call(_call(result, "scalars"), "unique")
    elif kind == "row":
        result = _call(result, "unique")
    return result


def _carried(call: libcst.Call, value: libcst.BaseExpression, name: str, args: Sequence[libcst.Arg]) -> libcst.Call:
    """Return ``value.name(args)`` keeping the dot and the whitespace (and comments) of the terminating ``call``."""
    attribute = call.func
    if not isinstance(attribute, libcst.Attribute):
        raise _ShapeError
    func = attribute.with_changes(value=value, attr=libcst.Name(name))
    return call.with_changes(func=func, args=args, lpar=(), rpar=())


def _without_plain_comma(arg: libcst.Arg) -> libcst.Arg:
    """Drop the comma after ``arg`` unless a line break or comment is attached to it."""
    comma = arg.comma
    if isinstance(comma, libcst.Comma) and not any(
        isinstance(w, libcst.ParenthesizedWhitespace) for w in (comma.whitespace_before, comma.whitespace_after)
    ):
        return arg.with_changes(comma=libcst.MaybeSentinel.DEFAULT)
    return arg


def _bulk(spine: _Spine, plan: _Plan, call: libcst.Call) -> libcst.BaseExpression:
    terminator = plan.chain.terminator or ""
    statement = _statement(spine, terminator, {"filter": "where"})
    options = list(call.args)
    argument = libcst.Arg(statement)
    if terminator == "update":
        values = options.pop(0)
        statement = _carried(call, statement, "values", [_without_plain_comma(values) if options else values])
        if options:
            statement = _call(statement, "execution_options", options)
        argument = libcst.Arg(statement)
    elif options:
        argument = libcst.Arg(_carried(call, statement, "execution_options", options))
    elif isinstance(call.func, libcst.Attribute):
        argument = libcst.Arg(statement, whitespace_after_arg=call.func.dot.whitespace_before)
    result: libcst.BaseExpression = _call(spine.receiver, "execute", [argument])
    if plan.used:
        result = libcst.Attribute(value=result, attr=libcst.Name("rowcount"))
    return result


def _translate_call(plan: _Plan, call: libcst.Call) -> libcst.BaseExpression:
    """Return the translation of the terminating call ``call`` (already transformed inside)."""
    chain = plan.chain
    terminator = chain.terminator or ""
    attribute = call.func
    if not isinstance(attribute, libcst.Attribute):
        raise _ShapeError
    spine = _spine(attribute.value, len(chain.methods))
    if terminator in BULK_TERMINATORS:
        return _bulk(spine, plan, call).with_changes(lpar=call.lpar, rpar=call.rpar)
    if terminator == "get":
        model = spine.query.args[0].with_changes(comma=libcst.Comma(whitespace_after=libcst.SimpleWhitespace(" ")))
        return call.with_changes(func=attribute.with_changes(value=spine.receiver), args=[model, *call.args])
    statement = _statement(spine, "select")
    if terminator in WITHOUT_EXECUTION:
        return call.with_changes(func=attribute.with_changes(value=statement))
    if terminator == "count":
        counted = _call(
            libcst.Call(func=libcst.Name("select"), args=[libcst.Arg(_call(libcst.Name("func"), "count"))]),
            "select_from",
            [libcst.Arg(_carried(call, statement, "subquery", []))],
        )
        return _call(spine.receiver, "scalar", [libcst.Arg(counted)]).with_changes(lpar=call.lpar, rpar=call.rpar)
    if terminator == "first":
        statement = _call(statement, "limit", [libcst.Arg(libcst.Integer("1"))])
    name = terminator
    if terminator == "scalar":
        name = "one_or_none" if chain.kind == "entity" else "scalar_one_or_none"
    result = _result(spine, chain.kind, statement)
    return call.with_changes(func=attribute.with_changes(value=result, attr=libcst.Name(name)))


def _translate_iteration(plan: _Plan, end: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return the translation of the iterated chain ending at ``end``, keeping its parentheses outside."""
    bare = end.with_changes(lpar=(), rpar=())
    spine = _spine(bare, len(plan.chain.methods))
    result = _result(spine, plan.chain.kind, _statement(spine, "select"))
    return result.with_changes(lpar=end.lpar, rpar=end.rpar)


def _comments(node: libcst.CSTNode) -> Counter[str]:
    return Counter(comment.value for comment in m.findall(node, m.Comment()))


class _Rewriter(libcst.CSTTransformer):
    """Replace the planned chains; a translation that would lose a comment or cannot be built is not applied."""

    def __init__(self, plans: dict[int, _Plan]) -> None:
        super().__init__()
        self.plans = plans
        self.dropped: set[int] = set()
        self.failed: set[int] = set()

    def _keeps_comments(self, original: libcst.CSTNode, before: libcst.CSTNode, after: libcst.CSTNode) -> bool:
        if _comments(before) - _comments(after):
            self.dropped.add(id(original))
            return False
        return True

    def leave_Call(self, original_node: libcst.Call, updated_node: libcst.Call) -> libcst.BaseExpression:
        plan = self.plans.get(id(original_node))
        if plan is None:
            return updated_node
        try:
            translated = _translate_call(plan, updated_node)
        except _ShapeError:
            self.failed.add(id(original_node))
            return updated_node
        return translated if self._keeps_comments(original_node, updated_node, translated) else updated_node

    def _iteration(self, original: libcst.For | libcst.CompFor, updated: libcst.For | libcst.CompFor) -> libcst.CSTNode:
        plan = self.plans.get(id(original))
        if plan is None:
            return updated
        try:
            translated = _translate_iteration(plan, updated.iter)
        except _ShapeError:
            self.failed.add(id(original))
            return updated
        if not self._keeps_comments(original, updated.iter, translated):
            return updated
        return updated.with_changes(iter=translated)

    def leave_For(self, original_node: libcst.For, updated_node: libcst.For) -> libcst.For:
        return self._iteration(original_node, updated_node)  # type: ignore[return-value]

    def leave_CompFor(self, original_node: libcst.CompFor, updated_node: libcst.CompFor) -> libcst.CompFor:
        return self._iteration(original_node, updated_node)  # type: ignore[return-value]


def rewrite_module(module: libcst.Module, *, path: Path) -> tuple[libcst.Module, list[Entry]]:
    """
    Translate the ``session.query(...)`` chains of ``module`` that can be proven right.

    Returns the new module and the entries: the matcher's, one ``QY001`` (info) per translated site and one entry
    per chain left unchanged. Chains nested in the arguments of another chain are translated inside it.
    """
    return _rewrite(MetadataWrapper(module), path, ModelNames())


def _rewrite(wrapper: MetadataWrapper, path: Path, models: ModelNames) -> tuple[libcst.Module, list[Entry]]:
    """Translate the chains of ``wrapper.module``; see ``rewrite_module``."""
    planner = _Planner(wrapper, path)
    matched = match_chains(wrapper, path=path, models=models)
    results = [one if isinstance(one, Entry) else planner.plan(one) for one in matched]
    plans = {id(r.chain.node): r for r in results if isinstance(r, _Plan)}
    if not plans:
        return wrapper.module, [r for r in results if isinstance(r, Entry)]
    rewriter = _Rewriter(plans)
    rewritten = wrapper.module.visit(rewriter)
    entries: list[Entry] = []
    imports: set[str] = set()
    for result in results:
        if isinstance(result, Entry):
            entries.append(result)
        elif id(result.chain.node) in rewriter.dropped:
            entries.append(Entry("QY011", path, result.chain.line, DROPS_COMMENT, FIX, "edit"))
        elif id(result.chain.node) in rewriter.failed:
            entries.append(Entry("QY011", path, result.chain.line, SHAPE_CHANGED, FIX, "edit"))
        else:
            entries.append(Entry("QY001", path, result.chain.line, TRANSLATED, None, "info"))
            imports.update(result.imports)
    if imports:
        rewritten = _add_imports(rewritten, sorted(imports))
    return rewritten, entries


_TOP_IMPORT = m.SimpleStatementLine(body=[m.ImportFrom() | m.Import()])


def _add_imports(module: libcst.Module, names: Sequence[str]) -> libcst.Module:
    """
    Import ``names`` from ``sqlalchemy`` with libcst's ``AddImportsVisitor``.

    The visitor only reads and changes the statements up to the first one after the leading import block (after a
    docstring), so it runs on that head of the module alone, without visiting and copying the rest of the module.
    """
    end = 1
    while end < len(module.body) and m.matches(module.body[end], _TOP_IMPORT):
        end += 1
    head = module.with_changes(body=module.body[: end + 1])
    context = CodemodContext()
    for name in names:
        AddImportsVisitor.add_needed_import(context, SQLALCHEMY, name)
    head = AddImportsVisitor(context).transform_module(head)
    return head.with_changes(body=(*head.body, *module.body[end + 1 :]))


class _HookScanner(libcst.CSTVisitor):
    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        self.entries: list[Entry] = []
        self.blocks: list[str] = []

    def _report(self, node: libcst.CSTNode, message: str) -> None:
        line = self.get_metadata(PositionProvider, node).start.line
        self.entries.append(Entry("QY017", self.path, line, message, HOOK_FIX, "review"))

    def visit_ClassDef(self, node: libcst.ClassDef) -> None:  # noqa: ARG002
        self.blocks.append("class")

    def leave_ClassDef(self, original_node: libcst.ClassDef) -> None:  # noqa: ARG002
        self.blocks.pop()

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> None:  # noqa: ARG002
        self.blocks.append("function")

    def leave_FunctionDef(self, original_node: libcst.FunctionDef) -> None:  # noqa: ARG002
        self.blocks.pop()

    def visit_Assign(self, node: libcst.Assign) -> None:
        for target in node.targets:
            self._query_class_target(target.target)

    def visit_AnnAssign(self, node: libcst.AnnAssign) -> None:
        if node.value is not None:
            self._query_class_target(node.target)

    def _query_class_target(self, target: libcst.BaseExpression) -> None:
        """Report ``X.query_cls = ...`` anywhere and ``query_cls = ...`` in a class body."""
        on_attribute = isinstance(target, libcst.Attribute) and target.attr.value == QUERY_CLASS
        in_class = isinstance(target, libcst.Name) and target.value == QUERY_CLASS and self.blocks[-1:] == ["class"]
        if on_attribute or in_class:
            self._report(target, f"{QUERY_CLASS} set on a session class: translated queries no longer use it")

    def visit_Call(self, node: libcst.Call) -> None:
        name = (get_full_name_for_node(node.func) or "").rsplit(".", 1)[-1]
        for arg in node.args:
            if arg.keyword is not None and arg.keyword.value == QUERY_CLASS:
                self._report(arg, f"{QUERY_CLASS}=: translated queries no longer use this Query class")
            value = arg.value
            if name in LISTEN_FUNCTIONS and isinstance(value, libcst.SimpleString):
                hook = value.evaluated_value
                if hook in LEGACY_HOOKS:
                    self._report(arg, f"legacy Query hook {hook!r}: translated queries no longer pass through it")


def scan_hooks(wrapper: MetadataWrapper, *, path: Path) -> list[Entry]:
    """Return one ``QY017`` (review) entry per legacy ``Query`` hook or ``query_cls`` setting in the module."""
    scanner = _HookScanner(path)
    wrapper.visit(scanner)
    return scanner.entries


def _parse(path: Path) -> tuple[bytes, libcst.Module] | Entry:
    """Return the bytes and the parsed module of ``path``, or a ``PARSE`` entry."""
    try:
        source = path.read_bytes()
        return source, libcst.parse_module(source)
    except libcst.ParserSyntaxError as exc:
        return Entry("PARSE", path, exc.raw_line, f"cannot parse file: {exc.message}")
    except (OSError, UnicodeDecodeError, LookupError, SyntaxError) as exc:
        return Entry("PARSE", path, 1, f"cannot read file: {exc}")


def run(
    paths: Sequence[Path],
    *,
    root: Path,
    allow_query_hooks: bool = False,
    excluded: dict[Path, str] | None = None,
) -> tuple[Report, dict[Path, str], Rewrites]:
    """
    Translate the query chains of every Python file under ``paths``, without writing.

    Returns the report, a unified diff per changed file, and the files to write. Every file is parsed once and scanned
    for legacy ``Query`` hooks. When a hook is found and ``allow_query_hooks`` is false, its ``QY017`` entries are
    ``edit`` and there is no file to write; otherwise they are ``review``. Files are read and written as bytes, so
    their encoding and line endings are kept. ``excluded`` gets the files that are not read: see ``iter_python_files``.
    """
    report = Report(root=root)
    diffs: dict[Path, str] = {}
    files = Rewrites({}, {})
    hooks: list[Entry] = []
    paths = list(iter_python_files(paths, root=root, excluded=excluded))
    models = ModelNames(paths, root=root)
    for path in paths:
        parsed = _parse(path)
        if isinstance(parsed, Entry):
            report.add(parsed)
            continue
        source, module = parsed
        if not RELEVANT.search(source):
            continue
        wrapper = MetadataWrapper(module, unsafe_skip_copy=True)
        rewritten, entries = _rewrite(wrapper, path, models)
        report.extend(entries)
        hooks.extend(scan_hooks(wrapper, path=path))
        data = rewritten.code.encode(rewritten.encoding)
        if data != source:
            diffs[path] = unified_diff(source, data, display_path(path, root))
            files.parsed[path], files.converted[path] = source, data
    if hooks and not allow_query_hooks:
        hooks = [dataclasses.replace(entry, severity="edit") for entry in hooks]
        files = Rewrites({}, {})
    report.extend(hooks)
    return report, diffs, files
