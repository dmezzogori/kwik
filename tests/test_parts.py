"""
Tests of the parts that an application gives: `use_crud_users` and the others, and `kwik.testing.using`.

A part belongs to the process and is given once. So a test of the functions of kwik runs in a process of its own, and
the others make a part of their own.
"""

import copy
import inspect
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest import mock

import pytest

from kwik import crud
from kwik._parts import PARTS, Part, _Replacement, handle_of
from kwik.testing import using
from tests.testing.inner_run import LIMIT_SECONDS

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator

THREADS = 2
WAIT_SECONDS = 10
# How long a thread takes to make something: long enough that the other one comes meanwhile.
MAKING_SECONDS = 0.2
OWN_SIZE = 7


class Shelf:
    """What kwik has for the part of these tests."""

    size = 1

    def _private(self) -> str:
        """Say that a name of the class with an underscore was found."""
        return "private"

    def label(self) -> str:
        """Say whose it is."""
        return f"kwik's, of size {self.size}"


class OwnShelf(Shelf):
    """What an application gives."""

    def label(self) -> str:
        """Say whose it is."""
        return "own"


class EqualShelf(Shelf):
    """One that is equal to every other."""

    __hash__ = None  # type: ignore[assignment]

    def __eq__(self, other: object) -> bool:
        """Say yes."""
        return True


@pytest.fixture
def part() -> Part[Shelf]:
    """Return a part that nobody has used."""
    return Part("shelf", kind=Shelf, make=Shelf)


@pytest.fixture
def unused() -> Part[Shelf]:
    """Return a part that fails the test when something is made for it."""

    def make() -> Shelf:
        pytest.fail("something was made")

    return Part("shelf", kind=Shelf, make=make)


def run_python(script: str) -> str:
    """Run the script in a new interpreter, and return what it prints."""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)  # noqa: S603 - the script is this module's own
    assert done.returncode == 0, done.stderr
    return done.stdout


class Public(NamedTuple):
    """The names that `kwik.crud` has for one part."""

    name: str
    kind: str
    own: str

    @property
    def handle(self) -> Any:  # noqa: ANN401 - one of four classes
        """The object that hands on."""
        return getattr(crud, self.name)

    @property
    def use(self) -> Callable[[object], object]:
        """The function with which an application gives its own."""
        return getattr(crud, f"use_{self.name}")

    @property
    def cls(self) -> type:
        """The class to derive from."""
        return getattr(crud, self.kind)


PUBLIC = [
    Public("crud_users", "CRUDUsers", "AppUsers"),
    Public("crud_roles", "CRUDRoles", "AppRoles"),
    Public("crud_permissions", "CRUDPermissions", "AppPermissions"),
    Public("crud_api_keys", "CRUDApiKeys", "AppApiKeys"),
]
each_part = pytest.mark.parametrize("public", PUBLIC, ids=lambda public: public.name)

IMPORT_ALL_AND_GIVE = """
import importlib, pkgutil
import kwik
for info in pkgutil.walk_packages(kwik.__path__, "kwik."):
    importlib.import_module(info.name)

from kwik.models.plain import ApiKey, Permission, Role, User
from kwik import crud
for name, kind in {names!r}:
    given = type("Own" + kind, (getattr(crud, kind),), {{}})()
    handle = getattr(crud, name)
    assert getattr(crud, "use_" + name)(given) is handle
    assert handle.__class__ is type(given)
    print(name)
"""

GIVE_TWICE = """
from kwik.crud import CRUDUsers, crud_users, use_crud_users
from kwik.models.plain import ApiKey, Permission, Role, User

class AppUsers(CRUDUsers):
    async def get_by_email(self, *, email, context):
        return email

given = AppUsers()
returned = use_crud_users(given)
print(returned is crud_users, crud_users.get_by_email.__self__ is given)
try:
    use_crud_users(AppUsers())
except RuntimeError as error:
    print(error)
"""

APPLICATION = """
from kwik.crud import CRUDUsers, use_crud_users
from kwik.models.plain import ApiKey, Permission, Role, User

class AppUsers(CRUDUsers):
    pass

crud_users = use_crud_users(AppUsers())
"""

