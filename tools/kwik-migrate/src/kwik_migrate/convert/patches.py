"""
What tests put in the place of something else, and whether that still works once the something is a coroutine.

``patch`` of ``unittest.mock`` makes an ``AsyncMock`` by itself when it replaces a coroutine function, also a bound
method, and whatever ``return_value``, ``side_effect``, ``wraps``, ``autospec`` or ``spec=True`` it is given. So does
``mocker.patch``. Nothing is left to do there. It fails, or gives something that cannot be awaited, when:

- a test brings the replacement itself: a ``Mock`` or ``MagicMock`` that is made there becomes an ``AsyncMock``, and
  anything else that gives no coroutine is reported, also a mock in a variable or one that a function makes. A lambda
  that uses a coroutine in another way than to give it has an entry for that (``report_calls``), which comes first;
- the coroutine function is under a decorator of the project whose wrapper is a plain function: ``patch`` sees only that
  and is told to make an ``AsyncMock``;
- an object, class or module is replaced that has coroutines in it: a mock without a ``spec`` has none. ``doubles``
  looks at what a test brings for it, and at what a test does with the result of an ``AsyncMock``;
- what is patched is not there any more, or cannot be found.

A variable that is a ``partial`` of a coroutine function is one as well.

What replaces a function that stays sync, or something of another library, needs nothing.
"""

from __future__ import annotations

import builtins
from dataclasses import dataclass, replace
from enum import Enum
from functools import cached_property
from keyword import iskeyword
from typing import TYPE_CHECKING, Literal, NamedTuple, cast

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import Thing
from kwik_migrate.convert.celery import bodies_of_tasks
from kwik_migrate.convert.clients import Finding
from kwik_migrate.convert.findings import AT_THE_SOURCE
from kwik_migrate.convert.inference import argument, is_none
from kwik_migrate.convert.resolve import Resolved, resolve_call
from kwik_migrate.convert.scopes import Assigned, Imported, Received, parameters_of
from kwik_migrate.convert.sites import Code
from kwik_migrate.convert.sync_objects import value_behind
from kwik_migrate.convert.task_shapes import names_in, site_of
from kwik_migrate.convert.tests_graph import graph_of
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.manifest import Symbol
    from kwik_migrate.convert.roots import Unfollowed
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.task_shapes import Plain
    from kwik_migrate.convert.uses import CallSite

Form = Literal["path", "object", "multiple", "setattr"]
FORMS: dict[str, Form] = {"patch": "path", "patch.object": "object", "patch.multiple": "multiple"}
"""The functions of ``unittest.mock`` and the methods of ``mocker`` that patch; ``patch.dict`` replaces no function."""
FUNCTIONS = {f"{module}.{name}": form for module in names.MOCK_MODULES for name, form in FORMS.items()}
SETATTR = "setattr"
"""The method of ``monkeypatch``, and of what its ``context()`` gives: no other object has one of that name."""
MOCKERS = frozenset({"mocker", "class_mocker", "module_mocker", "package_mocker", "session_mocker"})
"""The fixtures of pytest-mock."""
MOCKER_TYPES = frozenset({"pytest_mock.MockerFixture", "pytest_mock.plugin.MockerFixture", "pytest_mock.MockFixture"})
PLAIN_MOCKS = frozenset(
    f"{module}.{name}"
    for module in names.MOCK_MODULES
    for name in ("Mock", "MagicMock", "NonCallableMock", "NonCallableMagicMock")
)
AUTOSPECS = frozenset(f"{module}.create_autospec" for module in names.MOCK_MODULES)
ASYNC_MOCKS = AUTOSPECS | {f"{module}.AsyncMock" for module in names.MOCK_MODULES}
"""What makes a mock that is right in the place of a coroutine function."""
MOCKS = PLAIN_MOCKS | ASYNC_MOCKS
LITERALS = (libcst.BaseString, libcst.BaseNumber, libcst.BaseDict, libcst.BaseList, libcst.BaseSet, libcst.Tuple)
DEFAULTS = frozenset(f"{module}.DEFAULT" for module in names.MOCK_MODULES)
"""What stands for the mock that ``patch`` makes itself."""
ASYNC_MOCK = "unittest.mock.AsyncMock"
SPECS = ("autospec", "spec", "spec_set")
CALLED_ON_CLASS = frozenset({"builtins.classmethod", "builtins.staticmethod"})
OVERRIDES = "dependency_overrides"
SETTERS = frozenset({"setitem", "setdefault"})
"""The methods that put one item in a dictionary: of ``monkeypatch``, and of the dictionary."""
UPDATERS = frozenset({"update", "dict"})
"""Those that put in the items of another one: ``patch.dict`` is one."""
KWIK = "kwik"
SQLALCHEMY = "sqlalchemy"
LOGGER = "logger"
"""What the modules of kwik call its logger, which is the same in 2.0."""
DEFINED = frozenset({"function", "class", "instance", "attribute"})
"""The kinds of names that a module defines, and that another one may import."""
NOTHING = libcst.Name("None")
MANY = 3
"""How many names a message has, and how many variables are followed to their value."""

NO_COROUTINE = "`{}` is a coroutine function in 2.0, and {} takes its place, which is none"
NOT_SHOWN = "`{}` is a coroutine function in 2.0, and nothing shows whether what takes its place gives a coroutine"
WITHOUT_SPEC = "`{}` has coroutines in 2.0 ({}), and the mock in its place has none"
NOT_FOUND = "nothing shows what `{}` is: in 2.0 it may be a coroutine, have another name, or be gone"
NOT_IN_TABLE = "`{}` is not in the API table of kwik: 2.0 may have moved it, made it a coroutine or dropped it"
IS_IMPORT = "`{}` is an import of `{}`, and the API table does not say whether that module still has it in 2.0"
USED_INSTEAD = "`{}`: in 2.0 the async code of kwik uses `{}` in its place, so that module may not have it any more"
IS_GONE = "`{}` {} in 2.0"
GENERATOR = "`{}` is an async generator in 2.0, which a mock or a plain function cannot take the place of"
NO_GENERATOR = "`{}` is an async generator in 2.0, and `{}` takes its place, a plain one"
SEVERAL = "members of `{}` are replaced at once here, which is not read: some may be coroutines in 2.0, or be gone"

RENAMED = "`{}` is not what the code calls in 2.0: that is `{}`"
PATCH_NEW = "patch `{}`, and give an async object from it"
OF_TASK = "`{}` patches {}, and the tasks of that module get their session from `runner.transaction()` in 2.0"
TAKE_RUNNER = (
    "leave these patches out, and request the fixture `task_runner`: it puts the transactions of the tasks on the "
    "connection of the test; and `await session.refresh(x)` for each object `x` that the test holds, before it reads "
    "what a task changed in it, since a task has a session of its own"
)

