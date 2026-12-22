"""
What is reported of the state of sessions, of names that 2.0 removes, and of code that stays sync.

Nothing is rewritten here, and what the analysis reports already is not reported again. Each rule says in its docstring
what it does not see. No rule reports anything of a function that works on a sync connection.
"""

from __future__ import annotations

from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING

import libcst
from libcst.helpers import get_absolute_module_from_package_for_import, get_full_name_for_node
from libcst.metadata import ExpressionContext, ExpressionContextProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.contexts import WITH_SYNC_SESSION
from kwik_migrate.convert.fixpoint import nearest
from kwik_migrate.convert.loading import DELETED
from kwik_migrate.convert.models import DYNAMIC, RAISE
from kwik_migrate.convert.objects import WITH_QUERY, LazyRead, ObjectReader, StaleRead
from kwik_migrate.convert.roots import EXTERNAL_OVERRIDE
from kwik_migrate.convert.session_calls import ASYNC_SESSION, SessionCalls, is_inside, shown
from kwik_migrate.convert.symbols import FunctionInfo

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.loaded import Entity
    from kwik_migrate.convert.manifest import Symbol
    from kwik_migrate.convert.session_calls import SessionCall
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.report import Entry

QUERY = "query"
BEGIN = "begin"
OWN_FINDINGS = frozenset({"CV020", "CV022", "CV030", "CV031", "CV034", "CV054"})
"""The codes of what the analysis finds in a function: such a function has its finding."""

FACTORY = "`{}` is an `async_sessionmaker` in 2.0: what it makes is an `AsyncSession`"
CHECK_FACTORY = "check what the session it makes is used for: `async with` enters it, and its methods are awaited"
LEFT_QUERY = "`{}(...)` in `{}`: the session becomes an `AsyncSession`, which has no `query`"
TRANSLATE = "write it with `select(...)`, as `kwik-migrate prepare query` does, and convert again"
OWN_SESSION = "give it a sync engine or session of its own: it cannot use one of the async code"
NOTHING_TO_DO = "nothing has to change while it stays sync"
ADD_ROOT = "add it to `async_roots` when async code runs it"
REMOVE = "remove it, with what uses it"

LAZY = "loads lazily, which an async session cannot do"
HOW_LOADED = {
    RAISE: 'is `lazy="raise"` in 2.0, so the read raises',
    WITH_QUERY: "only a query loads, and an async session sends none on access",
}
"""What a message says of a relationship; ``LAZY`` for any other."""
READS = "`{}` reads `{}`"
WITHOUT = "{}, which {}: the object from line {} does not have it"
UNCERTAIN = "{}, which {}: it is not certain that the object from line {} has it"
CLASS_UNKNOWN = (
    "`{}` may read a relationship that is not loaded: some model has one of that name, and the class of the object "
    "from line {} is not known"
)
LOAD_WITH = "load it with the object: {}"
UNDER = "`.{}`, after the option that loads `{}`"
OF_ALIAS = "{}, where `alias` is the `aliased(...)` that the statement selects,"
IN_OPTIONS = "the options of the statement or of `get`"
LOAD_BEFORE = "load it before, by its name: `{}`"
LOAD_BEFORE_DELETED = "load it before the object is deleted, by its name: `{}`"
REFRESH = 'await session.refresh({}, ["{}"])'
CHECK_LOADED = "check that what loads the object loads `{}` with it"
QUERY_APART = "read the related objects with a `select(...)` of their own"

STALE = "`{}` is read after `{}` on line {}, which may {}: an async session cannot load it on access"
EXPIRED = "have removed its value"
FLUSHED = "leave the value that the database made there"
LOAD_AGAIN = "load it again before it is read, as with `{}`, or keep the value in a variable from before"
LOAD_FLUSHED = "load it after the flush, as with `{}`"

MAX_SHOWN = 60
"""How much of an expression a message shows."""