GIVE_TOO_LATE = """
from kwik.crud import CRUDUsers, crud_users, use_crud_users
from kwik.models.plain import ApiKey, Permission, Role, User

crud_users.model
try:
    use_crud_users(CRUDUsers())
except RuntimeError as error:
    print(error)
"""

# Every frame is one of kwik, as the names of their modules say.
ONLY_KWIK = """
__name__ = "kwik.command"
from kwik._parts import Part, handle_of

part = Part("shelf", kind=dict, make=dict)
def run():
    handle_of(part).keys()
run()
try:
    part.use({})
except RuntimeError as error:
    print(error)
"""


class TestWhatIsInUse:
    """The object of kwik hands on to what is in use."""

    def test_nothing_is_used_while_kwik_is_imported(self) -> None:
        """An application that has imported every module of kwik can still give all four."""
        printed = run_python(IMPORT_ALL_AND_GIVE.format(names=[(public.name, public.kind) for public in PUBLIC]))

        assert printed.split() == [public.name for public in PUBLIC]

    def test_the_public_name_and_the_returned_one_are_one_object(self) -> None:
        """It does not matter which of the two a module has imported, and both hand on to what was given."""
        assert run_python(GIVE_TWICE).splitlines()[0] == "True True"

    def test_what_nobody_gives_is_kwiks_own(self, part: Part[Shelf]) -> None:
        """It is made at the first use, once."""
        shelf = handle_of(part)

        assert shelf.label() == "kwik's, of size 1"
        assert part.current() is part.current()

    def test_attributes_are_read_set_and_deleted_on_what_is_in_use(self, part: Part[Shelf]) -> None:
        """So `monkeypatch` works on the object as if it was the one in use."""
        own = OwnShelf()
        part.use(own)
        shelf = handle_of(part)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(shelf, "size", OWN_SIZE)
            assert own.size == OWN_SIZE
        assert own.size == Shelf.size
        shelf.label = lambda: "set"  # type: ignore[method-assign]
        assert own.label() == "set"
        del shelf.label
        assert own.label() == "own"

    def test_a_patch_leaves_what_it_leaves_on_a_plain_instance(self, part: Part[Shelf]) -> None:
        """Whatever the version of pytest puts back, so a later patch of the class is seen by both or by none."""
        plain, shelf = Shelf(), handle_of(part)
        for target in (plain, shelf):
            target.size = OWN_SIZE
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(target, "size", 0)
                patch.setattr(target, "label", lambda: "patched")
                assert (target.size, target.label()) == (0, "patched")

        assert vars(part.current()).keys() == vars(plain).keys()
        assert shelf.size == plain.size == OWN_SIZE
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Shelf, "label", lambda _self: "of the class")
            assert shelf.label() == plain.label()

    def test_its_dict_is_that_of_what_is_in_use(self, part: Part[Shelf]) -> None:
        """`monkeypatch` reads there what the object has itself, to put that back."""
        shelf = handle_of(part)
        made = part.current()

        assert vars(shelf) is vars(made)
        with part.replaced(OwnShelf()):
            assert vars(shelf) is vars(part.current())

    def test_isinstance_makes_nothing(self, unused: Part[Shelf]) -> None:
        """Neither do the other questions about the object that need only its class."""
        shelf = handle_of(unused)

        assert isinstance(shelf, Shelf)
        assert shelf.__class__ is Shelf
        assert "Shelf" in repr(shelf)
        assert not inspect.isclass(shelf)

    def test_a_special_name_that_it_does_not_have_makes_nothing(self, unused: Part[Shelf]) -> None:
        """Pytest, `inspect` and `mock` ask for some."""
        shelf = handle_of(unused)

        for name in ("__wrapped__", "__call__", "__dict__"):
            with pytest.raises(AttributeError, match=name):
                getattr(shelf, name)
        assert inspect.unwrap(shelf) is shelf  # type: ignore[arg-type]

    def test_a_private_name_that_the_class_does_not_have_makes_nothing(self, unused: Part[Shelf]) -> None:
        """Pytest asks each name of a test module for `_mock_name`, and `inspect` for a marker of its own."""
        shelf = handle_of(unused)

        for name in ("_mock_name", "_is_coroutine_marker"):
            with pytest.raises(AttributeError, match=name):
                getattr(shelf, name)
        assert not inspect.iscoroutinefunction(shelf)

    def test_a_private_name_of_the_class_or_of_what_is_in_use_is_handed_on(self, part: Part[Shelf]) -> None:
        """The first is a use as every other; the second is only known once there is an object."""
        shelf = handle_of(part)

        assert shelf._private() == "private"
        part.current()._note = "noted"  # type: ignore[attr-defined]
        assert shelf._note == "noted"  # type: ignore[attr-defined]

    @pytest.mark.parametrize("copied", [copy.copy, copy.deepcopy])
    def test_a_copy_is_the_object_itself(self, unused: Part[Shelf], copied: Callable[[object], object]) -> None:
        """A copy would hand on to the same part."""
        shelf = handle_of(unused)

        assert copied(shelf) is shelf
        assert copied([shelf]) == [shelf]

    def test_an_object_that_was_not_initialised_knows_its_part(self, part: Part[Shelf]) -> None:
        """Nothing of its own is looked for in what is in use, which would not end."""
        kind = type(handle_of(part))

        assert kind.__new__(kind).label() == "kwik's, of size 1"

    def test_two_threads_get_one_object(self) -> None:
        """The second waits while the first makes it."""
        made: list[Shelf] = []

        def make() -> Shelf:
            made.append(Shelf())
            time.sleep(MAKING_SECONDS)
            return made[-1]

        part = Part("shelf", kind=Shelf, make=make)
        start = threading.Barrier(THREADS)

        def ask() -> Shelf:
            start.wait(timeout=WAIT_SECONDS)
            return part.current()

        with ThreadPoolExecutor(THREADS) as pool:
            first, second = [asked.result(timeout=WAIT_SECONDS) for asked in [pool.submit(ask) for _ in range(THREADS)]]

        assert first is second
        assert len(made) == 1

    def test_the_next_use_tries_again_after_an_error(self) -> None:
        """Nothing is noted for one that could not be made, so the application can still give its own."""
        results: list[Shelf | Exception] = [LookupError("no model"), LookupError("no model")]
        part = Part("shelf", kind=Shelf, make=mock.Mock(side_effect=results))

        for _ in results:
            with pytest.raises(LookupError, match="no model"):
                handle_of(part).label()
        part.use(OwnShelf())

        assert handle_of(part).label() == "own"

    def test_what_is_given_while_kwik_makes_its_own_counts(self) -> None:
        """Making it may import the module of the application that gives one: the first call has that already."""

        def make() -> Shelf:
            part.use(OwnShelf())
            return Shelf()

        part = Part("shelf", kind=Shelf, make=make)

        assert [handle_of(part).label() for _ in range(2)] == ["own", "own"]


