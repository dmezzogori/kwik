"""
The parts of kwik that an application gives in place of kwik's own, as `crud_users`.

A `Part` knows what is in use. The name that kwik and its applications import is an object that hands on to that, made
by `handle_of`: it can be imported before anything is given, and nothing has to be imported again after a test has
replaced a part. The state belongs to the process, and not to an application object or a task.
"""

import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import RLock
from typing import TYPE_CHECKING, Any, ClassVar, Never, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from types import FrameType


def _is_special(name: str) -> bool:
    """Return whether a name is one of those that Python and its tools give a meaning."""
    return name.startswith("__") and name.endswith("__")


def _path_of(kind: type) -> str:
    """Return the shortest path by which an import finds a class, which is the one to write."""
    parts = kind.__module__.split(".")
    for end in range(1, len(parts) + 1):
        path = ".".join(parts[:end])
        if path in sys.modules and vars(sys.modules[path]).get(kind.__qualname__) is kind:
            return f"{path}.{kind.__qualname__}"
    return f"{kind.__module__}.{kind.__qualname__}"


def _is_of_kwik(frame: FrameType) -> bool:
    """Return whether the code that runs in a frame is in a module of kwik."""
    module = str(frame.f_globals.get("__name__"))
    return module == "kwik" or module.startswith("kwik.")


def _caller() -> str:
    """Return the file and the line of the nearest call that comes from outside of kwik, or else of the outermost."""
    frame = sys._getframe()  # noqa: SLF001 - as loguru and the standard library find their callers
    while _is_of_kwik(frame) and frame.f_back is not None:
        frame = frame.f_back
    return f"{frame.f_code.co_filename}:{frame.f_lineno}"


@dataclass(frozen=True, slots=True, eq=False)
class _Replacement[T]:
    """What one block has given. A block finds its own by identity: two may give the same object, or equal ones."""

    # Not in the `repr`: it may be settings, which hold secrets.
    other: T = field(repr=False)


class Part[T]:
    """One object of kwik, which an application may give and a test may replace."""

    def __init__(
        self, name: str, *, kind: type, make: Callable[[], T], check: Callable[[T], None] | None = None
    ) -> None:
        """
        Keep what kwik has when nobody gives anything.

        Args:
            name: The name that applications import, as `crud_users`; the function to give one is `use_` and this
            kind: The class of which everything that is given has to be an instance
            make: Makes kwik's own object, at the first use and not before, since it may need the models
            check: Raises for an instance of the class that an application cannot give all the same

        """
        self.name = name
        self.kind = kind
        self._make = make
        self._check_own = check
        self._own: T | None = None
        self._made: T | None = None
        # What was given, for an error, and the line that has used what kwik has without it.
        self._given = ""
        self._first_use = ""
        # A tuple, which a thread can read while another one replaces it.
        self._replacements: tuple[_Replacement[T], ...] = ()
        # Not a plain lock: a `make` that needs the part itself then ends in an error, and does not wait for itself.
        self._lock = RLock()

    def use(self, own: T) -> None:
        """
        Take what the application gives, once and before the first use.

        Raises:
            TypeError: If it is no instance of the class of the part, or if the `check` of the part refuses it
            RuntimeError: If something was given already, or if kwik has used its own object

        """
        self._check(own, f"use_{self.name}", self.line_to_use(self.example))
        if self._check_own is not None:
            self._check_own(own)
        with self._lock:
            self._refuse_a_second_or_late_call()
            self._own, self._given = own, f"{own.__class__.__module__}.{own.__class__.__qualname__}"

    def _refuse_a_second_or_late_call(self) -> None:
        """Raise a `RuntimeError` if something was given already, or if kwik has used what it has without it."""
        function = f"use_{self.name}"
        if self._given:
            msg = f"{function} was called already, with {self._given}"
            raise RuntimeError(msg)
        if self._first_use:
            msg = (
                f"{function} comes too late: kwik has {self._used_without} already, first at {self._first_use}. "
                "Call it beside your models, before that line runs"
            )
            raise RuntimeError(msg)

    def current(self) -> T:
        """Return what a test has given last, else what the application has given, else kwik's own object."""
        in_use = self.in_use()
        if in_use is not None:
            return in_use
        with self._lock:
            in_use = self.in_use()
            if in_use is None:
                made = self._make()
                # Once more, since `make` may have imported the module in which the application gives its own.
                in_use = self.in_use()
                if in_use is None:
                    in_use = self._made = made
                    self._first_use = _caller()
            return in_use

    def kind_in_use(self) -> type:
        """Return the class of what `current` returns, and make nothing for it."""
        in_use = self.in_use()
        return self.kind if in_use is None else in_use.__class__

    @contextmanager
    def replaced(self, other: T) -> Generator[None]:
        """
        Let `current` return `other` while the block runs, in every thread.

        Raises:
            TypeError: If it is no instance of the class of the part

        """
        self._check(other, f"using({self.name}=...)", f"using({self.name}={self.example}())")
        replacement = _Replacement(other)
        with self._lock:
            self._replacements += (replacement,)
        try:
            yield
        finally:
            with self._lock:
                self._replacements = tuple(each for each in self._replacements if each is not replacement)

    @property
    def example(self) -> str:
        """The name of a class of an application, for the line that an error shows."""
        return f"App{self.kind.__name__.removeprefix('CRUD')}"

    @property
    def _used_without(self) -> str:
        """What kwik has done where nothing was given, for an error."""
        return f"used its own {self.kind.__name__}"

    def line_to_use(self, name: str) -> str:
        """Return the line with which an application gives the class of this name, for an error."""
        return f"use_{self.name}({name}())"

    def in_use(self) -> T | None:
        """Return what is in use, or None when nothing was given or made yet."""
        replacement = self._replacement()
        if replacement is not None:
            return replacement
        return self._made if self._own is None else self._own

    def _replacement(self) -> T | None:
        """Return what the last block that is still running has given, or None."""
        replacements = self._replacements
        return replacements[-1].other if replacements else None

    def _check(self, own: object, call: str, line: str) -> None:
        """Raise a `TypeError` with the line to write, unless `own` is an instance of the class of the part."""
        if hands_on(own):
            # Its class is the one in use, so `isinstance` would let it pass, and it would ask itself without end.
            got = f"{own._kwik_part.name} itself, which hands on to what is in use"  # type: ignore[attr-defined]  # noqa: SLF001
        elif isinstance(own, self.kind):
            return
        else:
            # Not the `repr` of an object, which may show what it holds.
            got = repr(own if isinstance(own, type) else type(own))
        msg = f"{call} takes an instance of {self.kind.__name__}, as {line}, and got {got}"
        raise TypeError(msg)


