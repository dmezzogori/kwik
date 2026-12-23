"""
Whether a call of a decorated function still gives a coroutine, once the function is one, and what is around it.

A decorator puts something else in the place of the function: the function itself, a wrapper that calls it, or, for a
coroutine function, a wrapper that awaits it. That is read from the source, from the decorator nearest to the function
to the outermost, because each one gets what the one below it gives: a plain wrapper that returns a coroutine is no
coroutine function, so what is on top of it takes it for a sync one. For libraries, ``names`` has a list.

A generator becomes an async one, which is no coroutine function either. A call of it runs nothing yet, so only what
reads the generator in a wrapper has to change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.resolve import is_transparent
from kwik_migrate.convert.scopes import Assigned, Defined
from kwik_migrate.convert.wrappers import (
    IN_A_THREAD,
    NOT_AWAITED,
    calls_of,
    doings,
    gives_to_thread,
    in_threads,
    without_await,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex

    Calls = tuple[libcst.Call, ...]


STARS = {"var_positional": "*", "var_keyword": "**"}
"""How a call passes on what each kind of parameter has got."""


@dataclass(frozen=True, eq=False)
class Given:
    """
    What a decorator gives for a function: the function itself, without a ``wrapper``, or a wrapper around it.

    ``decorator`` defines the wrapper, or gives the function back, and has the function as its parameter ``name``.
    """

    decorator: RawFunction
    name: str
    wrapper: RawFunction | None = None


@dataclass(frozen=True, eq=False)
class Around:
    """
    What does not await the coroutine of a function and does more than giving it back.

    That is a ``wrapper`` of the project, with the ``calls`` of the function in it, or the ``decorator`` of a library.
    ``doings`` are ends of a sentence. ``below`` is the plain wrapper that hides the coroutine function from it, when
    it has another way for coroutine functions.
    """

    wrapper: RawFunction | None
    calls: tuple[libcst.Call, ...] = ()
    decorator: Site[libcst.BaseExpression] | None = None
    doings: tuple[str, ...] = ()
    below: RawFunction | None = None


@dataclass
class Stack:
    """What the decorators of a function do when the function is a coroutine function."""

    gives_coroutine: bool = True
    """Whether a call certainly gives the coroutine, or one that awaits it, once what is ``around`` it is corrected."""
    around: list[Around] = field(default_factory=list)
    """What has to change."""
    wrappers: list[Around] = field(default_factory=list)
    """The wrappers of the project that run, with all calls of the function in them; they may be right as they are."""
    running: set[RawFunction] = field(default_factory=set)
    """The wrappers that run."""
    others: set[RawFunction] = field(default_factory=set)
    """The sync variants that a decorator does not choose; one that is there twice may still choose it once."""
    unknown: list[Site[libcst.BaseExpression]] = field(default_factory=list)
    """The decorators of which it is not known what they give."""
    in_thread_by: RawFunction | None = None
    """The first wrapper that has a thread call the function, which only gives the coroutine back."""
    below_thread: int | None = None
    """How many of the ``wrappers`` are below a plain one that has a thread call the function; None without one."""
    kinds: frozenset[bool] = frozenset({True})
    """Whether what the decorators read so far give is a coroutine function; it may be both."""
    of_generator: bool = False
    """The function gives an async generator: a call of it runs nothing yet, and it is no coroutine function."""
    plain: RawFunction | None = None
    """The plain wrapper that hides the coroutine function from the decorators above it."""
    asks: bool = False
    """One of them asks whether it gets a coroutine function: for a plain one, it may give another wrapper."""

    @property
    def in_thread(self) -> bool:
        """Whether a plain wrapper has a thread call the function, so the coroutine is lost."""
        return self.below_thread is not None

    @property
    def idle(self) -> set[str]:
        """The names of the sync variants that only run around a function that is not a coroutine function."""
        return {raw.name for raw in self.others} - {raw.name for raw in self.running}

    @property
    def left_out(self) -> set[RawFunction]:
        """These variants themselves, also one that has the name of the variant that runs."""
        return self.others - self.running


def inner_functions(expression: libcst.BaseExpression, raw: RawFunction, symbols: SymbolIndex) -> list[RawFunction]:
    """
    Return the functions defined in ``raw`` that ``expression`` gives.

    It is followed through the variables of the function and through ``functools.wraps(f)(wrapper)`` and the like.
    """
    found = _Reader(symbols).given(expression, raw, None, set())
    return [given.wrapper for given in found if given is not None and given.wrapper is not None]


def gives_the_same(decorator: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether a call of a function under a decorator of the project certainly gives what the function gives."""
    reader = _Reader(symbols)
    found: list[Given | None] = []
    for raw in reader.functions(decorator, scope, set()):
        parameter = None if raw is None else function_parameter(raw, decorator)
        if raw is None or parameter is None:
            return False
        found += [one for value in raw.returned for one in reader.given(value, raw, parameter, set())]
    return bool(found) and all(one is not None and _only_calls(one, symbols) for one in found)


