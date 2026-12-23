"""
The annotations that name a sync session, engine, connection or session factory where the object becomes async.

Each is decided by where its object comes from, also in a function that is not converted: one with two sessions may have
one of either kind. What is sync for certain, or not proven to be async, keeps its annotation. One that names several of
the classes, as ``tuple[Session, Engine]`` does, changes as a whole, so each of its objects has to be async. An
attribute is decided by all objects of the class that are made in sight.

A function that a finding asks to change keeps its annotations: its author has to choose, and a new annotation would
make the next run convert it. A finding about something else, such as a function that is only named there, does not.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import without_subscript
from kwik_migrate.convert.origins import OTHERS
from kwik_migrate.convert.roots import EXTERNAL_OVERRIDE
from kwik_migrate.convert.scopes import Assigned, Received
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.type_names import all_type_names
from kwik_migrate.convert.uses import CallSite, handed_to
from kwik_migrate.convert.values import PLAIN, UNSETTLED, Handed, State, item_of

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.values import Value

RETYPED = frozenset({names.SESSION, names.SESSIONMAKER, names.ENGINE, names.CONNECTION})
"""The classes whose annotations change when the object becomes async."""
RETURN = "return"
"""Stands for the annotation of what a function returns, or of the items it yields."""


@dataclass(frozen=True)
class _Object:
    """An object of ``cls`` that the code of ``holder`` makes, with the attributes that get a sync or async session."""

    site: CallSite
    cls: str
    holder: str
    sync: frozenset[str]
    asynchronous: frozenset[str]
    is_of_test: bool
    """A test makes it of a class of the application."""


class Annotations:
    """Finds the annotations that change, for one conversion."""

    def __init__(  # noqa: PLR0913
        self,
        facts: Facts,
        *,
        running: AbstractSet[str],
        converted: AbstractSet[str],
        rewritten: AbstractSet[CallSite],
        reported: AbstractSet[str],
        always: AbstractSet[tuple[str, str]],
        elsewhere: AbstractSet[str] = frozenset(),
    ) -> None:
        """
        Take what the conversion does.

        ``running`` has the functions that run in the event loop, ``rewritten`` the factories that become async, and
        ``reported`` the functions, classes and modules whose own code a finding asks to change, also one of the run
        that converted the project. ``always`` has the parameters, each with its function, that every call in sight
        gives an async object, although the function does nothing with it that would say so. The functions ``elsewhere``
        get one from a call that finds them in a table or the like.
        """
        self._facts = facts
        self._running = running - (facts.pinned.keys() - self._only_led_to())
        self._shared = running - self._running
        """The functions that both sides lead to."""
        self._rewritten = rewritten
        self._always, self._elsewhere = always, elsewhere
        self._reported = reported - converted - facts.asynchronous - facts.split_tasks
        self._left = self._reported | facts.excluded | facts.in_task.keys() | facts.in_left_test.keys()

    def _only_led_to(self) -> set[str]:
        """
        Return the constructors that a method which a library calls leads to, when no call gives them a sync session.

        They await nothing, and the methods of the same object do, on what they are given.
        """
        facts = self._facts
        given = {edge.callee for edge in facts.edges if edge.node in facts.uses.sync_calls}
        return {
            name
            for name, label in facts.pinned.items()
            if name.endswith(".__init__") and facts.kept.get(label) == EXTERNAL_OVERRIDE and name not in given
        }

    def functions(self) -> dict[str, tuple[str, ...]]:
        """Return, for each function, the parameters whose annotation changes, and ``RETURN`` when that one does."""
        symbols = self._facts.symbols
        found: dict[str, tuple[str, ...]] = {}
        for name in sorted(symbols.functions.keys() - self._left):
            # The same names are in the same place in every definition; what only some of them have changes there.
            definitions = [
                info
                for info in symbols.redefinitions.get(name, (symbols.functions[name],))
                if isinstance(info, FunctionInfo)
            ]
            changed = {one for info in definitions for one in self._of(info)}
            kept = {one for info in definitions for one in self._annotated(info) if one not in self._of(info)}
            if changed - kept:
                found[name] = tuple(sorted(changed - kept))
        return found

    def _annotated(self, info: FunctionInfo) -> dict[str, libcst.BaseExpression]:
        """
        Return the annotations of a function that have one of the classes in them, by parameter or ``RETURN``.

        That of what a generator returns is the one of the items it yields.
        """
        raw = self._facts.symbols.raw_functions[info.scope]
        annotated = [(param.name.value, param.annotation) for _, param in raw.parameters]
        annotated.append((RETURN, raw.node.returns))
        found = {
            name: node.annotation
            for name, node in annotated
            if node is not None and self.retyped_in(node.annotation, raw.outer)
        }
        if RETURN in found and raw.is_generator:
            found[RETURN] = self._facts.symbols.yielded_by(found[RETURN])
        return found

    def retyped_in(self, annotation: libcst.BaseExpression, scope: Scope) -> set[str]:
        """Return which of the classes an annotation names for the value or its items itself, and not by an alias."""
        symbols = self._facts.symbols
        found = all_type_names(annotation, scope, symbols)
        return {name for one in found if (name := symbols.resolve(one, scope)) in RETYPED}

    def _of(self, info: FunctionInfo) -> set[str]:
        raw = self._facts.symbols.raw_functions[info.scope]
        scope = raw.outer
        given_back = [node.value if isinstance(node, libcst.Name) else "" for node in raw.returned]
        always = {name for function, name in self._always if function == info.name}
        if given_back and always.issuperset(given_back):
            always.add(RETURN)
        return {
            name
            for name, annotation in self._annotated(info).items()
            if name in always
            or (
                (value := self._changing(info, name)) is not None
                and self._all_async(value, annotation, scope, info.name)
            )
        }

    def _changing(self, info: FunctionInfo, name: str) -> Value | None:
        """
        Return the value of a parameter of a function, or of what it returns or yields for ``RETURN``.

        None when the conversion leaves it as it is, whatever it may be.
        """
        origins, raw = self._facts.symbols.origins, self._facts.symbols.raw_functions[info.scope]
        value = origins.result(raw) if name == RETURN else origins.value(libcst.Name(name), info.scope)
        # What it makes is async whoever calls it; what it is given, only in the event loop.
        may_change = info.name in self._running or (name == RETURN and bool(self._facts.uses.sites_of(value)))
        return value if may_change and info.name not in self._left else None

    def is_async(self, info: FunctionInfo, name: str) -> bool:
        """Tell whether a parameter of a function, or ``RETURN``, is async, or has only async sessions in it."""
        value = self._changing(info, name)
        return value is not None and self._is_async(value, info.name)

    def holds_async(self, variable: libcst.BaseExpression, scope: Scope, holder: str) -> bool:
        """Tell the same of a variable in the code of ``holder``, a function or module."""
        value = self._variable(variable, scope, holder)
        return value is not None and self._is_async(value, holder)

    def changes(
        self, annotation: libcst.BaseExpression, variable: libcst.BaseExpression, scope: Scope, holder: str
    ) -> bool:
        """Tell whether the annotation of such a variable changes, which names one of the classes."""
        value = self._variable(variable, scope, holder)
        return value is not None and self._all_async(value, annotation, scope, holder)

    def is_of(self, subject: libcst.BaseExpression | None, cls: str, scope: Scope, holder: str) -> bool | None:
        """
        Tell whether an object in the code of ``holder`` is async in the place of one of the sync class ``cls``.

        None when that is not known, in code that runs in the event loop of a project with something async: also when
        sync code calls it too, with an object of its own, or when it has to be written by hand. Nor is it of an object
        of which nothing says what it is, for which None stands.
        """
        if subject is None:
            return None if self._has_something_async else False
        origins, symbols = self._facts.symbols.origins, self._facts.symbols
        is_open = holder in self._shared or holder in self._running & self._reported or holder in self._elsewhere
        is_open = is_open or self._is_given_outside(holder)
        # The type of a dependency says that a parameter is async, and a call may give it a sync one all the same.
        is_run = holder in self._running or holder in self._shared
        is_both = is_run and self._is_given(subject, scope) and self._is_given_sync(holder)
        value = origins.value(subject, scope) if is_open or is_both else self._variable(subject, scope, holder)
        kinds = {None, cls, *UNSETTLED}
        is_other = value is None or value.kind not in kinds or value.state in {State.NONE, State.SYNC}
        if is_other or (value.kind is None and symbols.type_of(subject, scope) not in names.ANY_OBJECT):
            return False
        is_known = value.state == State.ASYNC and value.kind == cls
        if is_known and not is_both and (not is_open or self._facts.uses.sites_of(value)):
            return self._is_async(value, holder)
        return None if self._has_something_async else False

    @staticmethod
    def _is_given(subject: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an object is a parameter of a function, or an attribute of one, as of ``self``."""
        while isinstance(subject, libcst.Attribute):
            subject = subject.value
        bindings = scope.bindings.get(subject.value, ()) if isinstance(subject, libcst.Name) else ()
        return any(isinstance(one, Received) for one in bindings)

    def _is_given_sync(self, function: str) -> bool:
        """Tell whether the sync side leads to a function, or gives the object of a method what it has."""
        info, symbols = self._facts.symbols.functions.get(function), self._facts.symbols
        classes = [] if info is None or info.class_name is None else [info.class_name]
        makers = [symbols.find_method(cls, "__init__") for one in classes for cls in (one, *symbols.subclasses(one))]
        return not (self._shared | self._given_sync).isdisjoint({function, *makers})

    @cached_property
    def _given_sync(self) -> set[str]:
        """The functions that a call gives a sync session, engine or connection, and those that they give it to."""
        facts, symbols = self._facts, self._facts.symbols
        found = {edge.callee for edge in facts.edges if edge.node in facts.uses.sync_calls}
        calls = [edge for edge in facts.edges if isinstance(edge.node, libcst.Call)]
        for edge in calls:
            # What a script makes stays a sync one when nothing rewrites the factory there.
            scope, value = symbols.scope_named(edge.caller, edge.module, edge.span), symbols.origins.value
            made = [facts.uses.sites_of(value(arg.value, scope)) for arg in edge.node.args]
            if edge.caller not in self._running and any(one and one.isdisjoint(self._rewritten) for one in made):
                found.add(edge.callee)
        passing = [
            edge
            for edge in calls
            for scope in (symbols.scope_named(edge.caller, edge.module, edge.span),)
            for arg in edge.node.args
            if self._is_given(arg.value, scope)
            # Without a type, a function that is given one may pass it on as any parameter.
            and (
                symbols.origins.value(arg.value, scope).state == State.ASYNC
                or symbols.type_of(arg.value, scope) is None
            )
        ]
        while more := {edge.callee for edge in passing if edge.caller in found} - found:
            found |= more
        return found

    def _is_given_outside(self, function: str) -> bool:
        """
        Tell whether a call gives a function outside the event loop an object that is async for all code, as an engine.

        What the function around the call is given itself is not known to be one. Code of the sync side that shares an
        engine gets one of its own, as its finding says.
        """
        facts, value = self._facts, self._facts.symbols.origins.value
        if function in self._running:
            return False
        return any(
            facts.uses.sites_of(one) <= self._rewritten and not any(isinstance(c, Handed) for c in one.conditions)
            for edge in facts.edges
            if edge.callee == function and isinstance(edge.node, libcst.Call)
            if edge.caller not in facts.shares and edge.caller not in facts.in_task
            for scope in (facts.symbols.scope_named(edge.caller, edge.module, edge.span),)
            for arg in edge.node.args
            if (one := value(arg.value, scope)).state == State.ASYNC
        )

    @cached_property
    def _has_something_async(self) -> bool:
        """Tell whether the project has an async session or the like: made by this run or an earlier one, or by kwik."""
        symbols, calls = self._facts.symbols, self._facts.graph.code.calls
        return (
            bool(self._rewritten or self.functions())
            or any(symbols.resolve(site.node.func, site.scope) in names.ASYNC_MAKERS for site in calls)
            or any(
                self.holds_async(libcst.Name(name), scope, scope.name)
                for scope in symbols.function_of
                for name in scope.bindings
            )
        )

    def _variable(self, variable: libcst.BaseExpression, scope: Scope, holder: str) -> Value | None:
        value = self._facts.symbols.origins.value(variable, scope)
        may_change = holder in self._running or bool(self._facts.uses.sites_of(value))
        return value if may_change and holder not in self._left else None

    def _all_async(self, value: Value, annotation: libcst.BaseExpression, scope: Scope, holder: str) -> bool:
        """Tell whether each object that an annotation names by one of the classes is async, in the value it is of."""
        items, is_fixed = self._facts.symbols.annotated_items(annotation, scope)
        named = [(place, item, at) for place, (item, at) in enumerate(items) if self.retyped_in(item, at)]
        if not named or value.item is None:  # an annotation may be made of itself, and a value is not
            return self._is_async(value, holder)
        if not is_fixed and len({frozenset(self.retyped_in(item, at)) for _, item, at in named}) > 1:
            return False  # it is not known which of them an item is
        return all(
            self._all_async(item_of(value, place if is_fixed else None), item, at, holder) for place, item, at in named
        )

    def _is_async(self, value: Value, holder: str) -> bool:
        """
        Tell whether a value in the code of ``holder`` is async, or is a container and all sessions in it are.

        What a pinned function around the holder takes is not.
        """
        if value.item is not None:
            return self._is_async(value.item, holder)
        if value.state != State.ASYNC:
            return False
        sites = self._facts.uses.sites_of(value)
        return sites <= self._rewritten and (bool(sites) or handed_to(value, holder).isdisjoint(self._facts.pinned))

    def attributes(self) -> dict[str, tuple[str, ...]]:
        """
        Return, for each class, the attributes in its body whose annotation changes.

        Only the classes that code in the event loop uses count, and no attribute that is a sync session in some object.
        """
        found = {}
        for cls in sorted(self._used):
            changed = tuple(
                name
                for name in sorted(self._facts.symbols.classes[cls].annotations)
                if self._annotations_of(cls, name) and self._is_never_sync(cls, name) and self._changes(cls, name)
            )
            if changed:
                found[cls] = changed
        return found

    def has_async(self, cls: str, attribute: str) -> bool:
        """Tell whether an attribute is async in every object of a class, whatever its annotation is."""
        is_known = cls in self._used and self._is_never_sync(cls, attribute)
        return is_known and self._is_async(self._facts.symbols.origins.attribute(cls, attribute), cls)

    @cached_property
    def _used(self) -> set[str]:
        """The classes of the project that code in the event loop uses."""
        symbols = self._facts.symbols
        in_loop = [symbols.functions[name] for name in self._running]
        used = {cls for info in in_loop for cls in (info.class_name, *info.local_types.values()) if cls}
        used |= {one.cls for one in self._objects if one.holder in self._running and self._counts(one)}
        used |= {base for cls in used if cls in symbols.classes for base in symbols.order_behind(cls)}
        return used & symbols.classes.keys()

    def _is_never_sync(self, cls: str, attribute: str) -> bool:
        return self._sync.isdisjoint({(cls, attribute), (cls, OTHERS)})

    @cached_property
    def _sync(self) -> set[tuple[str, str]]:
        """The attributes that are a sync session in some object, each with the class of the object and its bases."""
        return {
            (cls, name)
            for one in self._objects
            if self._counts(one)
            for name in one.sync
            for cls in self._facts.symbols.order_behind(one.cls)
        }

    def _changes(self, cls: str, attribute: str) -> bool:
        """Tell whether an attribute is async as each of its annotations says it."""
        symbols = self._facts.symbols
        value, scope = symbols.origins.attribute(cls, attribute), symbols.classes[cls].scope
        return all(self._all_async(value, one, scope, cls) for one in self._annotations_of(cls, attribute))

    def refused(self) -> list[tuple[CallSite, str, str]]:
        """
        Return where tests make an object of a model of the application with a sync session, which it checks.

        Each comes with the class and the test: the annotation of the attribute names the async class by then. Where the
        application does so, the attribute keeps its annotation.
        """
        symbols, changed = self._facts.symbols, self.attributes()
        return [
            (one.site, one.cls, one.holder)
            for one in self._objects
            if any(symbols.is_subclass(one.cls, model) for model in names.MODELS)
            and any(
                name in changed.get(cls, ()) or (one.is_of_test and symbols.origins.is_async_attribute(cls, name))
                for cls in symbols.order_behind(one.cls)
                for name in one.sync
            )
        ]

    def divided(self) -> list[tuple[str, str, str, str]]:
        """
        Return the models of which one object gets a sync session and another one an async one, in the same attribute.

        Each comes with the attribute and the code that makes such an object, first the one with the async session. An
        attribute that is annotated as either takes both.
        """
        symbols, found = self._facts.symbols, []
        in_loop = [one for one in self._objects if one.holder in self._running and self._counts(one)]
        for cls in sorted({one.cls for one in in_loop}):
            if not any(symbols.is_subclass(cls, model) for model in names.MODELS):
                continue
            own = [one for one in self._objects if one.cls == cls and self._counts(one)]
            for name in sorted(frozenset().union(*(one.asynchronous for one in in_loop if one.cls == cls))):
                sync = [one for one in own if name in one.sync]
                if sync and any(self._takes_one_kind(base, name) for base in symbols.order_behind(cls)):
                    first = next(one for one in in_loop if one.cls == cls and name in one.asynchronous)
                    found.append((cls, name, first.holder, sync[0].holder))
        return found

    def _takes_one_kind(self, cls: str, attribute: str) -> bool:
        """Tell whether a class annotates an attribute as a session or the like, and not as an async one too."""
        info = self._facts.symbols.classes.get(cls)
        if info is None or attribute not in info.annotations:
            return False
        named = [self._facts.symbols.classes_in(one, info.scope) for one in self._annotations_of(cls, attribute)]
        return any(found.isdisjoint(names.ASYNC_CLASSES.values()) for found in named)

    def _counts(self, one: _Object) -> bool:
        """Tell whether an object says something of its class: that of a test does not when the application has some."""
        return not one.is_of_test or one.cls not in self._made_by_application

    @cached_property
    def _made_by_application(self) -> set[str]:
        classes = {one.cls for one in self._objects if not one.is_of_test}
        return {base for cls in classes for base in self._facts.symbols.order_behind(cls)}

    @cached_property
    def _objects(self) -> list[_Object]:
        """
        The objects of classes of the project that are made in sight.

        One that a function on the sync side makes has a sync session too, unless a factory is known to make it.
        """
        facts, symbols = self._facts, self._facts.symbols
        found = []
        for site in facts.graph.code.calls:
            if site.is_quoted or not self._may_make(site.node, site.scope):
                continue
            value = symbols.origins.value(site.node, site.scope)
            if value.cls not in symbols.classes or value.given is None:
                continue
            is_pinned = site.caller in facts.pinned
            parts = [(path[0], part) for path, part in symbols.origins.sessions_in(value)]
            sync = frozenset(
                name
                for name, part in parts
                if part.state != State.ASYNC or (is_pinned and not facts.uses.sites_of(part))
            )
            others = frozenset(name for name, part in parts if self._is_async(part, site.caller)) - sync
            if dict(value.given).get(OTHERS, PLAIN).state == State.DOUBT:
                sync |= {OTHERS}  # it is not known which attribute gets the sync session
            is_of_test = (
                site.module in facts.test_modules and symbols.classes[value.cls].module not in facts.test_modules
            )
            place = CallSite(site.module, *astuple(symbols.span_of(site.module, site.node)))
            found.append(_Object(place, value.cls, site.caller, sync, others, is_of_test=is_of_test))
        return found

    def _may_make(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call is one of a class of the project, or of a function that gives an object of one."""
        symbols = self._facts.symbols
        if symbols.classes_named(without_subscript(call.func), scope):
            return True
        found = symbols.definitions_behind(call.func, scope)
        return any(symbols.origins.result(raw).cls in symbols.classes for raw in found)

    def _annotations_of(self, cls: str, attribute: str) -> list[libcst.BaseExpression]:
        """Return the annotations of an attribute that have the name of one of the classes, and not of an alias."""
        scope = self._facts.symbols.classes[cls].scope
        return [
            binding.annotation
            for binding in scope.bindings[attribute]
            if isinstance(binding, Assigned) and binding.annotation is not None
            if self.retyped_in(binding.annotation, scope)
        ]