class TestUse:
    """The functions `use_…` take one instance, once, before the first use."""

    @each_part
    def test_a_class_or_another_object_is_refused(self, public: Public) -> None:
        """The error has the line to write."""
        start = f"use_{public.name} takes an instance of {public.kind}, as use_{public.name}({public.own}()), and got "

        for wrong, got in ((public.cls, public.cls), (Shelf(), Shelf), (None, type(None))):
            with pytest.raises(TypeError) as raised:
                public.use(wrong)
            assert str(raised.value) == f"{start}{got!r}"

    @each_part
    def test_the_object_that_hands_on_is_refused(self, public: Public) -> None:
        """It would hand on to itself without end."""
        with pytest.raises(TypeError, match=rf"^use_{public.name} .* got {public.name} itself, which hands on"):
            public.use(public.handle)

    def test_a_second_call_is_refused(self) -> None:
        """The error names the class that was given, with its module."""
        assert run_python(GIVE_TWICE).splitlines()[1:] == ["use_crud_users was called already, with __main__.AppUsers"]

    def test_a_call_after_the_first_use_names_its_line(self) -> None:
        """That is the line to look at: it runs before the call, or the call is in the wrong place."""
        (error,) = run_python(GIVE_TOO_LATE).splitlines()

        line = GIVE_TOO_LATE.splitlines().index("crud_users.model") + 1
        assert error.startswith("use_crud_users comes too late: kwik has used its own CRUDUsers already")
        assert f"<string>:{line}" in error

    def test_the_first_use_is_the_nearest_line_outside_of_kwik(self, part: Part[Shelf]) -> None:
        """A function of kwik that the application calls is passed over, and a module `kwik_app` is not kwik's."""
        of_kwik = {"__name__": "kwik.inner", "shelf": handle_of(part)}
        exec(compile("def read():\n    return shelf.size\n", "/kwik/inner.py", "exec"), of_kwik)  # noqa: S102 - a stand-in for a module
        of_application = {"__name__": "kwik_app", "read": of_kwik["read"]}
        exec(compile("\n\nread()\n", "/srv/kwik_app.py", "exec"), of_application)  # noqa: S102 - as above

        with pytest.raises(RuntimeError, match=r"/srv/kwik_app\.py:3"):
            part.use(OwnShelf())

    def test_without_a_line_outside_of_kwik_the_first_use_is_the_outermost_one(self) -> None:
        """It is where the process begins."""
        line = ONLY_KWIK.splitlines().index("run()") + 1

        assert f"<string>:{line}" in run_python(ONLY_KWIK)

    def test_looking_at_the_object_is_no_use(self, part: Part[Shelf]) -> None:
        """An application may look at it, or replace it for a while, and give its own afterwards."""
        shelf = handle_of(part)
        assert isinstance(shelf, Shelf)
        assert repr(shelf)
        with part.replaced(Shelf()):
            shelf.label()

        part.use(OwnShelf())

        assert shelf.label() == "own"

    @pytest.mark.parametrize("options", [(), ("--doctest-modules",)], ids=["tests", "doctests"])
    def test_a_test_module_that_pytest_collects_is_no_use(self, pytester: pytest.Pytester, options: tuple[str]) -> None:
        """One may import `crud_users` from kwik before another one imports the application."""
        pytester.makepyfile(
            app=APPLICATION,
            test_first="from kwik.crud import crud_users\n\ndef test_it():\n    assert crud_users is not None\n",
            test_second="import app\n\ndef test_it():\n    assert app.crud_users.__class__ is app.AppUsers\n",
        )

        result = pytester.runpytest_subprocess(
            "-p", "no:cacheprovider", "--ignore=app.py", *options, timeout=LIMIT_SECONDS
        )

        result.assert_outcomes(passed=2)

    def test_a_mock_in_place_of_the_name_is_no_use(self) -> None:
        """`mock` looks at what it replaces, and the application can still give its own afterwards."""
        patched = "from unittest import mock\nwith mock.patch('kwik.crud.crud_users'):\n    pass\n"

        assert run_python(f"{patched}{APPLICATION}print(crud_users.__class__.__name__)\n") == "AppUsers\n"