def _only_calls(given: Given, symbols: SymbolIndex) -> bool:
    """
    Tell whether a wrapper calls the function with what it gets itself, and gives nothing but the result.

    One that adds something to its ``kwargs`` before does more, and so does one that gives a parameter another name.
    """
    if (raw := given.wrapper) is None:
        return True
    bindings = raw.scope.bindings
    own = [(STARS.get(kind, ""), param.name.value) for kind, param in raw.parameters]
    is_same = all(len(bindings[name]) == 1 and name not in raw.scope.added for _, name in own)
    is_plain = is_same and not raw.is_generator and given.name not in bindings
    if not is_plain or not all(is_transparent(one, symbols) for one in symbols.function_of[raw.scope].decorators):
        return False
    values = []
    for value in raw.returned:
        kept = bindings.get(value.value, ()) if isinstance(value, libcst.Name) else [Assigned(value, raw.scope)]
        values += [one.value if isinstance(one, Assigned) else None for one in kept or [None]]
    calls = [one.expression if isinstance(one, libcst.Await) else one for one in values]
    return bool(calls) and all(
        isinstance(one, libcst.Call)
        and _is_parameter(one.func, given.name)
        and [(arg.star, getattr(arg.value, "value", None)) for arg in one.args] == own
        and all(arg.keyword is None or arg.keyword.value == name for arg, (_, name) in zip(one.args, own, strict=True))
        for one in calls
    )