GIVE_ASYNC = "give it `AsyncMock(side_effect=...)` with that function, or make the function an `async def`"
GIVE_LAMBDA = (
    "give it an `AsyncMock(return_value=...)`, or `AsyncMock(side_effect=...)` with the lambda; one that gives a "
    "coroutine itself is right as it is"
)
GIVE_METHOD = "put an `async def` in its place, which gets the object like a method: a mock on a class does not"
GIVE_MOCK = (
    "make the mock an `AsyncMock`, with `return_value=MagicMock()` when the test sets methods of what it returns; use "
    "another one where a plain function is replaced or called"
)
CHECK_VALUE = "make sure that a call of it gives a coroutine, as one of an `AsyncMock` or an `async def` does"
CHECK_PATH = "check that the path is right in 2.0, and that a coroutine gets an `AsyncMock` in its place"
LOOK_UP = "look up in kwik 2.0 what does this now, and patch that, with an `AsyncMock` where it is a coroutine"
CHECK_THERE = (
    "check in kwik 2.0 that the module still has it, and uses it for this: then the patch is right as it is, but for a "
    "coroutine, which needs an `AsyncMock`; or else patch what does this now"
)
CHECK_IMPORT = "check that it does: then {}; or else look up what does this now, and patch that"
STILL_RIGHT = "the patch is right as it is"
GIVE_ITS_SPEC = "give it its class as `spec`, for the methods that are coroutines"
NEEDS_ASYNC = "give it an `AsyncMock`, since it is a coroutine function"
PATCH_INSTEAD = "patch `{}` when it is there, with something async in its place"
CHAINED = (
    ". What these return is one too: where the test sets a method of what `shelf.first()` returns, set "
    "`shelf.first.return_value = MagicMock()` first"
)
WITH_SPEC = (
    f"pass `spec=True`: the methods that are coroutines are an `AsyncMock` then{CHAINED}. What the test gives a class "
    "as its `return_value` needs them itself: a mock its own `spec=...`, a fake `async def` methods"
)
MAKE_GENERATOR = "put an `async def` with a `yield` in its place"
MAKE_IT_GENERATOR = "make it an `async def` with the same `yield`"
GIVEN_TO_SYNC = "`{}` stays sync, and what gets its session has an `AsyncSession` here, which it does not await"
GIVE_SYNC_THERE = (
    "give the fixture `sync_session` in its place, and use that in the test too: it has a connection of its own, which "
    "does not see what `session` does"
)
MAKE_SAME_KIND = f"make the session of `{{}}` an async one, {AT_THE_SOURCE}"
CHECK_EACH = "make sure that each coroutine among them gets an `AsyncMock` or an `async def`"


@dataclass(frozen=True, eq=False)
class _Replaced:
    """One thing that is replaced: ``target``, in ``scope``, or None when it is not known; ``text`` names it."""

    site: Site[libcst.BaseExpression]
    text: str
    target: libcst.Name | libcst.Attribute | None
    scope: Scope
    path: str | None
    """The path in quotes that leads to it."""
    value: libcst.BaseExpression | None
    """What takes its place, None for the mock that ``patch`` makes."""
    call: libcst.Call | None
    """The call of ``patch``, for its options."""


class _Coroutine(NamedTuple):
    """
    A function that is a coroutine function only in 2.0; ``is_hidden`` when it is a plain one that ``patch`` sees.

    One that ``is_new`` becomes so now, and any other one has become so by a conversion before this one.
    """

    name: str
    is_hidden: bool = False
    is_new: bool = True


class _Generator(NamedTuple):
    """An async generator that a conversion before this one, or somebody after it, made of a plain one."""

    name: str


class _Holder(NamedTuple):
    """An object, class or module with functions that are coroutine functions only in 2.0: each by its name in there."""

    coroutines: dict[str, str]
    is_class: bool = False


_Kind = Literal["default", "async", "mock", "function", "lambda", "value", "unknown"]
"""
What takes the place of something: ``default`` is the mock that ``patch`` makes, and ``value`` what nobody calls.

A ``mock`` is a plain one, and a ``function`` or ``lambda`` gives no coroutine; what does is ``async``.
"""


_Override = tuple["Site[libcst.CSTNode]", libcst.BaseExpression, libcst.BaseExpression]


class _Unfit(NamedTuple):
    """Something that is reported whatever takes its place: it is not found, not there any more, or cannot be read."""

    message: str
    fix: str


class _Other(Enum):
    SETTLED = "settled"
    """Something that the conversion does not change, or that is not of the project."""
    ALREADY = "already"
    """A coroutine function of the project, which was one before any conversion."""
    OF_TASK = "of a task"
    """A name that only the engines and sessions of the tasks in its module needed, which the runner makes in 2.0."""


_What = _Coroutine | _Generator | _Holder | _Unfit | _Other
SETTLED = _Other.SETTLED