class TestTheClassOfTheObject:
    """`type(crud_users)` is no class to work with, and each use of it says what to write."""

    @each_part
    def test_a_class_derived_from_it_is_refused(self, public: Public) -> None:
        """When Python reads the class, and not at the first call."""
        with pytest.raises(TypeError, match=rf"^derive from kwik\.crud\.{public.kind}$"):

            class _Own(type(public.handle)):
                """What an application may write by habit."""

    @each_part
    def test_its_attributes_are_refused(self, public: Public) -> None:
        """Reading, setting and deleting one."""
        kind = type(public.handle)
        text = f"write {public.kind}, or {public.name}.__class__ for the class in use"

        for wrong in (
            lambda: kind.get,
            lambda: setattr(kind, "get", None),
            lambda: delattr(kind, "get"),
        ):
            with pytest.raises(AttributeError) as raised:
                wrong()
            assert str(raised.value) == text

    def test_a_special_name_is_an_attribute_error_with_the_name(self, part: Part[Shelf]) -> None:
        """Tools ask for them, and what they show is about that name."""
        with pytest.raises(AttributeError, match=r"^__wrapped__$"):
            type(handle_of(part)).__wrapped__  # type: ignore[attr-defined]  # noqa: B018 - what a tool asks for

    @each_part
    def test_a_patch_of_it_shows_the_way(self, public: Public, monkeypatch: pytest.MonkeyPatch) -> None:
        """Both ask with a default first and raise an error of their own, which has the `repr` of the class."""
        text = rf"write kwik\.crud\.{public.kind}, or {public.name}\.__class__ for the class in use"

        with pytest.raises(AttributeError, match=text):
            monkeypatch.setattr(type(public.handle), "get", None)
        with pytest.raises(AttributeError, match=text), mock.patch.object(type(public.handle), "get"):
            pass

    @each_part
    def test_setting_the_class_is_refused(self, public: Public) -> None:
        """The error has both lines, for the application and for a test, with the name of the class."""
        own = type(public.own, (public.cls,), {})

        with pytest.raises(TypeError) as raised:
            public.handle.__class__ = own
        assert str(raised.value) == (
            f"call use_{public.name}({public.own}()) beside your models; "
            f"in a test, kwik.testing.using({public.name}={public.own}())"
        )

    def test_setting_the_class_in_use_is_refused_too(self, part: Part[Shelf]) -> None:
        """An application that sets it has not moved to `use_…`, whatever is in use at that moment."""
        shelf = handle_of(part)

        for own in (Shelf(), OwnShelf()):
            with part.replaced(own), pytest.raises(TypeError, match=rf"^call use_shelf\({type(own).__name__}\(\)\)"):
                shelf.__class__ = type(own)  # type: ignore[assignment]

    def test_setting_the_class_with_monkeypatch_is_refused(self, unused: Part[Shelf]) -> None:
        """The error is the same. Nothing is undone here: before 9.2 pytest would set the old class once more."""
        with pytest.raises(TypeError, match=r"using\(shelf=OwnShelf\(\)\)"):
            pytest.MonkeyPatch().setattr(handle_of(unused), "__class__", OwnShelf)

    @each_part
    def test_the_line_for_a_class_that_does_not_fit_has_the_example(self, public: Public) -> None:
        """The line works when it is copied, also from a fixture that puts `type(crud_users)` back."""
        for wrong in (type(public.handle), int, None):
            with pytest.raises(TypeError, match=rf"^call use_{public.name}\({public.own}\(\)\) .*={public.own}\(\)\)$"):
                public.handle.__class__ = wrong