def report(analysis: Analysis, config: Config) -> list[Entry]:
    """Return the entries of the rules of this module, in the order of the source."""
    rules = _Rules(analysis, config)
    return sorted(
        [
            *rules.session_factories(),
            *rules.object_reads(),
            *rules.queries(),
            *rules.removed_names(),
            *rules.kept_functions(),
        ]
    )


class _Rules:
    def __init__(self, analysis: Analysis, config: Config) -> None:
        self._analysis = analysis
        self._config = config
        self._facts = analysis.facts
        self._symbols = analysis.facts.symbols
        self._code = analysis.facts.graph.code
        self._sessions = SessionCalls(analysis)
        self._calls = list(self._sessions.all())

    def _entry(self, code: str, module: str, line: int, message: str, fix: str) -> Entry:
        return entry(code, self._symbols.index.modules[module].path, line, message, fix)

    def _line(self, module: str, node: libcst.CSTNode) -> int:
        return self._symbols.span_of(module, node).line

    def _shown(self, module: str, node: libcst.CSTNode) -> str:
        """Return the code of an expression, without its beginning when it is long."""
        text = shown(self._symbols.index.modules[module], node)
        return text if len(text) <= MAX_SHOWN else f"...{text[-MAX_SHOWN:]}"

    def _attributes(self) -> Iterator[Site[libcst.Attribute]]:
        """Yield the attributes in the code, called or not, and also those that are assigned."""
        yield from self._code.reads
        for site in self._code.calls:
            if isinstance(site.node.func, libcst.Attribute) and not site.is_quoted:
                yield _at(site, site.node.func)

    # -- the session factory of the application ----------------------------------------------------------------

    def session_factories(self) -> Iterator[Entry]:
        """
        Yield ``CV036`` for each read of ``app.state.SessionLocal``, also where it is called.

        One whose session ``async with`` enters, also through ``begin()``, is as 2.0 has it already. The application is
        an object known to be a FastAPI one, or a name or attribute ``app``.

        Not seen: the state under a name of its own (``state = app.state``), ``getattr``, and an application of another
        name whose class nothing says.
        """
        entered = {site.node.func for site in self._code.calls if site.node in self._code.awaited}
        entered |= {func.value for func in entered if isinstance(func, libcst.Attribute) and func.attr.value == BEGIN}
        for site in self._attributes():
            if site.node in entered or is_inside(site.caller, self._analysis.excluded):
                continue
            if self._symbols.is_app_session_factory(site.node, site.scope) and self._is_read(site):
                message = FACTORY.format(self._shown(site.module, site.node))
                yield self._entry("CV036", site.module, self._line(site.module, site.node.attr), message, CHECK_FACTORY)

    def _is_read(self, site: Site[libcst.Attribute]) -> bool:
        contexts = self._symbols.index.modules[site.module].wrapper.resolve(ExpressionContextProvider)
        return contexts.get(site.node, ExpressionContext.LOAD) is ExpressionContext.LOAD

    # -- removed names -----------------------------------------------------------------------------------------

    def removed_names(self) -> Iterator[Entry]:
        """
        Yield ``CV080`` for each import of a name that 2.0 removes, and each place that reaches one in another way.

        Such a place reads it from its module (``autocrud._sort_query``), or from an object of a known class. A name of
        the project counts as its own, also in kwik itself. An import from a module of the project that has the name
        from kwik is not reported again: the import in that module is.

        Not seen: a name that ``import *`` brings in, one in a string (a quoted annotation, ``importlib``, the target
        of a patch), and a removed fixture that a test only requests by its name.
        """
        removed = {name: symbol for name, symbol in self._symbols.manifest.symbols.items() if symbol.fate == "removed"}
        removed = {name: symbol for name, symbol in removed.items() if not self._is_own(name)}
        last_names = {name.rpartition(".")[2] for name in removed}
        for site in self._attributes():
            if site.node.attr.value not in last_names or is_inside(site.caller, self._analysis.excluded):
                continue
            name = self._symbols.resolve(site.node, site.scope) or ""
            if name in removed and removed[name].kind != "module":
                yield self._removed(site.module, site.node.attr, name, removed[name])
        sources = {*removed, *(name.rpartition(".")[0] for name in removed)}
        for module in self._symbols.index.iter_modules():
            if self._symbols.module_scopes[module.name].loaded.isdisjoint(sources):
                continue  # nothing in it imports from there
            package = module.name if module.path.name == "__init__.py" else module.name.rpartition(".")[0]
            finder = _Imports(package, removed)
            module.wrapper.module.visit(finder)
            for node, name in finder.found:
                yield self._removed(module.name, node, name, removed[name])

    def _is_own(self, name: str) -> bool:
        """Tell whether a dotted name is one of a module of the project."""
        parts = name.split(".")
        return any(".".join(parts[:count]) in self._symbols.module_scopes for count in range(1, len(parts) + 1))

    def _removed(self, module: str, node: libcst.CSTNode, name: str, symbol: Symbol) -> Entry:
        message, fix = f"`{name}` is removed in 2.0", REMOVE
        if symbol.replacement:
            message, fix = f"{message}: `{symbol.replacement}` replaces it", f"use `{symbol.replacement}`"
        elif symbol.note:
            message = f"{message}: {symbol.note}"
        return self._entry("CV080", module, self._line(module, node), message, fix)

    # -- objects -----------------------------------------------------------------------------------------------

    def object_reads(self) -> Iterator[Entry]:
        """
        Yield an entry for each attribute that a function reads and an object does not have, once on each path.

        ``CV037`` is for a value that a ``flush`` or an expiration removed. After ``flush()``, that is one the database
        makes, of an object that the function added or changed: on update (``onupdate`` with SQL, ``server_onupdate``,
        ``Computed``), and on any flush for a ``column_property`` and for an attribute that was assigned SQL. An insert
        gives the other values back. When the class is not known, it is an attribute with the name of such a one of some
        model. After ``expire(x)`` or ``expire_all()``, it is any attribute that nothing loaded again, the primary key
        and relationships included.

        ``CV045`` is for a relationship that the object was not loaded with, and ``CV038`` for one where that is not
        proven: the class of the object, or its options, are not in sight, or it is loaded on another path. An object is
        one that a method of an async session or of a CRUD class gives, or that the function makes and flushes. Those
        of kwik apply ``select_options``; the methods of the project are read for what they load, with the functions
        that make their statements. To assign a collection reads the old one. The relationships of the models of kwik
        that are ``lazy="raise"`` in 2.0 count; one with ``lazy="write_only"`` never loads on access.

        Not seen: an object that the function is given, gets from a function that is no method of a CRUD class, or keeps
        in an attribute or dictionary, but for its expiration; one that is expired under another name, or is in a
        collection when it is flushed or expired by name; one from ``session.merge``, or that ``get`` finds in the
        session, where its options do nothing. Deferred columns and ``load_only``. Association proxies, and any other
        property or method that reads an attribute, which ``prepare lazy-loads`` lists; ``getattr`` and a collection
        that ``setattr`` assigns. What an insert leaves out where the mapper has ``eager_defaults: False``. A model
        outside the project or inside a function, and a relationship made by ``backref`` or ``declared_attr``. A flush
        by a query, a commit or a method of kwik, and the expiration by ``rollback()``. What ``first, *rest = ...``
        binds, what ``map``, ``filter`` and ``zip`` give, and the defaults, decorators and base classes of functions
        and classes inside the function, or what these read. What ``.query(...)`` gives has a code of its own. Code
        whose session stays sync, where a relationship of kwik raises as well.
        """
        reader = ObjectReader(self._sessions)
        for info in self._symbols.function_of.values():
            if info.name not in self._analysis.in_event_loop or is_inside(info.name, self._analysis.excluded):
                continue
            for read in reader.read(info):
                yield (self._lazy_entry if isinstance(read, LazyRead) else self._stale_entry)(info.module, read)

    def _stale_entry(self, module: str, read: StaleRead) -> Entry:
        effect, fix = (FLUSHED, LOAD_FLUSHED) if read.cause.is_flush else (EXPIRED, LOAD_AGAIN)
        message = STALE.format(self._shown(module, read.node), read.cause.code, read.cause.line, effect)
        line = self._line(module, read.node.attr)
        return self._entry("CV037", module, line, message, fix.format(self._refresh(module, read.node)))

    def _refresh(self, module: str, node: libcst.Attribute) -> str:
        """Return the call that loads an attribute, without the object where that has no name."""
        holder = self._shown(module, node.value) if isinstance(node.value, libcst.Name) else "..."
        return REFRESH.format(holder, node.attr.value)

    def _lazy_entry(self, module: str, read: LazyRead) -> Entry:
        text, attribute = self._shown(module, read.node), read.node.attr.value
        lines = " or ".join(map(str, sorted({one.at[0] for one in read.missing})))
        if read.doubt == "class":
            message, fix = CLASS_UNKNOWN.format(text, lines), CHECK_LOADED.format(attribute)
        else:
            template = WITHOUT if read.doubt is None else UNCERTAIN
            message = template.format(READS.format(text, read.relationship), HOW_LOADED.get(read.lazy, LAZY), lines)
            fix = QUERY_APART if read.lazy == DYNAMIC else self._load(module, read)
        code = "CV045" if read.doubt is None else "CV038"
        return self._entry(code, module, self._line(module, read.node.attr), message, fix)

    def _load(self, module: str, read: LazyRead) -> str:
        """Return what loads a relationship: the options of each object that has some, or else a refresh by name."""
        places = {one.place for one in read.missing}
        if DELETED in places:
            return LOAD_BEFORE_DELETED.format(REFRESH.format("...", read.node.attr.value))
        if None in places:
            return LOAD_BEFORE.format(self._refresh(module, read.node))
        # Of the statements of one line, that with the most options says after which one the others go.
        objects = {one.at: one for one in sorted(read.missing, key=lambda one: one.under)}
        return LOAD_WITH.format(" and ".join(dict.fromkeys(map(_options_of, (objects[at] for at in sorted(objects))))))

    # -- legacy queries ----------------------------------------------------------------------------------------

    def queries(self) -> Iterator[Entry]:
        """
        Yield ``CV039`` for each call of ``query`` on a session of code that runs in the event loop.

        It is reported whether or not the function is converted: a function, or the factory of its session, may stay
        sync only because the query is all that it does. Code of the sync side is not reported, where ``query`` still
        works. Not seen: ``session.query`` that is passed on, and a session that nothing in the function shows to be
        one, as a parameter without annotation or the variable of a comprehension.
        """
        for call in self._calls:
            if call.method == QUERY and self._becomes_async(call):
                func = libcst.ensure_type(call.site.node.func, libcst.Attribute)
                message = LEFT_QUERY.format(self._shown(call.site.module, func), call.site.caller)
                yield self._entry(
                    "CV039", call.site.module, self._line(call.site.module, func.attr), message, TRANSLATE
                )

    def _becomes_async(self, call: SessionCall) -> bool:
        holder, facts = call.site.caller, self._facts
        if holder in facts.pinned or holder in facts.in_task or is_inside(holder, self._analysis.excluded):
            return False
        if call.state != "unchanged":
            return call.state == "async"
        if call.needs and self._sessions.is_rewritten(call.needs):
            return True
        return holder in self._analysis.in_event_loop and call.needs.isdisjoint(facts.failing)

    # -- functions that stay sync ------------------------------------------------------------------------------

    def kept_functions(self) -> Iterator[Entry]:
        """
        Yield ``CV021`` for each function that stays sync and uses a session, unless it has a finding already.

        To use a session is to enter it, or to call a method that ``AsyncSession`` lacks or makes a coroutine: with
        ``add`` and the like, the function works with either session. A function that SQLAlchemy gives the sync session
        inside an async one is as it has to be, and so is one of the tests that has a sync session. The tasks of Celery
        have rules of their own.

        Not seen: a function that only makes a session, or passes one on, to code that is reported itself or that is
        not in the project; code of a module or class; engines and connections; and a session that nothing in the
        function shows to be one. A function that is ``async def`` already is not one that stays sync.
        """
        covered = {item.holder for item in self._analysis.blocked if item.code in OWN_FINDINGS}
        covered |= {call.site.caller for call in self._calls if call.method == QUERY and self._becomes_async(call)}
        found: dict[FunctionInfo, list[tuple[str, bool]]] = {}
        for site, what, is_own in self._session_uses():
            info = site.owner
            if not isinstance(info, FunctionInfo) or info.name in covered or not self._stays_sync(info):
                continue
            if not self._is_right(info.name, is_own=is_own):
                found.setdefault(info, []).append((what, is_own))
        for info, uses in found.items():
            reason, fix = self._why_sync(info.name, has_own=all(is_own for _, is_own in uses))
            message = f"`{info.name}` stays sync and uses a session, as in `{uses[0][0]}`: {reason}"
            yield self._entry("CV021", info.module, info.span.line, message, fix)

    def _session_uses(self) -> list[tuple[Site[libcst.BaseExpression], str, bool]]:
        """Return where a session is used, with the code that does and whether it is certainly a sync one of its own."""
        found: list[tuple[Site[libcst.BaseExpression], str, bool]] = []
        for call in self._calls:
            method = self._symbols.manifest.session_methods.get((ASYNC_SESSION, call.method))
            if method is None or method.awaitable or method.context_manager:
                is_own = call.state == "sync" or (call.state == "unchanged" and bool(call.needs))
                found.append((call.site, self._shown(call.site.module, call.site.node.func), is_own))
        for site in self._code.entered:
            if self._enters_session(site):
                value = self._symbols.origins.entered(site.node, site.scope)
                is_own = value.is_sync or bool(self._facts.uses.sites_of(value))
                found.append((site, f"with {self._shown(site.module, site.node)}", is_own))
        return sorted(found, key=lambda use: (use[0].module, self._line(use[0].module, use[0].node), use[1]))

    def _enters_session(self, site: Site[libcst.BaseExpression]) -> bool:
        if self._code.is_bound(site.node):
            return False
        node, symbols = site.node, self._symbols
        if isinstance(node, libcst.Call) and symbols.resolve(node.func, site.scope) in names.SESSION_CONTEXTS:
            return True
        type_ = symbols.type_of(node, site.scope)
        return type_ is not None and any(
            symbols.is_subclass(type_, cls) for cls in (names.SESSION, names.ASYNC_SESSION)
        )

    def _stays_sync(self, info: FunctionInfo) -> bool:
        analysis = self._analysis
        is_plain = not info.is_async and info.name not in analysis.to_async
        return is_plain and not is_inside(info.name, analysis.tasks.keys() | analysis.excluded)

    def _is_right(self, function: str, *, is_own: bool) -> bool:
        """Tell whether a function that stays sync has the sync session that a test, or SQLAlchemy, has to give it."""
        if self._facts.is_test_code(function):
            return is_own or function in self._facts.pinned
        return not is_own and function in self._lent

    def _reached_from(self, starts: Iterable[str]) -> frozenset[str]:
        return frozenset(nearest({name: name for name in starts}, self._facts.called))

    @cached_property
    def _lent(self) -> frozenset[str]:
        """The functions of the application that only SQLAlchemy gives a session: the sync one inside an async one."""
        facts, functions = self._facts, self._symbols.functions
        starts = {name for name, reason in self._analysis.sync_only.items() if reason in WITH_SYNC_SESSION}
        others = {name for name in facts.sync_roots if name not in functions or not facts.is_test_code(name)}
        for edge in facts.graph.edges:
            if edge.node in facts.uses.in_run_sync:
                starts.add(edge.callee)
            elif edge.node in facts.uses.sync_calls and not facts.is_for_tests(edge.module, edge.callee):
                others.add(edge.callee)
        return self._reached_from(starts) - self._reached_from(others)

    @cached_property
    def _from_tasks(self) -> frozenset[str]:
        """The functions that tasks of Celery lead to."""
        return self._reached_from(self._facts.tasks)

    def _why_sync(self, function: str, *, has_own: bool) -> tuple[str, str]:  # noqa: PLR0911
        """Return why a function stays sync, and what to do: nothing when its sessions are sync ones of its own."""
        facts, fix = self._facts, NOTHING_TO_DO if has_own else OWN_SESSION
        if self._config.matches_keep_sync(function):
            return "the `keep_sync` setting keeps it sync", fix
        if facts.kept.get(function) == EXTERNAL_OVERRIDE:
            return "a library calls it without awaiting it", fix
        if function in facts.sync_only:
            return f"it cannot await ({facts.sync_only[function]})", fix
        if (label := facts.pinned.get(function)) is not None:
            if label in facts.sync_roots:
                return f"it is reached from `{label}`, which stays sync", fix
            return f"`{label}` gives it, or what calls it, a sync session", NOTHING_TO_DO
        if function in self._analysis.in_event_loop:
            return "its session is a sync one", fix
        if function in self._from_tasks:
            return "only tasks of Celery that stay sync lead to it", fix
        root = f"{ADD_ROOT}: {NOTHING_TO_DO}" if has_own else f"{ADD_ROOT}, or {OWN_SESSION.partition(':')[0]}"
        return "nothing in sight runs it in the event loop", root