class Patches:
    """Reads the patches in the tests of a converted project."""

    def __init__(self, analysis: Analysis) -> None:
        """Read all modules of the tests of ``analysis``."""
        self._analysis, self._graph = analysis, graph_of(analysis)
        self._symbols, self._manifest = analysis.facts.symbols, analysis.facts.symbols.manifest
        self._packages = {name.partition(".")[0] for name in self._symbols.module_scopes}
        self.findings: dict[str, list[Finding]] = {}
        """What is reported here, by the module that it is in."""
        self.plain_mocks: dict[libcst.CSTNode, Scope] = {}
        """The names ``Mock`` and ``MagicMock`` that become ``AsyncMock``, each with its scope."""
        self.without_callable: set[libcst.CSTNode] = set()
        """The calls of ``patch`` that get ``new_callable=AsyncMock``."""
        self.async_mocks: dict[libcst.CSTNode, tuple[Site[libcst.BaseExpression], str]] = {}
        """What makes the ``AsyncMock`` in the place of a coroutine in 2.0, with the patch and what that replaces."""
        self.given: dict[libcst.CSTNode, tuple[libcst.BaseExpression, Scope]] = {}
        """What a test brings itself, by the call of ``patch`` that gives it back."""
        self.objects: list[tuple[Site[libcst.BaseExpression], str, list[str], libcst.BaseExpression, bool]] = []
        """
        What a test puts in the place of an object, class or module: where, of what, with which coroutines.

        The last one tells whether these are of the objects of a class: then what a call of a mock in its place gives
        needs them, and not the mock.
        """
        self.outside: list[tuple[libcst.Call, Scope]] = []
        """The calls that put something in the place of what neither the project has, nor kwik or SQLAlchemy."""
        self.followed = {one.call for one in self._graph.passed_on if self.is_coroutine(one.function)}
        """What gets a function of a fixture that gives a coroutine: the analysis finds its calls, or reports it."""
        self._partials: dict[Binding, _Coroutine | None] = {}
        """What the variables call that are read already, with ``partial``."""
        self._patched: dict[str, dict[str, libcst.CSTNode]] = {}
        """The coroutines that something takes the place of, by the function, class or module that says so."""
        self._patched_in: dict[str, dict[str, libcst.CSTNode]] = {}
        self.settled: set[libcst.CSTNode] = {*self._graph.clients.for_client}
        """
        The calls and functions of which there is nothing more to say, in what takes the place of something.

        What calls a coroutine function awaits what the one in its place gives. Otherwise the patch has an entry, and so
        has a client for what its portal gets, or for a hook that it cannot await.
        """
        self.in_loop: set[libcst.CSTNode] = set()
        """The calls of tasks in a lambda that takes the place of a coroutine function."""
        self._in_lambdas = {item.site for item in analysis.blocked if item.within is not None}
        """The places in lambdas and generator expressions where the analysis has a coroutine that nothing awaits."""
        self._injecting: set[libcst.CSTNode] = set()
        """The calls of ``patch`` that give a mock to the function that they decorate."""
        for module in self._graph.clients.code:
            self._read(module)

    def _find(self, site: Site[libcst.CSTNode], finding: Finding) -> None:
        self.findings.setdefault(site.module, []).append(finding)

    def _read(self, module: str) -> None:
        """Read the patches of a module of the tests, and fill the tables."""
        code = self._graph.clients.code[module]
        in_tasks: dict[str, list[_Replaced]] = {}
        for one in (*(one for site in code.calls for one in self._replaced(site)), *self._assigned(code)):
            what, holder = self._what(one), self._holder(one.site)
            made = one.value
            if one.call is not None and self._is_outside(one):
                self.outside.append((one.call, one.site.scope))
            if one.call is not None and self.kind_of(made, one.site.scope) == "default":
                self._injecting.add(made := one.call)
            elif one.call is not None and made is not None:
                self.given[one.call] = made, one.site.scope
            replaced = [what.name] if isinstance(what, _Coroutine) else []
            if isinstance(what, _Holder) and self._is_of_tests(one.value, one.site.scope) is not False:
                replaced += what.coroutines.values()
            self._patched.setdefault(holder, {}).update(dict.fromkeys(replaced, made))
            if (name := self._sync_factory(one)) is not None:
                fix = self._analysis.own_apps.fix_of(name)
                self._find(one.site, Finding("CV055", one.site.node, GIVEN_TO_SYNC.format(name), fix))
            if isinstance(what, _Unfit | _Other) and _may_be_missing(one.call):
                continue
            if what is _Other.OF_TASK:
                self._settle_in(one)
                in_tasks.setdefault(holder, []).append(one)
            else:
                self._decide(one, what)
        for holder, ones in in_tasks.items():
            message = OF_TASK.format(holder, listed([one.text for one in ones]))
            self._find(ones[0].site, Finding("CV044", ones[0].site.node, message, TAKE_RUNNER))
        self._read_overrides(code)

    def _sync_factory(self, one: _Replaced) -> str | None:
        """Return the factory of sync sessions of the project in whose place a test puts what gives async ones."""
        if one.target is None:
            return None
        replaced, own = self._symbols.origins.value(one.target, one.scope), self._analysis.own_apps
        if replaced.kind != names.SESSIONMAKER or replaced.state != State.SYNC:
            return None
        if one.value is not None:
            is_async = own.is_right(one.value, one.site.scope)
        else:  # the mock of ``patch`` gives it
            given = None if one.call is None else argument(one.call, None, "return_value")
            is_async = given is not None and own.is_async(given, one.site.scope)
        return self._symbols.resolve(one.target, one.scope) if is_async else None

    def _read_overrides(self, code: Code) -> None:
        """Note what a module puts in the place of what a dependency gives, when that has coroutines."""
        for site, dependency, value in overrides_in(code, self._symbols):
            coroutines = self._coroutines_given_by(dependency, site.scope)
            given = given_by_override(value, site.scope, self._symbols)
            is_told = bool(self.coroutines_used_in(value, site.scope))  # a lambda has an entry for that
            if coroutines and not is_told and given is not None and not is_none(given):
                self.objects.append((site, f"{code_of(dependency)}()", coroutines, given, False))

    def _coroutines_given_by(self, dependency: libcst.BaseExpression, scope: Scope) -> list[str]:
        """Return the names of the coroutines of what a dependency gives."""
        types = _types_given_by(dependency, scope, self._symbols)
        return [coroutine for cls in types if cls is not None for coroutine in self.coroutines_in(cls)]

    def patched_in(self, function: str) -> dict[str, libcst.CSTNode]:
        """
        Return the coroutines that do not run in a test, each with what makes the thing in its place.

        The test patches them, or what is around it or a fixture does.
        """
        if function not in self._patched_in:
            info = self._symbols.functions.get(function)
            is_run = info is not None and info.pytest_role is not None and any(self._patched.values())
            fixtures = self._graph.set_up_by(function) if is_run else ()
            holders = {function, *(one.function for one in fixtures)}
            self._patched_in[function] = {
                name: made
                for holder, found in self._patched.items()
                if holder in holders or function.startswith(f"{holder}.")
                for name, made in found.items()
            }
        return self._patched_in[function]

    def mock_at(self, node: libcst.BaseExpression, site: Site[libcst.BaseExpression]) -> libcst.Call | None:
        """Return the call that makes what a test has under the name of a coroutine, as in ``services.load``."""
        patched = self.patched_in(site.caller)
        what = self._stands_for(node, site) if patched else None
        made = patched.get(what.name) if isinstance(what, _Coroutine) else None
        return made if isinstance(made, libcst.Call) else None

    def has_coroutines(self, node: libcst.BaseExpression, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether an expression is an object, class or module whose functions become coroutines."""
        return isinstance(self._stands_for(node, site), _Holder)

    def _stands_for(self, node: libcst.BaseExpression, site: Site[libcst.BaseExpression]) -> _What | None:
        """Return what a name or an attribute in a test is, None for any other expression."""
        is_name = isinstance(node, libcst.Name | libcst.Attribute)
        return self._what(_Replaced(site, "", node, site.scope, None, None, None)) if is_name else None

    def injected(self, function: RawFunction, position: int) -> libcst.BaseExpression | None:
        """Return the call of ``patch`` whose mock a test gets as a parameter: the last decorator gives the first."""
        cls = function.scope.owner
        decorators = [*reversed(function.node.decorators), *reversed(cls.node.decorators if cls else ())]
        calls = [one.decorator for one in decorators if one.decorator in self._injecting]
        place = position - int(cls is not None)
        return calls[place] if 0 <= place < len(calls) else None

    def _holder(self, site: Site[libcst.BaseExpression]) -> str:
        """Return the test that a patch is for: the function around it, or the one that it decorates."""
        return self._decorated.get(site.node, site.caller)

    @cached_property
    def _decorated(self) -> dict[libcst.CSTNode, str]:
        """The functions that decorators are written on."""
        return {site.node: info.name for site, info in self._analysis.facts.graph.code.decorators}

    # -- the forms of a patch ----------------------------------------------------------------------------------

    def is_patch(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call puts something in the place of something else."""
        return self._form(call, scope) is not None

    def _form(self, call: libcst.Call, scope: Scope) -> Form | None:
        form = FUNCTIONS.get(self._symbols.resolve(call.func, scope) or "")
        if form is not None or not isinstance(call.func, libcst.Attribute):
            return form
        method, holder = call.func.attr.value, call.func.value
        if method == SETATTR:
            return "setattr"
        if isinstance(holder, libcst.Attribute) and holder.attr.value == "patch":
            method, holder = f"patch.{method}", holder.value
        return FORMS.get(method) if self.is_mocker(holder, scope) else None

    def is_of_mocker(self, node: libcst.CSTNode, scope: Scope) -> bool:
        """Tell whether a class of mocks is reached through ``mocker``, as in ``mocker.MagicMock``."""
        return isinstance(node, libcst.Attribute) and self.is_mocker(node.value, scope)

    def is_mocker(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is the fixture of pytest-mock."""
        is_named = isinstance(node, libcst.Name) and node.value in MOCKERS
        return is_named or self._symbols.type_of(node, scope) in MOCKER_TYPES

    def _replaced(self, site: Site[libcst.Call]) -> Iterator[_Replaced]:
        """Yield what a call replaces, nothing when it is no patch."""
        call, scope = site.node, site.scope
        form = self._form(call, scope)
        target = None if form is None else argument(call, 0, "target")
        if target is None:
            return
        if form == "multiple":
            name = self._text(target, scope) or self._symbols.resolve(target, scope) or code_of(target)
            if self._symbols.own_name(name).partition(".")[0] in {*self._packages, KWIK}:
                self._find(site, Finding("CV050", call, SEVERAL.format(name), CHECK_EACH))
        elif form == "path":
            yield self._at_path(site, self._text(target, scope), target, argument(call, 1, "new"))
        elif form == "setattr" and len(call.args) - _has_keyword(call, "raising") == 2:  # noqa: PLR2004
            yield self._at_path(site, self._text(target, scope), target, argument(call, 1, "name", "value"))
        else:
            name = argument(call, 1, "attribute", "name")
            if name is not None:
                yield from self._attribute(site, target, name, argument(call, 2, "value", "new"))

    def _assigned(self, code: Code) -> Iterator[_Replaced]:
        """Yield what an assignment in a test replaces, as in ``services.load = fake``."""
        for target, site in code.stored:
            if isinstance(target, libcst.Attribute):
                one = _Replaced(site, code_of(target), target, site.scope, None, site.node, None)
                # What an object of the tests holds is not in the place of anything.
                is_own = self._is_of_tests(target.value, site.scope)
                what = self._what(one)
                is_one = what is _Other.ALREADY or isinstance(what, _Coroutine if is_own else _Coroutine | _Holder)
                if is_one or self._sync_factory(one) is not None:
                    yield one

    def _is_of_tests(self, node: libcst.BaseExpression | None, scope: Scope) -> bool | None:
        """Tell whether an object is of a class of the tests or of the application, None when that is not known."""
        info = None if node is None else self._symbols.classes.get(self._symbols.type_of(node, scope) or "")
        return None if info is None else info.module in self._analysis.facts.test_modules

    def _attribute(
        self,
        site: Site[libcst.Call],
        target: libcst.BaseExpression,
        name: libcst.BaseExpression,
        value: libcst.BaseExpression | None,
    ) -> Iterator[_Replaced]:
        """Yield an attribute, by its name, of an object or of what a path in quotes leads to."""
        scope, holder, text = site.scope, code_of(target), self._text(name, site.scope)
        if text is not None and (path := self._text(target, scope)) is not None:
            yield self._at_path(site, f"{path}.{text}", target, value)
        elif text is not None and text.isidentifier():
            attribute = libcst.Attribute(target, libcst.Name(text))
            yield _Replaced(site, f"{holder}.{text}", attribute, scope, None, value, site.node)
        elif not isinstance(target, libcst.Name | libcst.Attribute) or (
            self._what(_Replaced(site, holder, target, scope, None, None, None)) not in (SETTLED, _Other.ALREADY)
        ):
            yield _Replaced(site, f"{holder}, {code_of(name)}", None, scope, None, value, site.node)

    def _at_path(
        self,
        site: Site[libcst.Call],
        path: str | None,
        target: libcst.BaseExpression,
        value: libcst.BaseExpression | None,
    ) -> _Replaced:
        """Return what a dotted path leads to, from the longest module that it names; ``target`` is its source."""
        if path is None:
            return _Replaced(site, code_of(target), None, site.scope, None, value, site.node)
        own = self._symbols.own_name(path)
        module, _, rest = own.rpartition(".")
        while module and module not in self._symbols.module_scopes:
            module, _, last = module.rpartition(".")
            rest = f"{last}.{rest}"
        node, scope = None, site.scope
        if module and all(part.isidentifier() and not iskeyword(part) for part in rest.split(".")):
            node = cast("libcst.Name | libcst.Attribute", libcst.parse_expression(rest))
            scope = self._symbols.module_scopes[module]
        return _Replaced(site, path, node, scope, own, value, site.node)

    def _text(self, node: libcst.BaseExpression, scope: Scope, depth: int = 0) -> str | None:
        """Return the text of a string, also of an f-string with constants in it; None when it is not known."""
        match node:
            case libcst.SimpleString() | libcst.ConcatenatedString():
                value = node.evaluated_value
                return value if isinstance(value, str) else None
            case libcst.FormattedString(parts=parts):
                texts = [
                    part.value
                    if isinstance(part, libcst.FormattedStringText)
                    else self._text(cast("libcst.FormattedStringExpression", part).expression, scope, depth)
                    for part in parts
                ]
                return None if None in texts else "".join(text for text in texts if text is not None)
            case libcst.Name(value=name):
                _, bindings = self._symbols.possible_bindings(name, scope)
                if depth == MANY or len(bindings) != 1:
                    return None
                match bindings[0]:
                    case Assigned(value=value, scope=evaluated) if value is not None:
                        return self._text(value, evaluated, depth + 1)
        return None

    # -- what is replaced --------------------------------------------------------------------------------------

    @cached_property
    def _coroutines_of(self) -> dict[str, list[str]]:
        """The functions of each class and module that become coroutines, by its name."""
        found: dict[str, list[str]] = {}
        of_kwik = {symbol.name for symbol in self._manifest.symbols.values()} - self._symbols.functions.keys()
        for name in sorted(self._analysis.to_async | of_kwik):
            if self.is_coroutine(name):
                owner, _, last = name.rpartition(".")
                found.setdefault(owner, []).append(last)
        return found

    def is_coroutine(self, name: str) -> bool:
        """Tell whether a call of a function gives a coroutine once the project is converted, also of a fixture's."""
        info = self._symbols.functions.get(name)
        if info is None:
            fixture = self._manifest.fixtures.get(name)
            return self._manifest.is_coroutine(name) or (fixture is not None and fixture.use == "await_call")
        return (name in self._analysis.to_async or info.is_async) and not info.is_generator

    def coroutines_in(self, name: str) -> dict[str, str]:
        """Return the new coroutines that a class has, its bases included, or a module: each by its name in there."""
        if name in self._symbols.module_scopes:
            return {method: f"{name}.{method}" for method in self._coroutines_of.get(name, ())}
        found = sorted({method for cls in self._symbols.mro(name) for method in self._coroutines_of.get(cls, ())})
        functions = {method: self._symbols.find_method(name, method) or "" for method in found}
        return {method: function for method, function in functions.items() if self.is_coroutine(function)}

    def _what(self, one: _Replaced) -> _What:
        """Return what is replaced, as it is once the project is converted."""
        if self._is_of_tasks(one):
            return _Other.OF_TASK
        if one.target is None:
            return self._outside(one)
        found = self._known(one.target, one) or self._member(one.target, one)
        name = self._symbols.resolve(one.target, one.scope) or ""
        if found is None and name.startswith(f"{KWIK}.") and KWIK not in self._packages:
            found = self._imported(name, one)  # an attribute of a module of kwik that the table does not have there
        return found or self._variable(one.target, one)

    def _known(self, target: libcst.Name | libcst.Attribute, one: _Replaced) -> _What | None:
        """Return what a function, class, module or object of a known class is, None for anything else."""
        symbols, scope = self._symbols, one.scope
        if isinstance(target, libcst.Attribute) and self._graph.clients.is_client(target.value, scope):
            method = target.attr.value
            return _Coroutine(f"{self._graph.clients.cls}.{method}") if method in names.CLIENT_COROUTINES else SETTLED
        if self._graph.is_request(target, scope):  # of what is one for some callers, which has an entry
            return _Coroutine(code_of(target))
        if (method := self._of_session(target, scope)) is not None:
            return _Coroutine(method)
        name = symbols.resolve(target, scope)
        if name is not None and (found := self._named(symbols.canonical(name), one)) is not None:
            return found
        cls = name if name in symbols.classes else symbols.type_of(target, scope) or self._class_behind(target, scope)
        if cls is not None and (coroutines := self.coroutines_in(cls)):
            return _Holder(coroutines, is_class=cls == name)
        return None if cls is None and name not in symbols.functions else SETTLED

    def _of_session(self, target: libcst.Name | libcst.Attribute, scope: Scope) -> str | None:
        """Return the coroutine that a method of an async session, engine or connection is."""
        symbols, call, function = self._symbols, libcst.Call(target), self._symbols.function_of.get(scope)
        found = resolve_call(call, module=scope.module, function=function, symbols=symbols, manifest=self._manifest)
        is_one = isinstance(found, Resolved) and found.kind == "session_awaitable" and not found.conditions
        return f"{found.owner}.{found.target}" if is_one and isinstance(found, Resolved) else None

    def _member(self, target: libcst.Name | libcst.Attribute, one: _Replaced) -> _What | None:
        """Return what an attribute is by what it is one of, None when that is not known; something else is settled."""
        symbols, scope = self._symbols, one.scope
        name = symbols.resolve(target, scope)
        if isinstance(target, libcst.Attribute):
            holder = target.value
            if (cls := symbols.type_of(holder, scope) or self._class_behind(holder, scope)) is not None:
                method = symbols.find_method(cls, target.attr.value)
                return SETTLED if method is None else self._named(method, one) or SETTLED
            is_path = one.path is not None and isinstance(holder, libcst.Name | libcst.Attribute)
            if is_path and self._what(replace(one, target=holder)) in (SETTLED, _Other.ALREADY):
                return SETTLED
        return None if name is None or name.partition(".")[0] in {*self._packages, KWIK} else SETTLED

    def _class_behind(self, node: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of an object that no annotation gives, but the functions and fixtures that make it."""
        things = self._graph.things(node, scope)
        found = {thing.name for thing in things}
        return found.pop() if len(found) == 1 and all(thing.kind == "instance" for thing in things) else None

    def _named(self, name: str, one: _Replaced) -> _What | None:  # noqa: C901, PLR0911
        """Return what a function, class or module is, None for a name that is none of these."""
        symbols = self._symbols
        if name in symbols.functions and not symbols.variable_bindings(name):
            if name not in self._analysis.to_async:
                if name in self._analysis.facts.already:
                    return _Coroutine(name, is_new=False) if self.is_coroutine(name) else _Generator(name)
                return _Other.ALREADY if self.is_coroutine(name) else SETTLED
            info = symbols.functions[name]
            if info.is_generator:
                return _Unfit(GENERATOR.format(one.text), MAKE_GENERATOR)
            return _Coroutine(name, is_hidden=False in self._analysis.facts.uses.decorators.of(info).kinds)
        if name.startswith(names.KWIK_LOGGING):
            return SETTLED
        if name in symbols.module_scopes:
            coroutines = self.coroutines_in(name)
            return _Holder(coroutines) if coroutines else SETTLED
        symbol = self._manifest.symbols.get(name)
        if symbol is None:
            return None
        if symbol.fate == "coroutine":
            return _Coroutine(symbol.name)
        if symbol.fate in {"removed", "renamed"}:
            says = f"is `{symbol.replacement}`" if symbol.replacement else "is gone"
            return _Unfit(IS_GONE.format(one.text, says), LOOK_UP)
        if name in names.ASYNC_FACTORIES:
            return self._factory(name, one)
        cls = name if symbol.kind == "class" else self._manifest.class_of_instance(name)
        coroutines = {} if cls is None else self.coroutines_in(cls)
        return _Holder(coroutines, is_class=cls == name) if coroutines else SETTLED

    def _factory(self, factory: str, one: _Replaced) -> _What:
        """Return what the name of a factory in some module is, when the code there calls another one in 2.0."""
        module, _ = self._place(one)
        sites = [site for site, name in self._analysis.factory_sites.items() if name == factory]
        if module in self._symbols.module_scopes:  # otherwise it is defined there, and patched for all that reach it
            gone = [info.span for info, _ in self._split if info.module == module]
            sites = [one for one in sites if one.module == module]
            sites = [one for one in sites if not any(span.line <= one.line <= span.end_line for span in gone)]
        new = names.ASYNC_FACTORIES[factory].rpartition(".")[2]
        fix = PATCH_NEW.format(f"{one.text.rpartition('.')[0]}.{new}")
        return _Unfit(RENAMED.format(one.text, new), fix) if sites else SETTLED

    def _place(self, one: _Replaced) -> tuple[str | None, str]:
        """Return the module that has a name which is replaced, or an attribute of it, and the name."""
        target = one.target
        if one.path is not None and target is not None:
            while isinstance(target, libcst.Attribute):
                target = cast("libcst.Name | libcst.Attribute", target.value)
            return one.scope.module, target.value
        if isinstance(target, libcst.Attribute):
            return self._symbols.resolve(target.value, one.scope), target.attr.value
        module, _, name = (one.path or "").rpartition(".")
        return module, name

    # -- the tasks of a module ---------------------------------------------------------------------------------

    @cached_property
    def _split(self) -> list[tuple[FunctionInfo, Plain]]:
        """The tasks that are split, each with its shape."""
        functions, tasks = self._symbols.functions, self._analysis.tasks.items()
        return [(functions[name], task.shape) for name, task in tasks if task.shape is not None]

    @cached_property
    def _with_split_tasks(self) -> set[str]:
        """The modules with a task that is split, or was already: then it calls the runner."""
        symbols = self._symbols
        modules = {symbols.functions[name].module for name in self._analysis.tasks}
        calls = [site for site in self._analysis.facts.graph.code.calls if site.module in modules]
        found = {site.module for site in calls if symbols.resolve(site.node.func, site.scope) in names.RUNNER_CALLS}
        return found | {info.module for info, _ in self._split}

    def _is_of_tasks(self, one: _Replaced) -> bool:
        """Tell whether a name may go when the tasks of its module are split, or went when they were."""
        module, name = self._place(one)
        if module not in self._with_split_tasks or hasattr(builtins, name):
            return False
        scope = self._symbols.module_scopes[module]
        is_gone = name not in scope.bindings and not scope.stars
        return is_gone or f"{module}.{name}" in self._used_for_sessions

    @cached_property
    def _used_for_sessions(self) -> set[str]:
        """The imported names that a module needs only for the engines and sessions of its tasks, made by the runner."""
        symbols, spent, found = self._symbols, dict[str, set[libcst.Name]](), set[str]()
        for info, shape in self._split:
            for part in m.findall(info.node.body, m.SimpleStatementLine() | m.Call()):
                if site_of(part, info.module, symbols) in {shape.scope, *shape.dropped}:
                    spent.setdefault(info.module, set()).update(names_in(part))
        for module, nodes in spent.items():
            bindings = symbols.module_scopes[module].bindings
            left = {one.value for one in names_in(symbols.index.modules[module].wrapper.module) if one not in nodes}
            for one in {one.value for one in nodes} - left:
                if all(isinstance(it, Imported) for it in bindings.get(one, [None])):
                    found.add(f"{module}.{one}")
        return found

    def _is_outside(self, one: _Replaced) -> bool:
        """Tell whether what is replaced is certainly of another package, whatever module has its name."""
        name = one.path if one.target is None else self._symbols.resolve(one.target, one.scope)
        return name is not None and name.partition(".")[0] not in {*self._packages, KWIK, SQLALCHEMY}

    def _outside(self, one: _Replaced) -> _What:
        """Return what a path in quotes leads to when it names no module of the project, or when it is not known."""
        path = one.path
        root = (path or "").partition(".")[0]
        if path is None or root in self._packages:
            return _Unfit(NOT_FOUND.format(one.text), CHECK_PATH)
        if root != KWIK:
            return SETTLED
        return self._of_kwik(path, one) or self._imported(path, one) or _Unfit(NOT_IN_TABLE.format(path), CHECK_THERE)

    def _of_kwik(self, path: str, one: _Replaced) -> _What | None:
        """Return what a path leads to that the API table has, also a method; None for any other."""
        symbols = self._symbols
        found = self._named(symbols.canonical(path), one)
        if found is None:
            above, _, last = path.rpartition(".")
            cls = self._manifest.class_of_instance(symbols.canonical(above)) or symbols.canonical(above)
            method = symbols.find_method(cls, last)
            found = None if method is None else self._named(method, one)
        return found

    @cached_property
    def _defined_in_kwik(self) -> tuple[set[str], dict[str, list[Symbol]]]:
        """The modules of kwik in the API table, and what they define, by the name it has there."""
        defined = {one.name: one for one in self._manifest.symbols.values() if one.kind in DEFINED}
        modules = {one.rpartition(".")[0] for one in defined}
        found: dict[str, list[Symbol]] = {}
        for name, symbol in defined.items():
            found.setdefault(name.rpartition(".")[2], []).append(symbol)
        return modules, found

    def _imported(self, path: str, one: _Replaced) -> _What | None:
        """
        Return what a name is that a module of kwik only imports, from where the API table has it; None for any other.

        It is reported, since the table does not say which module imports it in 2.0. One that is new there is not: who
        writes that has looked.
        """
        (modules, defined), parts = self._defined_in_kwik, path.split(".")
        for place in range(1, len(parts)):
            module, name, rest = ".".join(parts[:place]), parts[place], parts[place + 1 :]
            if f"{module}.{name}" in modules:
                continue
            if name == LOGGER:
                return SETTLED
            if len(symbols := defined.get(name, ())) == 1:
                return self._of_import(path, module, symbols[0], rest, one)
            if not any(other.startswith(f"{module}.") for other in modules):
                break  # it is no package, so this is no module
        return None

    def _of_import(self, path: str, module: str, symbol: Symbol, rest: Sequence[str], one: _Replaced) -> _What:
        """Return the same for ``symbol`` under its name in another ``module``, or for the ``rest`` of a path in it."""
        source = ".".join([symbol.name, *rest])
        what, other = self._of_kwik(source, one), names.ASYNC_FACTORIES.get(symbol.name, f"{symbol.name}_async")
        if symbol.fate == "new":
            return SETTLED
        if other in self._manifest.symbols:
            fix = PATCH_INSTEAD.format(f"{module}.{other.rpartition('.')[2]}")
            return _Unfit(USED_INSTEAD.format(path, other), fix)
        if isinstance(what, _Unfit):
            return what
        then = STILL_RIGHT
        if isinstance(what, _Coroutine | _Holder):
            then = NEEDS_ASYNC if isinstance(what, _Coroutine) else GIVE_ITS_SPEC
        return _Unfit(IS_IMPORT.format(path, source), CHECK_IMPORT.format(then))

    def _variable(self, target: libcst.Name | libcst.Attribute, one: _Replaced) -> _What:
        """Return what a name without a known class is: only a value made by the project may have coroutines."""
        symbols, scope = self._symbols, one.scope
        bindings = symbols.variable_bindings(symbols.resolve(target, scope))
        if not bindings and isinstance(target, libcst.Name):
            _, bindings = symbols.possible_bindings(target.value, scope)
        if len(bindings) == 1 and (called := self._called_by_partial(bindings[0], one)) is not None:
            return called
        if bindings:
            is_settled = not any(map(self._may_have_coroutines, bindings))
        else:  # nothing says what it is an attribute of, but it is no coroutine when none has its name
            is_open = one.path is not None or isinstance(target, libcst.Name)
            is_settled = not is_open and not any(target.attr.value in found for found in self._coroutines_of.values())
        return SETTLED if is_settled else _Unfit(NOT_FOUND.format(one.text), CHECK_PATH)

    def _called_by_partial(self, binding: Binding, one: _Replaced) -> _Coroutine | None:
        """
        Return the coroutine function that a variable calls with ``partial``, which gives what that gives.

        It has the name of the variable: the function itself still runs where something else calls it.
        """
        if binding not in self._partials:
            self._partials[binding] = None  # for one that is made of itself
            match binding:
                case Assigned(
                    value=libcst.Call(
                        func=func, args=[libcst.Arg(value=libcst.Name() | libcst.Attribute() as function), *_]
                    ),
                    scope=scope,
                ) if self._symbols.resolve(func, scope) == names.PARTIAL:
                    what = self._what(replace(one, target=function, scope=scope, path=None))
                    if isinstance(what, _Coroutine) and one.target is not None:
                        name = self._symbols.resolve(one.target, one.scope) or code_of(one.target)
                        self._partials[binding] = what._replace(name=name)
        return self._partials[binding]

    def _may_have_coroutines(self, binding: Binding) -> bool:
        """Tell whether a variable may hold an object that the code of the project makes."""
        if isinstance(binding, Received):
            return True
        if not isinstance(binding, Assigned) or not isinstance(binding.value, libcst.Call):
            return isinstance(binding, Imported) and (binding.path or "").partition(".")[0] in {*self._packages, KWIK}
        name = self._symbols.resolve(binding.value.func, binding.scope)
        return name is None or name.partition(".")[0] in self._packages

    # -- what takes its place ----------------------------------------------------------------------------------

    def _decide(self, one: _Replaced, what: _What) -> None:
        is_coroutine = isinstance(what, _Coroutine) or what is _Other.ALREADY
        if is_coroutine and (self._is_right(one) or self._has_entry_inside(one)):
            return
        match what:
            case _Coroutine(is_new=False):
                self._name_again(one)
            case _Coroutine(is_hidden=is_hidden):
                self._decide_coroutine(one, is_hidden=is_hidden)
            case _Generator(name=name):
                self._decide_generator(one, name)
            case _Holder(coroutines=coroutines, is_class=is_class):
                self._decide_holder(one, [*coroutines], is_class=is_class)
            case _Unfit(message=message, fix=fix):
                self._report("CV050", one, message, fix)

    def _decide_generator(self, one: _Replaced, name: str) -> None:
        """Report a plain generator in the place of an async one, unless all that reads that one takes either."""
        things = [] if one.value is None else self._graph.things(one.value, one.site.scope)
        functions = [self._symbols.functions.get(thing.name) for thing in things if thing.kind == "function"]
        plain = [info for info in functions if info is not None and info.is_generator and not info.is_async]
        if len(plain) != len(things) or not plain:
            return
        graph, receivers = self._analysis.facts.graph, self._analysis.facts.graph.code.receivers
        readers = [(receivers.get(edge.node), edge) for edge in graph.edges if edge.callee == name]
        if any(
            call is None
            or self._symbols.resolve(call.func, self._symbols.scope_named(edge.caller, edge.module, edge.span))
            not in names.READ_IN_THREAD
            for call, edge in readers
        ):
            fake = code_of(cast("libcst.CSTNode", one.value))
            self._report("CV051", one, NO_GENERATOR.format(one.text, fake), MAKE_IT_GENERATOR)

    def _report(self, code: str, one: _Replaced, message: str, fix: str) -> None:
        if one.call is None or one.call not in self.followed:
            self._find(one.site, Finding(code, one.site.node, message, fix))

    def _option(self, one: _Replaced, name: str) -> libcst.BaseExpression | None:
        """Return an option of ``patch``, None when it is not given or has no effect."""
        value = None if one.call is None else argument(one.call, None, name)
        is_off = is_none(value) or (isinstance(value, libcst.Name) and value.value == "False")
        return None if is_off else value

    def _decide_coroutine(self, one: _Replaced, *, is_hidden: bool) -> None:
        target, value = one.target, one.value
        is_on_class = isinstance(target, libcst.Attribute) and (
            self._symbols.resolve(target.value, one.scope) in self._symbols.classes
        )
        match self.kind_of(value, one.site.scope):
            case "default":
                self.async_mocks[cast("libcst.Call", one.call)] = (one.site, one.text)
                self._decide_options(one, is_hidden=is_hidden)
            case "mock":
                is_made = isinstance(value, libcst.Call) and self.class_of_mock(value, one.site.scope) in MOCKS
                made = cast("libcst.Call", value) if is_made else None
                if self._becomes_async(one, made and made.func) and made is not None:
                    self.async_mocks[made] = (one.site, one.text)
            case "lambda":
                self._settle_in(one)
                fix = GIVE_METHOD if is_on_class else GIVE_LAMBDA
                self._report("CV051", one, NO_COROUTINE.format(one.text, "a lambda"), fix)
            case "function":
                fix = GIVE_METHOD if is_on_class else GIVE_ASYNC
                name = code_of(cast("libcst.CSTNode", value))
                self._report("CV051", one, NO_COROUTINE.format(one.text, f"`{name}`"), fix)
            case "unknown":
                self._report("CV050", one, NOT_SHOWN.format(one.text), CHECK_VALUE)

    def _name_again(self, one: _Replaced) -> None:
        """
        Report what gives no coroutine in the place of a function that an earlier conversion made one.

        That conversion made each plain mock an ``AsyncMock``, but for those that it reported. What only had to be
        checked is not asked again, nor is a mock that runs or calls something else, which may give a coroutine.
        """
        kind, value = self.kind_of(one.value, one.site.scope), one.value
        if kind in {"lambda", "function"}:
            self._decide_coroutine(one, is_hidden=False)
        made = value if value is None else value_behind(value, one.site.scope, self._symbols)
        calls = {made} if isinstance(made, libcst.Call) else set[libcst.Call]()
        if not calls and kind == "mock" and value is not None:  # it is in an attribute, or a fixture gives it
            calls = self._graph.clients.made_behind(value, one.site.scope)
        is_plain = not any(argument(call, None, name) for call in calls for name in names.CALLED_BY_MOCKS)
        cls = self._option(one, "new_callable") if kind == "default" else None
        is_told = cls is not None and self._symbols.resolve(cls, one.site.scope) in PLAIN_MOCKS
        if (is_told or (kind == "mock" and is_plain)) and not self._keeps_mocks(self._holder(one.site)):
            self._report("CV051", one, NO_COROUTINE.format(one.text, "a plain mock"), GIVE_MOCK)

    def _is_right(self, one: _Replaced) -> bool:
        """
        Tell whether what takes the place of a coroutine function gives a coroutine, without being one of the project.

        That is a request of the client, a ``partial``, or a lambda that uses one coroutine, which it gives.
        """
        value, scope, given = one.value, one.site.scope, set[libcst.CSTNode]()
        if isinstance(value, libcst.Lambda):
            given = {value.body} if [value.body] == self.coroutines_used_in(value, scope) else set()
        elif value is not None:
            function = value
            while isinstance(function, libcst.Call) and self._symbols.resolve(function.func, scope) == names.PARTIAL:
                function = argument(function, 0, "func") or NOTHING
            given = {value, function} if self._is_coroutine_at(function, one.site) else set()
        self.settled |= given
        return bool(given)

    def _settle_in(self, one: _Replaced) -> None:
        """Note what a lambda calls that has to go, or to be something else, whatever it calls."""
        self.settled |= {site.node for site in self._calls_in(one.value, one.site.scope)}

    def _has_entry_inside(self, one: _Replaced) -> bool:
        """
        Tell whether a lambda in the place of a coroutine function has an entry for what it calls.

        It has to be an ``async def`` for that, which is right here as well. A task that it runs starts an event loop
        where one runs already, whatever test it is in.
        """
        scope, bodies = one.site.scope, self._bodies
        calls = self._calls_in(one.value, scope)
        self.in_loop |= {site.node for site in calls if self._symbols.resolve(site.node.func, scope) in bodies}
        return any(site.node in self.in_loop for site in calls) or bool(self.coroutines_used_in(one.value, scope))

    def coroutines_used_in(self, value: libcst.BaseExpression | None, scope: Scope) -> list[libcst.CSTNode]:
        """Return the calls in a lambda that give a coroutine in 2.0."""
        return [
            site.node
            for site in self._calls_in(value, scope)
            if self._is_coroutine_at(site.node.func, site)
            or self.is_coroutine(self._graph.calls.get(site.node, ""))
            or site_of(site.node, site.module, self._symbols) in self._in_lambdas
        ]

    def _calls_in(self, value: libcst.BaseExpression | None, scope: Scope) -> list[Site[libcst.Call]]:
        """Return the calls in a lambda, which a variable may have; none for anything else."""
        if isinstance(value, libcst.Name):
            _, bindings = self._symbols.possible_bindings(value.value, scope)
            value = bindings[0].value if len(bindings) == 1 and isinstance(bindings[0], Assigned) else None
        code = self._graph.clients.code[scope.module] if isinstance(value, libcst.Lambda) else Code()
        return [site for site in code.calls if any(node is value for node in site.within)]

    def _is_coroutine_at(self, node: libcst.BaseExpression, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether an expression in a test is a coroutine function in 2.0, or was one before."""
        what = self._stands_for(node, site)
        is_one = isinstance(what, _Coroutine) or what is _Other.ALREADY
        return is_one or self._graph.is_request(node, site.scope)

    @cached_property
    def _bodies(self) -> dict[str, str]:
        """The tasks that are split, each with its body."""
        return bodies_of_tasks(self._analysis)

    def _becomes_async(self, one: _Replaced, name: libcst.CSTNode | None) -> bool:
        """
        Make a plain mock an ``AsyncMock``, by the name of its class where a test makes it, or report it.

        In a test that has a finding it is reported: once that test is async, nothing shows that the mock replaces what
        was no coroutine before. A test that is left without one keeps it.
        """
        holder = self._holder(one.site)
        if self._keeps_mocks(holder):
            return False
        if name is None or self._analysis.is_in_left_test(holder):
            self._report("CV051", one, NO_COROUTINE.format(one.text, "a plain mock"), GIVE_MOCK)
            return False
        self.plain_mocks[name] = one.site.scope
        return True

    def _keeps_mocks(self, holder: str) -> bool:
        """Tell whether a test is left as it is, and nothing in it has to change."""
        return holder in self._analysis.facts.in_left_test and not self._analysis.is_in_left_test(holder)

    def _decide_options(self, one: _Replaced, *, is_hidden: bool) -> None:
        """Look at what the mock that ``patch`` makes in the place of a coroutine function is told to be."""
        scope = one.site.scope
        made, spec = self._option(one, "new_callable"), self._option(one, "spec")
        if made is not None:
            name = self._symbols.resolve(made, scope)
            if name in PLAIN_MOCKS:
                self._becomes_async(one, made)
            elif name not in ASYNC_MOCKS:
                self._report("CV050", one, NOT_SHOWN.format(one.text), CHECK_VALUE)
        elif spec is not None and not _is_true(spec):
            self._report("CV050", one, NOT_SHOWN.format(one.text), WITH_SPEC)
        elif is_hidden and all(self._option(one, name) is None for name in ("autospec", "wraps")):
            self.without_callable.add(cast("libcst.Call", one.call))
        elif is_hidden:  # neither goes with ``new_callable``
            self._report("CV050", one, NOT_SHOWN.format(one.text), CHECK_VALUE)

    def _decide_holder(self, one: _Replaced, coroutines: list[str], *, is_class: bool) -> None:
        kind = self.kind_of(one.value, one.site.scope)
        own, given = [name for name in coroutines if self._is_of_class(one, name)] if is_class else [], None
        if is_class and kind == "mock" and isinstance(one.value, libcst.Call):
            given = argument(one.value, None, "return_value")
        elif is_class and kind == "default" and not (self._option(one, "spec") or self._option(one, "spec_set")):
            # With a ``spec``, ``patch`` makes the object itself.
            given = argument(cast("libcst.Call", one.call), None, "return_value")
        if given is not None:
            # A call of the class gives that, whatever the mock in its place is.
            self._decide_holder(replace(one, text=f"{one.text}()", value=given), coroutines, is_class=False)
        elif kind == "default" and is_class and not own and self._raises(one):
            pass  # what the class makes is not used then
        elif kind == "default":
            made = self._option(one, "new_callable") or NOTHING
            is_async = self._symbols.resolve(made, one.site.scope) == ASYNC_MOCK
            if not is_async and all(self._option(one, name) is None for name in SPECS):
                self._report("CV050", one, WITHOUT_SPEC.format(one.text, listed(coroutines)), WITH_SPEC)
        elif one.value is not None and kind not in {"async", "value"}:
            of_objects = [name for name in coroutines if name not in own]
            notes = [(of_objects, is_class), (own, False)]
            self.objects += [(one.site, one.text, found, one.value, is_made) for found, is_made in notes if found]

    def _is_of_class(self, one: _Replaced, name: str) -> bool:
        """Tell whether a function of the class that is replaced is called on the class: a static or class method."""
        cls = None if one.target is None else self._symbols.resolve(one.target, one.scope)
        info = self._symbols.functions.get(self._symbols.find_method(cls or "", name) or "")
        return info is not None and not CALLED_ON_CLASS.isdisjoint(info.decorators)

    def _raises(self, one: _Replaced) -> bool:
        """Tell whether a call of the mock that ``patch`` makes raises an exception."""
        effect = self._option(one, names.SIDE_EFFECT)
        return effect is not None and is_exception(effect, one.site.scope, self._symbols)

    def kind_of(self, value: libcst.BaseExpression | None, scope: Scope) -> _Kind:
        """Return what kind of thing takes the place of something, which is ``value`` in ``scope``."""
        if value is None or self._symbols.resolve(value, scope) in DEFAULTS:
            return "default"
        if isinstance(value, LITERALS) or (isinstance(value, libcst.Name) and value.value in {"None", "True", "False"}):
            return "value"
        made = value_behind(value, scope, self._symbols)
        name = self.class_of_mock(made, scope) if isinstance(made, libcst.Call) else None
        things = [Thing("made", name)] if name in MOCKS else self._graph.things(value, scope)
        kinds = {self._kind(thing) for thing in things}
        return kinds.pop() if len(kinds) == 1 else "unknown"

    def _kind(self, thing: Thing) -> _Kind:
        name = self._symbols.find_method(thing.name, "__call__") if thing.kind == "instance" else thing.name
        if thing.kind in {"function", "instance"} and name in self._symbols.functions:
            return "async" if self.is_coroutine(name) else "function"
        if thing.kind == "made" and name in MOCKS:
            return "async" if name in ASYNC_MOCKS else "mock"
        if thing.kind == "fixture":
            return "async"  # one of kwik that gives an async callable: the others stand for what they give
        return "lambda" if thing.kind == "lambda" else "unknown"

    def class_of_mock(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return the name of what a call makes; ``mocker`` has the classes of ``unittest.mock`` as attributes."""
        func = call.func
        if isinstance(func, libcst.Attribute) and self.is_mocker(func.value, scope):
            return f"{names.MOCK_MODULES[0]}.{func.attr.value}"
        return self._symbols.resolve(func, scope)


def overrides_in(code: Code, symbols: SymbolIndex) -> Iterator[_Override]:
    """Yield the dependencies that a module overrides, as items or in a dictionary: where, which, and with what."""
    for target, site in code.stored:
        match target:
            case libcst.Subscript(
                value=libcst.Attribute(attr=libcst.Name(value=name)),
                slice=[libcst.SubscriptElement(slice=libcst.Index(value=key))],
            ) if name == OVERRIDES:
                yield replace(site, node=target), key, site.node
            case libcst.Attribute(attr=libcst.Name(value=name)) if name == OVERRIDES:
                yield from _items(site.node, site, symbols)
    for site in code.calls:
        func, args = site.node.func, [arg.value for arg in site.node.args]
        method = func.attr.value if isinstance(func, libcst.Attribute) else ""
        if method in SETTERS | UPDATERS and m.findall(site.node, m.Name(value=OVERRIDES)):
            if method in SETTERS and len(args) > 1:
                yield site, args[-2], args[-1]
            yield from (item for arg in args for item in _items(arg, site, symbols))


def _items(node: libcst.BaseExpression, site: Site[libcst.BaseExpression], symbols: SymbolIndex) -> Iterator[_Override]:
    """Yield the items of a dictionary that is written out, there or in the value of a variable."""
    name = node.value if isinstance(node, libcst.Name) else ""
    bindings = symbols.possible_bindings(name, site.scope)[1] if name else ()
    for value in (node, *(one.value for one in bindings if isinstance(one, Assigned))):
        for item in value.elements if isinstance(value, libcst.Dict) else ():
            if isinstance(item, libcst.DictElement):
                yield replace(site, node=item), item.key, item.value


def given_by_override(value: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> libcst.BaseExpression | None:
    """
    Return what stands in the place of a dependency gives: a call of a function or class, or what a lambda gives.

    None stands for a lambda with parameters, and for anything else, which the analysis reports.
    """
    if isinstance(value, libcst.Lambda):
        return None if any(parameters_of(value.params)) else value.body
    is_known = symbols.functions_behind(value, scope) or symbols.classes_named(value, scope)
    return libcst.Call(value) if is_known else None


def _types_given_by(dependency: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> list[str | None]:
    """Return the classes of what a dependency gives, which is a function or a class, None for one that is not known."""
    name = symbols.resolve(dependency, scope) or ""
    return [name] if name in symbols.classes else [*map(symbols.given_type, symbols.definitions_of(name))]


def is_exception(value: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether a ``side_effect`` is an exception, by its name: then a call gives nothing that is awaited."""
    name = symbols.resolve(value.func if isinstance(value, libcst.Call) else value, scope) or ""
    return any(map(_is_exception, symbols.order_behind(name)))


def _is_exception(cls: str) -> bool:
    """Tell whether a class is an exception, by its full name: a built-in one, or what a library names like one."""
    module, _, name = cls.rpartition(".")
    built_in = getattr(builtins, name, None) if module == "builtins" else None
    is_named = name.endswith(("Error", "Exception")) or not {"exc", "exceptions"}.isdisjoint(module.split("."))
    return issubclass(built_in, BaseException) if isinstance(built_in, type) else is_named and name[:1].isupper()


def is_session_dependency(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether an expression is the dependency that gives a request its session."""
    return symbols.canonical(symbols.resolve(node, scope) or "") == names.GET_SESSION


def reported_calls(analysis: Analysis) -> set[CallSite]:
    """Return the calls that the analysis reports: what else is wrong there follows from that."""
    return {item.site for item in analysis.blocked if item.code is not None and item.cause is None}


def is_inside(place: CallSite, one: Unfollowed) -> bool:
    """Tell whether a place is in the code of a registration that is not followed."""
    start, end = (place.line, place.column), (place.end_line, place.end_column)
    span = one.span
    is_there = (span.line, span.column) <= start and end <= (span.end_line, span.end_column)
    return place.module == one.module and is_there


def _is_true(node: libcst.BaseExpression | None) -> bool:
    return isinstance(node, libcst.Name) and node.value == "True"


def _may_be_missing(call: libcst.Call | None) -> bool:
    """Tell whether a patch is right for a name that is not there."""
    if call is None:
        return False
    raising = argument(call, None, "raising")
    return _is_true(argument(call, None, "create")) or (isinstance(raising, libcst.Name) and raising.value == "False")


def _has_keyword(call: libcst.Call, name: str) -> bool:
    return any(arg.keyword is not None and arg.keyword.value == name for arg in call.args)


def code_of(node: libcst.CSTNode) -> str:
    """Return the source of a node."""
    return libcst.Module([]).code_for_node(node)


def listed(found: Sequence[str], form: str = "`{}`") -> str:
    """Return the first of some names, as a message has them."""
    rest = len(found) - MANY
    return ", ".join(form.format(name) for name in found[:MANY]) + (f" and {rest} more" if rest > 0 else "")