class _Reader:
    """Finds what expressions stand for among the functions that decorators are made of."""

    def __init__(self, symbols: SymbolIndex) -> None:
        self._symbols = symbols

    def functions(  # noqa: C901
        self, expression: libcst.BaseExpression, scope: Scope, seen: set[object]
    ) -> Iterator[RawFunction | None]:
        """Yield the functions that an expression may be, also the result of a call; None for anything else."""
        symbols, key = self._symbols, (expression, scope)
        if key in seen:
            return  # it is read already, or gives what it is a part of itself
        seen.add(key)
        match expression:
            case libcst.IfExp(body=left, orelse=right):
                yield from self.functions(left, scope, seen)
                yield from self.functions(right, scope, seen)
            case libcst.Call(func=func, args=[libcst.Arg(value=given, keyword=None, star=""), *others]) if (
                symbols.resolve(func, scope) == names.PARTIAL and all(arg.keyword is not None for arg in others)
            ):
                yield from self.functions(given, scope, seen)  # the function is still the first that it gets
            case libcst.Call(func=func):
                for raw in self.functions(func, scope, seen):
                    if raw is None or raw.is_generator or raw.node.asynchronous is not None or not raw.returned:
                        yield None
                        continue
                    for value in raw.returned:
                        yield from self.functions(value, raw.scope, seen)
            case libcst.Name() | libcst.Attribute():
                found = symbols.definitions_behind(expression, scope)
                yield from found
                bindings = symbols.variable_bindings(symbols.resolve(expression, scope))
                if not bindings and isinstance(expression, libcst.Name):
                    _, bindings = symbols.possible_bindings(expression.value, scope)
                assigned = [b for b in bindings if isinstance(b, Assigned) and b.value is not None]
                for binding in assigned:
                    yield from self.functions(binding.value, binding.scope, seen)
                if not found and not assigned:
                    yield None
            case _:
                yield None

    def given(
        self, expression: libcst.BaseExpression, raw: RawFunction, function: str | None, seen: set[object]
    ) -> Iterator[Given | None]:
        """
        Yield what an expression in ``raw`` gives: its parameter ``function``, or functions defined there around it.

        A call that passes the function on gives what the one it calls does. None stands for anything else.
        """
        key = (expression, raw, function)
        if key in seen:
            return
        seen.add(key)
        match expression:
            case libcst.IfExp(body=left, orelse=right):
                yield from self.given(left, raw, function, seen)
                yield from self.given(right, raw, function, seen)
            case libcst.Call(args=args) if args:
                yield from self._given_by_call(expression, raw, function, seen)
            case libcst.Name(value=name) if name == function:
                yield Given(raw, name)
            case libcst.Name(value=name) if name in raw.scope.bindings:
                for binding in raw.scope.bindings[name]:
                    match binding:
                        case Defined(name=defined):
                            found = self._symbols.definitions_of(defined, rebound=True)
                            inner = [one for one in found if one.enclosing is raw.scope]
                            yield from [Given(raw, function or "", one) for one in inner] or [None]
                        case Assigned(value=value) if value is not None:
                            yield from self.given(value, raw, function, seen)
                        case _:
                            yield None
            case _:
                yield None

    def _given_by_call(
        self, call: libcst.Call, raw: RawFunction, function: str | None, seen: set[object]
    ) -> Iterator[Given | None]:
        func, scope = call.func, raw.scope
        is_wraps = isinstance(func, libcst.Call) and self._symbols.resolve(func.func, scope) == "functools.wraps"
        name = self._symbols.resolve(func, scope)
        # A ``partial`` of a coroutine function is one, and a call of it calls the function.
        position = 0 if is_wraps or name == names.PARTIAL else names.WRAPPER_ARGUMENTS.get(name or "")
        if position is not None:
            if len(call.args) > position:
                yield from self.given(call.args[position].value, raw, function, seen)
            else:
                yield None
            return
        places = [place for place, arg in enumerate(call.args) if _is_parameter(arg.value, function)]
        if len(places) != 1 or any(arg.star for arg in call.args[: places[0] + 1]):
            yield None
            return
        arg = call.args[places[0]]
        for callee in self.functions(func, scope, set()):
            place = places[0] if arg.keyword is None else arg.keyword.value
            parameter = None if callee is None else function_parameter(callee, func, place)
            if callee is None or parameter is None:
                yield None
                continue
            for value in callee.returned:
                yield from self.given(value, callee, parameter, seen)


def _is_parameter(node: libcst.BaseExpression, function: str | None) -> bool:
    return function is not None and isinstance(node, libcst.Name) and node.value == function


def function_parameter(decorator: RawFunction, expression: libcst.BaseExpression, place: int | str = 0) -> str | None:
    """
    Return the parameter of a decorator that gets the function: the one at ``place`` in a call, or of that name.

    ``expression`` is what is called: in a class body, the name of a method alone has no object before it. None when
    there is no such parameter, when it is bound again, or when a call gives no function back.
    """
    if not decorator.returned or decorator.is_generator or decorator.node.asynchronous is not None:
        return None
    return given_parameter(decorator, expression, place)