# The parts of kwik by name. Each is put here by the module that has it.
PARTS: dict[str, Part[Any]] = {}


class _HandsOnType(type):
    """The class of `type(crud_users)`, which nobody means who writes that: each use of it says what to write."""

    _kwik_part: Part[Any]

    def __new__(cls, name: str, bases: tuple[type, ...], namespace: dict[str, Any], **_further: object) -> _HandsOnType:
        """Refuse a class that is derived from one of these."""
        for base in bases:
            if isinstance(base, _HandsOnType):
                msg = f"derive from {_path_of(base._kwik_part.kind)}"  # noqa: SLF001
                raise TypeError(msg)
        return super().__new__(cls, name, bases, namespace)

    def __repr__(cls) -> str:
        """Say what to write: `monkeypatch` and `mock` put this into the errors for a name that it does not have."""
        part = cls._kwik_part
        kind = _path_of(part.kind)
        return f"<type({part.name}): write {kind}, or {part.name}.__class__ for the class in use>"

    def __getattr__(cls, name: str) -> Never:
        """Refuse to read what only the class in use has."""
        if _is_special(name):
            raise AttributeError(name)
        part = cls._kwik_part
        msg = f"write {part.kind.__name__}, or {part.name}.__class__ for the class in use"
        raise AttributeError(msg)

    def __setattr__(cls, name: str, value: object) -> None:
        """Refuse a patch that would not reach the class in use."""
        getattr(cls, name)
        super().__setattr__(name, value)

    def __delattr__(cls, name: str) -> None:
        """Refuse this as `__setattr__` does."""
        getattr(cls, name)
        super().__delattr__(name)


class _HandsOn:
    """
    An object that hands on whatever is asked of it to what is in use.

    It has nothing of its own but the part, which is an attribute of the class: `copy` and `pickle` make objects without
    `__init__`, and one that looked for its part in vain would look for it in what is in use, without end.
    """

    __slots__ = ()
    _kwik_part: ClassVar[Part[Any]]

    @property
    def __class__(self) -> type:
        """Return the class in use, by which `isinstance` goes too."""
        return self._kwik_part.kind_in_use()

    @__class__.setter
    def __class__(self, kind: type) -> None:
        """Refuse every class: until kwik 3.0 an application replaced kwik's own in this way."""
        part = self._kwik_part
        name = part.name
        # The line is there to be copied, so it only has the class if the part takes an instance of that.
        fits = isinstance(kind, type) and issubclass(kind, part.kind)
        fitting = kind.__name__ if fits else part.example
        msg = f"call {part.line_to_use(fitting)} beside your models; in a test, kwik.testing.using({name}={fitting}())"
        raise TypeError(msg)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - whatever the object in use has
        """
        Read an attribute of what is in use.

        Tools ask whatever they find for names of their own, as pytest does with all that a test module has. That is no
        use of the part, and makes nothing: special names are not handed on, and those that begin with an underscore
        only when the class has them or the object is there. The one exception is `__dict__`, where `monkeypatch` looks
        for what the object has itself, to put that back.
        """
        part = self._kwik_part
        in_use = part.in_use()
        if name == "__dict__" and in_use is not None:
            return in_use.__dict__
        if _is_special(name) or (in_use is None and name.startswith("_") and not hasattr(part.kind_in_use(), name)):
            raise AttributeError(name)
        return getattr(part.current(), name)

    def __setattr__(self, name: str, value: object) -> None:
        """Set an attribute of what is in use, as `monkeypatch` does."""
        if name == "__class__":
            object.__setattr__(self, name, value)
        else:
            setattr(self._kwik_part.current(), name, value)

    def __delattr__(self, name: str) -> None:
        """Delete an attribute of what is in use."""
        delattr(self._kwik_part.current(), name)

    def __copy__(self) -> _HandsOn:
        """Return the object itself: a copy would hand on to the same part."""
        return self

    def __deepcopy__(self, _memo: dict[int, Any]) -> _HandsOn:
        """Return the object itself, as `__copy__` does."""
        return self

    def __repr__(self) -> str:
        """Name the part and the class in use, and make nothing for it."""
        kind = self._kwik_part.kind_in_use()
        return f"<{self._kwik_part.name} of kwik, now {kind.__module__}.{kind.__qualname__}>"


def handle_of[T](part: Part[T], *, base: type[_HandsOn] = _HandsOn) -> T:
    """Return an object with the type of the part that hands on to what is in use. `base` says how it does."""
    return cast("T", _HandsOnType("_HandsOn", (base,), {"__slots__": (), "_kwik_part": part})())


def hands_on(own: object) -> bool:
    """Return whether this is such an object. Its own class says so, where `isinstance` goes by the one in use."""
    return isinstance(type(own), _HandsOnType)