def _options_of(missing: Entity) -> str:
    """Return the loader options that load an object that is missing, and where they go."""
    text = ".".join(f"selectinload({step})" for step in missing.via[missing.under :])
    text = UNDER.format(text, missing.via[missing.under - 1]) if missing.under else f"`{text}`"
    if missing.is_alias:
        text = OF_ALIAS.format(text)
    elif missing.under:
        text = f"{text},"
    return f"{text} in {missing.place or IN_OPTIONS}"


def _at[Node: libcst.CSTNode](site: Site[libcst.Call], node: Node) -> Site[Node]:
    """Return the place of a part of a call."""
    return replace(site, node=node, anchor=node)  # type: ignore[return-value]


class _Imports(libcst.CSTVisitor):
    """Collects the imports of removed names in a module."""

    def __init__(self, package: str, removed: Mapping[str, Symbol]) -> None:
        super().__init__()
        self.found: list[tuple[libcst.CSTNode, str]] = []
        self._package = package
        self._removed = removed

    def _module(self, path: str) -> str | None:
        """Return the removed module that ``path`` is, or is in."""
        parts = path.split(".")
        prefixes = (".".join(parts[:count]) for count in range(len(parts), 0, -1))
        return next((name for name in prefixes if name in self._removed), None)

    def visit_Import(self, node: libcst.Import) -> bool:
        for alias in node.names:
            if (name := self._module(get_full_name_for_node(alias.name) or "")) is not None:
                self.found.append((alias, name))
        return False

    def visit_ImportFrom(self, node: libcst.ImportFrom) -> bool:
        path = get_absolute_module_from_package_for_import(self._package, node) or ""
        if (module := self._module(path)) is not None:
            self.found.append((node, module))
        elif not isinstance(node.names, libcst.ImportStar):
            for alias in node.names:
                name = f"{path}.{get_full_name_for_node(alias.name)}"
                if name in self._removed:
                    self.found.append((alias, name))
        return False