def given_parameter(decorator: RawFunction, expression: libcst.BaseExpression, place: int | str = 0) -> str | None:
    """Return the same for one that may give nothing back."""
    named = [param.name.value for kind, param in decorator.parameters if not kind.startswith("var_")]
    if isinstance(place, int):
        positional = [param.name.value for kind, param in decorator.parameters if kind.startswith("positional")]
        is_method = decorator.scope.owner is not None and not isinstance(expression, libcst.Name)
        named = positional[place + is_method :][:1]
        place = named[0] if named else ""
    return place if place in named and len(decorator.scope.bindings[place]) == 1 else None


class Decorators:
    """Reads the decorators of the functions of a project."""

    def __init__(self, symbols: SymbolIndex, code: Code) -> None:
        """Read the decorators in ``code``."""
        self._symbols = symbols
        self._reader = _Reader(symbols)
        self._of: dict[Scope, list[Site[libcst.BaseExpression]]] = {}
        for site, info in code.decorators:
            self._of.setdefault(info.scope, []).append(site)
        self._known: dict[Scope, Stack] = {}

    def of(self, info: FunctionInfo) -> Stack:
        """Return what the decorators of a function do when it is a coroutine function."""
        if info.scope not in self._known:
            kinds = frozenset({not info.is_generator})
            stack = self._known[info.scope] = Stack(kinds=kinds, of_generator=info.is_generator)
            for site in reversed(self._of.get(info.scope, ())):
                if not self._add(site, stack):
                    # Each call is reported then, so nothing more is said of the decorators above it.
                    stack.gives_coroutine, stack.kinds = False, kinds
                    stack.unknown.append(site)
        return self._known[info.scope]

    def applied(self, info: FunctionInfo) -> Iterator[tuple[RawFunction, str]]:
        """Yield the functions of the project that get a function as its decorators, each with its parameter."""
        for site in self._of.get(info.scope, ()):
            for raw in self._reader.functions(site.node, site.scope, set()):
                parameter = None if raw is None else given_parameter(raw, site.node)
                if raw is not None and parameter is not None:
                    yield raw, parameter

    def is_outside(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether a decorator is no function of the project, as far as it is followed."""
        return all(raw is None for raw in self._reader.functions(site.node, site.scope, set()))

    def give_coroutine(self, info: FunctionInfo) -> bool:
        """Tell whether a call of a function gives its coroutine through all its decorators."""
        return self.of(info).gives_coroutine

    def _add(self, site: Site[libcst.BaseExpression], stack: Stack) -> bool:
        """Add one more decorator to a stack, and tell whether it is known what it gives."""
        symbols, node = self._symbols, site.node
        name = symbols.resolve(node.func if isinstance(node, libcst.Call) else node, site.scope) or ""
        if is_transparent(name, symbols):
            return True
        if name in names.COROUTINE_DECORATORS:
            if False in stack.kinds and name not in names.ONLY_WARN and not stack.of_generator:
                stack.around.append(Around(None, decorator=site, doings=(NOT_AWAITED,), below=stack.plain))
            return True
        decorators = list(self._reader.functions(node, site.scope, set()))
        if not decorators:
            return False
        found: list[Given] = []
        for raw in decorators:
            parameter = None if raw is None else function_parameter(raw, node)
            if raw is None or parameter is None:
                return False
            given = [one for value in raw.returned for one in self._reader.given(value, raw, parameter, set())]
            found += [one for one in given if one is not None]
            if not given or None in given:
                return False
        return self._put(found, stack)

    def _put(self, found: list[Given], stack: Stack) -> bool:
        """Put what a decorator gives on top of a stack."""
        wrappers = [one for one in found if one.wrapper is not None]
        if not all(self._is_plain(one) for one in wrappers):
            return False
        is_async = {one: one.wrapper.node.asynchronous is not None for one in wrappers if one.wrapper is not None}
        asks = any(self._asks(one) for one in found)
        stack.asks |= asks
        if len(set(is_async.values())) > 1 and not asks:
            return False
        # One that asks gives a coroutine function its async variant, or gives it back.
        variants = {
            True: [one for one in wrappers if is_async[one]] or [one for one in found if one.wrapper is None],
            False: [one for one in found if not is_async.get(one, False)],
        }
        kinds: set[bool] = set()
        plain = stack.plain
        running: dict[Given, bool] = {}
        for kind in sorted(stack.kinds):
            for one in (variants[kind] if asks else []) or found:
                running[one] = kind
                kinds.add(is_async.get(one, kind))
        for one, kind in running.items():
            if (raw := one.wrapper) is None:
                continue
            every, calls, does = self._calls_in(raw, one.name, stack)
            if not every:
                self._note_thread(raw, one.name, stack)
                return False  # what it gives is not of the function
            stack.wrappers.append(Around(raw, every))
            below = stack.plain if any(is_async.values()) and not kind else None
            in_thread = IN_A_THREAD in does or (does and in_threads(raw, one.name, self._symbols))  # in a ``lambda``
            if in_thread and not asks:  # one that asks may have the thread for sync functions only
                stack.in_thread_by = stack.in_thread_by or raw
            if does:
                stack.around.append(Around(raw, calls, doings=does, below=below))
            # A sync variant that was chosen because of the one below goes when that one does.
            plain = plain if is_async[one] or below is not None else raw
        idle = [one.wrapper for one in wrappers if not is_async[one] and one not in running]
        stack.others |= {raw for raw in idle if raw is not None}
        stack.running |= {one.wrapper for one in running if one.wrapper is not None}
        stack.kinds, stack.plain = frozenset(kinds), plain
        return True

    def _note_thread(self, wrapper: RawFunction, function: str, stack: Stack) -> None:
        """Keep a plain wrapper that has a thread call a function, when it is the first one."""
        is_first = wrapper.node.asynchronous is None and not stack.in_thread
        if is_first and gives_to_thread(wrapper, function, self._symbols):
            stack.below_thread, stack.in_thread_by = len(stack.wrappers), stack.in_thread_by or wrapper

    def _calls_in(self, wrapper: RawFunction, function: str, stack: Stack) -> tuple[Calls, Calls, tuple[str, ...]]:
        """Return the calls of a function in its wrapper, those that have to change, and what is done around them."""
        calls = calls_of(wrapper, function)
        if wrapper.node.asynchronous is None:
            return calls, calls, doings(wrapper, function, of_generator=stack.of_generator)
        if not calls:  # one that awaits it as well has the thread for the functions that stay sync
            threads = in_threads(wrapper, function, self._symbols)
            return tuple(threads.values()), tuple(threads), (IN_A_THREAD,)
        left = without_await(wrapper, function, self._symbols)
        return calls, left, (NOT_AWAITED,) if left else ()

    def _is_plain(self, given: Given) -> bool:
        """Tell whether calling a wrapper runs its body, with the function that the decorator is given."""
        raw = given.wrapper
        if raw is None:
            return True
        decorators = self._symbols.function_of[raw.scope].decorators
        is_known = all(is_transparent(decorator, self._symbols) for decorator in decorators)
        return is_known and not raw.is_generator and given.name not in raw.scope.bindings

    def _asks(self, given: Given) -> bool:
        """Tell whether a decorator asks if the function it gets is a coroutine function."""
        asks = _Asks(given, self._symbols)
        given.decorator.node.body.visit(asks)
        return asks.found


class _Asks(libcst.CSTVisitor):
    def __init__(self, given: Given, symbols: SymbolIndex) -> None:
        super().__init__()
        self.found = False
        self._given = given
        self._symbols = symbols

    def visit_Call(self, node: libcst.Call) -> None:
        if any(_is_parameter(arg.value, self._given.name) for arg in node.args):
            name = self._symbols.resolve(node.func, self._given.decorator.scope)
            self.found = self.found or name in names.ASKS_FOR_COROUTINE