class TestReplaced:
    """A test replaces a part for the length of a block."""

    def test_a_part_is_replaced_for_the_block_and_back_after_an_error(self, part: Part[Shelf]) -> None:
        """Whoever holds the object has the other one meanwhile."""
        shelf = handle_of(part)
        before = part.current()

        def fail_in_a_block() -> None:
            with part.replaced(OwnShelf()):
                seen.append((shelf.label(), shelf.__class__))
                raise LookupError

        seen: list[tuple[str, type]] = []
        with pytest.raises(LookupError):
            fail_in_a_block()

        assert seen == [("own", OwnShelf)]
        assert part.current() is before
        assert shelf.__class__ is Shelf

    def test_the_inner_of_two_blocks_counts(self, part: Part[Shelf]) -> None:
        """And the outer one again after it, before what the application has given."""
        given, outer, inner = OwnShelf(), OwnShelf(), OwnShelf()
        part.use(given)

        with part.replaced(outer):
            with part.replaced(inner):
                assert part.current() is inner
            assert part.current() is outer
        assert part.current() is given

    def test_a_block_takes_away_what_it_has_given(self, part: Part[Shelf]) -> None:
        """Also when it ends before one that began later, and when the objects are equal or the same."""
        first, second = EqualShelf(), EqualShelf()
        blocks = [part.replaced(first), part.replaced(second), part.replaced(first)]
        for block in blocks:
            block.__enter__()

        blocks[0].__exit__(None, None, None)
        assert part.current() is first
        blocks[2].__exit__(None, None, None)
        assert part.current() is second
        blocks[1].__exit__(None, None, None)
        assert type(part.current()) is Shelf

    def test_another_thread_has_the_other_one_too(self, part: Part[Shelf]) -> None:
        """The code of the application may run in a thread of its own."""
        with part.replaced(OwnShelf()), ThreadPoolExecutor(1) as pool:
            assert pool.submit(handle_of(part).label).result(timeout=WAIT_SECONDS) == "own"

    @each_part
    def test_using_replaces_the_part_of_its_name(self, public: Public) -> None:
        """The others stay as they are."""
        others = [other.handle.__class__ for other in PUBLIC if other is not public]
        own = type(public.own, (public.cls,), {})

        with using(**{public.name: own()}):
            assert public.handle.__class__ is own
            assert [other.handle.__class__ for other in PUBLIC if other is not public] == others
        assert public.handle.__class__ is public.cls

    def test_using_replaces_nothing_when_one_part_is_of_a_wrong_kind(self) -> None:
        """The first is put back when the second is refused."""

        class AppUsers(crud.CRUDUsers):
            """The right kind."""

        with (
            pytest.raises(TypeError) as raised,
            using(crud_users=AppUsers(), crud_roles=crud.CRUDRoles),  # type: ignore[arg-type]
        ):
            pytest.fail("the block has begun")

        assert str(raised.value) == (
            "using(crud_roles=...) takes an instance of CRUDRoles, as using(crud_roles=AppRoles()), "
            f"and got {crud.CRUDRoles!r}"
        )
        assert crud.crud_users.__class__ is crud.CRUDUsers

    @each_part
    def test_using_refuses_the_object_that_hands_on(self, public: Public) -> None:
        """It would hand on to itself without end."""
        with (
            pytest.raises(TypeError, match=rf"^using\({public.name}=\.\.\.\) .* and got {public.name} itself, which"),
            using(**{public.name: public.handle}),
        ):
            pytest.fail("the block has begun")

    def test_using_replaces_the_part_for_each_call_of_a_function(self) -> None:
        """As a decorator it is a block around each call."""

        class AppUsers(crud.CRUDUsers):
            """What the test gives."""

        @using(crud_users=AppUsers())
        def read() -> type:
            return crud.crud_users.__class__

        assert [read(), read()] == [AppUsers, AppUsers]
        assert read.__name__ == "read"
        assert crud.crud_users.__class__ is crud.CRUDUsers

    def test_using_refuses_a_function_whose_body_runs_after_the_call(self) -> None:
        """The block would be over when it runs, and nothing would be replaced."""

        async def test_a_login() -> None: ...

        def users() -> Generator[None]:
            yield

        async def sessions() -> AsyncGenerator[None]:
            yield

        for function in (test_a_login, users, sessions):
            with pytest.raises(TypeError, match=rf"{function.__name__}, .* write `with using\(\.\.\.\):` inside of it"):
                using(crud_users=crud.CRUDUsers())(function)

    def test_using_refuses_a_class(self) -> None:
        """A function in its place would have no tests for pytest, which says nothing of that."""

        class TestLogins:
            """Tests that somebody wants to have a block around each."""

        with pytest.raises(TypeError, match=r"class .*TestLogins: .* Write `with using\(\.\.\.\):` in each test"):
            using(crud_users=crud.CRUDUsers())(TestLogins)

    def test_a_replacement_does_not_show_what_it_holds(self) -> None:
        """It may be settings, which hold secrets."""
        assert repr(_Replacement("a secret")) == "_Replacement()"

    def test_using_without_a_part_changes_nothing(self) -> None:
        """None is a part that is not given."""
        with using(crud_users=None):
            assert [public.handle.__class__ for public in PUBLIC] == [public.cls for public in PUBLIC]


def test_every_part_of_kwik_is_here() -> None:
    """These tests go through all of them but the settings, which have `tests/test_use_settings.py`."""
    assert set(PARTS) == {public.name for public in PUBLIC} | {"settings"}
